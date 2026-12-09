"""Pydantic models: strict INPUT validation and validated, size-capped OUTPUT shapes."""
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from .catalog import is_valid_component, normalize_workload

# ----------------------------------------------------------------------------- limits
MAX_STR = 300          # any single string in a result
MAX_LOG_LINE = 200     # one installer log line
MAX_PREVIEW = 2000     # the command preview must stay readable but bounded
MAX_LIST = 10          # matches / evidence entries
MAX_TAIL = 50          # log lines returned per status call


def clip(text: str, limit: int = MAX_STR) -> str:
    """Truncate with an ellipsis so one noisy line cannot flood the model's context."""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clipper(limit: int) -> BeforeValidator:
    return BeforeValidator(lambda v: clip(v, limit) if isinstance(v, str) else v)


def _cap(n: int) -> BeforeValidator:
    return BeforeValidator(lambda v: v[:n] if isinstance(v, list) else v)


ShortStr = Annotated[str, _clipper(MAX_STR)]
LogLine = Annotated[str, _clipper(MAX_LOG_LINE)]
Preview = Annotated[str, _clipper(MAX_PREVIEW)]

# ----------------------------------------------------------------------------- input rules
_QUERY_RE = re.compile(r"^\w[\w .+#()'\-]{0,79}$")  # first char must be a word char: blocks '-flag' injection
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-]{1,127}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-]{0,39}$")
_PLAN_RE = re.compile(r"^plan-[0-9a-f]{8}$")
_JOB_RE = re.compile(r"^job-[0-9a-f]{8}$")


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


def _lower(v: Any) -> Any:
    return v.strip().lower() if isinstance(v, str) else v


def _check_query(v: str) -> str:
    if not _QUERY_RE.fullmatch(v):
        raise ValueError("must be 1-80 chars (letters, digits, space, . + # ( ) ' -) and not start with '-'")
    return v


def _check_id(v: str | None) -> str | None:
    if v is not None and not _ID_RE.fullmatch(v):
        raise ValueError("not a valid winget package id (e.g. 'Microsoft.VisualStudio.Community' or '9PCFS5B6T72H')")
    return v


def _check_version(v: str | None) -> str | None:
    if v is None or v.lower() == "latest":
        return None
    if not _VERSION_RE.fullmatch(v):
        raise ValueError("invalid version string")
    return v


def _check_workloads(v: list[str] | None) -> list[str] | None:
    if v is None:
        return None
    if len(v) > 20:
        raise ValueError("at most 20 workloads/components")
    out: list[str] = []
    for item in v:
        full = normalize_workload(item)
        if not is_valid_component(full):
            raise ValueError(f"'{item}' is not a Visual Studio workload/component id")
        if full not in out:
            out.append(full)
    return out


def _check_job(v: str) -> str:
    if not _JOB_RE.fullmatch(v):
        raise ValueError("job_id looks like 'job-1a2b3c4d' (from start_install)")
    return v


class CheckAppIn(_In):
    app: str
    source: Literal["winget", "msstore", "all"] = "all"
    max_results: int = Field(5, ge=1, le=MAX_LIST)

    _src = field_validator("source", mode="before")(_lower)
    _app = field_validator("app")(_check_query)


class PlanIn(_In):
    app: str
    package_id: str | None = None
    source: Literal["winget", "msstore"] | None = None
    version: str | None = None
    edition: Literal["community", "professional", "enterprise", "buildtools"] | None = None
    vs_release: Literal["2026", "2022"] | None = None
    workloads: list[str] | None = None

    _low = field_validator("source", "edition", mode="before")(_lower)
    _app = field_validator("app")(_check_query)
    _pid = field_validator("package_id")(_check_id)
    _ver = field_validator("version")(_check_version)
    _wl = field_validator("workloads")(_check_workloads)


class StartIn(_In):
    plan_id: str
    confirm: bool = False
    max_minutes: int = Field(60, ge=1, le=180)

    @field_validator("plan_id")
    @classmethod
    def _p(cls, v: str) -> str:
        if not _PLAN_RE.fullmatch(v):
            raise ValueError("plan_id looks like 'plan-1a2b3c4d' (from build_install_plan)")
        return v


class StatusIn(_In):
    job_id: str
    tail_lines: int = Field(10, ge=1, le=MAX_TAIL)

    _j = field_validator("job_id")(_check_job)


class CancelIn(_In):
    job_id: str
    confirm: bool = False

    _j = field_validator("job_id")(_check_job)


class VerifyIn(_In):
    app: str
    package_id: str | None = None
    expected_workloads: list[str] | None = None

    _app = field_validator("app")(_check_query)
    _pid = field_validator("package_id")(_check_id)
    _wl = field_validator("expected_workloads")(_check_workloads)


# ----------------------------------------------------------------------------- output models
class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


JobState = Literal["running", "completed", "failed", "cancelled", "timed_out"]


class Match(_Out):
    name: ShortStr
    id: ShortStr
    version: ShortStr = ""
    source: ShortStr | None = None
    update_available: ShortStr | None = None


class Option(_Out):
    value: ShortStr
    label: ShortStr
    note: ShortStr | None = None


class Question(_Out):
    param: str
    type: Literal["single_select", "multi_select"]
    question: ShortStr
    options: Annotated[list[Option], _cap(20)]
    default: str | None = None
    hint: ShortStr | None = None


class PackageInfo(_Out):
    name: ShortStr
    id: ShortStr
    source: str
    version: str


class CheckAppOut(_Out):
    ok: Literal[True] = True
    app: ShortStr
    winget_available: bool
    installed: bool | None
    installed_matches: Annotated[list[Match], _cap(MAX_LIST)]
    other_evidence: Annotated[list[ShortStr], _cap(MAX_LIST)]
    available_matches: Annotated[list[Match], _cap(MAX_LIST)]
    notes: Annotated[list[ShortStr], _cap(MAX_LIST)]
    recommended_next_step: ShortStr


class PlanOut(_Out):
    ok: Literal[True] = True
    status: Literal["needs_user_decision", "ready_for_confirmation"]
    plan_id: str | None = None
    questions: list[Question] = []
    package: PackageInfo | None = None
    components: Annotated[list[ShortStr], _cap(20)] = []
    command_preview: Preview | None = None
    warnings: Annotated[list[ShortStr], _cap(MAX_LIST)] = []
    estimated_duration: ShortStr | None = None
    running_as_admin: bool | None = None
    confirmation_question: ShortStr | None = None
    next_step: ShortStr


class StartOut(_Out):
    ok: Literal[True] = True
    state: Literal["needs_confirmation", "running"]
    started: bool
    job_id: str | None = None
    plan_id: str | None = None
    package: ShortStr
    command_preview: Preview | None = None
    warnings: Annotated[list[ShortStr], _cap(MAX_LIST)] = []
    estimated_duration: ShortStr
    poll_again_in_seconds: int | None = None
    next_step: ShortStr


class StatusOut(_Out):
    ok: Literal[True] = True
    job_id: str
    state: JobState
    package: ShortStr
    elapsed_seconds: int
    progress: ShortStr | None = None
    recent_log: Annotated[list[LogLine], _cap(MAX_TAIL)]
    log_lines_total: int
    exit_code: int | None = None
    exit_code_hex: str | None = None
    exit_hint: ShortStr | None = None
    reboot_required: bool | None = None
    attention: ShortStr | None = None
    poll_again_in_seconds: int | None = None
    next_step: ShortStr | None = None


class VerifyOut(_Out):
    ok: Literal[True] = True
    verified: bool
    summary: ShortStr
    evidence: Annotated[list[ShortStr], _cap(MAX_LIST)]
    missing_workloads: Annotated[list[ShortStr], _cap(20)]
    next_step: ShortStr | None = None


class CancelOut(_Out):
    ok: Literal[True] = True
    cancelled: bool
    job_id: str
    state: JobState
    next_step: ShortStr


class ErrorBody(_Out):
    code: str
    message: ShortStr
    hint: ShortStr  # always present: tells the model what to do next
    details: list[dict[str, str]] | None = None
    job_id: str | None = None


class ErrorOut(_Out):
    ok: Literal[False] = False
    error: ErrorBody
