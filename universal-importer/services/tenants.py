"""Tenant isolation helpers for users, targets and import jobs.

Deployments that do not need multi-tenancy can ignore this module: every
existing row keeps ``tenant_id = NULL`` and existing queries are unchanged.
When tenancy is enabled, call :func:`ensure_tenant_schema` from ``init_db()``,
assign a tenant id on user/resource creation, and add ``tenant_id = ?`` to
resource queries (see the integration notes).

Only fixed, validated SQL identifiers are interpolated; every value is passed
as a bound parameter. Resource kinds are resolved through a strict whitelist,
so caller-supplied strings can never become SQL.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .db_backend import init_schema, table_columns

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESOURCE_TABLES = {
    "user": "users",
    "users": "users",
    "target": "targets",
    "targets": "targets",
    "import_job": "import_jobs",
    "import_jobs": "import_jobs",
    "job": "import_jobs",
}
_TENANT_TABLES = ("users", "targets", "import_jobs")

_TENANTS_DDL = """CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
)"""


class TenantError(RuntimeError):
    """Base class for tenant configuration and data errors."""


class TenantExistsError(TenantError):
    """A tenant with the requested name already exists."""


class TenantAccessError(TenantError):
    """A user attempted to access a resource outside their tenant."""


def _validate_identifier(name: str, label: str = "identifier") -> str:
    if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
        raise TenantError(f"Invalid {label}")
    return name


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _column_names(conn: Any, table: str) -> set[str]:
    _validate_identifier(table, "table name")
    if isinstance(conn, sqlite3.Connection):
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return table_columns(table, conn)


def ensure_tenant_schema(conn: Any) -> None:
    """Create ``tenants`` and add ``tenant_id`` to existing resource tables.

    Safe to call on every startup. Tables that are not present are skipped, and
    the helper works with both the SQLite connection returned by ``app.db()``
    and the Postgres wrapper in ``services.db_backend``.
    """
    init_schema(_TENANTS_DDL, conn)
    for table in _TENANT_TABLES:
        _validate_identifier(table, "table name")
        if not _column_names(conn, table):  # table has not been created yet
            continue
        if "tenant_id" not in _column_names(conn, table):
            # Definition is fixed; identifiers come from the whitelist above.
            conn.execute(f"ALTER TABLE {table} ADD COLUMN tenant_id INTEGER")
        index_name = _validate_identifier("idx_" + table + "_tenant_id", "index name")
        conn.execute(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table} (tenant_id)")


def create_tenant(conn: Any, name: str) -> dict[str, Any]:
    """Insert a tenant and return ``{"id", "name", "created_at"}``."""
    if not isinstance(name, str):
        raise TenantError("Tenant name must be a string")
    clean = name.strip()
    if not clean or len(clean) > 120 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in clean):
        raise TenantError("Tenant name must be 1-120 characters without control characters")
    created_at = _now()
    try:
        cursor = conn.execute(
            "INSERT INTO tenants (name, created_at) VALUES (?, ?)", (clean, created_at)
        )
    except Exception as exc:
        message = str(exc).lower()
        if "unique" in message or "duplicate" in message:
            raise TenantExistsError(f"Tenant already exists: {clean}") from exc
        raise TenantError(f"Could not create tenant: {exc}") from exc
    return {"id": int(cursor.lastrowid), "name": clean, "created_at": created_at}


def _row_value(row: Any, key: str, index: int) -> Any:
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return row[index]


def _positive_id(value: Any, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise TenantError(f"{label} must be a positive integer")
    return value


def tenant_for_user(conn: Any, user_id: int) -> int | None:
    """Return the user's ``tenant_id``, ``None`` if unassigned.

    Raises :class:`TenantError` for an unknown user so callers cannot confuse
    "no such user" with "no tenant assigned".
    """
    uid = _positive_id(user_id, "user_id")
    row = conn.execute("SELECT tenant_id FROM users WHERE id = ?", (uid,)).fetchone()
    if row is None:
        raise TenantError(f"Unknown user id: {uid}")
    value = _row_value(row, "tenant_id", 0)
    return None if value is None else int(value)


def _resource_table(resource_kind: str) -> str:
    if not isinstance(resource_kind, str):
        raise TenantError("Unknown resource kind")
    table = _RESOURCE_TABLES.get(resource_kind.strip().lower())
    if table is None:
        raise TenantError(f"Unknown resource kind: {resource_kind}")
    return _validate_identifier(table, "resource table")


def assert_tenant_access(
    conn: Any,
    user_id: int,
    resource_kind: str,
    resource_id: int,
) -> bool:
    """Return ``True`` when the user may see the resource, else raise.

    Missing users/resources, unassigned tenants (NULL) and cross-tenant ids are
    all denied. Unknown ``resource_kind`` values are a programming/configuration
    error and raise :class:`TenantError`.
    """
    table = _resource_table(resource_kind)
    uid = _positive_id(user_id, "user_id")
    rid = _positive_id(resource_id, "resource_id")

    tenant_id = tenant_for_user(conn, uid)
    if tenant_id is None:
        raise TenantAccessError(f"User {uid} has no tenant assigned")

    row = conn.execute(f"SELECT tenant_id FROM {table} WHERE id = ?", (rid,)).fetchone()
    if row is None:
        raise TenantAccessError(f"{resource_kind} {rid} does not exist")
    resource_tenant = _row_value(row, "tenant_id", 0)
    if resource_tenant is None or int(resource_tenant) != tenant_id:
        raise TenantAccessError(f"{resource_kind} {rid} is outside the user's tenant")
    return True


def can_access_tenant_resource(
    conn: Any,
    user_id: int,
    resource_kind: str,
    resource_id: int,
) -> bool:
    """Boolean wrapper around :func:`assert_tenant_access` for request guards."""
    try:
        return assert_tenant_access(conn, user_id, resource_kind, resource_id)
    except TenantAccessError:
        return False
