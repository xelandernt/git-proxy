# gitairlock

A Git credential proxy. Sandboxed AI agents use the plain Git CLI against the
proxy with a temporary token; the proxy checks the token, swaps in the real
upstream credential and forwards the request. The upstream credential never
enters the sandbox.

It forwards Git Smart HTTP only (`clone`, `fetch`, `pull`, `push`, `ls-remote`,
shallow clones), so it works with any host that speaks it: Bitbucket Data
Center, GitHub, GitLab, Gitea.

## How it works

1. The control plane registers a repository through the management API: a
   name, the upstream URL, the upstream secret and the permissions (`read`,
   `write`) the proxy may ever grant on it.
2. It creates a token for that repository, with an expiry and optionally a
   subset of the repository's permissions. The token only works against the
   proxy.
3. The sandbox uses the token as the HTTP Basic password (any username). A
   repository named `backend` is served at `/backend.git`:

   ```bash
   git clone https://sandbox:<token>@gitairlock.internal/backend.git
   ```

4. For every request the proxy authenticates the token, checks the repository
   and operation, replaces the `Authorization` header with the upstream
   credential and streams the request and response through.
5. The control plane revokes the token, or it expires.

Git traffic and the management API are served on separate ports (8080 and
8081) so that sandboxes can be given network access to the first only.

### Keeping the upstream URL in the sandbox

A sandbox can go on using the upstream URL everywhere, in remotes, scripts and
submodules, with one Git rule per repository that redirects it to the proxy:

```bash
git config --global \
  url."https://sandbox:<token>@gitairlock.internal/backend.git".insteadOf \
  "https://github.com/acme/backend.git"

git clone https://github.com/acme/backend.git    # goes through the proxy
```

## Prerequisites

- Python 3.13+, [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/)
- Docker, for the acceptance tests against Gitea and for building the image

## Run

```bash
uv sync
export GITAIRLOCK_MANAGEMENT_TOKEN=<long random string>
uv run gitairlock serve
```

Or as a container:

```bash
docker build -t gitairlock .
docker run -p 8080:8080 -p 8081:8081 -e GITAIRLOCK_MANAGEMENT_TOKEN gitairlock
```

The proxy starts with no repositories. Put TLS termination in front of both ports.

## Configuration

Configuration only says how the proxy is launched. Repositories, upstream
secrets and tokens are managed at runtime through the management API and
cannot be put in the config file.

Settings are read with pydantic-settings from environment variables (prefix
`GITAIRLOCK_`) and an optional YAML file. Environment variables win.

| Setting | Default | Purpose |
|---|---|---|
| `GITAIRLOCK_MANAGEMENT_TOKEN` | required | Bearer token for the management API. Environment only, not empty |
| `GITAIRLOCK_CONFIG_FILE` | `config.yaml` | Path of the YAML file. The file may be absent |
| `GITAIRLOCK_GIT_HOST` / `GITAIRLOCK_GIT_PORT` | `0.0.0.0` / `8080` | Git traffic listener |
| `GITAIRLOCK_MANAGEMENT_HOST` / `GITAIRLOCK_MANAGEMENT_PORT` | `0.0.0.0` / `8081` | Management listener |
| `GITAIRLOCK_UPSTREAM_CONNECT_TIMEOUT_SECONDS` | `10` | Upstream connect timeout |
| `GITAIRLOCK_UPSTREAM_IDLE_TIMEOUT_SECONDS` | `300` | Longest silence allowed on an upstream connection |
| `GITAIRLOCK_ALLOW_INSECURE_UPSTREAM` | `false` | Allow repositories with an `http://` upstream. Local testing only |

Every setting except the management token can also go in the YAML file under
its lowercase name without the prefix; see `config.example.yaml`. The proxy
refuses to start if the file holds the management token or any key it does not
know.

## Management API

All `/api/v1` calls need `Authorization: Bearer $GITAIRLOCK_MANAGEMENT_TOKEN`.
Interactive docs are at `/docs` on the management port.

| Method | Endpoint | Purpose |
|---|---|---|
| `POST` | `/api/v1/repositories` | Register a repository |
| `GET` | `/api/v1/repositories` | List repositories |
| `GET` | `/api/v1/repositories/{name}` | Show a repository |
| `PATCH` | `/api/v1/repositories/{name}` | Change any field but the name |
| `DELETE` | `/api/v1/repositories/{name}` | Delete a repository and revoke its tokens |
| `POST` | `/api/v1/repositories/{name}/tokens` | Create a token; the response holds its value, once |
| `GET` | `/api/v1/repositories/{name}/tokens` | List a repository's tokens |
| `GET` | `/api/v1/repositories/{name}/tokens/{id}` | Show a token |
| `PATCH` | `/api/v1/repositories/{name}/tokens/{id}` | Change `expires_at` and/or `permissions` |
| `DELETE` | `/api/v1/repositories/{name}/tokens/{id}` | Revoke a token |
| `GET` | `/health`, `/ready` | Liveness and readiness (also on the Git port) |

No response ever contains an upstream secret, and a token's value is returned
only when it is created.

The two list calls return pages, repositories in order of name and tokens in
order of id:

```json
{"items": [...], "next": "backend"}
```

`limit` sets the page size (default 100, at most 1000). To get the next page,
pass the response's `next` as `after`; `next` is `null` on the last page.

### Repositories

```json
{
  "name": "backend",
  "upstream_url": "https://github.com/acme/backend.git",
  "authentication": "basic",
  "username": "x-access-token",
  "secret": "<upstream token or password>",
  "permissions": ["read", "write"]
}
```

- `name` is one path segment of letters, digits, `.`, `_` and `-`. It is the
  repository's address at the proxy (`/<name>.git`) and cannot be changed.
- `upstream_url` is the repository's own clone URL. It must use `https` and
  hold no credentials.
- `authentication` is how the secret is sent upstream: `bearer`, or `basic`
  together with a `username`.
- `secret` must not hold control characters or surrounding whitespace, such as
  a trailing newline read from a file. A bearer secret must be ASCII.
- `permissions` is the most any token of this repository can do: `read` allows
  fetching, `write` allows pushing.

The same upstream repository can be registered under several names, for
example with different secrets.

### Tokens

```json
{
  "expires_at": "2027-01-15T12:00:00Z",
  "permissions": ["read"]
}
```

`expires_at` is required. `permissions` must be a subset of the repository's;
leave it out, or set it to `null`, and the token follows the repository and
can do whatever the repository allows.

The repository's permissions are applied on every request. Narrowing them
narrows all existing tokens immediately, including tokens that were created
with more.

An expired token cannot be changed or brought back (409); create a new one.

Unknown fields are rejected with 422 on every call, so a mistyped
`permissions` cannot silently create an unrestricted token.

### CLI

The same calls are available from the CLI, which reads the management token
from `GITAIRLOCK_MANAGEMENT_TOKEN` and the address from `--url` or
`GITAIRLOCK_MANAGEMENT_URL` (default `http://localhost:8081`):

```bash
gitairlock repository create repository.json    # or "-" to read JSON from stdin
gitairlock repository list                      # --limit N --after <next> to page
gitairlock repository get backend
gitairlock repository update backend changes.json
gitairlock repository delete backend

gitairlock token create backend token.json
gitairlock token list backend
gitairlock token get backend <id>
gitairlock token update backend <id> changes.json
gitairlock token revoke backend <id>
```

Each prints the API's JSON response; `token create` is the only one that shows
a token's value. Repository definitions are read from a file or stdin so that
the upstream secret stays out of the command line.

## Responses a Git client can see

| Status | Meaning |
|---|---|
| 401 | No token, unknown or revoked token, or expired token |
| 403 | The token belongs to another repository, or the operation is not permitted |
| 404 | Not one of the four Smart HTTP endpoints |
| 502 / 504 | Upstream rejected the proxy's credential (its 401), is unreachable, redirected, or timed out |
| 503 | The token or repository store failed |

Any other upstream error status is passed through unchanged, so a 403 or 404
can also come from the upstream itself, for example when the stored credential
lacks access to the repository.

## Use as a package

Repositories and tokens are kept behind one small interface, `Store`, a
`typing.Protocol` in `gitairlock.stores`. It stores repositories, including
their upstream secrets, and tokens, by id and by the hash of their value. Both
are listed in pages, so a store never has to load everything at once.

The default, `InMemoryStore`, loses its contents on restart and does not share
them between replicas. `gitairlock serve` always uses it. To keep state
somewhere else, pass another store in from Python: the DynamoDB one below, or
your own implementation of the interface.

```python
import asyncio

from gitairlock.config import Settings
from gitairlock.proxy import Services
from gitairlock.server import serve

asyncio.run(serve(Services(Settings(), MyStore())))
```

A store that persists repositories holds upstream secrets and is responsible
for protecting them at rest. `gitairlock.proxy.create_git_app` and
`gitairlock.management.create_management_app` return the two ASGI apps if you
want to serve them yourself.

### DynamoDB

`gitairlock.dynamodb.DynamoDBStore` keeps repositories and tokens in one
DynamoDB table.
Install the `dynamodb` extra, which adds
[aiobotocore](https://aiobotocore.aio-libs.org/):

```bash
uv add "gitairlock[dynamodb]"    # or: pip install "gitairlock[dynamodb]"
```

```python
import asyncio

from aiobotocore.session import get_session

from gitairlock.config import Settings
from gitairlock.dynamodb import DynamoDBStore
from gitairlock.proxy import Services
from gitairlock.server import serve

TABLE = "gitairlock"


async def main() -> None:
    # Region and credentials are found as by any AWS SDK.
    async with get_session().create_client("dynamodb") as client:
        await serve(Services(Settings(), DynamoDBStore(client, TABLE)))


asyncio.run(main())
```

`await gitairlock.dynamodb.create_table(client, TABLE)` creates the table,
billed per request. To create it yourself, it needs:

| | Keys (all strings) | Used for |
|---|---|---|
| Table | `pk` (partition), `sk` (sort) | Repositories by name, tokens by id |
| Index `token_hash` | `token_hash` (partition) | The token lookup on each Git request |
| Index `repository` | `repository` (partition), `id` (sort) | A repository's tokens |

Both indexes project all attributes. Turn on time to live for the attribute
`ttl`, and DynamoDB removes expired tokens at no charge.

- **Permissions.** The proxy needs `dynamodb:GetItem`, `PutItem`, `DeleteItem`
  and `Query` on the table and its indexes (`table/gitairlock` and
  `table/gitairlock/index/*`).
- **Cost.** A Git request costs two reads: the token and its repository.
- **Consistency.** Reads by repository name and by token id are strongly
  consistent, and replicas can share the table. DynamoDB updates the two
  indexes after the table, usually within a second. For that moment a revoked
  or changed token still has its old effect on Git requests, and a new token is
  not yet accepted or listed.
- **Deleting a repository** removes the tokens its index lists. A token created
  in the moment before can be missed. It stays unusable, and is removed when a
  repository of that name is next created, unless that also happens within the
  same moment.

#### Upstream secrets

By default a secret is written to the table as it is given. Encrypt the table
at rest with a KMS key you manage and keep read access to it narrow.

To also encrypt each secret before it is written, give the store a
`KMSEncryption` with a KMS client and a symmetric key:

```python
from gitairlock.dynamodb import KMSEncryption

async with (
    get_session().create_client("dynamodb") as client,
    get_session().create_client("kms") as kms,
):
    store = DynamoDBStore(client, TABLE, encryption=KMSEncryption(kms, "alias/gitairlock"))
    await serve(Services(Settings(), store))
```

- The proxy then also needs `kms:Encrypt` and `kms:Decrypt` on the key.
- A secret is bound to its repository's name, so it cannot be decrypted from
  another repository's row.
- Decrypted secrets are kept in memory. KMS is called when a process first
  reads a secret or the secret has changed, not on every Git request.
- A secret can be at most 4096 bytes.
- Turned on for a table already in use, secrets stored before are still read
  and are encrypted when next written. A store without `KMSEncryption` refuses
  to read an encrypted secret.

## Develop

Common tasks are in the `justfile` (run `just` to list them):

```bash
just install    # uv sync
just check      # ruff, pyrefly and the tests that need no Docker
just test       # tests without Docker;  just test-all  includes Gitea
just lint       # ruff check;            just format     rewrites files
just typecheck  # pyrefly
just hooks      # install the prek git hooks
```

The [prek](https://prek.j178.dev/) hooks in `.pre-commit-config.yaml` run ruff
and pyrefly on commit and the Docker-free tests on push.

The acceptance tests drive the real Git CLI through the proxy against a private
upstream. Each runs twice: against `git http-backend` (needs only Git) and
against Gitea in Docker (skipped when Docker is not running).

The store tests run against the in-memory store and against the DynamoDB
store on [moto](https://docs.getmoto.org/), which also stands in for KMS.
moto does not enforce every limit of DynamoDB, so run them against DynamoDB
Local too when changing that store:

```bash
docker run --rm -d -p 8000:8000 amazon/dynamodb-local
GITAIRLOCK_TEST_DYNAMODB_URL=http://localhost:8000 just test tests/test_stores.py
```

If `git` on your `PATH` is a wrapper, point the tests at the real binary with
`GITAIRLOCK_TEST_GIT=/usr/bin/git`.

## Not included

Stores other than in-memory and DynamoDB, audit logging, tokens that span
several repositories, ref-level rules (branch, tag, force-push, delete), Git
LFS, SSH transport, rate limiting and OpenTelemetry.
