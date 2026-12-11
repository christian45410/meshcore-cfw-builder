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

# The .platformio cache (toolchain downloads, several hundred MB) and the
# MeshCore source mirror are kept in volumes so they survive restarts.
ENV PLATFORMIO_CORE_DIR=/home/builder/.platformio \
    MESHCORE_MIRROR_DIR=/home/builder/meshcore_mirror
RUN mkdir -p "$PLATFORMIO_CORE_DIR" "$MESHCORE_MIRROR_DIR" && \
    chown builder:builder "$PLATFORMIO_CORE_DIR" "$MESHCORE_MIRROR_DIR"
VOLUME ["/home/builder/.platformio", "/home/builder/meshcore_mirror"]

# Expose web UI port
EXPOSE 5000

# Bind to all interfaces inside the container (mapped to host via docker-compose)
ENV HOST=0.0.0.0 \
    PORT=5000

ENTRYPOINT ["/app/docker-entrypoint.sh"]
# One worker process: build state lives in memory and must be shared by all
# requests. Threads serve the concurrent requests and live log streams.
CMD ["sh", "-c", "exec gunicorn --workers 1 --threads 64 --worker-class gthread --timeout 120 --bind ${HOST}:${PORT} app:app"]
