"""Application factory: configuration, DB init, blueprints, security headers.

Heavy imports (Flask, db) are deferred into ``create_app`` so that importing the
``app`` package — e.g. ``app.core.portfolio`` for unit tests — does not require
Flask to be installed. The calculation engine is pure stdlib.
"""
from __future__ import annotations

import logging
import math
import mimetypes
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flask import Flask

logger = logging.getLogger(__name__)


def create_app(test_config: dict | None = None):
    from flask import Flask

    from config import Config

    from .db import close_db, init_db
    from .security import init_security

    # Python 3.12 doesn't know this one, and the slim image has no system list.
    mimetypes.add_type("font/woff2", ".woff2")

    app = Flask(__name__)
    app.url_map.converters["int"] = _sqlite_int_converter()
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)
    app.json = _strict_json_provider(app)

    logging.basicConfig(
        level=getattr(logging, app.config.get("LOG_LEVEL", "INFO"), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Ensure schema exists for this DB path (idempotent; safe per worker).
    init_db(app.config["DB_PATH"])

    app.teardown_appcontext(close_db)

    # Host check, CSRF guard and sign-in run before every request.
    init_security(app)

    # Blueprints
    from .routes.accounts import bp as accounts_bp
    from .routes.ai import bp as ai_bp
    from .routes.api import bp as api_bp
    from .routes.connections import bp as connections_bp
    from .routes.crud import bp as crud_bp
    from .routes.export import bp as export_bp
    from .routes.views import bp as views_bp

    app.register_blueprint(views_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(crud_bp)
    app.register_blueprint(accounts_bp)
    app.register_blueprint(ai_bp)
    app.register_blueprint(connections_bp)
    app.register_blueprint(export_bp)

    # The chosen layout and theme are part of every page (the login page too), so
    # it is drawn right the first time instead of flashing the default.
    from . import appearance
    app.context_processor(lambda: {"ui": appearance.current()})

    _register_error_handlers(app)
    _register_security_headers(app)

    return app


def _sqlite_int_converter():
    """`<int:id>` that only matches ids SQLite can hold. A longer number then
    simply isn't a route (404) instead of overflowing in the query (500)."""
    from werkzeug.routing import IntegerConverter

    class SqliteIntConverter(IntegerConverter):
        def __init__(self, map, *args, **kwargs):
            kwargs.setdefault("max", 2 ** 63 - 1)
            super().__init__(map, *args, **kwargs)

    return SqliteIntConverter


def _finite(obj):
    """Copy of `obj` with non-finite floats replaced by None."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_finite(v) for v in obj]
    return obj


def _strict_json_provider(app: Flask):
    """JSON responses must never contain NaN/Infinity: they aren't valid JSON,
    so the browser's parse fails and the whole dashboard goes blank. Any that
    slip through are logged and sent as null."""
    from flask.json.provider import DefaultJSONProvider

    class StrictJSONProvider(DefaultJSONProvider):
        def dumps(self, obj, **kwargs):
            try:
                return super().dumps(obj, **{**kwargs, "allow_nan": False})
            except ValueError:
                logger.warning("non-finite number in JSON response; sent as null")
                return super().dumps(_finite(obj), **kwargs)

    return StrictJSONProvider(app)


def _register_security_headers(app: Flask) -> None:
    from flask import request

    csp = (
        "default-src 'self'; "
        "img-src 'self' data:; "
        "style-src 'self'; "
        "script-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("Permissions-Policy",
                                "geolocation=(), microphone=(), camera=()")
        resp.headers.setdefault("Content-Security-Policy", csp)
        resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        resp.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        if request.path.startswith("/api/"):  # financial data: never cached
            resp.headers.setdefault("Cache-Control", "no-store")
        if app.config.get("COOKIE_SECURE"):  # served over HTTPS
            resp.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000")
        return resp


def _register_error_handlers(app: Flask) -> None:
    from flask import request
    from werkzeug.exceptions import HTTPException

    from .routes.api import api_error

    @app.errorhandler(HTTPException)
    def _http_error(e: HTTPException):
        # Every /api/ error (404, 405, 413, ...) uses the JSON envelope.
        if request.path.startswith("/api/"):
            return api_error((e.name or "error").lower(), e.code or 500)
        return e

    @app.errorhandler(500)
    def _500(e):
        if request.path.startswith("/api/"):
            return api_error("internal error", 500)
        return ("Internal server error", 500)
