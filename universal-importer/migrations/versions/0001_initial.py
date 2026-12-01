"""Initial baseline: the schema app.py creates in init_db().

Revision ID: 0001
Revises:
Create Date: 2026-11-27

Existing databases created by app.py already contain these tables.  Run
``alembic stamp head`` on them instead of ``upgrade``; on a fresh database
``upgrade head`` creates the same schema (including the columns added by
app.py's ad-hoc migrations).  An inspector check keeps re-runs idempotent.
"""
from __future__ import annotations

try:
    from alembic import op
except ImportError:  # pragma: no cover - alembic only loads this module
    op = None
try:
    import sqlalchemy as sa
except ImportError:  # pragma: no cover - alembic only loads this module
    sa = None

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_EXTENSIONS_JSON = '[".xlsx",".xls",".csv",".tsv",".pdf",".txt"]'
_EXTENSIONS_SQL_DEFAULT = "'" + _EXTENSIONS_JSON + "'"

_TABLE_ORDER = (
    "targets",
    "templates",
    "import_jobs",
    "import_job_rows",
    "extension_tokens",
    "audit_logs",
    "demo_form_state",
    "ai_settings",
    "mapping_memory",
    "job_snapshots",
    "watch_config",
    "schedules",
    "users",
    "sessions",
    "integration_settings",
    "job_queue",
)


def _id_type():
    """BIGSERIAL on Postgres, rowid-alias INTEGER on SQLite."""
    return sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def _def(value: str):
    return sa.text(value)


def _table_exists(name: str) -> bool:
    """Inspector check keeps this baseline idempotent and Alembic-version neutral."""
    try:
        return bool(sa.inspect(op.get_bind()).has_table(name))
    except Exception:  # e.g. offline (--sql) mode has no inspectable connection
        return False


def _create_table(name: str, *columns) -> None:
    if not _table_exists(name):
        op.create_table(name, *columns)


def _drop_table(name: str) -> None:
    if _table_exists(name):
        op.drop_table(name)


def upgrade() -> None:
    if sa is None or op is None:
        raise RuntimeError("Alembic migrations require: pip install alembic sqlalchemy")

    _create_table(
        "targets",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("driver", sa.Text(), nullable=False, server_default=_def("'demo_form'")),
        sa.Column("target_url", sa.Text(), nullable=True),
        sa.Column("encrypted_api_key", sa.Text(), nullable=True),
        sa.Column("target_schema_json", sa.Text(), nullable=False, server_default=_def("'[]'")),
        sa.Column("target_config_json", sa.Text(), nullable=False, server_default=_def("'{}'")),
        sa.Column("is_active", sa.Integer(), nullable=False, server_default=_def("1")),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    _create_table(
        "templates",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("rules_text", sa.Text(), nullable=True),
        sa.Column("extra_instructions", sa.Text(), nullable=True),
        sa.Column("column_aliases_json", sa.Text(), nullable=False, server_default=_def("'{}'")),
        sa.Column("ai_provider", sa.Text(), nullable=False, server_default=_def("'local'")),
        sa.Column("ai_model", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    _create_table(
        "import_jobs",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("target_id", sa.Integer(), nullable=True),
        sa.Column("template_id", sa.Integer(), nullable=True),
        sa.Column("source_filename", sa.Text(), nullable=True),
        sa.Column("sheet_name", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=_def("'uploaded'")),
        sa.Column("ai_source", sa.Text(), nullable=True),
        sa.Column("column_mapping_json", sa.Text(), nullable=True),
        sa.Column("summary_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        # Columns added later by app.py's ad-hoc migrations.
        sa.Column("dedupe_key_json", sa.Text(), nullable=False, server_default=_def("'[]'")),
        sa.Column("dry_run", sa.Integer(), nullable=False, server_default=_def("0")),
        sa.Column("replay_of", sa.Integer(), nullable=True),
    )
    _create_table(
        "import_job_rows",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("import_job_id", sa.Integer(), nullable=False),
        sa.Column("source_row_number", sa.Integer(), nullable=False),
        sa.Column("raw_row_json", sa.Text(), nullable=False),
        sa.Column("mapped_payload_json", sa.Text(), nullable=True),
        sa.Column("skipped_fields_json", sa.Text(), nullable=True),
        sa.Column("matched_target_id", sa.Text(), nullable=True),
        sa.Column("skip_row", sa.Integer(), nullable=False, server_default=_def("0")),
        sa.Column("already_exists", sa.Integer(), nullable=False, server_default=_def("0")),
        sa.Column("needs_review", sa.Integer(), nullable=False, server_default=_def("0")),
        sa.Column("confidence", sa.Text(), nullable=False, server_default=_def("'high'")),
        sa.Column("anomaly_warning", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("override_note", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=_def("'pending'")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("validation_json", sa.Text(), nullable=False, server_default=_def("'{}'")),
        sa.UniqueConstraint("import_job_id", "source_row_number", name="uq_job_row_source"),
    )
    _create_table(
        "extension_tokens",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column("last_seen_at", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("token_hash", name="uq_extension_token_hash"),
    )
    _create_table(
        "audit_logs",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("import_job_id", sa.Integer(), nullable=True),
        sa.Column("row_id", sa.Integer(), nullable=True),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("prev_hash", sa.Text(), nullable=False, server_default=_def("''")),
        sa.Column("hash", sa.Text(), nullable=False, server_default=_def("''")),
    )
    _create_table(
        "demo_form_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("values_json", sa.Text(), nullable=False, server_default=_def("'[]'")),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_demo_form_state_one"),
    )
    _create_table(
        "ai_settings",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False, server_default=_def("''")),
    )
    _create_table(
        "mapping_memory",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("source_value", sa.Text(), nullable=False),
        sa.Column("target_field", sa.Text(), nullable=False),
        sa.Column("hits", sa.Integer(), nullable=False, server_default=_def("1")),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.UniqueConstraint(
            "target_id", "source_key", "source_value", "target_field",
            name="uq_mapping_memory_key",
        ),
    )
    _create_table(
        "job_snapshots",
        sa.Column("job_id", sa.Integer(), primary_key=True),
        sa.Column("snapshot_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    _create_table(
        "watch_config",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Integer(), nullable=False, server_default=_def("0")),
        sa.Column("folder", sa.Text(), nullable=False, server_default=_def("''")),
        sa.Column("interval_sec", sa.Integer(), nullable=False, server_default=_def("10")),
        sa.Column("extensions_json", sa.Text(), nullable=False, server_default=_def(_EXTENSIONS_SQL_DEFAULT)),
        sa.Column("recursive", sa.Integer(), nullable=False, server_default=_def("0")),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_watch_config_one"),
    )
    _create_table(
        "schedules",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("every_minutes", sa.Integer(), nullable=False, server_default=_def("60")),
        sa.Column("action", sa.Text(), nullable=False, server_default=_def("'watch'")),
        sa.Column("config_json", sa.Text(), nullable=False, server_default=_def("'{}'")),
        sa.Column("is_active", sa.Integer(), nullable=False, server_default=_def("1")),
        sa.Column("last_run_at", sa.Text(), nullable=True),
        sa.Column("next_run_at", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    _create_table(
        "users",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False, server_default=_def("'editor'")),
        sa.Column("is_active", sa.Integer(), nullable=False, server_default=_def("1")),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("username", name="uq_users_username"),
    )
    _create_table(
        "sessions",
        sa.Column("token_hash", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("csrf_hash", sa.Text(), nullable=False, server_default=_def("''")),
    )
    _create_table(
        "integration_settings",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("encrypted_config", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )
    _create_table(
        "job_queue",
        sa.Column("id", _id_type(), primary_key=True, autoincrement=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=_def("'queued'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=_def("0")),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("result_json", sa.Text(), nullable=False, server_default=_def("'{}'")),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text(), nullable=True),
    )

    # Same seed row app.py's SCHEMA inserts; harmless on an already-seeded DB.
    # _EXTENSIONS_JSON is a module constant (no single quotes), so inlining it is safe.
    seed_columns = "(id, enabled, folder, interval_sec, extensions_json, recursive, updated_at)"
    seed_values = f"(1, 0, '', 10, '{_EXTENSIONS_JSON}', 0, '')"
    if op.get_bind().dialect.name == "sqlite":
        op.execute(f"INSERT OR IGNORE INTO watch_config {seed_columns} VALUES {seed_values}")
    else:
        op.execute(
            f"INSERT INTO watch_config {seed_columns} VALUES {seed_values} "
            "ON CONFLICT (id) DO NOTHING"
        )


def downgrade() -> None:
    if op is None:
        raise RuntimeError("Alembic migrations require: pip install alembic sqlalchemy")
    for table in reversed(_TABLE_ORDER):
        _drop_table(table)
