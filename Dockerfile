# ── Stage: runtime ────────────────────────────────────────────────────────────
FROM python:3.11-slim-bookworm

# git clones MeshCore; curl/ca-certificates are used by PlatformIO downloads.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        git \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Builds run as an unprivileged user. The entrypoint starts as root only to fix
# ownership of the cache volumes (older versions of this image ran as root),
# then drops to this user.
RUN useradd --create-home --uid 1000 builder

WORKDIR /app

# Install Python dependencies (Flask, Gunicorn, PlatformIO)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY app.py docker-entrypoint.sh ./
COPY templates/ templates/
COPY static/ static/
COPY extra_examples/ extra_examples/
# Strip Windows line endings in case the repo was checked out with CRLF
RUN sed -i "s/\r$//" docker-entrypoint.sh && chmod +x docker-entrypoint.sh

# ── Persistent data ─────────────────────────────────────────────────────────────
# Map both folders to host storage so they survive container updates. Both can
# be deleted at any time; they are rebuilt automatically.
#   /home/builder/.platformio      compilers and libraries, a few GB of small files
#                                  (Unraid: /mnt/user/appdata/meshcore-cfw-builder/platformio,
#                                  keep it on the SSD cache pool)
#   /home/builder/meshcore_mirror  local copy of the MeshCore repository
#                                  (Unraid: /mnt/user/appdata/meshcore-cfw-builder/mirror)
# Host folders may be owned by anyone (e.g. nobody:users on Unraid): the
# entrypoint hands them to uid 1000 on start. Build folders live in /tmp and are
# temporary, so do not map /tmp.
ENV PLATFORMIO_CORE_DIR=/home/builder/.platformio \
    MESHCORE_MIRROR_DIR=/home/builder/meshcore_mirror
RUN mkdir -p "$PLATFORMIO_CORE_DIR" "$MESHCORE_MIRROR_DIR" && \
    chown builder:builder "$PLATFORMIO_CORE_DIR" "$MESHCORE_MIRROR_DIR"
VOLUME ["/home/builder/.platformio", "/home/builder/meshcore_mirror"]

# ── Web UI ──────────────────────────────────────────────────────────────────────
# Listens on all interfaces inside the container; map any host port to 5000.
EXPOSE 5000
ENV HOST=0.0.0.0 \
    PORT=5000

# ── Settings ────────────────────────────────────────────────────────────────────
# Defaults, all overridable with -e or in docker-compose.yml / the Unraid template.
# Each concurrent build needs about 1-1.5 GB RAM and a CPU core.
ENV MAX_CONCURRENT_BUILDS=2 \
    MAX_PENDING_BUILDS=10 \
    MAX_ACTIVE_BUILDS_PER_IP=1 \
    MAX_BUILDS_PER_IP_PER_HOUR=20 \
    JOB_TTL_SECONDS=600 \
    MESHCORE_REFRESH_SECONDS=3600
# Not set by default:
#   MESHCORE_REPO_URL  build from a fork instead of github.com/meshcore-dev/MeshCore
#   TRUST_PROXY_HOPS   number of reverse proxies in front (only when behind one)
#
# Run with --shm-size=256m (Unraid: Extra Parameters); the linker uses shared memory.

ENTRYPOINT ["/app/docker-entrypoint.sh"]
# One worker process: build state lives in memory and must be shared by all
# requests. Threads serve the concurrent requests and live log streams.
CMD ["sh", "-c", "exec gunicorn --workers 1 --threads 64 --worker-class gthread --timeout 120 --bind ${HOST}:${PORT} app:app"]
