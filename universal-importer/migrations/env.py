"""Alembic environment for Universal Importer.

Usage (after ``pip install alembic sqlalchemy``)::

    alembic stamp head              # baseline an existing app.py-created DB
    alembic revision -m "..."       # create a manual revision
    alembic upgrade head

The URL always comes from ``services.db_backend.database_url()``
(``DATABASE_URL`` / ``UI_DATABASE_URL``), not from alembic.ini.  SQLite is
resolved with the same helper the application uses, so relative file URLs are
relative to the project root.  Postgres URLs are normalised to the
``postgresql+psycopg://`` driver form (``pip install "psycopg[binary]"``).

Autogenerate
------------
``target_metadata`` is filled from the first available SQLAlchemy metadata
object in ``services.models`` / ``models`` / ``services.schema``.  app.py's
``SCHEMA`` is a plain SQL string, so until real ORM models exist autogenerate
has nothing to compare against; ``alembic revision -m`` still produces fully
usable manual migrations.  Add a ``metadata = sa.MetaData()`` module at one of
the paths above to enable ``alembic revision --autogenerate``.
"""
from __future__ import annotations

import importlib
import sys
from logging.config import fileConfig
from pathlib import Path

try:
    from alembic import context
except ImportError as exc:  # pragma: no cover - only reached if run without Alembic
    raise RuntimeError("Alembic is required: pip install alembic sqlalchemy") from exc

try:
    import sqlalchemy as sa
    from sqlalchemy import engine_from_config, pool
except ImportError as exc:  # pragma: no cover - only reached if run without SQLAlchemy
    raise RuntimeError("SQLAlchemy is required: pip install alembic sqlalchemy") from exc

# Make ``services`` importable when Alembic is launched from another directory.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from services import db_backend  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def _sqlalchemy_url() -> str:
    """Resolve the effective SQLAlchemy URL from the app's environment."""
    configured = db_backend.database_url()
    if db_backend.is_postgres() and configured:
        lower = configured.lower()
        for scheme in ("postgres://", "postgresql://", "postgresql+psycopg://", "pg://"):
            if lower.startswith(scheme):
                return "postgresql+psycopg://" + configured.split("://", 1)[1]
        return configured
    # No URL or a sqlite: URL: reuse db_backend's resolver verbatim so the
    # migration targets exactly the file app.py opens.
    target = db_backend._sqlite_target(configured)
    return "sqlite:///" + Path(target).as_posix()


def _load_target_metadata() -> sa.MetaData | None:
    """Return ORM metadata when available; otherwise None (manual revisions)."""
    for module_name in ("services.models", "models", "services.schema"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        metadata = getattr(module, "metadata", None)
        if isinstance(metadata, sa.MetaData):
            return metadata
    return None


target_metadata = _load_target_metadata()
database_url = _sqlalchemy_url()
# Alembic escapes '%' in set_main_option values itself; pass the raw URL.
config.set_main_option("sqlalchemy.url", database_url)


def run_migrations_offline() -> None:
    """Emit SQL to stdout (no DBAPI connection)."""
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations over a live SQLAlchemy connection."""
    section = config.get_section(config.config_ini_section, {})
    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        url=database_url,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
