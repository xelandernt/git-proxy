"""The Git traffic endpoint: authenticate, authorize, swap credentials, forward."""

import base64
import binascii
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.cookiejar import Cookie, CookieJar

import anyio
import httpx2
from fastapi import FastAPI, Request
from starlette.requests import ClientDisconnect
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from .config import Settings
from .models import NAME, Permission
from .stores import (
    InMemoryRepositoryStore,
    InMemoryTokenStore,
    RepositoryStore,
    TokenStore,
    hash_token,
)

logger = logging.getLogger("git_proxy")

SERVICES: dict[str, Permission] = {"git-upload-pack": "read", "git-receive-pack": "write"}

# Everything else from the client is dropped, including Authorization, cookies
# and any identity or forwarding headers.
REQUEST_HEADERS = (
    "accept",
    "accept-encoding",
    "content-encoding",
    "content-length",
    "content-type",
    "git-protocol",
    "user-agent",
)
RESPONSE_HEADERS = (
    "cache-control",
    "content-encoding",
    "content-length",
    "content-type",
    "expires",
    "pragma",
)


class NoCookies(CookieJar):
    """Stores nothing. One client serves every repository, so a cookie kept from
    one upstream response would be sent along with another repository's credential."""

    def set_cookie(self, cookie: Cookie) -> None:
        pass


@dataclass
class Services:
    """What the two apps share. Pass your own stores to keep state elsewhere."""

    settings: Settings
    repositories: RepositoryStore = field(default_factory=InMemoryRepositoryStore)
    tokens: TokenStore = field(default_factory=InMemoryTokenStore)


@dataclass
class Target:
    repository: str
    service: str


def parse_target(request: Request) -> Target | None:
    """Map a request onto one of the four Smart HTTP endpoints, or None."""
    path = request.url.path
    if request.method == "GET" and path.endswith("/info/refs"):
        params = request.query_params
        if list(params.keys()) != ["service"]:
            return None
        service = params["service"]
        repo_path = path.removesuffix("/info/refs")
    elif request.method == "POST":
        repo_path, _, service = path.rpartition("/")
    else:
        return None
    if service not in SERVICES:
        return None
    # /app.git, or /app as Git sends it when the remote was given without the suffix.
    name = repo_path.removeprefix("/").removesuffix(".git")
    if not NAME.fullmatch(name):
        return None
    return Target(repository=name, service=service)


def basic_password(request: Request) -> str | None:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value, validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    _, separator, password = decoded.partition(":")
    return password if separator and password else None


def deny(status: int, reason: str, headers: dict[str, str] | None = None) -> Response:
    return PlainTextResponse(reason + "\n", status_code=status, headers=headers)


def create_git_app(services: Services) -> FastAPI:
    settings = services.settings

    # trust_env=False: no proxy or netrc settings from the environment.
    # Redirects are never followed and TLS verification stays on.
    http = httpx2.AsyncClient(
        timeout=httpx2.Timeout(
            settings.upstream_idle_timeout_seconds,
            connect=settings.upstream_connect_timeout_seconds,
        ),
        follow_redirects=False,
        trust_env=False,
    )
    http.cookies.jar = NoCookies()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        yield
        await http.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    @app.get("/ready")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def git(request: Request) -> Response:
        # 1. Authenticate the sandbox.
        value = basic_password(request)
        if value is None:
            return deny(
                401, "authentication required", {"WWW-Authenticate": 'Basic realm="git-proxy"'}
            )
        try:
            token = await services.tokens.get_by_hash(hash_token(value))
            repository = await services.repositories.get(token.repository) if token else None
        except Exception:
            logger.exception("store failure")
            return deny(503, "token lookup failed")
        if token is None:
            return deny(401, "invalid or revoked token")
        if token.is_expired():
            return deny(401, "token expired")

        # 2. Authorize the repository and operation.
        target = parse_target(request)
        if target is None:
            return deny(404, "unsupported endpoint")
        if repository is None or repository.name != target.repository:
            return deny(403, "repository not authorized")
        permission = SERVICES[target.service]
        if not token.allows(permission, repository):
            return deny(403, f"{permission} access not authorized")

        # 3. Swap in the upstream credential.
        headers = {k: request.headers[k] for k in REQUEST_HEADERS if k in request.headers}
        headers["authorization"] = repository.authorization_header()

        if request.method == "GET":
            upstream_request = http.build_request(
                "GET",
                f"{repository.url}/info/refs",
                params={"service": target.service},
                headers=headers,
            )
        else:
            upstream_request = http.build_request(
                "POST",
                f"{repository.url}/{target.service}",
                headers=headers,
                content=request.stream(),
            )

        # 4. Forward and stream the response back.
        try:
            upstream = await http.send(upstream_request, stream=True)
        except ClientDisconnect:
            return Response(status_code=499)
        except httpx2.TimeoutException:
            return deny(504, "upstream timed out")
        except httpx2.HTTPError as exc:
            logger.error("upstream request failed: %s", type(exc).__name__)
            return deny(502, "upstream unreachable")

        if upstream.status_code != 200:
            await upstream.aclose()
            status = upstream.status_code
            if status == 401:
                return deny(502, "upstream rejected the proxy's credential")
            if status < 400:
                # Redirects and anything else unexpected are not followed.
                return deny(502, f"unexpected upstream status {status}")
            return deny(status, f"upstream returned {status}")

        async def response_body() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                # Shielded so the upstream connection is released on a client disconnect.
                with anyio.CancelScope(shield=True):
                    await upstream.aclose()

        return StreamingResponse(
            response_body(),
            status_code=200,
            headers={k: upstream.headers[k] for k in RESPONSE_HEADERS if k in upstream.headers},
        )

    return app
