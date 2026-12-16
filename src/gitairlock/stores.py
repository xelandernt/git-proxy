"""Where repositories and tokens are kept.

``Store`` is the interface. ``InMemoryStore`` is the default: its contents are
lost on restart and are not shared between replicas. ``gitairlock.dynamodb``
has a store that keeps them in DynamoDB. To keep them somewhere else, implement
the interface and pass an instance to ``gitairlock.proxy.Services``.
"""

import hashlib
import secrets
from typing import Protocol

from .models import Repository, Token


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Tokens are high-entropy random strings, so a plain SHA-256 is enough."""
    return hashlib.sha256(token.encode()).hexdigest()


class Store(Protocol):
    """Stores repositories, with their upstream secrets, and tokens.

    A store that persists repositories is responsible for protecting the
    secret at rest. Read it with ``repository.secret.get_secret_value()``:
    pydantic's ``model_dump_json()`` writes a mask instead of the value.

    Only the hash of a token's value is ever stored. A store may drop expired
    tokens whenever it likes; callers check expiry themselves on every request.
    """

    async def put_repository(self, repository: Repository) -> None:
        """Insert a repository, or replace the one of the same name."""

    async def get_repository(self, name: str) -> Repository | None: ...

    async def page_repositories(self, *, after: str | None, limit: int) -> list[Repository]:
        """Up to ``limit`` repositories in order of name, those after ``after`` if given."""

    async def delete_repository(self, name: str) -> bool:
        """Remove a repository, not its tokens. Returns False if it did not exist."""

    async def put_token(self, token: Token) -> None:
        """Insert a token, or replace the one of the same id."""

    async def get_token(self, token_id: str) -> Token | None: ...

    async def get_token_by_hash(self, token_hash: str) -> Token | None: ...

    async def page_tokens(self, repository: str, *, after: str | None, limit: int) -> list[Token]:
        """Up to ``limit`` tokens of a repository in order of id, those after ``after`` if given."""

    async def delete_token(self, token_id: str) -> bool:
        """Remove a token. Returns False if it did not exist."""

    async def delete_tokens_of(self, repository: str) -> None:
        """Remove every token of a repository."""


class InMemoryStore:
    def __init__(self) -> None:
        self._repositories: dict[str, Repository] = {}
        self._tokens: dict[str, Token] = {}
        self._token_id_by_hash: dict[str, str] = {}

    async def put_repository(self, repository: Repository) -> None:
        self._repositories[repository.name] = repository

    async def get_repository(self, name: str) -> Repository | None:
        return self._repositories.get(name)

    async def page_repositories(self, *, after: str | None, limit: int) -> list[Repository]:
        names = sorted(name for name in self._repositories if after is None or name > after)
        return [self._repositories[name] for name in names[:limit]]

    async def delete_repository(self, name: str) -> bool:
        return self._repositories.pop(name, None) is not None

    async def put_token(self, token: Token) -> None:
        self._remove([t for t in self._tokens.values() if t.is_expired()])
        self._tokens[token.id] = token
        self._token_id_by_hash[token.token_hash] = token.id

    async def get_token(self, token_id: str) -> Token | None:
        return self._tokens.get(token_id)

    async def get_token_by_hash(self, token_hash: str) -> Token | None:
        token_id = self._token_id_by_hash.get(token_hash)
        return self._tokens.get(token_id) if token_id else None

    async def page_tokens(self, repository: str, *, after: str | None, limit: int) -> list[Token]:
        ids = sorted(
            t.id
            for t in self._tokens.values()
            if t.repository == repository and (after is None or t.id > after)
        )
        return [self._tokens[token_id] for token_id in ids[:limit]]

    async def delete_token(self, token_id: str) -> bool:
        token = self._tokens.get(token_id)
        if token is None:
            return False
        self._remove([token])
        return True

    async def delete_tokens_of(self, repository: str) -> None:
        self._remove([t for t in self._tokens.values() if t.repository == repository])

    def _remove(self, tokens: list[Token]) -> None:
        for token in tokens:
            del self._tokens[token.id]
            self._token_id_by_hash.pop(token.token_hash, None)
