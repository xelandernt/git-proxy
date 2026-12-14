"""Management API behaviour that needs no upstream."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from git_proxy.audit import LoggingAuditSink
from git_proxy.config import Settings
from git_proxy.management import create_management_app
from git_proxy.proxy import Services, create_git_app
from git_proxy.sessions import InMemorySessionStore

from .conftest import FakeCredentialStore

AUTH = {"Authorization": "Bearer mgmt"}


@pytest.fixture
def services():
    settings = Settings(
        management_token="mgmt",
        providers={
            "bitbucket-internal": {
                "base_url": "https://bitbucket.example.com/scm/",
                "authentication": "bearer",
            }
        },
    )
    return Services(
        settings=settings,
        sessions=InMemorySessionStore(),
        credentials=FakeCredentialStore({}),
        audit=LoggingAuditSink(),
    )


@pytest.fixture
def api(services):
    return TestClient(create_management_app(services), headers=AUTH)


GRANT: dict[str, Any] = {
    "provider": "bitbucket-internal",
    "repository": "PROJECT/backend",
    "permissions": ["read", "write"],
    "credential_ref": "secrets/bitbucket/backend",
}


def policy(**overrides: Any) -> dict[str, Any]:
    return {
        "sandbox_id": "sandbox-123",
        "tenant_id": "tenant-456",
        "task_id": "TCK-123",
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "repositories": [GRANT],
    } | overrides


def test_session_lifecycle(api, services):
    created = api.post("/api/v1/sessions", json=policy())
    assert created.status_code == 201
    session = created.json()
    assert len(session["token"]) >= 40

    fetched = api.get(f"/api/v1/sessions/{session['id']}")
    assert fetched.status_code == 200
    assert "token" not in fetched.text  # neither the token nor its hash is readable later
    assert fetched.json()["policy"]["repositories"][0]["repository"] == "PROJECT/backend"

    assert api.get(f"/api/v1/sessions/{session['id']}/audit").json() == []
    assert api.delete(f"/api/v1/sessions/{session['id']}").status_code == 204
    assert api.get(f"/api/v1/sessions/{session['id']}").status_code == 404
    assert api.delete(f"/api/v1/sessions/{session['id']}").status_code == 404


def test_management_token_is_required(api):
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer wrong"}):
        assert api.post("/api/v1/sessions", json=policy(), headers=headers).status_code == 401
    assert api.get("/health", headers={"Authorization": ""}).status_code == 200


@pytest.mark.parametrize(
    "bad",
    [
        {"expires_at": "2020-01-01T00:00:00Z"},
        {"expires_at": "2030-01-01T00:00:00"},  # no timezone
        {"repositories": [GRANT | {"provider": "unknown"}]},
        {"repositories": [GRANT | {"permissions": ["admin"]}]},
        {"repositories": [GRANT | {"repository": "../etc"}]},
        {"repositories": [GRANT | {"allowed_push_refs": ["refs/heads/x"]}]},
    ],
)
def test_invalid_policies_are_rejected(api, bad):
    assert api.post("/api/v1/sessions", json=policy(**bad)).status_code == 422
    session = api.post("/api/v1/sessions", json=policy()).json()
    assert api.patch(f"/api/v1/sessions/{session['id']}", json=bad).status_code == 422


def test_git_endpoint_asks_for_credentials_and_audits_the_refusal(services, caplog):
    caplog.set_level("INFO")
    with TestClient(create_git_app(services)) as git:
        response = git.get(
            "/bitbucket-internal/PROJECT/backend.git/info/refs?service=git-upload-pack"
        )
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic")
    assert '"reason":"authentication required"' in caplog.text
