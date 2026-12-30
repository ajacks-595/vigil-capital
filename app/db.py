"""SQLite connection handling, schema, and idempotent initialisation.

Connection policy
-----------------
- WAL journal mode + foreign keys ON + a busy timeout so the low-volume
  multi-worker gunicorn setup never trips over write locks.
- Within a Flask request the connection lives on `flask.g` and is closed at
  teardown. Outside a request context (CLI init, tests) use `connect()` directly.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone

from flask import g

from config import Config

from . import appearance

logger = logging.getLogger(__name__)

# Schema version lets us run additive migrations idempotently.
SCHEMA_VERSION = 8


def utcnow_iso() -> str:
    """Canonical ISO-8601 UTC timestamp used everywhere we write a time."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """Open a tuned SQLite connection. Caller owns closing it."""
    path = db_path or Config.DB_PATH
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # `timeout` is SQLite's busy timeout. WAL mode is persistent in the DB file,
    # so it is set once in init_db rather than on every request's connection.
    conn = sqlite3.connect(path, timeout=Config.SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


def get_db() -> sqlite3.Connection:
    """Per-request connection, cached on `flask.g`.

    Uses the active app's configured DB_PATH (so tests can point at a temp file)
    and falls back to the module-level Config default outside an app context.
    """
    if "db" not in g:
        from flask import current_app
        path = None
        try:
            path = current_app.config.get("DB_PATH")
        except RuntimeError:  # outside app context
            path = None
        g.db = connect(path)
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS holdings (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker              TEXT    NOT NULL,
    name                TEXT,
    sector              TEXT,
    country             TEXT,          -- where the company is based (from Yahoo)
    currency            TEXT    NOT NULL DEFAULT 'USD',
    account_type        TEXT    NOT NULL DEFAULT 'GIA'
                                CHECK (account_type IN ('GIA','ISA','SIPP')),
    -- Tax taken from dividends before they are paid, %. NULL = work it out
    -- (core.withholding_pct).
    withholding_pct     REAL,
    book                TEXT    NOT NULL DEFAULT 'dividend'
                                CHECK (book IN ('swing','dividend')),
    target_price        REAL,
    stop_loss           REAL,
    alert_threshold_pct REAL    NOT NULL DEFAULT 5.0,
    notes               TEXT,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    -- When the target or stop-loss last changed: a split since then moves them.
    levels_set_at       TEXT,
    -- The same share can be held in an ISA and outside it.
    UNIQUE (ticker, account_type)
);

CREATE TABLE IF NOT EXISTS purchases (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    holding_id      INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
    shares          REAL    NOT NULL CHECK (shares > 0),
    price_per_share REAL    NOT NULL CHECK (price_per_share >= 0),
    price_currency  TEXT    NOT NULL DEFAULT 'GBP'
                            CHECK (price_currency IN ('GBP','USD','GBp','GBX')),
    fx_rate         REAL,          -- GBP per USD at purchase (USD entries only)
    fees            REAL    NOT NULL DEFAULT 0,
    purchase_date   TEXT,
    note            TEXT,
    external_id     TEXT,
    created_at      TEXT    NOT NULL
);

-- Disposals (partial sells). Weighted-average / UK Section 104 realised gains
-- are derived from purchases + sales in date order (see core.section104_pool).
CREATE TABLE IF NOT EXISTS sales (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    holding_id      INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
    shares          REAL    NOT NULL CHECK (shares > 0),
    price_per_share REAL    NOT NULL CHECK (price_per_share >= 0),
    price_currency  TEXT    NOT NULL DEFAULT 'GBP'
                            CHECK (price_currency IN ('GBP','USD','GBp','GBX')),
    fx_rate         REAL,          -- GBP per USD at sale (USD entries only)
    fees            REAL    NOT NULL DEFAULT 0,
    sale_date       TEXT,
    note            TEXT,
    external_id     TEXT,
    created_at      TEXT    NOT NULL
);

-- One share becoming several, or several one (services/splits.py). Trades stay as they
-- were on their day; those before a split are restated when read.
CREATE TABLE IF NOT EXISTS splits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    holding_id  INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
    split_date  TEXT    NOT NULL,          -- the first day traded as new shares
    new_shares  REAL    NOT NULL CHECK (new_shares > 0),
    old_shares  REAL    NOT NULL CHECK (old_shares > 0),
    -- 0 = the user said their figures already allow for it, so stop asking.
    applied     INTEGER NOT NULL DEFAULT 1,
    source      TEXT    NOT NULL DEFAULT 'manual'
                        CHECK (source IN ('manual','yahoo','t212')),
    created_at  TEXT    NOT NULL,
    UNIQUE (holding_id, split_date)
);

CREATE TABLE IF NOT EXISTS dividends (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    holding_id          INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
    ex_date             TEXT,
    pay_date            TEXT,
    amount_per_share    REAL,
    currency            TEXT    NOT NULL DEFAULT 'USD',
    frequency           TEXT,
    source              TEXT    NOT NULL DEFAULT 'manual'
                                CHECK (source IN ('yfinance','manual')),
    status              TEXT    NOT NULL DEFAULT 'announced'
                                CHECK (status IN ('announced','projected','received')),
    shares_at_record    REAL,
    amount_received_gbp REAL,
    note                TEXT,
    external_id         TEXT,
    -- 1 = the user said this payment isn't theirs, so stop asking about it.
    dismissed           INTEGER NOT NULL DEFAULT 0,
    -- Foreign tax taken before amount_received_gbp was paid. NULL = not recorded.
    tax_withheld_gbp    REAL,
    created_at          TEXT    NOT NULL
);

-- One yfinance schedule row per (holding, ex_date); manual rows are unconstrained
-- so the user can record multiple received corrections freely.
CREATE UNIQUE INDEX IF NOT EXISTS ux_div_yf_exdate
    ON dividends(holding_id, ex_date)
    WHERE source = 'yfinance';

CREATE INDEX IF NOT EXISTS ix_div_holding   ON dividends(holding_id);
CREATE INDEX IF NOT EXISTS ix_div_status    ON dividends(status);
CREATE INDEX IF NOT EXISTS ix_pur_holding   ON purchases(holding_id);
CREATE INDEX IF NOT EXISTS ix_sale_holding  ON sales(holding_id);
-- Supports the upcoming-dividend calendar's date-bounded scan.
CREATE INDEX IF NOT EXISTS ix_div_calendar  ON dividends(COALESCE(pay_date, ex_date));

CREATE TABLE IF NOT EXISTS cache (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One row per day: the end-of-day portfolio snapshot for the value-over-time
-- chart. Upserted on portfolio load (last write of the day wins).
CREATE TABLE IF NOT EXISTS snapshots (
    date                TEXT NOT NULL,      -- YYYY-MM-DD (UTC)
    book                TEXT NOT NULL DEFAULT 'all',
    total_value_gbp     REAL,
    total_cost_gbp      REAL,
    price_gain_gbp      REAL,
    total_return_gbp    REAL,
    income_all_time_gbp REAL,
    created_at          TEXT NOT NULL,
    PRIMARY KEY (date, book)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Uninvested cash, one row per account that has any. A Cash ISA holds only cash.
CREATE TABLE IF NOT EXISTS cash_accounts (
    account_type      TEXT PRIMARY KEY
                      CHECK (account_type IN ('GIA','ISA','SIPP','CASH_ISA')),
    cash_gbp          REAL,
    interest_rate_pct REAL,
    source            TEXT NOT NULL DEFAULT 'manual',   -- 'manual' or 't212'
    updated_at        TEXT NOT NULL
);

-- Interest paid on that cash (and, from Trading 212, for lending shares).
CREATE TABLE IF NOT EXISTS cash_interest (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_type TEXT NOT NULL
                 CHECK (account_type IN ('GIA','ISA','SIPP','CASH_ISA')),
    paid_date    TEXT NOT NULL,
    amount_gbp   REAL NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'cash' CHECK (kind IN ('cash','lending')),
    note         TEXT,
    external_id  TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_interest_date ON cash_interest(paid_date);
CREATE UNIQUE INDEX IF NOT EXISTS ux_interest_external_id
    ON cash_interest(external_id) WHERE external_id IS NOT NULL;

-- Conversations with the AI. A chat keeps the service, model, instructions and web
-- setting it started with: some reject a conversation whose beginning has changed.
CREATE TABLE IF NOT EXISTS ai_chats (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    provider    TEXT NOT NULL DEFAULT 'anthropic',
    model       TEXT NOT NULL,
    system      TEXT NOT NULL,
    web         INTEGER NOT NULL DEFAULT 1,
    busy_since  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL REFERENCES ai_chats(id) ON DELETE CASCADE,
    role          TEXT NOT NULL CHECK (role IN ('user','assistant')),
    content       TEXT NOT NULL,      -- JSON, exactly as sent or received
    usage         TEXT,               -- JSON token counts (assistant only)
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ai_msg_chat ON ai_messages(chat_id);
"""

DEFAULT_SETTINGS = {
    "base_currency": "GBP",
    "benchmark_mortgage": "5.0",
    "benchmark_isa": "3.6",
    "alert_threshold_pct": "5.0",
    "us_withholding_pct": "15",      # US tax on dividends with a W-8BEN; 30 without
    "price_cache_minutes": "20",
    "dividend_cache_minutes": "360",
    "news_cache_minutes": "30",
    "benchmark_ticker": "SPY",
    "notify_webhook_type": "none",   # none | mattermost | discord
    "notify_webhook_url": "",
    **appearance.DEFAULTS,           # ui_layout, ui_theme
}


# --------------------------------------------------------------------------- #
# Migrations (additive, idempotent — safe to run on every startup)
# --------------------------------------------------------------------------- #

# SQLite bakes CHECK constraints into the table, so widening the allowed set of
# purchase currencies (adding GBp/GBX pence) means rebuilding the table. Guarded
# by inspecting the live DDL so it runs at most once and never on a fresh DB.
_PURCHASES_REBUILD_FOR_PENCE = """
BEGIN;
CREATE TABLE purchases_new (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    holding_id      INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
    shares          REAL    NOT NULL CHECK (shares > 0),
    price_per_share REAL    NOT NULL CHECK (price_per_share >= 0),
    price_currency  TEXT    NOT NULL DEFAULT 'GBP'
                            CHECK (price_currency IN ('GBP','USD','GBp','GBX')),
    fx_rate         REAL,
    fees            REAL    NOT NULL DEFAULT 0,
    purchase_date   TEXT,
    note            TEXT,
    created_at      TEXT    NOT NULL
);
INSERT INTO purchases_new
    (id, holding_id, shares, price_per_share, price_currency, fx_rate, fees,
     purchase_date, note, created_at)
    SELECT id, holding_id, shares, price_per_share, price_currency, fx_rate,
           fees, purchase_date, note, created_at
    FROM purchases;
DROP TABLE purchases;
ALTER TABLE purchases_new RENAME TO purchases;
CREATE INDEX IF NOT EXISTS ix_pur_holding ON purchases(holding_id);
COMMIT;
"""


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str,
                           decl: str) -> None:
    """Idempotently add a nullable column to an existing table (no-op if present
    or on a fresh DB that already has it from SCHEMA_SQL)."""
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        conn.commit()
        logger.info("added column %s.%s", table, column)


def backfill_levels_set_at(conn: sqlite3.Connection) -> None:
    """For a target or stop-loss from before that day was kept, the holding's last edit is
    the latest it can have been. Does not commit."""
    conn.execute("UPDATE holdings SET levels_set_at = updated_at WHERE levels_set_at IS NULL "
                 "AND (target_price IS NOT NULL OR stop_loss IS NOT NULL)")


def backfill_dividend_snapshots(conn: sqlite3.Connection) -> int:
    """Copy `all`-book snapshots to the `dividend` book where that day has none.

    Snapshots recorded before they were keyed by book are stored as `all`, but the
    value chart reads `dividend`, so without this the chart loses its history
    (also after restoring an older backup). Until the first swing holding exists
    the two books are the same portfolio, so only those days are copied.
    Idempotent; does not commit."""
    first_swing = conn.execute(
        "SELECT MIN(substr(created_at, 1, 10)) AS d FROM holdings "
        "WHERE book = 'swing'").fetchone()["d"]
    cur = conn.execute(
        "INSERT OR IGNORE INTO snapshots(date, book, total_value_gbp, "
        "total_cost_gbp, price_gain_gbp, total_return_gbp, income_all_time_gbp, "
        "created_at) SELECT date, 'dividend', total_value_gbp, total_cost_gbp, "
        "price_gain_gbp, total_return_gbp, income_all_time_gbp, created_at "
        "FROM snapshots WHERE book = 'all' AND (? IS NULL OR date < ?)",
        (first_swing, first_swing))
    if cur.rowcount > 0:
        logger.info("copied %d snapshot(s) to the dividend book", cur.rowcount)
    return cur.rowcount


def _migrate_snapshots_add_book(conn: sqlite3.Connection) -> None:
    """Rebuild snapshots table to add book column with composite PK (date, book) (VCAP-03)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(snapshots)")}
    if not cols or "book" in cols:
        return
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.executescript(
            """
            BEGIN;
            CREATE TABLE snapshots_new (
                date                TEXT NOT NULL,
                book                TEXT NOT NULL DEFAULT 'all',
                total_value_gbp     REAL,
                total_cost_gbp      REAL,
                price_gain_gbp      REAL,
                total_return_gbp    REAL,
                income_all_time_gbp REAL,
                created_at          TEXT NOT NULL,
                PRIMARY KEY (date, book)
            );
            INSERT INTO snapshots_new
                (date, book, total_value_gbp, total_cost_gbp, price_gain_gbp,
                 total_return_gbp, income_all_time_gbp, created_at)
                SELECT date, 'all', total_value_gbp, total_cost_gbp, price_gain_gbp,
                       total_return_gbp, income_all_time_gbp, created_at
                FROM snapshots;
            DROP TABLE snapshots;
            ALTER TABLE snapshots_new RENAME TO snapshots;
            COMMIT;
            """
        )
        logger.info("migrated snapshots table to composite PK (date, book)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def _migrate_purchases_allow_pence(conn: sqlite3.Connection) -> None:
    """Widen purchases.price_currency to allow GBp/GBX (pence) on existing DBs."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='purchases'"
    ).fetchone()
    ddl = row["sql"] if row else None
    if not ddl or "price_currency" not in ddl or "CHECK" not in ddl:
        return  # no table or no constraint to widen
    if "'GBp'" in ddl:
        return  # already migrated (or fresh DB built from current SCHEMA_SQL)

    # PRAGMA must be toggled outside a transaction to take effect.
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.executescript(_PURCHASES_REBUILD_FOR_PENCE)
        logger.info("migrated purchases.price_currency to allow pence (GBp/GBX)")
    except Exception:  # noqa: BLE001 - keep the app up on the old schema
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        logger.exception(
            "purchases pence migration failed; leaving existing schema intact")
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


_HOLDING_COLUMNS = (
    "id", "ticker", "name", "sector", "country", "currency", "account_type",
    "withholding_pct", "book", "target_price", "stop_loss", "alert_threshold_pct",
    "notes", "created_at", "updated_at", "levels_set_at")


def _migrate_holdings_accounts(conn: sqlite3.Connection) -> None:
    """Let one ticker be held in several accounts, and add the SIPP. Both are baked
    into the table (UNIQUE and CHECK), so it is rebuilt: SQLite's documented steps,
    in one transaction that is undone if any trade or dividend would lose its
    holding. Runs once; every column must exist by now."""
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                       "AND name='holdings'").fetchone()["sql"]
    if "'SIPP'" in ddl:
        return
    new_table = SCHEMA_SQL[SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS holdings"):]
    new_table = new_table[:new_table.index(");\n") + 2].replace(
        "IF NOT EXISTS holdings", "holdings_new", 1)
    columns = ", ".join(_HOLDING_COLUMNS)
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")  # only takes effect outside a transaction
    try:
        conn.execute("BEGIN IMMEDIATE")
        seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'holdings'").fetchone()
        conn.execute(new_table)
        conn.execute(f"INSERT INTO holdings_new ({columns}) SELECT {columns} FROM holdings")
        conn.execute("DROP TABLE holdings")
        conn.execute("ALTER TABLE holdings_new RENAME TO holdings")
        if seq:  # never reuse the id of a deleted holding
            conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'holdings'",
                         (seq["seq"],))
        lost = conn.execute("PRAGMA foreign_key_check").fetchall()
        if lost:
            raise sqlite3.IntegrityError(f"{len(lost)} row(s) would lose their holding")
        conn.commit()
        logger.info("holdings can now be held in several accounts (GIA, ISA, SIPP)")
    except Exception:  # noqa: BLE001 - keep the app up on the old table
        conn.rollback()
        logger.exception("holdings account migration failed; the table is unchanged")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def seed_default_settings(conn: sqlite3.Connection) -> None:
    """Insert any missing default settings without overwriting user values.
    Does not commit (callers own the transaction)."""
    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
            (key, value),
        )


@contextlib.contextmanager
def _setup_lock(db_path: str | None) -> Iterator[None]:
    """One process at a time through init_db. Gunicorn's workers all start at
    once, and on a new or migrating database they would otherwise race: SQLite's
    busy timeout doesn't cover the switch to WAL, and two workers could both add
    the same column."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX dev machine, one process
        yield
        return
    path = db_path or Config.DB_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(f"{path}.init.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # released when the file is closed
        yield


def init_db(db_path: str | None = None) -> None:
    """Create the schema and seed default settings. Idempotent, and safe to run
    from several processes at once."""
    with _setup_lock(db_path):
        _init_db(db_path)


def _init_db(db_path: str | None) -> None:
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(SCHEMA_SQL)
        _migrate_purchases_allow_pence(conn)
        _migrate_snapshots_add_book(conn)
        _add_column_if_missing(conn, "holdings", "sector", "TEXT")
        _add_column_if_missing(
            conn,
            "holdings",
            "book",
            "TEXT NOT NULL DEFAULT 'dividend' CHECK (book IN ('swing','dividend'))",
        )
        _add_column_if_missing(conn, "purchases", "external_id", "TEXT")
        _add_column_if_missing(conn, "sales", "external_id", "TEXT")
        _add_column_if_missing(conn, "dividends", "external_id", "TEXT")
        _add_column_if_missing(conn, "dividends", "dismissed",
                               "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "dividends", "tax_withheld_gbp", "REAL")
        _add_column_if_missing(conn, "holdings", "country", "TEXT")
        _add_column_if_missing(conn, "holdings", "withholding_pct", "REAL")
        _add_column_if_missing(conn, "holdings", "levels_set_at", "TEXT")
        _migrate_holdings_accounts(conn)
        backfill_levels_set_at(conn)
        _add_column_if_missing(conn, "ai_chats", "provider", "TEXT NOT NULL DEFAULT 'anthropic'")
        backfill_dividend_snapshots(conn)
        conn.executescript(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_pur_external_id
                ON purchases(external_id) WHERE external_id IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS ux_sale_external_id
                ON sales(external_id) WHERE external_id IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS ux_div_external_id
                ON dividends(external_id) WHERE external_id IS NOT NULL;
            """
        )
        seed_default_settings(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
    finally:
        conn.close()
