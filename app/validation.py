"""Input parsing and validation shared by the mutation and settings endpoints.

Every function here is pure (no Flask, no DB) so the rules are easy to test and
identical wherever user input enters the app.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone

# First char must be alphanumeric/^ so a ticker can't start with '=' or '-'
# (defence-in-depth against CSV formula injection via the ticker field).
TICKER_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.\-=^]{0,14}$")
# Accounts that hold shares, and those that hold cash (a Cash ISA holds only cash).
ACCOUNT_TYPES = ("GIA", "ISA", "SIPP")
CASH_ACCOUNT_TYPES = (*ACCOUNT_TYPES, "CASH_ISA")
BOOKS = {"swing", "dividend"}
BOOK_FILTERS = {"swing", "dividend", "all"}
REALISED_TIMEFRAMES = {"month", "30d", "90d", "ytd", "tax_year", "1y", "all"}
DIVIDEND_STATUSES = {"announced", "projected", "received"}
FREQUENCIES = {"monthly", "quarterly", "semiannual", "annual"}
WEBHOOK_TYPES = {"none", "mattermost", "discord"}

# What shares are priced in on the exchange that a Yahoo ending stands for. No ending is
# an American listing. A few differ (some London funds are in dollars): Yahoo's own
# answer always comes before this.
_LISTING_CURRENCY = {
    "L": "GBp", "IL": "USD", "SW": "CHF", "ST": "SEK", "CO": "DKK", "OL": "NOK", "WA": "PLN",
    "TO": "CAD", "V": "CAD", "NE": "CAD", "AX": "AUD", "NZ": "NZD", "HK": "HKD", "T": "JPY",
    "SI": "SGD", "JO": "ZAc", "TA": "ILA", "NS": "INR", "BO": "INR", "KS": "KRW", "SA": "BRL",
    "MX": "MXN", **dict.fromkeys(("DE", "F", "AS", "PA", "MI", "MC", "BR", "LS", "VI", "HE", "IR"), "EUR"),
}


def listing_currency(ticker: str) -> str:
    """The likely quote currency of a Yahoo symbol, for when Yahoo can't be asked."""
    _, dot, ending = ticker.upper().rpartition(".")
    return _LISTING_CURRENCY.get(ending, "USD") if dot else "USD"


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")

# Dates outside this window are almost certainly typos (a 1900 purchase date
# used to underflow the XIRR maths and take the dashboard down). Trades can't
# be in the future (one day of slack for timezones); dividend ex/pay dates are
# announced ahead of time.
MIN_DATE = date(1970, 1, 1)
TRADE_MAX_FUTURE_DAYS = 1
DIVIDEND_MAX_FUTURE_DAYS = 3 * 366


def parse_number(value) -> float | None:
    """Lenient parse to a *finite* float; blank/None/garbage/NaN/inf → None.
    (float('1e999') is inf, which would otherwise reach the JSON as Infinity.)"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def latest_date(max_future_days: int) -> date:
    return datetime.now(timezone.utc).date() + timedelta(days=max_future_days)


def valid_date(value, max_future_days: int) -> bool:
    """True for a strict YYYY-MM-DD date within [MIN_DATE, today + slack].

    Strict format matters: Python 3.11+ `fromisoformat` also accepts forms like
    '20260101', which the engine would then fail to parse and treat as undated.
    """
    s = str(value) if value is not None else ""
    if not _DATE_RE.match(s):
        return False
    try:
        d = date.fromisoformat(s)
    except ValueError:
        return False
    return MIN_DATE <= d <= latest_date(max_future_days)


def norm_price_currency(value) -> str | None:
    """Canonical trade price currency ('GBP' | 'USD' | 'GBp'), or None if
    unrecognised.

    Pence must be entered as the exact token 'GBp' (or the alias 'GBX') — it
    differs from pounds 'GBP' only by letter case, so pounds/dollars are matched
    case-insensitively while pence is explicit. Canonicalises to 'GBp'.
    """
    if value is None:
        return None
    c = str(value).strip()
    if c == "GBp" or c.upper() == "GBX":
        return "GBp"
    up = c.upper()
    return up if up in ("USD", "GBP") else None


def norm_quote_currency(value) -> str | None:
    """Canonical native currency for a quoted amount (e.g. a dividend per
    share): 'GBp' for pence (exact 'GBp' or any-case 'GBX'), otherwise an
    upper-cased three-letter code. None if blank or malformed.

    Never upper-case 'GBp': it would turn pence into pounds (a 100x error).
    """
    if value is None:
        return None
    c = str(value).strip()
    if c == "GBp" or c.upper() == "GBX":
        return "GBp"
    return c.upper() if _CURRENCY_RE.match(c) else None
