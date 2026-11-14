"""
db_exit.py — Exit Registry helpers.
"""
import datetime
import logging
from typing import Optional

from db_base import get_db
from db_models import ExitRegistry

_SUPPRESS_SECONDS_INTRADAY = 60
_EXIT_REGISTRY_MAX_AGE_SECONDS = 7 * 24 * 3600


def _next_session_preopen_iso(ref: datetime.datetime) -> str:
    """
    Return the ISO timestamp of the next NSE pre-open relative to ref.
    """
    candidate = ref.replace(hour=9, minute=0, second=0, microsecond=0)
    if ref >= candidate:
        candidate = candidate + datetime.timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate = candidate + datetime.timedelta(days=1)
    return candidate.isoformat(timespec="seconds")


def _compute_suppress_until(product: str, now_ist: Optional[datetime.datetime] = None) -> str:
    """
    Compute the ISO timestamp at which suppression ends for an exit.
    """
    if now_ist is None:
        now_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
    p = (product or "").upper()
    if p in ("CNC", "MTF"):
        return _next_session_preopen_iso(now_ist)
    secs = _SUPPRESS_SECONDS_INTRADAY
    return (now_ist + datetime.timedelta(seconds=secs)).isoformat(timespec="seconds")


def record_exit(
    tradingsymbol: str,
    broker:        str,
    product:       str,
    quantity:      int,
    source:        str,
    trade_id:      Optional[int] = None,
    trade_ref:     Optional[str] = None,
) -> Optional[int]:
    """
    Append a row to exit_registry. Returns the new row id (or None on error).
    """
    try:
        now_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        ts      = now_ist.isoformat(timespec="seconds")
        until   = _compute_suppress_until(product, now_ist)
        with get_db() as db:
            row = ExitRegistry(
                tradingsymbol  = (tradingsymbol or "").upper(),
                broker         = (broker or "zerodha").lower(),
                product        = (product or "CNC").upper(),
                quantity       = int(quantity or 0),
                exit_ts        = ts,
                suppress_until = until,
                source         = source,
                trade_id       = trade_id,
                trade_ref      = trade_ref,
                cleared        = 0,
            )
            db.add(row)
            db.flush()
            return row.id
    except Exception:
        logging.getLogger("database").warning(
            f"record_exit: failed to persist exit for {tradingsymbol} "
            f"({source}, qty={quantity})", exc_info=True
        )
        return None


def find_recent_exit(
    tradingsymbol: str,
    broker:        str,
    quantity:      Optional[int] = None,
) -> Optional[dict]:
    """
    Return the most recent un-cleared exit_registry row whose suppress_until is
    still in the future.
    """
    sym = (tradingsymbol or "").upper()
    brk = (broker or "zerodha").lower()
    now = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)) \
            .isoformat(timespec="seconds")
    with get_db() as db:
        q = db.query(ExitRegistry).filter(
            ExitRegistry.tradingsymbol == sym,
            ExitRegistry.broker        == brk,
            ExitRegistry.cleared       == 0,
            ExitRegistry.suppress_until > now,
        ).order_by(ExitRegistry.id.desc())
        row = q.first()
        if not row:
            return None
        if quantity is not None and row.quantity < int(quantity):
            return None
        return {
            "id":             row.id,
            "tradingsymbol":  row.tradingsymbol,
            "broker":         row.broker,
            "product":        row.product,
            "quantity":       row.quantity,
            "exit_ts":        row.exit_ts,
            "suppress_until": row.suppress_until,
            "source":         row.source,
            "trade_id":       row.trade_id,
            "trade_ref":      row.trade_ref,
        }


def clear_exit_registry_row(row_id: int) -> bool:
    """
    Mark an exit_registry row as cleared (used by Force Import).
    """
    try:
        with get_db() as db:
            row = db.query(ExitRegistry).filter(ExitRegistry.id == row_id).first()
            if not row:
                return False
            row.cleared = 1
            return True
    except Exception:
        return False


def clear_exit_registry_for_trade(trade_id: int, sources) -> int:
    """
    [2026-10-06 C2] Void the un-cleared exit_registry rows written for a trade's
    exit when that exit order was REJECTED/CANCELLED and the trade is being
    re-armed. Without this, drift/reconcile keep treating the still-open
    shares as "already exited, settling" and ignore them. Only rows whose
    `source` is in `sources` are touched — rows for earlier partial exits that
    really filled are left alone. Returns the number of rows cleared.
    """
    try:
        with get_db() as db:
            rows = db.query(ExitRegistry).filter(
                ExitRegistry.trade_id == trade_id,
                ExitRegistry.cleared  == 0,
                ExitRegistry.source.in_(list(sources)),
            ).all()
            for r in rows:
                r.cleared = 1
            return len(rows)
    except Exception:
        logging.getLogger("database").warning(
            f"clear_exit_registry_for_trade({trade_id}) failed", exc_info=True
        )
        return 0


def prune_old_exit_registry() -> int:
    """
    Delete exit_registry rows older than _EXIT_REGISTRY_MAX_AGE_SECONDS.
    Returns the number of rows deleted.  Called on startup.
    """
    try:
        cutoff = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
                  - datetime.timedelta(seconds=_EXIT_REGISTRY_MAX_AGE_SECONDS)
                  ).isoformat(timespec="seconds")
        with get_db() as db:
            rows = db.query(ExitRegistry).filter(ExitRegistry.exit_ts < cutoff).all()
            n = len(rows)
            for r in rows:
                db.delete(r)
            return n
    except Exception:
        return 0
