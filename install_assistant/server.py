"""FastMCP server: six small tools that walk a client through check -> plan -> confirm -> install -> verify.

stdout is the MCP protocol channel in stdio mode. NEVER print() here: logs go to stderr only.
"""
import asyncio
import logging
import sys
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import winget
from .catalog import VS_ALL_IDS, is_visual_studio, resolve_profile
from .jobs import JobManager, PlanStore
from .models import (CancelIn, CancelOut, CheckAppIn, CheckAppOut, Match, PlanIn, StartIn, StartOut, StatusIn,
                     VerifyIn, VerifyOut)
from .planner import build_plan
from .results import clip, emit, guarded, parse_input

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("install_assistant")

mcp = FastMCP("winget-install-assistant")
plans = PlanStore()
jobs = JobManager()

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@mcp.tool(
    annotations=READ_ONLY,
    description="""Check whether an app is installed and which winget packages match it. Read-only.
Use when: the user wants to install/check/update software - ALWAYS call this first.
Params: app (name, e.g. 'Visual Studio', 'Paint', '7zip'); source 'winget'|'msstore'|'all' (default 'all');
max_results 1-10 (default 5).
Returns: {ok, app, winget_available, installed (true/false/null=unknown), installed_matches[], other_evidence[],
available_matches[], notes[], recommended_next_step}. On failure: {ok:false, error:{code,message,hint}}.""",
)
@guarded
async def check_app_status(
    app: Annotated[str, Field(description="App name, e.g. 'Visual Studio'")],
    source: str = "all",
    max_results: int = 5,
) -> dict[str, Any]:
    a = parse_input(CheckAppIn, app=app, source=source, max_results=max_results)
    profile = resolve_profile(a.app)
    vs_mode = is_visual_studio(a.app)
    evidence: list[str] = []

    for exe in (profile.executables if profile else ()):
        if winget.which(exe):
            evidence.append(f"{exe} found on PATH")
    if vs_mode:
        evidence += [f"vswhere: {v['name']} {v['version']}" for v in await winget.vswhere()]

    installed_rows: list[dict[str, str]] = []
    available: list[dict[str, str]] = []
    notes: list[str] = []
    winget_ok = winget.find_winget() is not None
    if winget_ok:
        query = "Visual Studio" if vs_mode else a.app
        installed_rows, (available, notes) = await asyncio.gather(
            winget.installed(query=query), winget.search_sources(query, a.source, a.max_results))
    else:
        notes.append("winget not found - only local checks were possible.")

    is_installed: bool | None = True if (installed_rows or evidence) else (False if winget_ok else None)
    if is_installed:
        step = "Already installed - no action needed unless the user wants an upgrade or a different edition."
    elif available:
        step = "Not installed. Call build_install_plan(app=...) to prepare the installation."
    else:
        step = "No match found. Ask the user for another name or an exact winget package id."
    return emit(CheckAppOut(
        app=a.app, winget_available=winget_ok, installed=is_installed,
        installed_matches=[Match(**r) for r in installed_rows], other_evidence=evidence,
        available_matches=[Match(**r) for r in available], notes=notes, recommended_next_step=step))


@mcp.tool(
    annotations=READ_ONLY,
    description="""Prepare an installation WITHOUT running it. Returns decision questions or a ready plan.
Use when: check_app_status says the app is missing and the user wants it installed.
Params: app; optional package_id, source ('winget'|'msstore'), version (default latest);
Visual Studio only: edition ('community'|'professional'|'enterprise'|'buildtools'), vs_release ('2026'|'2022',
default 2026), workloads (list, e.g. ['ManagedDesktop','NetWeb']; [] = bare IDE).
Returns: {ok, status:'needs_user_decision', questions[]} (ask the user, then call again with the answers) OR
{ok, status:'ready_for_confirmation', plan_id, package, command_preview, warnings[] (admin/UAC), estimated_duration}.
Never installs anything. Plans expire after 30 minutes.""",
)
@guarded
async def build_install_plan(
    app: Annotated[str, Field(description="App name, e.g. 'Visual Studio' or '7zip'")],
    package_id: str | None = None,
    source: str | None = None,
    version: str | None = None,
    edition: str | None = None,
    vs_release: str | None = None,
    workloads: list[str] | None = None,
) -> dict[str, Any]:
    a = parse_input(PlanIn, app=app, package_id=package_id, source=source, version=version, edition=edition,
                    vs_release=vs_release, workloads=workloads)
    return emit(await build_plan(a, plans))


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
    description="""Start the planned installation in the BACKGROUND and return immediately with a job_id (no timeouts).
Use when: the user has explicitly agreed to the plan shown by build_install_plan.
Params: plan_id; confirm (must be true, and only after an explicit user yes - otherwise nothing runs and
state 'needs_confirmation' is returned); max_minutes 1-180 (default 60; the installer is killed after that).
Returns: {ok, state:'running', started:true, job_id, poll_again_in_seconds} or
{ok, state:'needs_confirmation', started:false, command_preview, warnings[]}.
One install at a time; a plan can start only one job. Then poll get_install_status.""",
)
@guarded
async def start_install(plan_id: str, confirm: bool = False, max_minutes: int = 60) -> dict[str, Any]:
    a = parse_input(StartIn, plan_id=plan_id, confirm=confirm, max_minutes=max_minutes)
    plan = plans.get(a.plan_id)
    if not a.confirm:
        return emit(StartOut(
            state="needs_confirmation", started=False, plan_id=plan.plan_id, package=plan.package_id,
            command_preview=plan.preview, warnings=plan.warnings, estimated_duration=plan.est_duration,
            next_step="Ask the user for an explicit yes, then call start_install again with confirm=true."))
    job = await jobs.start(plan, a.max_minutes)
    log.info("started %s for %s", job.job_id, plan.package_id)
    return emit(StartOut(
        state="running", started=True, job_id=job.job_id, package=plan.package_id,
        warnings=plan.warnings, estimated_duration=plan.est_duration, poll_again_in_seconds=10,
        next_step="Poll get_install_status(job_id) every ~10 seconds and relay short progress to the user."))


@mcp.tool(
    annotations=READ_ONLY,
    description="""Inspect a background installation. Read-only and fast.
Use when: after start_install, until state is no longer 'running'.
Params: job_id; tail_lines 1-50 (default 10).
Returns: {ok, job_id, state:'running'|'completed'|'failed'|'cancelled'|'timed_out', elapsed_seconds, progress,
recent_log[] (capped), log_lines_total, exit_code, exit_code_hex, exit_hint, attention (installer silent: maybe a
UAC prompt), next_step}.""",
)
@guarded
async def get_install_status(job_id: str, tail_lines: int = 10) -> dict[str, Any]:
    a = parse_input(StatusIn, job_id=job_id, tail_lines=tail_lines)
    return emit(jobs.snapshot(jobs.get(a.job_id), a.tail_lines))


@mcp.tool(
    annotations=READ_ONLY,
    description="""Verify an installation finished correctly. Read-only.
Use when: get_install_status reports 'completed', or the user asks "is X really installed?".
Params: app; optional package_id; expected_workloads (Visual Studio only, e.g. ['ManagedDesktop']).
Returns: {ok, verified (bool), summary (one line), evidence[], missing_workloads[], next_step}.""",
)
@guarded
async def verify_installation(
    app: str, package_id: str | None = None, expected_workloads: list[str] | None = None
) -> dict[str, Any]:
    a = parse_input(VerifyIn, app=app, package_id=package_id, expected_workloads=expected_workloads)
    profile = resolve_profile(a.app)
    vs_mode = is_visual_studio(a.app) or a.package_id in VS_ALL_IDS
    evidence: list[str] = []
    missing: list[str] = []

    pid = a.package_id or (profile.candidates[0].id if profile else None)
    if winget.find_winget():
        rows = await winget.installed(package_id=pid) if pid else await winget.installed(
            query="Visual Studio" if vs_mode else a.app)
        evidence += [f"winget list: {r['name']} {r['version']}" for r in rows[:3]]
    for exe in (profile.executables if profile else ()):
        if winget.which(exe):
            evidence.append(f"{exe} found on PATH")
    if vs_mode:
        evidence += [f"vswhere: {v['name']} {v['version']}" for v in (await winget.vswhere())[:3]]
        for w in a.expected_workloads or []:
            if not await winget.vswhere(requires=w):
                missing.append(w)

    verified = bool(evidence) and not missing
    if verified:
        summary = f"{a.app} is installed ({clip(evidence[0], 80)})."
    elif missing:
        summary = f"{a.app} is installed but {len(missing)} workload(s) are missing."
    else:
        summary = f"No evidence that {a.app} is installed."
    return emit(VerifyOut(
        verified=verified, summary=summary, evidence=evidence, missing_workloads=missing,
        next_step=None if verified else "Check get_install_status for errors, or the installer UI for a pending restart."))


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    description="""Cancel a running installation (kills the installer process tree). RISKY: may leave a partial install.
Use when: the user asks to stop, or the job is stuck. Ask the user first.
Params: job_id; confirm (must be true after an explicit user yes - otherwise nothing is cancelled).
Returns: {ok, cancelled (bool), job_id, state, next_step}.""",
)
@guarded
async def cancel_install(job_id: str, confirm: bool = False) -> dict[str, Any]:
    a = parse_input(CancelIn, job_id=job_id, confirm=confirm)
    job = jobs.get(a.job_id)
    if not a.confirm:
        return emit(CancelOut(
            cancelled=False, job_id=job.job_id, state=job.state,
            next_step="Cancelling may leave a partial install. Ask the user, then call again with confirm=true."))
    await jobs.cancel(job)
    await asyncio.sleep(0.2)
    return emit(CancelOut(
        cancelled=job.state == "cancelled", job_id=job.job_id, state=job.state,
        next_step="Run verify_installation before retrying: a partial install may exist."))


def main() -> None:
    log.info("winget-install-assistant starting (stdio)")
    mcp.run()  # stdio transport by default
