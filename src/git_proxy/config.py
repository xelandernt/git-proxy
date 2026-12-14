"""Configuration, read with pydantic-settings.

Values come from environment variables (prefix ``GIT_PROXY_``) and from a YAML
file whose path is given by ``GIT_PROXY_CONFIG_FILE`` (default ``config.yaml``).
Environment variables win over the file.
"""

import os
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

CONFIG_FILE_ENV = "GIT_PROXY_CONFIG_FILE"


class Provider(BaseModel):
    """An upstream Git host that speaks Smart HTTP."""

    base_url: HttpUrl
    authentication: Literal["bearer", "basic"]
    # Username for basic auth when the stored secret holds only a token.
    username: str | None = None

    def repository_url(self, repository: str) -> str:
        return f"{str(self.base_url).rstrip('/')}/{repository}.git"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GIT_PROXY_", env_nested_delimiter="__")

    providers: dict[str, Provider] = Field(default_factory=dict)

    # The control plane sends this as a bearer token to the management API.
    management_token: SecretStr

    git_host: str = "0.0.0.0"  # noqa: S104 - runs in a container
    git_port: int = 8080
    management_host: str = "0.0.0.0"  # noqa: S104
    management_port: int = 8081

    aws_region: str | None = None
    credential_cache_seconds: float = 60.0

    upstream_connect_timeout_seconds: float = 10.0
    # Longest silence tolerated on an upstream connection, not a total limit.
    upstream_idle_timeout_seconds: float = 300.0

    # Audit events kept in memory per session for the audit endpoint.
    audit_events_per_session: int = 1000

    # Only for local testing against a plain-HTTP upstream.
    allow_insecure_upstream: bool = False

    @model_validator(mode="after")
    def _upstreams_use_tls(self) -> "Settings":
        if not self.allow_insecure_upstream:
            for name, provider in self.providers.items():
                if provider.base_url.scheme != "https":
                    raise ValueError(f"provider {name!r}: base_url must use https")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        yaml_file = os.environ.get(CONFIG_FILE_ENV, "config.yaml")
        return (
            init_settings,
            env_settings,
            YamlConfigSettingsSource(settings_cls, yaml_file=yaml_file),
        )
