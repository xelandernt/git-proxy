"""Management API behaviour that needs no upstream."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gitairlock.config import Settings
from gitairlock.management import create_management_app
from gitairlock.models import Token
from gitairlock.proxy import Services, create_git_app
from gitairlock.stores import hash_token

AUTH = {"Authorization": "Bearer mgmt"}
UPSTREAM_SECRET = "upstream-secret-value"

REPOSITORY: dict[str, Any] = {
    "name": "backend",
    "upstream_url": "https://bitbucket.example.com/scm/PROJECT/backend.git",
    "authentication": "bearer",
    "secret": UPSTREAM_SECRET,
    "permissions": ["read", "write"],
}


def token_request(**overrides: Any) -> dict[str, Any]:
    return {"expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()} | overrides


@pytest.fixture
def services():
    return Services(Settings(management_token="mgmt"))


@pytest.fixture
def api(services):
    return TestClient(create_management_app(services), headers=AUTH)


@pytest.fixture
def backend(api):
    assert api.post("/api/v1/repositories", json=REPOSITORY).status_code == 201
    return "/api/v1/repositories/backend"


def test_a_new_proxy_has_no_repositories(api):
    assert api.get("/api/v1/repositories").json() == {"items": [], "next": None}


def test_repository_lifecycle(api):
    created = api.post("/api/v1/repositories", json=REPOSITORY)
    assert created.status_code == 201
    assert created.json() == {
        "name": "backend",
        "upstream_url": "https://bitbucket.example.com/scm/PROJECT/backend.git",
        "authentication": "bearer",
        "username": None,
        "permissions": ["read", "write"],
    }
    assert api.post("/api/v1/repositories", json=REPOSITORY).status_code == 409

    assert api.get("/api/v1/repositories/backend").json() == created.json()
    assert api.get("/api/v1/repositories").json() == {"items": [created.json()], "next": None}

    updated = api.patch("/api/v1/repositories/backend", json={"permissions": ["read"]})
    assert updated.status_code == 200
    assert updated.json() == created.json() | {"permissions": ["read"]}

    assert api.delete("/api/v1/repositories/backend").status_code == 204
    for call in (api.get, api.delete):
        assert call("/api/v1/repositories/backend").status_code == 404
    assert api.patch("/api/v1/repositories/backend", json={}).status_code == 404


async def test_updating_a_repository_keeps_what_is_not_mentioned(api, backend, services):
    assert api.patch(backend, json={"secret": "rotated"}).status_code == 200

    stored = await services.store.get_repository("backend")
    assert stored.secret.get_secret_value() == "rotated"
    assert stored.permissions == ["read", "write"]
    assert stored.authorization_header() == "Bearer rotated"


def pages(api, path: str, limit: int) -> list[list[dict[str, Any]]]:
    """Follow ``next`` from the first page to the last."""
    found, after = [], None
    while True:
        params = {"limit": limit} | ({"after": after} if after else {})
        body = api.get(path, params=params).json()
        found.append(body["items"])
        after = body["next"]
        if after is None:
            return found


def test_repositories_are_listed_in_pages_by_name(api):
    names = ["delta", "alpha", "echo", "charlie", "bravo"]
    for name in names:
        assert api.post("/api/v1/repositories", json=REPOSITORY | {"name": name}).status_code == 201

    listed = pages(api, "/api/v1/repositories", limit=2)

    assert [[r["name"] for r in page] for page in listed] == [
        ["alpha", "bravo"],
        ["charlie", "delta"],
        ["echo"],
    ]
    # A page that is exactly full is the last one: no empty page follows it.
    assert [len(page) for page in pages(api, "/api/v1/repositories", limit=5)] == [5]
    assert api.get("/api/v1/repositories", params={"after": "echo"}).json()["items"] == []


def test_tokens_are_listed_in_pages_for_their_repository_only(api, backend):
    other = "/api/v1/repositories/other"
    assert api.post("/api/v1/repositories", json=REPOSITORY | {"name": "other"}).status_code == 201
    ids = sorted(api.post(f"{backend}/tokens", json=token_request()).json()["id"] for _ in range(5))
    api.post(f"{other}/tokens", json=token_request())

    listed = pages(api, f"{backend}/tokens", limit=2)

    assert [[t["id"] for t in page] for page in listed] == [ids[:2], ids[2:4], ids[4:]]
    assert len(api.get(f"{backend}/tokens").json()["items"]) == 5
    assert len(api.get(f"{other}/tokens").json()["items"]) == 1


@pytest.mark.parametrize("limit", [0, -1, 1001, "many"])
def test_page_size_is_bounded(api, backend, limit):
    assert api.get("/api/v1/repositories", params={"limit": limit}).status_code == 422
    assert api.get(f"{backend}/tokens", params={"limit": limit}).status_code == 422


def test_the_page_cursor_is_bounded(api, backend):
    # Longer than any name or id, and than a store's key may be.
    for path in ("/api/v1/repositories", f"{backend}/tokens"):
        assert api.get(path, params={"after": "a" * 255}).status_code == 200
        assert api.get(path, params={"after": "a" * 256}).status_code == 422


def test_the_upstream_secret_is_never_returned(api, backend):
    responses = [
        api.get(backend),
        api.get("/api/v1/repositories"),
        api.patch(backend, json={"permissions": ["read"]}),
        # Rejected requests must not echo the secret back either.
        api.post("/api/v1/repositories", json=REPOSITORY | {"authentication": "basic"}),
        api.post("/api/v1/repositories", json=REPOSITORY | {"name": "bad/name"}),
        api.patch(backend, json={"secret": UPSTREAM_SECRET, "authentication": "basic"}),
    ]

    assert [r.status_code for r in responses] == [200, 200, 200, 422, 422, 422]
    assert all(UPSTREAM_SECRET not in r.text for r in responses)


def test_token_lifecycle(api, backend):
    created = api.post(f"{backend}/tokens", json=token_request(permissions=["read"]))
    assert created.status_code == 201
    token = created.json()
    assert len(token["token"]) >= 40
    assert token["repository"] == "backend"
    assert token["permissions"] == ["read"]
    assert token["expired"] is False

    fetched = api.get(f"{backend}/tokens/{token['id']}")
    assert fetched.status_code == 200
    assert "token" not in fetched.text  # neither the token nor its hash is readable later
    assert api.get(f"{backend}/tokens").json() == {"items": [fetched.json()], "next": None}

    later = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    updated = api.patch(f"{backend}/tokens/{token['id']}", json={"expires_at": later})
    assert updated.status_code == 200
    assert updated.json()["expires_at"] != token["expires_at"]
    assert updated.json()["permissions"] == ["read"]

    assert api.delete(f"{backend}/tokens/{token['id']}").status_code == 204
    assert api.get(f"{backend}/tokens/{token['id']}").status_code == 404
    assert api.delete(f"{backend}/tokens/{token['id']}").status_code == 404
    assert api.get(f"{backend}/tokens").json() == {"items": [], "next": None}


def test_a_token_without_permissions_follows_its_repository(api, backend):
    token = api.post(f"{backend}/tokens", json=token_request()).json()
    assert token["permissions"] is None

    restricted = api.patch(f"{backend}/tokens/{token['id']}", json={"permissions": ["write"]})
    assert restricted.json()["permissions"] == ["write"]
    lifted = api.patch(f"{backend}/tokens/{token['id']}", json={"permissions": None})
    assert lifted.json()["permissions"] is None


def test_tokens_belong_to_one_repository(api, backend):
    token = api.post(f"{backend}/tokens", json=token_request()).json()
    other = REPOSITORY | {"name": "other"}
    assert api.post("/api/v1/repositories", json=other).status_code == 201

    assert api.get(f"/api/v1/repositories/other/tokens/{token['id']}").status_code == 404
    assert api.delete(f"/api/v1/repositories/other/tokens/{token['id']}").status_code == 404
    assert api.get("/api/v1/repositories/other/tokens").json() == {"items": [], "next": None}
    assert api.post("/api/v1/repositories/missing/tokens", json=token_request()).status_code == 404
    assert api.get("/api/v1/repositories/missing/tokens").status_code == 404


def test_the_name_of_a_repository_cannot_be_changed(api, backend):
    assert api.patch(backend, json={"name": "renamed"}).status_code == 422
    assert [r["name"] for r in api.get("/api/v1/repositories").json()["items"]] == ["backend"]


async def test_deleting_a_repository_deletes_its_tokens(api, backend, services):
    token = api.post(f"{backend}/tokens", json=token_request()).json()

    assert api.delete(backend).status_code == 204
    assert await services.store.page_tokens("backend", after=None, limit=10) == []
    assert api.post("/api/v1/repositories", json=REPOSITORY).status_code == 201

    assert api.get(f"{backend}/tokens").json() == {"items": [], "next": None}
    assert api.get(f"{backend}/tokens/{token['id']}").status_code == 404


async def test_a_new_repository_does_not_inherit_tokens_left_in_the_store(api, services):
    now = datetime.now(UTC)
    leftover = Token(
        id="leftover",
        repository="backend",
        token_hash="0" * 64,
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )
    await services.store.put_token(leftover)

    assert api.post("/api/v1/repositories", json=REPOSITORY).status_code == 201

    assert await services.store.get_token("leftover") is None


@pytest.mark.parametrize("authorization", ["", "Bearer", "Bearer ", "Bearer wrong", "Basic mgmt"])
def test_every_api_route_needs_the_management_token(api, backend, authorization):
    token = api.post(f"{backend}/tokens", json=token_request()).json()
    operations = [
        (method, path.format(name="backend", token_id=token["id"]))
        for path, methods in api.app.openapi()["paths"].items()
        if path.startswith("/api/v1")
        for method in methods
    ]
    assert len(operations) == 10

    for method, path in operations:
        response = api.request(method, path, json={}, headers={"Authorization": authorization})
        assert response.status_code == 401, (method, path)
    assert api.get("/health", headers={"Authorization": authorization}).status_code == 200


async def test_only_the_hash_of_a_token_is_stored(api, backend, services):
    created = api.post(f"{backend}/tokens", json=token_request()).json()

    stored = await services.store.get_token(created["id"])

    assert stored.token_hash == hash_token(created["token"])
    assert created["token"] not in stored.model_dump_json()


def test_a_token_wider_than_its_narrowed_repository_can_still_be_extended(api, backend):
    token = api.post(f"{backend}/tokens", json=token_request(permissions=["read", "write"])).json()
    assert api.patch(backend, json={"permissions": ["read"]}).status_code == 200
    later = (datetime.now(UTC) + timedelta(days=1)).isoformat()

    extended = api.patch(f"{backend}/tokens/{token['id']}", json={"expires_at": later})
    widened = api.patch(f"{backend}/tokens/{token['id']}", json={"permissions": ["read", "write"]})

    assert extended.status_code == 200
    assert widened.status_code == 422


async def test_an_expired_token_cannot_be_revived(api, backend, services):
    now = datetime.now(UTC)
    expired = Token(
        id="expired",
        repository="backend",
        token_hash="1" * 64,
        created_at=now - timedelta(hours=2),
        expires_at=now - timedelta(hours=1),
    )
    await services.store.put_token(expired)

    response = api.patch(f"{backend}/tokens/expired", json=token_request())

    assert response.status_code == 409
    assert (await services.store.get_token("expired")).is_expired()


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "nested/name"},
        {"name": "../etc"},
        {"name": ".hidden"},
        {"name": "backend.git"},
        {"upstream_url": "http://bitbucket.example.com/scm/PROJECT/backend.git"},
        {"upstream_url": "ssh://git@bitbucket.example.com/PROJECT/backend.git"},
        {"upstream_url": "https://user:password@bitbucket.example.com/PROJECT/backend.git"},
        {"upstream_url": "https://bitbucket.example.com/PROJECT/backend.git?x=1"},
        {"upstream_url": "https://bitbucket.example.com/PROJECT/backend.git#main"},
        {"upstream_url": "https://bitbucket.example.com/PROJECT/backend.git?"},
        {"upstream_url": "https://bitbucket.example.com/PROJECT/backend.git#"},
        {"authentication": "digest"},
        {"authentication": "basic"},  # no username
        {"authentication": "basic", "username": "a:b"},
        {"secret": ""},
        {"secret": "from-a-file\n"},
        {"secret": "two\nlines"},
        {"secret": "bearer-tök€n"},  # cannot be sent in a header
        {"secret": "bearer token"},
        {"permissions": []},
        {"permissions": ["admin"]},
        {"permisions": ["read"]},  # a mistyped field is not ignored
    ],
)
def test_invalid_repositories_are_rejected(api, bad):
    assert api.post("/api/v1/repositories", json=REPOSITORY | bad).status_code == 422
    if "name" not in bad:
        assert api.post("/api/v1/repositories", json=REPOSITORY).status_code == 201
        assert api.patch("/api/v1/repositories/backend", json=bad).status_code == 422


def test_plain_http_upstream_needs_the_launch_setting():
    services = Services(Settings(management_token="mgmt", allow_insecure_upstream=True))
    api = TestClient(create_management_app(services), headers=AUTH)
    insecure = REPOSITORY | {"upstream_url": "http://127.0.0.1:3000/PROJECT/backend.git"}
    assert api.post("/api/v1/repositories", json=insecure).status_code == 201


@pytest.mark.parametrize(
    "bad",
    [
        {"expires_at": "2020-01-01T00:00:00Z"},
        {"expires_at": "2030-01-01T00:00:00"},  # no timezone
        {"expires_at": None},
        {"permissions": ["write"]},  # beyond what the repository allows
        {"permissions": ["admin"]},
        {"permissions": []},
        {"permission": ["read"]},  # mistyped: must not become an unrestricted token
    ],
)
def test_invalid_tokens_are_rejected(api, bad):
    read_only = REPOSITORY | {"permissions": ["read"]}
    assert api.post("/api/v1/repositories", json=read_only).status_code == 201
    tokens = "/api/v1/repositories/backend/tokens"

    assert api.post(tokens, json=token_request(**bad)).status_code == 422
    token = api.post(tokens, json=token_request()).json()
    assert api.patch(f"{tokens}/{token['id']}", json=bad).status_code == 422


def test_git_endpoint_asks_for_credentials(services):
    with TestClient(create_git_app(services)) as git:
        response = git.get("/backend.git/info/refs?service=git-upload-pack")
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic")
