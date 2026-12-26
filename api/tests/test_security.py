"""What is open, what is recorded, and what NetWatch refuses to run with."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import nautobot, security
from app.config import Settings, settings
from app.models.audit import AuditEvent
from app.models.device import Device
from tests.test_auth_users import login, make_user

STRONG = "x" * 32

# Everything a stranger may call. Adding to this list should be a decision.
OPEN_ENDPOINTS = {
    ("GET", "/health"),
    ("POST", "/v1/auth/login"),
    ("POST", "/v1/webhooks/nautobot"),  # authenticated by signature
    # The dashboard has no login yet.
    ("GET", "/v1/devices"),
    ("GET", "/v1/devices/{device_id}"),
    ("GET", "/v1/devices/{device_id}/metrics"),
    ("GET", "/v1/metrics/latest"),
    ("GET", "/v1/poller/status"),
    ("GET", "/v1/sot/status"),
    ("GET", "/v1/drift"),
    ("GET", "/v1/drift/status"),
    ("GET", "/v1/drift/{event_id}"),
}


def audit_events(test_db, action):
    with test_db.session_factory() as db:
        return db.query(AuditEvent).filter(AuditEvent.action == action).all()


def test_only_listed_endpoints_answer_without_credentials(client):
    paths = client.app.openapi()["paths"]
    answered = set()
    for path, operations in paths.items():
        for method in operations:
            url = path.replace("{name}", "x")
            for param in ("device_id", "backup_id", "change_id", "event_id", "job_id"):
                url = url.replace(f"{{{param}}}", "1")
            if client.request(method.upper(), url).status_code != 401:
                answered.add((method.upper(), path))
    assert answered == OPEN_ENDPOINTS


def test_browsers_may_send_every_method_the_api_uses(client):
    methods = {m.upper() for ops in client.app.openapi()["paths"].values() for m in ops}
    for method in methods:
        resp = client.options(
            "/v1/devices",
            headers={"Origin": "http://dash.example", "Access-Control-Request-Method": method},
        )
        assert resp.status_code == 200, method


# --- startup checks ---


def make_settings(**overrides):
    return Settings(_env_file=None, **overrides)


@pytest.mark.parametrize("secret", ["", "changeme_jwt_secret", "changeme_32_random_chars", "short"])
def test_production_refuses_a_weak_jwt_secret(secret):
    with pytest.raises(ValidationError, match="JWT_SECRET"):
        make_settings(environment="production", postgres_password="real", jwt_secret=secret)


@pytest.mark.parametrize(
    "field", ["postgres_password", "nautobot_token", "nautobot_webhook_secret"]
)
def test_production_refuses_placeholder_secrets(field):
    values = {"postgres_password": "real", field: "changeme_40_hex_chars"}
    with pytest.raises(ValidationError, match=field.upper()):
        make_settings(environment="production", jwt_secret=STRONG, **values)


def test_refusal_does_not_print_the_secrets():
    with pytest.raises(ValidationError) as error:
        make_settings(environment="production", netmiko_password="switch-pw", jwt_secret="short")
    assert "switch-pw" not in str(error.value)


def test_production_starts_with_real_secrets():
    config = make_settings(environment="production", postgres_password="real", jwt_secret=STRONG)
    assert config.jwt_secret == STRONG
    assert not config.jwt_secret_is_temporary


@pytest.mark.parametrize("secret", ["", "changeme_jwt_secret"])
def test_development_never_signs_with_a_published_secret(secret):
    first = make_settings(environment="development", jwt_secret=secret)
    second = make_settings(environment="development", jwt_secret=secret)
    assert first.jwt_secret_is_temporary
    assert len(first.jwt_secret) >= 32
    assert first.jwt_secret != second.jwt_secret


# --- login ---


def test_repeated_failures_are_blocked_until_the_next_minute(client, test_db, limiter_clock):
    creds = make_user(test_db)
    wrong = {**creds, "password": "wrong"}
    for _ in range(settings.login_failures_per_user):
        assert login(client, wrong).status_code == 401
    blocked = login(client, creds)
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "60"
    limiter_clock.now += 60
    assert login(client, creds).status_code == 200


def test_one_address_cannot_lock_a_user_out_elsewhere(client, test_db):
    creds = make_user(test_db)
    for _ in range(settings.login_failures_per_user + 1):
        login(client, {**creds, "password": "wrong"})
    elsewhere = TestClient(client.app, client=("10.9.9.9", 1234))
    assert login(elsewhere, creds).status_code == 200


def test_trying_many_usernames_is_blocked(client, monkeypatch):
    monkeypatch.setattr(settings, "login_failures_per_address", 3)
    codes = [login(client, {"username": f"user{n}", "password": "x"}).status_code for n in range(4)]
    assert codes == [401, 401, 401, 429]


def test_successful_logins_are_never_limited(client, test_db):
    creds = make_user(test_db)
    for _ in range(settings.login_failures_per_user + 2):
        assert login(client, creds).status_code == 200


def test_unknown_and_known_users_cost_the_same_to_check(client, test_db, monkeypatch):
    """Counts the slow hash instead of timing it, which would be flaky."""
    make_user(test_db)
    make_user(test_db, username="gone", active=False)
    rounds = []
    real = security.hashlib.pbkdf2_hmac
    monkeypatch.setattr(
        security.hashlib, "pbkdf2_hmac", lambda *a: (rounds.append(a[3]), real(*a))[1]
    )
    for username in ("alice", "gone", "nobody"):
        login(client, {"username": username, "password": "wrong"})
    assert rounds == [security._PBKDF2_ROUNDS] * 3


def test_logins_are_audited_without_storing_unknown_names(client, test_db):
    creds = make_user(test_db)
    login(client, creds)
    login(client, {**creds, "password": "wrong"})
    login(client, {"username": "hunter2-typed-in-wrong-box", "password": ""})
    login(client, {"username": "hunter2-typed-in-wrong-box", "password": "x"})
    assert [e.actor for e in audit_events(test_db, "auth.login")] == ["alice"]
    failed = audit_events(test_db, "auth.login_failed")
    assert {e.actor for e in failed} == {"alice", "unknown"}
    assert not any("hunter2" in e.resource for e in failed)


# --- audit coverage ---


def test_device_lifecycle_is_audited(client, create_device, auth_headers, test_db):
    device = create_device(hostname="sw1", site="HQ")
    url = f"/v1/devices/{device['id']}"
    client.patch(url, json={"site": "Branch"}, headers=auth_headers)
    client.patch(url, json={"site": "Branch"}, headers=auth_headers)  # changes nothing
    client.delete(url, headers=auth_headers)

    (created,) = audit_events(test_db, "device.create")
    (updated,) = audit_events(test_db, "device.update")
    (deleted,) = audit_events(test_db, "device.delete")
    assert created.resource == updated.resource == deleted.resource == f"devices/{device['id']}"
    assert created.actor == "test-service"
    assert updated.detail == {"site": {"from": "HQ", "to": "Branch"}}
    assert deleted.detail["hostname"] == "sw1"


def test_rejected_duplicate_leaves_no_audit_record(client, create_device, auth_headers, test_db):
    create_device()
    payload = {"hostname": "copy", "ip_address": "10.0.0.1", "site": "HQ"}
    assert client.post("/v1/devices", json=payload, headers=auth_headers).status_code == 409
    assert len(audit_events(test_db, "device.create")) == 1


def test_job_creation_is_audited(client, make_api_key, test_db, monkeypatch):
    from app.routers import jobs as jobs_router

    monkeypatch.setattr(jobs_router, "enqueue_job", lambda job_id: None)
    key = make_api_key(name="runner", scopes="jobs:run")
    job = client.post("/v1/jobs", json={"type": "config_backup"}, headers={"X-API-Key": key}).json()
    (event,) = audit_events(test_db, "job.create")
    assert (event.actor, event.resource) == ("runner", f"jobs/{job['id']}")


def test_sync_is_audited_only_when_it_changed_something(client, make_api_key, test_db, monkeypatch):
    from tests.test_sot import NB_DEVICE

    monkeypatch.setattr(settings, "nautobot_token", "test-token")
    monkeypatch.setattr(nautobot, "fetch_nautobot_devices", lambda: [NB_DEVICE])
    headers = {"X-API-Key": make_api_key(name="syncer", scopes="sot:sync")}
    for _ in range(3):
        assert client.post("/v1/sot/sync", headers=headers).status_code == 200
    (event,) = audit_events(test_db, "sot.sync")
    assert event.actor == "syncer"
    assert event.detail == {"created": ["spine1"], "updated": [], "deactivated": []}
    with test_db.session_factory() as db:
        assert db.query(Device).count() == 1
