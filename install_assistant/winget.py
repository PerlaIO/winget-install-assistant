"""Thin, safe wrapper around the winget CLI (and vswhere). Arguments are ALWAYS passed as a list, never a shell string."""
import asyncio
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass

from .results import ToolError

log = logging.getLogger("install_assistant.winget")

MAX_RAW_CHARS = 200_000  # cap on captured winget output before parsing
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_DASHES = re.compile(r"^-{5,}$")
_ROW_ID = re.compile(r"^[\w.+\-]{2,128}$")


@dataclass
class RunResult:
    exit_code: int | None
    output: str
    timed_out: bool = False


def _validated_override(raw: str) -> str:
    """WINGET_PATH is an operator-side test hook. It must be an absolute path to an existing file."""
    real = os.path.realpath(raw)
    if not os.path.isabs(raw) or not os.path.isfile(real):
        raise ToolError("INVALID_WINGET_PATH", "WINGET_PATH must be an absolute path to an existing file.",
                        "Fix or unset the WINGET_PATH environment variable in the MCP host config.")
    log.debug("using WINGET_PATH override: %s", real)
    return real


def find_winget() -> str | None:
    override = os.environ.get("WINGET_PATH")
    return _validated_override(override) if override else shutil.which("winget")


def require_winget() -> str:
    path = find_winget()
    if not path:
        raise ToolError(
            "WINGET_NOT_FOUND",
            "winget was not found on this machine.",
            "Use Windows 10/11 with 'App Installer' installed (Microsoft Store), then restart the MCP host.",
        )
    return path


async def run(args: list[str], timeout: float = 90) -> RunResult:
    """Run `winget <args>` without a shell; output is cleaned of control characters and size-capped."""
    exe = require_winget()
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,   # child output never reaches OUR stdout (the MCP channel)
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as e:
        raise ToolError("LAUNCH_FAILED", f"Could not start winget: {e}",
                        "Check that winget runs in a normal terminal.") from e
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return RunResult(None, "", timed_out=True)
    text = _CTRL.sub("", raw.decode("utf-8", errors="replace"))[:MAX_RAW_CHARS]
    return RunResult(proc.returncode, text)


def parse_table(text: str) -> list[dict[str, str]]:
    """Parse winget's fixed-width table using the header's column offsets."""
    lines = re.split(r"\r\n|\r|\n", text)
    idx = next((i for i in range(1, len(lines)) if _DASHES.fullmatch(lines[i].strip()) and lines[i - 1].strip()), None)
    if idx is None:
        return []
    cols = [(m.group(0), m.start()) for m in re.finditer(r"\S+", lines[idx - 1])]
    rows: list[dict[str, str]] = []
    for line in lines[idx + 1:]:
        if not line.strip():
            break
        row: dict[str, str] = {}
        for n, (name, start) in enumerate(cols):
            end = cols[n + 1][1] if n + 1 < len(cols) else len(line)
            row[name] = line[start:end].strip()
        if _ROW_ID.fullmatch(row.get("Id", "")):
            rows.append(row)
    return rows


def _slim(row: dict[str, str]) -> dict[str, str]:
    out = {"name": row.get("Name", ""), "id": row.get("Id", ""), "version": row.get("Version", "")}
    if row.get("Source"):
        out["source"] = row["Source"]
    if row.get("Available"):
        out["update_available"] = row["Available"]
    return out


async def search(query: str, source: str = "winget", count: int = 5) -> list[dict[str, str]]:
    res = await run(["search", "--query", query, "--source", source, "--count", str(count),
                     "--accept-source-agreements"])
    if res.timed_out:
        raise ToolError("WINGET_TIMEOUT", "winget search timed out.", "Check the network and try again.")
    return [_slim(r) for r in parse_table(res.output)][:count]


async def search_sources(query: str, source: str, count: int) -> tuple[list[dict[str, str]], list[str]]:
    """Search one or both sources; a failing source becomes a note, not an error."""
    sources = ["winget", "msstore"] if source == "all" else [source]
    results = await asyncio.gather(*(search(query, s, count) for s in sources), return_exceptions=True)
    found: list[dict[str, str]] = []
    notes: list[str] = []
    for s, r in zip(sources, results):
        if isinstance(r, ToolError):
            if r.code in ("WINGET_NOT_FOUND", "INVALID_WINGET_PATH"):
                raise r
            notes.append(f"{s} search failed: {r.message}")
        elif isinstance(r, BaseException):
            notes.append(f"{s} search failed")
        else:
            for item in r:
                item.setdefault("source", s)
            found.extend(r)
    return found[:count], notes


async def installed(query: str | None = None, package_id: str | None = None) -> list[dict[str, str]]:
    args = ["list", "--accept-source-agreements"]
    if package_id:
        args += ["--id", package_id, "--exact"]
    elif query:
        args += ["--query", query]
    res = await run(args)
    if res.timed_out:
        raise ToolError("WINGET_TIMEOUT", "winget list timed out.", "Try again in a moment.")
    return [_slim(r) for r in parse_table(res.output)][:10]


def build_install_argv(package_id: str, source: str, version: str | None, override: str | None) -> list[str]:
    """Structured argv for `winget install`. Nothing here ever goes through a shell."""
    argv = [require_winget(), "install", "--id", package_id, "--exact", "--source", source,
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
    if version:
        argv += ["--version", version]
    if override:
        argv += ["--override", override]  # replaces installer switches, so it carries its own quiet/passive flag
    else:
        argv += ["--silent"]
    return argv


# ----------------------------------------------------------------------------- vswhere (Visual Studio fallback)
def _vswhere_path() -> str | None:
    """Fixed, well-known location only: no path ever comes from the model."""
    base = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    path = os.path.join(base, "Microsoft Visual Studio", "Installer", "vswhere.exe")
    return path if os.path.isfile(path) else None


async def vswhere(requires: str | None = None) -> list[dict[str, str]]:
    path = _vswhere_path()
    if not path:
        return []
    args = [path, "-all", "-prerelease", "-products", "*", "-format", "json", "-utf8"]
    if requires:
        args += ["-requires", requires]  # already validated against the Visual Studio id pattern
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        raw, _ = await asyncio.wait_for(proc.communicate(), 30)
        data = json.loads(raw.decode("utf-8", errors="replace")[:MAX_RAW_CHARS] or "[]")
    except (OSError, asyncio.TimeoutError, json.JSONDecodeError):
        return []
    return [
        {"name": str(d.get("displayName", "")), "version": str(d.get("installationVersion", "")),
         "product_id": str(d.get("productId", "")), "path": str(d.get("installationPath", ""))}
        for d in data
    ]


def which(exe: str) -> str | None:
    return shutil.which(exe)


def is_admin() -> bool | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return None
