"""The Git traffic endpoint: authenticate, authorize, swap credentials, forward."""

import base64
import binascii
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

import anyio
import httpx2
from fastapi import FastAPI, Request
from starlette.requests import ClientDisconnect
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from .audit import AuditSink
from .config import Settings
from .credentials import CredentialError, CredentialStore
from .models import AuditEvent, Permission, Session, normalize_repository
from .sessions import SessionStore, hash_token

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


@dataclass
class Services:
    settings: Settings
    sessions: SessionStore
    credentials: CredentialStore
    audit: AuditSink


@dataclass
class Target:
    provider: str
    repository: str
    service: str


@dataclass
class Exchange:
    """What is known about one request, accumulated for its audit event."""

    started: float = field(default_factory=time.monotonic)
    session: Session | None = None
    target: Target | None = None
    bytes_received: int = 0
    bytes_sent: int = 0

    def event(self, status: int, reason: str | None) -> AuditEvent:
        policy = self.session.policy if self.session else None
        return AuditEvent(
            timestamp=datetime.now(UTC),
            session_id=self.session.id if self.session else None,
            sandbox_id=policy.sandbox_id if policy else None,
            tenant_id=policy.tenant_id if policy else None,
            task_id=policy.task_id if policy else None,
            provider=self.target.provider if self.target else None,
            repository=self.target.repository if self.target else None,
            operation=self.target.service if self.target else None,
            authorization="denied" if reason else "allowed",
            reason=reason,
            http_status=status,
            duration_ms=int((time.monotonic() - self.started) * 1000),
            bytes_received=self.bytes_received,
            bytes_sent=self.bytes_sent,
        )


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
    provider, _, rest = repo_path.strip("/").partition("/")
    repository = normalize_repository(rest)
    if not provider or repository is None:
        return None
    return Target(provider=provider, repository=repository, service=service)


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

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        yield
        await http.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    @app.get("/ready")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    async def deny(
        exchange: Exchange, status: int, reason: str, headers: dict[str, str] | None = None
    ) -> Response:
        await services.audit.record(exchange.event(status, reason))
        return PlainTextResponse(reason + "\n", status_code=status, headers=headers)

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def git(request: Request) -> Response:
        exchange = Exchange()
        exchange.target = target = parse_target(request)

        # 1. Authenticate the sandbox.
        token = basic_password(request)
        if token is None:
            return await deny(
                exchange,
                401,
                "authentication required",
                {"WWW-Authenticate": 'Basic realm="git-proxy"'},
            )
        try:
            session = await services.sessions.get_by_token_hash(hash_token(token))
        except Exception:
            logger.exception("session store failure")
            return await deny(exchange, 503, "session lookup failed")
        if session is None:
            return await deny(exchange, 401, "invalid or revoked token")
        exchange.session = session
        if session.is_expired():
            return await deny(exchange, 401, "session expired")

        # 2. Authorize the repository and operation.
        if target is None:
            return await deny(exchange, 404, "unsupported endpoint")
        provider = settings.providers.get(target.provider)
        grant = session.policy.grant_for(target.provider, target.repository)
        if provider is None or grant is None:
            return await deny(exchange, 403, "repository not authorized")
        if SERVICES[target.service] not in grant.permissions:
            return await deny(exchange, 403, f"{SERVICES[target.service]} access not authorized")

        # 3. Swap in the upstream credential.
        try:
            credential = await services.credentials.get(grant.credential_ref)
            authorization = credential.authorization_header(provider)
        except CredentialError as exc:
            logger.error("credential lookup failed: %s", exc)
            return await deny(exchange, 502, "upstream credential unavailable")
        except Exception:
            logger.exception("credential store failure")
            return await deny(exchange, 502, "upstream credential unavailable")

        headers = {k: request.headers[k] for k in REQUEST_HEADERS if k in request.headers}
        headers["authorization"] = authorization

        async def request_body() -> AsyncIterator[bytes]:
            async for chunk in request.stream():
                exchange.bytes_received += len(chunk)
                yield chunk

        url = provider.repository_url(target.repository)
        if request.method == "GET":
            upstream_request = http.build_request(
                "GET", f"{url}/info/refs", params={"service": target.service}, headers=headers
            )
        else:
            upstream_request = http.build_request(
                "POST", f"{url}/{target.service}", headers=headers, content=request_body()
            )

        # 4. Forward and stream the response back.
        try:
            upstream = await http.send(upstream_request, stream=True)
        except ClientDisconnect:
            await services.audit.record(exchange.event(499, None))
            return Response(status_code=499)
        except httpx2.TimeoutException:
            return await deny(exchange, 504, "upstream timed out")
        except httpx2.HTTPError as exc:
            logger.error("upstream request failed: %s", type(exc).__name__)
            return await deny(exchange, 502, "upstream unreachable")

        if upstream.status_code != 200:
            await upstream.aclose()
            status = upstream.status_code
            if status == 401:
                return await deny(exchange, 502, "upstream rejected the proxy's credential")
            if status < 400:
                # Redirects and anything else unexpected are not followed.
                return await deny(exchange, 502, f"unexpected upstream status {status}")
            return await deny(exchange, status, f"upstream returned {status}")

        async def response_body() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    exchange.bytes_sent += len(chunk)
                    yield chunk
            finally:
                # Shielded so cleanup and the audit event survive a client disconnect.
                with anyio.CancelScope(shield=True):
                    await upstream.aclose()
                    await services.audit.record(exchange.event(200, None))

        return StreamingResponse(
            response_body(),
            status_code=200,
            headers={k: upstream.headers[k] for k in RESPONSE_HEADERS if k in upstream.headers},
        )

    return app
