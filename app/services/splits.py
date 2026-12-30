"""Share splits: 3 for 1, or 8 for 9.

A trade is stored as it was on its day, which is how a broker's history has it. A split
is one row, and every calculation sees the trades before it restated in today's shares
(`core.restate_for_splits`), so taking the row out puts everything back.

Yahoo publishes past splits, but also lists the price adjustment after a spin-off as if
it were one (AT&T's 1.324 in 2022). So none is applied on its word alone: either the
broker's own share count has to agree, or the user does."""
from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction

from .. import cache
from .. import repository as repo
from ..core.portfolio import (
    first_oversell,
    parse_date,
    position_is_closed,
    restate_for_splits,
    shares_held_before,
)
from . import market
from .parallel import map_in_app_context

logger = logging.getLogger(__name__)

_CACHE_SECONDS = 60 * 60 * 24
_SAME_SPLIT_DAYS = 3  # sources can differ on the day by a weekend
# How long a split nobody has recorded can explain a strange price.
_WAITING_DAYS = 14
# After a price jumps, Yahoo's list is read again at once, and once more when this has
# passed, as the price can show a split before the list does.
_SECOND_LOOK_SECONDS = 60 * 60
_JUMP_KEPT_SECONDS = 60 * 60 * 48


class SplitError(ValueError):
    """Something to tell the user."""


def _today() -> date:
    return datetime.now(timezone.utc).date()


# --------------------------------------------------------------------------- #
# Trades in today's shares
# --------------------------------------------------------------------------- #

def restate(purchases: list[dict], sales: list[dict],
            splits: list[dict]) -> tuple[list[dict], list[dict]]:
    today = _today()
    return (restate_for_splits(purchases, splits, "purchase_date", today),
            restate_for_splits(sales, splits, "sale_date", today))


def trades(holding_id: int) -> tuple[list[dict], list[dict]]:
    """One holding's purchases and sales, in today's shares."""
    return restate(repo.list_purchases(holding_id=holding_id),
                   repo.list_sales(holding_id=holding_id), repo.list_splits(holding_id))


def net_shares(purchases: list[dict], sales: list[dict]) -> float:
    return sum(p["shares"] for p in purchases) - sum(s["shares"] for s in sales)


# --------------------------------------------------------------------------- #
# What Yahoo knows
# --------------------------------------------------------------------------- #

def as_shares(ratio: float) -> tuple[int, int] | None:
    """(new, old) for a ratio a company would choose, such as 3 for 1 or 8 for 9. None
    for one like 1.324, which is a price adjustment and no split."""
    f = Fraction(ratio).limit_denominator(1000)
    new, old = f.numerator, f.denominator
    if new == old or abs(new / old - ratio) > ratio * 1e-4:
        return None
    small = max(new, old) <= 100 or (min(new, old) == 1 and max(new, old) <= 1000)
    return (new, old) if small else None


def _cache_key(ticker: str) -> str:
    return f"splits:{ticker}"


def keep(ticker: str, rows: list[dict]) -> None:
    """Store Yahoo's list, as it came with the dividends. An empty one never replaces one
    with splits in it: it can also mean that the download failed."""
    if rows or not (cache.get_entry(_cache_key(ticker)) or {}).get("value"):
        cache.set_value(_cache_key(ticker), rows, _CACHE_SECONDS)


def note_jump(ticker: str) -> None:
    cache.set_value(f"jump:{ticker}", {}, _JUMP_KEPT_SECONDS)
    cache.expire(_cache_key(ticker))


def _seconds_since_jump(ticker: str) -> float | None:
    jump = cache.get_entry(f"jump:{ticker}")
    return jump["age_seconds"] if jump and jump["fresh"] else None


def too_soon_to_tell(holding: dict) -> bool:
    """Did the price jump so lately that Yahoo may not list the reason yet? Not if a split of
    the last days is recorded: that is the reason."""
    since = _seconds_since_jump(holding["ticker"])
    if since is None or since >= _SECOND_LOOK_SECONDS:
        return False
    return not any(s["split_date"] >= _lately() for s in repo.list_splits(holding["id"], applied=None))


def _lately() -> str:
    return (_today() - timedelta(days=_WAITING_DAYS)).isoformat()


def look_up(tickers: Iterable[str]) -> None:
    """Have Yahoo's list ready for these, with a second look an hour after a price jump."""
    tickers = sorted(set(tickers))
    for t in tickers:
        since, listed = _seconds_since_jump(t), cache.get_entry(_cache_key(t))
        if since and listed and listed["fresh"] and listed["age_seconds"] > since - _SECOND_LOOK_SECONDS >= 0:
            cache.expire(_cache_key(t))
    map_in_app_context(published, tickers, needs_io=lambda t: not cache.is_fresh(_cache_key(t)))


def published(ticker: str) -> list[dict]:
    """Past splits as [{split_date, new_shares, old_shares}], or [] if Yahoo is away."""
    try:
        rows = cache.cached_call(_cache_key(ticker), _CACHE_SECONDS,
                                 lambda: market.fetch_splits(ticker))["value"]
    except Exception:  # noqa: BLE001 - only a suggestion depends on it
        logger.info("no split history for %s", ticker)
        return []
    out = []
    for r in rows:
        pair = as_shares(r["ratio"])
        if pair:
            out.append({"split_date": r["date"], "new_shares": pair[0], "old_shares": pair[1]})
    return out


def _unrecorded(holding: dict, purchases: list[dict]) -> list[dict]:
    """Published splits since the first purchase that this holding has no row for."""
    first = min((d for p in purchases if (d := parse_date(p["purchase_date"]))), default=None)
    if first is None:
        return []
    known = [parse_date(s["split_date"]) for s in repo.list_splits(holding["id"], applied=None)]
    return [s for s in published(holding["ticker"])
            if (on := parse_date(s["split_date"])) and first < on <= _today()
            and not any(k and abs((on - k).days) <= _SAME_SPLIT_DAYS for k in known)]


def levels_are_older(holding: dict, split_day: str) -> bool:
    """Were the target and stop-loss set before that day, so for old shares?"""
    set_on, on = parse_date((holding.get("levels_set_at") or "")[:10]), parse_date(split_day)
    return set_on is not None and on is not None and set_on < on


def waiting(holding: dict, purchases: list[dict]) -> dict | None:
    """A split of the last days that isn't recorded here yet, so that the price is for new
    shares and the number held is of old ones."""
    if not any(s["split_date"] >= _lately() for s in published(holding["ticker"])):
        return None
    return next((s for s in _unrecorded(holding, purchases) if s["split_date"] >= _lately()), None)


def explaining(holding_id: int, broker_shares: float) -> list[dict]:
    """The published splits that turn this holding's count into the broker's, if any do:
    all the unrecorded ones together, else one alone."""
    holding = repo.get_holding(holding_id)
    if holding is None:
        return []
    cache.expire(_cache_key(holding["ticker"]))  # it may be this morning's
    purchases = repo.list_purchases(holding_id=holding_id)
    sales = repo.list_sales(holding_id=holding_id)
    have, missing = repo.list_splits(holding_id), _unrecorded(holding, purchases)
    for trial in ([missing] if len(missing) > 1 else []) + [[s] for s in missing]:
        held = net_shares(*restate(purchases, sales, have + trial))
        if abs(held - broker_shares) <= max(1e-4, abs(broker_shares) * 1e-4):
            return trial
    return []


def suggestions() -> list[dict]:
    """Splits to ask about: published, since the user's first purchase, and not settled.
    Only for holdings typed in by hand. One that a broker syncs is settled by its count."""
    purchases_by, sales_by = {}, {}
    for p in repo.list_purchases():
        purchases_by.setdefault(p["holding_id"], []).append(p)
    for s in repo.list_sales():
        sales_by.setdefault(s["holding_id"], []).append(s)
    mine = [h for h in repo.list_holdings()
            if (bought := purchases_by.get(h["id"]))
            and not any(t["external_id"] for t in (*bought, *sales_by.get(h["id"], [])))]
    map_in_app_context(published, sorted({h["ticker"] for h in mine}),
                       needs_io=lambda t: not cache.is_fresh(_cache_key(t)))
    out = []
    for h in mine:
        purchases, sales = purchases_by[h["id"]], sales_by.get(h["id"], [])
        have = repo.list_splits(h["id"])
        for s in _unrecorded(h, purchases):
            before, after = restate(purchases, sales, have), restate(purchases, sales, [*have, s])
            if position_is_closed(*before) and not first_oversell(*before):
                continue  # sold, and nothing is out of place
            out.append({"holding_id": h["id"], "ticker": h["ticker"],
                        "account_type": h["account_type"], **s,
                        "shares_now": round(net_shares(*before), 6),
                        "shares_then": round(net_shares(*after), 6)})
    return sorted(out, key=lambda r: (r["split_date"], r["ticker"]), reverse=True)


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #

def record(holding: dict, split_date: str, new_shares: float, old_shares: float, *,
           source: str = "manual", ignore: bool = False, adjust_levels: bool | None = None) -> dict:
    """Add a split. `ignore` only notes that the user's figures already allow for it.
    The target and stop-loss are restated too, if they were set before the split, or as
    `adjust_levels` says. The result has their new values, None where unchanged, and
    `levels_kept` when there were some and they were left alone."""
    hid, on = holding["id"], parse_date(split_date)
    levels: dict = {}
    if on is None or on > _today() + timedelta(days=1):
        raise SplitError("enter the day of the split, once it has happened")
    if new_shares == old_shares:
        raise SplitError("the two numbers of shares are the same, so nothing changes")
    if any(s["split_date"] == split_date for s in repo.list_splits(hid, applied=None)):
        raise SplitError("a split on that day is already recorded")
    purchases, sales = repo.list_purchases(holding_id=hid), repo.list_sales(holding_id=hid)
    if not any((d := parse_date(p["purchase_date"])) is None or d < on for p in purchases):
        raise SplitError("you held none of these shares before that day")
    if not ignore:
        have = repo.list_splits(hid)
        row = {"split_date": split_date, "new_shares": new_shares, "old_shares": old_shares}
        if (first_oversell(*restate(purchases, sales, [*have, row]))
                and not first_oversell(*restate(purchases, sales, have))):
            raise SplitError("you would then have sold more shares than you held: check the day "
                             "and the numbers")
        _keep_shares_paid_on(hid, on, *restate(purchases, sales, have))
        if levels_are_older(holding, split_date) if adjust_levels is None else adjust_levels:
            levels = {k: round(holding[k] * old_shares / new_shares, 4)
                      for k in ("target_price", "stop_loss") if holding.get(k)}
            if levels:
                repo.update_holding(hid, levels)
        cache.clear_prefix(f"divsync:{holding['ticker']}:")  # past amounts are restated too
    sid = repo.create_split(holding_id=hid, split_date=split_date, new_shares=new_shares,
                            old_shares=old_shares, applied=not ignore, source=source)
    return {**(repo.get_split(sid) or {}), "target_price": levels.get("target_price"),
            "stop_loss": levels.get("stop_loss"),
            "levels_kept": not ignore and not levels
                           and bool(holding.get("target_price") or holding.get("stop_loss"))}


def shares_on(holding_id: int, day: str | None) -> float | None:
    """How many shares earned a dividend of that day, counted as they were then, if a later
    split has changed the count since. None if none has, or nothing was held."""
    on, rows = parse_date(day), repo.list_splits(holding_id)
    by_then = [s for s in rows if on and (d := parse_date(s["split_date"])) and d <= on]
    if on is None or len(by_then) == len(rows):
        return None
    trades_then = restate(repo.list_purchases(holding_id=holding_id),
                          repo.list_sales(holding_id=holding_id), by_then)
    return shares_held_before(*trades_then, on, _today()) or None


def _keep_shares_paid_on(holding_id: int, split_day: date, purchases: list[dict],
                         sales: list[dict]) -> None:
    """A dividend typed as an amount per share, without the shares, is worked out from the
    shares held that day. Write them down before the split changes that number."""
    for d in repo.list_dividends(holding_id=holding_id, status="received"):
        on = parse_date(d["ex_date"]) or parse_date(d["pay_date"])
        if (on and on < split_day and d["amount_per_share"] is not None
                and d["amount_received_gbp"] is None and d["shares_at_record"] is None):
            held = shares_held_before(purchases, sales, on, _today())
            if held > 0:
                repo.update_dividend(d["id"], {"shares_at_record": held})


def remove(split: dict) -> None:
    hid = split["holding_id"]
    purchases, sales = repo.list_purchases(holding_id=hid), repo.list_sales(holding_id=hid)
    have = repo.list_splits(hid)
    without = [s for s in have if s["id"] != split["id"]]
    if (first_oversell(*restate(purchases, sales, without))
            and not first_oversell(*restate(purchases, sales, have))):
        raise SplitError("sales after the split depend on it")
    repo.delete_split(split["id"])
