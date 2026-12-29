# The control plane: API, outbox publisher, scheduler, metrics exporter, migrations and
# admin CLI. One image; the command picks. Build from the repository root:
#   docker build -f deploy/docker/server.Dockerfile -t browserfleet-server .
# The digest is what is pulled, so change it with the tag, and to get the base image's
# security fixes: Docker ignores a tag that has a digest.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
COPY apps/api/pyproject.toml apps/api/pyproject.toml
# Not installed here: uv needs every workspace member's manifest to check the lockfile.
COPY workers/agent/pyproject.toml workers/agent/pyproject.toml
COPY packages/sdk-python/pyproject.toml packages/sdk-python/pyproject.toml
# The workspace root too: it declares websockets, without which uvicorn serves no
# WebSocket and no worker can connect. apps/api/pyproject.toml does not list it.
RUN uv sync --locked --no-dev --no-install-project \
    --package browserfleet-api --package browserfleet-workspace \
    --python /usr/local/bin/python3 && rm -rf /root/.cache/uv

COPY apps/api/alembic.ini apps/api/alembic.ini
COPY apps/api/migrations apps/api/migrations
COPY apps/api/browserfleet_api apps/api/browserfleet_api
# Compiled here: the containers run with a read-only file system.
RUN /app/.venv/bin/python -m compileall -q apps/api

RUN groupadd --gid 10001 browserfleet \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
       --shell /usr/sbin/nologin browserfleet
USER 10001:10001

ENV PATH=/app/.venv/bin:$PATH PYTHONPATH=/app/apps/api PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app/apps/api
# No init: the processes handle SIGTERM themselves and start no children.
CMD ["uvicorn", "browserfleet_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "8"]

# Which release and commit the image was built from. A release passes the three
# build arguments; any other build says "dev". Last, so that they rebuild no layer.
ARG VERSION=dev
ARG REVISION=dev
ARG SOURCE=dev
LABEL org.opencontainers.image.version="$VERSION" \
      org.opencontainers.image.revision="$REVISION" \
      org.opencontainers.image.source="$SOURCE"
