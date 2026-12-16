# Architecture

## Purpose

gitairlock lets a sandboxed agent use the plain Git CLI against a private
repository without holding the repository's credential. The sandbox gets a
temporary token that only the proxy accepts. The proxy checks the token, swaps
in the real upstream credential and forwards the request.

It forwards Git Smart HTTP only, for one company: there are no tenants,
sandbox ids or task ids in the model.

## Overview

```
 sandbox                        gitairlock                         upstream Git host
 git CLI  -- token (Basic) -->  Git port 8080       -- secret -->  GitHub, Bitbucket,
                                  |                                GitLab, Gitea
                                  |  reads
                                  v
 control  -- management  ---->  management port 8081 --> Store
 plane       token (Bearer)                              (in memory, or DynamoDB)
```

Two ASGI apps run in one process on two ports, so that sandboxes can be given
network access to the Git port only. Both apps share one `Services` object:
the launch settings and the store.

## Modules

| Module | Role |
|---|---|
| `config.py` | Launch settings from the environment and an optional YAML file |
| `models.py` | `Repository`, `Token` and the request bodies, with their validation |
| `stores.py` | The `Store` interface and `InMemoryStore` |
| `dynamodb.py` | `DynamoDBStore` and `KMSEncryption` (the `dynamodb` extra) |
| `proxy.py` | The Git app: authenticate, authorize, swap the credential, forward |
| `management.py` | The management API under `/api/v1` |
| `server.py` | `serve(services)`: runs both apps |
| `cli.py` | `gitairlock serve`, and `repository` and `token` commands that call the API |

## Data model

A **repository** is registered under a name chosen by the client. It holds the
full upstream URL, how the secret is sent upstream (`bearer`, or `basic` with a
username), the secret, and a set of permissions (`read`, `write`). It is served
at `/<name>.git`. The name cannot be changed.

A **token** belongs to one repository. It has a required expiry and, optionally,
its own set of permissions. A token without one follows the repository. Only
the SHA-256 hash of a token's value is stored; the value is returned once, when
the token is created.

The repository's permissions are a ceiling. They are checked on every Git
request, so narrowing a repository narrows all its tokens at once, including
tokens created with more.

## A Git request

`read` covers `git-upload-pack` (clone, fetch) and `write` covers
`git-receive-pack` (push). For each request the Git app, in this order:

1. Takes the token from the HTTP Basic password. Any username is accepted.
2. Looks the token up by its hash and loads its repository. A store failure
   gives 503. An unknown, revoked or expired token gives 401.
3. Maps the path onto one of the four Smart HTTP endpoints, or gives 404.
4. Gives 403 if the token's repository is gone or is not the one in the path,
   or if the operation is not permitted.
5. Builds the upstream request: an allowlist of the client's headers plus the
   repository's `Authorization`. The client's own `Authorization`, cookies and
   forwarding headers are dropped.
6. Streams the request and the response. Only an allowlist of response headers
   comes back.

The upstream client stores no cookies, follows no redirects and ignores proxy
settings from the environment. An upstream 401 becomes 502, because it is the
proxy's credential that was refused, not the sandbox's. Other upstream errors
pass through.

A sandbox can keep using the upstream URL through a Git `url.<proxy>.insteadOf`
rule. The proxy does not intercept TLS.

## Management API

Every `/api/v1` route needs the management token as a bearer token. The API
never returns an upstream secret. Request bodies reject unknown fields, so a
mistyped `permissions` cannot create a token that follows the repository.
Validation errors name the field without echoing the request, which may hold a
secret.

The two list routes page by key: `limit` and `after`, with `next` in the
response. A store is asked for one item more than the page, which tells
whether another page follows.

Deleting a repository removes the repository first, then its tokens: without
the repository none of them is accepted. Creating a repository first removes
any tokens left under that name, so an earlier repository's tokens stay dead.

An expired token cannot be changed (409). A store may drop expired tokens at
any time, so whether one could be revived must not depend on when that happens.

## Configuration

Configuration only says how the process is launched: hosts, ports, timeouts.
Repositories, secrets and tokens exist only at runtime, through the API.

Settings come from `GITAIRLOCK_` environment variables and an optional YAML
file. The management token is accepted from the environment only and must not
be empty. The proxy refuses to start if the file holds the management token or
a key it does not know, and names the key without printing its value.

Which store is used is not a setting. It is passed to `Services` from Python.
`gitairlock serve` always uses the in-memory store.

## Storage

`Store` is one `typing.Protocol` for both repositories and tokens. For each it
has a put (insert or replace), a get, a page and a delete; tokens also have a
lookup by hash and a delete of all tokens of a repository.

**`InMemoryStore`** (default). Lost on restart, not shared between replicas.

**`DynamoDBStore`** (`dynamodb.py`). Takes an aiobotocore client and a table
name from the caller:

| | Key | Holds |
|---|---|---|
| Table | `pk = repositories`, `sk = <name>` | A repository |
| Table | `pk = token#<id>`, `sk = token` | A token, with `ttl` for DynamoDB's time to live |
| Index `token_hash` | `token_hash` | Tokens, for the lookup on each Git request |
| Index `repository` | `repository`, `id` | Tokens, for listing and deleting by repository |

Reads by repository name and token id go to the table and are strongly
consistent. The two indexes are maintained by DynamoDB and follow the table,
usually within a second.

Upstream secrets are written as given, or encrypted first when the store has
a `KMSEncryption`. That makes one KMS call per secret, with the
repository's name as encryption context, and keeps decrypted secrets in memory
keyed by ciphertext, so a changed secret is decrypted again and an unchanged
one is not.

## Decisions

Product decisions:

- **No providers.** A repository carries its full upstream URL and its own
  secret. There is no shared provider entry with a base URL.
- **Launch-only configuration.** No proxy logic and no secret in the config
  file; both are managed through the API.
- **Name-based addresses.** A repository is served at `/<name>.git` under a
  client-chosen name, not at a path mirroring the upstream host.
- **Same upstream URL in the sandbox through `insteadOf`.** TLS interception
  is out of scope.
- **Single company.** No tenant, sandbox or task ids. Audit logging was
  removed for now.
- **Storage is a Python abstraction.** In memory by default, replaceable by
  passing a store in. The project is a package, so no setting selects a store.
- **One store for repositories and tokens**, not one interface each. There is
  one object to build and pass. Keeping the two in different backends needs a
  class that combines them.
- **List endpoints are paginated.**

DynamoDB store:

- **aiobotocore** as the client, so DynamoDB calls do not block the event
  loop. It pins botocore to a narrow range, which is why it is an extra.
- **One item per token, with two indexes maintained by DynamoDB**, chosen over
  writing the token under three keys in a transaction. The cost is the index
  delay described under Known limitations.
- **Both ways to protect secrets**: table encryption alone, or field
  encryption with KMS on top. KMS is called once per secret rather than using
  envelope encryption, which avoids a cryptography dependency and limits a
  secret to 4096 bytes.
- **The caller owns the AWS clients.** The store does not create them, so
  region, credentials and endpoints are configured in one place.

Security choices in the code:

- Tokens are high-entropy random strings, so a plain SHA-256 is enough.
- The upstream client stores no cookies: one client serves every repository,
  and a cookie from one upstream response would travel with another
  repository's credential.
- Secrets that cannot form a valid header (control characters, surrounding
  whitespace, non-ASCII bearer values) are refused when a repository is
  registered, not on each clone.
- The page cursor `after` is limited to 255 characters, longer than any name
  or id and within a store's key limits.

## Known limitations

- **A store only offers insert-or-replace.** A store that waits between reading
  and writing can let two concurrent management calls overwrite each other,
  for example a change re-inserting a token that was revoked in between.
- **DynamoDB index delay.** For up to about a second a revoked or changed
  token keeps its old effect on Git requests, and a new token is not yet
  accepted or listed. A token created in the moment before its repository is
  deleted can be missed by the cleanup; it is removed when a repository of
  that name is next created, unless that also happens within the same moment,
  in which case it would work against the new repository.
- **Tokens are listed in order of id**, which is random, not by creation time.
- **No maximum token lifetime** is enforced.
- **No ref-level rules**, Git LFS, SSH transport, rate limiting or audit log.

## Testing

- Acceptance tests drive the real Git CLI through the proxy against a private
  upstream: `git http-backend`, and Gitea in Docker when Docker is running.
- Forwarding tests check what crosses the proxy against an upstream that
  records it.
- Store tests run one contract against the in-memory store and the DynamoDB
  store, with and without KMS, on moto. `GITAIRLOCK_TEST_DYNAMODB_URL` points
  them at another endpoint, such as DynamoDB Local.
