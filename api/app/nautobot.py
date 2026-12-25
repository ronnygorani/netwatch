"""Sync the device cache from Nautobot, the source of truth.

Nautobot owns inventory; our devices table is a read-through cache of it.
Rows are matched by nautobot_id, adopted by ip_address on first sync, and
deactivated when they disappear from the SoT. Local rows without a
nautobot_id (manual/demo devices) are never touched.
"""

import logging
from datetime import UTC, datetime
from typing import get_args

import httpx
from sqlalchemy.orm import Session

from app import audit
from app.config import settings
from app.models.device import Device
from app.schemas.device import DeviceType

logger = logging.getLogger(__name__)

SUPPORTED_DRIVERS = set(get_args(DeviceType))

# Per-process record of the most recent successful sync, for /v1/sot/status.
last_sync: dict = {"last_sync_at": None, "last_counts": None}


def fetch_nautobot_devices() -> list[dict]:
    with httpx.Client(
        base_url=f"{settings.nautobot_url}/api",
        headers={"Authorization": f"Token {settings.nautobot_token}"},
        timeout=10,
    ) as client:
        devices: list[dict] = []
        url = "/dcim/devices/?depth=1&limit=100"
        while url:
            resp = client.get(url)
            resp.raise_for_status()
            page = resp.json()
            devices.extend(page["results"])
            url = page["next"]
        return devices


def map_nautobot_device(nb_device: dict) -> dict | None:
    """Reduce a Nautobot device to cache fields; None if it isn't pollable."""
    primary_ip = nb_device.get("primary_ip4") or {}
    platform = nb_device.get("platform") or {}
    driver = platform.get("network_driver")
    address = (primary_ip.get("address") or "").split("/")[0]
    if not address or driver not in SUPPORTED_DRIVERS:
        return None

    location = nb_device.get("location") or {}
    status = nb_device.get("status") or {}
    return {
        "nautobot_id": nb_device["id"],
        "hostname": nb_device["name"],
        "ip_address": address,
        "site": location.get("name") or "unknown",
        "device_type": driver,
        "is_active": status.get("name") == "Active",
    }


def sync_devices(db: Session, mapped: list[dict], actor: str = "nautobot") -> dict:
    """Upsert the cache to mirror the SoT. Returns change counts."""
    created, updated, deactivated = [], [], []
    seen_ids = set()

    for fields in mapped:
        seen_ids.add(fields["nautobot_id"])
        row = db.query(Device).filter(Device.nautobot_id == fields["nautobot_id"]).first()
        if row is None:
            # Adoption: a pre-SoT row with the same address becomes the cache row.
            row = db.query(Device).filter(Device.ip_address == fields["ip_address"]).first()
        if row is None:
            db.add(Device(**fields))
            created.append(fields["hostname"])
            continue
        changed = False
        for key, value in fields.items():
            if getattr(row, key) != value:
                setattr(row, key, value)
                changed = True
        if changed:
            updated.append(row.hostname)

    # Gone from the SoT means gone from polling; history is preserved.
    for row in db.query(Device).filter(Device.nautobot_id.isnot(None)):
        if row.nautobot_id not in seen_ids and row.is_active:
            row.is_active = False
            deactivated.append(row.hostname)

    hostnames = {"created": created, "updated": updated, "deactivated": deactivated}
    # The poller syncs every cycle; only a sync that changed something is an event.
    if any(hostnames.values()):
        audit.record(
            db,
            actor=actor,
            actor_type="service",
            action="sot.sync",
            resource="devices",
            detail=hostnames,
        )
    db.commit()
    return {outcome: len(names) for outcome, names in hostnames.items()}


def full_sync(db: Session, actor: str) -> dict:
    """Fetch from the SoT, reconcile the cache, record the outcome."""
    nb_devices = fetch_nautobot_devices()
    mapped = [m for d in nb_devices if (m := map_nautobot_device(d))]
    counts = sync_devices(db, mapped, actor)
    counts["skipped"] = len(nb_devices) - len(mapped)
    last_sync["last_sync_at"] = datetime.now(UTC).isoformat()
    last_sync["last_counts"] = counts
    return counts
