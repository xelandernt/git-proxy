"""Tests that need neither Docker nor the network."""

import boto3
import pytest
from botocore.stub import Stubber
from pydantic import ValidationError

from git_proxy.config import Provider, Settings
from git_proxy.credentials import (
    CredentialError,
    SecretsManagerCredentialStore,
    parse_secret,
)
from git_proxy.models import RepositoryGrant, normalize_repository

BEARER = Provider(base_url="https://bitbucket.example.com/scm/", authentication="bearer")
BASIC = Provider(base_url="https://github.com/", authentication="basic")


def secrets_manager():
    client = boto3.client(
        "secretsmanager",
        region_name="eu-central-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    return client, Stubber(client)


async def test_secrets_manager_store_reads_and_caches():
    client, stubber = secrets_manager()
    stubber.add_response(
        "get_secret_value",
        {"SecretString": '{"username": "svc", "password": "hunter2"}'},
        {"SecretId": "secrets/bitbucket/backend"},
    )
    with stubber:
        store = SecretsManagerCredentialStore(client)
        first = await store.get("secrets/bitbucket/backend")
        second = await store.get("secrets/bitbucket/backend")  # no second AWS call queued
        stubber.assert_no_pending_responses()

    assert first is second
    assert first.authorization_header(BASIC) == "Basic c3ZjOmh1bnRlcjI="
    assert first.authorization_header(BEARER) == "Bearer hunter2"
    assert "hunter2" not in repr(first)


async def test_secrets_manager_failure_is_a_credential_error_without_details():
    client, stubber = secrets_manager()
    stubber.add_client_error("get_secret_value", "ResourceNotFoundException", "sensitive detail")
    with stubber:
        with pytest.raises(CredentialError) as error:
            await SecretsManagerCredentialStore(client).get("secrets/missing")

    assert "sensitive detail" not in str(error.value)


def test_secret_formats():
    assert parse_secret("plain-token\n").secret.get_secret_value() == "plain-token"
    assert parse_secret('{"token": "t"}').authorization_header(BEARER) == "Bearer t"
    with pytest.raises(CredentialError):
        parse_secret('{"user": "x"}')
    with pytest.raises(CredentialError):
        parse_secret("  ")
    with pytest.raises(CredentialError):  # basic auth with no username anywhere
        parse_secret("plain-token").authorization_header(BASIC)


def test_settings_from_yaml_file_and_environment(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(
        "providers:\n"
        "  bitbucket-internal:\n"
        "    base_url: https://bitbucket.company.com/scm/\n"
        "    authentication: bearer\n"
        "git_port: 9000\n"
    )
    monkeypatch.setenv("GIT_PROXY_CONFIG_FILE", str(config))
    monkeypatch.setenv("GIT_PROXY_MANAGEMENT_TOKEN", "from-env")
    monkeypatch.setenv("GIT_PROXY_GIT_PORT", "9001")

    settings = Settings()

    provider = settings.providers["bitbucket-internal"]
    assert provider.repository_url("PROJECT/backend") == (
        "https://bitbucket.company.com/scm/PROJECT/backend.git"
    )
    assert settings.git_port == 9001  # environment wins over the file
    assert "from-env" not in repr(settings)


def test_plain_http_upstream_is_refused():
    with pytest.raises(ValidationError, match="must use https"):
        Settings(
            management_token="x",
            providers={"p": {"base_url": "http://git.example.com/", "authentication": "basic"}},
        )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("PROJECT/backend.git", "PROJECT/backend"),
        ("/group/sub/repo/", "group/sub/repo"),
        ("backend", None),
        ("PROJECT/../other", None),
        ("PROJECT/.hidden", None),
        ("PROJECT//backend", None),
        ("PROJECT/back end", None),
    ],
)
def test_normalize_repository(path, expected):
    assert normalize_repository(path) == expected


@pytest.mark.parametrize(
    "restriction",
    [
        {"allowed_push_refs": ["refs/heads/fixit/TCK-123"]},
        {"allow_force_push": False},
        {"allow_delete": False},
    ],
)
def test_ref_level_restrictions_are_rejected(restriction):
    with pytest.raises(ValidationError, match="not supported"):
        RepositoryGrant(
            provider="p",
            repository="PROJECT/backend",
            permissions=["read", "write"],
            credential_ref="ref",
            **restriction,
        )
