"""
Configuration and secrets.

Rules:
  * No credentials in source code or committed files.
  * Secrets are read through a SecretsProvider, so the environment-variable
    implementation below can be swapped for AWS Secrets Manager / Vault / GCP
    Secret Manager without touching callers.
  * Credentials are scoped per tenant. Never use a global CRM credential.
  * Secret fields are excluded from repr(), so accidentally logging a config
    object does not leak them.

Environment variables (tenant id is upper-cased, non-alphanumerics -> '_'):

    CRM_DB_PATH                         default: crm_state.db
    CRM_LOG_LEVEL                       default: INFO
    CRM_DEFAULT_TENANT                  default: default
    CRM_CONNECT_TIMEOUT_SECONDS         default: 3
    CRM_READ_TIMEOUT_SECONDS            default: 8
    CRM_MAX_RETRIES                     default: 3
    CRM_IDEMPOTENCY_LEASE_SECONDS       default: 60

    CRM_<TENANT>_INSTANCE_URL           e.g. https://acme.my.salesforce.com
    CRM_<TENANT>_CLIENT_ID              (secret)
    CRM_<TENANT>_CLIENT_SECRET          (secret)
    CRM_<TENANT>_REFRESH_TOKEN          (secret)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional, Protocol
from dotenv import load_dotenv
load_dotenv()

from errors import PermanentError


class SecretsProvider(Protocol):
    def get(self, name: str) -> Optional[str]: ...


class EnvSecretsProvider:
    """Reads secrets from environment variables. Fine for dev; use a managed
    secrets store in production (with a short-TTL cache to support rotation)."""

    def get(self, name: str) -> Optional[str]:
        value = os.environ.get(name)
        return value if value else None


@dataclass(frozen=True)
class Settings:
    mysql_host: str
    mysql_port: int
    mysql_user: str
    mysql_password: str
    mysql_database: str
    mysql_pool_size: int
    db_path: str = "crm_state.db"
    log_level: str = "INFO"
    default_tenant_id: str = "default"
    connect_timeout_seconds: float = 3.0
    read_timeout_seconds: float = 8.0
    max_retries: int = 3
    idempotency_lease_seconds: int = 60


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        db_path=os.environ.get("CRM_DB_PATH", "crm_state.db"),
        default_tenant_id=os.environ.get("CRM_DEFAULT_TENANT", "default"),
        connect_timeout_seconds=float(os.environ.get("CRM_CONNECT_TIMEOUT_SECONDS", "3")),
        read_timeout_seconds=float(os.environ.get("CRM_READ_TIMEOUT_SECONDS", "8")),
        max_retries=int(os.environ.get("CRM_MAX_RETRIES", "3")),
        idempotency_lease_seconds=int(os.environ.get("CRM_IDEMPOTENCY_LEASE_SECONDS", "60")),
        mysql_host=str(os.environ.get("CRM_MYSQL_HOST", "127.0.0.1")),
        mysql_port=int(os.environ.get("CRM_MYSQL_PORT", "3306")),
        mysql_user=str(os.environ.get("CRM_MYSQL_USER")),
        mysql_password=str(os.environ.get("CRM_MYSQL_PASSWORD")),
        mysql_database=str(os.environ.get("CRM_MYSQL_DATABASE")),
        mysql_pool_size=int(os.environ.get("CRM_MYSQL_POOL_SIZE", "5")),
    )


@dataclass(frozen=True)
class TenantCRMConfig:
    tenant_id: str
    instance_url: str
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)


def _env_prefix(tenant_id: str) -> str:
    return "CRM_" + re.sub(r"[^A-Za-z0-9]", "_", tenant_id).upper()


def get_tenant_crm_config(
    tenant_id: str, provider: Optional[SecretsProvider] = None
) -> TenantCRMConfig:
    """
    Fetch credentials for ONE tenant. Intentionally not cached here: with a
    remote secrets store, wrap the provider in a short-TTL cache so rotated
    credentials are picked up without a redeploy.
    """
    provider = provider or EnvSecretsProvider()
    prefix = _env_prefix(tenant_id)

    names = {
        "instance_url": f"{prefix}_INSTANCE_URL",
        "client_id": f"{prefix}_CLIENT_ID",
        "client_secret": f"{prefix}_CLIENT_SECRET",
        "refresh_token": f"{prefix}_REFRESH_TOKEN",
    }
    values = {key: provider.get(name) for key, name in names.items()}

    missing = [names[k] for k, v in values.items() if not v]
    if missing:
        # Report variable NAMES only, never values.
        raise PermanentError(
            f"Missing CRM configuration for tenant '{tenant_id}': {', '.join(missing)}",
            code="CONFIG_MISSING",
        )

    return TenantCRMConfig(tenant_id=tenant_id, **values)  # type: ignore[arg-type]