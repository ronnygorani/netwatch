"""The command-line tools that create the first logins and keys."""

import io
import sys

import pytest

from app import create_api_key, create_user
from app.auth import hash_key
from app.models.api_key import ApiKey
from app.models.audit import AuditEvent
from app.models.user import User
from tests.test_auth_users import login


@pytest.fixture
def run(test_db, monkeypatch, capsys):
    def _run(module, *args, stdin=""):
        monkeypatch.setattr(module, "SessionLocal", test_db.session_factory)
        monkeypatch.setattr(sys, "argv", ["prog", *args])
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        module.main()
        return capsys.readouterr().out

    return _run


def test_first_admin_can_log_in(run, client, test_db):
    run(create_user, "root", "admin", stdin="long-enough\n")
    assert login(client, {"username": "root", "password": "long-enough"}).status_code == 200
    with test_db.session_factory() as db:
        event = db.query(AuditEvent).filter(AuditEvent.action == "user.create").one()
        assert (event.actor, event.detail) == ("command-line", {"role": "admin"})


def test_rejected_password_is_not_printed(run, test_db):
    with pytest.raises(SystemExit) as error:
        run(create_user, "root", "admin", stdin="short77\n")
    assert "password" in str(error.value)
    assert "short77" not in str(error.value)
    with test_db.session_factory() as db:
        assert db.query(User).count() == 0


def test_unknown_role_is_refused(run):
    with pytest.raises(SystemExit, match="role"):
        run(create_user, "root", "superuser", stdin="long-enough\n")


def test_key_is_usable_and_audited(run, client, test_db):
    out = run(create_api_key, "poller", "metrics:write sot:sync")
    raw = next(word for word in out.split() if word.startswith("nwk_"))
    with test_db.session_factory() as db:
        key = db.query(ApiKey).one()
        assert key.key_hash == hash_key(raw)
        assert key.scopes == "metrics:write sot:sync"
        event = db.query(AuditEvent).filter(AuditEvent.action == "api_key.create").one()
        assert raw not in str(event.detail)


def test_misspelled_scope_is_refused(run):
    with pytest.raises(SystemExit, match="metrics:write"):
        run(create_api_key, "poller", "metric:write")


def test_duplicate_key_name_is_a_clear_message(run):
    run(create_api_key, "poller", "metrics:write")
    with pytest.raises(SystemExit, match="already exists"):
        run(create_api_key, "poller", "metrics:write")
