"""
db_managed.py — Externally-managed symbol helpers.
"""
from typing import List, Optional

from db_base import get_db, _now
from db_models import ExternallyManagedSymbol


def mark_externally_managed(
    tradingsymbol: str,
    broker:        str,
    source:        str = "MANUAL_TAG",
    note:          Optional[str] = None,
) -> bool:
    """
    Idempotent tag.  Returns True if a new tag was created, False if it already existed.
    """
    sym = (tradingsymbol or "").upper()
    brk = (broker or "zerodha").lower()
    try:
        with get_db() as db:
            existing = db.query(ExternallyManagedSymbol).filter(
                ExternallyManagedSymbol.tradingsymbol == sym,
                ExternallyManagedSymbol.broker        == brk,
            ).first()
            if existing:
                # [FIX] User-initiated tags (INVESTMENT/PLEDGED) must overwrite
                # auto-tags (GHOST_DETECT/MANUAL_TAG) — otherwise clicking the
                # Investment checkbox on a drift-auto-tagged symbol is silently
                # ignored because the row already exists with a different source.
                if source in ("INVESTMENT", "PLEDGED") and existing.source not in ("INVESTMENT", "PLEDGED"):
                    existing.source = source
                    if note:
                        existing.note = note
                return False
            ts = _now()
            db.add(ExternallyManagedSymbol(
                tradingsymbol = sym,
                broker        = brk,
                marked_at     = ts,
                source        = source,
                note          = note,
            ))
            return True
    except Exception:
        return False


def unmark_externally_managed(tradingsymbol: str, broker: str) -> bool:
    """Remove a (symbol, broker) tag.  Returns True if a row was deleted."""
    sym = (tradingsymbol or "").upper()
    brk = (broker or "zerodha").lower()
    try:
        with get_db() as db:
            row = db.query(ExternallyManagedSymbol).filter(
                ExternallyManagedSymbol.tradingsymbol == sym,
                ExternallyManagedSymbol.broker        == brk,
            ).first()
            if not row:
                return False
            db.delete(row)
            return True
    except Exception:
        return False


def is_externally_managed(tradingsymbol: str, broker: str) -> bool:
    """Cheap lookup — does (symbol, broker) have an external-management tag?"""
    sym = (tradingsymbol or "").upper()
    brk = (broker or "zerodha").lower()
    try:
        with get_db() as db:
            return db.query(ExternallyManagedSymbol).filter(
                ExternallyManagedSymbol.tradingsymbol == sym,
                ExternallyManagedSymbol.broker        == brk,
            ).first() is not None
    except Exception:
        return False


def list_externally_managed() -> List[dict]:
    """Return every externally-managed tag as plain dicts."""
    try:
        with get_db() as db:
            rows = db.query(ExternallyManagedSymbol).order_by(
                ExternallyManagedSymbol.tradingsymbol.asc()
            ).all()
            return [{
                "id":            r.id,
                "tradingsymbol": r.tradingsymbol,
                "broker":        r.broker,
                "marked_at":     r.marked_at,
                "source":        r.source,
                "note":          r.note,
            } for r in rows]
    except Exception:
        return []
