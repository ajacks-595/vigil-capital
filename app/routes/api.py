"""JSON API: portfolio, allocation, dividend calendar/history, news, refresh,
settings, health. All responses use the {success,data,error} envelope.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import Blueprint, Response, current_app, jsonify, request

from .. import appearance, cache
from ..repository import (
    NUMERIC_SETTING_RANGES,
    export_all,
    get_holding,
    get_settings,
    import_all,
    list_dividends,
    list_holdings,
    list_purchases,
    list_sales,
    list_snapshots,
    list_splits,
    update_settings,
)
from ..services import dashboard, scheduler, splits
from ..services import news as news_service
from ..services import notify as notify_service
from ..services import prices as price_service
from ..services import t212 as t212_service
from ..services.parallel import map_in_app_context
from ..validation import (
    BOOK_FILTERS,
    REALISED_TIMEFRAMES,
    TICKER_RE,
    WEBHOOK_TYPES,
    parse_number,
)

logger = logging.getLogger(__name__)

bp = Blueprint("api", __name__, url_prefix="/api")


# --------------------------------------------------------------------------- #
# Envelope helpers
# --------------------------------------------------------------------------- #

def api_ok(data, status: int = 200):
    return jsonify({"success": True, "data": data, "error": None}), status


def api_error(message: str, status: int = 400):
    return jsonify({"success": False, "data": None, "error": message}), status


def _parse_book_param(default: str = "all") -> tuple[str | None, str | None]:
    raw = request.args.get("book")
    if raw is None or raw.strip() == "":
        return default, None
    book = raw.strip().lower()
    if book not in BOOK_FILTERS:
        return None, "book must be swing, dividend, or all"
    return book, None


_MAX_DAYS = 36_500


def _days_param(default: int) -> int:
    """`?days=`, clamped to 0-100 years so date arithmetic can't overflow."""
    try:
        return min(max(int(request.args.get("days", default)), 0), _MAX_DAYS)
    except ValueError:
        return default


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #

@bp.get("/health")
def health():
    return api_ok({"status": "ok",
                   "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})


@bp.get("/portfolio")
def portfolio():
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    try:
        data = dashboard.build_portfolio(book=book)
        if book in dashboard.SNAPSHOT_BOOKS:
            dashboard.record_snapshot(data, book=book)
        notify_service.notify_alerts(data["holdings"])  # best-effort, deduped
        return api_ok(data)
    except Exception:  # noqa: BLE001
        logger.exception("portfolio build failed")
        return api_error("portfolio build failed (see server log)", 502)


@bp.get("/realised")
def realised():
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    raw_tf = request.args.get("timeframe")
    if raw_tf is None or raw_tf.strip() == "":
        timeframe = "all"
    else:
        timeframe = raw_tf.strip().lower()
        if timeframe not in REALISED_TIMEFRAMES:
            return api_error(
                "timeframe must be month, 30d, 90d, ytd, tax_year, 1y, or all"
            )
    return api_ok(dashboard.build_realised(book or "all", timeframe))


@bp.get("/snapshots")
def snapshots():
    days = _days_param(365)
    since = None
    if days > 0:
        since = (datetime.now(timezone.utc).date()
                 - timedelta(days=days)).isoformat()
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    return api_ok(list_snapshots(since, book=book or "all"))


def _period_for_days(days: int) -> str:
    """Map a day window to a yfinance history period string."""
    if days <= 0:
        return "max"
    for limit, period in ((31, "1mo"), (93, "3mo"), (186, "6mo"),
                          (370, "1y"), (740, "2y")):
        if days <= limit:
            return period
    return "5y"


@bp.get("/sparklines")
def sparklines():
    """{ticker: {points:[close…], change_pct}} — 30d native-currency closes."""
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    out = {}
    holdings = dashboard.open_holdings(book)
    tickers = sorted({h["ticker"] for h in holdings})  # once each, if in two accounts
    histories = map_in_app_context(
        lambda t: price_service.get_price_history(t, "1mo"), tickers,
        needs_io=lambda t: not cache.is_fresh(f"hist:{t.upper()}:1mo"))
    for ticker, pts in zip(tickers, histories, strict=True):
        closes = [p["close"] for p in pts]
        change = None
        if len(closes) >= 2 and closes[0]:
            change = round((closes[-1] - closes[0]) / closes[0] * 100, 2)
        out[ticker] = {"points": closes, "change_pct": change}
    return api_ok(out)


@bp.get("/benchmark")
def benchmark():
    """Benchmark index closes over the window (configurable ticker, default SPY),
    for overlaying a rebased comparison on the value-over-time chart."""
    days = _days_param(365)
    ticker = (get_settings().get("benchmark_ticker") or "SPY").upper()
    pts = price_service.get_price_history(ticker, _period_for_days(days))
    return api_ok({"ticker": ticker, "points": pts})


@bp.get("/backup")
def backup():
    """Download a full JSON backup of all user data."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    body = json.dumps(export_all(), indent=2)
    return Response(body, mimetype="application/json", headers={
        "Content-Disposition": f'attachment; filename="vigil-backup-{stamp}.json"',
    })


@bp.post("/restore")
def restore():
    """Replace ALL user data from an uploaded backup. Destructive."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("tables"), dict):
        return api_error("invalid backup file (expected a Vigil backup JSON)")
    # Every backup has these, so one without them is cut short. A restore replaces
    # everything, and would leave nothing.
    for table in ("holdings", "purchases", "sales", "dividends"):
        rows = payload["tables"].get(table)
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            return api_error(f"this backup is incomplete (no list of {table}), so nothing was changed")
    if not payload["tables"]["holdings"] and list_holdings():
        return api_error("this backup has no holdings in it, so nothing was changed")
    for row in payload["tables"]["holdings"]:
        ticker = str(row.get("ticker") or "").strip().upper()
        if not TICKER_RE.match(ticker):
            return api_error(f"invalid ticker in backup: {ticker[:20]!r}")
    settings, reset = _settings_from_backup(payload["tables"].get("settings"))
    try:
        counts = import_all({**payload, "tables": {**payload["tables"], "settings": settings}})
    except (ValueError, sqlite3.IntegrityError) as exc:
        # Nothing was changed (the import is atomic); the message is ours or
        # SQLite's constraint text, both safe to show.
        return api_error(f"restore failed: {exc}", 400)
    except Exception:  # noqa: BLE001
        logger.exception("restore failed")
        return api_error("restore failed (see server log)", 500)
    # Restored holdings differ from the old ones — clear market/history caches.
    for prefix in ("price:", "divmeta:", "divhist:", "divsync:", "news:", "fx:",
                   "hist:", "splits:", "t212resume:"):
        cache.clear_prefix(prefix)
    return api_ok({"restored": counts, "settings_reset": reset})


@bp.post("/notify/test")
def notify_test():
    ok, detail = notify_service.send("Vigil Capital — test notification ✅")
    return api_ok({"detail": detail}) if ok else api_error(detail, 400)


@bp.get("/holdings")
def holdings_list():
    return api_ok(list_holdings())


@bp.get("/holdings/<int:holding_id>")
def holding_detail(holding_id: int):
    h = get_holding(holding_id)
    if not h:
        return api_error("holding not found", 404)
    return api_ok({
        "holding": h,
        "purchases": list_purchases(holding_id=holding_id),
        "sales": list_sales(holding_id=holding_id),
        "splits": list_splits(holding_id, applied=None),
        "shares_held": max(0.0, round(splits.net_shares(*splits.trades(holding_id)), 8)),
        "dividends": list_dividends(holding_id=holding_id),
    })


@bp.get("/allocation")
def allocation():
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    try:
        data = dashboard.build_portfolio(book=book)
        rows = [
            {"ticker": h["ticker"], "account_type": h["account_type"], "value_gbp": h["current_value_gbp"],
             "pct": h["allocation_pct"]}
            for h in data["holdings"]
        ]
        return api_ok(rows)
    except Exception:  # noqa: BLE001
        logger.exception("allocation failed")
        return api_error("allocation failed (see server log)", 502)


@bp.get("/dividends/calendar")
def dividend_calendar():
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    days = _days_param(120)
    return api_ok(dashboard.dividend_calendar(book, days))


@bp.get("/dividends/unconfirmed")
def dividends_unconfirmed():
    """Past dividends with no received record, for the "to confirm" list."""
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    return api_ok(dashboard.dividends_awaiting_confirmation(book))


@bp.get("/dividends/before-tax")
def dividends_before_tax():
    """Received dividends that look like the amount before foreign tax."""
    return api_ok(dashboard.dividends_before_tax())


@bp.get("/checks")
def checks():
    """Status of the background checks."""
    minutes = current_app.config["CHECK_INTERVAL_MINUTES"]
    return api_ok({"enabled": minutes > 0, "interval_minutes": minutes,
                   "last": scheduler.last_check()})


@bp.get("/dividends/history")
def dividend_history():
    holding_id = request.args.get("holding_id")
    status = request.args.get("status")
    hid = None
    if holding_id is not None:
        # A malformed id must be a 400, not silently fall through to ALL rows.
        # (len: longer than any id SQLite can hold.)
        if not (holding_id.isascii() and holding_id.isdigit() and len(holding_id) < 19):
            return api_error("holding_id must be an integer")
        hid = int(holding_id)
    rows = list_dividends(holding_id=hid, status=status)
    # Attach ticker for display convenience.
    tickers = {h["id"]: h["ticker"] for h in list_holdings()}
    for r in rows:
        r["ticker"] = tickers.get(r["holding_id"])
    return api_ok(rows)


@bp.get("/news")
def news():
    book, err = _parse_book_param("all")
    if err:
        return api_error(err)
    tickers = [h["ticker"] for h in dashboard.open_holdings(book)]
    feed = news_service.get_feed(tickers)
    return api_ok(feed)


@bp.post("/sync/t212")
def sync_t212():
    return run_t212_sync()


def run_t212_sync():
    if not t212_service.is_configured():
        return api_error(
            "Trading 212 isn't connected yet: add its key under Settings, Connections",
            400,
        )
    try:
        result = t212_service.sync()
    except t212_service.T212ConfigError as exc:
        return api_error(str(exc), 400)
    except t212_service.T212RateLimitError as exc:
        return api_error(str(exc), 429)
    except t212_service.T212AuthError as exc:
        # Never return 401 here — the frontend treats 401 as Vigil login expiry.
        return api_error(str(exc), 502)
    except t212_service.T212Error as exc:
        return api_error(str(exc), 502)
    except Exception:  # noqa: BLE001
        logger.exception("Trading 212 sync failed unexpectedly")
        return api_error("Trading 212 sync failed (see server log)", 502)

    if result.get("holdings_created"):
        for prefix in ("price:", "divsync:", "news:"):
            cache.expire_prefix(prefix)
    return api_ok(result)


@bp.post("/refresh")
def refresh():
    payload = request.get_json(silent=True) or {}
    ticker = str(payload.get("ticker") or "").upper().strip()
    t212_result = None
    if not ticker and t212_service.is_configured():
        try:
            t212_result = t212_service.sync()
        except t212_service.T212Error as exc:
            logger.warning("T212 sync during refresh skipped: %s", exc)
            t212_result = {"synced": False, "error": str(exc)}
        except Exception:  # noqa: BLE001
            logger.exception("T212 sync during refresh failed unexpectedly")
            t212_result = {"synced": False, "error": "Trading 212 sync failed"}

    # Expire rather than delete: the next read refetches, but if Yahoo is down
    # the last good value is still served (flagged stale) instead of every
    # holding going unpriced and FX dropping to the hard-coded fallback.
    if ticker:
        for key in (f"price:{ticker}", f"divmeta:{ticker}", f"divhist:{ticker}"):
            cache.expire(key)
        cache.expire_prefix(f"divsync:{ticker}:")
        cache.expire_prefix(f"hist:{ticker}:")
        cache.expire_prefix("news:")  # merged feed key
        cache.expire("fx:GBPUSD")
    else:
        for prefix in ("price:", "divmeta:", "divhist:", "divsync:", "news:", "fx:",
                       "hist:", "fxbackfill"):
            cache.expire_prefix(prefix)
        cache.clear_backoff("fxdate:")  # past rates never change, so not expired
    # Re-sync dividend schedules on demand (re-stamps the divsync marker).
    map_in_app_context(dashboard.sync_and_mark, [
        h for h in dashboard.open_holdings() if not ticker or h["ticker"] == ticker])
    res: dict = {"refreshed": ticker or "all"}
    if t212_result is not None:
        res["t212"] = t212_result
    return api_ok(res)


@bp.get("/settings")
def settings_get():
    return api_ok(get_settings())


@bp.put("/settings")
def settings_put():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return api_error("invalid settings payload")
    clean, error = _validate_settings(payload)
    if error:
        return api_error(error)
    return api_ok(update_settings(clean))


def _settings_from_backup(rows) -> tuple[list[dict], list[str]]:
    """The backup's settings that would be accepted on the Settings panel, and the names
    of those that wouldn't. Those get their defaults: a restore is for a bad day, so one
    unusable setting shouldn't stop it."""
    good, reset = [], []
    for row in rows if isinstance(rows, list) else []:
        key, value = (row.get("key"), row.get("value")) if isinstance(row, dict) else (None, None)
        if not isinstance(key, str) or value in (None, ""):
            continue
        clean, error = _validate_settings({key: value})
        good += [{"key": k, "value": v} for k, v in clean.items()]
        if error:
            reset.append(key)
    return good, reset


def _validate_settings(payload: dict) -> tuple[dict, str | None]:
    """Validate and canonicalise a settings update. Returns (clean, error).

    Numeric keys must be finite and in range (a stored 'inf' or 1e30 used to
    break every live fetch); blank numeric values are ignored rather than stored
    as the string 'None'.
    """
    clean: dict = {}
    for key, value in payload.items():
        if key in NUMERIC_SETTING_RANGES:
            if value in (None, ""):
                continue
            v = parse_number(value)
            low, high = NUMERIC_SETTING_RANGES[key]
            if v is None:
                return {}, f"{key} must be numeric"
            if not low <= v <= high:
                return {}, f"{key} must be between {low:g} and {high:g}"
            clean[key] = str(value).strip()
        elif key == "benchmark_ticker":
            t = str(value or "").strip().upper() or "SPY"
            if not TICKER_RE.match(t):
                return {}, "benchmark_ticker must be a Yahoo symbol, e.g. SPY"
            clean[key] = t
        elif key == "notify_webhook_type":
            t = str(value or "none").strip().lower()
            if t not in WEBHOOK_TYPES:
                return {}, "notify_webhook_type must be none, mattermost or discord"
            clean[key] = t
        elif key == "notify_webhook_url":
            url = str(value or "").strip()
            if url:
                try:
                    parts = urlsplit(url)
                except ValueError:
                    parts = None
                if (not parts or parts.scheme not in ("http", "https")
                        or not parts.netloc or len(url) > 2048):
                    return {}, "notify_webhook_url must be an http(s) URL"
            clean[key] = url
        elif key in appearance.CHOICES:
            choice = str(value or "").strip().lower()
            if choice not in appearance.CHOICES[key]:
                options = ", ".join(appearance.CHOICES[key])
                return {}, f"{key} must be one of: {options}"
            clean[key] = choice
        elif key == "base_currency":
            c = str(value or "").strip().upper()
            if len(c) != 3 or not c.isalpha():
                return {}, "base_currency must be a 3-letter code"
            clean[key] = c
        # Unknown keys are ignored (the repository whitelists too).
    return clean, None
