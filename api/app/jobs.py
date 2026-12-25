"""Job executors, run by the worker process.

Each executor receives a job id, does the work, and records the outcome.
An executor that finished but achieved nothing sets job.error. The dispatcher owns the state transitions so every job type gets identical
running/succeeded/failed bookkeeping.
"""

import hashlib
import logging
from datetime import UTC, datetime

from app import audit, drift
from app.database import SessionLocal
from app.device_push import NAPALM_DRIVERS, apply_config, connect, preview_config
from app.job_recovery import abandon
from app.models.change import Change
from app.models.config_backup import ConfigBackup
from app.models.device import Device
from app.models.job import Job

logger = logging.getLogger(__name__)


def _get_running_config(device: Device) -> str:
    conn = connect(device)
    try:
        return conn.get_config(retrieve="running")["running"]
    finally:
        conn.close()


def _backup_one(db, device: Device, before_change: int | None = None) -> str:
    """Fetch a device's config; store it if it changed, and record the drift.

    before_change: drift found just before a change runs is not that change's doing.
    """
    content = _get_running_config(device)
    device.config_checked_at = datetime.now(UTC)
    content_hash = hashlib.sha256(content.encode()).hexdigest()

    latest = (
        db.query(ConfigBackup)
        .filter(ConfigBackup.device_id == device.id)
        .order_by(ConfigBackup.taken_at.desc())
        .first()
    )
    if latest and latest.content_hash == content_hash:
        return "unchanged"

    backup = ConfigBackup(device_id=device.id, content_hash=content_hash, content=content)
    db.add(backup)
    if latest is None:
        return "backed_up"  # first snapshot is a baseline, not drift

    db.flush()
    event = drift.record(
        db, device, previous=latest, current=backup, ignore_change_id=before_change
    )
    return "drifted" if event.classification == "unauthorized" else "backed_up"


def execute_config_backup(db, job: Job) -> dict:
    device_ids = job.params.get("device_ids")
    query = db.query(Device).filter(Device.is_active.is_(True))
    if device_ids:
        query = query.filter(Device.id.in_(device_ids))
    devices = query.filter(Device.device_type.in_(NAPALM_DRIVERS)).all()

    outcomes = {"backed_up": 0, "unchanged": 0, "drifted": 0, "failed": 0}
    errors: dict[str, str] = {}
    for device in devices:
        try:
            outcomes[_backup_one(db, device)] += 1
        except Exception as exc:  # one device failing must not fail the batch
            outcomes["failed"] += 1
            errors[device.hostname] = str(exc)
            logger.warning("Backup failed for %s: %s", device.hostname, exc)

    db.commit()
    result = {"devices": len(devices), **outcomes}
    if errors:
        result["errors"] = errors
    if devices and outcomes["failed"] == len(devices):
        job.error = "Could not read the config of any device"
    return result


def _snippet_for(change: Change, device_id: int) -> str:
    # A template change must never fall back to its unrendered body.
    if change.rendered is not None:
        return change.rendered[str(device_id)]
    return change.config_snippet


def preview_change_job(db, job: Job) -> dict:
    change = db.get(Change, job.params["change_id"])
    if change is None:
        raise ValueError(f"Change {job.params['change_id']} not found")
    device_ids = list(dict.fromkeys(change.device_ids))
    devices = {d.id: d for d in db.query(Device).filter(Device.id.in_(device_ids))}

    preview: dict[str, dict] = {}
    failed: list[str] = []
    for device_id in device_ids:
        device = devices.get(device_id)
        name = device.hostname if device else f"device {device_id}"
        entry = {"hostname": name, "diff": None, "error": None}
        try:
            if device is None:
                raise ValueError("Device no longer exists")
            entry["diff"] = preview_config(device, _snippet_for(change, device_id))
        except Exception as exc:
            logger.warning("Preview of change %s failed on %s: %s", change.id, name, exc)
            entry["error"] = str(exc)
            failed.append(name)
        preview[str(device_id)] = entry

    db.refresh(change, with_for_update=True)
    if change.status == "proposed":
        change.preview = preview
        change.preview_status = "failed" if failed else "ready"
        change.preview_error = f"Preview failed on: {', '.join(failed)}" if failed else None
    db.commit()
    return {"change_id": change.id, "devices": len(device_ids), "failed": len(failed)}


def _snapshot(db, device: Device, before_change: int | None = None) -> None:
    try:
        _backup_one(db, device, before_change=before_change)
    except Exception as exc:
        logger.warning("Snapshot around a change failed for %s: %s", device.hostname, exc)


def _change_outcome(statuses: list[str]) -> str:
    bad = set(statuses) - {"applied", "no_change", "skipped"}
    if not bad:
        return "succeeded"
    if "applied" in statuses or "unverified" in bad:
        return "needs_attention"
    return "rolled_back" if "rolled_back" in bad else "failed"


def execute_change_job(db, job: Job) -> dict:
    """Run a change one device at a time, in the order given, stopping at the first problem."""
    change = db.get(Change, job.params["change_id"])
    if change is None:
        raise ValueError(f"Change {job.params['change_id']} not found")
    if change.status != "executing":
        raise ValueError(f"Change {change.id} is '{change.status}', not executing")

    device_ids = list(dict.fromkeys(change.device_ids))
    devices = {d.id: d for d in db.query(Device).filter(Device.id.in_(device_ids))}
    missing = [i for i in device_ids if i not in devices]

    statuses: list[str] = []
    diffs: dict[str, str] = {}
    outcomes: dict[str, str] = {}
    problem: dict = {"error": f"Devices no longer exist: {missing}"} if missing else {}

    for device_id in device_ids:
        device = devices.get(device_id)
        if device is None or problem:
            statuses.append("skipped")
            if device is not None:
                outcomes[device.hostname] = "skipped"
            continue

        _snapshot(db, device, before_change=change.id)
        try:
            result = apply_config(
                device, _snippet_for(change, device_id), change.preview[str(device_id)]["diff"]
            )
        except Exception as exc:
            logger.exception("Change %s failed on %s", change.id, device.hostname)
            result = {"status": "failed", "error": str(exc)}

        statuses.append(result["status"])
        outcomes[device.hostname] = result["status"]
        diffs[device.hostname] = result.get("diff", "")
        if result["status"] not in ("applied", "no_change"):
            problem = {"error_device": device.hostname, "error": result.get("error", "")}
        # Saved per device so a killed worker still leaves a record of what it did.
        change.diff = dict(diffs)
        change.result = {**problem, "devices": dict(outcomes)}
        db.commit()
        _snapshot(db, device)

    change.executed_at = datetime.now(UTC)
    change.status = "failed" if missing else _change_outcome(statuses)
    change.result = {**problem, "devices": outcomes}
    audit.record(
        db,
        actor=job.requested_by,
        actor_type="service",
        action=f"change.{change.status}",
        resource=f"changes/{change.id}",
        detail={"devices": outcomes},
    )
    db.commit()
    return {"change_id": change.id, "status": change.status, "devices": outcomes}


EXECUTORS = {
    "config_backup": execute_config_backup,
    "preview_change": preview_change_job,
    "execute_change": execute_change_job,
}


def run_job(job_id: int) -> None:
    """Dispatcher: owns state transitions; delegates the work to an executor."""
    db = SessionLocal()
    try:
        # Locked so recovery cannot release the job as we pick it up.
        job = db.get(Job, job_id, with_for_update=True)
        if job is None or job.status != "queued":
            return
        job.status = "running"
        job.started_at = datetime.now(UTC)
        db.commit()

        try:
            job.result = EXECUTORS[job.type](db, job)
            job.status = "failed" if job.error else "succeeded"
        except Exception as exc:
            db.rollback()
            abandon(db, job, str(exc))
            logger.exception("Job %s (%s) failed", job_id, job.type)
        job.finished_at = datetime.now(UTC)
        db.commit()
    finally:
        db.close()
