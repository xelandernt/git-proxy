"""The store contract, checked against the in-memory store and the DynamoDB one.

DynamoDB and KMS are moto's server on a local port. Set
``GITAIRLOCK_TEST_DYNAMODB_URL`` to use another DynamoDB endpoint instead, for
example DynamoDB Local.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from aiobotocore.session import get_session
from botocore.exceptions import ClientError
from moto.server import ThreadedMotoServer
from types_aiobotocore_dynamodb import DynamoDBClient
from types_aiobotocore_kms import KMSClient

from gitairlock.config import Settings
from gitairlock.dynamodb import DynamoDBStore, KMSEncryption, create_table
from gitairlock.management import create_management_app
from gitairlock.models import Repository, Token
from gitairlock.proxy import Services, create_git_app
from gitairlock.stores import hash_token, new_token

from .test_management import AUTH, REPOSITORY, UPSTREAM_SECRET, token_request

AWS = {"region_name": "us-east-1", "aws_access_key_id": "test", "aws_secret_access_key": "test"}


@pytest.fixture(scope="session")
def moto_url():
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest.fixture(scope="session")
def dynamodb_url(moto_url):
    return os.environ.get("GITAIRLOCK_TEST_DYNAMODB_URL") or moto_url


@asynccontextmanager
async def new_table(url: str) -> AsyncGenerator[tuple[DynamoDBClient, str]]:
    """A client and the name of an empty table, deleted afterwards."""
    async with get_session().create_client("dynamodb", endpoint_url=url, **AWS) as client:
        table = f"gitairlock-test-{uuid.uuid4().hex}"
        await create_table(client, table)
        yield client, table
        await client.delete_table(TableName=table)


@pytest.fixture
async def dynamodb(dynamodb_url):
    async with new_table(dynamodb_url) as (client, table):
        yield client, table


@asynccontextmanager
async def new_key(url: str) -> AsyncGenerator[tuple[KMSClient, str]]:
    """A KMS client and the id of a new key."""
    async with get_session().create_client("kms", endpoint_url=url, **AWS) as client:
        yield client, (await client.create_key())["KeyMetadata"]["KeyId"]


@pytest.fixture
async def kms(moto_url):
    async with new_key(moto_url) as (client, key):
        yield client, key


@pytest.fixture(params=["memory", "dynamodb", "dynamodb with kms"])
async def services(request, dynamodb_url, moto_url):
    settings = Settings(management_token="mgmt")
    if request.param == "memory":
        yield Services(settings)
        return
    async with new_table(dynamodb_url) as (client, table), new_key(moto_url) as (kms_client, key):
        encrypted = request.param == "dynamodb with kms"
        encryption = KMSEncryption(kms_client, key) if encrypted else None
        yield Services(settings, DynamoDBStore(client, table, encryption=encryption))


@pytest.fixture
def store(services):
    return services.store


def repository(name: str = "backend", **overrides: object) -> Repository:
    return Repository.model_validate(REPOSITORY | {"name": name} | overrides)


def token(**overrides: object) -> Token:
    now = datetime.now(UTC)
    fields = {
        "id": str(uuid.uuid4()),
        "repository": "backend",
        "token_hash": hash_token(new_token()),
        "created_at": now,
        "expires_at": now + timedelta(hours=1),
    }
    return Token.model_validate(fields | overrides)


async def test_a_repository_comes_back_as_it_was_stored(store):
    bearer = repository()
    basic = repository(
        "library", authentication="basic", username="x-access-token", permissions=["read"]
    )
    await store.put_repository(bearer)
    await store.put_repository(basic)

    assert await store.get_repository("backend") == bearer
    assert await store.get_repository("library") == basic
    stored = await store.get_repository("library")
    assert stored.secret.get_secret_value() == REPOSITORY["secret"]
    assert stored.authorization_header() == basic.authorization_header()
    assert await store.get_repository("missing") is None


async def test_putting_a_repository_again_replaces_it(store):
    await store.put_repository(repository(authentication="basic", username="bot"))
    rotated = repository(secret="rotated", permissions=["read"])
    await store.put_repository(rotated)

    stored = await store.get_repository("backend")
    assert stored == rotated
    assert stored.secret.get_secret_value() == "rotated"
    assert stored.username is None
    assert await store.page_repositories(after=None, limit=10) == [rotated]


async def test_deleting_a_repository(store):
    await store.put_repository(repository())
    await store.put_repository(repository("library"))

    assert await store.delete_repository("backend") is True
    assert await store.delete_repository("backend") is False
    assert await store.get_repository("backend") is None
    assert [r.name for r in await store.page_repositories(after=None, limit=10)] == ["library"]


async def test_repositories_are_paged_in_order_of_name(store):
    for name in ("delta", "alpha", "charlie", "bravo"):
        await store.put_repository(repository(name))

    async def names(after: str | None, limit: int) -> list[str]:
        return [r.name for r in await store.page_repositories(after=after, limit=limit)]

    assert await names(None, 10) == ["alpha", "bravo", "charlie", "delta"]
    assert await names(None, 2) == ["alpha", "bravo"]
    assert await names("bravo", 10) == ["charlie", "delta"]
    assert await names("bravo", 1) == ["charlie"]
    assert await names("b", 1) == ["bravo"]  # after need not be a stored name
    assert await names("delta", 10) == []
    assert await names("", 10) == ["alpha", "bravo", "charlie", "delta"]


async def test_a_token_comes_back_as_it_was_stored(store):
    unrestricted = token()
    narrowed = token(permissions=["read"], expires_at=datetime.now(UTC) + timedelta(days=30))
    await store.put_token(unrestricted)
    await store.put_token(narrowed)

    for stored in (unrestricted, narrowed):
        assert await store.get_token(stored.id) == stored
        assert await store.get_token_by_hash(stored.token_hash) == stored
    assert (await store.get_token(unrestricted.id)).permissions is None
    assert await store.get_token("missing") is None
    assert await store.get_token_by_hash(hash_token("missing")) is None


async def test_putting_a_token_again_replaces_it_in_every_lookup(store):
    original = token(permissions=["read", "write"])
    await store.put_token(original)
    changed = original.model_copy(
        update={"permissions": None, "expires_at": original.expires_at + timedelta(hours=5)}
    )
    await store.put_token(changed)

    assert await store.get_token(original.id) == changed
    assert await store.get_token_by_hash(original.token_hash) == changed
    assert await store.page_tokens("backend", after=None, limit=10) == [changed]


async def test_deleting_a_token_removes_it_from_every_lookup(store):
    revoked, kept = token(), token()
    await store.put_token(revoked)
    await store.put_token(kept)

    assert await store.delete_token(revoked.id) is True
    assert await store.delete_token(revoked.id) is False
    assert await store.delete_token("missing") is False
    assert await store.get_token(revoked.id) is None
    assert await store.get_token_by_hash(revoked.token_hash) is None
    assert await store.page_tokens("backend", after=None, limit=10) == [kept]
    assert await store.get_token_by_hash(kept.token_hash) == kept


async def test_tokens_are_paged_by_repository_in_order_of_id(store):
    stored = sorted((token() for _ in range(5)), key=lambda t: t.id)
    elsewhere = token(repository="library")
    for item in (*reversed(stored), elsewhere):
        await store.put_token(item)

    assert await store.page_tokens("backend", after=None, limit=10) == stored
    assert await store.page_tokens("backend", after=None, limit=2) == stored[:2]
    assert await store.page_tokens("backend", after=stored[1].id, limit=2) == stored[2:4]
    assert await store.page_tokens("backend", after=stored[-1].id, limit=10) == []
    assert await store.page_tokens("library", after=None, limit=10) == [elsewhere]
    assert await store.page_tokens("missing", after=None, limit=10) == []


async def test_deleting_a_repositorys_tokens_leaves_the_others(store):
    # More than fit in one DynamoDB transaction.
    doomed = [token() for _ in range(70)]
    kept = token(repository="library")
    for item in (*doomed, kept):
        await store.put_token(item)

    await store.delete_tokens_of("backend")
    await store.delete_tokens_of("missing")

    assert await store.page_tokens("backend", after=None, limit=1000) == []
    for item in doomed:
        assert await store.get_token(item.id) is None
        assert await store.get_token_by_hash(item.token_hash) is None
    assert await store.get_token_by_hash(kept.token_hash) == kept
    assert await store.page_tokens("library", after=None, limit=10) == [kept]


async def test_the_proxy_and_the_management_api_run_on_the_stores(services):
    management = httpx2.ASGITransport(app=create_management_app(services))
    git_traffic = httpx2.ASGITransport(app=create_git_app(services))
    async with (
        httpx2.AsyncClient(transport=management, base_url="http://api", headers=AUTH) as api,
        httpx2.AsyncClient(transport=git_traffic, base_url="http://git") as git,
    ):
        read_only = REPOSITORY | {"permissions": ["read"]}
        assert (await api.post("/api/v1/repositories", json=read_only)).status_code == 201
        assert (await api.post("/api/v1/repositories", json=read_only)).status_code == 409
        listed = (await api.get("/api/v1/repositories")).json()
        assert [r["name"] for r in listed["items"]] == ["backend"]

        tokens_url = "/api/v1/repositories/backend/tokens"
        created = (await api.post(tokens_url, json=token_request())).json()
        listed = (await api.get(tokens_url)).json()
        assert [t["id"] for t in listed["items"]] == [created["id"]]
        narrowed = await api.patch(f"{tokens_url}/{created['id']}", json={"permissions": ["read"]})
        assert narrowed.json()["permissions"] == ["read"]

        auth = ("sandbox", created["token"])
        push = await git.get("/backend.git/info/refs?service=git-receive-pack", auth=auth)
        assert (push.status_code, push.text) == (403, "write access not authorized\n")
        other = await git.get("/library.git/info/refs?service=git-upload-pack", auth=auth)
        assert (other.status_code, other.text) == (403, "repository not authorized\n")

        assert (await api.delete(f"{tokens_url}/{created['id']}")).status_code == 204
        revoked = await git.get("/backend.git/info/refs?service=git-upload-pack", auth=auth)
        assert (revoked.status_code, revoked.text) == (401, "invalid or revoked token\n")

        again = (await api.post(tokens_url, json=token_request())).json()
        assert (await api.delete("/api/v1/repositories/backend")).status_code == 204
        assert (await api.get(tokens_url)).status_code == 404
        assert await services.store.get_token(again["id"]) is None
        assert await services.store.get_token_by_hash(hash_token(again["token"])) is None


async def test_dynamodb_pages_are_filled_from_several_responses(dynamodb, monkeypatch):
    client, table = dynamodb
    query = client.query
    asked_for: list[int] = []

    async def two_at_a_time(**request):
        """Return two items a call, as DynamoDB returns fewer than asked on reaching 1 MB."""
        asked_for.append(request["Limit"])
        return await query(**request | {"Limit": min(request["Limit"], 2)})

    monkeypatch.setattr(client, "query", two_at_a_time)
    store = DynamoDBStore(client, table)
    names = [f"repository-{n}" for n in range(7)]
    for name in names:
        await store.put_repository(repository(name))

    assert [r.name for r in await store.page_repositories(after=None, limit=5)] == names[:5]
    assert asked_for == [5, 3, 1]
    assert [r.name for r in await store.page_repositories(after=names[1], limit=100)] == names[2:]

    stored = sorted([token() for _ in range(5)], key=lambda t: t.id)
    for item in stored:
        await store.put_token(item)
    assert await store.page_tokens("backend", after=None, limit=4) == stored[:4]
    assert await store.page_tokens("backend", after=stored[0].id, limit=10) == stored[1:]


async def test_dynamodb_keeps_a_token_as_one_item_that_expires_with_it(dynamodb):
    client, table = dynamodb
    stored = token(expires_at=datetime(2030, 1, 1, 12, 0, 0, 500_000, tzinfo=UTC))
    await DynamoDBStore(client, table).put_token(stored)

    (item,) = (await client.scan(TableName=table))["Items"]
    assert (item["pk"]["S"], item["sk"]["S"]) == (f"token#{stored.id}", "token")
    # Rounded up, so that the item is never removed before its token expires.
    expiry = int(datetime(2030, 1, 1, 12, 0, 1, tzinfo=UTC).timestamp())
    assert item["ttl"]["N"] == str(expiry)

    time_to_live = await client.describe_time_to_live(TableName=table)
    assert time_to_live["TimeToLiveDescription"]["AttributeName"] == "ttl"
    described = (await client.describe_table(TableName=table))["Table"]
    assert described["BillingModeSummary"]["BillingMode"] == "PAY_PER_REQUEST"
    indexes = {
        index["IndexName"]: [key["AttributeName"] for key in index["KeySchema"]]
        for index in described["GlobalSecondaryIndexes"]
    }
    assert indexes == {"token_hash": ["token_hash"], "repository": ["repository", "id"]}


async def test_dynamodb_deletes_a_repositorys_tokens_while_the_index_still_lists_them(
    dynamodb, monkeypatch
):
    client, table = dynamodb
    store = DynamoDBStore(client, table)
    stored = [token() for _ in range(60)]
    for item in stored:
        await store.put_token(item)
    asked_to_delete: list[str] = []

    async def not_yet_gone(token_id: str) -> bool:
        """The index lists a deleted token for a moment longer."""
        asked_to_delete.append(token_id)
        return True

    monkeypatch.setattr(store, "delete_token", not_yet_gone)
    await asyncio.wait_for(store.delete_tokens_of("backend"), timeout=10)

    assert sorted(asked_to_delete) == sorted(t.id for t in stored)


async def test_dynamodb_keys_too_long_to_exist_are_not_found(dynamodb):
    client, table = dynamodb
    store = DynamoDBStore(client, table)
    endless = "a" * 5000

    assert await store.get_repository(endless) is None
    assert await store.delete_repository(endless) is False
    assert await store.get_token(endless) is None
    assert await store.delete_token(endless) is False
    assert await store.page_tokens(endless, after=None, limit=10) == []
    await store.delete_tokens_of(endless)


async def test_dynamodb_keeps_repositories_and_tokens_apart_whatever_their_names(dynamodb):
    client, table = dynamodb
    store = DynamoDBStore(client, table)
    # Names that look like the store's own keys.
    names = ["hash", "repositories", "token", "tokens"]
    for name in names:
        await store.put_repository(repository(name))
        await store.put_token(token(repository=name))

    assert [r.name for r in await store.page_repositories(after=None, limit=10)] == names
    for name in names:
        assert len(await store.page_tokens(name, after=None, limit=10)) == 1
    await store.delete_tokens_of("repositories")
    assert [r.name for r in await store.page_repositories(after=None, limit=10)] == names
    assert await store.page_tokens("repositories", after=None, limit=10) == []
    assert len(await store.page_tokens("tokens", after=None, limit=10)) == 1


async def secret_of(store: DynamoDBStore, name: str) -> str:
    stored = await store.get_repository(name)
    assert stored is not None
    return stored.secret.get_secret_value()


async def stored_items(client: DynamoDBClient, table: str) -> dict[str, dict]:
    """The repository items of a table by name, as DynamoDB holds them."""
    items = (await client.scan(TableName=table))["Items"]
    return {item["sk"]["S"]: dict(item) for item in items if item["pk"]["S"] == "repositories"}


async def test_kms_keeps_the_secret_out_of_the_table(dynamodb, kms):
    client, table = dynamodb
    store = DynamoDBStore(client, table, encryption=KMSEncryption(*kms))
    await store.put_repository(repository())

    item = (await stored_items(client, table))["backend"]
    assert "secret" not in item
    assert UPSTREAM_SECRET.encode() not in item["secret_encrypted"]["B"]
    assert UPSTREAM_SECRET not in str(item)
    assert item["upstream_url"]["S"] == REPOSITORY["upstream_url"]

    # Another replica, which has decrypted nothing yet.
    replica = DynamoDBStore(client, table, encryption=KMSEncryption(*kms))
    assert await secret_of(replica, "backend") == UPSTREAM_SECRET
    (listed,) = await replica.page_repositories(after=None, limit=10)
    assert listed.secret.get_secret_value() == UPSTREAM_SECRET


async def test_kms_is_called_only_for_a_secret_not_seen_before(dynamodb, kms, monkeypatch):
    client, table = dynamodb
    kms_client, key = kms
    decrypt = kms_client.decrypt
    decrypted: list[dict[str, str]] = []

    async def counted(**request):
        decrypted.append(request["EncryptionContext"])
        return await decrypt(**request)

    monkeypatch.setattr(kms_client, "decrypt", counted)
    writer = DynamoDBStore(client, table, encryption=KMSEncryption(kms_client, key))
    reader = DynamoDBStore(client, table, encryption=KMSEncryption(kms_client, key))

    await writer.put_repository(repository())
    await writer.get_repository("backend")
    assert decrypted == []  # the writer knows what it encrypted

    for _ in range(3):
        assert await secret_of(reader, "backend") == UPSTREAM_SECRET
    assert decrypted == [{"repository": "backend"}]

    await writer.put_repository(repository(secret="rotated"))
    for _ in range(3):
        assert await secret_of(reader, "backend") == "rotated"
    assert len(decrypted) == 2

    # Deleting forgets the secret: the same row put back is decrypted again.
    item = (await stored_items(client, table))["backend"]
    assert await reader.delete_repository("backend") is True
    await client.put_item(TableName=table, Item=item)
    assert await secret_of(reader, "backend") == "rotated"
    assert len(decrypted) == 3


async def test_kms_binds_a_secret_to_its_repository(dynamodb, kms):
    client, table = dynamodb
    store = DynamoDBStore(client, table, encryption=KMSEncryption(*kms))
    await store.put_repository(repository("backend"))
    await store.put_repository(repository("library", secret="the-library-secret"))

    # Move the library's encrypted secret into the backend's row.
    items = await stored_items(client, table)
    items["backend"]["secret_encrypted"] = items["library"]["secret_encrypted"]
    await client.put_item(TableName=table, Item=items["backend"])

    replica = DynamoDBStore(client, table, encryption=KMSEncryption(*kms))
    with pytest.raises(ClientError, match="InvalidCiphertext"):
        await replica.get_repository("backend")
    assert await secret_of(replica, "library") == "the-library-secret"


async def test_encryption_can_be_turned_on_for_a_table_in_use(dynamodb, kms):
    client, table = dynamodb
    plain = DynamoDBStore(client, table)
    encrypting = DynamoDBStore(client, table, encryption=KMSEncryption(*kms))
    await plain.put_repository(repository())

    # A secret stored before is still read, and encrypted when it is next written.
    stored = await encrypting.get_repository("backend")
    assert stored is not None
    assert stored.secret.get_secret_value() == UPSTREAM_SECRET
    await encrypting.put_repository(stored)
    item = (await stored_items(client, table))["backend"]
    assert "secret" not in item and "secret_encrypted" in item

    # Without the key the row is refused, and the error holds no part of it.
    with pytest.raises(RuntimeError, match="repository backend is encrypted") as refused:
        await plain.get_repository("backend")
    assert "secret_encrypted" not in str(refused.value)
    with pytest.raises(RuntimeError, match="repository backend is encrypted"):
        await plain.page_repositories(after=None, limit=10)


async def test_kms_refuses_a_secret_it_cannot_encrypt_in_one_call(dynamodb, kms):
    client, table = dynamodb
    store = DynamoDBStore(client, table, encryption=KMSEncryption(*kms))

    await store.put_repository(repository(secret="s" * 4096))
    assert len(await secret_of(store, "backend")) == 4096
    with pytest.raises(ValueError, match="at most 4096 bytes"):
        await store.put_repository(repository("library", secret="s" * 4097))
    assert await store.get_repository("library") is None
