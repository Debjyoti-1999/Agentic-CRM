"""
CRM integration layer.

This is an in-memory CRM *simulator* that behaves like a real one at the
boundary, so the layers above it (service, store, tools) are exercised exactly
as they would be against Salesforce:

  * Writes carry an external_id. The CRM dedups on it (like a Salesforce
    upsert on an External ID field), which is the second layer of duplicate
    protection behind the durable store.
  * Every call goes through _call(): one place for attempt counting, error
    classification, retry with exponential backoff + full jitter (transient
    errors only, honouring Retry-After), and ONE coordinated token refresh.
  * inject_fault() lets tests and demos simulate timeouts, 429s, 503s and
    expired tokens, including the nasty case where a write succeeds but the
    response is lost ("timeout_after_commit").

To swap in real Salesforce: keep the public methods and _call(); replace the
body of _execute() with an HTTP request and map responses with
classify_http_status() / classify_timeout(). Load credentials with
config.get_tenant_crm_config(tenant_id).
"""

from __future__ import annotations

import random
import threading
import time
import uuid
from typing import Any, Callable, Optional

from config import get_settings
from errors import (
    AuthError,
    PermanentError,
    TransientError,
    ValidationError,
    classify_http_status,
    classify_timeout,
)
from observability import record_attempt

ALLOWED_UPDATE_FIELDS = {"name", "company", "requirement", "budget"}

FAULTS = {
    "connect_timeout",        # request never sent                -> TransientError
    "http_503",               # service unavailable               -> TransientError
    "http_429",               # rate limited, Retry-After given   -> RateLimitError
    "auth_expired",           # token expired (401)               -> refresh once
    "timeout_before_commit",  # write NOT applied, response lost  -> UnknownOutcome
    "timeout_after_commit",   # write applied, response lost      -> UnknownOutcome
}


class CRMClient:
    def __init__(
        self,
        max_retries: Optional[int] = None,
        base_delay: float = 0.2,
        max_delay: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_retries = max_retries if max_retries is not None else get_settings().max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._sleep = sleep

        # "CRM" data
        self.leads: dict[str, dict[str, Any]] = {}
        self.email_index: dict[str, str] = {}
        self.external_index: dict[str, str] = {}
        self._lock = threading.RLock()

        # auth state
        self._token_expired = False
        self._token_version = 0
        self._token_lock = threading.Lock()
        self.token_refreshes = 0

        # fault injection
        self._faults: dict[str, list[str]] = {}

    # ------------------------------------------------------------------ #
    # fault injection (tests / demos)
    # ------------------------------------------------------------------ #
    def inject_fault(self, operation: str, fault: str, times: int = 1) -> None:
        if fault not in FAULTS:
            raise ValueError(f"Unknown fault: {fault}")
        self._faults.setdefault(operation, []).extend([fault] * times)

    def _pop_fault(self, operation: str) -> Optional[str]:
        queue = self._faults.get(operation)
        return queue.pop(0) if queue else None

    # ------------------------------------------------------------------ #
    # transport, retries, auth
    # ------------------------------------------------------------------ #
    def _execute(self, operation: str, is_write: bool, action: Callable[[], Any]) -> Any:
        """One simulated HTTP attempt. Replace with a real request for Salesforce."""
        record_attempt()
        fault = self._pop_fault(operation)

        if fault == "auth_expired":
            self._token_expired = True
        if self._token_expired:
            raise classify_http_status(401, is_write=is_write)
        if fault == "connect_timeout":
            raise classify_timeout(connect=True, is_write=is_write)
        if fault == "http_503":
            raise classify_http_status(503, is_write=is_write)
        if fault == "http_429":
            raise classify_http_status(429, is_write=is_write, retry_after=0.05)
        if fault == "timeout_before_commit":
            raise classify_timeout(connect=False, is_write=is_write)

        result = action()

        if fault == "timeout_after_commit":
            raise classify_timeout(connect=False, is_write=is_write)
        return result

    def _backoff(self, attempt: int, retry_after: Optional[float]) -> float:
        ceiling = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        delay = random.uniform(0, ceiling)  # full jitter avoids synchronized retries
        return max(delay, retry_after) if retry_after else delay

    def _refresh_token(self, seen_version: int) -> None:
        """Coordinated refresh: if another thread already refreshed since this
        caller saw the 401, skip. Prevents a thundering herd of refreshes."""
        with self._token_lock:
            if self._token_version != seen_version:
                return
            self._token_expired = False
            self._token_version += 1
            self.token_refreshes += 1

    def _call(self, operation: str, is_write: bool, action: Callable[[], Any]) -> Any:
        attempt = 0
        refreshed = False
        while True:
            attempt += 1
            seen_version = self._token_version
            try:
                return self._execute(operation, is_write, action)
            except AuthError as error:
                # One controlled refresh, then retry immediately. Auth recovery
                # does not consume the business-retry budget.
                if refreshed or error.code != "UNAUTHORIZED":
                    raise
                refreshed = True
                self._refresh_token(seen_version)
                attempt -= 1
            except TransientError as error:
                if attempt >= self.max_retries:
                    raise
                self._sleep(self._backoff(attempt, error.retry_after))
            # UnknownOutcome, ValidationError, PermanentError propagate:
            # never blindly retry a write whose outcome we cannot know.

    # ------------------------------------------------------------------ #
    # public operations (same names as before)
    # ------------------------------------------------------------------ #
    def search_lead(self, email: str) -> Optional[dict[str, Any]]:
        def action() -> Optional[dict[str, Any]]:
            with self._lock:
                lead_id = self.email_index.get(email.lower())
                return dict(self.leads[lead_id]) if lead_id else None

        return self._call("search_lead", False, action)

    def find_by_external_id(self, external_id: str) -> Optional[dict[str, Any]]:
        def action() -> Optional[dict[str, Any]]:
            with self._lock:
                lead_id = self.external_index.get(external_id)
                return dict(self.leads[lead_id]) if lead_id else None

        return self._call("find_by_external_id", False, action)

    def create_lead(self, data: dict[str, Any], external_id: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            with self._lock:
                # CRM-side idempotency: same external ID -> return the original.
                existing_id = self.external_index.get(external_id)
                if existing_id:
                    return dict(self.leads[existing_id])

                # Business duplicate: same email, different operation.
                email_key = data["email"].lower()
                if email_key in self.email_index:
                    raise PermanentError(
                        f"Lead already exists: {self.email_index[email_key]}",
                        code="DUPLICATE_LEAD",
                    )

                lead_id = str(uuid.uuid4())
                lead = {"lead_id": lead_id, **data, "status": "NEW"}
                self.leads[lead_id] = lead
                self.email_index[email_key] = lead_id
                self.external_index[external_id] = lead_id
                return dict(lead)

        return self._call("create_lead", True, action)

    def get_lead(self, lead_id: str) -> Optional[dict[str, Any]]:
        def action() -> Optional[dict[str, Any]]:
            with self._lock:
                lead = self.leads.get(lead_id)
                return dict(lead) if lead else None

        return self._call("get_lead", False, action)

    def update_lead(self, lead_id: str, updates: dict[str, Any]) -> Optional[dict[str, Any]]:
        for field in updates:
            if field not in ALLOWED_UPDATE_FIELDS:
                raise ValidationError(f"Field cannot be updated: {field}", code="FIELD_NOT_UPDATABLE")

        def action() -> Optional[dict[str, Any]]:
            with self._lock:
                lead = self.leads.get(lead_id)
                if not lead:
                    return None
                for field, value in updates.items():
                    if value is not None:
                        lead[field] = value
                return dict(lead)

        return self._call("update_lead", True, action)

    def update_status(self, lead_id: str, status: str) -> Optional[dict[str, Any]]:
        def action() -> Optional[dict[str, Any]]:
            with self._lock:
                lead = self.leads.get(lead_id)
                if not lead:
                    return None
                lead["status"] = status
                return dict(lead)

        return self._call("update_status", True, action)