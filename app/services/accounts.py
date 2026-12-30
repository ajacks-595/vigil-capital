"""Accounts: what each one holds in shares and cash, and the interest on the cash.

An account is identified by its type, as Trading 212 gives one person one of each:
Invest (GIA), Stocks ISA, SIPP and Cash ISA. Share holdings carry the type
themselves; cash and interest are recorded here, by hand or by the sync.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from .. import repository as repo
from ..validation import CASH_ACCOUNT_TYPES
from . import dashboard

LABELS = {"GIA": "Invest (GIA)", "ISA": "Stocks ISA", "SIPP": "SIPP", "CASH_ISA": "Cash ISA"}


def overview(portfolio: dict | None = None) -> list[dict]:
    """One row per account in use, in the order of CASH_ACCOUNT_TYPES. `portfolio` is
    the whole portfolio, if the caller has already built it."""
    portfolio = portfolio or dashboard.build_portfolio("all")
    shares: dict[str, float] = defaultdict(float)
    holdings: dict[str, int] = defaultdict(int)
    unpriced: dict[str, list[str]] = defaultdict(list)
    for h in portfolio["holdings"]:
        if not h.get("shares"):
            continue
        kind = h["account_type"]
        holdings[kind] += 1
        if h.get("current_value_gbp") is None:
            unpriced[kind].append(h["ticker"])
        else:
            shares[kind] += h["current_value_gbp"]
    cash = {c["account_type"]: c for c in repo.list_cash_accounts()}
    since = (dashboard.today_utc() - timedelta(days=365)).isoformat()
    interest_all: dict[str, float] = defaultdict(float)
    interest_12m: dict[str, float] = defaultdict(float)
    for i in repo.list_interest():
        interest_all[i["account_type"]] += i["amount_gbp"]
        if i["paid_date"] >= since:
            interest_12m[i["account_type"]] += i["amount_gbp"]

    out = []
    for kind in CASH_ACCOUNT_TYPES:
        if not (holdings.get(kind) or kind in cash or kind in interest_all):
            continue
        row = cash.get(kind, {})
        balance, rate = row.get("cash_gbp"), row.get("interest_rate_pct")
        out.append({
            "account_type": kind, "label": LABELS[kind],
            "holdings_count": holdings.get(kind, 0),
            "shares_gbp": round(shares.get(kind, 0.0), 2),
            "unpriced_tickers": unpriced.get(kind, []),
            "cash_gbp": balance, "cash_source": row.get("source"),
            "cash_updated_at": row.get("updated_at") if balance is not None else None,
            "interest_rate_pct": rate,
            "projected_interest_gbp": (round(balance * rate / 100, 2)
                                       if balance is not None and rate is not None else None),
            "interest_12m_gbp": round(interest_12m.get(kind, 0.0), 2),
            "interest_all_gbp": round(interest_all.get(kind, 0.0), 2),
            "total_gbp": round(shares.get(kind, 0.0) + (balance or 0.0), 2)})
    return out


def interest_by_month(kind: str) -> list[dict]:
    """[{month, amount_gbp, payments}], newest first (interest is often paid daily)."""
    months: dict[str, list[float]] = defaultdict(list)
    for i in repo.list_interest(kind):
        months[i["paid_date"][:7]].append(i["amount_gbp"])
    return [{"month": m, "amount_gbp": round(sum(v), 2), "payments": len(v)}
            for m, v in sorted(months.items(), reverse=True)]
