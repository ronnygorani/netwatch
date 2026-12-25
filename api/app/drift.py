"""Detect config changes and classify them against the change workflow."""

import difflib
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.config import settings
from app.models.change import Change
from app.models.config_backup import ConfigBackup
from app.models.device import Device
from app.models.drift import DriftEvent

# "executing" is required: the post-change snapshot is taken inside the job,
# before the change reaches a terminal status.
EXECUTION_STATUSES = ("executing", "succeeded", "failed", "rolled_back", "needs_attention")

_CANDIDATE_LIMIT = 200


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def coverage(db: Session) -> dict:
    """Whether drift detection is actually looking. Zero drift means nothing without it."""
    now = datetime.now(UTC)
    interval = settings.backup_interval_hours
    devices = db.query(Device).filter(Device.is_active.is_(True)).order_by(Device.hostname).all()
    # Two missed sweeps, so one slow run does not raise an alarm. A device never
    # checked is measured from when it was added.
    cutoff = now - timedelta(hours=interval * 2)
    overdue = [d for d in devices if _aware(d.config_checked_at or d.created_at) < cutoff]
    if interval <= 0:
        state = "disabled"
    elif not devices:
        state = "no_devices"
    else:
        state = "stale" if overdue else "ok"
    return {
        "state": state,
        "interval_hours": interval,
        "devices": len(devices),
        "overdue": [
            {"hostname": d.hostname, "last_checked_at": d.config_checked_at} for d in overdue
        ]
        if interval > 0
        else [],
        "open_unauthorized": db.query(DriftEvent)
        .filter(DriftEvent.status == "open", DriftEvent.classification == "unauthorized")
        .count(),
    }


def build_diff(previous: str, current: str) -> str:
    return "".join(
        difflib.unified_diff(
            previous.splitlines(keepends=True),
            current.splitlines(keepends=True),
            fromfile="previous",
            tofile="current",
        )
    )


def find_explaining_change(
    db: Session, device: Device, detected_at: datetime, ignore_change_id: int | None = None
) -> Change | None:
    window_start = detected_at - timedelta(minutes=settings.drift_correlation_minutes)
    # device_ids is JSON; array containment is not portable across SQLite and
    # Postgres, so the recent slice is filtered here.
    recent = (
        db.query(Change)
        .filter(Change.status.in_(EXECUTION_STATUSES))
        .order_by(Change.id.desc())
        .limit(_CANDIDATE_LIMIT)
        .all()
    )
    for change in recent:
        if change.id == ignore_change_id or device.id not in (change.device_ids or []):
            continue
        # executed_at is not stamped until the end, and approval may be days old.
        if change.status == "executing":
            return change
        stamp = change.executed_at or change.approved_at
        if stamp is not None and _aware(stamp) >= window_start:
            return change
    return None


def record(
    db: Session,
    device: Device,
    previous: ConfigBackup,
    current: ConfigBackup,
    ignore_change_id: int | None = None,
) -> DriftEvent:
    """Create a drift event for a config change. Caller commits."""
    detected_at = datetime.now(UTC)
    change = find_explaining_change(db, device, detected_at, ignore_change_id)
    event = DriftEvent(
        device_id=device.id,
        detected_at=detected_at,
        previous_backup_id=previous.id,
        current_backup_id=current.id,
        previous_hash=previous.content_hash,
        current_hash=current.content_hash,
        diff=build_diff(previous.content, current.content),
        classification="authorized" if change else "unauthorized",
        change_id=change.id if change else None,
    )
    if change is not None:
        # Already reviewed in the workflow, so "open" means nobody has explained it.
        event.status = "acknowledged"
        event.acknowledged_by = "change-workflow"
        event.acknowledged_at = detected_at
        event.note = f"Explained by change {change.id}: {change.title}"
    else:
        event.status = "open"
    db.add(event)
    return event
