"""Upstream credential lookup.

``CredentialStore`` is the interface. ``SecretsManagerCredentialStore`` reads
from AWS Secrets Manager, where ``credential_ref`` is the secret's name or ARN.

A secret is either a JSON object, ``{"token": "..."}`` or
``{"username": "...", "password": "..."}``, or a plain string holding a token.
"""

import asyncio
import base64
import json
import time
from typing import Any, Protocol

from pydantic import BaseModel, SecretStr

from .config import Provider


class CredentialError(Exception):
    """The upstream credential could not be resolved. Never carries secret material."""


class Credential(BaseModel):
    username: str | None = None
    secret: SecretStr

    def authorization_header(self, provider: Provider) -> str:
        secret = self.secret.get_secret_value()
        if provider.authentication == "bearer":
            return f"Bearer {secret}"
        username = self.username or provider.username
        if not username:
            raise CredentialError("basic authentication needs a username")
        return "Basic " + base64.b64encode(f"{username}:{secret}".encode()).decode()


def parse_secret(value: str) -> Credential:
    try:
        data = json.loads(value)
    except ValueError:
        data = None
    if isinstance(data, dict):
        secret = data.get("token") or data.get("password")
        if not isinstance(secret, str) or not secret:
            raise CredentialError("secret has neither 'token' nor 'password'")
        username = data.get("username")
        return Credential(username=username if isinstance(username, str) else None, secret=secret)
    if not value.strip():
        raise CredentialError("secret is empty")
    return Credential(secret=value.strip())


class CredentialStore(Protocol):
    async def get(self, credential_ref: str) -> Credential:
        """Return the credential, or raise CredentialError."""


class SecretsManagerCredentialStore:
    def __init__(
        self,
        client: Any | None = None,
        *,
        region_name: str | None = None,
        cache_seconds: float = 60.0,
    ) -> None:
        if client is None:
            import boto3

            client = boto3.client("secretsmanager", region_name=region_name)
        self._client = client
        self._cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, Credential]] = {}

    async def get(self, credential_ref: str) -> Credential:
        cached = self._cache.get(credential_ref)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            response = await asyncio.to_thread(
                self._client.get_secret_value, SecretId=credential_ref
            )
        except Exception as exc:
            # Only the exception type: AWS error text is not needed by callers
            # and this message can end up in logs.
            raise CredentialError(
                f"could not read secret {credential_ref!r}: {type(exc).__name__}"
            ) from None
        value = response.get("SecretString")
        if not isinstance(value, str):
            raise CredentialError(f"secret {credential_ref!r} has no string value")
        credential = parse_secret(value)
        self._cache[credential_ref] = (time.monotonic() + self._cache_seconds, credential)
        return credential
