"""What crosses the proxy in each direction, checked against an upstream that records it."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gitairlock.config import Settings
from gitairlock.management import create_management_app
from gitairlock.models import Token
from gitairlock.proxy import Services, create_git_app
from gitairlock.stores import hash_token

from .conftest import ServerThread

REFS = "/info/refs?service=git-upload-pack"


class RecordingUpstream:
    """Answers every request the same way and keeps the headers it was sent."""

    def __init__(self) -> None:
        self.status = 200
        self.headers = {"content-type": "application/x-git-upload-pack-advertisement"}
        self.received: list[dict[str, str]] = []

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        self.received.append({k.decode(): v.decode() for k, v in scope["headers"]})
        headers = [(k.encode(), v.encode()) for k, v in self.headers.items()]
        await send({"type": "http.response.start", "status": self.status, "headers": headers})
        await send({"type": "http.response.body", "body": b"0000"})


class Harness:
    def __init__(
        self, upstream: RecordingUpstream, url: str, services: Services, git: TestClient
    ) -> None:
        self.upstream = upstream
        self.url = url
        self.services = services
        self.git = git

    def token(self, name: str, secret: str, permissions: list[str] | None = None) -> str:
        """Register a bearer repository and return a token for it."""
        api = TestClient(
            create_management_app(self.services), headers={"Authorization": "Bearer mgmt"}
        )
        repository = {
            "name": name,
            "upstream_url": f"{self.url}/acme/{name}.git",
            "authentication": "bearer",
            "secret": secret,
            "permissions": ["read", "write"],
        }
        assert api.post("/api/v1/repositories", json=repository).status_code == 201
        request: dict[str, Any] = {
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        }
        if permissions:
            request["permissions"] = permissions
        return api.post(f"/api/v1/repositories/{name}/tokens", json=request).json()["token"]


@pytest.fixture
def harness():
    upstream = RecordingUpstream()
    server = ServerThread(upstream)
    url = server.start()
    services = Services(Settings(management_token="mgmt", allow_insecure_upstream=True))
    with TestClient(create_git_app(services)) as git:
        yield Harness(upstream, url, services, git)
    server.stop()


def test_only_the_repository_credential_and_git_headers_reach_the_upstream(harness):
    token = harness.token("backend", "upstream-secret")

    harness.git.get(
        f"/backend.git{REFS}",
        auth=("sandbox", token),
        headers={
            "Cookie": "session=from-the-sandbox",
            "X-Forwarded-For": "10.0.0.1",
            "User-Agent": "git/2.47.0",
            "Git-Protocol": "version=2",
        },
    )

    (received,) = harness.upstream.received
    assert received["authorization"] == "Bearer upstream-secret"
    assert received["user-agent"] == "git/2.47.0"
    assert received["git-protocol"] == "version=2"
    assert "cookie" not in received
    assert "x-forwarded-for" not in received
    assert token not in str(received)


def test_only_git_headers_come_back_from_the_upstream(harness):
    token = harness.token("backend", "upstream-secret")
    harness.upstream.headers |= {"set-cookie": "SESSIONID=upstream", "x-internal-host": "git-07"}

    response = harness.git.get(f"/backend.git{REFS}", auth=("sandbox", token))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-git-upload-pack-advertisement"
    assert "set-cookie" not in response.headers
    assert "x-internal-host" not in response.headers


def test_an_upstream_cookie_is_not_replayed_for_another_repository(harness):
    first = harness.token("first", "first-secret")
    second = harness.token("second", "second-secret")
    harness.upstream.headers["set-cookie"] = "SESSIONID=first-identity; Path=/"

    harness.git.get(f"/first.git{REFS}", auth=("sandbox", first))
    harness.git.get(f"/second.git{REFS}", auth=("sandbox", second))
    harness.git.get(f"/first.git{REFS}", auth=("sandbox", first))

    assert [r["authorization"] for r in harness.upstream.received] == [
        "Bearer first-secret",
        "Bearer second-secret",
        "Bearer first-secret",
    ]
    assert all("cookie" not in r for r in harness.upstream.received)


@pytest.mark.parametrize(
    ("upstream_status", "status"),
    [
        (302, 502),  # never followed
        (401, 502),  # the proxy's credential was refused; not the sandbox's fault
        (403, 403),
        (404, 404),
        (500, 500),
    ],
)
def test_upstream_failures(harness, upstream_status, status):
    token = harness.token("backend", "upstream-secret")
    harness.upstream.status = upstream_status
    # Reachable, so that following the redirect would show up as a second request.
    harness.upstream.headers["location"] = f"{harness.url}/elsewhere"

    response = harness.git.get(f"/backend.git{REFS}", auth=("sandbox", token))

    assert response.status_code == status
    assert "location" not in response.headers
    assert len(harness.upstream.received) == 1


def test_secrets_stay_out_of_the_logs_at_every_level(harness, caplog):
    caplog.set_level(logging.DEBUG)
    token = harness.token("backend", "upstream-secret")

    harness.git.get(f"/backend.git{REFS}", auth=("sandbox", token))
    harness.upstream.status = 401
    harness.git.get(f"/backend.git{REFS}", auth=("sandbox", token))

    assert len(harness.upstream.received) == 2
    assert "upstream-secret" not in caplog.text
    assert token not in caplog.text


async def test_refusals_never_reach_the_upstream(harness):
    read_only = harness.token("backend", "upstream-secret", ["read"])
    other = harness.token("other", "other-secret")
    now = datetime.now(UTC)
    await harness.services.store.put_token(
        Token(
            id="expired",
            repository="backend",
            token_hash=hash_token("expired-token"),
            created_at=now - timedelta(hours=2),
            expires_at=now - timedelta(hours=1),
        )
    )

    def status(method: str, path: str, token: str | None) -> int:
        auth = ("sandbox", token) if token else None
        return harness.git.request(method, path, auth=auth).status_code

    assert status("GET", f"/backend.git{REFS}", None) == 401
    assert status("GET", f"/backend.git{REFS}", "unknown-token") == 401
    assert status("GET", f"/backend.git{REFS}", "expired-token") == 401
    assert status("GET", f"/backend.git{REFS}", other) == 403
    # A push that skips the ref advertisement is refused as well.
    assert status("POST", "/backend.git/git-receive-pack", read_only) == 403
    assert status("GET", "/backend.git/info/refs?service=git-receive-pack", read_only) == 403
    assert harness.upstream.received == []
