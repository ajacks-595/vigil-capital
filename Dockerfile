# syntax=docker/dockerfile:1
# Pinned by digest (multi-arch index: amd64 + arm64; Python 3.12.15, 2026-10-06)
# so a rebuild can't silently pick up a different base. Dependabot proposes
# updates (.github/dependabot.yml).
FROM python:3.12-slim@sha256:05cda9777409a9c3ffddd94a4c476b79f0769a0b4857f0c7ed9226b6800b0d6f

# --- runtime env defaults (override in compose / .env) ---
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8765 \
    HOST=0.0.0.0 \
    DB_PATH=/data/dashboard.db \
    GUNICORN_WORKERS=2

WORKDIR /app

# gosu lets the entrypoint fix volume ownership as root then drop privileges.
RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies first for layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# App source.
COPY . .

# Non-root user; pre-create the data dir so a freshly-created named volume
# inherits its ownership. The entrypoint re-asserts ownership at runtime to
# survive ownership drift (restores, UID changes).
RUN useradd --system --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data \
    && chmod +x /app/docker-entrypoint.sh

EXPOSE 8765

# Entrypoint runs as root (fix /data ownership, drop to appuser via gosu), then
# launches the WSGI server. init_db() runs inside the app factory. Shell-form
# CMD so ${PORT}/${GUNICORN_WORKERS} expand at runtime.
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD gunicorn wsgi:app \
    --bind "${HOST}:${PORT}" \
    --workers "${GUNICORN_WORKERS}" \
    --threads 4 \
    --timeout 120 \
    --access-logfile - \
    --error-logfile -
