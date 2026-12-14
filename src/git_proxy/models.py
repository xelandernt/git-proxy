"""Access policies, sessions and audit events."""

import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

Permission = Literal["read", "write"]

_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


def normalize_repository(path: str) -> str | None:
    """Return the canonical ``OWNER/name`` form of a repository path, or None if invalid.

    Rejects empty, dot-leading and otherwise unusual segments so that a client
    path can never climb out of the provider's base URL.
    """
    path = path.strip("/").removesuffix(".git")
    segments = path.split("/")
    if len(segments) < 2 or not all(_SEGMENT.match(s) for s in segments):
        return None
    return path


class RepositoryGrant(BaseModel):
    provider: str
    repository: str
    permissions: list[Permission] = Field(min_length=1)
    credential_ref: str = Field(min_length=1)

    # Ref-level restrictions are not enforced by this proxy. They are accepted
    # in the schema only so that a policy asking for one can be rejected.
    allowed_push_refs: list[str] | None = None
    allow_force_push: bool | None = None
    allow_delete: bool | None = None

    @field_validator("repository")
    @classmethod
    def _valid_repository(cls, value: str) -> str:
        normalized = normalize_repository(value)
        if normalized is None:
            raise ValueError("repository must look like OWNER/name")
        return normalized

    @model_validator(mode="after")
    def _no_unsupported_restrictions(self) -> "RepositoryGrant":
        unsupported = [
            name
            for name, restricts in (
                ("allowed_push_refs", self.allowed_push_refs is not None),
                ("allow_force_push", self.allow_force_push is False),
                ("allow_delete", self.allow_delete is False),
            )
            if restricts
        ]
        if unsupported:
            raise ValueError(
                f"{', '.join(unsupported)}: ref-level restrictions are not supported; "
                "enforce them on the Git provider and omit them here"
            )
        return self


class Policy(BaseModel):
    sandbox_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    task_id: str | None = None
    expires_at: AwareDatetime
    repositories: list[RepositoryGrant]

    def grant_for(self, provider: str, repository: str) -> RepositoryGrant | None:
        for grant in self.repositories:
            if grant.provider == provider and grant.repository == repository:
                return grant
        return None


class PolicyUpdate(BaseModel):
    expires_at: AwareDatetime | None = None
    repositories: list[RepositoryGrant] | None = None


class Session(BaseModel):
    id: str
    token_hash: str
    created_at: AwareDatetime
    policy: Policy

    def is_expired(self, now: datetime | None = None) -> bool:
        return (now or datetime.now(UTC)) >= self.policy.expires_at


class AuditEvent(BaseModel):
    timestamp: AwareDatetime
    session_id: str | None = None
    sandbox_id: str | None = None
    tenant_id: str | None = None
    task_id: str | None = None
    provider: str | None = None
    repository: str | None = None
    operation: str | None = None
    authorization: Literal["allowed", "denied"]
    reason: str | None = None
    http_status: int
    duration_ms: int
    bytes_received: int = 0
    bytes_sent: int = 0
