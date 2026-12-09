"""Uniform results. Success: {"ok": true, ...}. Failure: {"ok": false, "error": {"code","message","hint"}}."""
import functools
import json
import logging
from typing import Any, Awaitable, Callable, ParamSpec, TypeVar

from pydantic import BaseModel, ValidationError

from .models import ErrorBody, ErrorOut, clip

log = logging.getLogger("install_assistant")

MAX_PAYLOAD_CHARS = 12_000  # hard ceiling for any single tool result
DEFAULT_HINT = "Check the server log (stderr) and try again."

P = ParamSpec("P")
M = TypeVar("M", bound=BaseModel)

__all__ = ["ToolError", "clip", "emit", "error_result", "guarded", "parse_input"]


class ToolError(Exception):
    """Expected, user-facing failure. Converted into a structured error result."""

    def __init__(self, code: str, message: str, hint: str = DEFAULT_HINT, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.hint, self.extra = code, message, hint, extra


def error_result(code: str, message: str, hint: str = DEFAULT_HINT, **extra: Any) -> dict[str, Any]:
    body = ErrorBody(code=code, message=message, hint=hint,
                     details=extra.get("details"), job_id=extra.get("job_id"))
    return ErrorOut(error=body).model_dump(mode="json", exclude_none=True)


def parse_input(model: type[M], **data: Any) -> M:
    """Validate tool arguments; turn pydantic errors into a structured INVALID_INPUT error."""
    try:
        return model(**data)
    except ValidationError as e:
        details = [
            {"field": ".".join(str(p) for p in item["loc"]) or "?",
             "problem": clip(item["msg"].removeprefix("Value error, "), 120)}
            for item in e.errors()[:5]
        ]
        first = details[0]
        raise ToolError("INVALID_INPUT", f"{first['field']}: {first['problem']}",
                        "Fix the parameter and call the tool again.", details=details) from e


def emit(model: BaseModel) -> dict[str, Any]:
    """Serialise a validated output model and enforce the global size budget."""
    data: dict[str, Any] = model.model_dump(mode="json", exclude_none=True)
    trimmed = False
    while len(json.dumps(data, ensure_ascii=False)) > MAX_PAYLOAD_CHARS:
        shrunk = False
        for key in ("recent_log", "evidence", "available_matches", "installed_matches", "other_evidence", "notes"):
            value = data.get(key)
            if isinstance(value, list) and len(value) > 1:
                data[key] = value[len(value) // 2:] if key == "recent_log" else value[: len(value) // 2]
                shrunk = trimmed = True
        if not shrunk:
            break
    if trimmed:
        data["truncated"] = True
    return data


def guarded(fn: Callable[P, Awaitable[dict[str, Any]]]) -> Callable[P, Awaitable[dict[str, Any]]]:
    """Never let an exception escape a tool. functools.wraps keeps the signature visible to FastMCP."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> dict[str, Any]:
        try:
            return await fn(*args, **kwargs)
        except ToolError as e:
            return error_result(e.code, e.message, e.hint, **e.extra)
        except ValidationError:  # an OUTPUT model rejected our own data: a bug, not user error
            log.exception("output validation failed in %s", fn.__name__)
            return error_result("INTERNAL_ERROR", "Result failed validation.", DEFAULT_HINT)
        except Exception:  # noqa: BLE001 - last line of defence
            log.exception("unexpected error in tool %s", fn.__name__)
            return error_result("INTERNAL_ERROR", "Unexpected server error.", DEFAULT_HINT)

    return wrapper
