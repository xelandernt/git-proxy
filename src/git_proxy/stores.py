"""Where repositories and tokens are kept.

``RepositoryStore`` and ``TokenStore`` are the interfaces. The in-memory
implementations are the only ones shipped: their contents are lost on restart
and are not shared between replicas. To keep state somewhere else, implement
the interfaces and pass the instances to ``git_proxy.proxy.Services``.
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


class RepositoryStore(Protocol):
    """Stores repositories, including their upstream secrets.

    A store that persists them is responsible for protecting the secret at
    rest. Read it with ``repository.secret.get_secret_value()``: pydantic's
    ``model_dump_json()`` writes a mask instead of the value.
    """

    async def put(self, repository: Repository) -> None:
        """Insert a repository, or replace the one of the same name."""

    async def get(self, name: str) -> Repository | None: ...

    async def page(self, *, after: str | None, limit: int) -> list[Repository]:
        """Up to ``limit`` repositories in order of name, those after ``after`` if given."""

    async def delete(self, name: str) -> bool:
        """Remove a repository. Returns False if it did not exist."""


class TokenStore(Protocol):
    """Stores tokens. Only the hash of a token's value is ever stored.

    Implementations may drop expired tokens whenever they like; callers check
    expiry themselves on every request.
    """

    async def put(self, token: Token) -> None:
        """Insert a token, or replace the one of the same id."""

    async def get(self, token_id: str) -> Token | None: ...

    async def get_by_hash(self, token_hash: str) -> Token | None: ...

    async def page(self, repository: str, *, after: str | None, limit: int) -> list[Token]:
        """Up to ``limit`` tokens of a repository in order of id, those after ``after`` if given."""

    async def delete(self, token_id: str) -> bool:
        """Remove a token. Returns False if it did not exist."""

    async def delete_for_repository(self, repository: str) -> None:
        """Remove every token of a repository."""


class InMemoryRepositoryStore:
    def __init__(self) -> None:
        self._by_name: dict[str, Repository] = {}

    async def put(self, repository: Repository) -> None:
        self._by_name[repository.name] = repository

    async def get(self, name: str) -> Repository | None:
        return self._by_name.get(name)

    async def page(self, *, after: str | None, limit: int) -> list[Repository]:
        names = sorted(name for name in self._by_name if after is None or name > after)
        return [self._by_name[name] for name in names[:limit]]

    async def delete(self, name: str) -> bool:
        return self._by_name.pop(name, None) is not None


class InMemoryTokenStore:
    def __init__(self) -> None:
        self._by_id: dict[str, Token] = {}
        self._id_by_hash: dict[str, str] = {}

    async def put(self, token: Token) -> None:
        self._remove([t for t in self._by_id.values() if t.is_expired()])
        self._by_id[token.id] = token
        self._id_by_hash[token.token_hash] = token.id

    async def get(self, token_id: str) -> Token | None:
        return self._by_id.get(token_id)

    async def get_by_hash(self, token_hash: str) -> Token | None:
        token_id = self._id_by_hash.get(token_hash)
        return self._by_id.get(token_id) if token_id else None

    async def page(self, repository: str, *, after: str | None, limit: int) -> list[Token]:
        ids = sorted(
            t.id
            for t in self._by_id.values()
            if t.repository == repository and (after is None or t.id > after)
        )
        return [self._by_id[token_id] for token_id in ids[:limit]]

    async def delete(self, token_id: str) -> bool:
        token = self._by_id.get(token_id)
        if token is None:
            return False
        self._remove([token])
        return True

    async def delete_for_repository(self, repository: str) -> None:
        self._remove([t for t in self._by_id.values() if t.repository == repository])

    def _remove(self, tokens: list[Token]) -> None:
        for token in tokens:
            del self._by_id[token.id]
            self._id_by_hash.pop(token.token_hash, None)
