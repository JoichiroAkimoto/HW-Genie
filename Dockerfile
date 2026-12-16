# Python minor version for the package paths below. Bump it together with
# the builder tag and the builder/runtime Python FROM digests when changing
# Python versions.
ARG PYTHON_VERSION=3.13

FROM ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a AS uv-tool

# Stage 1: Build stage
FROM python:3.15-slim-trixie@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS builder

ARG PYTHON_VERSION

WORKDIR /app

# Install build tools for native extensions only on arm64
# (libsql-experimental 0.0.55 has manylinux x86_64 wheels but no aarch64 wheels)
ARG TARGETARCH
RUN if [ "$TARGETARCH" = "arm64" ]; then \
        apt-get update && apt-get install -y --no-install-recommends \
            build-essential \
            cmake \
        && rm -rf /var/lib/apt/lists/*; \
    fi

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
#    distroless interpreter path, an empty data directory for the runtime
#    user, and no pip (unused at runtime).
RUN mkdir -p /opt/launcher /opt/empty-data \
    && touch /opt/empty-data/.keep \
    && cp /usr/local/bin/hw-genie /opt/launcher/hw-genie \
    && sed -i '1s|^#!.*|#!/usr/bin/python3|' /opt/launcher/hw-genie \
    && sed -n '1p' /opt/launcher/hw-genie | grep -qx '#!/usr/bin/python3' \
    && chmod +x /opt/launcher/hw-genie \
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

# Copy necessary runtime files
COPY src/python/hw_genie ./hw_genie
COPY LICENSE ./LICENSE

# Empty data directory so the nonroot user can create the local DB file.
COPY --from=builder --chown=nonroot:nonroot /opt/empty-data /app/data

# The base image entrypoint is its Python interpreter; clear it so that
# CMD (and compose `command:` overrides) run hw-genie directly.
ENTRYPOINT []

# Set environment variables
ENV PYTHONUNBUFFERED=1
# Prefer the copied source at /app/hw_genie over the installed copy so
# that PKG_ROOT (used to resolve ./data relative paths) points at /app.
ENV PYTHONPATH=/app

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["/usr/bin/python3", "-c", "import os, urllib.request; port = os.environ.get('HW_GENIE_AUTH_PORT', '8765'); urllib.request.urlopen(f'http://localhost:{port}/health', timeout=4)"]

USER nonroot

CMD ["hw-genie", "auth-server"]
