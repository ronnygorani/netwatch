import json
import logging
import os
import time

import httpx
from napalm import get_network_driver
from napalm.base.exceptions import ConnectionException
from netmiko import ConnectHandler, NetmikoAuthenticationException, NetmikoTimeoutException
from parsers import (
    metrics_from_napalm,
    parse_cpu,
    parse_memory,
    parse_uptime_seconds,
    reachable_status,
)
from runner import poll_all

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("poller")

API_BASE = os.getenv("API_BASE_URL", "http://api:8000")
API_KEY = os.getenv("NETWATCH_API_KEY", "")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
POLLER_NAME = os.getenv("POLLER_NAME", "poller")
# Concurrent SSH sessions per cycle. Bounds resource use on the poller host,
# not the devices (one session each).
MAX_WORKERS = int(os.getenv("POLLER_MAX_WORKERS", "10"))
SSH_USER = os.getenv("NETMIKO_USERNAME", "")
SSH_PASS = os.getenv("NETMIKO_PASSWORD", "")

# Keep comfortably under the API's 10_000-char schema cap on raw_output.
RAW_OUTPUT_LIMIT = 8_000

# device_type -> NAPALM driver. Arista uses eAPI (HTTPS); Cisco drivers use SSH.
NAPALM_DRIVERS = {
    "arista_eos": "eos",
    "cisco_ios": "ios",
    "cisco_xe": "ios",
    "cisco_nxos": "nxos",
    "juniper_junos": "junos",
}


def fetch_devices(client: httpx.Client) -> list[dict]:
    devices: list[dict] = []
    offset = 0
    while True:
        resp = client.get("/v1/devices", params={"limit": 500, "offset": offset})
        resp.raise_for_status()
        page = resp.json()
        devices.extend(page["items"])
        offset += len(page["items"])
        if offset >= page["total"] or not page["items"]:
            break
    return [d for d in devices if d["is_active"]]


def post_metric(client: httpx.Client, payload: dict) -> None:
    resp = client.post("/v1/metrics", json=payload)
    resp.raise_for_status()


def post_heartbeat(
    client: httpx.Client, devices_polled: int, failures: int, started: float
) -> None:
    # Best effort: a failed heartbeat must never break the cycle.
    payload = {
        "name": POLLER_NAME,
        "devices_polled": devices_polled,
        "failures": failures,
        "cycle_seconds": round(time.monotonic() - started, 2),
        "interval_seconds": POLL_INTERVAL,
    }
    try:
        client.post("/v1/poller/heartbeat", json=payload).raise_for_status()
    except Exception as exc:
        logger.warning("Heartbeat post failed: %s", exc)


def poll_device_napalm(device: dict) -> dict:
    driver_name = NAPALM_DRIVERS[device["device_type"]]
    driver = get_network_driver(driver_name)
    # SSH-based drivers honor the device's port; eos uses eAPI on its default.
    optional_args = {"port": device["port"]} if driver_name != "eos" else {}
    conn = driver(
        hostname=device["ip_address"],
        username=SSH_USER,
        password=SSH_PASS,
        timeout=15,
        optional_args=optional_args,
    )
    conn.open()
    try:
        facts = conn.get_facts()
        try:
            environment = conn.get_environment()
        except Exception:
            # Virtual platforms may lack sensors; facts alone still give uptime.
            environment = {}
    finally:
        conn.close()

    raw = json.dumps({"facts": facts, "environment": environment}, default=str)
    metrics = metrics_from_napalm(facts, environment)
    return {
        "device_id": device["id"],
        "status": reachable_status(metrics),
        **metrics,
        "raw_output": raw[:RAW_OUTPUT_LIMIT],
    }


def poll_device(device: dict) -> dict:
    logger.info("Polling %s (%s)", device["hostname"], device["ip_address"])
    if device["device_type"] in NAPALM_DRIVERS:
        try:
            return poll_device_napalm(device)
        except ConnectionException:
            logger.warning(
                "NAPALM connection failed for %s, falling back to SSH", device["hostname"]
            )
        except Exception as exc:
            logger.warning("NAPALM error for %s (%s), falling back to SSH", device["hostname"], exc)
    return poll_device_netmiko(device)


def poll_device_netmiko(device: dict) -> dict:
    """SSH fallback. The commands are Cisco's; elsewhere a login only proves the
    device is alive, which reports as degraded."""
    connection_params = {
        "device_type": device["device_type"],
        "host": device["ip_address"],
        "port": device["port"],
        "username": SSH_USER,
        "password": SSH_PASS,
        "timeout": 15,
        "fast_cli": False,
    }
    try:
        with ConnectHandler(**connection_params) as conn:
            if not device["device_type"].startswith("cisco_"):
                return {"device_id": device["id"], "status": "degraded"}
            cpu_out = conn.send_command("show processes cpu | include CPU utilization")
            mem_out = conn.send_command("show processes memory | include Processor")
            ver_out = conn.send_command("show version | include uptime")

        raw = f"CPU:\n{cpu_out}\n\nMEM:\n{mem_out}\n\nVER:\n{ver_out}"
        metrics = {
            "cpu_percent": parse_cpu(cpu_out),
            "memory_percent": parse_memory(mem_out),
            "uptime_seconds": parse_uptime_seconds(ver_out),
        }
        return {
            "device_id": device["id"],
            "status": reachable_status(metrics),
            **metrics,
            "raw_output": raw[:RAW_OUTPUT_LIMIT],
        }
    except NetmikoAuthenticationException:
        logger.warning("Auth failed for %s (%s)", device["hostname"], device["ip_address"])
        return {"device_id": device["id"], "status": "unreachable"}
    except NetmikoTimeoutException:
        logger.warning("Timeout for %s (%s)", device["hostname"], device["ip_address"])
        return {"device_id": device["id"], "status": "unreachable"}
    except Exception as exc:
        logger.error("Unexpected error polling %s: %s", device["hostname"], exc)
        return {"device_id": device["id"], "status": "down"}


def run_poll_cycle() -> None:
    logger.info("Starting poll cycle")
    started = time.monotonic()
    failures = 0

    # One client per cycle for connection reuse; key authenticates all requests.
    with httpx.Client(base_url=API_BASE, timeout=30, headers={"X-API-Key": API_KEY}) as client:
        # Refresh the device cache from the source of truth first, best effort.
        try:
            resp = client.post("/v1/sot/sync")
            if resp.status_code == 200:
                logger.info("SoT sync: %s", resp.json())
            elif resp.status_code == 503:
                logger.info("SoT sync skipped: Nautobot is not in use")
            else:
                logger.warning("SoT sync skipped: %s %s", resp.status_code, resp.text[:120])
        except Exception as exc:
            logger.warning("SoT sync failed: %s", exc)

        try:
            devices = fetch_devices(client)
        except Exception as exc:
            logger.error("Could not fetch device list: %s", exc)
            post_heartbeat(client, devices_polled=0, failures=1, started=started)
            return

        logger.info("Polling %d active device(s), %d workers", len(devices), MAX_WORKERS)
        # SSH in parallel (the slow part), then post results from this thread.
        metrics = poll_all(devices, poll_device, MAX_WORKERS)
        for device, metric in zip(devices, metrics, strict=True):
            if metric["status"] != "up":
                failures += 1
            try:
                post_metric(client, metric)
                logger.info(
                    "  %s status=%s cpu=%s%% mem=%s%%",
                    device["hostname"],
                    metric["status"],
                    metric.get("cpu_percent", "n/a"),
                    metric.get("memory_percent", "n/a"),
                )
            except Exception as exc:
                failures += 1
                logger.error("Failed to post metric for %s: %s", device["hostname"], exc)

        post_heartbeat(client, devices_polled=len(devices), failures=failures, started=started)

    logger.info("Poll cycle complete")


def main() -> None:
    logger.info("NetWatch poller starting | interval=%ds | api=%s", POLL_INTERVAL, API_BASE)
    while True:
        run_poll_cycle()
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
