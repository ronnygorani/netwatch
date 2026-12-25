import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.auth import require_scope
from app.config import settings
from app.database import get_db
from app.job_recovery import recover_stuck_jobs
from app.models.api_key import ApiKey
from app.models.job import Job
from app.models.metric import Metric
from app.models.poller_heartbeat import PollerHeartbeat
from app.queue import enqueue_job
from app.schemas.heartbeat import HeartbeatCreate, HeartbeatResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/poller", tags=["poller"])

_SWEEP_RETRY = timedelta(minutes=15)


@router.post("/heartbeat", response_model=HeartbeatResponse, status_code=status.HTTP_201_CREATED)
def record_heartbeat(
    payload: HeartbeatCreate,
    db: Session = Depends(get_db),
    _key: ApiKey = Depends(require_scope("metrics:write")),
):
    heartbeat = db.get(PollerHeartbeat, payload.name)
    if heartbeat is None:
        heartbeat = PollerHeartbeat(name=payload.name)
        db.add(heartbeat)
    heartbeat.last_seen_at = datetime.now(UTC)
    heartbeat.devices_polled = payload.devices_polled
    heartbeat.failures = payload.failures
    heartbeat.cycle_seconds = payload.cycle_seconds
    heartbeat.interval_seconds = payload.interval_seconds

    # Retention rides the heartbeat cadence: one bounded, indexed DELETE per
    # cycle instead of a scheduler we don't have yet (FM-D4; revisit at P6 jobs).
    if settings.metric_retention_days > 0:
        cutoff = datetime.now(UTC) - timedelta(days=settings.metric_retention_days)
        db.query(Metric).filter(Metric.collected_at < cutoff).delete()

    # Before scheduling: a stuck sweep would otherwise block every later one (FM-A11).
    recover_stuck_jobs(db)
    queued_backup = _maybe_schedule_backup(db)

    db.commit()
    if queued_backup is not None:
        # Best effort: the heartbeat is a liveness signal and must not fail
        # because the queue is unavailable. An undelivered job expires and a later
        # heartbeat schedules a fresh one.
        try:
            enqueue_job(queued_backup)
        except Exception:
            logger.warning("Could not enqueue scheduled backup job %s", queued_backup)
    db.refresh(heartbeat)
    return heartbeat


def _maybe_schedule_backup(db: Session) -> int | None:
    """Queue a config snapshot sweep when one is due.

    Same piggyback pattern as retention: the heartbeat is a reliable tick, so
    periodic work rides it rather than requiring a scheduler.

    Measured from the last attempt, not the newest backup row (backups are
    change-only, FM-A10) and not the last success (an unreachable network would
    then be retried on every heartbeat).
    """
    if settings.backup_interval_hours <= 0:
        return None
    interval = timedelta(hours=settings.backup_interval_hours)
    recent = (
        db.query(Job)
        # started_at is null on a job lost before any worker saw it: not an attempt.
        .filter(
            Job.type == "config_backup",
            Job.finished_at.isnot(None),
            Job.started_at.isnot(None),
        )
        .order_by(Job.id.desc())
        .limit(50)
    )
    # A backup of hand-picked devices is not a sweep.
    last_sweep = next((j for j in recent if not (j.params or {}).get("device_ids")), None)
    if last_sweep is not None:
        wait = interval if last_sweep.status == "succeeded" else min(interval, _SWEEP_RETRY)
        if last_sweep.finished_at.replace(tzinfo=UTC) > datetime.now(UTC) - wait:
            return None
    # Avoid piling up duplicates if the worker is down or slow.
    pending = (
        db.query(Job)
        .filter(Job.type == "config_backup", Job.status.in_(("queued", "running")))
        .first()
    )
    if pending is not None:
        return None
    job = Job(type="config_backup", params={}, requested_by="scheduler")
    db.add(job)
    db.flush()
    return job.id


@router.get("/status", response_model=list[HeartbeatResponse])
def poller_status(db: Session = Depends(get_db)):
    return db.query(PollerHeartbeat).order_by(PollerHeartbeat.name).all()
