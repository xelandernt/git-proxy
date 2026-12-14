# git-proxy

A Git credential proxy. Sandboxed AI agents use the plain Git CLI against the
proxy with a temporary token; the proxy checks the token against an access
policy, swaps in the real upstream credential and forwards the request. The
upstream credential never enters the sandbox.

It forwards Git Smart HTTP only (`clone`, `fetch`, `pull`, `push`, `ls-remote`,
shallow clones), so it works with any host that speaks it: Bitbucket Data
Center, GitHub, GitLab, Gitea.

## How it works

1. The control plane creates a session through the management API, giving the
   repositories and permissions the sandbox may use. It gets back a token.
2. The sandbox uses the token as the HTTP Basic password (any username):

   ```bash
   git clone https://sandbox:<token>@git-proxy.internal/bitbucket-internal/PROJECT/backend.git
   ```

3. For every request the proxy authenticates the token, checks the repository
   and operation against the policy, reads the upstream credential from AWS
   Secrets Manager, replaces the `Authorization` header and streams the request
   and response through.
4. The control plane revokes the session, or it expires.

Git traffic and the management API are served on separate ports (8080 and
8081) so that sandboxes can be given network access to the first only.

## Prerequisites

- Python 3.13+, [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/)
- AWS credentials that allow `secretsmanager:GetSecretValue` on the referenced secrets
- Docker, for the acceptance tests and for building the image

## Run

```bash
uv sync
cp config.example.yaml config.yaml          # edit the provider list
export GIT_PROXY_MANAGEMENT_TOKEN=<long random string>
uv run git-proxy serve
```

Or as a container:

```bash
docker build -t git-proxy .
docker run -p 8080:8080 -p 8081:8081 \
  -v ./config.yaml:/app/config.yaml:ro \
  -e GIT_PROXY_MANAGEMENT_TOKEN -e AWS_REGION \
  git-proxy
```

Put TLS termination in front of both ports.

## Configuration

Read with pydantic-settings from environment variables (prefix `GIT_PROXY_`)
and a YAML file. Environment variables win.

| Setting | Default | Purpose |
|---|---|---|
| `GIT_PROXY_CONFIG_FILE` | `config.yaml` | Path of the YAML file |
| `providers` | none | Upstream hosts, see `config.example.yaml` |
| `GIT_PROXY_MANAGEMENT_TOKEN` | required | Bearer token for the management API |
| `GIT_PROXY_GIT_HOST` / `GIT_PROXY_GIT_PORT` | `0.0.0.0` / `8080` | Git traffic listener |
| `GIT_PROXY_MANAGEMENT_HOST` / `GIT_PROXY_MANAGEMENT_PORT` | `0.0.0.0` / `8081` | Management listener |
| `GIT_PROXY_AWS_REGION` | AWS default chain | Region of Secrets Manager |
| `GIT_PROXY_CREDENTIAL_CACHE_SECONDS` | `60` | How long a fetched upstream credential is reused |
| `GIT_PROXY_UPSTREAM_CONNECT_TIMEOUT_SECONDS` | `10` | Upstream connect timeout |
| `GIT_PROXY_UPSTREAM_IDLE_TIMEOUT_SECONDS` | `300` | Longest silence allowed on an upstream connection |
| `GIT_PROXY_AUDIT_EVENTS_PER_SESSION` | `1000` | Audit events kept in memory per session |
| `GIT_PROXY_ALLOW_INSECURE_UPSTREAM` | `false` | Allow `http://` upstreams. Local testing only |

Any setting can also go in the YAML file under its lowercase name without the prefix.

### Upstream credentials

A policy's `credential_ref` is the name or ARN of a Secrets Manager secret. Its
value is one of:

```json
{"token": "..."}
{"username": "...", "password": "..."}
```

or a plain string holding a token. With `authentication: basic` and a
token-only secret, the provider's `username` is used.

## Management API

All `/api/v1` calls need `Authorization: Bearer $GIT_PROXY_MANAGEMENT_TOKEN`.
Interactive docs are at `/docs` on the management port.

| Method | Endpoint | Purpose |
|---|---|---|
| `POST` | `/api/v1/sessions` | Create a session; the response holds the token, once |
| `GET` | `/api/v1/sessions/{id}` | Session metadata |
| `PATCH` | `/api/v1/sessions/{id}` | Replace `repositories` and/or `expires_at` |
| `DELETE` | `/api/v1/sessions/{id}` | Revoke |
| `GET` | `/api/v1/sessions/{id}/audit` | Recent audit events |
| `GET` | `/health`, `/ready` | Liveness and readiness (also on the Git port) |

The same calls are available from the CLI, which reads the token from
`GIT_PROXY_MANAGEMENT_TOKEN` and the address from `--url` or
`GIT_PROXY_MANAGEMENT_URL` (default `http://localhost:8081`):

```bash
git-proxy session create policy.json     # or "-" to read the policy from stdin
git-proxy session get <id>
git-proxy session update <id> changes.json
git-proxy session audit <id>
git-proxy session revoke <id>
```

Each prints the API's JSON response; `create` is the only one that shows the
token. A policy looks like this:

```json
{
  "sandbox_id": "sandbox-123",
  "tenant_id": "tenant-456",
  "task_id": "TCK-123",
  "expires_at": "2027-01-15T12:00:00Z",
  "repositories": [{
    "provider": "bitbucket-internal",
    "repository": "PROJECT/backend",
    "permissions": ["read", "write"],
    "credential_ref": "secrets/bitbucket/backend"
  }]
}
```

Access is per repository: `read` allows fetching, `write` allows pushing. A
policy that sets `allowed_push_refs`, `allow_force_push: false` or
`allow_delete: false` is rejected with 422, because the proxy does not inspect
pushes. Enforce branch rules on the Git host.

## Responses a Git client can see

| Status | Meaning |
|---|---|
| 401 | No token, unknown or revoked token, or expired session |
| 403 | Repository or operation not in the policy |
| 404 | Not one of the four Smart HTTP endpoints |
| 502 / 504 | Upstream credential unavailable, upstream unreachable, redirect, or timeout |

## Audit

Every Git request, allowed or denied, is written as one JSON line by the
`git_proxy.audit` logger. That log is the durable record. The audit endpoint
serves a bounded in-memory copy.

## Extending

Three small interfaces, each a `typing.Protocol`:

- `git_proxy.sessions.SessionStore`: where sessions live. Shipped: in memory,
  so sessions are lost on restart and not shared between replicas.
- `git_proxy.credentials.CredentialStore`: where upstream credentials come
  from. Shipped: AWS Secrets Manager.
- `git_proxy.audit.AuditSink`: where audit events go. Shipped: log lines plus
  an in-memory buffer.

Pass your own implementations in `git_proxy.proxy.Services`; see
`git_proxy/server.py` for the wiring.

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

If `git` on your `PATH` is a wrapper, point the tests at the real binary with
`GIT_PROXY_TEST_GIT=/usr/bin/git`.

## Not included

Ref-level rules (branch, tag, force-push, delete), Git LFS, SSH transport,
rate limiting, OpenTelemetry, and recording Git-level push outcomes separately
from the HTTP status.
