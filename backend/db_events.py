"""
db_events.py — Event log helpers: log_event, get_recent_logs, query_logs,
               auto_purge_event_log.
"""
import json
import datetime
from typing import Optional

from db_base import get_db
from db_models import EventLog, _EVENT_LOG_RETENTION_DAYS


def log_event(trade_id: Optional[int], event_type: str, payload: dict = None):
    with get_db() as db:
        db.add(EventLog(
            trade_id=trade_id,
            event_type=event_type,
            payload=json.dumps(payload) if payload else None,
        ))


def get_recent_logs(limit: int = 200):
    """Returns logs as plain dicts so callers work outside the DB session."""
    with get_db() as db:
        rows = db.query(EventLog).order_by(EventLog.id.desc()).limit(limit).all()
        return [
            {
                "id":         r.id,
                "trade_id":   r.trade_id,
                "event_type": r.event_type,
                "payload":    r.payload,
                "logged_at":  str(r.logged_at),
            }
            for r in rows
        ]


def query_logs(
    trade_id:   Optional[int] = None,
    event_type: Optional[str] = None,
    since:      Optional[str] = None,
    until:      Optional[str] = None,
    limit:      int = 200,
    hard_cap:   int = 1000,
) -> list:
    """
    Queryable audit trail.  All parameters are optional; unset means no filter.

    `until` (added 2026-07-27) closes the window so a single calendar day can be
    pulled: since="2026-07-27", until="2026-07-28". `hard_cap` lets the TSV export
    path raise the ceiling above the UI's 1000 — diagnosing a morning-long feed
    storm needs thousands of rows, and a silently truncated export is worse than
    no export (two consecutive investigations were handed exactly 199 rows with
    no indication anything had been cut).
    """
    limit = min(limit, max(hard_cap, 1))
    with get_db() as db:
        q = db.query(EventLog).order_by(EventLog.id.desc())
        if trade_id is not None:
            q = q.filter(EventLog.trade_id == trade_id)
        if event_type:
            q = q.filter(EventLog.event_type.ilike(f"%{event_type}%"))
        if since:
            q = q.filter(EventLog.logged_at >= since)
        if until:
            q = q.filter(EventLog.logged_at <= until)
        rows = q.limit(limit).all()
        return [
            {
                "id":         r.id,
                "trade_id":   r.trade_id,
                "event_type": r.event_type,
                "payload":    r.payload,
                "logged_at":  str(r.logged_at),
            }
            for r in rows
        ]


def auto_purge_event_log(days_to_keep: int = _EVENT_LOG_RETENTION_DAYS) -> int:
    """Delete EventLog rows older than *days_to_keep* calendar days.

    Called from auto_clear_previous_day_trades() on startup and from the
    nightly maintenance task.  Returns the number of rows deleted.
    """
    import datetime as _dt
    cutoff = (_dt.date.today() - _dt.timedelta(days=days_to_keep)).isoformat()
    with get_db() as db:
        deleted = (
            db.query(EventLog)
            .filter(EventLog.logged_at < cutoff)
            .delete(synchronize_session=False)
        )
        return deleted
