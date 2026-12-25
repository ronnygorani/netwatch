import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import rate_limit
from app.auth import generate_key, hash_key
from app.database import Base, get_db
from app.main import create_app
from app.models.api_key import ApiKey


@pytest.fixture(autouse=True)
def limiter_clock(monkeypatch):
    """Frozen: a test crossing a real minute boundary would get a fresh allowance."""
    clock = SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(time=lambda: clock.now))
    rate_limit.limiter.reset()
    return clock


@pytest.fixture
def test_db():
    """Fresh database per test: no shared state, any run order.

    Local default is in-memory SQLite (fast path). CI sets TEST_DATABASE_URL
    to the real Postgres service so tests exercise the production engine.
    StaticPool is required for in-memory SQLite: every new connection would
    otherwise get its own empty database.
    """
    url = os.getenv("TEST_DATABASE_URL", "sqlite:///:memory:")
    if url.startswith("sqlite"):
        engine = create_engine(
            url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        # SQLite defaults FKs off; enable so CASCADE behavior matches Postgres.
        @event.listens_for(engine, "connect")
        def _enable_sqlite_fks(dbapi_connection, _):
            dbapi_connection.execute("PRAGMA foreign_keys=ON")
    else:
        engine = create_engine(url)

    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    yield SimpleNamespace(engine=engine, session_factory=session_factory)
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def client(test_db):
    """App wired to the per-test database. No lifespan (tables exist already)."""

    def override_get_db():
        db = test_db.session_factory()
        try:
            yield db
        finally:
            db.close()

    app = create_app()
    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


@pytest.fixture
def make_api_key(test_db):
    """Factory: mint an API key in the test DB, return the raw key."""

    def _make(name="test-service", scopes="devices:write metrics:write", is_active=True):
        raw_key = generate_key()
        with test_db.session_factory() as db:
            db.add(
                ApiKey(name=name, key_hash=hash_key(raw_key), scopes=scopes, is_active=is_active)
            )
            db.commit()
        return raw_key

    return _make


@pytest.fixture
def auth_headers(make_api_key):
    """Headers for a fully-scoped service identity — used by all write tests."""
    return {"X-API-Key": make_api_key()}


@pytest.fixture
def create_device(client, auth_headers):
    """Factory fixture: POST a device and return the created resource."""

    def _create(hostname="SW-01", ip_address="10.0.0.1", site="HQ", **extra):
        payload = {"hostname": hostname, "ip_address": ip_address, "site": site, **extra}
        resp = client.post("/v1/devices", json=payload, headers=auth_headers)
        assert resp.status_code == 201, resp.text
        return resp.json()

    return _create
