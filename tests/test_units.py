"""Tests that need neither Docker nor the network."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from gitairlock.config import Settings
from gitairlock.models import Repository, Token
from gitairlock.stores import InMemoryStore, hash_token, new_token


def repository(**overrides) -> Repository:
    fields = {
        "name": "backend",
        "upstream_url": "https://github.com/acme/backend.git",
        "authentication": "basic",
        "username": "x-access-token",
        "secret": "hunter2",
        "permissions": ["write", "read", "read"],
    }
    return Repository.model_validate(fields | overrides)


def token(**overrides) -> Token:
    now = datetime.now(UTC)
    fields = {
        "id": "t1",
        "repository": "backend",
        "token_hash": hash_token(new_token()),
        "created_at": now,
        "expires_at": now + timedelta(hours=1),
    }
    return Token.model_validate(fields | overrides)


def test_settings_from_yaml_file_and_environment(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("git_port: 9000\nmanagement_port: 9002\n")
    monkeypatch.setenv("GITAIRLOCK_CONFIG_FILE", str(config))
    monkeypatch.setenv("GITAIRLOCK_MANAGEMENT_TOKEN", "from-env")
    monkeypatch.setenv("GITAIRLOCK_GIT_PORT", "9001")

    settings = Settings()

    assert settings.git_port == 9001  # environment wins over the file
    assert settings.management_port == 9002
    assert settings.management_token.get_secret_value() == "from-env"
    assert "from-env" not in repr(settings)


def test_config_file_is_optional(monkeypatch):
    monkeypatch.setenv("GITAIRLOCK_MANAGEMENT_TOKEN", "from-env")
    assert Settings().git_port == 8080


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("management_token: in-a-file\n", "GITAIRLOCK_MANAGEMENT_TOKEN"),
        # Proxy logic does not belong in the file; an old config fails loudly.
        ("providers:\n  github:\n    base_url: https://github.com/\n", "providers"),
        ("repositories: []\n", "repositories"),
    ],
)
def test_config_file_holds_launch_settings_only(tmp_path, monkeypatch, content, message):
    config = tmp_path / "config.yaml"
    config.write_text(content)
    monkeypatch.setenv("GITAIRLOCK_CONFIG_FILE", str(config))
    monkeypatch.setenv("GITAIRLOCK_MANAGEMENT_TOKEN", "from-env")

    with pytest.raises(ValueError, match=message):
        Settings()


def test_unknown_config_keys_are_named_without_their_values(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("managment_token: s3cret-typo\n")
    monkeypatch.setenv("GITAIRLOCK_CONFIG_FILE", str(config))

    with pytest.raises(ValueError, match="managment_token") as error:
        Settings(management_token="x")

    assert "s3cret-typo" not in str(error.value)


@pytest.mark.parametrize("blank", ["", "   "])
def test_management_token_must_not_be_blank(blank):
    with pytest.raises(ValidationError, match="must not be empty"):
        Settings(management_token=blank)


def test_tokens_are_hashed():
    value = new_token()
    assert len(value) >= 40
    assert value not in hash_token(value)
    assert hash_token(value) == hash_token(value) != hash_token(new_token())


def test_example_config_is_valid_and_shows_the_defaults(monkeypatch):
    defaults = Settings(management_token="x")
    example = Path(__file__).parent.parent / "config.example.yaml"
    monkeypatch.setenv("GITAIRLOCK_CONFIG_FILE", str(example))

    assert "\ngit_port: 8080\n" in example.read_text()
    assert Settings(management_token="x").model_dump() == defaults.model_dump()


def test_repository_authorization_header_and_url():
    basic = repository(upstream_url="https://github.com/acme/backend.git/")
    bearer = repository(authentication="bearer", username=None)

    assert basic.url == "https://github.com/acme/backend.git"
    assert basic.authorization_header() == "Basic eC1hY2Nlc3MtdG9rZW46aHVudGVyMg=="
    assert bearer.authorization_header() == "Bearer hunter2"
    assert basic.permissions == ["read", "write"]
    assert "hunter2" not in repr(basic)
    assert "hunter2" not in basic.model_dump_json()
    # Basic credentials are base64-encoded, so they need not be ASCII.
    assert repository(secret="pässwort").authorization_header().startswith("Basic ")


@pytest.mark.parametrize(
    ("name", "valid"),
    [
        ("backend", True),
        ("shared-library_2.0", True),
        ("PROJECT/backend", False),
        ("..", False),
        (".hidden", False),
        ("back end", False),
        ("backend.git", False),
        ("backend\n", False),
        ("", False),
        ("x" * 101, False),
    ],
)
def test_repository_names(name, valid):
    if valid:
        assert repository(name=name).name == name
    else:
        with pytest.raises(ValidationError):
            repository(name=name)


def test_token_permissions_are_capped_by_the_repository():
    read_write = repository()
    read_only = repository(permissions=["read"])

    assert token().allows("write", read_write)
    assert not token().allows("write", read_only)
    assert not token(permissions=["read"]).allows("write", read_write)
    assert not token(permissions=["read", "write"]).allows("write", read_only)
    assert token(permissions=["read", "write"]).allows("read", read_only)


async def test_the_in_memory_store_drops_expired_tokens_when_one_is_stored():
    store = InMemoryStore()
    live = token(id="live")
    expired = token(id="expired", expires_at=datetime.now(UTC) - timedelta(seconds=1))
    await store.put_token(expired)
    assert await store.get_token("expired") == expired

    await store.put_token(live)

    assert await store.get_token("expired") is None
    assert await store.get_token_by_hash(expired.token_hash) is None
    assert await store.page_tokens("backend", after=None, limit=10) == [live]
