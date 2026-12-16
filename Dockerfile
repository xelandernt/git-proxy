FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /app
# .git is not in the build context, so hatch-vcs cannot read the version; pass it in.
ARG VERSION=0.0.0
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-cache

USER nobody
# 8080: Git traffic, reachable from sandboxes. 8081: management API, control plane only.
EXPOSE 8080 8081
ENTRYPOINT ["/app/.venv/bin/gitairlock"]
CMD ["serve"]
