# The live viewer: shows one headed job of a container worker to an operator,
# view-only. Off by default; start it with run.py, which holds every flag it needs.
# Build from the repository root:
#   docker build -t browserfleet-viewer workers/docker/viewer
#
# The versions are pinned: that X0tigervnc has no clipboard is a property of this
# build of it. Ubuntu keeps a release's old versions installable, so this still
# builds after an update, a security update too. check_pins.py, which CI runs, fails
# then: raise the versions here, build, and run check_viewer.py.

# noVNC's web files only. Installing the package would pull in Node.js.
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS novnc
RUN apt-get update && cd /tmp \
    && apt-get download novnc=1:1.3.0-2 \
    && dpkg-deb -x novnc_*.deb /novnc

FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    tigervnc-scraping-server=1.13.1+dfsg-2build2 \
    tigervnc-tools=1.13.1+dfsg-2build2 \
    websockify=0.10.0+dfsg1-5build2 \
    python3-websockify=0.10.0+dfsg1-5build2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=novnc /novnc/usr/share/novnc /usr/share/novnc

# The worker's user number: only it can read a display's cookie and use its socket.
# The folder is made as in the worker image, because either container may be the
# first to mount an empty volume there.
RUN useradd --uid 1001 --no-create-home --shell /usr/sbin/nologin viewer \
    && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix

COPY viewer.py /app/viewer.py
USER viewer
# The only folder it writes to, a tmpfs that run.py mounts.
ENV HOME=/run/viewer PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 6080
ENTRYPOINT ["/usr/bin/python3", "/app/viewer.py"]

# Which release and commit the image was built from. A release passes the three
# build arguments; any other build says "dev". Last, so that they rebuild no layer.
ARG VERSION=dev
ARG REVISION=dev
ARG SOURCE=dev
LABEL org.opencontainers.image.version="$VERSION" \
      org.opencontainers.image.revision="$REVISION" \
      org.opencontainers.image.source="$SOURCE"
