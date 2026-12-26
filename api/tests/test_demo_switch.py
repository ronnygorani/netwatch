"""The real push code and the real NAPALM library against the simulated switch."""

import importlib.util
import threading
from pathlib import Path

import pytest
from napalm import get_network_driver

from app import device_push
from app.config import settings
from app.device_push import apply_config, preview_config
from app.models.device import Device

DEMO = Path(__file__).parents[2] / "demo"
spec = importlib.util.spec_from_file_location("demo_switch", DEMO / "switch" / "switch.py")
demo_switch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo_switch)

CONFIGS = sorted((DEMO / "configs").glob("*.cfg"))


def load(name="hq-access1"):
    return demo_switch.Switch((DEMO / "configs" / f"{name}.cfg").read_text())


@pytest.fixture
def switch(monkeypatch):
    switch = load()
    server = demo_switch.make_server(switch, "127.0.0.1", 0, tls=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def connect(device):
        conn = get_network_driver("eos")(
            hostname="127.0.0.1",
            username="demo",
            password="demo",
            timeout=5,
            optional_args={"transport": "http", "port": server.server_port},
        )
        conn.open()
        return conn

    monkeypatch.setattr(device_push, "connect", connect)
    monkeypatch.setattr(device_push, "_RETRY_SECONDS", 0.2)
    monkeypatch.setattr(settings, "change_revert_minutes", 2 / 60)  # two seconds
    yield switch
    server.shutdown()
    server.server_close()


DEVICE = Device(hostname="hq-access1", ip_address="10.254.77.12", device_type="arista_eos")
ADD_VLAN = "vlan 30\n   name VOICE\ninterface Ethernet2\n   description Reception"


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: p.stem)
def test_shipped_configs_load_and_render_unchanged(path):
    text = path.read_text()
    assert [line for line in demo_switch.Config(text).render().splitlines() if line != "!"] == [
        line for line in text.splitlines() if line != "!"
    ]
    assert demo_switch.Switch(text).reachable()


def test_preview_shows_the_diff_and_changes_nothing(switch):
    before = switch.running.render()
    assert preview_config(DEVICE, ADD_VLAN).splitlines() == [
        "+vlan 30",
        "+   name VOICE",
        " !",
        " interface Ethernet2",
        "-   description Front desk",
        "+   description Reception",
    ]
    assert switch.running.render() == before
    assert switch.sessions == {}


def test_blank_lines_from_templates_are_ignored(switch):
    """Input and expected output both taken from a cEOS 4.35 switch."""
    diff = preview_config(DEVICE, "\nvlan 30\n   name VOICE\n\nvlan 40\n   name REG\n\n")
    assert diff == "+vlan 30\n+   name VOICE\n+!\n+vlan 40\n+   name REG"


def test_typo_is_rejected_the_way_eos_rejects_it(switch):
    with pytest.raises(Exception, match="'interfce Ethernet2' failed: invalid command"):
        preview_config(DEVICE, "interfce Ethernet2\n   description x")


def test_approved_change_is_applied_confirmed_and_saved(switch):
    outcome = apply_config(DEVICE, ADD_VLAN, preview_config(DEVICE, ADD_VLAN))
    assert outcome["status"] == "applied"
    assert switch.undo is None
    assert "name VOICE" in switch.startup.render()


def test_hand_edit_after_approval_blocks_the_push(switch):
    approved = preview_config(DEVICE, ADD_VLAN)
    switch.run(["configure", "interface Ethernet2", "description Changed by hand", "end"], False)
    assert apply_config(DEVICE, ADD_VLAN, approved)["status"] == "diff_changed"
    assert "VOICE" not in switch.running.render()


@pytest.mark.parametrize(
    "lockout",
    [
        "management api http-commands\n   shutdown",
        "interface Management0\n   shutdown",
        "interface Management0\n   ip address 10.9.9.9/24",
        "no management api http-commands",
    ],
)
def test_lockout_undoes_itself(switch, lockout):
    before = switch.running.render()
    outcome = apply_config(DEVICE, lockout, preview_config(DEVICE, lockout))
    assert outcome["status"] == "rolled_back"
    assert switch.running.render() == before
    assert switch.reachable()


def test_poller_readings(switch):
    conn = device_push.connect(DEVICE)
    facts, environment = conn.get_facts(), conn.get_environment()
    conn.close()
    assert facts["hostname"] == "hq-access1"
    assert facts["uptime"] > 0
    assert 0 < environment["cpu"][0]["%usage"] < 100
    assert 0 < environment["memory"]["used_ram"] < environment["memory"]["available_ram"]


def test_wrong_password_is_refused(switch):
    server = demo_switch.make_server(switch, "127.0.0.1", 0, tls=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    driver = get_network_driver("eos")(
        "127.0.0.1",
        "demo",
        "wrong",
        optional_args={"transport": "http", "port": server.server_port},
    )
    with pytest.raises(Exception, match="[Uu]nauthorized|authenticat"):
        driver.open()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    ("line", "removed"),
    [
        ("no snmp-server community netwatch-ro", "snmp-server community netwatch-ro ro"),
        ("no vlan 20", "vlan 20"),
        ("no ntp server 10.0.0.123", "ntp server 10.0.0.123"),
    ],
)
def test_no_removes_configuration(line, removed):
    switch = load()
    assert removed in switch.running.sections
    switch.run(["configure", line, "end"], False)
    assert removed not in switch.running.sections
