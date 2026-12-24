"""Commit-confirm logic against a fake switch that behaves like EOS sessions do."""

import pytest
from napalm.base.exceptions import CommitConfirmException, MergeConfigException

from app import device_push
from app.models.device import Device

DIFF = "+vlan 300"


class FakeSwitch:
    """Shared device state; every connect() returns a new FakeConn onto it."""

    def __init__(self):
        self.now = 0.0
        self.applied = False  # snippet is in the running config
        self.pending = None  # session awaiting confirmation
        self.reverts_at = None
        self.reachable = True
        self.breaks_access = False
        self.timer_works = True
        self.commit_error = None

    def sleep(self, seconds):
        self.now += seconds
        if self.pending and self.timer_works and self.now >= self.reverts_at:
            self.applied, self.pending, self.reachable = False, None, True


class FakeConn:
    def __init__(self, switch):
        if not switch.reachable:
            raise ConnectionError("no route to host")
        self.switch = switch
        self.config_session = None

    def load_merge_candidate(self, config):
        if "interfcae" in config:
            raise MergeConfigException("Invalid input")
        self.config_session = "napalm_1"

    def compare_config(self):
        return "" if self.switch.applied else DIFF

    def discard_config(self):
        self.config_session = None

    def commit_config(self, revert_in=None):
        sw = self.switch
        if sw.commit_error:
            raise sw.commit_error
        sw.applied, sw.pending, sw.reverts_at = True, self.config_session, sw.now + revert_in
        if sw.breaks_access:
            sw.reachable = False
            raise ConnectionError("connection lost")

    def confirm_commit(self):
        if self.config_session != self.switch.pending:
            raise RuntimeError("No pending commit-confirm found!")
        self.switch.pending = None

    def get_facts(self):
        return {}

    def close(self):
        # Real EOS behavior: closing with a session attached aborts it.
        if self.config_session and self.config_session == self.switch.pending:
            self.switch.applied, self.switch.pending = False, None


@pytest.fixture
def switch(monkeypatch):
    sw = FakeSwitch()
    monkeypatch.setattr(device_push, "connect", lambda device: FakeConn(sw))
    monkeypatch.setattr(device_push.time, "monotonic", lambda: sw.now)
    monkeypatch.setattr(device_push.time, "sleep", sw.sleep)
    return sw


@pytest.fixture
def device():
    return Device(id=1, hostname="leaf1", ip_address="10.0.0.1", device_type="arista_eos")


def test_preview_changes_nothing(switch, device):
    assert device_push.preview_config(device, "vlan 300") == DIFF
    assert not switch.applied


def test_good_change_is_confirmed_and_survives_the_timer(switch, device):
    assert device_push.apply_config(device, "vlan 300", DIFF)["status"] == "applied"
    switch.sleep(600)
    assert switch.applied


def test_change_that_cuts_access_undoes_itself(switch, device):
    switch.breaks_access = True
    result = device_push.apply_config(device, "shutdown", DIFF)
    assert result["status"] == "rolled_back"
    assert result["diff"] == DIFF
    assert "connection lost" in result["error"]
    assert not switch.applied


def test_unknown_state_is_reported_as_unverified(switch, device):
    switch.breaks_access, switch.timer_works = True, False
    assert device_push.apply_config(device, "shutdown", DIFF)["status"] == "unverified"


def test_diff_that_differs_from_the_approved_one_is_not_pushed(switch, device):
    result = device_push.apply_config(device, "vlan 300", "+vlan 300\n+vlan 301")
    assert result["status"] == "diff_changed"
    assert not switch.applied


def test_already_present_config_is_no_change(switch, device):
    switch.applied = True
    assert device_push.apply_config(device, "vlan 300", DIFF)["status"] == "no_change"


def test_refusals_before_commit_raise(switch, device):
    with pytest.raises(MergeConfigException):
        device_push.apply_config(device, "interfcae", DIFF)
    switch.commit_error = CommitConfirmException("archive not enabled")
    with pytest.raises(CommitConfirmException):
        device_push.apply_config(device, "vlan 300", DIFF)


def test_platform_without_an_undo_timer_is_refused(switch, device):
    device.device_type = "cisco_nxos"
    with pytest.raises(ValueError, match="no undo timer"):
        device_push.preview_config(device, "vlan 300")
