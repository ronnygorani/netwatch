HEARTBEAT = {
    "name": "poller",
    "devices_polled": 5,
    "failures": 1,
    "cycle_seconds": 12.5,
    "interval_seconds": 60,
}


def test_heartbeat_requires_key(client):
    assert client.post("/v1/poller/heartbeat", json=HEARTBEAT).status_code == 401


def test_heartbeat_requires_metrics_write_scope(client, make_api_key):
    raw_key = make_api_key(name="devices-only", scopes="devices:write")
    resp = client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers={"X-API-Key": raw_key})
    assert resp.status_code == 403


def test_heartbeat_creates_status_row(client, auth_headers):
    resp = client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers=auth_headers)
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "poller"
    assert data["devices_polled"] == 5
    assert data["last_seen_at"] is not None

    status = client.get("/v1/poller/status")
    assert status.status_code == 200
    assert len(status.json()) == 1


def test_heartbeat_upserts_single_row(client, auth_headers):
    client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers=auth_headers)
    first = client.get("/v1/poller/status").json()[0]

    updated = {**HEARTBEAT, "devices_polled": 9, "failures": 0}
    client.post("/v1/poller/heartbeat", json=updated, headers=auth_headers)

    rows = client.get("/v1/poller/status").json()
    assert len(rows) == 1
    assert rows[0]["devices_polled"] == 9
    assert rows[0]["last_seen_at"] >= first["last_seen_at"]


def test_heartbeat_rejects_negative_counts(client, auth_headers):
    bad = {**HEARTBEAT, "devices_polled": -1}
    resp = client.post("/v1/poller/heartbeat", json=bad, headers=auth_headers)
    assert resp.status_code == 422


def test_status_read_is_open(client):
    assert client.get("/v1/poller/status").status_code == 200


def test_stable_network_does_not_requeue_sweeps(client, auth_headers, test_db):
    """A sweep that stored nothing still counts as a sweep (FM-A10)."""
    from datetime import UTC, datetime

    from app.models.job import Job

    client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers=auth_headers)
    with test_db.session_factory() as db:
        job = db.query(Job).filter(Job.type == "config_backup").one()
        job.status = "succeeded"
        job.started_at = job.finished_at = datetime.now(UTC)
        db.commit()

    client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers=auth_headers)
    with test_db.session_factory() as db:
        assert db.query(Job).filter(Job.type == "config_backup").count() == 1


def test_lost_sweep_does_not_block_later_ones(client, auth_headers, test_db):
    """A job the broker lost once blocked every scheduled sweep for months (FM-A11)."""
    from datetime import UTC, datetime, timedelta

    from app.models.job import Job

    with test_db.session_factory() as db:
        lost = Job(
            type="config_backup",
            params={},
            requested_by="scheduler",
            created_at=datetime.now(UTC) - timedelta(days=139),
        )
        db.add(lost)
        db.commit()
        lost_id = lost.id

    client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers=auth_headers)
    with test_db.session_factory() as db:
        assert db.get(Job, lost_id).status == "failed"
        fresh = db.query(Job).filter(Job.id != lost_id).one()
        assert fresh.status == "queued"


def test_recent_jobs_are_left_alone(client, auth_headers, test_db):
    from datetime import UTC, datetime

    from app.models.job import Job

    with test_db.session_factory() as db:
        db.add_all(
            [
                Job(type="config_backup", params={}, requested_by="s"),
                Job(
                    type="config_backup",
                    params={},
                    requested_by="s",
                    status="running",
                    started_at=datetime.now(UTC),
                ),
            ]
        )
        db.commit()
    client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers=auth_headers)
    with test_db.session_factory() as db:
        assert sorted(j.status for j in db.query(Job)) == ["queued", "running"]


def _finished_sweep(test_db, *, status, minutes_ago, params=None):
    from datetime import UTC, datetime, timedelta

    from app.models.job import Job

    when = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    with test_db.session_factory() as db:
        db.add(
            Job(
                type="config_backup",
                params=params or {},
                requested_by="s",
                status=status,
                started_at=when,
                finished_at=when,
            )
        )
        db.commit()


def _queued_sweeps(client, auth_headers, test_db) -> int:
    from app.models.job import Job

    client.post("/v1/poller/heartbeat", json=HEARTBEAT, headers=auth_headers)
    with test_db.session_factory() as db:
        return db.query(Job).filter(Job.status == "queued").count()


def test_failed_sweep_is_not_retried_on_every_heartbeat(client, auth_headers, test_db):
    _finished_sweep(test_db, status="failed", minutes_ago=2)
    assert _queued_sweeps(client, auth_headers, test_db) == 0


def test_failed_sweep_is_retried_before_the_full_interval(client, auth_headers, test_db):
    _finished_sweep(test_db, status="failed", minutes_ago=20)
    assert _queued_sweeps(client, auth_headers, test_db) == 1


def test_backup_of_one_device_does_not_postpone_the_sweep(client, auth_headers, test_db):
    _finished_sweep(test_db, status="succeeded", minutes_ago=1, params={"device_ids": [1]})
    assert _queued_sweeps(client, auth_headers, test_db) == 1
