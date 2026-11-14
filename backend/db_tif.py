"""
db_tif.py — Time-In-Force job helpers.
"""
from db_base import get_db
from db_models import TIFJob


def get_pending_tif_jobs():
    with get_db() as db:
        return db.query(TIFJob).filter(TIFJob.is_executed == 0).all()


def mark_tif_executed(job_id: int):
    with get_db() as db:
        job = db.query(TIFJob).filter(TIFJob.id == job_id).first()
        if job:
            job.is_executed = 1


def create_tif_job(order_id: int, expiry_at: str, fallback_action: str) -> int:
    with get_db() as db:
        job = TIFJob(order_id=order_id, expiry_at=expiry_at, fallback_action=fallback_action)
        db.add(job)
        db.flush()
        return job.id
