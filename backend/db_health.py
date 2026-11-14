"""
db_health.py — Health snapshot helpers.
"""
import json
from typing import List

from db_base import get_db
from db_models import HealthSnapshot


def save_health_snapshot(
    score: int,
    critical_count: int,
    warning_count: int,
    issues: list,
) -> None:
    """Persists a single health data point. Called every 15 min by the monitor loop."""
    with get_db() as db:
        db.add(HealthSnapshot(
            score=score,
            critical_count=critical_count,
            warning_count=warning_count,
            issues_json=json.dumps(issues),
        ))


def get_health_trend(limit: int = 96) -> list:
    """
    Returns the last `limit` health snapshots oldest-first as plain dicts.
    Default 96 = 24 hours at 15-minute intervals.
    """
    with get_db() as db:
        rows = (db.query(HealthSnapshot)
                  .order_by(HealthSnapshot.id.desc())
                  .limit(limit)
                  .all())
        rows = list(reversed(rows))
        return [
            {
                "snapshot_at":    r.snapshot_at,
                "score":          r.score,
                "critical_count": r.critical_count,
                "warning_count":  r.warning_count,
                "issues":         json.loads(r.issues_json or "[]"),
            }
            for r in rows
        ]
