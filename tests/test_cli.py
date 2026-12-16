"""The CLI's repository and token commands against a management API on a local port."""

import json
from typing import Any

import pytest

from gitairlock.cli import app
from gitairlock.config import Settings
from gitairlock.management import create_management_app
from gitairlock.proxy import Services

from .conftest import ServerThread
from .test_management import REPOSITORY, UPSTREAM_SECRET, token_request


@pytest.fixture
def url(monkeypatch):
    server = ServerThread(create_management_app(Services(Settings(management_token="mgmt"))))
    monkeypatch.setenv("GITAIRLOCK_MANAGEMENT_URL", server.start())
    monkeypatch.setenv("GITAIRLOCK_MANAGEMENT_TOKEN", "mgmt")
    yield
    server.stop()


@pytest.fixture
def write(tmp_path):
    def write(name: str, content: Any) -> str:
        path = tmp_path / name
        path.write_text(json.dumps(content))
        return str(path)

    return write


def run(capsys, *args: str) -> Any:
    app(list(args), result_action="return_value")
    out = capsys.readouterr().out
    return json.loads(out) if out else None


def test_repository_and_token_commands(url, capsys, write):
    created = run(capsys, "repository", "create", write("repository.json", REPOSITORY))
    assert created["name"] == "backend"
    assert UPSTREAM_SECRET not in json.dumps(created)
    assert run(capsys, "repository", "list") == {"items": [created], "next": None}
    run(capsys, "repository", "create", write("second.json", REPOSITORY | {"name": "second"}))
    first_page = run(capsys, "repository", "list", "--limit", "1")
    assert first_page == {"items": [created], "next": "backend"}
    rest = run(capsys, "repository", "list", "--limit", "1", "--after", first_page["next"])
    assert [r["name"] for r in rest["items"]] == ["second"]
    assert run(capsys, "repository", "get", "backend") == created

    changes = write("changes.json", {"permissions": ["read"]})
    assert run(capsys, "repository", "update", "backend", changes)["permissions"] == ["read"]

    token = run(capsys, "token", "create", "backend", write("token.json", token_request()))
    assert token["token"]
    token_id = token["id"]
    assert [t["id"] for t in run(capsys, "token", "list", "backend")["items"]] == [token_id]
    assert run(capsys, "token", "list", "backend", "--after", token_id)["items"] == []
    assert run(capsys, "token", "get", "backend", token_id)["permissions"] is None

    narrower = write("narrower.json", {"permissions": ["read"]})
    updated = run(capsys, "token", "update", "backend", token_id, narrower)
    assert updated["permissions"] == ["read"]

    assert run(capsys, "token", "revoke", "backend", token_id) is None
    with pytest.raises(SystemExit, match="404"):
        run(capsys, "token", "get", "backend", token_id)

    assert run(capsys, "repository", "delete", "backend") is None
    with pytest.raises(SystemExit, match="404"):
        run(capsys, "repository", "get", "backend")


def test_errors_are_reported(url, capsys, write, monkeypatch):
    run(capsys, "repository", "create", write("repository.json", REPOSITORY))
    expired = write("expired.json", token_request(expires_at="2020-01-01T00:00:00Z"))
    with pytest.raises(SystemExit, match="422"):
        run(capsys, "token", "create", "backend", expired)

    monkeypatch.setenv("GITAIRLOCK_MANAGEMENT_TOKEN", "wrong")
    with pytest.raises(SystemExit, match="401"):
        run(capsys, "repository", "get", "backend")

    monkeypatch.delenv("GITAIRLOCK_MANAGEMENT_TOKEN")
    with pytest.raises(SystemExit, match="GITAIRLOCK_MANAGEMENT_TOKEN"):
        run(capsys, "repository", "get", "backend")
