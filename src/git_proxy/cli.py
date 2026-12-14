"""Command line: run the proxy, or manage sessions through the management API."""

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

TOKEN_ENV = "GIT_PROXY_MANAGEMENT_TOKEN"  # noqa: S105 - the variable's name, not a secret

app = App(name="git-proxy", help="Git credential proxy for sandboxed agents.")
session = App(name="session", help="Manage sessions on a running proxy.")
app.command(session)

Url = Annotated[
    str,
    Parameter(
        name="--url",
        env_var="GIT_PROXY_MANAGEMENT_URL",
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
        YAML configuration file. Defaults to $GIT_PROXY_CONFIG_FILE, then config.yaml.
    """
    if config is not None:
        if not config.is_file():
            sys.exit(f"config file not found: {config}")
        os.environ[CONFIG_FILE_ENV] = str(config)

    from .config import Settings
    from .server import serve as run

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(run(Settings()))


def _read_json(source: str) -> Any:
    text = sys.stdin.read() if source == "-" else Path(source).read_text()
    try:
        return json.loads(text)
    except ValueError as exc:
        sys.exit(f"{source}: not valid JSON: {exc}")


def _call(method: str, url: str, path: str, body: Any = None) -> None:
    # The token is read from the environment only, so it stays out of argv and shell history.
    token = os.environ.get(TOKEN_ENV)
    if not token:
        sys.exit(f"set {TOKEN_ENV} to the proxy's management token")
    try:
        response = httpx2.request(
            method,
            f"{url.rstrip('/')}/api/v1{path}",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
            timeout=30,
        )
    except httpx2.HTTPError as exc:
        sys.exit(f"could not reach the management API at {url}: {exc}")
    if response.is_error:
        sys.exit(f"{response.status_code}: {response.text}")
    if response.content:
        print(json.dumps(response.json(), indent=2))


@session.command
def create(policy: JsonSource, *, url: Url = DEFAULT_URL) -> None:
    """Create a session and print it, including its token (shown only this once).

    Parameters
    ----------
    policy
        JSON file holding the access policy, or "-" for stdin.
    """
    _call("POST", url, "/sessions", _read_json(policy))


@session.command
def get(session_id: str, *, url: Url = DEFAULT_URL) -> None:
    """Show a session's policy and whether it has expired."""
    _call("GET", url, f"/sessions/{session_id}")


@session.command
def update(session_id: str, changes: JsonSource, *, url: Url = DEFAULT_URL) -> None:
    """Replace a session's repositories and/or expiry.

    Parameters
    ----------
    changes
        JSON file with "repositories" and/or "expires_at", or "-" for stdin.
    """
    _call("PATCH", url, f"/sessions/{session_id}", _read_json(changes))


@session.command
def revoke(session_id: str, *, url: Url = DEFAULT_URL) -> None:
    """Revoke a session. Its token stops working immediately."""
    _call("DELETE", url, f"/sessions/{session_id}")
    print(f"revoked {session_id}", file=sys.stderr)


@session.command
def audit(session_id: str, *, url: Url = DEFAULT_URL) -> None:
    """Print the recent audit events of a session."""
    _call("GET", url, f"/sessions/{session_id}/audit")


def main() -> None:
    app()
