"""What a backup has to pass before it replaces everything.

The rules are the forms' own, so a file can't bring in what the page would refuse. The one
thing they must never do is refuse a backup that Vigil made: the broker's records are let
through where a sync would take them, such as shares sold that its history never explains.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from ..core.portfolio import first_oversell
from ..validation import (
    DIVIDEND_MAX_FUTURE_DAYS,
    FREQUENCIES,
    TICKER_RE,
    TRADE_MAX_FUTURE_DAYS,
    norm_quote_currency,
    parse_number,
    valid_date,
)
from . import splits

# Every backup has these, so one without them is cut short.
_MAIN_TABLES = ("holdings", "purchases", "sales", "dividends")

_DATES = {
    "purchases": {"purchase_date": TRADE_MAX_FUTURE_DAYS},
    "sales": {"sale_date": TRADE_MAX_FUTURE_DAYS},
    "splits": {"split_date": TRADE_MAX_FUTURE_DAYS},
    "dividends": {"ex_date": DIVIDEND_MAX_FUTURE_DAYS, "pay_date": DIVIDEND_MAX_FUTURE_DAYS},
    "cash_interest": {"paid_date": TRADE_MAX_FUTURE_DAYS},
    "snapshots": {"date": TRADE_MAX_FUTURE_DAYS},
}

_POSITIVE, _NOT_NEGATIVE, _PERCENT = "more than 0", "0 or more", "from 0 to 100"
_TRADE = {"shares": _POSITIVE, "price_per_share": _NOT_NEGATIVE, "fees": _NOT_NEGATIVE, "fx_rate": _POSITIVE}
_NUMBERS = {
    "holdings": {"target_price": _POSITIVE, "stop_loss": _POSITIVE,
                 "alert_threshold_pct": _PERCENT, "withholding_pct": _PERCENT},
    "purchases": _TRADE, "sales": _TRADE,
    "splits": {"new_shares": _POSITIVE, "old_shares": _POSITIVE},
    "dividends": {"amount_per_share": _NOT_NEGATIVE, "amount_received_gbp": _NOT_NEGATIVE,
                  "tax_withheld_gbp": _NOT_NEGATIVE, "shares_at_record": _POSITIVE},
    "cash_accounts": {"cash_gbp": _NOT_NEGATIVE, "interest_rate_pct": _PERCENT},
    "cash_interest": {"amount_gbp": _POSITIVE},
}


def _fits(number: float, rule: str) -> bool:
    return number > 0 if rule == _POSITIVE else number >= 0 and (rule != _PERCENT or number <= 100)


def _shown(value: Any) -> str:
    return f"“{str(value)[:40]}”"


def _bad_row(table: str, row: dict) -> str | None:
    """What is wrong with one row, if anything. Blanks are for the database to judge."""
    for column, future in _DATES.get(table, {}).items():
        value = row.get(column)
        if value is not None and not (isinstance(value, str) and valid_date(value, future)):
            return f"{column} {_shown(value)} isn't a date Vigil can use, such as 2026-01-31"
    from_broker = row.get("external_id") or row.get("source") == "t212"
    for column, rule in _NUMBERS.get(table, {}).items():
        value = row.get(column)
        if value is None or (from_broker and table.startswith("cash_")):
            continue
        number = parse_number(value)
        if number is None or isinstance(value, str) or not _fits(number, rule):
            return f"{column} {_shown(value)} has to be a number, {rule}"
    if "currency" in row and row["currency"] is not None and norm_quote_currency(row["currency"]) is None:
        return f"currency {_shown(row['currency'])} isn't a currency code"
    if table == "dividends" and row.get("frequency") and row["frequency"] not in FREQUENCIES:
        return f"frequency {_shown(row['frequency'])} isn't one Vigil knows"
    if table == "splits" and not 1 / 1000 <= row.get("new_shares", 1) / row.get("old_shares", 1) <= 1000:
        return f"a split of {row['new_shares']:g} for {row['old_shares']:g} isn't possible"
    if table == "holdings" and not TICKER_RE.match(str(row.get("ticker") or "").strip().upper()):
        return f"invalid ticker {_shown(row.get('ticker'))}"
    return None


def _oversold(tables: dict) -> str | None:
    """A holding typed in by hand with more sold than held at some point."""
    by: dict[str, dict[Any, list[dict]]] = {}
    for table in ("purchases", "sales", "splits"):
        by[table] = defaultdict(list)
        for row in tables.get(table) or []:
            by[table][row.get("holding_id")].append(row)
    names = {h.get("id"): h.get("ticker") for h in tables["holdings"]}
    for hid, sales in by["sales"].items():
        bought = by["purchases"][hid]
        if hid not in names or any(t.get("external_id") for t in (*bought, *sales)):
            continue  # (a trade without its holding is refused by the import)
        applied = [s for s in by["splits"][hid] if s.get("applied", 1)]
        bad = first_oversell(*splits.restate(bought, sales, applied))
        if bad:
            when, held = bad
            return (f"{names[hid]} has more shares sold than the {held:g} held"
                    + (f" on {when.isoformat()}" if when else ""))
    return None


def problem(tables: Any, *, replacing: bool) -> str | None:
    """Why this backup can't be restored, or None. `replacing` = there are holdings here."""
    if not isinstance(tables, dict):
        return "this isn't a Vigil backup"
    for table in _MAIN_TABLES:
        if not isinstance(tables.get(table), list):
            return f"this backup is incomplete (no list of {table})"
    for table, rows in tables.items():
        if table not in _DATES and table not in _NUMBERS:
            continue
        for i, row in enumerate(rows if isinstance(rows, list) else [], 1):
            wrong = _bad_row(table, row) if isinstance(row, dict) else "isn't a record"
            if wrong:
                return f"{table}, row {i}: {wrong}"
    if replacing and not tables["holdings"]:
        return "this backup has no holdings in it"
    return _oversold(tables)
