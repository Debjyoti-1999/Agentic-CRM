from __future__ import annotations

import hashlib
import json
import time
from contextlib import contextmanager
from dataclasses import dataclass
from queue import Queue
from typing import Any, Callable, Iterator, Optional
from config import get_settings

import pymysql
import pymysql.cursors
from pymysql.err import IntegrityError

from errors import (
    AuthError,
    CRMError,
    TransientError,
    UnknownOutcome,
    ValidationError,
    rebuild_error,
)

MYSQL_SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency_records (
    tenant_id            VARCHAR(128) NOT NULL,
    idempotency_key      VARCHAR(255) NOT NULL,
    operation            VARCHAR(128) NOT NULL,
    request_hash         CHAR(64) NOT NULL,
    status               ENUM(
        'IN_PROGRESS',
        'SUCCEEDED',
        'FAILED_RETRYABLE',
        'FAILED_PERMANENT',
        'UNKNOWN'
    ) NOT NULL,
    attempt_count        INT NOT NULL DEFAULT 0,
    external_id          VARCHAR(255) NULL,
    result_json          LONGTEXT NULL,
    last_error_category  VARCHAR(64) NULL,
    last_error_code      VARCHAR(128) NULL,
    last_error_message   VARCHAR(500) NULL,
    lease_expires_at     DOUBLE NULL,
    created_at           DOUBLE NOT NULL,
    updated_at           DOUBLE NOT NULL,
    PRIMARY KEY (tenant_id, idempotency_key),
    INDEX idx_idem_status (status, updated_at),
    INDEX idx_idem_external (tenant_id, external_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# begin() outcomes
NEW = "NEW"                        # we own it; first execution
RETRY = "RETRY"                    # previous attempt failed safely; execute again
RECONCILE = "RECONCILE"            # outcome unknown; look up before executing
REPLAY = "REPLAY"                  # already succeeded; return stored result
REPLAY_FAILURE = "REPLAY_FAILURE"  # permanently failed before; return stored error
IN_PROGRESS = "IN_PROGRESS"        # another caller holds a live lease
CONFLICT = "CONFLICT"              # same key, different request



settings = get_settings()


@dataclass
class BeginResult:
    state: str
    attempt_count: int = 0
    result: Optional[dict[str, Any]] = None
    error: Optional[CRMError] = None


@dataclass(frozen=True)
class MySQLConfig:
    host: str = getattr(settings, "mysql_host"),
    port: int = getattr(settings, "mysql_port"),
    user: str = getattr(settings, "mysql_user"),
    password: str = getattr(settings, "mysql_password"),
    database: str = getattr(settings, "mysql_database"),
    connect_timeout: int = 10
    pool_size: int = getattr(settings, "mysql_pool_size")


class SimpleMySQLPool:
    def __init__(self, config: MySQLConfig) -> None:
        self.config = config
        self._pool: Queue[pymysql.connections.Connection] = Queue(maxsize=config.pool_size)
        for _ in range(config.pool_size):
            self._pool.put(self._create_conn())

    def _create_conn(self) -> pymysql.connections.Connection:
        return pymysql.connect(
            host=self.config.host,
            port=self.config.port,
            user=self.config.user,
            password=self.config.password,
            database=self.config.database,
            connect_timeout=self.config.connect_timeout,
            charset="utf8mb4",
            autocommit=False,
            cursorclass=pymysql.cursors.DictCursor,
        )

    def ping(self) -> None:
        with self.transaction() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()

    @contextmanager
    def transaction(self) -> Iterator[pymysql.cursors.DictCursor]:
        conn = self._pool.get()
        try:
            conn.ping(reconnect=True)
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            self._pool.put(conn)

    def close_all(self) -> None:
        while not self._pool.empty():
            conn = self._pool.get_nowait()
            conn.close()


def request_fingerprint(operation: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"operation": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class IdempotencyStore:
    def __init__(self, pool: SimpleMySQLPool, lease_seconds: int = 60) -> None:
        self._pool = pool
        self.lease_seconds = lease_seconds

    @contextmanager
    def _tx(self) -> Iterator[pymysql.cursors.DictCursor]:
        with self._pool.transaction() as cur:
            yield cur

    # ------------------------------------------------------------------ #
    # state transitions
    # ------------------------------------------------------------------ #
    def begin(
        self, tenant_id: str, key: str, operation: str, payload: dict[str, Any]
    ) -> BeginResult:
        fingerprint = request_fingerprint(operation, payload)
        now = time.time()
        lease = now + self.lease_seconds

        with self._tx() as cur:
            cur.execute(
                """SELECT * FROM idempotency_records
                   WHERE tenant_id=%s AND idempotency_key=%s
                   FOR UPDATE""",
                (tenant_id, key),
            )
            row = cur.fetchone()

            if row is None:
                try:
                    cur.execute(
                        """INSERT INTO idempotency_records
                           (tenant_id, idempotency_key, operation, request_hash, status,
                            attempt_count, lease_expires_at, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,'IN_PROGRESS',1,%s,%s,%s)""",
                        (tenant_id, key, operation, fingerprint, lease, now, now),
                    )
                    return BeginResult(NEW, attempt_count=1)
                except IntegrityError:
                    # Another transaction inserted concurrently; lock and re-read.
                    cur.execute(
                        """SELECT * FROM idempotency_records
                           WHERE tenant_id=%s AND idempotency_key=%s
                           FOR UPDATE""",
                        (tenant_id, key),
                    )
                    row = cur.fetchone()
                    assert row is not None

            if row["request_hash"] != fingerprint:
                return BeginResult(CONFLICT)

            status = row["status"]

            if status == "SUCCEEDED":
                return BeginResult(REPLAY, result=json.loads(row["result_json"] or "{}"))

            if status == "FAILED_PERMANENT":
                return BeginResult(
                    REPLAY_FAILURE,
                    error=rebuild_error(
                        row["last_error_category"] or "PERMANENT",
                        row["last_error_code"] or "PERMANENT",
                        row["last_error_message"] or "Operation previously failed.",
                    ),
                )

            if status == "IN_PROGRESS" and (row["lease_expires_at"] or 0) > now:
                return BeginResult(IN_PROGRESS)

            # Take over: FAILED_RETRYABLE, UNKNOWN, or an expired IN_PROGRESS lease.
            next_state = RETRY if status == "FAILED_RETRYABLE" else RECONCILE
            attempts = int(row["attempt_count"]) + 1
            cur.execute(
                """UPDATE idempotency_records
                   SET status='IN_PROGRESS', attempt_count=%s, lease_expires_at=%s, updated_at=%s
                   WHERE tenant_id=%s AND idempotency_key=%s""",
                (attempts, lease, now, tenant_id, key),
            )
            return BeginResult(next_state, attempt_count=attempts)

    def mark_succeeded(self, tenant_id: str, key: str, result: dict[str, Any]) -> None:
        external_id = result.get("lead_id") or result.get("id")
        now = time.time()
        with self._tx() as cur:
            cur.execute(
                """UPDATE idempotency_records
                   SET status='SUCCEEDED', external_id=%s, result_json=%s,
                       lease_expires_at=NULL, updated_at=%s,
                       last_error_category=NULL, last_error_code=NULL, last_error_message=NULL
                   WHERE tenant_id=%s AND idempotency_key=%s""",
                (
                    str(external_id) if external_id else None,
                    json.dumps(result),
                    now,
                    tenant_id,
                    key,
                ),
            )

    def mark_failed(self, tenant_id: str, key: str, error: CRMError) -> None:
        if isinstance(error, UnknownOutcome):
            status = "UNKNOWN"
        elif error.retryable or isinstance(error, AuthError):
            status = "FAILED_RETRYABLE"
        else:
            status = "FAILED_PERMANENT"
        now = time.time()
        with self._tx() as cur:
            cur.execute(
                """UPDATE idempotency_records
                   SET status=%s, lease_expires_at=NULL, updated_at=%s,
                       last_error_category=%s, last_error_code=%s, last_error_message=%s
                   WHERE tenant_id=%s AND idempotency_key=%s""",
                (status, now, error.category, error.code, error.message[:500], tenant_id, key),
            )

    # ------------------------------------------------------------------ #
    # inspection (debugging, reconciliation jobs)
    # ------------------------------------------------------------------ #
    def get(self, tenant_id: str, key: str) -> Optional[dict[str, Any]]:
        with self._tx() as cur:
            cur.execute(
                "SELECT * FROM idempotency_records WHERE tenant_id=%s AND idempotency_key=%s",
                (tenant_id, key),
            )
            return cur.fetchone()

    def list_unresolved(self, limit: int = 100) -> list[dict[str, Any]]:
        """Rows a background reconciler should look at: UNKNOWN, retryable
        failures, and IN_PROGRESS rows whose lease has expired (crashed workers)."""
        with self._tx() as cur:
            cur.execute(
                """SELECT * FROM idempotency_records
                   WHERE status IN ('UNKNOWN','FAILED_RETRYABLE')
                      OR (status='IN_PROGRESS' AND lease_expires_at < %s)
                   ORDER BY updated_at LIMIT %s""",
                (time.time(), limit),
            )
            return list(cur.fetchall())

    # ------------------------------------------------------------------ #
    # high-level wrapper used by crm_service.py
    # ------------------------------------------------------------------ #
    def run_idempotent(
        self,
        tenant_id: str,
        key: str,
        operation: str,
        payload: dict[str, Any],
        execute: Callable[[], dict[str, Any]],
        reconcile: Optional[Callable[[], Optional[dict[str, Any]]]] = None,
    ) -> dict[str, Any]:
        """
        Run `execute` at most once per (tenant, key), surviving retries,
        restarts and concurrent callers.
        """
        begin = self.begin(tenant_id, key, operation, payload)

        if begin.state == REPLAY:
            return {**(begin.result or {}), "idempotent_replay": True}
        if begin.state == REPLAY_FAILURE:
            assert begin.error is not None
            raise begin.error
        if begin.state == CONFLICT:
            raise ValidationError(
                "This idempotency_key was already used with different data. "
                "Use a new key for a different request.",
                code="IDEMPOTENCY_KEY_REUSED",
            )
        if begin.state == IN_PROGRESS:
            raise TransientError(
                "The same operation is still being processed. Retry shortly.",
                code="OPERATION_IN_PROGRESS",
                retry_after=2,
            )

        if begin.state == RECONCILE:
            if reconcile is None:
                err = UnknownOutcome(code="RECONCILE_UNAVAILABLE")
                self.mark_failed(tenant_id, key, err)
                raise err
            try:
                found = reconcile()
            except CRMError:
                err = UnknownOutcome(code="RECONCILE_FAILED")
                self.mark_failed(tenant_id, key, err)
                raise err
            if found is not None:
                self.mark_succeeded(tenant_id, key, found)
                return {**found, "idempotent_replay": True, "reconciled": True}

        try:
            result = execute()
        except CRMError as error:
            self.mark_failed(tenant_id, key, error)
            raise
        except Exception:
            self.mark_failed(tenant_id, key, UnknownOutcome(code="UNEXPECTED_ERROR"))
            raise

        self.mark_succeeded(tenant_id, key, result)
        return result


if __name__ == "__main__":
    pool = SimpleMySQLPool(MySQLConfig())
    try:
        pool.ping()
        with pool.transaction() as cur:
            cur.execute(MYSQL_SCHEMA)

        store = IdempotencyStore(pool=pool)

        def fake_execute() -> dict[str, Any]:
            return {"lead_id": "lead_101", "status": "CREATED"}

        def fake_reconcile() -> Optional[dict[str, Any]]:
            return {"lead_id": "lead_101", "status": "CREATED"}

        first = store.run_idempotent(
            tenant_id="tenant_1",
            key="idem-key-001",
            operation="create_lead",
            payload={"email": "test@example.com"},
            execute=fake_execute,
            reconcile=fake_reconcile,
        )
        second = store.run_idempotent(
            tenant_id="tenant_1",
            key="idem-key-001",
            operation="create_lead",
            payload={"email": "test@example.com"},
            execute=fake_execute,
            reconcile=fake_reconcile,
        )

        print("First call:", first)
        print("Second call (replay):", second)
    finally:
        pool.close_all()