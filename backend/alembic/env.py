"""
Alembic environment — wired to database.py's Base metadata and engine.

Usage:
  Generate a new migration after schema changes:
    alembic revision --autogenerate -m "description"

  Apply all pending migrations:
    alembic upgrade head

  First-time setup on existing DB (mark current schema as applied):
    alembic stamp head

  Downgrade one step:
    alembic downgrade -1
"""
import os
import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import pool
from alembic import context

# ── Make sure backend/ is on the path so database.py can be imported ─────────
_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ── Load .env so DATABASE_PATH is populated before importing settings ─────────
from dotenv import load_dotenv
load_dotenv(_BACKEND_DIR / ".env")

# ── Import the app's metadata and engine ──────────────────────────────────────
from database import Base, engine  # noqa: E402

config = context.config

# Set up logging from alembic.ini if a config file is present
# [2026-10-07] Skip when the host app has already configured logging: fileConfig()
# replaces the ROOT handlers, which silently killed the app's server.log file and
# console logging after every startup migration (no logs since 2026-10-06 18:53).
import logging as _logging
if config.config_file_name is not None and not _logging.getLogger().handlers:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Generate SQL script without a live DB connection."""
    url = str(engine.url)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,   # SQLite-safe ALTER TABLE via batch operations
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Apply migrations against the live database."""
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,   # SQLite-safe ALTER TABLE via batch operations
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
