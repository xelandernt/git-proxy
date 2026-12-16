"""Repositories and tokens kept in DynamoDB. Install the ``dynamodb`` extra.

``DynamoDBStore`` takes an aiobotocore DynamoDB client that you create and
close, and the name of a table. ``create_table`` makes a suitable one.

Layout::

    pk              sk        holds
    repositories    <name>    a repository
    token#<id>      token     a token

    index           key               used for
    token_hash      token_hash        the token lookup on each Git request
    repository      repository, id    listing and deleting a repository's tokens

A token also carries ``ttl``, its expiry in epoch seconds, which DynamoDB's
time to live uses to delete expired tokens.

Reads by repository name and by token id go to the table and are strongly
consistent. DynamoDB updates the two indexes after the table, usually within a
second. For that moment a revoked or changed token still has its old effect on
Git requests, and a new token is not yet accepted or listed.

Upstream secrets are written as they are, unless the store is given a
``KMSEncryption``. Either way, encrypt the table at rest and restrict who may
read it.
"""

import asyncio
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, TypeAlias

from .models import Repository, Token

if TYPE_CHECKING:
    from types_aiobotocore_dynamodb import DynamoDBClient
    from types_aiobotocore_dynamodb.type_defs import AttributeValueTypeDef, QueryInputTypeDef
    from types_aiobotocore_kms import KMSClient

Item: TypeAlias = "dict[str, AttributeValueTypeDef]"

REPOSITORIES = "repositories"
HASH_INDEX = "token_hash"
REPOSITORY_INDEX = "repository"
TTL_ATTRIBUTE = "ttl"
CIPHERTEXT = "secret_encrypted"
# DynamoDB refuses a sort key over 1024 bytes. Names and ids are far shorter,
# so a longer value is the key of nothing.
MAX_KEY_BYTES = 1024
# Tokens of a deleted repository are removed this many at a time.
DELETE_BATCH = 25
# The most KMS encrypts in one call.
MAX_SECRET_BYTES = 4096


async def create_table(client: "DynamoDBClient", table: str) -> None:
    """Create the table the store uses, billed per request, and wait until it is ready."""
    await client.create_table(
        TableName=table,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": name, "AttributeType": "S"}
            for name in ("pk", "sk", "token_hash", "repository", "id")
        ],
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": HASH_INDEX,
                "KeySchema": [{"AttributeName": "token_hash", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": REPOSITORY_INDEX,
                "KeySchema": [
                    {"AttributeName": "repository", "KeyType": "HASH"},
                    {"AttributeName": "id", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
    )
    await client.get_waiter("table_exists").wait(TableName=table)
    await client.update_time_to_live(
        TableName=table,
        TimeToLiveSpecification={"Enabled": True, "AttributeName": TTL_ATTRIBUTE},
    )


class KMSEncryption:
    """Encrypts upstream secrets with a KMS key before they are stored.

    Takes an aiobotocore KMS client that you create and close, and the id, ARN
    or alias of a symmetric key. A secret is bound to its repository's name, so
    it cannot be decrypted from another repository's row. Decrypted secrets are
    kept in memory, so a Git request calls KMS only when a secret is first read
    or has changed. A secret can be at most 4096 bytes.
    """

    def __init__(self, client: "KMSClient", key_id: str) -> None:
        self._client = client
        self._key_id = key_id
        # Repository name -> (ciphertext, the secret it decrypts to).
        self._decrypted: dict[str, tuple[bytes, str]] = {}

    async def encrypt(self, repository: str, secret: str) -> bytes:
        plaintext = secret.encode()
        if len(plaintext) > MAX_SECRET_BYTES:
            raise ValueError(f"a secret encrypted with KMS can be at most {MAX_SECRET_BYTES} bytes")
        response = await self._client.encrypt(
            KeyId=self._key_id,
            Plaintext=plaintext,
            EncryptionContext={"repository": repository},
        )
        ciphertext = response["CiphertextBlob"]
        self._decrypted[repository] = (ciphertext, secret)
        return ciphertext

    async def decrypt(self, repository: str, ciphertext: bytes) -> str:
        known = self._decrypted.get(repository)
        if known and known[0] == ciphertext:
            return known[1]
        response = await self._client.decrypt(
            KeyId=self._key_id,
            CiphertextBlob=ciphertext,
            EncryptionContext={"repository": repository},
        )
        secret = response["Plaintext"].decode()
        self._decrypted[repository] = (ciphertext, secret)
        return secret

    def forget(self, repository: str) -> None:
        self._decrypted.pop(repository, None)


def _key(pk: str, sk: str) -> Item:
    return {"pk": {"S": pk}, "sk": {"S": sk}}


def _fits(value: str) -> bool:
    return len(value.encode()) <= MAX_KEY_BYTES


def _encode(fields: Mapping[str, object]) -> Item:
    """Strings and lists of strings as DynamoDB attributes. None is left out."""
    item: Item = {}
    for name, value in fields.items():
        if isinstance(value, str):
            item[name] = {"S": value}
        elif isinstance(value, list):
            item[name] = {"L": [{"S": v} for v in value]}
        elif value is not None:
            raise TypeError(f"cannot store {name}: {type(value).__name__}")
    return item


def _decode(item: Item) -> dict[str, str | list[str]]:
    """The string and list attributes of an item, without its keys."""
    fields: dict[str, str | list[str]] = {}
    for name, value in item.items():
        if name in ("pk", "sk"):
            continue
        if "S" in value:
            fields[name] = value["S"]
        elif "L" in value:
            fields[name] = [v["S"] for v in value["L"]]
    return fields


def _matching(
    table: str, attribute: str, value: str, *, sort: str = "", after: str | None = None
) -> "QueryInputTypeDef":
    """A query for the items with one partition key value, after a sort key if given."""
    request: QueryInputTypeDef = {
        "TableName": table,
        "KeyConditionExpression": "#partition = :value",
        "ExpressionAttributeNames": {"#partition": attribute},
        "ExpressionAttributeValues": {":value": {"S": value}},
    }
    if after:
        request["KeyConditionExpression"] = "#partition = :value AND #sort > :after"
        request["ExpressionAttributeNames"] = {"#partition": attribute, "#sort": sort}
        request["ExpressionAttributeValues"] = {":value": {"S": value}, ":after": {"S": after}}
    return request


async def _query(client: "DynamoDBClient", request: "QueryInputTypeDef", limit: int) -> list[Item]:
    """Up to ``limit`` items in order of sort key."""
    request["Limit"] = limit
    items: list[Item] = []
    # One call returns at most 1 MB, which can be fewer items than asked for.
    while True:
        response = await client.query(**request)
        items += response["Items"]
        if len(items) >= limit or "LastEvaluatedKey" not in response:
            return items
        request["ExclusiveStartKey"] = response["LastEvaluatedKey"]
        request["Limit"] = limit - len(items)


def _token_key(token_id: str) -> Item:
    return _key(f"token#{token_id}", "token")


def _token(item: Item) -> Token:
    return Token.model_validate(_decode(item))


class DynamoDBStore:
    def __init__(
        self, client: "DynamoDBClient", table: str, *, encryption: KMSEncryption | None = None
    ) -> None:
        self._client = client
        self._table = table
        self._encryption = encryption

    async def put_repository(self, repository: Repository) -> None:
        item = _key(REPOSITORIES, repository.name)
        item |= _encode(repository.model_dump(mode="json", exclude={"secret"}))
        secret = repository.secret.get_secret_value()
        if self._encryption:
            ciphertext = await self._encryption.encrypt(repository.name, secret)
            item[CIPHERTEXT] = {"B": ciphertext}
        else:
            item["secret"] = {"S": secret}
        await self._client.put_item(TableName=self._table, Item=item)

    async def get_repository(self, name: str) -> Repository | None:
        if not _fits(name):
            return None
        response = await self._client.get_item(
            TableName=self._table, Key=_key(REPOSITORIES, name), ConsistentRead=True
        )
        item = response.get("Item")
        return await self._repository(item) if item else None

    async def page_repositories(self, *, after: str | None, limit: int) -> list[Repository]:
        request = _matching(self._table, "pk", REPOSITORIES, sort="sk", after=after)
        request["ConsistentRead"] = True
        items = await _query(self._client, request, limit)
        return list(await asyncio.gather(*(self._repository(item) for item in items)))

    async def delete_repository(self, name: str) -> bool:
        if not _fits(name):
            return False
        response = await self._client.delete_item(
            TableName=self._table, Key=_key(REPOSITORIES, name), ReturnValues="ALL_OLD"
        )
        if self._encryption:
            self._encryption.forget(name)
        return "Attributes" in response

    async def put_token(self, token: Token) -> None:
        item = _token_key(token.id) | _encode(token.model_dump(mode="json"))
        # Rounded up, so that DynamoDB never removes a token before it expires.
        item[TTL_ATTRIBUTE] = {"N": str(math.ceil(token.expires_at.timestamp()))}
        await self._client.put_item(TableName=self._table, Item=item)

    async def get_token(self, token_id: str) -> Token | None:
        if not _fits(token_id):
            return None
        response = await self._client.get_item(
            TableName=self._table, Key=_token_key(token_id), ConsistentRead=True
        )
        item = response.get("Item")
        return _token(item) if item else None

    async def get_token_by_hash(self, token_hash: str) -> Token | None:
        request = _matching(self._table, "token_hash", token_hash)
        request["IndexName"] = HASH_INDEX
        items = await _query(self._client, request, 1)
        return _token(items[0]) if items else None

    async def page_tokens(self, repository: str, *, after: str | None, limit: int) -> list[Token]:
        if not _fits(repository):
            return []
        request = _matching(self._table, "repository", repository, sort="id", after=after)
        request["IndexName"] = REPOSITORY_INDEX
        return [_token(item) for item in await _query(self._client, request, limit)]

    async def delete_token(self, token_id: str) -> bool:
        if not _fits(token_id):
            return False
        response = await self._client.delete_item(
            TableName=self._table, Key=_token_key(token_id), ReturnValues="ALL_OLD"
        )
        return "Attributes" in response

    async def delete_tokens_of(self, repository: str) -> None:
        # Walks the index once instead of asking again from the start: the index
        # goes on listing a token for a moment after it is deleted.
        after = None
        while tokens := await self.page_tokens(repository, after=after, limit=DELETE_BATCH):
            await asyncio.gather(*(self.delete_token(token.id) for token in tokens))
            after = tokens[-1].id

    async def _repository(self, item: Item) -> Repository:
        fields = _decode(item)
        if CIPHERTEXT in item:
            name = item["sk"]["S"]
            if self._encryption is None:
                raise RuntimeError(
                    f"the secret of repository {name} is encrypted: give the store a KMSEncryption"
                )
            fields["secret"] = await self._encryption.decrypt(name, item[CIPHERTEXT]["B"])
        return Repository.model_validate(fields)
