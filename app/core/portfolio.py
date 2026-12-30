"""Pure portfolio calculation engine.

No database, no network, no Flask. It takes plain dicts/lists (holdings,
purchases, dividends, market data, FX, settings) and returns the computed
payload described in CLAUDE.md §6. This is where all the money maths lives, so
it is exhaustively unit-tested.

Currency conventions (see CLAUDE.md §3):
  * Home currency is GBP. `fx_gbp_per_usd` converts USD -> GBP (multiply).
  * Cost basis is computed in GBP. GBP-priced purchases use the price directly;
    USD-priced purchases use the purchase-time FX rate if known, else the
    current rate (flagged approximate).
  * Current price, target and stop-loss are in the quoted currency.
  * Currencies other than USD and sterling need a rate in `rates`
    ({"EUR": gbp_per_eur}); without one the amount is "unavailable", never guessed.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone

FREQUENCY_MULTIPLIER = {
    "monthly": 12, "quarterly": 4, "semiannual": 2, "annual": 1,
}

# Concentration thresholds (% of total value) above which we surface a warning.
HOLDING_CONCENTRATION_PCT = 25.0
SECTOR_CONCENTRATION_PCT = 40.0


# --------------------------------------------------------------------------- #
# Small numeric helpers
# --------------------------------------------------------------------------- #

def _round(value: float | None, ndigits: int) -> float | None:
    """Round for the payload. Non-finite values (NaN/inf from a bad upstream
    quote) become None: they are not valid JSON and would break the UI."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return round(f, ndigits) if math.isfinite(f) else None


def _pct(numerator: float | None, denominator: float | None) -> float | None:
    """Percentage numerator/denominator*100, guarding division by zero/None."""
    if numerator is None or denominator in (None, 0):
        return None
    return numerator / denominator * 100.0


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).date()
        except (ValueError, TypeError):
            continue
    return None


parse_date = _parse_date  # public alias for route code


# --------------------------------------------------------------------------- #
# Quote-currency conversion (see CLAUDE.md §3)
# --------------------------------------------------------------------------- #

def gbp_conversion_factor(currency: str | None, fx_gbp_per_usd: float,
                          rates: dict[str, float] | None = None) -> float | None:
    """Multiplier to convert a *native quote* amount into GBP.

    yfinance quotes US stocks in USD, most London-listed stocks and investment
    trusts (e.g. BRSC.L) in **GBp — pence**, and a few LSE instruments directly
    in GBP.

      * USD          -> multiply by the live GBP/USD rate.
      * GBP          -> already sterling, factor 1.0 (no FX applied).
      * GBp / GBX    -> pence, factor 0.01 (÷100, no FX applied).
      * anything else -> its own rate from `rates` (GBP per unit), or None.

    Note pence vs pounds differ ONLY by the case of the final letter
    ("GBp" vs "GBP"), so the pence test must be **case-sensitive**.

    None means the amount can't be converted. Callers treat that as "no price":
    a holding shown as unpriced is honest, one valued at the wrong rate isn't.
    A missing currency means USD, the common case.
    """
    c = (currency or "USD").strip()
    if c == "GBp" or c.upper() == "GBX":   # pence -> pounds
        return 0.01
    if c.upper() == "GBP":                  # already pounds
        return 1.0
    if c.upper() == "USD":                  # dollars -> pounds via FX
        return fx_gbp_per_usd
    return (rates or {}).get(c.upper())


# --------------------------------------------------------------------------- #
# Upcoming-dividend calendar membership
# --------------------------------------------------------------------------- #

# When a dividend has gone ex but we have no announced pay date, keep it on the
# calendar for this many days (covers the typical ex->pay lag) so it doesn't
# vanish the moment it goes ex. A real pay_date, when known, takes precedence.
PENDING_PAYMENT_GRACE_DAYS = 45

# The ex->pay lag scales with cadence: a monthly payer is paid within ~3 weeks,
# so a 45-day window would leave last month's (already paid) dividend showing
# as "awaiting payment" alongside this month's.
_GRACE_DAYS_BY_FREQUENCY = {
    "monthly": 21, "quarterly": 45, "semiannual": 60, "annual": 60,
}
MAX_PENDING_GRACE_DAYS = max(_GRACE_DAYS_BY_FREQUENCY.values())


def pending_grace_days(frequency: str | None) -> int:
    """Grace window (days past ex) for a dividend with no announced pay date."""
    return _GRACE_DAYS_BY_FREQUENCY.get(frequency or "", PENDING_PAYMENT_GRACE_DAYS)


def upcoming_dividend_view(ex_date: str | None, pay_date: str | None,
                           today: date, window_days: int,
                           grace_days: int = PENDING_PAYMENT_GRACE_DAYS
                           ) -> tuple[bool, bool]:
    """Decide whether a non-received dividend belongs on the upcoming calendar.

    Returns ``(include, awaiting_payment)``.

    A dividend stays on the calendar until it is *paid*, not merely until it goes
    ex. Resolution date is the pay date when known, otherwise a grace window
    after the ex date. ``window_days`` caps how far ahead to look.
    ``awaiting_payment`` is True once the ex date has passed but the dividend is
    still pending (i.e. between ex and pay).
    """
    ex = _parse_date(ex_date)
    pay = _parse_date(pay_date)
    if ex is None and pay is None:
        return (False, False)

    # Still pending (not yet paid)?
    if pay is not None:
        still_pending = pay >= today
    else:  # no announced pay date: keep for a grace window past the ex date
        still_pending = ex is not None and ex >= (today - timedelta(days=grace_days))
    if not still_pending:
        return (False, False)  # already paid / too old to be pending

    # Forward window: skip dividends whose first event is beyond the horizon.
    lead = ex or pay
    if lead is not None and (lead - today).days > window_days:
        return (False, False)

    awaiting_payment = ex is not None and ex < today
    return (True, awaiting_payment)


# How far apart a received record and an announced dividend can be and still be
# the same payment. Yahoo revises ex-dates by a day or two, and brokers credit a
# few days either side of the official pay date.
_EX_MATCH_DAYS = 5
_PAY_MATCH_DAYS = 10
# Longest plausible ex-to-paid gap when no pay date was announced.
_MAX_PAY_LAG_DAYS = {"monthly": 35, "quarterly": 60, "semiannual": 75, "annual": 75}


def _record_distance(announced: dict, received: dict) -> int | None:
    """Days between a received record and an announced dividend, or None if they
    can't be the same payment."""
    ex, pay = _parse_date(announced.get("ex_date")), _parse_date(announced.get("pay_date"))
    rec_ex, rec_pay = _parse_date(received.get("ex_date")), _parse_date(received.get("pay_date"))
    if rec_ex is not None and ex is not None:
        gap = abs((rec_ex - ex).days)
        return gap if gap <= _EX_MATCH_DAYS else None
    if rec_pay is None:
        return None
    if pay is not None:
        gap = abs((rec_pay - pay).days)
        return gap if gap <= _PAY_MATCH_DAYS else None
    if ex is not None:
        lag = (rec_pay - ex).days
        return lag if 0 <= lag <= _MAX_PAY_LAG_DAYS.get(
            announced.get("frequency") or "", 60) else None
    return None


def recorded_dividend_ids(announced: list[dict], received: list[dict]) -> set:
    """Ids of one holding's announced dividends that already have a received
    record, so they are not offered again.

    An equal ex-date is a match. Records without one (typed into the form, or
    synced from a broker) are paired with the nearest payment, each record
    covering at most one, so a second dividend close by is still offered.
    """
    by_ex = {r["ex_date"] for r in received if r.get("ex_date")}
    done = {a["id"] for a in announced if a.get("ex_date") in by_ex}
    known_ex = {a.get("ex_date") for a in announced}
    loose = [r for r in received if r.get("ex_date") not in known_ex]
    pairs = sorted(
        (gap, i, a["id"])
        for i, r in enumerate(loose) for a in announced if a["id"] not in done
        for gap in [_record_distance(a, r)] if gap is not None)
    used: set[int] = set()
    for _, i, aid in pairs:
        if i not in used and aid not in done:
            used.add(i)
            done.add(aid)
    return done


def dividends_to_confirm(announced: list[dict], received: list[dict],
                         purchases: list[dict], sales: list[dict], today: date,
                         tracked_since: date | None = None) -> list[dict]:
    """One holding's past dividends that should have been paid but have no
    received record: the rows that have left the upcoming calendar. Each comes
    back with `shares`, the number held before its ex-date; dividends with no
    entitlement are left out.

    An undated purchase counts as always held, so it would claim decades of
    history. With one present, only dividends since `tracked_since` are listed.
    """
    if not purchases:
        return []
    undated = any(_parse_date(p.get("purchase_date")) is None for p in purchases)
    recorded = recorded_dividend_ids(announced, received)
    out = []
    for d in announced:
        ex, pay = _parse_date(d.get("ex_date")), _parse_date(d.get("pay_date"))
        on = ex or pay
        if on is None or on > today or d["id"] in recorded or d.get("dismissed"):
            continue
        if undated and tracked_since is not None and on < tracked_since:
            continue
        pending, _ = upcoming_dividend_view(
            d.get("ex_date"), d.get("pay_date"), today, 0,
            pending_grace_days(d.get("frequency")))
        shares = shares_held_before(purchases, sales, on, today)
        if not pending and shares > _DUST:
            out.append({**d, "shares": shares})
    return out


# --------------------------------------------------------------------------- #
# Cost basis
# --------------------------------------------------------------------------- #

def purchase_cost_gbp(purchase: dict, fx_gbp_per_usd: float) -> tuple[float, bool]:
    """Return (cost_in_gbp, fx_approximate) for one purchase tranche.

    Fees are assumed to already be in GBP and are added to the basis.
    """
    shares = float(purchase.get("shares") or 0)
    price = float(purchase.get("price_per_share") or 0)
    fees = float(purchase.get("fees") or 0)
    # Preserve case: pence ("GBp") differs from pounds ("GBP") only by case.
    currency = purchase.get("price_currency") or "GBP"
    approximate = False

    if currency.upper() == "USD":
        # USD buy: use the purchase-time FX rate if recorded, else the current
        # rate (flagged approximate). This path is FX-dependent by nature.
        rate = purchase.get("fx_rate")
        if rate is None:
            rate = fx_gbp_per_usd
            approximate = True
        cost = shares * price * float(rate)
    elif currency == "GBp" or currency.upper() == "GBX":
        # Bought in pence (UK convention): ÷100 to sterling. No FX applies.
        cost = shares * price * 0.01
    else:  # GBP (or any non-USD fallback): already sterling, no FX.
        cost = shares * price

    return cost + fees, approximate


def sale_proceeds_gbp(sale: dict, fx_gbp_per_usd: float) -> tuple[float, bool]:
    """Return (net_proceeds_in_gbp, fx_approximate) for one disposal.

    Selling fees are deducted from proceeds (they reduce the realised gain).
    Currency handling mirrors `purchase_cost_gbp`.
    """
    shares = float(sale.get("shares") or 0)
    price = float(sale.get("price_per_share") or 0)
    fees = float(sale.get("fees") or 0)
    currency = sale.get("price_currency") or "GBP"
    approximate = False

    if currency.upper() == "USD":
        rate = sale.get("fx_rate")
        if rate is None:
            rate = fx_gbp_per_usd
            approximate = True
        gross = shares * price * float(rate)
    elif currency == "GBp" or currency.upper() == "GBX":
        gross = shares * price * 0.01
    else:  # GBP
        gross = shares * price

    return gross - fees, approximate


# --------------------------------------------------------------------------- #
# Share matching: same-day, 30-day "bed & breakfast", then the Section 104 pool
# --------------------------------------------------------------------------- #

# TCGA 1992 s106A: a disposal is matched with shares acquired in the following
# 30 days before anything comes out of the pool.
BED_AND_BREAKFAST_DAYS = 30
_DUST = 1e-9


def _merge_same_day(items: list[dict]) -> list[dict]:
    """HMRC treats all acquisitions (or all disposals) on one day as a single
    transaction, so merge dated items per day. Undated items stay separate —
    they can't be date-matched."""
    by_day: dict[date, dict] = {}
    out: list[dict] = []
    for it in items:
        if it["date"] is None:
            out.append(dict(it))
        elif it["date"] in by_day:
            m = by_day[it["date"]]
            m["shares"] += it["shares"]
            m["amount"] += it["amount"]
            m["created_at"] = min(m["created_at"], it["created_at"])
        else:
            by_day[it["date"]] = dict(it)
    out.extend(by_day.values())
    for it in out:
        it["left"] = it["shares"]
    return out


def section104_pool(purchases: list[dict], sales: list[dict],
                    fx_gbp_per_usd: float) -> dict:
    """UK share matching for one holding, in HMRC's order:

      1. same-day rule — a disposal is matched first with shares bought that day;
      2. 30-day "bed & breakfast" rule — then with shares bought in the next 30
         days (earliest first; earlier disposals take priority);
      3. Section 104 pool — the remainder comes out of the weighted-average pool
         of all other acquisitions, in date order.

    Returns the remaining pool (`shares`/`cost_gbp`/`avg_cost_gbp_per_share`),
    total `invested_gbp` (every purchase's cost), `realised_gain_gbp`, one
    `realised_events` row per disposal day (for the tax table), and an
    `fx_approximate` flag.

    Undated purchases join the pool first. Undated sales (legacy rows — new
    sales require a date) count as the most recent events, so they always
    reduce the position rather than being dropped. A disposal larger than the
    shares held is clamped (you can't dispose of what you don't hold).
    """
    approximate = False
    buys, sells = [], []
    for p in purchases:
        cost, approx = purchase_cost_gbp(p, fx_gbp_per_usd)
        approximate = approximate or approx
        buys.append({"date": _parse_date(p.get("purchase_date")),
                     "created_at": p.get("created_at") or "",
                     "shares": float(p.get("shares") or 0), "amount": cost})
    for s in sales:
        proceeds, approx = sale_proceeds_gbp(s, fx_gbp_per_usd)
        approximate = approximate or approx
        sells.append({"date": _parse_date(s.get("sale_date")),
                      "created_at": s.get("created_at") or "",
                      "shares": float(s.get("shares") or 0), "amount": proceeds})
    invested = sum(b["amount"] for b in buys)

    acqs = [a for a in _merge_same_day(buys) if a["shares"] > 0]
    disps = [d for d in _merge_same_day(sells) if d["shares"] > 0]
    matched = {
        id(d): {"shares": 0.0, "proceeds": 0.0, "cost": 0.0, "open_dates": []}
        for d in disps
    }

    def _match(disp: dict, shares: float, cost: float,
               open_date: date | None = None) -> None:
        acc = matched[id(disp)]
        acc["shares"] += shares
        acc["proceeds"] += disp["amount"] * shares / disp["shares"]
        acc["cost"] += cost
        if open_date is not None:
            acc["open_dates"].append(open_date)
        disp["left"] -= shares

    def _match_acq(disp: dict, acq: dict) -> None:
        n = min(disp["left"], acq["left"])
        if n > _DUST:
            _match(disp, n, acq["amount"] * n / acq["shares"], acq["date"])
            acq["left"] -= n

    # 1. Same day.
    acq_by_day = {a["date"]: a for a in acqs if a["date"] is not None}
    for d in disps:
        if d["date"] in acq_by_day:
            _match_acq(d, acq_by_day[d["date"]])

    # 2. Bed & breakfast: acquisitions within 30 days after the disposal.
    dated_acqs = sorted((a for a in acqs if a["date"] is not None),
                        key=lambda a: a["date"])
    for d in sorted((x for x in disps if x["date"] is not None),
                    key=lambda x: x["date"]):
        horizon = d["date"] + timedelta(days=BED_AND_BREAKFAST_DAYS)
        for a in dated_acqs:
            if d["left"] <= _DUST:
                break
            if d["date"] < a["date"] <= horizon:
                _match_acq(d, a)

    # 3. Section 104 pool, in date order. On a shared date acquisitions join
    #    before disposals draw; undated buys sort first and undated sells last.
    events = ([(a["date"] or date.min, 0, a["created_at"], a) for a in acqs]
              + [(d["date"] or date.max, 1, d["created_at"], d) for d in disps])
    events.sort(key=lambda e: e[:3])
    pool_shares = pool_cost = 0.0
    pool_open_date: date | None = None
    for _, kind, _, ev in events:
        if ev["left"] <= _DUST:
            continue
        if kind == 0:  # acquisition: its unmatched remainder joins the pool
            if pool_shares <= _DUST or (pool_open_date is None and ev["date"] is not None):
                pool_open_date = ev["date"]
            pool_shares += ev["left"]
            pool_cost += ev["amount"] * ev["left"] / ev["shares"]
        elif pool_shares > _DUST:  # disposal: draw at the pool's average cost
            n = min(ev["left"], pool_shares)
            cost_removed = pool_cost * n / pool_shares
            _match(ev, n, cost_removed, pool_open_date)
            pool_shares -= n
            pool_cost -= cost_removed
            if pool_shares <= _DUST:
                pool_shares = pool_cost = 0.0
                pool_open_date = None

    realised = 0.0
    realised_events: list[dict] = []
    for d in sorted(disps, key=lambda x: (x["date"] or date.max, x["created_at"])):
        acc = matched[id(d)]
        if acc["shares"] <= _DUST:
            continue
        gain = acc["proceeds"] - acc["cost"]
        realised += gain
        close_dt = d["date"]
        open_dt = min(acc["open_dates"]) if acc["open_dates"] else None
        holding_days = (
            (close_dt - open_dt).days
            if (close_dt is not None and open_dt is not None and close_dt >= open_dt)
            else None
        )
        realised_events.append({
            "date": close_dt.isoformat() if close_dt else None,
            "open_date": open_dt.isoformat() if open_dt else None,
            "holding_days": holding_days,
            "shares": acc["shares"], "proceeds_gbp": acc["proceeds"],
            "cost_gbp": acc["cost"], "gain_gbp": gain,
            "gain_pct": _pct(gain, acc["cost"])})

    if pool_shares < _DUST:  # clamp float dust after a full disposal
        pool_shares = pool_cost = 0.0
    avg_cost = (pool_cost / pool_shares) if pool_shares > 0 else None
    return {
        "shares": pool_shares, "cost_gbp": pool_cost,
        "avg_cost_gbp_per_share": avg_cost, "invested_gbp": invested,
        "realised_gain_gbp": realised, "realised_events": realised_events,
        "fx_approximate": approximate,
    }


def position_open_date(purchases: list[dict], sales: list[dict]) -> date | None:
    """Opening date of the currently open position (after any prior full closes).

    Replays dated/undated buys and sells chronologically: when a buy opens a
    zero-share position, its date becomes the open date; a full disposal resets
    it so subsequent re-entries track from the new buy date.
    """
    events: list[tuple] = []
    for p in purchases:
        sh = float(p.get("shares") or 0)
        if sh <= 0:
            continue
        dt = _parse_date(p.get("purchase_date"))
        events.append((dt or date.min, 0, p.get("created_at") or "", dt, sh))
    for s in sales:
        sh = float(s.get("shares") or 0)
        if sh <= 0:
            continue
        dt = _parse_date(s.get("sale_date"))
        events.append((dt or date.max, 1, s.get("created_at") or "", dt, sh))

    held = 0.0
    opened: date | None = None
    for _, kind, _, raw_dt, sh in sorted(events, key=lambda e: e[:3]):
        if kind == 0:
            if held <= _DUST:
                opened = raw_dt
            held += sh
        else:
            held = max(0.0, held - sh)
            if held <= _DUST:
                held = 0.0
                opened = None
    return opened if held > _DUST else None


def restate_for_splits(trades: list[dict], splits: list[dict], date_key: str,
                       today: date) -> list[dict]:
    """Trades in today's shares: those before a split get its ratio in shares and the
    inverse in price, so what was paid stays the same. On the day itself a trade is
    already in new shares. An undated purchase counts as the earliest, an undated sale
    as the latest, as everywhere else."""
    steps = [(d, float(s["new_shares"]) / float(s["old_shares"])) for s in splits
             if (d := _parse_date(s.get("split_date"))) is not None and d <= today]
    if not steps:
        return trades
    out = []
    for t in trades:
        on = _parse_date(t.get(date_key))
        if on is None:
            on = date.min if date_key == "purchase_date" else date.max
        ratio = math.prod(r for d, r in steps if on < d)
        out.append(t if ratio == 1 else {
            **t, "shares": float(t.get("shares") or 0) * ratio,
            "price_per_share": float(t.get("price_per_share") or 0) / ratio})
    return out


def position_is_closed(purchases: list[dict], sales: list[dict]) -> bool:
    """True once everything bought has been sold. A holding with no purchases is
    a watch-list entry, not a closed position."""
    if not purchases:
        return False
    return (sum(float(p.get("shares") or 0) for p in purchases)
            - sum(float(s.get("shares") or 0) for s in sales)) <= _DUST


def shares_held_before(purchases: list[dict], sales: list[dict], on: date,
                       today: date) -> float:
    """Shares held at the close of the day before `on` — i.e. the shares
    entitled to a dividend that goes ex on `on`. Undated purchases count as
    always held; undated (legacy) sales are treated as happening `today`."""
    held = 0.0
    for p in purchases:
        if (_parse_date(p.get("purchase_date")) or date.min) < on:
            held += float(p.get("shares") or 0)
    for s in sales:
        if (_parse_date(s.get("sale_date")) or today) < on:
            held -= float(s.get("shares") or 0)
    return max(0.0, held)


def first_oversell(purchases: list[dict], sales: list[dict]) -> tuple | None:
    """Find the first sale that disposes of more shares than were held at the
    time. Returns (sale_date_or_None, shares_available) or None if the ledger is
    consistent. Same-day purchases count before same-day sales."""
    events = (
        [((_parse_date(p.get("purchase_date")) or date.min), 0,
          float(p.get("shares") or 0)) for p in purchases]
        + [((_parse_date(s.get("sale_date")) or date.max), 1,
            float(s.get("shares") or 0)) for s in sales])
    held = 0.0
    for d, kind, shares in sorted(events, key=lambda e: e[:2]):
        if kind == 0:
            held += shares
            continue
        if shares > held + _DUST:
            return (None if d == date.max else d, max(0.0, held))
        held -= shares
    return None


# --------------------------------------------------------------------------- #
# XIRR (money-weighted return) and UK tax year
# --------------------------------------------------------------------------- #

def _xnpv(rate: float, flows: list[tuple]) -> float:
    t0 = min(d for d, _ in flows)
    return sum(cf / (1.0 + rate) ** ((d - t0).days / 365.0) for d, cf in flows)


# Below this holding span, annualising a return is noise (a 1-day −1% move
# annualises to ≈ −97%), so XIRR is reported as unavailable.
MIN_XIRR_DAYS = 30


def xirr(flows: list[tuple]) -> float | None:
    """Money-weighted annual return (%) for [(date, amount)] cashflows via
    bisection. Returns None unless there are ≥2 dated flows spanning at least
    MIN_XIRR_DAYS, with both a negative (money in) and positive (money out/value)
    amount and a sign change bracketed in [-99.99%, +1000%].
    """
    flows = [(d, float(cf)) for d, cf in flows if d is not None and cf]
    if len(flows) < 2:
        return None
    if (max(d for d, _ in flows) - min(d for d, _ in flows)).days < MIN_XIRR_DAYS:
        return None  # too short a period to annualise meaningfully
    amounts = [cf for _, cf in flows]
    if not (any(a < 0 for a in amounts) and any(a > 0 for a in amounts)):
        return None
    try:
        return _xirr_bisect(flows)
    except (ZeroDivisionError, OverflowError):
        # Extreme spans (e.g. a typo'd 1900 purchase date) underflow
        # (1 + rate) ** years to zero. Report "unavailable", never crash.
        return None


def _xirr_bisect(flows: list[tuple]) -> float | None:
    lo, hi = -0.9999, 10.0
    f_lo, f_hi = _xnpv(lo, flows), _xnpv(hi, flows)
    if not (math.isfinite(f_lo) and math.isfinite(f_hi)):
        return None
    if f_lo == 0:
        return lo * 100.0
    if f_lo * f_hi > 0:
        return None  # no bracketed root in range
    for _ in range(200):
        mid = (lo + hi) / 2.0
        f_mid = _xnpv(mid, flows)
        if abs(f_mid) < 1e-7:
            return mid * 100.0
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return ((lo + hi) / 2.0) * 100.0


def tax_year_start(d: date) -> int:
    """UK tax year start year for a date (6 Apr – 5 Apr)."""
    return d.year if (d.month, d.day) >= (4, 6) else d.year - 1


def tax_year_label(start: int) -> str:
    return f"{start}/{str(start + 1)[-2:]}"


# No UK tax on income or gains inside these.
TAX_FREE_ACCOUNTS = ("ISA", "SIPP", "CASH_ISA")

# UK allowances by tax-year start (falls back to the latest known set).
_DIVIDEND_ALLOWANCE = {2022: 2000.0, 2023: 1000.0, 2024: 500.0, 2025: 500.0}
_CGT_ALLOWANCE = {2022: 12300.0, 2023: 6000.0, 2024: 3000.0, 2025: 3000.0}


def _allowance(table: dict, start: int) -> float:
    if start in table:
        return table[start]
    latest = max(table)
    return table[latest] if start >= latest else table[min(table)]


def _tax_year_rows(received_flows: list, realised_events: list, today: date,
                   withheld_flows: list | None = None,
                   interest_flows: list | None = None) -> list[dict]:
    """UK tax-year (6 Apr–5 Apr) summary of dividend income, interest and realised
    capital gains, with the year's allowances and taxable excess. Newest year first.
    Undated flows/events are excluded (can't be assigned).

    HMRC taxes a foreign dividend on the amount before the foreign tax, with that
    tax as a credit, so dividend income here is what was received plus what was
    withheld, and the withheld part is shown beside it."""
    years: dict[int, dict] = {}

    def _row(start: int) -> dict:
        return years.setdefault(start, {
            "dividend": 0.0, "withheld": 0.0, "interest": 0.0, "realised": 0.0})

    for key, flows in (("dividend", received_flows), ("withheld", withheld_flows or []),
                       ("interest", interest_flows or [])):
        for d, amt in flows:
            if d is not None and d <= today:
                _row(tax_year_start(d))[key] += float(amt or 0)
    for ev in realised_events:
        d = _parse_date(ev.get("date"))
        if d is None:
            continue
        _row(tax_year_start(d))["realised"] += float(ev.get("gain_gbp") or 0)

    out = []
    for start in sorted(years, reverse=True):
        r = years[start]
        r["dividend"] += r["withheld"]
        div_allow = _allowance(_DIVIDEND_ALLOWANCE, start)
        cgt_allow = _allowance(_CGT_ALLOWANCE, start)
        out.append({
            "tax_year": tax_year_label(start),
            "dividend_income_gbp": _round(r["dividend"], 2),
            "foreign_tax_gbp": _round(r["withheld"], 2),
            "interest_gbp": _round(r["interest"], 2),
            "dividend_allowance_gbp": div_allow,
            "taxable_dividend_gbp": _round(max(0.0, r["dividend"] - div_allow), 2),
            "realised_gain_gbp": _round(r["realised"], 2),
            "cgt_allowance_gbp": cgt_allow,
            "taxable_gain_gbp": _round(max(0.0, r["realised"] - cgt_allow), 2),
        })
    return out


# --------------------------------------------------------------------------- #
# Dividend income
# --------------------------------------------------------------------------- #

DEFAULT_US_WITHHOLDING_PCT = 15.0


def pays_us_tax(holding: dict, market: dict | None = None) -> bool:
    """Whether the US taxes this holding's dividends before they are paid: the
    company is based there, wherever its shares are listed. With no country known,
    a dollar share with no exchange suffix is taken to be American."""
    country = (market or {}).get("country") or holding.get("country")
    if country:
        return country.strip().lower() in ("united states", "usa", "us")
    currency = (market or {}).get("currency") or holding.get("currency")
    return currency == "USD" and "." not in (holding.get("ticker") or "")


def withholding_pct(holding: dict, market: dict | None = None,
                    us_pct: float | None = None) -> float:
    """Tax taken from this holding's dividends before they reach the account, in %.

    The holding's own setting wins. Otherwise US companies pay the US treaty rate
    (15% with a W-8BEN form, 30% without), in an ISA as much as outside one: the US
    doesn't recognise ISAs. It does recognise pensions, so a SIPP pays none. Other
    countries are taken as 0 unless set on the holding."""
    own = _to_float(holding.get("withholding_pct"))
    if own is not None:
        return min(max(own, 0.0), 100.0)
    if holding.get("account_type") == "SIPP" or not pays_us_tax(holding, market):
        return 0.0
    rate = DEFAULT_US_WITHHOLDING_PCT if us_pct is None else us_pct
    return min(max(rate, 0.0), 100.0)


def looks_before_tax(amount_gbp: float, gross_gbp: float, tax_pct: float) -> bool:
    """True if a recorded payment is closer to the amount before tax than after it,
    so the tax was probably never taken off."""
    if gross_gbp <= 0 or tax_pct <= 0:
        return False
    return amount_gbp > gross_gbp * (1 - tax_pct / 200)


def _withheld_gbp(div: dict, net_gbp: float, tax_pct: float) -> float:
    """Tax taken before a received dividend was paid: as recorded, else estimated."""
    known = _to_float(div.get("tax_withheld_gbp"))
    if known is not None:
        return known
    return net_gbp * tax_pct / (100 - tax_pct) if 0 < tax_pct < 100 else 0.0


def _received_income_gbp(div: dict, entitled_shares: float, fx_gbp_per_usd: float,
                         default_currency: str = "USD",
                         rates: dict[str, float] | None = None,
                         tax_pct: float = 0.0) -> float:
    """GBP that reached the account from a single received dividend row.

    Prefers the user-entered actual GBP amount. Otherwise converts
    `amount_per_share` from its native currency (the row's own `currency`,
    falling back to the holding's quote currency) into GBP, using the recorded
    `shares_at_record` or else `entitled_shares` (see `_entitled_shares`), and
    takes off `tax_pct`, as an amount per share is always quoted before tax.
    """
    received = div.get("amount_received_gbp")
    if received is not None:
        return float(received)
    aps = div.get("amount_per_share")
    if aps is None:
        return 0.0
    shares = div.get("shares_at_record")
    shares = float(shares) if shares is not None else entitled_shares
    factor = gbp_conversion_factor(div.get("currency") or default_currency,
                                   fx_gbp_per_usd, rates)
    return float(aps) * shares * (factor or 0.0) * (1 - tax_pct / 100)


def _entitled_shares(div: dict, purchases: list[dict], sales: list[dict],
                     today: date) -> float:
    """Shares that earned a dividend: those held before its ex-date (else pay
    date). An undated row falls back to the current position. Using the ledger
    (not today's share count) keeps past income intact after a later sale."""
    on = _parse_date(div.get("ex_date")) or _parse_date(div.get("pay_date"))
    return shares_held_before(purchases, sales, on or today + timedelta(days=1),
                              today)


def _dividend_row_date(div: dict) -> date | None:
    """Cash-flow date for windowing: pay date if known, else ex-date."""
    return _parse_date(div.get("pay_date")) or _parse_date(div.get("ex_date"))


def _not_future(div: dict, today: date) -> bool:
    """True unless the dividend's cash-flow date is after `today`.

    Undated rows are treated as past (they count toward all-time income but
    cannot be windowed).
    """
    row_date = _dividend_row_date(div)
    return row_date is None or row_date <= today


# --------------------------------------------------------------------------- #
# Alert state machine (CLAUDE.md §7)
# --------------------------------------------------------------------------- #

def alert_state(price_usd: float | None, target: float | None,
                stop: float | None, threshold_pct: float) -> str:
    if price_usd is None:
        return "none"
    thr = (threshold_pct or 0) / 100.0
    # Breaches take priority over "approaching".
    if stop is not None and price_usd <= stop:
        return "stop_breached"
    if target is not None and price_usd >= target:
        return "target_hit"
    if target is not None and price_usd >= target * (1 - thr):
        return "approaching_target"
    if stop is not None and price_usd <= stop * (1 + thr):
        return "approaching_stop"
    return "none"


# --------------------------------------------------------------------------- #
# Per-holding computation
# --------------------------------------------------------------------------- #

def compute_holding(holding: dict, purchases: list[dict], dividends: list[dict],
                    market: dict, fx_gbp_per_usd: float, benchmarks: dict,
                    today: date | None = None,
                    sales: list[dict] | None = None,
                    rates: dict[str, float] | None = None,
                    us_tax_pct: float | None = None) -> dict:
    """Compute one holding's figures. `market` is that ticker's market dict:
        {price_usd, name, annual_dividend_usd, annual_dividend_source, stale}
    Dividend income and yields are after any foreign tax (see withholding_pct).
    """
    today = today or datetime.now(timezone.utc).date()
    sales = sales or []

    # The live quote currency drives every native->GBP conversion below. Prefer
    # the currency reported with the live quote, fall back to the stored one
    # (used when the quote is unavailable/stale), default USD.
    quote_currency = market.get("currency") or holding.get("currency") or "USD"
    price_factor = gbp_conversion_factor(quote_currency, fx_gbp_per_usd, rates)
    tax_pct = withholding_pct(holding, market, us_tax_pct)

    # Weighted-average (Section 104) pool over purchases + disposals gives the
    # remaining position, its cost basis, and realised gains.
    pool = section104_pool(purchases, sales, fx_gbp_per_usd)
    shares = pool["shares"]
    cost_gbp = pool["cost_gbp"]
    avg_cost_gbp_per_share = pool["avg_cost_gbp_per_share"]
    fx_approximate = pool["fx_approximate"]
    realised_gain_gbp = pool["realised_gain_gbp"]
    invested_gbp = pool["invested_gbp"]

    price_usd = _to_float(market.get("price_usd"))
    if price_usd is not None and not math.isfinite(price_usd):
        price_usd = None
    current_value_usd: float | None
    current_value_gbp: float | None
    if shares <= _DUST:
        # Nothing held is worth nothing, with or without a quote: a sold (and
        # perhaps delisted) ticker must not leave the totals "incomplete".
        current_value_usd = current_value_gbp = 0.0
    else:
        current_value_usd = shares * price_usd if price_usd is not None else None
        current_value_gbp = (
            current_value_usd * price_factor
            if current_value_usd is not None and price_factor is not None else None)

    # Unrealised gain on the remaining position.
    price_gain_gbp = (current_value_gbp - cost_gbp
                      if current_value_gbp is not None else None)
    price_gain_pct = _pct(price_gain_gbp, cost_gbp)

    # Received dividends (all-time for the per-holding figure). A "received"
    # cash flow cannot be in the future, so future-dated rows are excluded to
    # stay consistent with the 30d/12m/all-time windows in the summary.
    received = [d for d in dividends
                if d.get("status") == "received" and _not_future(d, today)]
    received_flows = [
        (_dividend_row_date(d), _received_income_gbp(
            d, _entitled_shares(d, purchases, sales, today), fx_gbp_per_usd,
            quote_currency, rates, tax_pct))
        for d in received]
    dividends_received_gbp = sum(v for _, v in received_flows)
    withheld_flows = [(when, _withheld_gbp(d, v, tax_pct))
                      for d, (when, v) in zip(received, received_flows, strict=True)]

    # Total return blends unrealised gain on the remaining position, realised
    # gains from disposals, and dividends — measured against capital invested.
    unrealised = price_gain_gbp if price_gain_gbp is not None else 0.0
    has_return = (price_gain_gbp is not None or realised_gain_gbp
                  or dividends_received_gbp)
    total_return_gbp = (
        unrealised + realised_gain_gbp + dividends_received_gbp
    ) if has_return else None
    total_return_pct = _pct(total_return_gbp, invested_gbp)

    # Money-weighted return (XIRR) over this holding's cashflows. It needs every
    # trade dated: an undated buy would drop out of the flows while its shares
    # still count in today's value, wildly inflating the result. An open position
    # with no price is the reverse: its cost would count but not its value. Such
    # holdings report no XIRR and are left out of the portfolio XIRR.
    xirr_complete = (
        current_value_gbp is not None
        and all(_parse_date(p.get("purchase_date")) for p in purchases)
        and all(_parse_date(s.get("sale_date")) for s in sales))
    flows: list[tuple] = []
    if xirr_complete:
        for p in purchases:
            c, _ = purchase_cost_gbp(p, fx_gbp_per_usd)
            flows.append((_parse_date(p.get("purchase_date")), -c))
        for s in sales:
            pr, _ = sale_proceeds_gbp(s, fx_gbp_per_usd)
            flows.append((_parse_date(s.get("sale_date")), pr))
        flows.extend(f for f in received_flows if f[0] is not None)
        if current_value_gbp:
            flows.append((today, current_value_gbp))
    xirr_pct = xirr(flows)

    # Projected forward annual income + yields.
    # annual_dividend_usd is a per-share figure in the *quote* currency (the key
    # name predates multi-currency support; kept for payload stability).
    annual_div_usd = market.get("annual_dividend_usd")
    projected_gross_gbp = (
        annual_div_usd * shares * price_factor
        if (annual_div_usd is not None and price_factor is not None
            and shares > 0) else None)
    projected_annual_income_gbp = (
        projected_gross_gbp * (1 - tax_pct / 100)
        if projected_gross_gbp is not None else None)
    yield_on_cost_pct = _pct(projected_annual_income_gbp, cost_gbp)
    yield_on_value_pct = _pct(projected_annual_income_gbp, current_value_gbp)

    mortgage = _to_float(benchmarks.get("mortgage_pct"))
    isa = _to_float(benchmarks.get("isa_pct"))
    beats_mortgage = (yield_on_cost_pct is not None and mortgage is not None
                      and yield_on_cost_pct >= mortgage)
    beats_isa = (yield_on_cost_pct is not None and isa is not None
                 and yield_on_cost_pct >= isa)

    # Distinguish an explicit 0 (no "approaching" band) from a missing value.
    threshold = holding.get("alert_threshold_pct")
    threshold = 5.0 if threshold is None else threshold
    target_val = _to_float(holding.get("target_price"))
    stop_val = _to_float(holding.get("stop_loss"))
    # Targets on a position that has been sold are history, not alerts.
    closed = position_is_closed(purchases, sales)
    if closed:
        target_val = stop_val = None
    state = alert_state(price_usd, target_val, stop_val, threshold)

    open_dt = position_open_date(purchases, sales)
    is_open = shares > _DUST
    days_held = (
        max(0, (today - open_dt).days)
        if (is_open and open_dt is not None) else None
    )
    target_distance_pct = (
        _round(_pct(target_val - price_usd, price_usd), 2)
        if (price_usd is not None and price_usd > 0 and target_val is not None)
        else None
    )
    stop_distance_pct = (
        _round(_pct(price_usd - stop_val, price_usd), 2)
        if (price_usd is not None and price_usd > 0 and stop_val is not None)
        else None
    )
    range_position_pct = (
        _round((price_usd - stop_val) / (target_val - stop_val) * 100.0, 1)
        if (price_usd is not None and target_val is not None
            and stop_val is not None and target_val > stop_val)
        else None
    )

    return {
        "id": holding.get("id"),
        "ticker": holding.get("ticker"),
        "name": holding.get("name") or market.get("name"),
        "sector": holding.get("sector") or market.get("sector"),
        "account_type": holding.get("account_type"),
        "book": holding.get("book") or "dividend",
        "currency": holding.get("currency") or "USD",
        "quote_currency": quote_currency,   # native currency of the live quote
        "shares": _round(shares, 4),
        "avg_cost_gbp_per_share": _round(avg_cost_gbp_per_share, 4),
        "cost_gbp": _round(cost_gbp, 2),
        "current_price_usd": _round(price_usd, 4),
        "current_price_source": market.get("price_source"),
        "annual_dividend_source": market.get("annual_dividend_source"),
        "price_stale": bool(market.get("stale")),
        "price_as_of": market.get("price_as_of"),  # when Yahoo was last asked
        "current_value_usd": _round(current_value_usd, 2),
        "current_value_gbp": _round(current_value_gbp, 2),
        "price_gain_gbp": _round(price_gain_gbp, 2),
        "price_gain_pct": _round(price_gain_pct, 2),
        "dividends_received_gbp": _round(dividends_received_gbp, 2),
        "realised_gain_gbp": _round(realised_gain_gbp, 2),
        "total_return_gbp": _round(total_return_gbp, 2),
        "total_return_pct": _round(total_return_pct, 2),
        "xirr_pct": _round(xirr_pct, 2),
        "withholding_pct": _round(tax_pct, 2),
        "projected_annual_income_gbp": _round(projected_annual_income_gbp, 2),
        "projected_gross_income_gbp": _round(projected_gross_gbp, 2),
        "yield_on_cost_pct": _round(yield_on_cost_pct, 2),
        "yield_on_value_pct": _round(yield_on_value_pct, 2),
        "beats_mortgage": beats_mortgage,
        "beats_isa": beats_isa,
        "allocation_pct": None,  # filled in by compute_portfolio (needs total)
        "target_price": holding.get("target_price"),
        "stop_loss": holding.get("stop_loss"),
        "alert_threshold_pct": threshold,
        "alert_state": state,
        "target_distance_pct": target_distance_pct,
        "stop_distance_pct": stop_distance_pct,
        "range_position_pct": range_position_pct,
        "opened_date": open_dt.isoformat() if (is_open and open_dt is not None) else None,
        "days_held": days_held,
        "closed_trades_count": len(pool["realised_events"]),
        "fx_approximate": fx_approximate,
        # internal unrounded working values, summed once at the portfolio level
        # (round once at the boundary) and dropped before serialisation.
        "_current_value_gbp_raw": current_value_gbp,
        "_cost_gbp_raw": cost_gbp,
        "_dividends_received_gbp_raw": dividends_received_gbp,
        "_projected_annual_income_gbp_raw": projected_annual_income_gbp,
        "_projected_gross_gbp_raw": projected_gross_gbp,
        "_withheld_flows": withheld_flows,
        "_realised_gain_gbp_raw": realised_gain_gbp,
        "_invested_gbp_raw": invested_gbp,
        "_realised_events": pool["realised_events"],
        "_received_flows": received_flows,
        "_cashflows": flows,
        "_xirr_complete": xirr_complete,
    }


def _to_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Income windows (portfolio-level)
# --------------------------------------------------------------------------- #

def _income_windows(received_flows: list[tuple], today: date) -> dict:
    """30d / 12m / all-time received income from the per-holding received
    flows, so the summary always agrees with the per-holding figures. Undated
    rows count all-time but can't be windowed; future rows were already
    excluded when the flows were built."""
    cutoff_30 = today - timedelta(days=30)
    cutoff_365 = today - timedelta(days=365)
    income_30d = income_12m = income_all = 0.0

    for row_date, value in received_flows:
        income_all += value
        if row_date is None:
            continue
        if row_date >= cutoff_30:
            income_30d += value
        if row_date >= cutoff_365:
            income_12m += value

    return {
        "income_30d_gbp": _round(income_30d, 2),
        "income_12m_gbp": _round(income_12m, 2),
        "income_all_time_gbp": _round(income_all, 2),
    }


# --------------------------------------------------------------------------- #
# Whole-portfolio computation
# --------------------------------------------------------------------------- #

def _price_ages(computed: list[dict]) -> tuple[str | None, list[dict]]:
    """(when the prices were fetched, [{ticker, as_of}] for those Yahoo didn't renew).
    The first is the oldest of the up-to-date prices, or the newest if none is."""
    ages = {c["ticker"]: (c["price_stale"], c["price_as_of"]) for c in computed
            if c["shares"] and c["current_price_usd"] is not None and c["price_as_of"]}
    fresh = [when for stale, when in ages.values() if not stale]
    old = [{"ticker": t, "as_of": when} for t, (stale, when) in sorted(ages.items()) if stale]
    newest_old = max((r["as_of"] for r in old), default=None)
    return (min(fresh) if fresh else newest_old), old


def compute_portfolio(holdings: list[dict], purchases_by_holding: dict,
                      dividends_by_holding: dict, market_by_ticker: dict,
                      fx: dict, settings: dict,
                      today: date | None = None,
                      sales_by_holding: dict | None = None,
                      interest: list[dict] | None = None) -> dict:
    """Top-level entry point. Returns {summary, holdings, benchmarks,
    sector_allocation, tax_years}. `interest` (cash_interest rows) only feeds the
    tax years: cash belongs to an account, not to a holding."""
    today = today or datetime.now(timezone.utc).date()
    sales_by_holding = sales_by_holding or {}
    fx_rate = float(fx.get("gbp_per_usd") or 0)
    rates = fx.get("rates") or {}
    fx_stale = bool(fx.get("stale"))

    benchmarks = {
        "mortgage_pct": _to_float(settings.get("benchmark_mortgage")) or 0.0,
        "isa_pct": _to_float(settings.get("benchmark_isa")) or 0.0,
    }

    us_tax_pct = _to_float(settings.get("us_withholding_pct"))
    computed = []
    for h in holdings:
        hid = h.get("id")
        ticker = (h.get("ticker") or "").upper()
        market = market_by_ticker.get(ticker, {})
        computed.append(compute_holding(
            h,
            purchases_by_holding.get(hid, []),
            dividends_by_holding.get(hid, []),
            market, fx_rate, benchmarks, today,
            sales=sales_by_holding.get(hid, []), rates=rates,
            us_tax_pct=us_tax_pct,
        ))

    # Hold prices for some tickers may be unavailable (yfinance down, brand-new
    # ticker). To avoid fabricating a fake loss, derive price-gain/return over
    # only the *priced* subset so the value and cost sides cover the same
    # holdings. total_cost_gbp stays the all-holdings cost for display.
    priced = [c for c in computed if c["_current_value_gbp_raw"] is not None]
    total_value = sum(c["_current_value_gbp_raw"] for c in priced)
    priced_cost = sum(c["_cost_gbp_raw"] for c in priced)
    total_cost = sum(c["_cost_gbp_raw"] for c in computed)
    prices_stale = any(c["price_stale"] for c in computed)
    unpriced = [c["ticker"] for c in computed if c["_current_value_gbp_raw"] is None]

    # Numerators must match their denominators' holding set: price-gain/return
    # percentages are over the PRICED subset (value side), so their dividend and
    # projected-income numerators use priced holdings too. The standalone
    # all-time income figure legitimately covers every holding.
    received_all_time = sum(c["_dividends_received_gbp_raw"] for c in computed)
    projected_all = sum((c["_projected_annual_income_gbp_raw"] or 0) for c in computed)
    projected_gross = sum((c["_projected_gross_gbp_raw"] or 0) for c in computed)
    projected_priced = sum((c["_projected_annual_income_gbp_raw"] or 0) for c in priced)
    realised_all = sum(c["_realised_gain_gbp_raw"] for c in computed)
    invested_all = sum(c["_invested_gbp_raw"] for c in computed)

    # Collect flows/events for tax-year and portfolio XIRR before dropping them.
    # ISAs and pensions are free of UK tax, so only GIA holdings feed the UK
    # tax-year estimate.
    all_received_flows = [f for c in computed for f in c["_received_flows"]]
    all_realised_events = [ev for c in computed for ev in c["_realised_events"]]
    closed_count = len(all_realised_events)
    winning_trades = sum(1 for ev in all_realised_events if ev["gain_gbp"] > _DUST)
    losing_trades = sum(1 for ev in all_realised_events if ev["gain_gbp"] < -_DUST)
    win_rate_pct = (
        _round((winning_trades / closed_count) * 100.0, 1)
        if closed_count > 0 else None
    )
    taxable = [c for c in computed if c.get("account_type") not in TAX_FREE_ACCOUNTS]
    taxable_realised_events = [ev for c in taxable for ev in c["_realised_events"]]
    taxable_received_flows = [f for c in taxable for f in c["_received_flows"]]
    taxable_withheld_flows = [f for c in taxable for f in c["_withheld_flows"]]
    taxable_interest = [(_parse_date(i.get("paid_date")), i.get("amount_gbp"))
                        for i in interest or []
                        if i.get("account_type") not in TAX_FREE_ACCOUNTS]
    portfolio_flows = [f for c in computed for f in c["_cashflows"]]
    xirr_excluded = [c["ticker"] for c in computed if not c["_xirr_complete"]]

    # Allocation pass (over priced value; unpriced holdings get None). Also drop
    # the internal raw/working fields before serialisation.
    for c in computed:
        v = c.pop("_current_value_gbp_raw")
        for k in ("_cost_gbp_raw", "_dividends_received_gbp_raw",
                  "_projected_annual_income_gbp_raw", "_realised_gain_gbp_raw",
                  "_projected_gross_gbp_raw", "_withheld_flows",
                  "_invested_gbp_raw", "_realised_events", "_received_flows",
                  "_cashflows", "_xirr_complete"):
            c.pop(k, None)
        c["allocation_pct"] = (
            _round(_pct(v, total_value), 2) if (total_value and v is not None) else None)

    # Unrealised gain covers the priced subset; realised gains and dividends are
    # complete (cash, price-independent). Return % is over capital invested.
    price_gain = total_value - priced_cost
    total_return = price_gain + realised_all + received_all_time
    portfolio_xirr = xirr(portfolio_flows)
    tax_years = _tax_year_rows(taxable_received_flows, taxable_realised_events,
                               today, taxable_withheld_flows, taxable_interest)

    # Sector allocation (priced holdings, grouped; unknown sector bucketed) and
    # concentration warnings (single holding or sector over the thresholds).
    sector_totals: dict[str, float] = {}
    for c in computed:
        v = c.get("current_value_gbp")
        if not v:  # unpriced, or sold
            continue
        sector_totals[c.get("sector") or "Unknown"] = (
            sector_totals.get(c.get("sector") or "Unknown", 0.0) + v)
    sector_allocation = [
        {"sector": s, "value_gbp": _round(v, 2),
         "pct": _round(_pct(v, total_value), 2) if total_value else None}
        for s, v in sorted(sector_totals.items(), key=lambda kv: kv[1], reverse=True)
    ]
    warnings = []
    by_ticker: dict[str, float] = {}  # one company, whichever accounts it is in
    for c in computed:
        by_ticker[c["ticker"]] = by_ticker.get(c["ticker"], 0.0) + (c.get("current_value_gbp") or 0.0)
    for ticker, v in by_ticker.items():
        share = _round(_pct(v, total_value), 2) if total_value else None
        if share is not None and share >= HOLDING_CONCENTRATION_PCT:
            warnings.append({"type": "holding", "label": ticker, "pct": share})
    for row in sector_allocation:
        if (row["sector"] != "Unknown" and row["pct"] is not None
                and row["pct"] >= SECTOR_CONCENTRATION_PCT):
            warnings.append({"type": "sector", "label": row["sector"],
                             "pct": row["pct"]})

    windows = _income_windows(all_received_flows, today)
    prices_as_of, stale_prices = _price_ages(computed)

    summary = {
        "total_value_gbp": _round(total_value, 2),
        "total_cost_gbp": _round(total_cost, 2),
        "total_invested_gbp": _round(invested_all, 2),
        "price_gain_gbp": _round(price_gain, 2),
        "price_gain_pct": _round(_pct(price_gain, priced_cost), 2),
        "realised_gain_gbp": _round(realised_all, 2),
        "closed_trades_count": closed_count,
        "winning_trades": winning_trades,
        "losing_trades": losing_trades,
        "win_rate_pct": win_rate_pct,
        "dividends_received_gbp_all_time": _round(received_all_time, 2),
        "total_return_gbp": _round(total_return, 2),
        "total_return_pct": _round(_pct(total_return, invested_all), 2),
        "xirr_pct": _round(portfolio_xirr, 2),
        # holdings with an undated trade or no current price
        "xirr_excluded_tickers": xirr_excluded,
        "projected_annual_income_gbp": _round(projected_all, 2),
        "projected_gross_income_gbp": _round(projected_gross, 2),
        "projected_withheld_gbp": _round(projected_gross - projected_all, 2),
        "blended_yield_on_cost_pct": _round(_pct(projected_all, total_cost), 2),
        "blended_yield_on_value_pct": _round(_pct(projected_priced, total_value), 2),
        "fx_gbp_per_usd": _round(fx_rate, 6),
        "fx_stale": fx_stale,
        # True when no live or cached FX existed and a hard-coded rate was used.
        "fx_fallback": bool(fx.get("fallback")),
        "prices_stale": prices_stale,
        "prices_as_of": prices_as_of,
        "stale_prices": stale_prices,
        "values_incomplete": bool(unpriced),
        "unpriced_tickers": unpriced,
        "concentration_warnings": warnings,
        "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **windows,
    }

    return {"summary": summary, "holdings": computed, "benchmarks": benchmarks,
            "sector_allocation": sector_allocation, "tax_years": tax_years}


def _timeframe_start_date(tf: str, today: date) -> date | None:
    """Return the inclusive cutoff start date for a realised P&L timeframe."""
    if tf == "month":
        return date(today.year, today.month, 1)
    if tf == "30d":
        return today - timedelta(days=30)
    if tf == "90d":
        return today - timedelta(days=90)
    if tf == "ytd":
        return date(today.year, 1, 1)
    if tf == "tax_year":
        return date(tax_year_start(today), 4, 6)
    if tf == "1y":
        return today - timedelta(days=365)
    return None


def _empty_realised_bucket() -> dict[str, float]:
    return {
        "closed": 0.0,
        "win": 0.0,
        "loss": 0.0,
        "stock": 0.0,
        "div": 0.0,
        "interest": 0.0,
        "cost": 0.0,
        "proceeds": 0.0,
    }


def _record_sale_in_bucket(
    bucket: dict[str, float], gain: float, cost: float, proceeds: float
) -> None:
    bucket["closed"] += 1
    if gain > _DUST:
        bucket["win"] += 1
    elif gain < -_DUST:
        bucket["loss"] += 1
    bucket["stock"] += gain
    bucket["cost"] += cost
    bucket["proceeds"] += proceeds


def _record_income_in_bucket(bucket: dict[str, float], kind: str, amt: float) -> None:
    """`kind` is "div" or "interest"."""
    bucket[kind] += amt


def _format_realised_bucket(bucket: dict[str, float]) -> dict:
    closed = int(bucket["closed"])
    winning = int(bucket["win"])
    losing = int(bucket["loss"])
    stock = float(bucket["stock"])
    div = float(bucket["div"])
    interest = float(bucket["interest"])
    return {
        "closed_trades_count": closed,
        "winning_trades": winning,
        "losing_trades": losing,
        "win_rate_pct": _round((winning / closed) * 100.0, 1) if closed > 0 else None,
        "realised_stock_gain_gbp": _round(stock, 2),
        "realised_dividends_gbp": _round(div, 2),
        "interest_gbp": _round(interest, 2),
        "total_realised_gbp": _round(stock + div + interest, 2),
        "cost_gbp": _round(float(bucket["cost"]), 2),
        "proceeds_gbp": _round(float(bucket["proceeds"]), 2),
    }


def compute_realised_series(
    holdings: list[dict],
    purchases_by_holding: dict,
    sales_by_holding: dict,
    dividends_by_holding: dict,
    fx_gbp_per_usd: float,
    *,
    book: str = "all",
    timeframe: str = "all",
    today: date | None = None,
    rates: dict[str, float] | None = None,
    us_tax_pct: float | None = None,
    interest: list[dict] | None = None,
) -> dict:
    """Chronological cumulative money made (stock disposals, received dividends and
    interest on cash) and closed-trades ledger, filterable by `book` and `timeframe`.
    Interest belongs to an account's cash rather than to a book, so it is counted
    only when `book` is "all".

    UK share matching (`section104_pool`) always runs over each holding's full
    chronological purchase/sale ledger before filtering events to the requested
    timeframe so cost basis and B&B matching are always exact.
    """
    today = today or datetime.now(timezone.utc).date()
    book_norm = (book or "all").strip().lower()
    if book_norm not in ("swing", "dividend", "all"):
        book_norm = "all"
    tf_norm = (timeframe or "all").strip().lower()
    if tf_norm not in ("month", "30d", "90d", "ytd", "tax_year", "1y", "all"):
        tf_norm = "all"

    start_date = _timeframe_start_date(tf_norm, today)

    filtered_holdings = [
        h for h in holdings
        if book_norm == "all" or (h.get("book") or "dividend") == book_norm
    ]

    daily_stock: dict[date, float] = {}
    daily_div: dict[date, float] = {}
    daily_interest: dict[date, float] = {}
    all_interest: list[tuple[date | None, float]] = []
    month_buckets: dict[str, dict[str, float]] = {}
    year_buckets: dict[str, dict[str, float]] = {}
    all_book_sales: list[tuple[date | None, float, float, float]] = []
    all_book_divs: list[tuple[date | None, float]] = []
    closed_trades: list[dict] = []
    received_dividends: list[dict] = []
    by_ticker: list[dict] = []
    raw_gains: list[float] = []
    total_stock_gain = 0.0
    total_dividends = 0.0
    total_withheld = 0.0
    total_interest = 0.0
    interest_count = 0
    total_cost = 0.0
    total_proceeds = 0.0

    for h in filtered_holdings:
        hid = h.get("id")
        h_book = h.get("book") or "dividend"
        ticker = h.get("ticker")
        purchases = purchases_by_holding.get(hid, [])
        sales = sales_by_holding.get(hid, [])
        divs = dividends_by_holding.get(hid, [])

        h_stock_gain = 0.0
        h_closed_count = 0
        h_div_total = 0.0
        h_div_count = 0

        pool = section104_pool(purchases, sales, fx_gbp_per_usd)
        for ev in pool["realised_events"]:
            ev_dt = _parse_date(ev.get("date"))
            gain = float(ev.get("gain_gbp") or 0.0)
            cost = float(ev.get("cost_gbp") or 0.0)
            proceeds = float(ev.get("proceeds_gbp") or 0.0)
            all_book_sales.append((ev_dt, gain, cost, proceeds))
            if start_date is not None and (
                ev_dt is None or ev_dt < start_date or ev_dt > today
            ):
                continue
            raw_gains.append(gain)
            total_stock_gain += gain
            total_cost += cost
            total_proceeds += proceeds
            h_stock_gain += gain
            h_closed_count += 1
            if ev_dt is not None:
                daily_stock[ev_dt] = daily_stock.get(ev_dt, 0.0) + gain
                m_key = f"{ev_dt.year:04d}-{ev_dt.month:02d}"
                y_key = f"{ev_dt.year:04d}"
                _record_sale_in_bucket(
                    month_buckets.setdefault(m_key, _empty_realised_bucket()),
                    gain, cost, proceeds,
                )
                _record_sale_in_bucket(
                    year_buckets.setdefault(y_key, _empty_realised_bucket()),
                    gain, cost, proceeds,
                )
            closed_trades.append({
                "holding_id": hid,
                "ticker": ticker,
                "account_type": h.get("account_type"),
                "book": h_book,
                "open_date": ev.get("open_date"),
                "close_date": ev.get("date"),
                "shares": _round(ev.get("shares"), 4),
                "cost_gbp": _round(cost, 2),
                "proceeds_gbp": _round(proceeds, 2),
                "realised_pnl_gbp": _round(gain, 2),
                "realised_pnl_pct": _round(ev.get("gain_pct"), 2),
                "holding_days": ev.get("holding_days"),
            })

        default_cur = h.get("currency") or "USD"
        tax_pct = withholding_pct(h, None, us_tax_pct)
        for d in divs:
            if d.get("status") != "received" or not _not_future(d, today):
                continue
            div_dt = _dividend_row_date(d)
            entitled = _entitled_shares(d, purchases, sales, today)
            raw_rec_shares = d.get("shares_at_record")
            shares_used = float(raw_rec_shares) if raw_rec_shares is not None else entitled
            amt = _received_income_gbp(
                d,
                entitled,
                fx_gbp_per_usd,
                default_cur,
                rates,
                tax_pct,
            )
            withheld = _withheld_gbp(d, amt, tax_pct)
            all_book_divs.append((div_dt, amt))
            if start_date is not None and (
                div_dt is None or div_dt < start_date or div_dt > today
            ):
                continue
            total_dividends += amt
            total_withheld += withheld
            h_div_total += amt
            h_div_count += 1
            if div_dt is not None:
                daily_div[div_dt] = daily_div.get(div_dt, 0.0) + amt
                m_key = f"{div_dt.year:04d}-{div_dt.month:02d}"
                y_key = f"{div_dt.year:04d}"
                for buckets, key in ((month_buckets, m_key), (year_buckets, y_key)):
                    _record_income_in_bucket(
                        buckets.setdefault(key, _empty_realised_bucket()), "div", amt)
            received_dividends.append({
                "dividend_id": d.get("id"),
                "holding_id": hid,
                "ticker": ticker,
                "account_type": h.get("account_type"),
                "book": h_book,
                "ex_date": d.get("ex_date"),
                "pay_date": d.get("pay_date"),
                "date": div_dt.isoformat() if div_dt else None,
                "shares": _round(shares_used, 4),
                "amount_gbp": _round(amt, 2),
                "tax_withheld_gbp": _round(withheld, 2),
                "source": d.get("source"),
                "note": d.get("note"),
            })

        if h_closed_count > 0 or h_div_count > 0:
            by_ticker.append({
                "holding_id": hid,
                "ticker": ticker,
                "account_type": h.get("account_type"),
                "book": h_book,
                "closed_trades_count": h_closed_count,
                "dividends_count": h_div_count,
                "realised_stock_gain_gbp": _round(h_stock_gain, 2),
                "realised_dividends_gbp": _round(h_div_total, 2),
                "total_realised_gbp": _round(h_stock_gain + h_div_total, 2),
            })

    for row in (interest or []) if book_norm == "all" else []:
        paid, amt = _parse_date(row.get("paid_date")), float(row.get("amount_gbp") or 0)
        if paid is None or paid > today:
            continue
        all_interest.append((paid, amt))
        if start_date is not None and paid < start_date:
            continue
        total_interest += amt
        interest_count += 1
        daily_interest[paid] = daily_interest.get(paid, 0.0) + amt
        for buckets, key in ((month_buckets, f"{paid.year:04d}-{paid.month:02d}"),
                             (year_buckets, f"{paid.year:04d}")):
            _record_income_in_bucket(
                buckets.setdefault(key, _empty_realised_bucket()), "interest", amt)

    all_dates = sorted(set(daily_stock) | set(daily_div) | set(daily_interest))
    series: list[dict] = []
    cum_stock = 0.0
    cum_div = 0.0
    cum_interest = 0.0
    for dt in all_dates:
        ds = daily_stock.get(dt, 0.0)
        dd = daily_div.get(dt, 0.0)
        cum_stock += ds
        cum_div += dd
        di = daily_interest.get(dt, 0.0)
        cum_interest += di
        cum_total = cum_stock + cum_div + cum_interest
        series.append({
            "date": dt.isoformat(),
            "stock_gain_gbp": _round(ds, 2),
            "dividends_gbp": _round(dd, 2),
            "interest_gbp": _round(di, 2),
            "cumulative_stock_gain_gbp": _round(cum_stock, 2),
            "cumulative_dividends_gbp": _round(cum_div, 2),
            "cumulative_interest_gbp": _round(cum_interest, 2),
            "cumulative_total_gbp": _round(cum_total, 2),
        })

    closed_trades.sort(key=lambda t: t.get("ticker") or "")
    closed_trades.sort(key=lambda t: t.get("close_date") or "", reverse=True)

    received_dividends.sort(key=lambda r: r.get("ticker") or "")
    received_dividends.sort(key=lambda r: r.get("date") or "", reverse=True)

    by_ticker.sort(key=lambda r: r.get("ticker") or "")
    by_ticker.sort(
        key=lambda r: float(r.get("total_realised_gbp") or 0.0),
        reverse=True,
    )

    by_month = [
        {"month": k, **_format_realised_bucket(month_buckets[k])}
        for k in sorted(month_buckets, reverse=True)
    ]
    by_year = [
        {"year": k, **_format_realised_bucket(year_buckets[k])}
        for k in sorted(year_buckets, reverse=True)
    ]

    period_specs = (
        ("this_month", "This month", "month"),
        ("last_30d", "Last 30 days", "30d"),
        ("this_year", "This year (YTD)", "ytd"),
        ("tax_year", "UK tax year", "tax_year"),
        ("last_12m", "Last 12 months", "1y"),
        ("all_time", "All time", "all"),
    )
    periods: list[dict] = []
    for p_key, p_label, p_tf in period_specs:
        p_start = _timeframe_start_date(p_tf, today)
        pb = _empty_realised_bucket()
        for ev_dt, gain, cost, proceeds in all_book_sales:
            if p_start is None or (ev_dt is not None and p_start <= ev_dt <= today):
                _record_sale_in_bucket(pb, gain, cost, proceeds)
        for kind, flows in (("div", all_book_divs), ("interest", all_interest)):
            for when, amt in flows:
                if p_start is None or (when is not None and p_start <= when <= today):
                    _record_income_in_bucket(pb, kind, amt)
        periods.append({
            "key": p_key,
            "label": p_label,
            "timeframe": p_tf,
            **_format_realised_bucket(pb),
        })

    closed_count = len(raw_gains)
    winning = sum(1 for g in raw_gains if g > _DUST)
    losing = sum(1 for g in raw_gains if g < -_DUST)
    breakeven = closed_count - winning - losing
    win_rate_pct = _round((winning / closed_count) * 100.0, 1) if closed_count > 0 else None

    summary = {
        "closed_trades_count": closed_count,
        "dividends_count": len(received_dividends),
        "winning_trades": winning,
        "losing_trades": losing,
        "breakeven_trades": breakeven,
        "win_rate_pct": win_rate_pct,
        "realised_stock_gain_gbp": _round(total_stock_gain, 2),
        "realised_dividends_gbp": _round(total_dividends, 2),
        "tax_withheld_gbp": _round(total_withheld, 2),
        "interest_gbp": _round(total_interest, 2),
        "interest_count": interest_count,
        "total_realised_gbp": _round(total_stock_gain + total_dividends + total_interest, 2),
        "total_cost_gbp": _round(total_cost, 2),
        "total_proceeds_gbp": _round(total_proceeds, 2),
    }

    return {
        "book": book_norm,
        "timeframe": tf_norm,
        "summary": summary,
        "periods": periods,
        "by_month": by_month,
        "by_year": by_year,
        "series": series,
        "closed_trades": closed_trades,
        "received_dividends": received_dividends,
        "by_ticker": by_ticker,
    }
