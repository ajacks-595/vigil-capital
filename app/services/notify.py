"""Outbound notifications via a user-configured Mattermost or Discord webhook.

Fire-and-forget: never raises into a request. Alert delivery runs on a
background thread so a slow or dead webhook can't stall page loads. Alerts are
deduped via the cache table so the same (holding, state) can't spam on every
poll. Configured entirely from settings (webhook type + URL) — no secrets in
code. Webhook URLs embed a secret token, so they are never echoed back in
errors or logs.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import threading
from urllib.parse import urlsplit

from flask import current_app

from .. import cache
from ..db import connect
from ..repository import get_setting

logger = logging.getLogger(__name__)

try:  # requests ships with yfinance in the image; guard so imports never fail
    import requests
except Exception:  # pragma: no cover
    requests = None

_DEDUPE_TTL = 60 * 60 * 24  # a given (holding, alert) notifies at most once/day
_RETRY_TTL = 15 * 60        # after a failed delivery, retry no sooner than this
_TIMEOUT = (3.05, 5)        # (connect, read) seconds
_ALERTABLE = {"target_hit", "stop_breached"}


def _config() -> tuple[str, str]:
    wtype = (get_setting("notify_webhook_type", "none") or "none").strip().lower()
    url = (get_setting("notify_webhook_url", "") or "").strip()
    return wtype, url


def _payload(webhook_type: str, message: str) -> dict:
    # Discord expects {"content"}; Mattermost/Slack-compatible expect {"text"}.
    return {"content": message} if webhook_type == "discord" else {"text": message}


def _redact(url: str) -> str:
    """scheme://host/… — enough to identify the target without the token."""
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.hostname}/…"
    except ValueError:
        return "<invalid url>"


def _post(wtype: str, url: str, message: str) -> tuple[bool, str]:
    if requests is None:
        return False, "HTTP client unavailable"
    if _link_local(url):
        return False, "that address isn't allowed"
    try:
        # No redirects: the message goes to the configured address or nowhere.
        resp = requests.post(url, json=_payload(wtype, message), timeout=_TIMEOUT,
                             allow_redirects=False)
    except Exception as exc:  # noqa: BLE001
        # The exception text includes the full URL (and so the token): log and
        # return only the error class.
        logger.warning("notification POST to %s failed: %s", _redact(url),
                       type(exc).__name__)
        return False, f"request failed ({type(exc).__name__})"
    if resp.status_code >= 300:
        return False, f"webhook returned HTTP {resp.status_code}"
    return True, "sent"


def _usable(wtype: str, url: str) -> str | None:
    """Reason the config can't be used, or None if it can."""
    if wtype == "none" or not url:
        return "notifications are not configured"
    if not (url.startswith("http://") or url.startswith("https://")):
        return "webhook URL must be http(s)"
    return None


def _link_local(url: str) -> bool:
    """Does the address lead to a link-local one, where cloud servers keep their own
    credentials? Private addresses are allowed: a home Mattermost has one."""
    try:
        parts = urlsplit(url)
        found = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        return False  # the request itself will fail and say so
    for *_, sockaddr in found:
        ip = ipaddress.ip_address(str(sockaddr[0]).split("%")[0])
        if (getattr(ip, "ipv4_mapped", None) or ip).is_link_local:
            return True
    return False


def send(message: str) -> tuple[bool, str]:
    """POST `message` to the configured webhook now. Returns (ok, detail)."""
    wtype, url = _config()
    problem = _usable(wtype, url)
    if problem:
        return False, problem
    return _post(wtype, url, message)


def _deliver(wtype: str, url: str, pending: list[tuple[str, str]],
             db_path: str) -> None:
    """Background worker: send each alert, then mark it delivered for 24h.
    Stops at the first failure (the webhook is likely down); undelivered alerts
    keep their short retry marker and go out on a later load."""
    conn = connect(db_path)
    try:
        for key, message in pending:
            ok, _ = _post(wtype, url, message)
            if not ok:
                break
            cache.set_value(key, {"sent": True}, _DEDUPE_TTL, conn=conn)
    except Exception as exc:  # noqa: BLE001
        logger.debug("alert delivery aborted: %s", exc)
    finally:
        conn.close()


def _spawn(target, *args) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


def _price(amount: float | None, currency: str | None) -> str:
    """A share price as its exchange quotes it: $171.50, £12.30, 512.00p, 44.10 EUR."""
    if amount is None:
        return "unknown"
    if currency in ("GBp", "GBX"):
        return f"{amount:,.2f}p"
    symbol = {"USD": "$", "GBP": "£"}.get(currency or "")
    return f"{symbol}{amount:,.2f}" if symbol else f"{amount:,.2f} {currency or ''}".strip()


def notify_alerts(holdings: list[dict]) -> None:
    """Queue a notification for any holding at target_hit / stop_breached,
    deduped per (holding, state) for 24h. Best-effort — swallows all errors."""
    try:
        wtype, url = _config()
        if _usable(wtype, url):
            return
        pending = []
        for h in holdings:
            state, split = h.get("alert_state"), h.get("split_waiting")
            if split:
                state = f"split:{split['split_date']}"
            elif state not in _ALERTABLE:
                continue
            key = f"notified:{h.get('id')}:{h.get('ticker')}:{state}"
            entry = cache.get_entry(key)
            if entry and entry["fresh"]:
                continue
            # Claim the slot now so concurrent page loads don't double-send;
            # the worker extends it to 24h once the message is delivered.
            cache.set_value(key, {"sent": False}, _RETRY_TTL)
            if split:
                pending.append((key, (
                    f"Vigil Capital — {h.get('ticker')} ({h.get('account_type') or 'GIA'}): "
                    f"share split, {split['new_shares']:g} for {split['old_shares']:g}, on "
                    f"{split['split_date']}. Record it in Vigil, or sync Trading 212: until then "
                    "your shares, target and stop-loss are the old ones, and alerts wait.")))
                continue
            label = ("🎯 target hit" if state == "target_hit"
                     else "🛑 stop-loss breached")
            unit = h.get("quote_currency") or h.get("currency")
            levels = ", ".join(f"{name} {_price(h[key_], unit)}" for name, key_ in (
                ("target", "target_price"), ("stop", "stop_loss")) if h.get(key_) is not None)
            pending.append((key, (
                f"Vigil Capital — {h.get('ticker')} ({h.get('account_type') or 'GIA'}): {label} · "
                f"price {_price(h.get('current_price_usd'), unit)} ({levels})")))
        if pending:
            _spawn(_deliver, wtype, url, pending, current_app.config["DB_PATH"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("notify_alerts skipped: %s", exc)
