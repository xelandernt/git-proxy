"""Acceptance checks: the real Git CLI, through the proxy, against a private upstream."""

import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from .conftest import BACKEND, LIBRARY, MANAGEMENT_TOKEN, SECRET


def commit_file(git, repo, name="change.txt", content="fix\n"):
    (repo / name).write_text(content)
    git("add", ".", cwd=repo)
    git("commit", "-m", "Fix incorrect validation", cwd=repo)


def clone_with_commit(proxy, git, tmp_path, token) -> tuple:
    """Clone the backend and commit to a new branch, ready to be pushed."""
    repo = tmp_path / "backend"
    git("clone", proxy.remote(BACKEND, token["token"]), str(repo))
    branch = f"work/{uuid.uuid4().hex[:8]}"
    git("checkout", "-b", branch, cwd=repo)
    commit_file(git, repo)
    return repo, branch


def test_clone_commit_push_fetch(proxy, git, upstream, tmp_path):
    token = proxy.create_token(BACKEND)
    remote = proxy.remote(BACKEND, token["token"])
    repo, branch = clone_with_commit(proxy, git, tmp_path, token)

    git("push", "-u", "origin", branch, cwd=repo)
    assert branch in upstream.branches(BACKEND)

    other = tmp_path / "other"
    git("clone", remote, str(other))
    commit_file(git, repo, "second.txt")
    git("push", cwd=repo)
    git("fetch", "origin", cwd=other)
    git("checkout", branch, cwd=other)
    git("pull", cwd=other)
    assert (other / "second.txt").exists()

    assert branch in git("ls-remote", remote).stdout

    shallow = tmp_path / "shallow"
    git("clone", "--depth", "1", "--branch", branch, remote, str(shallow))
    assert git("rev-list", "--count", "HEAD", cwd=shallow).stdout.strip() == "1"


def test_sandbox_can_keep_using_the_upstream_url(proxy, git, upstream, tmp_path):
    token = proxy.create_token(BACKEND, ["read"])
    upstream_url = upstream.repository_url(BACKEND)
    rewrite = f"url.{proxy.remote(BACKEND, token['token'])}.insteadOf={upstream_url}"
    repo = tmp_path / "backend"

    git("-c", rewrite, "clone", upstream_url, str(repo))

    assert (repo / "README.md").exists()
    assert git("remote", "get-url", "origin", cwd=repo).stdout.strip() == upstream_url
    assert token["token"] not in (repo / ".git" / "config").read_text()


def test_read_only_token_cannot_push(proxy, git, upstream, tmp_path):
    token = proxy.create_token(BACKEND, ["read"])
    repo, branch = clone_with_commit(proxy, git, tmp_path, token)

    result = git("push", "origin", branch, cwd=repo, check=False)

    assert result.returncode != 0
    assert "403" in result.stderr
    assert branch not in upstream.branches(BACKEND)


def test_narrowing_a_repository_narrows_its_existing_tokens(proxy, git, upstream, tmp_path):
    unrestricted = proxy.create_token(BACKEND)
    explicit = proxy.create_token(BACKEND, ["read", "write"])
    repo, branch = clone_with_commit(proxy, git, tmp_path, unrestricted)

    response = proxy.management.patch(
        f"/api/v1/repositories/{BACKEND}", json={"permissions": ["read"]}
    )
    assert response.status_code == 200, response.text

    for token in (unrestricted, explicit):
        remote = proxy.remote(BACKEND, token["token"])
        result = git("push", remote, branch, cwd=repo, check=False)
        assert result.returncode != 0
        assert "403" in result.stderr
        git("ls-remote", remote)  # reading is still allowed
    assert branch not in upstream.branches(BACKEND)


def test_token_works_for_its_own_repository_only(proxy, git, tmp_path):
    token = proxy.create_token(BACKEND)

    result = git("clone", proxy.remote(SECRET, token["token"]), str(tmp_path / "x"), check=False)

    assert result.returncode != 0
    assert "403" in result.stderr


@pytest.mark.parametrize("token", [None, "not-a-real-token"])
def test_missing_or_unknown_token_is_denied(proxy, git, tmp_path, token):
    result = git("clone", proxy.remote(BACKEND, token), str(tmp_path / "x"), check=False)
    assert result.returncode != 0


def test_revoked_token_is_denied(proxy, git, tmp_path):
    token = proxy.create_token(BACKEND, ["read"])
    repo = tmp_path / "backend"
    git("clone", proxy.remote(BACKEND, token["token"]), str(repo))

    response = proxy.management.delete(f"/api/v1/repositories/{BACKEND}/tokens/{token['id']}")
    assert response.status_code == 204

    assert git("fetch", cwd=repo, check=False).returncode != 0


def test_expired_token_is_denied(proxy, git, tmp_path):
    expires_at = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    token = proxy.create_token(BACKEND, ["read"], expires_at=expires_at)
    repo = tmp_path / "backend"
    git("clone", proxy.remote(BACKEND, token["token"]), str(repo))

    time.sleep(2.5)

    assert git("fetch", cwd=repo, check=False).returncode != 0


def test_token_permissions_can_be_changed_while_in_use(proxy, git, upstream, tmp_path):
    token = proxy.create_token(BACKEND, ["read"])
    repo, branch = clone_with_commit(proxy, git, tmp_path, token)
    assert git("push", "origin", branch, cwd=repo, check=False).returncode != 0

    response = proxy.management.patch(
        f"/api/v1/repositories/{BACKEND}/tokens/{token['id']}",
        json={"permissions": ["read", "write"]},
    )
    assert response.status_code == 200, response.text

    git("push", "origin", branch, cwd=repo)
    assert branch in upstream.branches(BACKEND)


def test_deleting_a_repository_revokes_its_tokens_for_good(proxy, git, upstream):
    token = proxy.create_token(LIBRARY, ["read"])
    remote = proxy.remote(LIBRARY, token["token"])
    git("ls-remote", remote)
    definition = {
        "name": LIBRARY,
        "upstream_url": upstream.repository_url(LIBRARY),
        "authentication": "basic",
        "username": upstream.username,
        "secret": upstream.password,
        "permissions": ["read"],
    }

    assert proxy.management.delete(f"/api/v1/repositories/{LIBRARY}").status_code == 204
    assert git("ls-remote", remote, check=False).returncode != 0

    # A new repository of the same name does not bring the old token back.
    assert proxy.management.post("/api/v1/repositories", json=definition).status_code == 201
    assert git("ls-remote", remote, check=False).returncode != 0
    git("ls-remote", proxy.remote(LIBRARY, proxy.create_token(LIBRARY)["token"]))


def test_proxy_token_is_useless_against_upstream(proxy, git, upstream):
    token = proxy.create_token(BACKEND)
    scheme, _, rest = upstream.repository_url(BACKEND).partition("://")

    for username in ("sandbox", upstream.username):
        direct = f"{scheme}://{username}:{token['token']}@{rest}"
        assert git("ls-remote", direct, check=False).returncode != 0


def test_concurrent_sandboxes_keep_independent_access(proxy, git, tmp_path):
    a = proxy.create_token(BACKEND, ["read"])
    b = proxy.create_token(LIBRARY, ["read"])
    attempts = [
        (a, BACKEND, True),
        (a, LIBRARY, False),
        (b, LIBRARY, True),
        (b, BACKEND, False),
    ] * 3

    def attempt(case):
        index, (token, repository, _) = case
        target = tmp_path / f"clone-{index}"
        return git("clone", proxy.remote(repository, token["token"]), str(target), check=False)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, enumerate(attempts)))

    for (_, _, allowed), result in zip(attempts, results, strict=True):
        assert (result.returncode == 0) is allowed, result.stderr


def test_large_push_and_clone(proxy, git, tmp_path):
    token = proxy.create_token(BACKEND)
    remote = proxy.remote(BACKEND, token["token"])
    repo = tmp_path / "backend"
    git("clone", remote, str(repo))
    branch = f"large/{uuid.uuid4().hex[:8]}"
    git("checkout", "-b", branch, cwd=repo)
    blob = os.urandom(24 * 1024 * 1024)  # incompressible, so it crosses the wire at full size
    (repo / "blob.bin").write_bytes(blob)
    git("add", ".", cwd=repo)
    git("commit", "-m", "Add large file", cwd=repo)
    git("push", "origin", branch, cwd=repo)

    copy = tmp_path / "copy"
    git("clone", "--branch", branch, remote, str(copy))

    assert (copy / "blob.bin").read_bytes() == blob


def test_the_upstream_secret_never_leaks(proxy, git, upstream, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    token = proxy.create_token(BACKEND, ["read"])
    repo = tmp_path / "backend"
    clone = git("clone", proxy.remote(BACKEND, token["token"]), str(repo))
    denied = git("ls-remote", proxy.remote(SECRET, token["token"]), check=False)

    token_view = proxy.management.get(f"/api/v1/repositories/{BACKEND}/tokens/{token['id']}")
    everything_visible = "\n".join(
        [
            clone.stdout,
            clone.stderr,
            denied.stderr,
            proxy.management.get(f"/api/v1/repositories/{BACKEND}").text,
            proxy.management.get("/api/v1/repositories").text,
            proxy.management.get(f"/api/v1/repositories/{BACKEND}/tokens").text,
            token_view.text,
            caplog.text,
            (repo / ".git" / "config").read_text(),
        ]
    )
    assert upstream.password not in everything_visible
    assert token["token"] not in caplog.text
    assert token["token"] not in token_view.text


@pytest.mark.parametrize(
    "path",
    [
        f"/{BACKEND}.git/HEAD",
        f"/{BACKEND}.git/info/refs",
        f"/{BACKEND}.git/info/refs?service=git-upload-archive",
        f"/{BACKEND}.git/info/refs?service=git-upload-pack&extra=1",
        f"/{BACKEND}.git/objects/info/packs",
        f"/nested/{BACKEND}.git/info/refs?service=git-upload-pack",
        f"/%2e%2e/{BACKEND}.git/info/refs?service=git-upload-pack",
        "/api/v1/user",
    ],
)
def test_anything_but_smart_http_is_rejected(proxy, path):
    token = proxy.create_token(BACKEND)
    response = httpx2.get(proxy.git_url + path, auth=("sandbox", token["token"]))
    assert response.status_code == 404


def test_management_api_is_not_served_on_the_git_port(proxy):
    response = httpx2.get(
        f"{proxy.git_url}/api/v1/repositories/{BACKEND}",
        headers={"Authorization": f"Bearer {MANAGEMENT_TOKEN}"},
    )
    assert response.status_code == 401
