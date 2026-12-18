# Python minor version for the package paths below. Bump it together with
# the builder/runtime base image tags and digests when changing Python
# versions.
ARG PYTHON_VERSION=3.15

FROM ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 AS uv-tool

# Stage 1: Build stage
# mirror.gcr.io は Docker Hub 公式イメージのミラー。Docker Hub の匿名 pull
# レート制限/認証エラーを避けるため、同じ digest をミラーから取得する。
FROM mirror.gcr.io/library/python:3.15-slim-trixie@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS builder

ARG PYTHON_VERSION

# Compile third-party modules (including pyturso) during the build so runtime
# imports do not emit Python 3.15 SyntaxWarnings while compiling source files.
ENV UV_COMPILE_BYTECODE=1

WORKDIR /app

# binutils provides strip for shrinking the native extensions copied below
RUN apt-get update && apt-get install -y --no-install-recommends binutils \
    && rm -rf /var/lib/apt/lists/*

# Install uv for fast dependency management
COPY --from=uv-tool /uv /usr/local/bin/uv

# 1. Copy only dependency files first to leverage Docker cache
COPY pyproject.toml uv.lock ./
COPY src/python/pyproject.toml ./src/python/

# 2. Export dependencies to requirements.txt and install them system-wide.
#    Using a temporary file avoids shell process-substitution issues.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv export --frozen --no-dev --format requirements-txt > requirements.txt && \
    uv pip install --system -r requirements.txt

# 3. Now copy the source code
COPY src/python/hw_genie ./hw_genie
COPY src/python/LICENSE ./src/python/

# 4. Install the project (this will be fast since deps are already installed)
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system .

# 5. Prepare the runtime payload: the hw-genie launcher with the
#    runtime interpreter path, stripped native extensions, an empty data
#    directory for the runtime user, and no pip (unused at runtime).
RUN mkdir -p /opt/launcher /opt/empty-data \
    && touch /opt/empty-data/.keep \
    && cp /usr/local/bin/hw-genie /opt/launcher/hw-genie \
    && cp hw_genie/container_entrypoint.py /opt/launcher/entrypoint.py \
    && sed -i '1s|^#!.*|#!/usr/bin/python3|' /opt/launcher/hw-genie \
    && sed -n '1p' /opt/launcher/hw-genie | grep -qx '#!/usr/bin/python3' \
    && chmod +x /opt/launcher/hw-genie \
    && find /usr/local/lib/python${PYTHON_VERSION}/site-packages \
         -name '*.so' -exec strip --strip-unneeded {} + \
    && rm -rf /usr/local/lib/python${PYTHON_VERSION}/site-packages/pip \
              /usr/local/lib/python${PYTHON_VERSION}/site-packages/pip-*.dist-info

# Stage 2: Runtime stage
# Chainguard python is a minimal distroless-style image with Python 3.15,
# no shell/package manager, and nonroot (65532) as its image default user.
# Copy zoneinfo from the Debian builder because the Chainguard image omits
# tzdata but the app relies on ZoneInfo("Asia/Tokyo").
FROM cgr.dev/chainguard/python:latest@sha256:13cbd50081a43ebafdd75a287f6a05de939b11dc2bd21f1ecfbe269d58fb8776

ARG PYTHON_VERSION

# Chainguard's public registry exposes latest (no version tags), so verify
# the runtime Python minor version matches the site-packages path at startup.
ENV HW_GENIE_EXPECTED_PYTHON=${PYTHON_VERSION}

WORKDIR /app

COPY --from=builder /usr/share/zoneinfo /usr/share/zoneinfo

# Copy installed packages from builder into Chainguard's site-packages path.
COPY --from=builder /usr/local/lib/python${PYTHON_VERSION}/site-packages /usr/lib/python${PYTHON_VERSION}/site-packages
COPY --from=builder /opt/launcher/hw-genie /usr/local/bin/hw-genie
COPY --from=builder /opt/launcher/entrypoint.py /opt/launcher/entrypoint.py

# Copy necessary runtime files
COPY src/python/hw_genie ./hw_genie
COPY LICENSE ./LICENSE

# Empty data directory owned by 65532; the entrypoint adopts this owner for
# direct runs without a bind mount so the local DB file can be created.
COPY --from=builder --chown=65532:65532 /opt/empty-data /app/data

# The base image entrypoint is its Python interpreter. Route commands through
# the UID-adapting entrypoint so rootful Docker/Podman drops to the owner of
# the bind-mounted data directory, while rootless Podman/Docker keeps its
# host-user mapping.
# The base image defaults to nonroot; the entrypoint needs root to inspect
# and drop privileges for rootful bind mounts.
USER 0:0
ENTRYPOINT ["/usr/bin/python3", "/opt/launcher/entrypoint.py"]

# Set environment variables
ENV PYTHONUNBUFFERED=1
# Prefer the copied source at /app/hw_genie over the installed copy so
# that PKG_ROOT (used to resolve ./data relative paths) points at /app.
ENV PYTHONPATH=/app

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["/usr/bin/python3", "/opt/launcher/entrypoint.py", "/usr/bin/python3", "-c", "import os, urllib.request; port = os.environ.get('HW_GENIE_AUTH_PORT', '8765'); urllib.request.urlopen(f'http://localhost:{port}/health', timeout=4)"]

CMD ["hw-genie", "auth-server"]
