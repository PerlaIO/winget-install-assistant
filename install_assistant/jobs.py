"""Plans and background install jobs (asyncio subprocess, no shell, never blocks an MCP call)."""
import asyncio
import codecs
import logging
import re
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

from .models import JobState, StatusOut, clip
from .results import ToolError

log = logging.getLogger("install_assistant.jobs")

PLAN_TTL_SECONDS = 30 * 60  # a confirmation only counts for a plan the user saw recently
MAX_STORED_LOG_LINES = 400
STALL_SECONDS = 45

EXIT_HINTS: dict[int, str] = {
    0x8A150014: "winget found no package matching that id/source.",
    0x8A150061: "The package is already installed.",
    0x8A15002B: "Nothing to update - already on the latest version.",
    3010: "Installed; a restart is required to finish.",
    740: "The installer needs administrator rights - approve the UAC prompt or run the MCP host as admin.",
    1602: "The installation was cancelled (UAC declined or installer window closed).",
    1603: "The installer reported a fatal error - see recent_log.",
    1618: "Another installation is already running on this PC - wait for it, then retry.",
}
_SPINNER = re.compile(r"^[-\\|/ ]+$")
_PROGRESS = re.compile(r"[█▒▓░]|\d+(\.\d+)?\s*(KB|MB|GB)\s*/\s*\d|\b\d{1,3}\s?%")


@dataclass
class Plan:
    plan_id: str
    name: str
    package_id: str
    source: str
    version: str | None
    argv: list[str]
    preview: str
    warnings: list[str]
    est_duration: str
    expected_workloads: list[str] = field(default_factory=list)
    created: float = field(default_factory=time.monotonic)
    used_by_job: str | None = None  # a plan can start exactly one job: every install needs a fresh confirmation


class PlanStore:
    def __init__(self, limit: int = 50) -> None:
        self._plans: dict[str, Plan] = {}
        self._limit = limit

    def add(self, *, name: str, package_id: str, source: str, version: str | None, argv: list[str],
            preview: str, warnings: list[str], est_duration: str, expected_workloads: list[str]) -> Plan:
        plan = Plan(plan_id=f"plan-{uuid.uuid4().hex[:8]}", name=name, package_id=package_id, source=source,
                    version=version, argv=argv, preview=preview, warnings=warnings, est_duration=est_duration,
                    expected_workloads=expected_workloads)
        self._plans[plan.plan_id] = plan
        while len(self._plans) > self._limit:
            self._plans.pop(next(iter(self._plans)))
        return plan

    def get(self, plan_id: str) -> Plan:
        plan = self._plans.get(plan_id)
        if plan is None:
            raise ToolError("PLAN_NOT_FOUND", f"Unknown plan_id '{plan_id}'.",
                            "Call build_install_plan first (plans are kept in memory only).")
        if time.monotonic() - plan.created > PLAN_TTL_SECONDS:
            raise ToolError("PLAN_EXPIRED", "This plan is older than 30 minutes.",
                            "Call build_install_plan again and re-confirm with the user.")
        return plan


@dataclass
class Job:
    job_id: str
    plan: Plan
    timeout_s: int
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    state: JobState = "running"
    exit_code: int | None = None
    progress: str = ""
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_STORED_LOG_LINES))
    total_lines: int = 0
    last_output: float = field(default_factory=time.monotonic)
    proc: asyncio.subprocess.Process | None = None


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """On Windows the real installer is a child of winget, so kill the whole tree."""
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await killer.wait()
            return
        except OSError:
            pass
    proc.kill()


class JobManager:
    def __init__(self, keep: int = 20) -> None:
        self._jobs: dict[str, Job] = {}
        self._tasks: set[asyncio.Task[None]] = set()  # strong refs: background tasks must not be garbage-collected
        self._keep = keep

    def running(self) -> Job | None:
        return next((j for j in self._jobs.values() if j.state == "running"), None)

    def get(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise ToolError("JOB_NOT_FOUND", f"Unknown job_id '{job_id}'.",
                            "Jobs live only while the MCP server process runs; plan and start again.")
        return job

    async def start(self, plan: Plan, max_minutes: int) -> Job:
        active = self.running()
        if active:
            raise ToolError("JOB_ALREADY_RUNNING", "Another installation is still running.",
                            f"Poll {active.job_id} with get_install_status, or cancel it first.",
                            job_id=active.job_id)
        if plan.used_by_job:
            raise ToolError("PLAN_ALREADY_USED", f"This plan already started {plan.used_by_job}.",
                            "Call build_install_plan again and ask the user to confirm the new plan.")
        try:
            proc = await asyncio.create_subprocess_exec(
                *plan.argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as e:
            raise ToolError("LAUNCH_FAILED", f"Could not start the installer: {e}",
                            "Check that winget runs in a normal terminal.") from e
        job = Job(job_id=f"job-{uuid.uuid4().hex[:8]}", plan=plan, timeout_s=max_minutes * 60, proc=proc)
        plan.used_by_job = job.job_id
        self._jobs[job.job_id] = job
        while len(self._jobs) > self._keep:
            oldest = next(k for k, j in self._jobs.items() if j.state != "running")
            self._jobs.pop(oldest)
        task = asyncio.create_task(self._supervise(job, proc))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    async def cancel(self, job: Job) -> None:
        if job.state != "running" or job.proc is None:
            return
        job.state = "cancelled"
        await _kill_tree(job.proc)

    # ------------------------------------------------------------------ background work
    async def _supervise(self, job: Job, proc: asyncio.subprocess.Process) -> None:
        pump = asyncio.create_task(self._pump(job, proc))
        try:
            try:
                await asyncio.wait_for(proc.wait(), job.timeout_s)
            except asyncio.TimeoutError:
                job.state = "timed_out"
                await _kill_tree(proc)
                await asyncio.wait_for(proc.wait(), 10)
            try:  # child installers may keep the pipe open; do not wait forever
                await asyncio.wait_for(pump, 5)
            except asyncio.TimeoutError:
                pump.cancel()
            job.exit_code = proc.returncode
            if job.state == "running":
                job.state = "completed" if proc.returncode in (0, 3010) else "failed"
        except Exception:  # noqa: BLE001
            log.exception("job supervisor crashed")
            if job.state == "running":
                job.state = "failed"
        finally:
            job.finished = time.monotonic()

    async def _pump(self, job: Job, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buf = ""
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            *done, buf = re.split(r"\r\n|\r|\n", buf + decoder.decode(chunk))
            for line in done:
                self._add_line(job, line)
        self._add_line(job, buf + decoder.decode(b"", final=True))

    @staticmethod
    def _add_line(job: Job, raw: str) -> None:
        line = raw.strip()
        if not line or _SPINNER.fullmatch(line):
            return
        job.last_output = time.monotonic()
        if _PROGRESS.search(line):
            job.progress = clip(line, 120)  # progress bars overwrite one status field instead of filling the log
            return
        job.lines.append(clip(line, 200))
        job.total_lines += 1

    # ------------------------------------------------------------------ reporting
    def snapshot(self, job: Job, tail: int) -> StatusOut:
        end = job.finished or time.monotonic()
        out = StatusOut(
            job_id=job.job_id, state=job.state, package=job.plan.package_id,
            elapsed_seconds=int(end - job.started), progress=job.progress or None,
            recent_log=list(job.lines)[-tail:], log_lines_total=job.total_lines,
            next_step=None,
        )
        if job.exit_code is not None:
            code = job.exit_code & 0xFFFFFFFF
            out.exit_code = job.exit_code
            out.exit_code_hex = f"0x{code:08X}"
            out.exit_hint = EXIT_HINTS.get(job.exit_code) or EXIT_HINTS.get(code)
        if job.state == "running":
            idle = int(time.monotonic() - job.last_output)
            if idle >= STALL_SECONDS:
                out.attention = (f"No output for {idle}s. The installer may be waiting for a UAC prompt or a "
                                 "window on the user's screen - ask the user to check the taskbar.")
            out.poll_again_in_seconds = 10
        elif job.state == "completed":
            out.next_step = "Call verify_installation to confirm the result."
            if job.exit_code == 3010:
                out.reboot_required = True
        elif job.state == "failed":
            out.next_step = "Read recent_log/exit_hint, tell the user what went wrong, and ask before retrying."
        elif job.state in ("cancelled", "timed_out"):
            out.next_step = "Tell the user; a partial install may exist - run verify_installation before retrying."
        return out
