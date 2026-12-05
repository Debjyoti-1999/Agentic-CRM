"""
Error taxonomy for the CRM integration.

Every failure is classified into exactly one category so that each layer can
decide what to do without string-matching messages:

    TransientError   -> safe to retry (network blip, 502/503, 429)
    AuthError        -> credentials/token problem; refresh once, then surface
    ValidationError  -> bad input; fix the request, do not retry as-is
    PermanentError   -> deterministic failure (404, 409, most 4xx); do not retry
    UnknownOutcome   -> we do NOT know whether the write happened (e.g. read
                        timeout on a POST). Never report success OR failure;
                        reconcile (look the record up) before retrying.

`to_result()` produces the dict returned to the agent. The `message` text is
written for the LLM: it tells it what it may and may not claim to the customer.
"""

from __future__ import annotations

from typing import Any, Optional


class CRMError(Exception):
    category: str = "INTERNAL"
    retryable: bool = False
    outcome_known: bool = True

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        retry_after: Optional[float] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.category
        self.retry_after = retry_after
        self.details = details or {}

    def to_result(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "success": False,
            "error_category": self.category,
            "error_code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "outcome_known": self.outcome_known,
        }
        if self.retry_after is not None:
            result["retry_after_seconds"] = self.retry_after
        return result


class TransientError(CRMError):
    category = "TRANSIENT"
    retryable = True


class RateLimitError(TransientError):
    category = "RATE_LIMITED"


class AuthError(CRMError):
    category = "AUTH"


class ValidationError(CRMError):
    category = "VALIDATION"


class PermanentError(CRMError):
    category = "PERMANENT"


class UnknownOutcome(CRMError):
    category = "UNKNOWN_OUTCOME"
    outcome_known = False

    def __init__(self, message: Optional[str] = None, **kwargs: Any) -> None:
        super().__init__(
            message
            or (
                "The CRM did not confirm whether the operation completed. "
                "Do not tell the customer it was saved. Verify with search_lead "
                "or retry with the SAME idempotency_key."
            ),
            **kwargs,
        )


ERROR_BY_CATEGORY: dict[str, type[CRMError]] = {
    cls.category: cls
    for cls in (
        TransientError,
        RateLimitError,
        AuthError,
        ValidationError,
        PermanentError,
        UnknownOutcome,
    )
}


def rebuild_error(category: str, code: str, message: str) -> CRMError:
    """Recreate a stored error (used when replaying a recorded failure)."""
    cls = ERROR_BY_CATEGORY.get(category, PermanentError)
    return cls(message, code=code)


# --------------------------------------------------------------------------- #
# Classification helpers used by crm_client.py
# --------------------------------------------------------------------------- #

def classify_http_status(
    status: int,
    *,
    is_write: bool,
    body_hint: str = "",
    retry_after: Optional[float] = None,
) -> CRMError:
    """
    Map a non-2xx HTTP status to an error.

    Conservative rule for writes: a 500/504 may mean the server processed the
    request before failing, so the outcome is unknown. 502/503 usually mean the
    request never reached the application, so it is safe to treat as transient.
    """
    hint = body_hint[:200]  # never put a full response body (PII) in an error

    if status == 401:
        return AuthError("CRM rejected the credentials.", code="UNAUTHORIZED")
    if status == 403:
        return AuthError("CRM denied access to this resource.", code="FORBIDDEN")
    if status == 429:
        return RateLimitError(
            "CRM rate limit reached.", code="RATE_LIMITED", retry_after=retry_after
        )
    if status in (408, 502, 503):
        return TransientError(
            f"CRM temporarily unavailable (HTTP {status}).",
            code=f"HTTP_{status}",
            retry_after=retry_after,
        )
    if status in (400, 422):
        return ValidationError(f"CRM rejected the data: {hint}", code=f"HTTP_{status}")
    if status == 409:
        return PermanentError("CRM reported a conflict.", code="CONFLICT")
    if 500 <= status < 600:
        if is_write:
            return UnknownOutcome(code=f"HTTP_{status}")
        return TransientError(f"CRM server error (HTTP {status}).", code=f"HTTP_{status}")
    return PermanentError(f"CRM request failed (HTTP {status}).", code=f"HTTP_{status}")


def classify_timeout(*, connect: bool, is_write: bool) -> CRMError:
    """
    A connect timeout means the request was never sent -> safe to retry.
    A read timeout on a write means the server may have acted -> UnknownOutcome.
    """
    if connect:
        return TransientError("Could not connect to the CRM in time.", code="CONNECT_TIMEOUT")
    if is_write:
        return UnknownOutcome(code="READ_TIMEOUT")
    return TransientError("CRM read timed out.", code="READ_TIMEOUT")