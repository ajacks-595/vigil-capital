# syntax=docker/dockerfile:1
# Pinned by digest (multi-arch index: amd64 + arm64; Python 3.15.3, 2026-12-30)
# so a rebuild can't silently pick up a different base. Dependabot proposes
# updates (.github/dependabot.yml).
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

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
RUN groupadd --gid 10001 appuser \
    && useradd --create-home --uid 10001 --gid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data \
    && chmod +x /app/docker-entrypoint.sh

EXPOSE 8765

# Entrypoint runs as root (fix /data ownership, drop to appuser via gosu), then
# launches the WSGI server. init_db() runs inside the app factory. Shell-form
# CMD so ${PORT}/${GUNICORN_WORKERS} expand at runtime; exec, so that a stop reaches
# gunicorn and it can finish what it is doing. The control socket (gunicorn 27) isn't
# used here, and couldn't be created: compose makes the filesystem read-only.
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD exec gunicorn wsgi:app \
    --no-control-socket \
    --bind "${HOST}:${PORT}" \
    --workers "${GUNICORN_WORKERS}" \
    --threads 4 \
    --timeout 120 \
    --access-logfile - \
    --error-logfile -
