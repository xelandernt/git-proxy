"""Fixtures: a private upstream Git host, the proxy on local ports, and the Git CLI.

The upstream is ``git http-backend`` and, when Docker is available, a real Gitea."""

import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
import uvicorn

from git_proxy.audit import LoggingAuditSink
from git_proxy.config import Provider, Settings
from git_proxy.credentials import Credential, CredentialError, parse_secret
from git_proxy.management import create_management_app
from git_proxy.proxy import Services, create_git_app
from git_proxy.sessions import InMemorySessionStore

from .http_backend import create_app

GITEA_IMAGE = "gitea/gitea:1.22"
ADMIN = "proxy-admin"
ADMIN_PASSWORD = "Adm1n-pass-for-tests"
MANAGEMENT_TOKEN = "management-token-for-tests"
UPSTREAM_PASSWORD = "upstream-password-for-tests"
PROVIDER = "upstream"
ORG = "PROJECT"
REPOSITORIES = [f"{ORG}/backend", f"{ORG}/shared-library", f"{ORG}/secret"]
# The real Git CLI. Override if `git` on PATH is a wrapper.
GIT = os.environ.get("GIT_PROXY_TEST_GIT") or shutil.which("git") or "git"


class ServerThread:
    def __init__(self, app) -> None:
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> str:
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@dataclass
class Upstream:
    """A private Git host with the three repositories the tests use."""

    url: str
    username: str
    password: str  # the upstream credential the sandbox must never see
    branches: Callable[[str], set[str]]

    @property
    def secret(self) -> str:
        """The credential as it would be stored in Secrets Manager."""
        return json.dumps({"username": self.username, "password": self.password})


def _clean_git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Agent",
        "GIT_AUTHOR_EMAIL": "agent@example.com",
        "GIT_COMMITTER_NAME": "Agent",
        "GIT_COMMITTER_EMAIL": "agent@example.com",
    }


def _http_backend(root: Path) -> Iterator[Upstream]:
    def run(*args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(
            [GIT, *args], cwd=cwd, env=_clean_git_env(root), capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    seed = root / "seed"
    run("init", "-b", "main", str(seed))
    (seed / "README.md").write_text("# test\n")
    run("add", ".", cwd=seed)
    run("commit", "-m", "Initial commit", cwd=seed)
    for repository in REPOSITORIES:
        bare = root / "repos" / f"{repository}.git"
        run("clone", "--bare", str(seed), str(bare))
        run("config", "http.receivepack", "true", cwd=bare)

    def branches(repository: str) -> set[str]:
        bare = root / "repos" / f"{repository}.git"
        return set(run("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=bare).split())

    server = ServerThread(create_app(GIT, root / "repos", "upstream-user", UPSTREAM_PASSWORD))
    yield Upstream(server.start(), "upstream-user", UPSTREAM_PASSWORD, branches)
    server.stop()


def _gitea() -> Iterator[Upstream]:
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("Docker is not available")
    from testcontainers.core.container import DockerContainer

    container = (
        DockerContainer(GITEA_IMAGE)
        .with_env("GITEA__security__INSTALL_LOCK", "true")
        .with_env("GITEA__database__DB_TYPE", "sqlite3")
        .with_exposed_ports(3000)
    )
    with container:
        url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(3000)}"
        deadline = time.monotonic() + 120
        while True:
            try:
                if httpx2.get(f"{url}/api/healthz", timeout=2).status_code == 200:
                    break
            except httpx2.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("Gitea did not become healthy")
            time.sleep(1)

        def gitea_cli(*args: str) -> str:
            code, output = container.exec(["su", "git", "-c", " ".join(("gitea", *args))])
            assert code == 0, output.decode()
            return output.decode()

        gitea_cli(
            "admin user create --admin --must-change-password=false",
            f"--username {ADMIN} --password {ADMIN_PASSWORD} --email admin@example.com",
        )
        token = (
            gitea_cli(f"admin user generate-access-token --username {ADMIN} --scopes all --raw")
            .strip()
            .splitlines()[-1]
        )

        def api(method: str, path: str, **kwargs) -> httpx2.Response:
            response = httpx2.request(
                method,
                f"{url}/api/v1{path}",
                headers={"Authorization": f"token {token}"},
                timeout=30,
                **kwargs,
            )
            response.raise_for_status()
            return response

        api("POST", "/orgs", json={"username": ORG})
        for repository in REPOSITORIES:
            api(
                "POST",
                f"/orgs/{ORG}/repos",
                json={
                    "name": repository.split("/")[1],
                    "private": True,
                    "auto_init": True,
                    "default_branch": "main",
                },
            )

        def branches(repository: str) -> set[str]:
            return {b["name"] for b in api("GET", f"/repos/{repository}/branches").json()}

        yield Upstream(url, ADMIN, token, branches)


@pytest.fixture(
    scope="session",
    params=["http-backend", pytest.param("gitea", marks=pytest.mark.gitea)],
)
def upstream(request, tmp_path_factory) -> Iterator[Upstream]:
    if request.param == "gitea":
        yield from _gitea()
    else:
        yield from _http_backend(tmp_path_factory.mktemp("upstream"))


class FakeCredentialStore:
    """Stands in for AWS Secrets Manager; secrets use the same format."""

    def __init__(self, secrets: dict[str, str]) -> None:
        self.secrets = secrets

    async def get(self, credential_ref: str) -> Credential:
        if credential_ref not in self.secrets:
            raise CredentialError(f"no secret {credential_ref!r}")
        return parse_secret(self.secrets[credential_ref])


@dataclass
class Proxy:
    git_url: str
    management: httpx2.Client
    services: Services

    def create_session(self, repositories: dict[str, list[str]], **overrides) -> dict:
        """Create a session granting ``{"PROJECT/backend": ["read", "write"], ...}``."""
        policy = {
            "sandbox_id": "sandbox-123",
            "tenant_id": "tenant-456",
            "task_id": "TCK-123",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "repositories": [
                {
                    "provider": PROVIDER,
                    "repository": repository,
                    "permissions": permissions,
                    "credential_ref": "secrets/upstream",
                }
                for repository, permissions in repositories.items()
            ],
        } | overrides
        response = self.management.post("/api/v1/sessions", json=policy)
        assert response.status_code == 201, response.text
        return response.json()

    def remote(self, repository: str, token: str | None) -> str:
        scheme, _, host = self.git_url.partition("://")
        auth = f"sandbox:{token}@" if token else ""
        return f"{scheme}://{auth}{host}/{PROVIDER}/{repository}.git"


@pytest.fixture
def proxy(upstream: Upstream) -> Iterator[Proxy]:
    settings = Settings(
        providers={PROVIDER: Provider(base_url=upstream.url, authentication="basic")},
        management_token=MANAGEMENT_TOKEN,
        allow_insecure_upstream=True,
    )
    services = Services(
        settings=settings,
        sessions=InMemorySessionStore(),
        credentials=FakeCredentialStore({"secrets/upstream": upstream.secret}),
        audit=LoggingAuditSink(),
    )
    git_server = ServerThread(create_git_app(services))
    management_server = ServerThread(create_management_app(services))
    git_url = git_server.start()
    management_url = management_server.start()
    with httpx2.Client(
        base_url=management_url,
        headers={"Authorization": f"Bearer {MANAGEMENT_TOKEN}"},
        trust_env=False,
    ) as management:
        yield Proxy(git_url=git_url, management=management, services=services)
    git_server.stop()
    management_server.stop()


class Git:
    """Runs the real Git CLI with no user config, credential helpers or prompts."""

    def __init__(self, home: Path) -> None:
        self.env = _clean_git_env(home)

    def __call__(self, *args: str, cwd: Path | None = None, check: bool = True):
        result = subprocess.run(
            [GIT, "-c", "credential.helper=", *args],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if check:
            assert result.returncode == 0, result.stderr
        return result


@pytest.fixture
def git(tmp_path: Path) -> Git:
    home = tmp_path / "home"
    home.mkdir()
    return Git(home)
