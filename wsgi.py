"""WSGI entrypoint for gunicorn: `gunicorn wsgi:app`.

Also runnable directly (`python wsgi.py`) for local development, which starts the
Flask dev server bound to HOST:PORT.
"""
from __future__ import annotations

from app import create_app
from app.services import scheduler
from config import Config

app = create_app()
scheduler.start(app)

if __name__ == "__main__":
    app.run(host=Config.HOST, port=Config.PORT, debug=False)
