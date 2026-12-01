"""Cancel/timeout columns for import jobs and the durable queue.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-27

``app.init_db()`` applies the same columns via ``migrate_add_column``, so
existing installations do not need to run Alembic to use cancellation.  This
revision keeps freshly migrated databases in sync with the runtime schema.
"""
from __future__ import annotations

try:
    from alembic import op
except ImportError:  # pragma: no cover - alembic only loads this module
    op = None
try:
    import sqlalchemy as sa
except ImportError:  # pragma: no cover
    sa = None

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_JOB_COLUMNS = (
    ("cancel_requested", sa.Integer() if sa else None, "0"),
    ("cancel_requested_at", sa.String() if sa else None, None),
    ("cancel_reason", sa.String() if sa else None, None),
    ("timeout_seconds", sa.Integer() if sa else None, "0"),
    ("started_at", sa.String() if sa else None, None),
    ("finished_at", sa.String() if sa else None, None),
)
_QUEUE_COLUMNS = (
    ("cancel_requested", sa.Integer() if sa else None, "0"),
    ("timeout_seconds", sa.Integer() if sa else None, "0"),
)


def _add(table: str, columns) -> None:
    if op is None or sa is None:
        return
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}
    for name, column_type, default in columns:
        if name in existing:
            continue
        kwargs = {"nullable": default is None}
        if default is not None:
            kwargs["server_default"] = default
        op.add_column(table, sa.Column(name, column_type, **kwargs))


def _drop(table: str, columns) -> None:
    if op is None or sa is None:
        return
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}
    for name, _, _ in columns:
        if name in existing:
            op.drop_column(table, name)


def upgrade() -> None:
    _add("import_jobs", _JOB_COLUMNS)
    _add("job_queue", _QUEUE_COLUMNS)


def downgrade() -> None:
    _drop("job_queue", _QUEUE_COLUMNS)
    _drop("import_jobs", _JOB_COLUMNS)
