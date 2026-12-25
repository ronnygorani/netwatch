"""The change workflow: propose, approve (never your own), execute, audit."""

import pytest

from app import jobs as jobs_module
from app.models.audit import AuditEvent
from app.models.change import Change
from app.models.device import Device
from app.models.drift import DriftEvent
from app.models.job import Job
from tests.test_auth_users import bearer, make_user

SNIPPET = "vlan 300\n   name TEST\n"
DIFF = "+vlan 300\n+   name TEST"


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    from app.routers import changes as changes_router

    monkeypatch.setattr(changes_router, "enqueue_job", lambda job_id: None)


@pytest.fixture(autouse=True)
def fake_devices(monkeypatch, test_db):
    """No network: every device previews and accepts the change unless a test says otherwise."""
    monkeypatch.setattr(jobs_module, "SessionLocal", test_db.session_factory)
    monkeypatch.setattr(jobs_module, "_backup_one", lambda db, device, **kw: "backed_up")
    monkeypatch.setattr(jobs_module, "preview_config", lambda device, snippet: DIFF)
    monkeypatch.setattr(
        jobs_module,
        "apply_config",
        lambda device, snippet, approved: {"status": "applied", "diff": approved},
    )


@pytest.fixture
def people(test_db):
    return {
        "author": make_user(test_db, username="olivia", role="operator"),
        "approver": make_user(test_db, username="adam", role="approver"),
        "viewer": make_user(test_db, username="vic", role="viewer"),
        "admin": make_user(test_db, username="root", role="admin"),
    }


def run_jobs(test_db, job_type):
    with test_db.session_factory() as db:
        ids = [j.id for j in db.query(Job).filter(Job.type == job_type, Job.status == "queued")]
    for job_id in ids:
        jobs_module.run_job(job_id)


def previewed(client, people, create_device, test_db, **overrides) -> int:
    change_id = propose(client, people, create_device, **overrides).json()["id"]
    run_jobs(test_db, "preview_change")
    return change_id


def approve(client, people, change_id):
    return client.post(
        f"/v1/changes/{change_id}/approve", headers=bearer(client, people["approver"])
    )


def execute(client, people, change_id):
    return client.post(f"/v1/changes/{change_id}/execute", headers=bearer(client, people["author"]))


def run_change(client, people, create_device, test_db, **overrides) -> dict:
    """Propose through execute; returns the finished change."""
    change_id = previewed(client, people, create_device, test_db, **overrides)
    assert approve(client, people, change_id).status_code == 200
    assert execute(client, people, change_id).status_code == 202
    run_jobs(test_db, "execute_change")
    return read(client, people, change_id)


def read(client, people, change_id) -> dict:
    return client.get(f"/v1/changes/{change_id}", headers=bearer(client, people["viewer"])).json()


def propose(client, people, create_device, **overrides):
    device = overrides.pop("device", None) or create_device()
    body = {
        "title": "Add VLAN 300",
        "config_snippet": SNIPPET,
        "device_ids": [device["id"]],
        **overrides,
    }
    return client.post("/v1/changes", json=body, headers=bearer(client, people["author"]))


def test_propose_requires_operator(client, people, create_device):
    device = create_device()
    body = {"title": "x", "config_snippet": SNIPPET, "device_ids": [device["id"]]}
    denied = client.post("/v1/changes", json=body, headers=bearer(client, people["viewer"]))
    assert denied.status_code == 403


def test_propose_creates_proposed_change(client, people, create_device):
    resp = propose(client, people, create_device)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "proposed"
    assert body["approver_id"] is None


def test_propose_rejects_unknown_device(client, people):
    body = {"title": "x", "config_snippet": SNIPPET, "device_ids": [4242]}
    resp = client.post("/v1/changes", json=body, headers=bearer(client, people["author"]))
    assert resp.status_code == 422


def test_author_cannot_approve_own_change(client, people, create_device, test_db):
    """The two-person rule, the point of the whole workflow."""
    # Give the author approver rights: role alone must not let them self-approve.
    from app.models.user import User

    with test_db.session_factory() as db:
        db.query(User).filter(User.username == "olivia").update({"role": "approver"})
        db.commit()

    change_id = propose(client, people, create_device).json()["id"]
    resp = client.post(f"/v1/changes/{change_id}/approve", headers=bearer(client, people["author"]))
    assert resp.status_code == 403
    assert "your own" in resp.json()["detail"]


def test_approver_approves_and_it_is_audited(client, people, create_device, test_db):
    change_id = previewed(client, people, create_device, test_db)
    resp = client.post(
        f"/v1/changes/{change_id}/approve", headers=bearer(client, people["approver"])
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "approved"
    assert resp.json()["approved_at"] is not None

    with test_db.session_factory() as db:
        actions = [e.action for e in db.query(AuditEvent).all()]
    assert "change.propose" in actions
    assert "change.approve" in actions


def test_viewer_cannot_approve(client, people, create_device):
    change_id = propose(client, people, create_device).json()["id"]
    resp = client.post(f"/v1/changes/{change_id}/approve", headers=bearer(client, people["viewer"]))
    assert resp.status_code == 403


def test_reject_records_reason(client, people, create_device):
    change_id = propose(client, people, create_device).json()["id"]
    resp = client.post(
        f"/v1/changes/{change_id}/reject",
        json={"reason": "VLAN 300 is reserved"},
        headers=bearer(client, people["approver"]),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "rejected"
    assert resp.json()["rejection_reason"] == "VLAN 300 is reserved"


def test_cannot_execute_unapproved_change(client, people, create_device):
    change_id = propose(client, people, create_device).json()["id"]
    resp = client.post(f"/v1/changes/{change_id}/execute", headers=bearer(client, people["author"]))
    assert resp.status_code == 409


def test_cannot_approve_twice(client, people, create_device, test_db):
    change_id = previewed(client, people, create_device, test_db)
    headers = bearer(client, people["approver"])
    assert client.post(f"/v1/changes/{change_id}/approve", headers=headers).status_code == 200
    assert client.post(f"/v1/changes/{change_id}/approve", headers=headers).status_code == 409


def test_execute_after_approval_queues_job(client, people, create_device, test_db):
    change_id = previewed(client, people, create_device, test_db)
    client.post(f"/v1/changes/{change_id}/approve", headers=bearer(client, people["approver"]))
    resp = client.post(f"/v1/changes/{change_id}/execute", headers=bearer(client, people["author"]))
    assert resp.status_code == 202
    assert resp.json()["status"] == "executing"
    job = client.get(f"/v1/jobs/{resp.json()['job_id']}", headers=bearer(client, people["viewer"]))
    assert job.json()["type"] == "execute_change"


def test_audit_trail_requires_approver_role(client, people):
    assert client.get("/v1/audit").status_code == 401
    assert client.get("/v1/audit", headers=bearer(client, people["viewer"])).status_code == 403
    assert client.get("/v1/audit", headers=bearer(client, people["approver"])).status_code == 200


# --- preview: the approver sees what the device says ---


def test_approver_sees_the_device_diff_before_approving(client, people, create_device, test_db):
    device = create_device()
    change_id = previewed(client, people, create_device, test_db, device=device)
    body = read(client, people, change_id)
    assert body["status"] == "proposed"
    assert body["preview_status"] == "ready"
    assert body["preview"][str(device["id"])]["diff"] == DIFF


def test_cannot_approve_without_a_preview(client, people, create_device):
    change_id = propose(client, people, create_device).json()["id"]
    resp = approve(client, people, change_id)
    assert resp.status_code == 409
    assert "pending" in resp.json()["detail"]


def test_config_the_device_rejects_cannot_be_approved(
    client, people, create_device, test_db, monkeypatch
):
    def reject(device, snippet):
        raise ValueError("Invalid input: 'interfcae'")

    monkeypatch.setattr(jobs_module, "preview_config", reject)
    device = create_device()
    change_id = previewed(client, people, create_device, test_db, device=device)

    body = read(client, people, change_id)
    assert body["preview_status"] == "failed"
    assert "interfcae" in body["preview"][str(device["id"])]["error"]
    assert approve(client, people, change_id).status_code == 409


def test_failed_preview_can_be_retried_but_a_ready_one_is_frozen(
    client, people, create_device, test_db, monkeypatch
):
    def unreachable(device, snippet):
        raise ConnectionError("no route")

    good = jobs_module.preview_config
    monkeypatch.setattr(jobs_module, "preview_config", unreachable)
    change_id = previewed(client, people, create_device, test_db)
    headers = bearer(client, people["author"])

    monkeypatch.setattr(jobs_module, "preview_config", good)
    assert client.post(f"/v1/changes/{change_id}/preview", headers=headers).status_code == 202
    run_jobs(test_db, "preview_change")
    assert read(client, people, change_id)["preview_status"] == "ready"
    assert client.post(f"/v1/changes/{change_id}/preview", headers=headers).status_code == 409


def test_reading_changes_requires_an_identity(client, people, create_device):
    change_id = propose(client, people, create_device).json()["id"]
    assert client.get("/v1/changes").status_code == 401
    assert client.get(f"/v1/changes/{change_id}").status_code == 401


# --- executor ---


def test_execute_applies_and_marks_succeeded(client, people, create_device, test_db):
    change = run_change(client, people, create_device, test_db)
    assert change["status"] == "succeeded"
    assert change["diff"] == {"SW-01": DIFF}
    assert change["executed_at"] is not None


def test_executor_pushes_only_the_approved_diff(
    client, people, create_device, test_db, monkeypatch
):
    seen = []
    monkeypatch.setattr(
        jobs_module,
        "apply_config",
        lambda device, snippet, approved: (
            seen.append((snippet, approved)) or {"status": "applied", "diff": approved}
        ),
    )
    run_change(client, people, create_device, test_db)
    assert seen == [(SNIPPET, DIFF)]


@pytest.mark.parametrize(
    ("second_device", "expected"),
    [
        ({"status": "rolled_back", "error": "lost access"}, "needs_attention"),
        ({"status": "diff_changed", "error": "changed"}, "needs_attention"),
        ({"status": "applied"}, "succeeded"),
    ],
)
def test_rollout_stops_at_the_first_problem(
    client, people, create_device, test_db, monkeypatch, second_device, expected
):
    devices = [create_device(hostname=f"SW-{n}", ip_address=f"10.0.0.{n}") for n in (1, 2, 3)]
    touched = []

    def apply(device, snippet, approved):
        touched.append(device.hostname)
        return second_device if device.hostname == "SW-2" else {"status": "applied"}

    monkeypatch.setattr(jobs_module, "apply_config", apply)
    change = run_change(
        client,
        people,
        create_device,
        test_db,
        device=devices[0],
        device_ids=[d["id"] for d in devices],
    )
    assert change["status"] == expected
    if expected != "succeeded":
        assert touched == ["SW-1", "SW-2"]
        assert change["result"]["devices"]["SW-3"] == "skipped"
        assert change["result"]["error_device"] == "SW-2"


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("rolled_back", "rolled_back"),
        ("diff_changed", "failed"),
        ("unverified", "needs_attention"),
    ],
)
def test_single_device_outcomes(
    client, people, create_device, test_db, monkeypatch, outcome, expected
):
    monkeypatch.setattr(
        jobs_module, "apply_config", lambda *a: {"status": outcome, "diff": DIFF, "error": "x"}
    )
    assert run_change(client, people, create_device, test_db)["status"] == expected


def test_deleted_device_fails_the_change_before_anything_is_pushed(
    client, people, create_device, test_db, monkeypatch
):
    devices = [create_device(hostname=f"SW-{n}", ip_address=f"10.0.0.{n}") for n in (1, 2)]
    change_id = previewed(
        client,
        people,
        create_device,
        test_db,
        device=devices[0],
        device_ids=[d["id"] for d in devices],
    )
    approve(client, people, change_id)
    execute(client, people, change_id)
    with test_db.session_factory() as db:
        db.delete(db.get(Device, devices[1]["id"]))
        db.commit()
    monkeypatch.setattr(jobs_module, "apply_config", lambda *a: pytest.fail("pushed"))
    run_jobs(test_db, "execute_change")
    assert read(client, people, change_id)["status"] == "failed"


# --- nothing stays stuck (FM-A11) ---


def test_broker_outage_leaves_the_change_approved_and_retryable(
    client, people, create_device, test_db, monkeypatch
):
    from app.routers import changes as changes_router

    change_id = previewed(client, people, create_device, test_db)
    approve(client, people, change_id)

    def down(job_id):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(changes_router, "enqueue_job", down)
    assert execute(client, people, change_id).status_code == 503
    assert read(client, people, change_id)["status"] == "approved"

    monkeypatch.setattr(changes_router, "enqueue_job", lambda job_id: None)
    assert execute(client, people, change_id).status_code == 202
    run_jobs(test_db, "execute_change")
    assert read(client, people, change_id)["status"] == "succeeded"


def test_crash_mid_change_needs_attention(client, people, create_device, test_db, monkeypatch):
    def crash(db, job):
        raise RuntimeError("worker timed out")

    monkeypatch.setitem(jobs_module.EXECUTORS, "execute_change", crash)
    change = run_change(client, people, create_device, test_db)
    assert change["status"] == "needs_attention"
    assert "timed out" in change["result"]["error"]


def test_own_change_is_authorized_however_late_it_runs(
    client, people, create_device, test_db, monkeypatch
):
    """Approved days ago, executed now: the result is not tampering (FM-G6)."""
    from datetime import UTC, datetime, timedelta

    from app.models.config_backup import ConfigBackup

    monkeypatch.undo()
    config = {"text": "vlan 1\n"}

    def apply(device, snippet, approved):
        config["text"] = "vlan 1\nvlan 300\n"
        return {"status": "applied", "diff": approved}

    monkeypatch.setattr(jobs_module, "SessionLocal", test_db.session_factory)
    monkeypatch.setattr("app.routers.changes.enqueue_job", lambda job_id: None)
    monkeypatch.setattr(jobs_module, "_get_running_config", lambda device: config["text"])
    monkeypatch.setattr(jobs_module, "preview_config", lambda device, snippet: DIFF)
    monkeypatch.setattr(jobs_module, "apply_config", apply)

    device = create_device(device_type="arista_eos")
    change_id = previewed(client, people, create_device, test_db, device=device)
    approve(client, people, change_id)
    with test_db.session_factory() as db:
        # An earlier snapshot that no longer matches: someone edited by hand first.
        db.add(ConfigBackup(device_id=device["id"], content_hash="old", content="vlan 9\n"))
        db.get(Change, change_id).approved_at = datetime.now(UTC) - timedelta(days=3)
        db.commit()
    execute(client, people, change_id)
    run_jobs(test_db, "execute_change")

    with test_db.session_factory() as db:
        before, after = db.query(DriftEvent).order_by(DriftEvent.id).all()
        assert before.classification == "unauthorized"  # the hand edit is not excused
        assert after.classification == "authorized"
        assert after.change_id == change_id
