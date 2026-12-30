"""CSV export of holdings (with derived figures) and full dividend history."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timezone

from flask import Blueprint, Response, request

from ..repository import list_dividends, list_holdings
from ..services.dashboard import build_portfolio
from ..validation import BOOK_FILTERS
from .api import api_error

bp = Blueprint("export", __name__, url_prefix="/api/export")


def _safe_cell(value):
    """Neutralise spreadsheet formula injection: a leading =,+,-,@ (or control
    char) in a cell is interpreted as a formula by Excel/LibreOffice. Prefix
    such strings with an apostrophe so they render as literal text.
    """
    if value is None or not isinstance(value, str):
        return value
    if value and value[0] in "=+-@\t\r\n":
        return "'" + value
    return value


def _csv_response(rows: list[dict], fieldnames: list[str], filename: str) -> Response:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _safe_cell(v) for k, v in row.items()})
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition":
                f'attachment; filename="{filename}-{stamp}.csv"',
        },
    )


HOLDING_FIELDS = [
    "ticker", "name", "sector", "account_type", "book", "quote_currency", "shares",
    "avg_cost_gbp_per_share",
    "cost_gbp", "current_price_usd", "current_value_gbp", "price_gain_gbp",
    "price_gain_pct", "realised_gain_gbp", "dividends_received_gbp",
    "total_return_gbp", "total_return_pct", "xirr_pct",
    "withholding_pct", "projected_gross_income_gbp",
    "projected_annual_income_gbp", "yield_on_cost_pct",
    "yield_on_value_pct", "allocation_pct", "target_price", "stop_loss",
    "alert_state",
]

DIVIDEND_FIELDS = [
    "ticker", "account_type", "ex_date", "pay_date", "amount_per_share", "currency",
    "frequency", "source", "status", "shares_at_record", "amount_received_gbp",
    "tax_withheld_gbp", "note",
]

SALE_FIELDS = [
    "ticker", "account_type", "sale_date", "shares", "price_per_share", "price_currency",
    "fx_rate", "fees", "note",
]


@bp.get("/holdings.csv")
def export_holdings():
    raw_book = request.args.get("book")
    book = "all"
    if raw_book is not None and raw_book.strip() != "":
        book = raw_book.strip().lower()
        if book not in BOOK_FILTERS:
            return api_error("book must be swing, dividend, or all")
    data = build_portfolio(book=book)
    return _csv_response(data["holdings"], HOLDING_FIELDS, "vigil-holdings")


@bp.get("/sales.csv")
def export_sales():
    from ..repository import list_sales
    holdings = {h["id"]: h for h in list_holdings()}
    rows = list_sales()
    for r in rows:
        h = holdings.get(r["holding_id"], {})
        r["ticker"], r["account_type"] = h.get("ticker"), h.get("account_type")
    return _csv_response(rows, SALE_FIELDS, "vigil-sales")


@bp.get("/dividends.csv")
def export_dividends():
    holdings = {h["id"]: h for h in list_holdings()}
    rows = list_dividends()
    for r in rows:
        h = holdings.get(r["holding_id"], {})
        r["ticker"], r["account_type"] = h.get("ticker"), h.get("account_type")
    return _csv_response(rows, DIVIDEND_FIELDS, "vigil-dividends")
