"""The CLI's session commands against a management API on a local port."""

import json
from typing import Any

import pytest

from git_proxy.audit import LoggingAuditSink
from git_proxy.cli import app
from git_proxy.config import Settings
from git_proxy.management import create_management_app
from git_proxy.proxy import Services
from git_proxy.sessions import InMemorySessionStore

from .conftest import FakeCredentialStore, ServerThread
from .test_management import policy


@pytest.fixture
def url(monkeypatch):
    settings = Settings(
        management_token="mgmt",
        providers={
            "bitbucket-internal": {
                "base_url": "https://bitbucket.example.com/scm/",
                "authentication": "bearer",
            }
        },
    )
    services = Services(
        settings, InMemorySessionStore(), FakeCredentialStore({}), LoggingAuditSink()
    )
    server = ServerThread(create_management_app(services))
    monkeypatch.setenv("GIT_PROXY_MANAGEMENT_URL", server.start())
    monkeypatch.setenv("GIT_PROXY_MANAGEMENT_TOKEN", "mgmt")
    yield
    server.stop()


def run(capsys, *args: str) -> Any:
    app(list(args), result_action="return_value")
    out = capsys.readouterr().out
    return json.loads(out) if out else None


def test_session_commands(url, capsys, tmp_path):
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(policy()))

    created = run(capsys, "session", "create", str(policy_file))
    assert created["token"]
    session_id = created["id"]

    assert run(capsys, "session", "get", session_id)["policy"]["sandbox_id"] == "sandbox-123"

    changes = tmp_path / "changes.json"
    changes.write_text(json.dumps({"repositories": []}))
    assert (
        run(capsys, "session", "update", session_id, str(changes))["policy"]["repositories"] == []
    )

    assert run(capsys, "session", "audit", session_id) == []
    assert run(capsys, "session", "revoke", session_id) is None
    with pytest.raises(SystemExit, match="404"):
        run(capsys, "session", "get", session_id)


def test_errors_are_reported(url, capsys, tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(policy(expires_at="2020-01-01T00:00:00Z")))
    with pytest.raises(SystemExit, match="422"):
        run(capsys, "session", "create", str(bad))

    monkeypatch.setenv("GIT_PROXY_MANAGEMENT_TOKEN", "wrong")
    with pytest.raises(SystemExit, match="401"):
        run(capsys, "session", "get", "x")

    monkeypatch.delenv("GIT_PROXY_MANAGEMENT_TOKEN")
    with pytest.raises(SystemExit, match="GIT_PROXY_MANAGEMENT_TOKEN"):
        run(capsys, "session", "get", "x")
