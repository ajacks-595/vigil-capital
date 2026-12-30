"""Accounts: cash balances and the interest on them, and settling a sync conflict."""
from __future__ import annotations

from flask import Blueprint

from .. import repository as repo
from ..services import accounts as account_service
from ..services import t212 as t212_service
from ..validation import CASH_ACCOUNT_TYPES, TRADE_MAX_FUTURE_DAYS
from .api import api_error, api_ok, run_t212_sync
from .crud import InvalidInput, _date, _number, _payload, _text

bp = Blueprint("accounts", __name__, url_prefix="/api")


@bp.errorhandler(InvalidInput)
def _invalid_input(exc: InvalidInput):
    return api_error(str(exc), 400)


def _kind(raw: str) -> str:
    kind = raw.strip().upper()
    if kind not in CASH_ACCOUNT_TYPES:
        raise InvalidInput("account must be GIA, ISA, SIPP or CASH_ISA")
    return kind


def _synced(kind: str) -> bool:
    return kind in t212_service.synced_accounts()


@bp.get("/accounts")
def list_accounts():
    return api_ok(account_service.overview())


@bp.get("/accounts/<account>")
def get_account(account: str):
    """One account's cash settings, interest by month, and typed interest entries."""
    kind = _kind(account)
    cash = next((c for c in repo.list_cash_accounts() if c["account_type"] == kind), None)
    return api_ok({
        "account_type": kind, "label": account_service.LABELS[kind],
        "synced": _synced(kind), "cash": cash,
        "months": account_service.interest_by_month(kind),
        "entries": [i for i in repo.list_interest(kind) if not i["external_id"]],
    })


@bp.put("/accounts/<account>")
def update_account(account: str):
    """`{cash_gbp?, interest_rate_pct?}`; blank clears a value."""
    kind, p = _kind(account), _payload()
    fields = {}
    if "cash_gbp" in p:
        if _synced(kind):
            return api_error("Trading 212 keeps this account's cash up to date")
        fields["cash_gbp"] = _number(p, "cash_gbp", minimum=0)
    if "interest_rate_pct" in p:
        fields["interest_rate_pct"] = _number(p, "interest_rate_pct", minimum=0, maximum=100)
    if not fields:
        return api_error("nothing to change")
    repo.set_cash_account(kind, **fields)
    repo.commit()
    return get_account(kind)


@bp.delete("/accounts/<account>")
def remove_account(account: str):
    """Forget the cash balance and rate. Holdings and interest records stay."""
    kind = _kind(account)
    repo.delete_cash_account(kind)
    repo.commit()
    return api_ok({"deleted": kind})


@bp.post("/accounts/<account>/interest")
def add_interest(account: str):
    kind, p = _kind(account), _payload()
    if _synced(kind):
        return api_error("Trading 212 records this account's interest")
    iid = repo.add_interest(
        account_type=kind,
        paid_date=str(_date(p, "paid_date", max_future_days=TRADE_MAX_FUTURE_DAYS,
                            required=True)),
        amount_gbp=float(_number(p, "amount_gbp", required=True, positive=True) or 0),
        note=_text(p, "note"))
    repo.commit()
    return api_ok(repo.get_interest(iid or 0), 201)


@bp.delete("/interest/<int:interest_id>")
def remove_interest(interest_id: int):
    row = repo.get_interest(interest_id)
    if row is None:
        return api_error("interest record not found", 404)
    if row["external_id"]:
        return api_error("this came from Trading 212, so the next sync would add it back")
    repo.delete_interest(interest_id)
    repo.commit()
    return api_ok({"deleted": interest_id})


@bp.put("/holdings/<int:holding_id>/trades-source")
def choose_trades(holding_id: int):
    """`{use: "broker"|"both"}` about trades, or `{use: "move"|"apart"}` about the
    account: settle a sync conflict, then sync again."""
    if not repo.get_holding(holding_id):
        return api_error("holding not found", 404)
    use = _payload().get("use")
    if use not in ("broker", "both", "move", "apart"):
        return api_error("use must be broker, both, move or apart")
    if not t212_service.is_configured():
        return api_error("Trading 212 sync is not configured")
    if use in ("broker", "both"):
        t212_service.choose_trades(holding_id, use)
        return run_t212_sync()
    try:
        t212_service.choose_account(holding_id, use)
    except ValueError as exc:
        return api_error(str(exc))
    return run_t212_sync()
