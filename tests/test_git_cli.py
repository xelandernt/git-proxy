"""The spec's acceptance checks: the real Git CLI, through the proxy, against a private upstream."""

import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from .conftest import ORG, PROVIDER

BACKEND = f"{ORG}/backend"
LIBRARY = f"{ORG}/shared-library"
SECRET = f"{ORG}/secret"


def commit_file(git, repo, name="change.txt", content="fix\n"):
    (repo / name).write_text(content)
    git("add", ".", cwd=repo)
    git("commit", "-m", "Fix incorrect validation", cwd=repo)


def test_clone_commit_push_fetch(proxy, git, upstream, tmp_path):
    session = proxy.create_session({BACKEND: ["read", "write"]})
    remote = proxy.remote(BACKEND, session["token"])
    branch = f"fixit/{uuid.uuid4().hex[:8]}"

    repo = tmp_path / "backend"
    git("clone", remote, str(repo))
    git("checkout", "-b", branch, cwd=repo)
    commit_file(git, repo)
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


def test_read_only_session_cannot_push(proxy, git, upstream, tmp_path):
    session = proxy.create_session({BACKEND: ["read"]})
    repo = tmp_path / "backend"
    git("clone", proxy.remote(BACKEND, session["token"]), str(repo))
    branch = f"denied/{uuid.uuid4().hex[:8]}"
    git("checkout", "-b", branch, cwd=repo)
    commit_file(git, repo)

    result = git("push", "origin", branch, cwd=repo, check=False)

    assert result.returncode != 0
    assert "403" in result.stderr
    assert branch not in upstream.branches(BACKEND)


def test_repository_outside_policy_is_denied(proxy, git, tmp_path):
    session = proxy.create_session({BACKEND: ["read", "write"]})

    result = git("clone", proxy.remote(SECRET, session["token"]), str(tmp_path / "x"), check=False)

    assert result.returncode != 0
    assert "403" in result.stderr


@pytest.mark.parametrize("token", [None, "not-a-real-token"])
def test_missing_or_unknown_token_is_denied(proxy, git, tmp_path, token):
    result = git("clone", proxy.remote(BACKEND, token), str(tmp_path / "x"), check=False)
    assert result.returncode != 0


def test_revoked_session_is_denied(proxy, git, tmp_path):
    session = proxy.create_session({BACKEND: ["read"]})
    repo = tmp_path / "backend"
    git("clone", proxy.remote(BACKEND, session["token"]), str(repo))

    assert proxy.management.delete(f"/api/v1/sessions/{session['id']}").status_code == 204

    assert git("fetch", cwd=repo, check=False).returncode != 0


def test_expired_session_is_denied(proxy, git, tmp_path):
    expires_at = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    session = proxy.create_session({BACKEND: ["read"]}, expires_at=expires_at)
    repo = tmp_path / "backend"
    git("clone", proxy.remote(BACKEND, session["token"]), str(repo))

    time.sleep(2.5)

    assert git("fetch", cwd=repo, check=False).returncode != 0


def test_permissions_can_be_changed_mid_session(proxy, git, tmp_path):
    session = proxy.create_session({BACKEND: ["read"]})
    assert git("ls-remote", proxy.remote(LIBRARY, session["token"]), check=False).returncode != 0

    grants = session["policy"]["repositories"]
    grants.append(grants[0] | {"repository": LIBRARY})
    response = proxy.management.patch(
        f"/api/v1/sessions/{session['id']}", json={"repositories": grants}
    )
    assert response.status_code == 200, response.text

    git("ls-remote", proxy.remote(LIBRARY, session["token"]))


def test_proxy_token_is_useless_against_upstream(proxy, git, upstream, tmp_path):
    session = proxy.create_session({BACKEND: ["read", "write"]})
    scheme, _, host = upstream.url.partition("://")

    for username in ("sandbox", upstream.username):
        direct = f"{scheme}://{username}:{session['token']}@{host}/{BACKEND}.git"
        assert git("ls-remote", direct, check=False).returncode != 0


def test_concurrent_sandboxes_keep_independent_permissions(proxy, git, tmp_path):
    a = proxy.create_session({BACKEND: ["read"]}, sandbox_id="sandbox-a")
    b = proxy.create_session({LIBRARY: ["read"]}, sandbox_id="sandbox-b")
    attempts = [
        (a, BACKEND, True),
        (a, LIBRARY, False),
        (b, LIBRARY, True),
        (b, BACKEND, False),
    ] * 3

    def attempt(case):
        index, (session, repository, _) = case
        target = tmp_path / f"clone-{index}"
        return git("clone", proxy.remote(repository, session["token"]), str(target), check=False)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, enumerate(attempts)))

    for (_, _, allowed), result in zip(attempts, results, strict=True):
        assert (result.returncode == 0) is allowed, result.stderr


def test_large_push_and_clone(proxy, git, tmp_path):
    session = proxy.create_session({BACKEND: ["read", "write"]})
    remote = proxy.remote(BACKEND, session["token"])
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
    events = proxy.management.get(f"/api/v1/sessions/{session['id']}/audit").json()
    assert max(e["bytes_received"] for e in events) > len(blob)
    assert max(e["bytes_sent"] for e in events) > len(blob)


def test_every_request_is_audited_and_the_upstream_secret_never_leaks(
    proxy, git, upstream, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    session = proxy.create_session({BACKEND: ["read"]})
    repo = tmp_path / "backend"
    clone = git("clone", proxy.remote(BACKEND, session["token"]), str(repo))
    denied = git("ls-remote", proxy.remote(SECRET, session["token"]), check=False)

    response = proxy.management.get(f"/api/v1/sessions/{session['id']}/audit")
    events = response.json()

    allowed = [e for e in events if e["authorization"] == "allowed"]
    assert {e["operation"] for e in allowed} == {"git-upload-pack"}
    assert all(e["repository"] == BACKEND and e["http_status"] == 200 for e in allowed)
    assert all(e["sandbox_id"] == "sandbox-123" and e["task_id"] == "TCK-123" for e in events)
    rejected = [e for e in events if e["authorization"] == "denied"]
    assert [(e["repository"], e["http_status"]) for e in rejected] == [(SECRET, 403)]
    assert any('"authorization":"denied"' in r.getMessage() for r in caplog.records)

    session_view = proxy.management.get(f"/api/v1/sessions/{session['id']}")
    everything_visible = "\n".join(
        [
            clone.stdout,
            clone.stderr,
            denied.stderr,
            response.text,
            session_view.text,
            caplog.text,
            (repo / ".git" / "config").read_text(),
        ]
    )
    assert upstream.password not in everything_visible
    assert session["token"] not in caplog.text
    assert session["token"] not in session_view.text


@pytest.mark.parametrize(
    "path",
    [
        f"/{PROVIDER}/{BACKEND}.git/HEAD",
        f"/{PROVIDER}/{BACKEND}.git/info/refs",
        f"/{PROVIDER}/{BACKEND}.git/info/refs?service=git-upload-archive",
        f"/{PROVIDER}/{BACKEND}.git/info/refs?service=git-upload-pack&extra=1",
        f"/{PROVIDER}/{BACKEND}.git/objects/info/packs",
        f"/{PROVIDER}/{ORG}/%2e%2e/{ORG}/backend.git/info/refs?service=git-upload-pack",
        "/api/v1/user",
    ],
)
def test_anything_but_smart_http_is_rejected(proxy, path):
    session = proxy.create_session({BACKEND: ["read", "write"]})
    response = httpx2.get(proxy.git_url + path, auth=("sandbox", session["token"]))
    assert response.status_code == 404


def test_management_api_is_not_served_on_the_git_port(proxy):
    session = proxy.create_session({BACKEND: ["read"]})
    response = httpx2.get(
        f"{proxy.git_url}/api/v1/sessions/{session['id']}",
        headers={"Authorization": "Bearer management-token-for-tests"},
    )
    assert response.status_code == 401
