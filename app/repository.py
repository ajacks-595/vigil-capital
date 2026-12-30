"""All SQL data access. Every query is parameterised; column names used in
dynamic UPDATE statements come from hard-coded whitelists, never user input.

The pure calculation engine (`core/portfolio.py`) consumes the dicts returned
here, so this layer does no financial maths — only persistence.
"""
from __future__ import annotations

import json
import math
from collections.abc import Collection, Iterable
from typing import Any

from .db import (
    backfill_dividend_snapshots,
    backfill_levels_set_at,
    get_db,
    seed_default_settings,
    utcnow_iso,
)


def commit() -> None:
    """Commit the current request connection (for callers that batch writes)."""
    get_db().commit()


def rollback() -> None:
    """Undo everything since the last commit (for callers that batch writes)."""
    get_db().rollback()


# --------------------------------------------------------------------------- #
# Meta (internal markers; not part of a backup)
# --------------------------------------------------------------------------- #

def get_meta(key: str) -> str | None:
    row = get_db().execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(key: str, value: str) -> None:
    """Does not commit (callers own the transaction)."""
    get_db().execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def delete_meta(key: str) -> None:
    """Does not commit."""
    get_db().execute("DELETE FROM meta WHERE key = ?", (key,))


# --------------------------------------------------------------------------- #
# Backup / restore (full JSON snapshot of user data)
# --------------------------------------------------------------------------- #

# Order matters for restore: children reference holdings. `cache` is excluded
# (transient/regenerable), and so are AI conversations.
_BACKUP_TABLES = ("holdings", "purchases", "sales", "dividends", "settings",
                  "snapshots", "cash_accounts", "cash_interest", "splits")


def _table_schema(db, table: str) -> dict[str, str]:
    """{column: declared type} for one of the whitelisted backup tables."""
    return {r["name"]: (r["type"] or "").upper()
            for r in db.execute(f"PRAGMA table_info({table})")}


_MAX_TEXT = 10_000


def _check_value(table: str, column: str, decl: str, value: Any) -> Any:
    """Reject a backup value whose JSON type doesn't fit the column. SQLite's
    flexible typing would otherwise store e.g. a string in a REAL column, which
    later breaks the maths or reaches the UI as markup."""
    if value is None:
        return None
    if "INT" in decl:
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif "REAL" in decl:
        ok = (isinstance(value, (int, float)) and not isinstance(value, bool)
              and math.isfinite(value))
    else:
        ok = isinstance(value, str) and len(value) <= _MAX_TEXT
    if not ok:
        raise ValueError(f"invalid value for {table}.{column}")
    return value


def export_all() -> dict:
    db = get_db()
    return {"version": 1,
            "tables": {t: _all(db.execute(f"SELECT * FROM {t}").fetchall())
                       for t in _BACKUP_TABLES}}


def import_all(data: dict) -> dict:
    """Replace ALL user data from a backup dict, atomically. Returns per-table
    row counts. Table/column names are whitelisted against the live schema, so a
    hostile backup can't inject SQL; values are type-checked per column, and the
    whole restore is rolled back if any row references a missing holding.
    Raises ValueError (bad backup) or sqlite3.IntegrityError (constraint)."""
    tables = (data or {}).get("tables", {})
    if not isinstance(tables, dict):
        raise ValueError("backup has no 'tables'")
    db = get_db()
    db.commit()  # ensure no open transaction before toggling the FK pragma
    db.execute("PRAGMA foreign_keys = OFF")
    counts: dict[str, int] = {}
    try:
        for t in reversed(_BACKUP_TABLES):
            db.execute(f"DELETE FROM {t}")
        for t in _BACKUP_TABLES:
            schema = _table_schema(db, t)
            counts[t] = 0
            rows = tables.get(t) or []
            if not isinstance(rows, list):
                raise ValueError(f"backup table '{t}' is not a list")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cols = [c for c in row if c in schema]
                if not cols:
                    continue
                values = [_check_value(t, c, schema[c], row[c]) for c in cols]
                if t == "holdings" and "ticker" in cols:
                    i = cols.index("ticker")
                    values[i] = values[i].strip().upper() if values[i] else values[i]
                placeholders = ",".join("?" for _ in cols)
                db.execute(
                    f"INSERT INTO {t}({','.join(cols)}) VALUES ({placeholders})",
                    values)
                counts[t] += 1
        orphans = db.execute("PRAGMA foreign_key_check").fetchall()
        if orphans:
            raise ValueError(
                f"backup has {len(orphans)} row(s) referencing a missing holding")
        # A backup without (some) settings must not leave the app with none.
        seed_default_settings(db)
        # Backups from before snapshots were keyed by book: keep the chart's history.
        backfill_dividend_snapshots(db)
        backfill_levels_set_at(db)
        # The restored ledger may lack broker history that was synced before.
        db.execute("DELETE FROM meta WHERE substr(key, 1, 5) = 't212:'")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.execute("PRAGMA foreign_keys = ON")
    return counts


# --------------------------------------------------------------------------- #
# Snapshots (daily value-over-time series)
# --------------------------------------------------------------------------- #

def upsert_snapshot(*, date: str, book: str = "all", total_value_gbp, total_cost_gbp,
                    price_gain_gbp, total_return_gbp, income_all_time_gbp) -> None:
    """Record (or overwrite) today's end-of-day portfolio snapshot for a book (VCAP-03)."""
    db = get_db()
    db.execute(
        "INSERT INTO snapshots(date, book, total_value_gbp, total_cost_gbp, "
        "price_gain_gbp, total_return_gbp, income_all_time_gbp, created_at) "
        "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(date, book) DO UPDATE SET "
        "total_value_gbp=excluded.total_value_gbp, "
        "total_cost_gbp=excluded.total_cost_gbp, "
        "price_gain_gbp=excluded.price_gain_gbp, "
        "total_return_gbp=excluded.total_return_gbp, "
        "income_all_time_gbp=excluded.income_all_time_gbp",
        (date, book, total_value_gbp, total_cost_gbp, price_gain_gbp, total_return_gbp,
         income_all_time_gbp, utcnow_iso()),
    )
    db.commit()


def list_snapshots(since_date: str | None = None, book: str = "all") -> list[dict]:
    db = get_db()
    if since_date:
        rows = db.execute(
            "SELECT * FROM snapshots WHERE date >= ? AND book = ? ORDER BY date",
            (since_date, book)).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM snapshots WHERE book = ? ORDER BY date", (book,)).fetchall()
    return _all(rows)


def _d(row) -> dict | None:
    return dict(row) if row is not None else None


def _all(rows: Iterable) -> list[dict]:
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def get_settings() -> dict:
    db = get_db()
    rows = db.execute("SELECT key, value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def get_setting(key: str, default: Any = None) -> Any:
    db = get_db()
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def get_setting_int(key: str, default: int, minimum: int = 1) -> int:
    """Read a numeric setting as int, tolerating a corrupted/non-numeric row.

    A bad stored value (e.g. 'abc') falls back to `default` rather than raising,
    so a single bad setting can never permanently disable live fetches.
    """
    try:
        value = int(float(get_setting(key, default)))
    except (TypeError, ValueError, OverflowError):  # OverflowError: inf
        return default
    # Clamp to the valid range so a legacy out-of-range row (e.g. 1e30 minutes)
    # can't overflow the cache's INTEGER ttl column.
    low, high = NUMERIC_SETTING_RANGES.get(key, (minimum, 525_600))
    return min(max(minimum, int(low), value), int(high))


# Numeric settings and their accepted (inclusive) ranges, validated on write.
NUMERIC_SETTING_RANGES = {
    "benchmark_mortgage": (0, 100), "benchmark_isa": (0, 100),
    "alert_threshold_pct": (0, 100),
    "us_withholding_pct": (0, 100),
    "price_cache_minutes": (1, 1440),        # up to a day
    "dividend_cache_minutes": (1, 10080),    # up to a week
    "news_cache_minutes": (1, 1440),
}
NUMERIC_SETTING_KEYS = set(NUMERIC_SETTING_RANGES)


_SETTING_KEYS = {
    "base_currency", "benchmark_mortgage", "benchmark_isa", "alert_threshold_pct",
    "price_cache_minutes", "dividend_cache_minutes", "news_cache_minutes",
    "benchmark_ticker", "notify_webhook_type", "notify_webhook_url",
    "ui_layout", "ui_theme", "us_withholding_pct",
}


def update_settings(values: dict) -> dict:
    db = get_db()
    for key, value in values.items():
        if key not in _SETTING_KEYS:
            continue
        db.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
    db.commit()
    return get_settings()


# --------------------------------------------------------------------------- #
# Holdings
# --------------------------------------------------------------------------- #

def list_holdings(book: str | None = None) -> list[dict]:
    db = get_db()
    if book in ("swing", "dividend"):
        return _all(db.execute(
            "SELECT * FROM holdings WHERE book = ? ORDER BY ticker",
            (book,)).fetchall())
    return _all(db.execute("SELECT * FROM holdings ORDER BY ticker").fetchall())


def count_holdings_by_book() -> dict[str, int]:
    db = get_db()
    counts = {"swing": 0, "dividend": 0}
    for r in db.execute("SELECT book, COUNT(*) AS n FROM holdings GROUP BY book"):
        if r["book"] in counts:
            counts[r["book"]] = int(r["n"])
    return counts


def get_holding(holding_id: int) -> dict | None:
    db = get_db()
    return _d(db.execute(
        "SELECT * FROM holdings WHERE id = ?", (holding_id,)).fetchone())


def get_holding_by_ticker(ticker: str, account_type: str) -> dict | None:
    """One ticker can be held once in each account."""
    return _d(get_db().execute(
        "SELECT * FROM holdings WHERE ticker = ? AND account_type = ?",
        (ticker.upper(), account_type)).fetchone())


def set_holding_country(holding_id: int, country: str) -> None:
    """Does not commit. Leaves updated_at alone: the user changed nothing."""
    get_db().execute("UPDATE holdings SET country = ? WHERE id = ? "
                     "AND country IS NOT ?", (country, holding_id, country))


def create_holding(*, ticker: str, name: str | None = None,
                   currency: str = "USD", account_type: str = "GIA",
                   book: str = "dividend",
                   target_price: float | None = None,
                   stop_loss: float | None = None,
                   alert_threshold_pct: float = 5.0,
                   notes: str | None = None,
                   sector: str | None = None,
                   withholding_pct: float | None = None,
                   commit: bool = True) -> int:
    db = get_db()
    now = utcnow_iso()
    cur = db.execute(
        "INSERT INTO holdings(ticker, name, sector, currency, account_type, book, "
        "target_price, stop_loss, alert_threshold_pct, notes, withholding_pct, "
        "created_at, updated_at, levels_set_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ticker.upper(), name, sector, currency, account_type, book, target_price,
         stop_loss, alert_threshold_pct, notes, withholding_pct, now, now,
         None if target_price is None and stop_loss is None else now),
    )
    if commit:
        db.commit()
    return cur.lastrowid or 0  # always set after an INSERT


_HOLDING_UPDATE_KEYS = {
    "ticker", "name", "sector", "currency", "account_type", "book",
    "target_price", "stop_loss", "alert_threshold_pct", "notes", "withholding_pct",
}


def update_holding(holding_id: int, fields: dict) -> dict | None:
    updates = {k: v for k, v in fields.items() if k in _HOLDING_UPDATE_KEYS}
    if updates:
        db = get_db()
        now = get_holding(holding_id) or {}
        # The form sends every field, so only a different value counts as setting it.
        if any(k in updates and updates[k] != now.get(k) for k in ("target_price", "stop_loss")):
            updates["levels_set_at"] = utcnow_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)  # keys are whitelisted
        params = list(updates.values()) + [utcnow_iso(), holding_id]
        db.execute(
            f"UPDATE holdings SET {cols}, updated_at = ? WHERE id = ?", params)
        db.commit()
    return get_holding(holding_id)


def set_holding_currency(holding_id: int, currency: str) -> None:
    """As Yahoo has it. Does not commit."""
    get_db().execute("UPDATE holdings SET currency = ? WHERE id = ?", (currency, holding_id))


def set_holding_name(holding_id: int, name: str) -> None:
    """Does not commit (used inside a broker sync's single transaction)."""
    get_db().execute("UPDATE holdings SET name = ? WHERE id = ?", (name, holding_id))


def trade_external_id_exists(external_id: str) -> bool:
    db = get_db()
    return any(db.execute(f"SELECT 1 FROM {t} WHERE external_id = ?",
                          (external_id,)).fetchone()
               for t in ("purchases", "sales"))


def dividend_external_id_exists(external_id: str) -> bool:
    return get_db().execute("SELECT 1 FROM dividends WHERE external_id = ?",
                            (external_id,)).fetchone() is not None


def reread_broker_history(account_type: str) -> None:
    """Make the next sync of this account read everything again, not only what is new.
    Does not commit."""
    db = get_db()
    db.execute("DELETE FROM meta WHERE key = ?", (BROKER_HISTORY_KEY + account_type,))
    db.execute("DELETE FROM cache WHERE substr(key, 1, 11) = 't212resume:'")


BROKER_HISTORY_KEY = "t212:full_history:"
_BROKER_TABLES = ("purchases", "sales", "dividends")


def _forgetting(table: str, row_id: int) -> None:
    """Call before deleting a row. If the broker's records go with it, the next sync has
    to look for them all: it stops at the first page it knows, so a part of them would
    come back and the rest wouldn't."""
    db = get_db()
    if table == "holdings":
        lost = any(db.execute(f"SELECT 1 FROM {t} WHERE holding_id = ? AND external_id IS NOT NULL",
                              (row_id,)).fetchone() for t in _BROKER_TABLES)
        row = db.execute("SELECT account_type FROM holdings WHERE id = ?", (row_id,)).fetchone()
        db.execute("DELETE FROM meta WHERE key IN (?, ?)",
                   (f"t212:trades:{row_id}", f"t212:apart:{row_id}"))
    else:
        row = db.execute(f"SELECT h.account_type, t.external_id FROM {table} t "
                         "JOIN holdings h ON h.id = t.holding_id WHERE t.id = ?", (row_id,)).fetchone()
        lost = row is not None and row["external_id"] is not None
    if row is not None and lost:
        reread_broker_history(row["account_type"])


def delete_holding(holding_id: int) -> bool:
    db = get_db()
    _forgetting("holdings", holding_id)
    cur = db.execute("DELETE FROM holdings WHERE id = ?", (holding_id,))
    db.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# Purchases
# --------------------------------------------------------------------------- #

def list_purchases(holding_id: int | None = None) -> list[dict]:
    db = get_db()
    if holding_id is None:
        rows = db.execute(
            "SELECT * FROM purchases ORDER BY holding_id, purchase_date").fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM purchases WHERE holding_id = ? ORDER BY purchase_date",
            (holding_id,)).fetchall()
    return _all(rows)


def get_purchase(purchase_id: int) -> dict | None:
    db = get_db()
    return _d(db.execute(
        "SELECT * FROM purchases WHERE id = ?", (purchase_id,)).fetchone())


def create_purchase(*, holding_id: int, shares: float, price_per_share: float,
                    price_currency: str = "GBP", fx_rate: float | None = None,
                    fees: float = 0.0, purchase_date: str | None = None,
                    note: str | None = None,
                    external_id: str | None = None) -> int:
    db = get_db()
    cur = db.execute(
        "INSERT INTO purchases(holding_id, shares, price_per_share, price_currency, "
        "fx_rate, fees, purchase_date, note, external_id, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (holding_id, shares, price_per_share, price_currency, fx_rate, fees,
         purchase_date, note, external_id, utcnow_iso()),
    )
    db.commit()
    return cur.lastrowid or 0  # always set after an INSERT


def insert_purchase_if_new(*, holding_id: int, shares: float, price_per_share: float,
                           price_currency: str = "GBP", fx_rate: float | None = None,
                           fees: float = 0.0, purchase_date: str | None = None,
                           note: str | None = None, external_id: str,
                           commit: bool = True) -> int | None:
    """Insert a purchase iff `external_id` is not already present, adopting a
    matching manual row (same holding, date, shares) to prevent doubling (VCAP-01)."""
    db = get_db()
    existing = db.execute(
        "SELECT id FROM purchases WHERE external_id = ?", (external_id,)
    ).fetchone()
    if existing:
        return None
    if purchase_date:
        manual = db.execute(
            "SELECT id FROM purchases WHERE holding_id = ? AND external_id IS NULL "
            "AND purchase_date = ? AND ABS(shares - ?) < 1e-4 LIMIT 1",
            (holding_id, purchase_date, shares),
        ).fetchone()
        if manual:
            db.execute("UPDATE purchases SET external_id = ? WHERE id = ?", (external_id, manual["id"]))
            if commit:
                db.commit()
            return None
    cur = db.execute(
        "INSERT INTO purchases(holding_id, shares, price_per_share, price_currency, "
        "fx_rate, fees, purchase_date, note, external_id, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(external_id) WHERE external_id IS NOT NULL DO NOTHING",
        (holding_id, shares, price_per_share, price_currency, fx_rate, fees,
         purchase_date, note, external_id, utcnow_iso()),
    )
    if commit:
        db.commit()
    return cur.lastrowid if cur.rowcount > 0 else None


_PURCHASE_UPDATE_KEYS = {
    "shares", "price_per_share", "price_currency", "fx_rate", "fees",
    "purchase_date", "note",
}


def update_purchase(purchase_id: int, fields: dict) -> dict | None:
    updates = {k: v for k, v in fields.items() if k in _PURCHASE_UPDATE_KEYS}
    if updates:
        db = get_db()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [purchase_id]
        db.execute(f"UPDATE purchases SET {cols} WHERE id = ?", params)
        db.commit()
    return get_purchase(purchase_id)


def delete_purchase(purchase_id: int) -> bool:
    db = get_db()
    _forgetting("purchases", purchase_id)
    cur = db.execute("DELETE FROM purchases WHERE id = ?", (purchase_id,))
    db.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# Sales (disposals / partial sells)
# --------------------------------------------------------------------------- #

def list_sales(holding_id: int | None = None) -> list[dict]:
    db = get_db()
    if holding_id is None:
        rows = db.execute(
            "SELECT * FROM sales ORDER BY holding_id, sale_date").fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM sales WHERE holding_id = ? ORDER BY sale_date",
            (holding_id,)).fetchall()
    return _all(rows)


def get_sale(sale_id: int) -> dict | None:
    db = get_db()
    return _d(db.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone())


def create_sale(*, holding_id: int, shares: float, price_per_share: float,
                price_currency: str = "GBP", fx_rate: float | None = None,
                fees: float = 0.0, sale_date: str | None = None,
                note: str | None = None,
                external_id: str | None = None) -> int:
    db = get_db()
    cur = db.execute(
        "INSERT INTO sales(holding_id, shares, price_per_share, price_currency, "
        "fx_rate, fees, sale_date, note, external_id, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (holding_id, shares, price_per_share, price_currency, fx_rate, fees,
         sale_date, note, external_id, utcnow_iso()),
    )
    db.commit()
    return cur.lastrowid or 0  # always set after an INSERT


def insert_sale_if_new(*, holding_id: int, shares: float, price_per_share: float,
                       price_currency: str = "GBP", fx_rate: float | None = None,
                       fees: float = 0.0, sale_date: str | None = None,
                       note: str | None = None, external_id: str,
                       commit: bool = True) -> int | None:
    """Insert a sale iff `external_id` is not already present, adopting a
    matching manual row (same holding, date, shares) to prevent doubling (VCAP-01)."""
    db = get_db()
    existing = db.execute(
        "SELECT id FROM sales WHERE external_id = ?", (external_id,)
    ).fetchone()
    if existing:
        return None
    if sale_date:
        manual = db.execute(
            "SELECT id FROM sales WHERE holding_id = ? AND external_id IS NULL "
            "AND sale_date = ? AND ABS(shares - ?) < 1e-4 LIMIT 1",
            (holding_id, sale_date, shares),
        ).fetchone()
        if manual:
            db.execute("UPDATE sales SET external_id = ? WHERE id = ?", (external_id, manual["id"]))
            if commit:
                db.commit()
            return None
    cur = db.execute(
        "INSERT INTO sales(holding_id, shares, price_per_share, price_currency, "
        "fx_rate, fees, sale_date, note, external_id, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(external_id) WHERE external_id IS NOT NULL DO NOTHING",
        (holding_id, shares, price_per_share, price_currency, fx_rate, fees,
         sale_date, note, external_id, utcnow_iso()),
    )
    if commit:
        db.commit()
    return cur.lastrowid if cur.rowcount > 0 else None


_SALE_UPDATE_KEYS = {
    "shares", "price_per_share", "price_currency", "fx_rate", "fees",
    "sale_date", "note",
}


def update_sale(sale_id: int, fields: dict) -> dict | None:
    updates = {k: v for k, v in fields.items() if k in _SALE_UPDATE_KEYS}
    if updates:
        db = get_db()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [sale_id]
        db.execute(f"UPDATE sales SET {cols} WHERE id = ?", params)
        db.commit()
    return get_sale(sale_id)


def delete_sale(sale_id: int) -> bool:
    db = get_db()
    _forgetting("sales", sale_id)
    cur = db.execute("DELETE FROM sales WHERE id = ?", (sale_id,))
    db.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# Trades typed in by hand that a broker sync finds again
# --------------------------------------------------------------------------- #

_SIDE_TABLES = {"BUY": ("purchases", "purchase_date"), "SELL": ("sales", "sale_date")}


def delete_trade(side: str, trade_id: int) -> None:
    """Does not commit."""
    get_db().execute(f"DELETE FROM {_SIDE_TABLES[side][0]} WHERE id = ?", (trade_id,))


def adopt_trade(side: str, trade_id: int, broker: dict) -> None:
    """Turn a typed trade into the broker's record of it, keeping the typed price in
    the note. Does not commit."""
    table, date_column = _SIDE_TABLES[side]  # hard-coded identifiers
    db = get_db()
    old = db.execute(f"SELECT * FROM {table} WHERE id = ?", (trade_id,)).fetchone()
    note = old["note"]
    if (old["price_currency"] != broker["price_currency"]
            or abs(old["price_per_share"] - broker["price_per_share"]) > 1e-4):
        note = "; ".join(filter(None, (
            note, f"was {old['price_per_share']:g} {old['price_currency']} a share "
                  "before the Trading 212 sync")))
    db.execute(
        f"UPDATE {table} SET shares = ?, price_per_share = ?, price_currency = ?, "
        f"fx_rate = NULL, fees = ?, {date_column} = COALESCE(?, {date_column}), "
        "note = ?, external_id = ? WHERE id = ?",
        (broker["shares"], broker["price_per_share"], broker["price_currency"],
         broker["fees"], broker["trade_date"], note, broker["external_id"], trade_id))


# --------------------------------------------------------------------------- #
# Share splits (services/splits.py)
# --------------------------------------------------------------------------- #

def list_splits(holding_id: int | None = None, applied: bool | None = True) -> list[dict]:
    """Oldest first. `applied=None` includes the ones the user said to leave out."""
    return _all(get_db().execute(
        "SELECT * FROM splits WHERE (? IS NULL OR holding_id = ?) AND (? IS NULL OR applied = ?) "
        "ORDER BY split_date, id", (holding_id, holding_id, applied, applied)).fetchall())


def get_split(split_id: int) -> dict | None:
    row = get_db().execute("SELECT * FROM splits WHERE id = ?", (split_id,)).fetchone()
    return dict(row) if row else None


def create_split(*, holding_id: int, split_date: str, new_shares: float, old_shares: float,
                 applied: bool = True, source: str = "manual") -> int:
    db = get_db()
    cur = db.execute(
        "INSERT INTO splits(holding_id, split_date, new_shares, old_shares, applied, source, "
        "created_at) VALUES (?,?,?,?,?,?,?)",
        (holding_id, split_date, new_shares, old_shares, int(applied), source, utcnow_iso()))
    db.commit()
    return int(cur.lastrowid or 0)


def delete_split(split_id: int) -> None:
    db = get_db()
    db.execute("DELETE FROM splits WHERE id = ?", (split_id,))
    db.commit()


# --------------------------------------------------------------------------- #
# Trades still waiting for a historical FX rate
# --------------------------------------------------------------------------- #

_TRADE_DATE_COLUMNS = {"purchases": "purchase_date", "sales": "sale_date"}


def list_trades_missing_fx() -> list[dict]:
    """[{table, id, date}] for dated USD trades with no stored rate, oldest first."""
    db = get_db()
    out = []
    for table, column in _TRADE_DATE_COLUMNS.items():  # hard-coded identifiers
        out += [{"table": table, "id": r["id"], "date": r["d"]} for r in db.execute(
            f"SELECT id, {column} AS d FROM {table} WHERE price_currency = 'USD' "
            f"AND fx_rate IS NULL AND {column} IS NOT NULL")]
    return sorted(out, key=lambda t: t["date"])


def set_trade_fx(table: str, trade_id: int, rate: float) -> None:
    """Fill in a missing rate; never overwrites one. Does not commit."""
    if table not in _TRADE_DATE_COLUMNS:
        raise ValueError(f"unknown trade table: {table}")
    get_db().execute(
        f"UPDATE {table} SET fx_rate = ? WHERE id = ? AND fx_rate IS NULL",
        (rate, trade_id))


# --------------------------------------------------------------------------- #
# Dividends
# --------------------------------------------------------------------------- #

def list_dividends(holding_id: int | None = None,
                   status: str | None = None,
                   source: str | None = None) -> list[dict]:
    db = get_db()
    clauses, params = [], []
    if holding_id is not None:
        clauses.append("holding_id = ?")
        params.append(holding_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"SELECT * FROM dividends {where} ORDER BY COALESCE(ex_date, pay_date) DESC",
        params).fetchall()
    return _all(rows)


def list_upcoming_dividends(cutoff_date: str) -> list[dict]:
    """Non-received dividends whose next event (pay date, else ex date) is on or
    after `cutoff_date`. Date-bounded so the calendar never scans full history.
    """
    db = get_db()
    rows = db.execute(
        "SELECT * FROM dividends WHERE status != 'received' AND dismissed = 0 "
        "AND COALESCE(pay_date, ex_date) >= ? "
        "ORDER BY COALESCE(pay_date, ex_date)",
        (cutoff_date,)).fetchall()
    return _all(rows)


def list_announced_dividends(until: str) -> list[dict]:
    """Dividends with no received status whose ex date (else pay date) is on or
    before `until`, including dismissed ones, newest first."""
    return _all(get_db().execute(
        "SELECT * FROM dividends WHERE status != 'received' "
        "AND COALESCE(ex_date, pay_date) <= ? "
        "ORDER BY COALESCE(pay_date, ex_date) DESC", (until,)).fetchall())


def set_dividend_dismissed(dividend_id: int, dismissed: bool) -> dict | None:
    db = get_db()
    db.execute("UPDATE dividends SET dismissed = ? WHERE id = ?",
               (int(dismissed), dividend_id))
    db.commit()
    return get_dividend(dividend_id)


def prune_superseded_dividends(holding_id: int, *, known_ex: set[str],
                               upcoming_ex: str | None, today: str,
                               settled_before: str) -> int:
    """Delete projected Yahoo rows whose ex-date turned out to be wrong.

    Yahoo revises upcoming ex-dates, and each revision used to leave the earlier
    guess behind as a second, phantom dividend. A row goes if Yahoo now names a
    different upcoming date, or if its date has passed (before `settled_before`,
    allowing for a lagging feed) without appearing in the payment history.
    Received and manual rows are never touched. Does not commit."""
    if not known_ex and not upcoming_ex:
        return 0
    db = get_db()
    oldest = min(known_ex) if known_ex else None  # history is capped, so older
    gone = []                                     # rows prove nothing
    for r in db.execute(
            "SELECT id, ex_date FROM dividends WHERE holding_id = ? AND "
            "source = 'yfinance' AND status != 'received'", (holding_id,)):
        ex = r["ex_date"]
        if not ex or ex in known_ex or ex == upcoming_ex:
            continue
        if ex > today:
            wrong = upcoming_ex is not None and upcoming_ex > today
        else:
            wrong = oldest is not None and oldest < ex < settled_before
        if wrong:
            gone.append((r["id"],))
    db.executemany("DELETE FROM dividends WHERE id = ?", gone)
    return len(gone)


def delete_yfinance_dividends(holding_id: int) -> int:
    """Delete a holding's yfinance schedule rows (manual/received preserved).

    Used on a ticker change so the old symbol's history — which may carry the
    wrong native currency — doesn't linger against the new symbol.
    """
    db = get_db()
    cur = db.execute(
        "DELETE FROM dividends WHERE holding_id = ? AND source = 'yfinance'",
        (holding_id,))
    db.commit()
    return cur.rowcount


def get_dividend(dividend_id: int) -> dict | None:
    db = get_db()
    return _d(db.execute(
        "SELECT * FROM dividends WHERE id = ?", (dividend_id,)).fetchone())


def create_dividend(*, holding_id: int, ex_date: str | None = None,
                    pay_date: str | None = None,
                    amount_per_share: float | None = None,
                    currency: str = "USD", frequency: str | None = None,
                    source: str = "manual", status: str = "announced",
                    shares_at_record: float | None = None,
                    amount_received_gbp: float | None = None,
                    tax_withheld_gbp: float | None = None,
                    note: str | None = None,
                    external_id: str | None = None) -> int:
    db = get_db()
    cur = db.execute(
        "INSERT INTO dividends(holding_id, ex_date, pay_date, amount_per_share, "
        "currency, frequency, source, status, shares_at_record, "
        "amount_received_gbp, tax_withheld_gbp, note, external_id, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (holding_id, ex_date, pay_date, amount_per_share, currency, frequency,
         source, status, shares_at_record, amount_received_gbp, tax_withheld_gbp,
         note, external_id, utcnow_iso()),
    )
    db.commit()
    return cur.lastrowid or 0  # always set after an INSERT


# A broker's paid-on date can differ slightly from the announced pay date.
ADOPT_PAY_DAYS = 7
# The longest usual wait from ex-date to payment (UK trusts take about five weeks).
# A monthly payer goes ex again before that, so its window is shorter.
ADOPT_EX_DAYS, ADOPT_EX_DAYS_MONTHLY = 60, 40


def typed_record_of(holding_id: int, paid: str, amount: float, *, any_amount: bool = False,
                    imported_at: str | None = None) -> dict | None:
    """The user's own record of a payment the broker reports, if there is one.

    The user usually confirmed the *projected* amount, which is before tax and at
    another FX rate, so a similar amount is enough. "Received" on the calendar often
    stores only the ex-date, because Yahoo has no pay date for many shares, so a record
    matches by its pay date or by going ex in the weeks before the payment.

    One dated the day it was typed was probably for an earlier payment, with the date left
    as the form had it. It matches a payment in the weeks before, unless that was already
    here when it was typed (`imported_at`, the broker record's own time)."""
    row = get_db().execute(
        "SELECT *, amount_received_gbp AS amount FROM (SELECT d.*, "
        "  ABS(julianday(pay_date) - julianday(:paid)) AS pay_gap, "
        "  julianday(:paid) - julianday(ex_date) AS ex_gap, "
        "  CASE WHEN ex_date IS NULL AND created_at <= :imported AND "
        "    ABS(julianday(pay_date) - julianday(substr(created_at, 1, 10))) <= 1 "
        "    THEN julianday(pay_date) - julianday(:paid) END AS late_gap, "
        "  CASE WHEN 'monthly' = COALESCE(d.frequency, (SELECT y.frequency FROM dividends y "
        "    WHERE y.holding_id = d.holding_id AND y.source = 'yfinance' "
        "    AND y.frequency IS NOT NULL ORDER BY y.ex_date DESC LIMIT 1)) "
        "    THEN :monthly_days ELSE :ex_days END AS lag "
        "FROM dividends d "
        "WHERE holding_id = :hid AND external_id IS NULL AND status = 'received') "
        "WHERE (pay_gap <= :pay_days OR ex_gap BETWEEN 0 AND lag OR late_gap BETWEEN 0 AND lag) "
        "AND (:any OR amount_received_gbp IS NULL "
        "     OR amount_received_gbp BETWEEN :amount * 0.6 AND :amount * 1.6) "
        "ORDER BY CASE WHEN pay_gap <= :pay_days THEN pay_gap "
        "  WHEN ex_gap BETWEEN 0 AND lag THEN 1000 + ex_gap ELSE 2000 + late_gap END, "
        "ABS(COALESCE(amount_received_gbp, 0) - :amount) LIMIT 1",
        {"hid": holding_id, "paid": paid, "amount": amount, "any": any_amount,
         "imported": imported_at or utcnow_iso(),
         "pay_days": ADOPT_PAY_DAYS, "ex_days": ADOPT_EX_DAYS,
         "monthly_days": ADOPT_EX_DAYS_MONTHLY}).fetchone()
    return dict(row) if row else None


def _adopt_dividend(typed: dict, external_id: str, paid: str, amount: float,
                    shares: float | None) -> None:
    """Make the user's record the broker's: its date and amount are what was really
    paid. A differing amount is kept in the note. Does not commit."""
    old, note = typed["amount"], typed["note"]
    if old is not None and abs(old - amount) >= 0.02:
        note = "; ".join(filter(None, (note, f"was £{old:.2f} before the Trading 212 sync")))
    get_db().execute(
        "UPDATE dividends SET external_id = ?, pay_date = ?, amount_received_gbp = ?, "
        "shares_at_record = COALESCE(?, shares_at_record), note = ? WHERE id = ?",
        (external_id, paid, amount, shares, note, typed["id"]))


def merge_doubled_dividends(account_type: str, leave: Collection[int] = ()) -> list[dict]:
    """Join broker payments to the user's own records of them where both are stored, and
    return those records as they were typed, each with `paid` and `now`.

    Syncs before 2026-12-30 missed records that had only an ex-date. Oldest first, so
    a run of equal monthly payments pairs up in order. `leave` names holdings not to
    touch: ones with shares at another broker. Does not commit."""
    db = get_db()
    merged = []
    for b in db.execute(
            "SELECT d.* FROM dividends d JOIN holdings h ON h.id = d.holding_id "
            "WHERE h.account_type = ? AND d.status = 'received' AND d.ex_date IS NULL "
            "AND d.external_id LIKE 't212:div:%' AND d.pay_date IS NOT NULL "
            "AND d.amount_received_gbp IS NOT NULL ORDER BY d.pay_date, d.id",
            (account_type,)).fetchall():
        typed = None if b["holding_id"] in leave else typed_record_of(
            b["holding_id"], b["pay_date"], b["amount_received_gbp"], imported_at=b["created_at"])
        if typed:
            db.execute("DELETE FROM dividends WHERE id = ?", (b["id"],))
            _adopt_dividend(typed, b["external_id"], b["pay_date"],
                            b["amount_received_gbp"], b["shares_at_record"])
            merged.append({**typed, "paid": b["pay_date"], "now": b["amount_received_gbp"]})
    return merged


def insert_dividend_if_new(*, holding_id: int, ex_date: str | None = None,
                           pay_date: str | None = None,
                           amount_per_share: float | None = None,
                           currency: str = "GBP", frequency: str | None = None,
                           source: str = "manual", status: str = "received",
                           shares_at_record: float | None = None,
                           amount_received_gbp: float | None = None,
                           note: str | None = None, external_id: str,
                           adopt: bool = True, commit: bool = True) -> int | None:
    """Insert a broker dividend iff `external_id` is not already present, adopting
    the user's own record of the same payment to prevent doubling (VCAP-01). Pass
    `adopt=False` for a share also held at another broker, which pays the same dividend."""
    db = get_db()
    existing = db.execute(
        "SELECT id FROM dividends WHERE external_id = ?", (external_id,)
    ).fetchone()
    if existing:
        return None
    if adopt and pay_date and amount_received_gbp is not None:
        typed = typed_record_of(holding_id, pay_date, amount_received_gbp)
        if typed:
            _adopt_dividend(typed, external_id, pay_date, amount_received_gbp,
                            shares_at_record)
            if commit:
                db.commit()
            return None
    cur = db.execute(
        "INSERT INTO dividends(holding_id, ex_date, pay_date, amount_per_share, "
        "currency, frequency, source, status, shares_at_record, "
        "amount_received_gbp, note, external_id, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(external_id) WHERE external_id IS NOT NULL DO NOTHING",
        (holding_id, ex_date, pay_date, amount_per_share, currency, frequency,
         source, status, shares_at_record, amount_received_gbp, note,
         external_id, utcnow_iso()),
    )
    if commit:
        db.commit()
    return cur.lastrowid if cur.rowcount > 0 else None


_DIVIDEND_UPDATE_KEYS = {
    "ex_date", "pay_date", "amount_per_share", "currency", "frequency",
    "status", "shares_at_record", "amount_received_gbp", "tax_withheld_gbp", "note",
}


def update_dividend(dividend_id: int, fields: dict) -> dict | None:
    updates = {k: v for k, v in fields.items() if k in _DIVIDEND_UPDATE_KEYS}
    if updates:
        db = get_db()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [dividend_id]
        db.execute(f"UPDATE dividends SET {cols} WHERE id = ?", params)
        db.commit()
    return get_dividend(dividend_id)


def delete_dividend(dividend_id: int) -> bool:
    db = get_db()
    _forgetting("dividends", dividend_id)
    cur = db.execute("DELETE FROM dividends WHERE id = ?", (dividend_id,))
    db.commit()
    return cur.rowcount > 0


def upsert_yfinance_dividend(*, holding_id: int, ex_date: str,
                             amount_per_share: float, pay_date: str | None = None,
                             currency: str = "USD",
                             frequency: str | None = None,
                             status: str = "announced",
                             commit: bool = True) -> None:
    """Insert/update a yfinance schedule row keyed on (holding_id, ex_date).

    Never touches manual or 'received' rows, so user corrections are preserved
    across refreshes. A pay date, once known, is kept when a later sync has none:
    Yahoo only reports the current dividend's, so the previous one would otherwise
    lose its date before it was paid. Pass `commit=False` to batch many upserts
    and commit once (see `commit()`).
    """
    db = get_db()
    db.execute(
        "INSERT INTO dividends(holding_id, ex_date, pay_date, amount_per_share, "
        "currency, frequency, source, status, created_at) "
        "VALUES (?,?,?,?,?,?, 'yfinance', ?, ?) "
        "ON CONFLICT(holding_id, ex_date) WHERE source = 'yfinance' DO UPDATE SET "
        "pay_date=COALESCE(excluded.pay_date, dividends.pay_date), "
        "amount_per_share=excluded.amount_per_share, "
        "currency=excluded.currency, frequency=excluded.frequency, "
        "status=excluded.status WHERE dividends.status != 'received'",
        (holding_id, ex_date, pay_date, amount_per_share, currency, frequency,
         status, utcnow_iso()),
    )
    if commit:
        db.commit()


# --------------------------------------------------------------------------- #
# Cash: balances and the interest paid on them
# --------------------------------------------------------------------------- #

def list_cash_accounts() -> list[dict]:
    return _all(get_db().execute("SELECT * FROM cash_accounts").fetchall())


def set_cash_account(account_type: str, *, source: str = "manual", **fields) -> None:
    """Create or update an account's cash. Only the fields given are changed.
    Does not commit."""
    updates = {k: fields[k] for k in ("cash_gbp", "interest_rate_pct") if k in fields}
    db = get_db()
    db.execute("INSERT OR IGNORE INTO cash_accounts(account_type, updated_at) "
               "VALUES (?, ?)", (account_type, utcnow_iso()))
    for column, value in updates.items():  # hard-coded identifiers
        db.execute(f"UPDATE cash_accounts SET {column} = ? WHERE account_type = ?",
                   (value, account_type))
    if "cash_gbp" in updates:
        db.execute("UPDATE cash_accounts SET source = ?, updated_at = ? "
                   "WHERE account_type = ?", (source, utcnow_iso(), account_type))


def delete_cash_account(account_type: str) -> None:
    """Forget an account's balance and rate (its interest records stay)."""
    get_db().execute("DELETE FROM cash_accounts WHERE account_type = ?", (account_type,))


def list_interest(account_type: str | None = None) -> list[dict]:
    where, params = ("WHERE account_type = ? ", (account_type,)) if account_type else ("", ())
    return _all(get_db().execute(
        f"SELECT * FROM cash_interest {where}ORDER BY paid_date DESC, id DESC",
        params).fetchall())


def get_interest(interest_id: int) -> dict | None:
    return _d(get_db().execute("SELECT * FROM cash_interest WHERE id = ?",
                               (interest_id,)).fetchone())


def add_interest(*, account_type: str, paid_date: str, amount_gbp: float,
                 kind: str = "cash", note: str | None = None,
                 external_id: str | None = None) -> int | None:
    """None if a record with this `external_id` exists. Does not commit."""
    cur = get_db().execute(
        "INSERT INTO cash_interest(account_type, paid_date, amount_gbp, kind, note, "
        "external_id, created_at) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(external_id) WHERE external_id IS NOT NULL DO NOTHING",
        (account_type, paid_date, amount_gbp, kind, note, external_id, utcnow_iso()))
    return cur.lastrowid if cur.rowcount > 0 else None


def delete_interest(interest_id: int) -> None:
    get_db().execute("DELETE FROM cash_interest WHERE id = ?", (interest_id,))


def interest_external_id_exists(external_id: str) -> bool:
    return get_db().execute("SELECT 1 FROM cash_interest WHERE external_id = ?",
                            (external_id,)).fetchone() is not None


# --------------------------------------------------------------------------- #
# AI conversations. Messages are only ever added (see services/ai.py).
# --------------------------------------------------------------------------- #

def list_ai_chats() -> list[dict]:
    return _all(get_db().execute(
        "SELECT id, title, updated_at FROM ai_chats ORDER BY updated_at DESC, id DESC").fetchall())


def get_ai_chat(chat_id: int) -> dict | None:
    return _d(get_db().execute("SELECT * FROM ai_chats WHERE id = ?", (chat_id,)).fetchone())


def list_ai_messages(chat_id: int) -> list[dict]:
    return _all(get_db().execute(
        "SELECT * FROM ai_messages WHERE chat_id = ? ORDER BY id", (chat_id,)).fetchall())


def get_ai_message(message_id: int) -> dict | None:
    return _d(get_db().execute(
        "SELECT m.content, c.provider FROM ai_messages m JOIN ai_chats c ON c.id = m.chat_id "
        "WHERE m.id = ? AND m.role = 'assistant'", (message_id,)).fetchone())


def create_ai_chat(*, title: str, provider: str, model: str, system: str, web: int) -> int:
    """Does not commit: a chat is stored with its first answer."""
    now = utcnow_iso()
    return get_db().execute(
        "INSERT INTO ai_chats(title, provider, model, system, web, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)", (title, provider, model, system, web, now, now)).lastrowid or 0


def add_ai_messages(chat_id: int, question: list[dict], answers: list[dict]) -> None:
    """Store a question with its answer: [{content, usage}], more than one if the API
    paused part way."""
    db, now = get_db(), utcnow_iso()
    rows = [(chat_id, "user", json.dumps(question), None, now)]
    rows += [(chat_id, "assistant", json.dumps(a["content"]), json.dumps(a["usage"]), now)
             for a in answers]
    db.executemany("INSERT INTO ai_messages(chat_id, role, content, usage, created_at) "
                   "VALUES (?,?,?,?,?)", rows)
    db.execute("UPDATE ai_chats SET updated_at = ? WHERE id = ?", (now, chat_id))
    db.commit()


def claim_ai_chat(chat_id: int, stale_before: str) -> bool:
    """Mark a chat as being answered; False if it already is."""
    db = get_db()
    cur = db.execute("UPDATE ai_chats SET busy_since = ? WHERE id = ? "
                     "AND (busy_since IS NULL OR busy_since < ?)",
                     (utcnow_iso(), chat_id, stale_before))
    db.commit()
    return cur.rowcount > 0


def release_ai_chat(chat_id: int) -> None:
    db = get_db()
    db.execute("UPDATE ai_chats SET busy_since = NULL WHERE id = ?", (chat_id,))
    db.commit()


def delete_ai_chat(chat_id: int) -> bool:
    db = get_db()
    cur = db.execute("DELETE FROM ai_chats WHERE id = ?", (chat_id,))
    db.commit()
    return cur.rowcount > 0
