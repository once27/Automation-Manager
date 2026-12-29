# Linux Docker worker. Build from the repository root:
#   docker build -f workers/docker/Dockerfile -t browserfleet-worker .
# Run it with --security-opt seccomp=workers/docker/seccomp_profile.json:
# Docker's default profile stops Chromium creating its sandbox.
# The tag must match the Playwright version pinned in workers/agent/pyproject.toml.
# The digest is what is pulled, so change it with the tag, and to get the base
# image's security fixes: Docker ignores a tag that has a digest.
FROM mcr.microsoft.com/playwright/python:v1.65.1-noble@sha256:0ab41a37431309d72b7a26f40ef1fdb464a62740196b2143965a2f59dc090409

COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
COPY apps/api/pyproject.toml apps/api/pyproject.toml
COPY workers/agent/pyproject.toml workers/agent/pyproject.toml
# Not installed here: uv needs every workspace member's manifest to check the lockfile.
COPY packages/sdk-python/pyproject.toml packages/sdk-python/pyproject.toml
RUN uv sync --locked --no-dev --package browserfleet-worker --no-install-project \
    --python /usr/bin/python3 && rm -rf /root/.cache/uv

# An init, because the base image has none. Chromium leaves processes behind when a
# job ends, and only PID 1 can reap them; Python does not, so they pile up as
# zombies until the container can start no more processes.
RUN apt-get update && apt-get install -y --no-install-recommends tini=0.19.0-1 \
    && rm -rf /var/lib/apt/lists/*

# Where the displays of headed browsers put their sockets. Made here so that it is
# root's, as on any Linux desktop, and not the worker's. The base image has Xvfb.
RUN mkdir -m 1777 /tmp/.X11-unix

COPY workers/agent/browserfleet_worker workers/agent/browserfleet_worker

# The provisioned worker.json holds a credential: mount it, never copy it in.
USER pwuser
ENV BROWSERFLEET_CHROMIUM_SANDBOX=1
WORKDIR /app/workers/agent
# tini passes SIGTERM and SIGINT to the worker alone (no -g), which then closes its
# browsers itself. -s: under `docker run --init` tini is not PID 1, and this has it
# go on reaping, without a warning. --entrypoint replaces the init too.
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/app/.venv/bin/python", "-m", "browserfleet_worker"]
CMD ["--config", "/run/browserfleet/worker.json"]

# Which release and commit the image was built from. A release passes the three
# build arguments; any other build says "dev". Last, so that they rebuild no layer.
ARG VERSION=dev
ARG REVISION=dev
ARG SOURCE=dev
LABEL org.opencontainers.image.version="$VERSION" \
      org.opencontainers.image.revision="$REVISION" \
      org.opencontainers.image.source="$SOURCE"
