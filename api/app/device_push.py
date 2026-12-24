"""Config changes on real devices: preview, then commit with an undo timer.

The commit only becomes permanent if we can reconnect and confirm it. If a change
cuts off our own access, the device reverts by itself, so recovery never depends
on the connection the change just broke.
"""

import logging
import time

from napalm import get_network_driver
from napalm.base.exceptions import CommitConfirmException, CommitError

from app.config import settings
from app.models.device import Device

logger = logging.getLogger(__name__)

# device_type -> NAPALM driver. Mirrors the poller's map.
NAPALM_DRIVERS = {
    "arista_eos": "eos",
    "cisco_ios": "ios",
    "cisco_xe": "ios",
    "cisco_nxos": "nxos",
    "juniper_junos": "junos",
}

# Drivers that can revert an unconfirmed commit on their own (NAPALM 5.2).
UNDO_TIMER_DRIVERS = {"eos", "ios", "junos"}

_RETRY_SECONDS = 5
_REVERT_GRACE_SECONDS = 60


def connect(device: Device):
    driver_name = NAPALM_DRIVERS[device.device_type]
    driver = get_network_driver(driver_name)
    optional_args = {"port": device.port} if driver_name != "eos" else {}
    conn = driver(
        hostname=device.ip_address,
        username=settings.netmiko_username,
        password=settings.netmiko_password,
        timeout=30,
        optional_args=optional_args,
    )
    conn.open()
    return conn


def _close(conn) -> None:
    try:
        conn.close()
    except Exception:
        logger.debug("Ignoring error while closing device session", exc_info=True)


def _require_undo_timer(device: Device) -> None:
    if NAPALM_DRIVERS.get(device.device_type) not in UNDO_TIMER_DRIVERS:
        raise ValueError(
            f"{device.device_type} has no undo timer, so changes to it cannot be made safely"
        )


def preview_config(device: Device, snippet: str) -> str:
    """The diff the device itself computes for this snippet. Changes nothing."""
    _require_undo_timer(device)
    conn = connect(device)
    try:
        conn.load_merge_candidate(config=snippet)
        try:
            return conn.compare_config().strip()
        finally:
            conn.discard_config()
    finally:
        _close(conn)


def apply_config(device: Device, snippet: str, approved_diff: str) -> dict:
    """Push config to one device. Raises only if nothing was committed.

    Returns a status of applied, no_change, diff_changed (device differs from what
    was approved, nothing pushed), rolled_back, or unverified (state unknown).
    """
    _require_undo_timer(device)
    conn = connect(device)
    try:
        conn.load_merge_candidate(config=snippet)
        diff = conn.compare_config().strip()
        if not diff:
            conn.discard_config()
            return {"status": "no_change", "diff": ""}
        if diff != approved_diff:
            conn.discard_config()
            return {
                "status": "diff_changed",
                "diff": diff,
                "error": "The device's config changed after approval; propose the change again",
            }

        committed_at = time.monotonic()
        commit_error = None
        session = getattr(conn, "config_session", None)
        try:
            conn.commit_config(revert_in=settings.change_revert_minutes * 60)
        except (CommitConfirmException, CommitError, NotImplementedError):
            raise  # refused before committing
        except Exception as exc:
            # A change that cuts our access also cuts the reply, so this may have applied.
            commit_error = exc
        if hasattr(conn, "config_session"):
            conn.config_session = None  # EOS aborts an attached session on close
    finally:
        _close(conn)

    error = _confirm(device, session, committed_at)
    if error is None:
        return {"status": "applied", "diff": diff}

    status = _await_revert(device, snippet, diff, committed_at)
    return {"status": status, "diff": diff, "error": str(commit_error or error)}


def _confirm(device: Device, session: str | None, committed_at: float) -> Exception | None:
    """Reconnect and make the commit permanent. Returns the last error on failure."""
    # Stop halfway so a slow login cannot race the device's own timer.
    deadline = committed_at + settings.change_revert_minutes * 60 / 2
    while True:
        try:
            conn = connect(device)
            try:
                conn.get_facts()
                if hasattr(conn, "config_session"):
                    conn.config_session = session
                conn.confirm_commit()
                return None
            finally:
                if hasattr(conn, "config_session"):
                    conn.config_session = None
                _close(conn)
        except Exception as exc:
            logger.warning("Could not confirm change on %s: %s", device.hostname, exc)
            if time.monotonic() + _RETRY_SECONDS >= deadline:
                return exc
        time.sleep(_RETRY_SECONDS)


def _await_revert(device: Device, snippet: str, diff: str, committed_at: float) -> str:
    """Wait out the undo timer, then ask the device whether the change is gone."""
    deadline = committed_at + settings.change_revert_minutes * 60 + _REVERT_GRACE_SECONDS
    while time.monotonic() < deadline:
        time.sleep(_RETRY_SECONDS)
        try:
            # The same snippet producing the same diff means it is not on the device.
            if preview_config(device, snippet) == diff:
                return "rolled_back"
        except Exception as exc:
            logger.info("Waiting for %s to revert: %s", device.hostname, exc)
    return "unverified"
