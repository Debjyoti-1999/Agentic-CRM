"""
Observability: structured JSON logs, correlation IDs, and PII redaction.

One log line per tool call answers: which tool, how long, how many attempts,
what outcome, which error category, and which correlation ID to search for.

What is logged:     tool name, duration, attempts, outcome, error category/code,
                    argument NAMES (not values), lead_id, idempotency_key.
What is never logged: tokens, secrets, emails, names, phone numbers, raw
                    request/response bodies. `redact()` is a second line of
                    defence for anything passed through log_event().

The correlation ID is also returned in every tool result, so a failure the
agent reports can be traced straight to its log lines.
"""

from __future__ import annotations

import contextvars
import functools
import json
import logging
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from errors import CRMError, ValidationError

correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "correlation_id", default="-"
)
attempts_var: contextvars.ContextVar[int] = contextvars.ContextVar("attempts", default=0)


def record_attempt() -> None:
    """Call once per outbound HTTP attempt in crm_client.py (including retries)."""
    attempts_var.set(attempts_var.get() + 1)


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #
_SENSITIVE_KEYS = {
    "email", "name", "company", "phone", "mobile",
    "token", "access_token", "refresh_token", "id_token",
    "client_secret", "client_id", "secret", "password",
    "authorization", "api_key", "apikey",
}
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+")


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if str(k).lower() in _SENSITIVE_KEYS else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        value = _EMAIL_RE.sub("[EMAIL]", value)
        value = _BEARER_RE.sub("Bearer [REDACTED]", value)
        return value
    return value


# --------------------------------------------------------------------------- #
# Logging setup
# --------------------------------------------------------------------------- #
class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
            "correlation_id": correlation_id_var.get(),
        }
        payload.update(redact(getattr(record, "fields", {})))
        if record.exc_info and record.exc_info[0] is not None:
            # Type only: exception messages and tracebacks can carry customer data.
            payload["exception_type"] = record.exc_info[0].__name__
        return json.dumps(payload, default=str)



def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"crm.{name}")


def log_event(
    logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any
) -> None:
    logger.log(level, event, extra={"fields": fields})


# --------------------------------------------------------------------------- #
# Tool decorator
# --------------------------------------------------------------------------- #
_tool_logger = get_logger("tool")


def observed_tool(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """
    Wrap an MCP tool function. Apply it BELOW @mcp.tool():

        @mcp.tool()
        @observed_tool
        def create_lead(...): ...

    It (1) assigns a correlation ID, (2) times the call and counts attempts,
    (3) converts exceptions into structured error results the agent can act on,
    (4) emits one structured log line, and (5) adds correlation_id to the result.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        correlation_id = uuid.uuid4().hex[:12]
        cid_token = correlation_id_var.set(correlation_id)
        attempts_token = attempts_var.set(0)
        started = time.perf_counter()

        try:
            try:
                result = fn(*args, **kwargs)
            except CRMError as error:
                result = error.to_result()
            except ValueError as error:  # includes pydantic validation errors
                result = ValidationError(str(error), code="INVALID_INPUT").to_result()
            except Exception as error:
                log_event(
                    _tool_logger, "tool_unexpected_error", logging.ERROR,
                    tool=fn.__name__, exception_type=type(error).__name__,
                )
                result = {
                    "success": False,
                    "error_category": "INTERNAL",
                    "error_code": "INTERNAL_ERROR",
                    "message": (
                        "An internal error occurred and the outcome is not confirmed. "
                        "Do not tell the customer the action was completed."
                    ),
                    "retryable": False,
                    "outcome_known": False,
                }

            if not isinstance(result, dict):
                result = {"success": True, "data": result}

            failed = result.get("success") is False
            log_event(
                _tool_logger,
                "tool_call",
                logging.WARNING if failed else logging.INFO,
                tool=fn.__name__,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
                attempts=attempts_var.get(),
                outcome="error" if failed else "success",
                error_category=result.get("error_category"),
                error_code=result.get("error_code"),
                outcome_known=result.get("outcome_known", True),
                idempotent_replay=result.get("idempotent_replay", False),
                lead_id=kwargs.get("lead_id") or result.get("lead_id"),
                idempotency_key=kwargs.get("idempotency_key"),
                arg_names=sorted(kwargs.keys()),
            )

            result.setdefault("correlation_id", correlation_id)
            return result
        finally:
            correlation_id_var.reset(cid_token)
            attempts_var.reset(attempts_token)

    return wrapper