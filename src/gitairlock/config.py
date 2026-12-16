"""Launch configuration, read with pydantic-settings.

Only how the proxy is started lives here. Repositories, upstream secrets and
tokens are managed at runtime through the management API.

Values come from environment variables (prefix ``GITAIRLOCK_``) and from a YAML
file whose path is given by ``GITAIRLOCK_CONFIG_FILE`` (default ``config.yaml``).
Environment variables win over the file. The file is optional and must not
hold the management token.
"""

import os
from typing import Any

from pydantic import SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

CONFIG_FILE_ENV = "GITAIRLOCK_CONFIG_FILE"


class LaunchFile(YamlConfigSettingsSource):
    """The YAML file. It may hold launch settings and nothing else."""

    def __call__(self) -> dict[str, Any]:
        data = super().__call__()
        keys = {key.lower() for key in data}
        if "management_token" in keys:
            raise ValueError(
                "management_token must not be in the config file; "
                "set GITAIRLOCK_MANAGEMENT_TOKEN instead"
            )
        # Checked here so that the error names the keys without printing their values.
        unknown = sorted(keys - self.settings_cls.model_fields.keys())
        if unknown:
            raise ValueError(f"unknown settings in the config file: {', '.join(unknown)}")
        return data


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GITAIRLOCK_", extra="forbid")

    # The control plane sends this as a bearer token to the management API.
    management_token: SecretStr

    git_host: str = "0.0.0.0"  # noqa: S104 - runs in a container
    git_port: int = 8080
    management_host: str = "0.0.0.0"  # noqa: S104
    management_port: int = 8081

    upstream_connect_timeout_seconds: float = 10.0
    # Longest silence tolerated on an upstream connection, not a total limit.
    upstream_idle_timeout_seconds: float = 300.0

    # Lets repositories be registered with a plain-HTTP upstream. Local testing only.
    allow_insecure_upstream: bool = False

    @field_validator("management_token")
    @classmethod
    def _not_blank(cls, value: SecretStr) -> SecretStr:
        # An empty token would be matched by a request that sends no token at all.
        if not value.get_secret_value().strip():
            raise ValueError("management_token must not be empty")
        return value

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
            LaunchFile(settings_cls, yaml_file=yaml_file),
        )
