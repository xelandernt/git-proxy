"""The management API, for the trusted control plane only.

Served on its own port, separate from Git traffic. Repositories are registered
with their upstream secret, then tokens are created for a repository. The API
never returns an upstream secret, and returns a token's value once, at creation.
"""

import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Generic, TypeVar

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, HttpUrl, ValidationError

from .models import (
    Authentication,
    Permission,
    Repository,
    RepositoryUpdate,
    Token,
    TokenRequest,
    TokenUpdate,
)
from .proxy import Services
from .stores import hash_token, new_token


class RepositoryView(BaseModel):
    name: str
    upstream_url: HttpUrl
    authentication: Authentication
    username: str | None
    permissions: list[Permission]

    @classmethod
    def of(cls, repository: Repository) -> "RepositoryView":
        return cls(**repository.model_dump(exclude={"secret"}))


class TokenView(BaseModel):
    id: str
    repository: str
    created_at: AwareDatetime
    expires_at: AwareDatetime
    expired: bool
    # None: everything the repository allows.
    permissions: list[Permission] | None

    @classmethod
    def of(cls, token: Token) -> "TokenView":
        return cls(**token.model_dump(exclude={"token_hash"}), expired=token.is_expired())


class CreatedToken(TokenView):
    # Returned once, at creation. Use it as the HTTP Basic password; any username works.
    token: str


T = TypeVar("T")
M = TypeVar("M", bound=BaseModel)


class Page(BaseModel, Generic[T]):
    items: list[T]
    # Pass as ``after`` to get the next page. None when this is the last one.
    next: str | None


Limit = Annotated[int, Query(ge=1, le=1000, description="Most items to return.")]
After = Annotated[
    str | None,
    Query(
        max_length=255,
        description="Return what follows this value: the 'next' of a previous page.",
    ),
]


def page_of(found: list[T], limit: int, key: Callable[[T], str]) -> Page[T]:
    """Build a page from a lookup that asked for one item more than ``limit``."""
    items = found[:limit]
    return Page(items=items, next=key(items[-1]) if len(found) > limit else None)


def merged(current: M, update: BaseModel) -> M:
    """Apply the fields an update sets and validate the result as a whole."""
    try:
        return current.model_validate(current.model_dump() | update.model_dump(exclude_unset=True))
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None


def create_management_app(services: Services) -> FastAPI:
    expected = services.settings.management_token.get_secret_value().encode()
    store = services.store

    def authenticate(request: Request) -> None:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.encode(), expected):
            raise HTTPException(401, "invalid management token")

    def check_repository(repository: Repository) -> None:
        if repository.upstream_url.scheme != "https":
            if not services.settings.allow_insecure_upstream:
                raise HTTPException(422, "upstream_url must use https")

    def check_expiry(token: Token) -> None:
        if token.is_expired():
            raise HTTPException(422, "expires_at must be in the future")

    def check_permissions(token: Token, repository: Repository) -> None:
        beyond = set(token.permissions or ()) - set(repository.permissions)
        if beyond:
            raise HTTPException(
                422, f"repository {repository.name!r} does not allow: {', '.join(sorted(beyond))}"
            )

    async def load_repository(name: str) -> Repository:
        repository = await store.get_repository(name)
        if repository is None:
            raise HTTPException(404, "repository not found")
        return repository

    async def load_token(name: str, token_id: str) -> Token:
        token = await store.get_token(token_id)
        if token is None or token.repository != name:
            raise HTTPException(404, "token not found")
        return token

    app = FastAPI(title="Git Credential Proxy management API")

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default answer echoes the request body, which can hold an upstream secret.
        detail = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.get("/health")
    @app.get("/ready")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # Every route of this router needs the management token.
    api = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticate)])

    @api.post("/repositories", status_code=201)
    async def create_repository(repository: Repository) -> RepositoryView:
        check_repository(repository)
        if await store.get_repository(repository.name) is not None:
            raise HTTPException(409, f"repository {repository.name!r} already exists")
        # Tokens left behind by an earlier repository of this name must stay dead.
        await store.delete_tokens_of(repository.name)
        await store.put_repository(repository)
        return RepositoryView.of(repository)

    @api.get("/repositories")
    async def list_repositories(limit: Limit = 100, after: After = None) -> Page[RepositoryView]:
        """Repositories in order of name."""
        found = await store.page_repositories(after=after, limit=limit + 1)
        return page_of([RepositoryView.of(r) for r in found], limit, lambda r: r.name)

    @api.get("/repositories/{name}")
    async def get_repository(name: str) -> RepositoryView:
        return RepositoryView.of(await load_repository(name))

    @api.patch("/repositories/{name}")
    async def update_repository(name: str, update: RepositoryUpdate) -> RepositoryView:
        repository = merged(await load_repository(name), update)
        check_repository(repository)
        await store.put_repository(repository)
        return RepositoryView.of(repository)

    @api.delete("/repositories/{name}", status_code=204)
    async def delete_repository(name: str) -> Response:
        # The repository goes first: without it none of its tokens is accepted.
        if not await store.delete_repository(name):
            raise HTTPException(404, "repository not found")
        await store.delete_tokens_of(name)
        return Response(status_code=204)

    @api.post("/repositories/{name}/tokens", status_code=201)
    async def create_token(name: str, request: TokenRequest) -> CreatedToken:
        repository = await load_repository(name)
        value = new_token()
        token = Token(
            id=str(uuid.uuid4()),
            repository=name,
            token_hash=hash_token(value),
            created_at=datetime.now(UTC),
            expires_at=request.expires_at,
            permissions=request.permissions,
        )
        check_expiry(token)
        check_permissions(token, repository)
        await store.put_token(token)
        return CreatedToken(**TokenView.of(token).model_dump(), token=value)

    @api.get("/repositories/{name}/tokens")
    async def list_tokens(name: str, limit: Limit = 100, after: After = None) -> Page[TokenView]:
        """A repository's tokens in order of id."""
        await load_repository(name)
        found = await store.page_tokens(name, after=after, limit=limit + 1)
        return page_of([TokenView.of(t) for t in found], limit, lambda t: t.id)

    @api.get("/repositories/{name}/tokens/{token_id}")
    async def get_token(name: str, token_id: str) -> TokenView:
        return TokenView.of(await load_token(name, token_id))

    @api.patch("/repositories/{name}/tokens/{token_id}")
    async def update_token(name: str, token_id: str, update: TokenUpdate) -> TokenView:
        repository = await load_repository(name)
        current = await load_token(name, token_id)
        if current.is_expired():
            # A store may drop expired tokens at any time, so one never becomes valid again.
            raise HTTPException(409, "token has expired; create a new one")
        token = merged(current, update)
        check_expiry(token)
        if "permissions" in update.model_fields_set:
            # Not otherwise: a token wider than a since-narrowed repository is capped
            # on every request and must stay changeable, for example to extend it.
            check_permissions(token, repository)
        await store.put_token(token)
        return TokenView.of(token)

    @api.delete("/repositories/{name}/tokens/{token_id}", status_code=204)
    async def revoke_token(name: str, token_id: str) -> Response:
        await load_token(name, token_id)
        await store.delete_token(token_id)
        return Response(status_code=204)

    app.include_router(api)
    return app
