"""Release jobs that will never finish, and whatever was waiting on them.

A job can be lost (broker restarted) or die mid-run (worker killed). Left alone it
stays queued or running forever, which strands its change and blocks the snapshot
scheduler (FM-A11).
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import audit
from app.config import settings
from app.models.change import Change
from app.models.job import Job

logger = logging.getLogger(__name__)

# The queue enforces the timeout itself; only a killed worker outlives it.
_RUNNING_GRACE_MINUTES = 5


def abandon(db: Session, job: Job, reason: str) -> None:
    """Fail a job and release its change. Caller holds the row and commits."""
    never_started = job.status == "queued"
    job.status = "failed"
    job.error = reason
    job.finished_at = datetime.now(UTC)

    change_id = (job.params or {}).get("change_id")
    change = db.get(Change, change_id) if change_id is not None else None
    if change is None:
        return

    if job.type == "preview_change" and change.preview_status == "pending":
        change.preview_status = "failed"
        change.preview_error = reason
    elif job.type == "execute_change" and change.status == "executing":
        # Never started means no device was touched, so it is safe to run again.
        change.status = "approved" if never_started else "needs_attention"
        change.result = {**(change.result or {}), "error": reason}
        audit.record(
            db,
            actor="netwatch",
            actor_type="service",
            action="change.released" if never_started else "change.needs_attention",
            resource=f"changes/{change.id}",
            detail={"job_id": job.id, "reason": reason},
        )


def abandon_undelivered(db: Session, job: Job, reason: str) -> None:
    """The broker refused the job. Leave it alone if a worker got it anyway."""
    db.refresh(job, with_for_update=True)
    if job.status == "queued":
        abandon(db, job, reason)
    db.commit()


def recover_stuck_jobs(db: Session) -> int:
    """Caller commits."""
    now = datetime.now(UTC)
    queued_cutoff = now - timedelta(minutes=settings.job_queue_expiry_minutes)
    running_cutoff = now - timedelta(minutes=settings.job_timeout_minutes + _RUNNING_GRACE_MINUTES)
    stuck = (
        db.query(Job)
        .filter(
            or_(
                and_(Job.status == "queued", Job.created_at < queued_cutoff),
                and_(Job.status == "running", Job.started_at < running_cutoff),
            )
        )
        .with_for_update(skip_locked=True)
        .all()
    )
    for job in stuck:
        logger.warning("Releasing stuck job %s (%s, %s)", job.id, job.type, job.status)
        reason = (
            "Never picked up by a worker"
            if job.status == "queued"
            else "Worker stopped before the job finished"
        )
        abandon(db, job, reason)
    if stuck:
        db.flush()
    return len(stuck)
