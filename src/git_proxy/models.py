"""Repositories and the tokens that give access to them."""

import base64
import re
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    field_validator,
    model_validator,
)

Permission = Literal["read", "write"]
Authentication = Literal["bearer", "basic"]

# A repository name is one URL path segment: "app" is served at /app.git.
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


def _unique(permissions: list[Permission]) -> list[Permission]:
    return sorted(set(permissions))


Permissions = Annotated[list[Permission], Field(min_length=1), AfterValidator(_unique)]

# What the API accepts. An unknown field is an error, not something to ignore:
# a mistyped "permissions" would otherwise create a token that can do everything.
STRICT = ConfigDict(extra="forbid")


class Repository(BaseModel):
    """An upstream repository and the credential the proxy uses to reach it.

    ``permissions`` is the most any token of this repository can do.
    """

    model_config = STRICT

    name: str = Field(max_length=100)
    # The repository's own clone URL, for example https://github.com/acme/app.git
    upstream_url: HttpUrl
    authentication: Authentication
    # Required for basic authentication, ignored for bearer.
    username: str | None = None
    secret: SecretStr = Field(min_length=1)
    permissions: Permissions

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not NAME.fullmatch(value):
            raise ValueError("name may hold letters, digits, '.', '_' and '-' only")
        if value.lower().endswith(".git"):
            raise ValueError("name must not end in .git; the proxy adds it")
        return value

    @field_validator("upstream_url")
    @classmethod
    def _plain_url(cls, value: HttpUrl) -> HttpUrl:
        if value.username or value.password:
            raise ValueError("upstream_url must not hold credentials; use 'secret'")
        if value.query is not None or value.fragment is not None:
            raise ValueError("upstream_url must not have a query or fragment")
        return value

    @field_validator("secret")
    @classmethod
    def _clean_secret(cls, value: SecretStr) -> SecretStr:
        # Typically a newline picked up from a file. It would only fail later, on every clone.
        secret = value.get_secret_value()
        if secret != secret.strip() or not secret.isprintable():
            raise ValueError("secret must not hold control characters or surrounding whitespace")
        return value

    @model_validator(mode="after")
    def _fits_the_authentication(self) -> "Repository":
        if self.authentication == "basic" and (not self.username or ":" in self.username):
            raise ValueError("basic authentication needs a username without ':'")
        secret = self.secret.get_secret_value()
        if self.authentication == "bearer" and (not secret.isascii() or " " in secret):
            raise ValueError("a bearer secret must be ASCII without spaces")
        return self

    @property
    def url(self) -> str:
        return str(self.upstream_url).rstrip("/")

    def authorization_header(self) -> str:
        secret = self.secret.get_secret_value()
        if self.authentication == "bearer":
            return f"Bearer {secret}"
        return "Basic " + base64.b64encode(f"{self.username}:{secret}".encode()).decode()


class RepositoryUpdate(BaseModel):
    """Fields to change on a repository. Its name cannot be changed."""

    model_config = STRICT

    upstream_url: HttpUrl | None = None
    authentication: Authentication | None = None
    username: str | None = None
    secret: SecretStr | None = None
    permissions: Permissions | None = None


class TokenRequest(BaseModel):
    model_config = STRICT

    expires_at: AwareDatetime
    # A subset of the repository's permissions. Omitted: everything the repository allows.
    permissions: Permissions | None = None


class TokenUpdate(BaseModel):
    model_config = STRICT

    expires_at: AwareDatetime | None = None
    permissions: Permissions | None = None


class Token(BaseModel):
    """Access to one repository through the proxy. Only the token's hash is kept."""

    id: str
    repository: str
    token_hash: str
    created_at: AwareDatetime
    expires_at: AwareDatetime
    # None follows the repository: the token can do whatever the repository allows.
    permissions: Permissions | None = None

    def is_expired(self, now: datetime | None = None) -> bool:
        return (now or datetime.now(UTC)) >= self.expires_at

    def allows(self, permission: Permission, repository: Repository) -> bool:
        """The repository's permissions are a ceiling, applied on every request."""
        if permission not in repository.permissions:
            return False
        return self.permissions is None or permission in self.permissions
