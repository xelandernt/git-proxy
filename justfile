# List the available recipes.
[default, private]
_:
    @just --list --list-submodules

# Install the project and its dev tools.
install:
    uv sync
    @just hooks

# Install the git hooks (ruff and pyrefly on commit, tests on push).
hooks:
    uv run prek install --hook-type pre-commit --hook-type pre-push

# Run the proxy. Needs GITAIRLOCK_MANAGEMENT_TOKEN; config.yaml is optional.
serve *args:
    uv run gitairlock serve {{ args }}

# Lint with ruff.
lint:
    uv run ruff check .
    uv run ruff format --check .

# Format and apply ruff's safe fixes.
format:
    uv run ruff check --fix .
    uv run ruff format .

# Type-check with pyrefly.
typecheck:
    uv run pyrefly check

# Run the tests that need no Docker.
test *args:
    uv run pytest -m "not gitea" {{ args }}

# Run every test, including the ones against Gitea in Docker.
test-all *args:
    uv run pytest {{ args }}

# Everything that should pass before a commit.
check: lint typecheck test

# Run all git hooks against all files.
prek:
    uv run prek run --all-files
