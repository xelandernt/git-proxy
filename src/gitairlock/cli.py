"""Command line: run the proxy, or manage repositories and tokens through the management API."""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Annotated, Any

import httpx2
from cyclopts import App, Parameter

from .config import CONFIG_FILE_ENV

TOKEN_ENV = "GITAIRLOCK_MANAGEMENT_TOKEN"  # noqa: S105 - the variable's name, not a secret

app = App(name="gitairlock", help="Git credential proxy for sandboxed agents.")
repository = App(name="repository", help="Manage the repositories a running proxy can reach.")
token = App(name="token", help="Manage the tokens of a repository on a running proxy.")
app.command(repository)
app.command(token)

Url = Annotated[
    str,
    Parameter(
        name="--url",
        env_var="GITAIRLOCK_MANAGEMENT_URL",
        help="Address of the management API.",
    ),
]
DEFAULT_URL = "http://localhost:8081"
# A file path, or "-" for stdin (which needs the leading hyphen allowed).
JsonSource = Annotated[str, Parameter(allow_leading_hyphen=True)]


@app.command
def serve(config: Path | None = None) -> None:
    """Run the Git endpoint and the management API.

    Parameters
    ----------
    config
        YAML file with launch settings. Defaults to $GITAIRLOCK_CONFIG_FILE, then config.yaml.
    """
    if config is not None:
        if not config.is_file():
            sys.exit(f"config file not found: {config}")
        os.environ[CONFIG_FILE_ENV] = str(config)

    from .config import Settings
    from .proxy import Services
    from .server import serve as run

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(run(Services(Settings())))


def _read_json(source: str) -> Any:
    text = sys.stdin.read() if source == "-" else Path(source).read_text()
    try:
        return json.loads(text)
    except ValueError as exc:
        sys.exit(f"{source}: not valid JSON: {exc}")


def _call(
    method: str, url: str, path: str, body: Any = None, params: dict[str, Any] | None = None
) -> None:
    # The token is read from the environment only, so it stays out of argv and shell history.
    management_token = os.environ.get(TOKEN_ENV)
    if not management_token:
        sys.exit(f"set {TOKEN_ENV} to the proxy's management token")
    try:
        response = httpx2.request(
            method,
            f"{url.rstrip('/')}/api/v1{path}",
            headers={"Authorization": f"Bearer {management_token}"},
            json=body,
            params={k: v for k, v in (params or {}).items() if v is not None},
            timeout=30,
        )
    except httpx2.HTTPError as exc:
        sys.exit(f"could not reach the management API at {url}: {exc}")
    if response.is_error:
        sys.exit(f"{response.status_code}: {response.text}")
    if response.content:
        print(json.dumps(response.json(), indent=2))


@repository.command(name="create")
def repository_create(definition: JsonSource, *, url: Url = DEFAULT_URL) -> None:
    """Register a repository. It is then served at /<name>.git.

    Parameters
    ----------
    definition
        JSON file with name, upstream_url, authentication, username, secret and
        permissions, or "-" for stdin. A file keeps the secret out of the command line.
    """
    _call("POST", url, "/repositories", _read_json(definition))


@repository.command(name="list")
def repository_list(
    *, limit: int | None = None, after: str | None = None, url: Url = DEFAULT_URL
) -> None:
    """List the registered repositories in order of name, without their secrets.

    Parameters
    ----------
    limit
        Most repositories to print. The API's default is 100.
    after
        Continue after this name: the "next" value of the previous page.
    """
    _call("GET", url, "/repositories", params={"limit": limit, "after": after})


@repository.command(name="get")
def repository_get(name: str, *, url: Url = DEFAULT_URL) -> None:
    """Show a repository, without its secret."""
    _call("GET", url, f"/repositories/{name}")


@repository.command(name="update")
def repository_update(name: str, changes: JsonSource, *, url: Url = DEFAULT_URL) -> None:
    """Change a repository, for example its secret or permissions.

    Parameters
    ----------
    changes
        JSON file with the fields to change, or "-" for stdin.
    """
    _call("PATCH", url, f"/repositories/{name}", _read_json(changes))


@repository.command(name="delete")
def repository_delete(name: str, *, url: Url = DEFAULT_URL) -> None:
    """Delete a repository and revoke all its tokens."""
    _call("DELETE", url, f"/repositories/{name}")
    print(f"deleted {name}", file=sys.stderr)


@token.command(name="create")
def token_create(name: str, request: JsonSource, *, url: Url = DEFAULT_URL) -> None:
    """Create a token for a repository and print it (the token is shown only this once).

    Parameters
    ----------
    name
        The repository's name.
    request
        JSON file with "expires_at" and optionally "permissions", or "-" for stdin.
    """
    _call("POST", url, f"/repositories/{name}/tokens", _read_json(request))


@token.command(name="list")
def token_list(
    name: str, *, limit: int | None = None, after: str | None = None, url: Url = DEFAULT_URL
) -> None:
    """List a repository's tokens in order of id.

    Parameters
    ----------
    limit
        Most tokens to print. The API's default is 100.
    after
        Continue after this token id: the "next" value of the previous page.
    """
    _call("GET", url, f"/repositories/{name}/tokens", params={"limit": limit, "after": after})


@token.command(name="get")
def token_get(name: str, token_id: str, *, url: Url = DEFAULT_URL) -> None:
    """Show a token's expiry and permissions."""
    _call("GET", url, f"/repositories/{name}/tokens/{token_id}")


@token.command(name="update")
def token_update(name: str, token_id: str, changes: JsonSource, *, url: Url = DEFAULT_URL) -> None:
    """Change a token's expiry and/or permissions.

    Parameters
    ----------
    changes
        JSON file with "expires_at" and/or "permissions", or "-" for stdin.
    """
    _call("PATCH", url, f"/repositories/{name}/tokens/{token_id}", _read_json(changes))


@token.command(name="revoke")
def token_revoke(name: str, token_id: str, *, url: Url = DEFAULT_URL) -> None:
    """Revoke a token. It stops working immediately."""
    _call("DELETE", url, f"/repositories/{name}/tokens/{token_id}")
    print(f"revoked {token_id}", file=sys.stderr)


def main() -> None:
    app()
