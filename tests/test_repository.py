"""Repository CRUD + cascade-delete + yfinance upsert behaviour."""
import sqlite3

import pytest


def test_cascade_delete(app):
    with app.app_context():
        from app import repository as repo
        hid = repo.create_holding(ticker="ZZZ")
        repo.create_purchase(holding_id=hid, shares=5, price_per_share=10)
        repo.create_dividend(holding_id=hid, status="received",
                             amount_received_gbp=12.0)
        assert repo.list_purchases(hid)
        assert repo.list_dividends(holding_id=hid)

        assert repo.delete_holding(hid) is True
        assert repo.list_purchases(hid) == []
        assert repo.list_dividends(holding_id=hid) == []


def test_settings_whitelist(app):
    with app.app_context():
        from app import repository as repo
        repo.update_settings({"benchmark_isa": "4.2", "evil_key": "x"})
        s = repo.get_settings()
        assert s["benchmark_isa"] == "4.2"
        assert "evil_key" not in s


def test_yfinance_upsert_preserves_manual(app):
    with app.app_context():
        from app import repository as repo
        hid = repo.create_holding(ticker="MAIN")
        # A manual received correction on the same ex-date must survive a sync.
        repo.create_dividend(holding_id=hid, ex_date="2026-03-01", source="manual",
                             status="received", amount_received_gbp=40.0)
        repo.upsert_yfinance_dividend(holding_id=hid, ex_date="2026-03-01",
                                      amount_per_share=0.5)
        repo.upsert_yfinance_dividend(holding_id=hid, ex_date="2026-03-01",
                                      amount_per_share=0.6)  # update, not duplicate

        rows = repo.list_dividends(holding_id=hid)
        manual = [r for r in rows if r["source"] == "manual"]
        yf = [r for r in rows if r["source"] == "yfinance"]
        assert len(manual) == 1 and manual[0]["amount_received_gbp"] == 40.0
        assert len(yf) == 1 and yf[0]["amount_per_share"] == 0.6


def test_holding_ticker_uppercased(app):
    with app.app_context():
        from app import repository as repo
        hid = repo.create_holding(ticker="main")
        assert repo.get_holding(hid)["ticker"] == "MAIN"
        assert repo.get_holding_by_ticker("main", "GIA")["id"] == hid


def test_sales_crud_and_cascade(app):
    with app.app_context():
        from app import repository as repo
        hid = repo.create_holding(ticker="SELLME")
        repo.create_purchase(holding_id=hid, shares=100, price_per_share=10,
                             price_currency="GBP")
        sid = repo.create_sale(holding_id=hid, shares=40, price_per_share=15,
                               price_currency="GBP")
        assert repo.get_sale(sid)["shares"] == 40
        assert len(repo.list_sales(hid)) == 1
        assert repo.delete_holding(hid) is True
        assert repo.list_sales(hid) == []  # cascade-deleted with the holding


def test_snapshots_upsert_is_one_row_per_day(app):
    with app.app_context():
        from app import repository as repo
        repo.upsert_snapshot(date="2026-07-01", total_value_gbp=100.0,
                             total_cost_gbp=90.0, price_gain_gbp=10.0,
                             total_return_gbp=12.0, income_all_time_gbp=2.0)
        repo.upsert_snapshot(date="2026-07-01", total_value_gbp=105.0,
                             total_cost_gbp=90.0, price_gain_gbp=15.0,
                             total_return_gbp=17.0, income_all_time_gbp=2.0)
        rows = repo.list_snapshots()
        assert len(rows) == 1  # same date overwrites
        assert rows[0]["total_value_gbp"] == 105.0


def test_pence_purchase_stored(app):
    """Fresh schema accepts a GBp (pence) purchase currency."""
    with app.app_context():
        from app import repository as repo
        hid = repo.create_holding(ticker="BRSC.L", currency="GBp")
        pid = repo.create_purchase(holding_id=hid, shares=2400,
                                   price_per_share=268.95, price_currency="GBp")
        p = repo.get_purchase(pid)
        assert p["price_currency"] == "GBp"
        assert p["price_per_share"] == 268.95


def test_migration_widens_price_currency_for_pence(tmp_path):
    """The idempotent migration lets an OLD (GBP/USD-only) DB accept pence."""
    from app import db
    conn = sqlite3.connect(str(tmp_path / "old.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE holdings (id INTEGER PRIMARY KEY, ticker TEXT);
        CREATE TABLE purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            holding_id INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
            shares REAL NOT NULL CHECK (shares > 0),
            price_per_share REAL NOT NULL CHECK (price_per_share >= 0),
            price_currency TEXT NOT NULL DEFAULT 'GBP'
                CHECK (price_currency IN ('GBP','USD')),
            fx_rate REAL, fees REAL NOT NULL DEFAULT 0, purchase_date TEXT,
            note TEXT, created_at TEXT NOT NULL);
        """
    )
    conn.execute("INSERT INTO holdings(id,ticker) VALUES (1,'BRSC.L')")
    conn.execute("INSERT INTO purchases(holding_id,shares,price_per_share,"
                 "price_currency,created_at) VALUES (1,2400,0.26891,'GBP','t')")
    conn.commit()

    # Pence rejected before migration.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO purchases(holding_id,shares,price_per_share,"
                     "price_currency,created_at) VALUES (1,10,268.95,'GBp','t')")
    conn.rollback()

    db._migrate_purchases_allow_pence(conn)

    # Existing data preserved...
    row = conn.execute("SELECT shares, price_currency FROM purchases "
                       "WHERE holding_id=1").fetchone()
    assert (row["shares"], row["price_currency"]) == (2400.0, "GBP")
    # ...pence now accepted...
    conn.execute("INSERT INTO purchases(holding_id,shares,price_per_share,"
                 "price_currency,created_at) VALUES (1,2400,268.95,'GBp','t')")
    conn.commit()
    # ...garbage still rejected...
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO purchases(holding_id,shares,price_per_share,"
                     "price_currency,created_at) VALUES (1,1,1,'EUR','t')")
    conn.rollback()
    # ...and a second run is a harmless no-op.
    db._migrate_purchases_allow_pence(conn)
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


def test_migration_v2_to_v3_adds_book_and_external_id(tmp_path):
    """Existing v2 DB rows migrate cleanly: holdings default to 'dividend',
    nullable external_id + partial unique indexes are added, idempotently."""
    from app import db

    db_path = tmp_path / "v2.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE holdings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL UNIQUE,
            name TEXT,
            sector TEXT,
            currency TEXT NOT NULL DEFAULT 'USD',
            account_type TEXT NOT NULL DEFAULT 'GIA' CHECK (account_type IN ('ISA','GIA')),
            target_price REAL,
            stop_loss REAL,
            alert_threshold_pct REAL NOT NULL DEFAULT 5.0,
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            holding_id INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
            shares REAL NOT NULL CHECK (shares > 0),
            price_per_share REAL NOT NULL CHECK (price_per_share >= 0),
            price_currency TEXT NOT NULL DEFAULT 'GBP'
                CHECK (price_currency IN ('GBP','USD','GBp','GBX')),
            fx_rate REAL,
            fees REAL NOT NULL DEFAULT 0,
            purchase_date TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            holding_id INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
            shares REAL NOT NULL CHECK (shares > 0),
            price_per_share REAL NOT NULL CHECK (price_per_share >= 0),
            price_currency TEXT NOT NULL DEFAULT 'GBP'
                CHECK (price_currency IN ('GBP','USD','GBp','GBX')),
            fx_rate REAL,
            fees REAL NOT NULL DEFAULT 0,
            sale_date TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE dividends (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            holding_id INTEGER NOT NULL REFERENCES holdings(id) ON DELETE CASCADE,
            ex_date TEXT,
            pay_date TEXT,
            amount_per_share REAL,
            currency TEXT NOT NULL DEFAULT 'USD',
            frequency TEXT,
            source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('yfinance','manual')),
            status TEXT NOT NULL DEFAULT 'announced'
                CHECK (status IN ('announced','projected','received')),
            shares_at_record REAL,
            amount_received_gbp REAL,
            note TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO holdings(id, ticker, created_at, updated_at)
            VALUES (1, 'MAIN', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO purchases(holding_id, shares, price_per_share, price_currency, created_at)
            VALUES (1, 100, 20.0, 'GBP', '2026-01-01T00:00:00Z');
        INSERT INTO sales(holding_id, shares, price_per_share, price_currency, sale_date, created_at)
            VALUES (1, 10, 25.0, 'GBP', '2026-02-01', '2026-02-01T00:00:00Z');
        INSERT INTO dividends(holding_id, pay_date, status, amount_received_gbp, created_at)
            VALUES (1, '2026-03-01', 'received', 50.0, '2026-03-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    # Run init_db twice to verify strict idempotency.
    db.init_db(str(db_path))
    db.init_db(str(db_path))

    migrated = db.connect(str(db_path))
    try:
        h = migrated.execute("SELECT ticker, book FROM holdings WHERE id=1").fetchone()
        assert (h["ticker"], h["book"]) == ("MAIN", "dividend")

        ver = migrated.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        assert ver["value"] == str(db.SCHEMA_VERSION)

        # Existing rows survived with external_id = NULL.
        assert migrated.execute("SELECT external_id FROM purchases").fetchone()["external_id"] is None
        assert migrated.execute("SELECT external_id FROM sales").fetchone()["external_id"] is None
        assert migrated.execute("SELECT external_id FROM dividends").fetchone()["external_id"] is None

        # Multiple NULL external_ids allowed, duplicates rejected.
        migrated.execute(
            "INSERT INTO purchases(holding_id, shares, price_per_share, created_at) "
            "VALUES (1, 5, 10, 't')"
        )
        migrated.execute(
            "INSERT INTO purchases(holding_id, shares, price_per_share, external_id, created_at) "
            "VALUES (1, 5, 10, 't212:order:1', 't')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "INSERT INTO purchases(holding_id, shares, price_per_share, external_id, created_at) "
                "VALUES (1, 5, 10, 't212:order:1', 't')"
            )
        migrated.rollback()

        # Invalid book rejected by CHECK constraint.
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "INSERT INTO holdings(ticker, book, created_at, updated_at) "
                "VALUES ('BAD', 'crypto', 't', 't')"
            )
        migrated.rollback()
    finally:
        migrated.close()


def test_book_filtering_and_idempotent_external_inserts(app):
    with app.app_context():
        from app import repository as repo

        h_sw = repo.create_holding(ticker="NVDA", book="swing")
        h_dv = repo.create_holding(ticker="MAIN", book="dividend")
        assert [h["ticker"] for h in repo.list_holdings(book="swing")] == ["NVDA"]
        assert [h["ticker"] for h in repo.list_holdings(book="dividend")] == ["MAIN"]
        assert repo.count_holdings_by_book() == {"swing": 1, "dividend": 1}

        p1 = repo.insert_purchase_if_new(
            holding_id=h_sw, shares=5, price_per_share=100.0,
            purchase_date="2026-06-01", external_id="t212:order:10",
        )
        p2 = repo.insert_purchase_if_new(
            holding_id=h_sw, shares=5, price_per_share=100.0,
            purchase_date="2026-06-01", external_id="t212:order:10",
        )
        assert p1 is not None and p2 is None
        assert len(repo.list_purchases(h_sw)) == 1

        s1 = repo.insert_sale_if_new(
            holding_id=h_sw, shares=2, price_per_share=120.0,
            sale_date="2026-06-10", external_id="t212:order:11",
        )
        s2 = repo.insert_sale_if_new(
            holding_id=h_sw, shares=2, price_per_share=120.0,
            sale_date="2026-06-10", external_id="t212:order:11",
        )
        assert s1 is not None and s2 is None
        assert len(repo.list_sales(h_sw)) == 1

        d1 = repo.insert_dividend_if_new(
            holding_id=h_dv, pay_date="2026-06-15",
            amount_received_gbp=12.5, external_id="t212:div:abc",
        )
        d2 = repo.insert_dividend_if_new(
            holding_id=h_dv, pay_date="2026-06-15",
            amount_received_gbp=12.5, external_id="t212:div:abc",
        )
        assert d1 is not None and d2 is None
        assert len(repo.list_dividends(holding_id=h_dv)) == 1

        # CHECK constraint still enforced on idempotent inserts.
        with pytest.raises(sqlite3.IntegrityError):
            repo.insert_purchase_if_new(
                holding_id=h_sw, shares=-1, price_per_share=10.0,
                external_id="t212:order:bad",
            )
