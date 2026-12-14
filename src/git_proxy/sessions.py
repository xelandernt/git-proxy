"""Session storage.

``SessionStore`` is the interface; implement it to keep sessions somewhere
else. ``InMemorySessionStore`` is the only implementation shipped: sessions are
lost on restart and are not shared between replicas.
"""

import hashlib
import secrets
from typing import Protocol

from .models import Policy, Session


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Tokens are high-entropy random strings, so a plain SHA-256 is enough."""
    return hashlib.sha256(token.encode()).hexdigest()


class SessionStore(Protocol):
    """Stores sessions. Only the hash of a session's token is ever stored.

    Implementations may drop expired sessions whenever they like; callers
    check expiry themselves on every request.
    """

    async def put(self, session: Session) -> None:
        """Insert or replace a session."""

    async def get(self, session_id: str) -> Session | None: ...

    async def get_by_token_hash(self, token_hash: str) -> Session | None: ...

    async def delete(self, session_id: str) -> bool:
        """Remove a session. Returns False if it did not exist."""


class InMemorySessionStore:
    def __init__(self) -> None:
        self._by_id: dict[str, Session] = {}
        self._id_by_token_hash: dict[str, str] = {}

    async def put(self, session: Session) -> None:
        self._purge_expired()
        self._by_id[session.id] = session
        self._id_by_token_hash[session.token_hash] = session.id

    async def get(self, session_id: str) -> Session | None:
        return self._by_id.get(session_id)

    async def get_by_token_hash(self, token_hash: str) -> Session | None:
        session_id = self._id_by_token_hash.get(token_hash)
        return self._by_id.get(session_id) if session_id else None

    async def delete(self, session_id: str) -> bool:
        session = self._by_id.pop(session_id, None)
        if session is None:
            return False
        self._id_by_token_hash.pop(session.token_hash, None)
        return True

    def _purge_expired(self) -> None:
        for session in [s for s in self._by_id.values() if s.is_expired()]:
            del self._by_id[session.id]
            self._id_by_token_hash.pop(session.token_hash, None)


def with_policy(session: Session, policy: Policy) -> Session:
    return session.model_copy(update={"policy": policy})
