# Python minor version for the package paths below. Bump it together with
# the builder tag and the builder/runtime Python FROM digests when changing
# Python versions.
ARG PYTHON_VERSION=3.13

FROM ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a AS uv-tool

# Stage 1: Build stage
# mirror.gcr.io は Docker Hub 公式イメージのミラー。Docker Hub の匿名 pull
# レート制限/認証エラーを避けるため、同じ digest をミラーから取得する。
FROM mirror.gcr.io/library/python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS builder

ARG PYTHON_VERSION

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
#    distroless interpreter path, stripped native extensions, an empty data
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
# The distroless Python base image ships no shell, but it includes the
# timezone database and CA certificates the app relies on.
FROM gcr.io/distroless/python3-debian13@sha256:d8a7b1a5a8bacc87574b8e37fafaa834f87acfca20ee2cbeddda6f4c8fa4764d

ARG PYTHON_VERSION

WORKDIR /app

# Copy installed packages from builder. Debian Python's site module adds
# the existing dist-packages directory to sys.path at startup, so the
# packages need no PYTHONPATH entry.
COPY --from=builder /usr/local/lib/python${PYTHON_VERSION}/site-packages /usr/local/lib/python${PYTHON_VERSION}/dist-packages
COPY --from=builder /opt/launcher/hw-genie /usr/local/bin/hw-genie
COPY --from=builder /opt/launcher/entrypoint.py /opt/launcher/entrypoint.py

# Copy necessary runtime files
COPY src/python/hw_genie ./hw_genie
COPY LICENSE ./LICENSE

# Empty data directory owned by 65532; the entrypoint adopts this owner for
# direct runs without a bind mount so the local DB file can be created.
COPY --from=builder --chown=nonroot:nonroot /opt/empty-data /app/data

# The base image entrypoint is its Python interpreter. Route commands through
# the UID-adapting entrypoint so rootful Docker/Podman drops to the owner of
# the bind-mounted data directory, while rootless Podman/Docker keeps its
# host-user mapping.
ENTRYPOINT ["/usr/bin/python3", "/opt/launcher/entrypoint.py"]

# Set environment variables
ENV PYTHONUNBUFFERED=1
# Prefer the copied source at /app/hw_genie over the installed copy so
# that PKG_ROOT (used to resolve ./data relative paths) points at /app.
ENV PYTHONPATH=/app

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["/usr/bin/python3", "/opt/launcher/entrypoint.py", "/usr/bin/python3", "-c", "import os, urllib.request; port = os.environ.get('HW_GENIE_AUTH_PORT', '8765'); urllib.request.urlopen(f'http://localhost:{port}/health', timeout=4)"]

CMD ["hw-genie", "auth-server"]
