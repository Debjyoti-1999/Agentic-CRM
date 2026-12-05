"""
Business logic layer.

Written from the call signatures in server.py (search_lead, create_lead,
get_lead, update_lead, update_status).

Responsibilities:
- business validation (meaning, not just shape)
- durable idempotency for create_lead via IdempotencyStore
- turning "None" from the client into explicit NOT_FOUND errors
- returning minimal results for writes, so the store never persists PII

Updates and status changes are naturally idempotent (setting the same values
twice gives the same state), so they do not need the store.
"""

from __future__ import annotations

from typing import Any, Optional

from crm_client import CRMClient
from errors import PermanentError, ValidationError
from store import IdempotencyStore


ALLOWED_STATUSES = {"NEW", "QUALIFIED", "CONTACTED", "CONVERTED", "LOST"}


def _not_found(lead_id: str) -> PermanentError:
    return PermanentError(f"No lead found with id {lead_id}.", code="LEAD_NOT_FOUND")


class CRMService:
    def __init__(
        self,
        store: IdempotencyStore,
        client: Optional[CRMClient] = None,
    ) -> None:
        if store is None:
            raise ValueError("IdempotencyStore must be initialized at startup and passed to CRMService.")
        self.client = client or CRMClient()
        self.store = store

    # ------------------------------------------------------------------ #
    def search_lead(self, email: str) -> dict[str, Any]:
        lead = self.client.search_lead(email)
        if lead is None:
            return {"success": True, "found": False, "lead": None}
        return {"success": True, "found": True, "lead": lead}

    # ------------------------------------------------------------------ #
    def create_lead(
        self,
        *,
        name: str,
        email: str,
        company: str,
        requirement: str,
        budget: int,
        idempotency_key: str,
        tenant_id: str = "default",
    ) -> dict[str, Any]:
        # --- business validation (add your own rules here) ---------------- #
        payload = {
            "name": name.strip(),
            "email": email.strip().lower(),
            "company": company.strip(),
            "requirement": requirement.strip(),
            "budget": budget,
        }
        empty = [k for k, v in payload.items() if isinstance(v, str) and not v]
        if empty:
            raise ValidationError(
                f"Required fields are empty: {', '.join(empty)}", code="MISSING_FIELDS"
            )

        # The CRM-side external ID is namespaced by tenant so two tenants can
        # never collide on the same idempotency key.
        external_id = f"{tenant_id}:{idempotency_key}"

        def minimal(lead: dict[str, Any]) -> dict[str, Any]:
            # IDs and status only: this dict is persisted in the idempotency store.
            return {"success": True, "lead_id": lead["lead_id"], "status": lead["status"]}

        def execute() -> dict[str, Any]:
            return minimal(self.client.create_lead(payload, external_id=external_id))

        def reconcile() -> Optional[dict[str, Any]]:
            found = self.client.find_by_external_id(external_id)
            return minimal(found) if found else None

        return self.store.run_idempotent(
            tenant_id,
            idempotency_key,
            "create_lead",
            payload,
            execute=execute,
            reconcile=reconcile,
        )

    # ------------------------------------------------------------------ #
    def get_lead(self, lead_id: str) -> dict[str, Any]:
        lead = self.client.get_lead(lead_id)
        if lead is None:
            raise _not_found(lead_id)
        return {"success": True, "lead": lead}

    def update_lead(self, lead_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        lead = self.client.update_lead(lead_id, updates)
        if lead is None:
            raise _not_found(lead_id)
        return {"success": True, "lead": lead}

    def update_status(self, lead_id: str, status: str) -> dict[str, Any]:
        if status not in ALLOWED_STATUSES:
            raise ValidationError(
                f"Status must be one of: {', '.join(sorted(ALLOWED_STATUSES))}",
                code="INVALID_STATUS",
            )
        lead = self.client.update_status(lead_id, status)
        if lead is None:
            raise _not_found(lead_id)
        return {"success": True, "lead": lead}