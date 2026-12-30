"""Server-rendered shell. All data is loaded client-side via the JSON API."""
from __future__ import annotations

from flask import Blueprint, render_template

from config import Config

from ..repository import get_setting
from ..services import t212 as t212_service

bp = Blueprint("views", __name__)


@bp.get("/")
def index():
    return render_template(
        "index.html",
        base_currency=Config.BASE_CURRENCY,
        t212_configured=t212_service.is_configured(),
        benchmark_ticker=get_setting("benchmark_ticker") or "SPY",
    )
