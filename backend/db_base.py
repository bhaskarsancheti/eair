"""
db_base.py — Engine, session factory, Base, and shared helpers.

All other db_*.py modules import from here.
"""
import asyncio
import json
import uuid
import datetime
import os as _os
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional

from utils import to_d

from sqlalchemy import (
    create_engine, Column, Integer, String, Float, Numeric,
    Text, Index, event, or_, and_,
)
from sqlalchemy.orm import declarative_base, sessionmaker, Session

from config import settings
from metrics import db_write_errors_total

# ── Engine + WAL mode ─────────────────────────────────────────────────────────
_os.makedirs(_os.path.dirname(settings.DATABASE_PATH), exist_ok=True)

DATABASE_URL = f"sqlite:///{settings.DATABASE_PATH}"
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})


@event.listens_for(engine, "connect")
def set_wal_mode(dbapi_conn, _):
    dbapi_conn.execute("PRAGMA journal_mode=WAL")
    dbapi_conn.execute("PRAGMA synchronous=NORMAL")
    dbapi_conn.execute("PRAGMA busy_timeout=5000")
    dbapi_conn.execute("PRAGMA foreign_keys=ON")  # B7 — enforce referential integrity


SessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=engine, expire_on_commit=False
)
Base = declarative_base()


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="milliseconds")


@contextmanager
def get_db():
    db: Session = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        db_write_errors_total.inc()
        raise
    finally:
        db.close()

# ── Async write serialisation ─────────────────────────────────────────────────
# Single-writer lock for async paths — prevents SQLITE_BUSY under concurrent
# multi-broker writes. Sync functions (called from threads) use busy_timeout instead.
_db_write_lock: asyncio.Lock = None  # initialised lazily on first use


def init_write_lock() -> None:
    """Initialise the write lock inside the event loop.  Called from app_state.init_lock()."""
    global _db_write_lock
    _db_write_lock = asyncio.Lock()


def get_write_lock() -> asyncio.Lock:
    """Return the module-level asyncio write lock (must have been init'd via init_write_lock)."""
    global _db_write_lock
    if _db_write_lock is None:
        # Fallback: lazy-init in case called before init_lock (e.g. in tests)
        _db_write_lock = asyncio.Lock()
    return _db_write_lock
