"""Give the demo a past: an approved change, a hand edit, and a change to review."""

import os
import time

import httpx

SWITCHES = [
    ("hq-core1", "10.254.77.11", "HQ"),
    ("hq-access1", "10.254.77.12", "HQ"),
    ("branch-core1", "10.254.77.13", "Branch"),
    ("branch-access1", "10.254.77.14", "Branch"),
]
VLANS = """{% for vlan in vlans %}
vlan {{ vlan.id }}
   name {{ vlan.name }}
{% endfor %}
"""

api = httpx.Client(base_url=os.environ["API_BASE_URL"], timeout=30)
KEY = {"X-API-Key": "nwk_demo_setup"}


def call(method: str, path: str, headers: dict, **kwargs):
    response = api.request(method, f"/v1{path}", headers=headers, **kwargs)
    if response.is_error:
        raise SystemExit(f"{method} {path}: {response.status_code} {response.text}")
    return response.json()


def login(role: str) -> dict:
    form = {"username": role, "password": f"demo-{role}"}
    token = call("POST", "/auth/login", {}, data=form)["access_token"]
    return {"Authorization": f"Bearer {token}"}


def wait_for(path: str, headers: dict, field: str, done: str, failed: tuple[str, ...]) -> dict:
    for _ in range(120):
        item = call("GET", path, headers)
        if item[field] == done:
            return item
        if item[field] in failed:
            raise SystemExit(f"{path} is {item[field]}: {item}")
        time.sleep(1)
    raise SystemExit(f"{path} never became {done}")


def check_configs() -> dict:
    job = call("POST", "/jobs", KEY, json={"type": "config_backup"})
    job = wait_for(f"/jobs/{job['id']}", KEY, "status", "succeeded", ("failed",))
    if job["result"]["failed"]:
        raise SystemExit(f"Some switches could not be read: {job['result']}")
    return job["result"]


def edit_by_hand(ip_address: str, *lines: str) -> None:
    """Straight to the switch, as if someone had logged in to it."""
    body = {
        "jsonrpc": "2.0",
        "method": "runCmds",
        "id": "console",
        "params": {"version": 1, "cmds": ["enable", "configure", *lines, "end"], "format": "json"},
    }
    url = f"https://{ip_address}/command-api"
    reply = httpx.post(url, json=body, auth=("demo", "demo"), verify=False, timeout=30).json()
    if "error" in reply:
        raise SystemExit(f"{ip_address}: {reply['error']}")


def main() -> None:
    if call("GET", "/devices", {})["total"]:
        print("The story is already set up.")
        return
    ids = {}
    for hostname, ip_address, site in SWITCHES:
        device = {
            "hostname": hostname,
            "ip_address": ip_address,
            "site": site,
            "device_type": "arista_eos",
        }
        ids[hostname] = call("POST", "/devices", KEY, json=device)["id"]
    check_configs()
    print("1. Four switches added, and their configs recorded.")

    operator, approver = login("operator"), login("approver")
    change = {
        "title": "Label the spare port at the HQ front desk",
        "description": "Ticket NET-101",
        "device_ids": [ids["hq-access1"]],
        "config_snippet": "interface Ethernet4\n   description Visitor kiosk\n",
    }
    path = f"/changes/{call('POST', '/changes', operator, json=change)['id']}"
    wait_for(path, operator, "preview_status", "ready", ("failed",))
    call("POST", f"{path}/approve", approver)
    call("POST", f"{path}/execute", operator)
    bad = ("failed", "rolled_back", "needs_attention")
    wait_for(path, operator, "status", "succeeded", bad)
    print("2. An approved change was made to hq-access1.")

    edit_by_hand("10.254.77.14", "snmp-server community public rw")
    if check_configs()["drifted"] != 1:
        raise SystemExit("The hand edit was not flagged")
    print("3. Someone opened up SNMP on branch-access1 by hand, and NetWatch flagged it.")

    branch_vlans = [{"id": 10, "name": "USERS"}, {"id": 40, "name": "REGISTERS"}]
    variables = [
        {"scope": "global", "data": {"vlans": [{"id": 10, "name": "USERS"}]}},
        {"scope": "site", "scope_ref": "Branch", "data": {"vlans": branch_vlans}},
    ]
    for scope in variables:
        call("PUT", "/variables", operator, json=scope)
    template = {"name": "site-vlans", "description": "Each site's VLANs", "body": VLANS}
    call("PUT", "/templates/site-vlans", operator, json=template)
    change = {
        "title": "Separate VLAN for the cash registers",
        "description": "Ticket NET-102",
        "device_ids": [ids["branch-core1"], ids["branch-access1"]],
        "template_name": "site-vlans",
    }
    path = f"/changes/{call('POST', '/changes', operator, json=change)['id']}"
    wait_for(path, operator, "preview_status", "ready", ("failed",))
    print(f"4. {path} is waiting for an approver.")
    print("Ready. Open dashboard/index.html and http://localhost:8000/docs")


if __name__ == "__main__":
    main()
