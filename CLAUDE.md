# Vigil Capital — Self-Hosted Stock & Dividend Dashboard

A single-user, self-hosted personal finance dashboard for one UK investor: shares and funds
from the US, UK and Europe, in several accounts, from a few holdings to a few hundred. Home
currency is **GBP**, whatever currency a share trades in.

> This file is the architectural contract. Every module conforms to the data
> model, currency conventions, and API contract defined here. Read it before
> changing anything.

---

## 1. Goals & non-goals

**Goals**
- Four tabs (**Swing**, the default; **Dividends**; **Money made**; **Ask**) with
  per-holding `book` classification (`'swing'` or `'dividend'`).
- Track holdings with multiple purchase tranches and weighted-average cost.
- Show price gain/loss **and** total return (price + dividends) in £ and %.
- Track chronological **realised profit over time** (stock gains + received
  dividends) with UK HMRC share-matching and a closed-trades ledger.
- Swing metrics: `days_held` counter (highlighting ≥14d positions) and
  target-sell / stop-loss proximity indicators.
- Pull live prices, FX, dividend schedules, and news from **yfinance**.
- Optional read-only **Trading 212** auto-sync, for Invest and Stocks ISA (§8b).
- Income after **foreign tax** taken at source (US withholding), per account (§3a).
- **Accounts**: GIA, Stocks ISA, SIPP and Cash ISA, with cash and interest (§8b).
- Optional **AI review** with Claude, Gemini, Lumo or the user's own Ollama, that can
  read the portfolio and can't change it (§8c).
- Project dividend income; track received income (30d / 12m / all-time).
- Upcoming ex-dividend / pay-date calendar.
- Target-sell / stop-loss monitoring with "approaching" and "breached" flags.
- Yield-on-cost / yield-on-value vs configurable benchmarks (mortgage, ISA).
- Allocation view (table + chart) to spot overweight positions.
- Per-ticker news feed.
- CSV export and a persistent SQLite store that survives container rebuilds.

**Non-goals (v1)**
- No multi-user. Signing in is **always required** and has no off switch: one password,
  or a sign-in proxy's header. CSRF and Host-header (DNS-rebinding) protection are always
  on too (§12). The only DB-stored secret is the optional webhook URL; the Trading 212
  and AI keys are in a private file or the environment (§8d).
- No order placement or write brokerage integration (Trading 212 sync is strictly
  read-only). No tax-lot accounting beyond UK HMRC share matching (Section 104).
- No real-time streaming; data is polled and cached.

---

## 2. Tech stack

| Layer       | Choice                                                        |
|-------------|---------------------------------------------------------------|
| Backend     | Python 3.15, Flask (app-factory + blueprints)                 |
| WSGI server | gunicorn (production), Flask dev server (local)               |
| Persistence | SQLite (WAL mode, foreign keys ON), stored on a named volume  |
| Market data | yfinance (prices, dividends, FX via `GBPUSD=X`); news from Yahoo Finance RSS |
| Frontend    | Server-rendered Jinja2 shell + vanilla JS (fetch) + CSS       |
| Charts      | Hand-drawn SVG charts (donut, lines, bars) — **no external JS/CDN deps** |
| Typeface    | Archivo; JetBrains Mono in the Terminal theme (both SIL OFL), from `static/fonts/` |
| Container   | Dockerfile + docker-compose, `restart: unless-stopped`        |

Rationale for vanilla JS + no CDN: keeps the tool fully self-hosted and
offline-capable, avoids supply-chain exposure, and there is no build step.

---

## 3. Currency model (read carefully — this is the subtle part)

- **Home/base currency: GBP.** All portfolio values, gains, returns, and income
  totals are presented in GBP.
- Instruments are quoted in their **native exchange currency** by yfinance, and
  the current price / target / stop-loss are expressed and displayed in that
  native currency — that is the number the user watches against the quote.
  - **US stocks → USD ($).** The common case.
  - **UK LSE stocks & investment trusts (e.g. `BRSC.L`) → GBp (pence).** yfinance
    returns `currency: "GBp"` and a price in **pence** (e.g. `1450` = £14.50).
  - **A few LSE instruments → GBP (£)** directly.
  - London symbols require the `.L` suffix on Yahoo (plain `BRSC` returns no
    data). Enter the full Yahoo symbol.
- **Native → GBP conversion** (`core/portfolio.py::gbp_conversion_factor`), driven
  by the **live quote currency** (`market["currency"]`, falling back to the stored
  `holdings.currency`):
  - `USD`  → multiply by `gbp_per_usd` (the FX rate).
  - `GBP`  → factor `1.0` (already sterling — **no FX applied**).
  - `GBp`/`GBX` (pence) → factor `0.01` (÷100 — **no FX applied**).
  - Anything else (EUR, CHF, …) → its own rate, `{CUR}GBP=X`, fetched by
    `services/fx.py::get_rates` and passed to the engine as `rates`. Without a
    rate the factor is `None` and the holding shows as **unpriced**: never value
    a currency at the dollar rate.
  - ⚠ Pence (`GBp`) and pounds (`GBP`) differ **only by the case of the final
    letter**, so the pence test is **case-sensitive**.
- **FX convention:** we fetch `GBPUSD=X` from yfinance, which is **USD per 1
  GBP** (e.g. `1.27`). We derive and store the working rate as
  `gbp_per_usd = 1 / GBPUSD` (e.g. `0.787`). To convert a USD amount to GBP:
  `gbp = usd * gbp_per_usd`. FX is applied **only** to USD-quoted amounts.
- **Cost basis:** a purchase stores `price_per_share` in a declared
  `price_currency` (`GBP` default, `USD`, or `GBp`/pence for UK stocks quoted in
  pence — enter the price the way your broker shows it).
  - If `price_currency == 'GBP'`: `cost_gbp = shares * price_per_share`.
  - If `price_currency == 'GBp'` (pence): `cost_gbp = shares * price_per_share
    / 100`. No FX (it is already sterling). `'GBX'` is accepted as an alias and
    canonicalised to `'GBp'`.
  - If `price_currency == 'USD'`: `cost_gbp = shares * price_per_share *
    fx_gbp_per_usd_at_purchase`. The purchase optionally stores
    `fx_rate` (GBP per USD at purchase). When a USD purchase has a
    `purchase_date` but no `fx_rate`, the historical `GBPUSD=X` for that date is
    auto-fetched and stored (best-effort). If still absent, the **current** FX
    rate is used, the figure is flagged `fx_approximate = true` (shown as "≈"),
    and `fx.backfill_trade_rates` retries hourly until the rate is known. (A trade
    entered on the day it happens has no closing rate yet.)
  - ⚠ Pence (`GBp`) vs pounds (`GBP`) differ only by case; `price_currency`
    parsing preserves case and treats the exact token `GBp` as pence.
- A UK investor's realised return legitimately includes FX movement. We do **not**
  strip FX out: `current_value_gbp` uses the live rate, `cost_gbp` uses the
  purchase-time GBP cost, and the difference (which blends price + FX) is the
  reported price gain. This matches what the user actually experiences.
- Dividends are paid in the instrument's **native quote currency** (USD for US
  stocks, GBp/pence for UK trusts). Each dividend row stores its `currency`
  (yfinance-synced rows inherit the quote currency); announced/projected amounts
  are converted to GBP via the same `gbp_conversion_factor` (FX only for USD).
  Actual *received* dividends are stored as the real GBP amount the user enters
  (`amount_received_gbp`), for accuracy.
- Each computed holding in the `/api/portfolio` payload carries a
  `quote_currency` field (the native currency the price/target/stop are in) so
  the UI renders the correct unit (`$` / `£` / trailing `p`).

---

## 3a. Tax taken from dividends before they are paid

`core.withholding_pct(holding, market, us_pct)` is the only place this is decided:
1. `holdings.withholding_pct`, if set (other countries; US REITs in a SIPP).
2. SIPP: 0. The US exempts pensions, but **not ISAs**.
3. US companies (by Yahoo's `country`, kept on the holding; without one, a USD share
   with no exchange suffix): the `us_withholding_pct` setting, 15 with a W-8BEN form.
4. Everything else: 0.

- Amounts **per share** are always before tax; `amount_received_gbp` is always what
  arrived. So anything worked out from a per-share amount (projected income, yields,
  calendar, a received row with no £ amount) has the tax taken off, and a typed or
  broker £ amount never does.
- `dividends.tax_withheld_gbp` is what was taken, if known; NULL means estimate it.
- UK tax years use the amount **before** foreign tax, with that tax beside it, because
  HMRC taxes the gross and credits the foreign tax. Only GIA counts.
- Until 2026-12-29 the "Received" button suggested the gross amount.
  `GET /api/dividends/before-tax` lists records that still look like that; nothing is
  changed until the user answers. Records from the broker are never questioned. Dollar
  amounts are compared at the rate of their day; without one the record is left out.

---

## 4. Data model (SQLite)

All timestamps are ISO-8601 UTC strings (`YYYY-MM-DDTHH:MM:SSZ`). Dates are
`YYYY-MM-DD`. Money is stored as `REAL`. `PRAGMA foreign_keys = ON`.

### `holdings` — one row per ticker position
| column             | type    | notes                                              |
|--------------------|---------|----------------------------------------------------|
| id                 | INTEGER | PK                                                 |
| ticker             | TEXT    | NOT NULL, stored UPPERCASE; UNIQUE with `account_type` |
| name               | TEXT    | company long name (fetched, nullable)              |
| sector             | TEXT    | GICS-ish sector (fetched, nullable)                |
| currency           | TEXT    | native quote currency, default `'USD'`             |
| account_type       | TEXT    | `'GIA'` (default), `'ISA'` or `'SIPP'`             |
| country            | TEXT    | where the company is based (from Yahoo), nullable  |
| withholding_pct    | REAL    | foreign tax on dividends, %; NULL = automatic (§3a) |
| book               | TEXT    | `'swing'` or `'dividend'`, default `'dividend'`    |
| target_price       | REAL    | sell target in native (USD) currency, nullable     |
| stop_loss          | REAL    | stop-loss in native (USD) currency, nullable        |
| alert_threshold_pct| REAL    | "approaching" band %, default from settings (5.0)  |
| notes              | TEXT    | nullable                                           |
| created_at         | TEXT    | ISO                                                |
| updated_at         | TEXT    | ISO, any edit                                      |
| levels_set_at      | TEXT    | ISO, when the target or stop-loss last changed; NULL without either |

Shares and cost are **derived** from `purchases`, never stored on `holdings`.

### `purchases` — tranches
| column         | type    | notes                                                |
|----------------|---------|------------------------------------------------------|
| id             | INTEGER | PK                                                   |
| holding_id     | INTEGER | FK → holdings(id) ON DELETE CASCADE                  |
| shares         | REAL    | NOT NULL, > 0                                        |
| price_per_share| REAL    | NOT NULL, ≥ 0, in `price_currency`                   |
| price_currency | TEXT    | `'GBP'` (default), `'USD'`, or `'GBp'`/`'GBX'` (pence) |
| fx_rate        | REAL    | GBP per USD at purchase, nullable (USD purchases)    |
| fees           | REAL    | optional, in GBP, default 0                          |
| purchase_date  | TEXT    | date, nullable                                       |
| note           | TEXT    | nullable                                             |
| external_id    | TEXT    | nullable, unique where not null (idempotent sync)    |
| created_at     | TEXT    | ISO                                                  |

### `sales` — disposals / partial sells (mirrors `purchases`)
| column         | type    | notes                                              |
|----------------|---------|----------------------------------------------------|
| id             | INTEGER | PK                                                 |
| holding_id     | INTEGER | FK → holdings(id) ON DELETE CASCADE                |
| shares         | REAL    | NOT NULL, > 0                                       |
| price_per_share| REAL    | NOT NULL, ≥ 0, in `price_currency`                 |
| price_currency | TEXT    | `'GBP'`/`'USD'`/`'GBp'`/`'GBX'`                    |
| fx_rate        | REAL    | GBP per USD at sale, nullable (auto-filled)         |
| fees           | REAL    | GBP, default 0 (deducted from proceeds)            |
| sale_date      | TEXT    | date (required by the API; legacy rows may be null) |
| note           | TEXT    | nullable                                           |
| external_id    | TEXT    | nullable, unique where not null (idempotent sync)  |
| created_at     | TEXT    | ISO                                                |

Realised gains follow **HMRC share matching** (`core.section104_pool`): each
disposal is matched first with shares bought the **same day**, then with shares
bought in the **next 30 days** ("bed & breakfast"), and only then out of the
**Section 104 pool** (weighted-average cost of everything else, in date order).
Same-day buys (and sells) are aggregated. Undated purchases join the pool first;
undated legacy sales count as the most recent event. The API rejects undated
sales and any sale that disposes of more shares than held at that date
(`core.first_oversell`), including back-dated sales that would leave a later
one short.

### `splits` — one share becoming several, or several one
`holding_id`, `split_date` (the first day traded as new shares), `new_shares`, `old_shares`
(3 and 1 for "3 for 1"), `applied`, `source` (`manual`/`t212`), unique per holding and day.
- Trades are stored as they were on their day and **never rewritten**.
  `core.restate_for_splits` gives the trades before a split its ratio in shares and the
  inverse in price, so cost is unchanged. Read trades for any sum through
  `dashboard.load_trades` or `splits.trades`, never straight from the tables.
- `applied = 0` records the answer "my figures already allow for it".
- **The target and stop-loss move with a split** if they were set before it
  (`levels_set_at`, never `updated_at`: saving a note is not setting a stop).
  `splits.record` says what it did (`target_price`, `stop_loss`, `levels_kept`).
- **Until it is recorded** (at most 14 days), a held share with a published split has
  `split_waiting`. An alert that it explains is held (`held_alert`), with a message about the
  split instead, and the day's value is not stored (`history_waits_for`).
- **Yahoo's list** comes with the dividend info (one download). After a price moves by 8% or
  more it is read again at once, and once more an hour later, as the price can show a split
  first; until then the day's value waits. A sync always asks again where counts differ.
- A dividend typed as an amount per share, for a day before a recorded split, gets the
  shares of that day in `shares_at_record`: the amount was for those.
- **Yahoo's list is not proof.** It includes price adjustments for spin-offs (AT&T, 1.324 in
  2022). For a synced holding a split is recorded only if it makes the count equal the
  broker's; for a typed one the user is asked, and ratios no company would choose are left
  out (`splits.as_shares`).

### `dividends` — announced/projected schedule **and** received records
| column           | type    | notes                                                       |
|------------------|---------|-------------------------------------------------------------|
| id               | INTEGER | PK                                                          |
| holding_id       | INTEGER | FK → holdings(id) ON DELETE CASCADE                         |
| ex_date          | TEXT    | date, nullable for pure pay records                        |
| pay_date         | TEXT    | date, nullable                                              |
| amount_per_share | REAL    | in `currency` (USD), nullable for received-as-total        |
| currency         | TEXT    | default `'USD'`                                             |
| frequency        | TEXT    | `monthly`/`quarterly`/`semiannual`/`annual`/null           |
| source           | TEXT    | `'yfinance'` or `'manual'`                                  |
| status           | TEXT    | `'announced'`, `'projected'`, or `'received'`               |
| shares_at_record | REAL    | shares held at ex-date (received), nullable                |
| amount_received_gbp | REAL | actual GBP received (manual received entries), nullable     |
| note             | TEXT    | nullable                                                    |
| external_id      | TEXT    | nullable, unique where not null (idempotent sync)           |
| dismissed        | INTEGER | 1 = "not paid to me": left out of the calendar and confirm list |
| tax_withheld_gbp | REAL    | foreign tax taken before payment, nullable (§3a)            |
| created_at       | TEXT    | ISO                                                         |

- Dedup key for yfinance rows: `(holding_id, ex_date, source='yfinance')` —
  upserted on refresh so manual edits to *received* rows are never clobbered.
  A known `pay_date` is kept when a later sync has none, and projected rows whose
  ex-date Yahoo has since revised are deleted (`prune_superseded_dividends`).
- "Received income" = sum over `status='received'` of
  `amount_received_gbp` if present, else
  `amount_per_share * shares_at_record(or current shares) * current_fx`.

### `cash_accounts`, `cash_interest` — uninvested cash and the interest on it
`cash_accounts` has one row per `account_type` (`GIA`, `ISA`, `SIPP`, `CASH_ISA`):
`cash_gbp`, `interest_rate_pct`, `source` (`manual`/`t212`), `updated_at`.
`cash_interest`: `account_type`, `paid_date`, `amount_gbp`, `kind` (`cash`/`lending`),
`note`, `external_id` (unique where not null). Cash is never part of a book's value.

### `ai_chats`, `ai_messages` — AI conversations (§8c)
`ai_chats.provider` is `anthropic`, `gemini`, `lumo` or `ollama`, and a message's content
is in that service's format, exactly as sent and received, and only ever added to. Not in the
JSON backup (the nightly database dump has them).

### `cache` — DB-backed TTL cache for all external calls
| column      | type    | notes                                  |
|-------------|---------|----------------------------------------|
| key         | TEXT    | PK (e.g. `price:MAIN`, `fx:GBPUSD`, `news:ALL`) |
| value       | TEXT    | JSON payload                           |
| fetched_at  | TEXT    | ISO                                    |
| ttl_seconds | INTEGER | entry TTL                              |

Survives container restart (it's in the DB on the volume), so a reboot does not
immediately hammer yfinance. Manual refresh *expires* the relevant keys (backdates
`fetched_at`) rather than deleting them, so the last good value can still be
served stale if the refetch fails.

### `snapshots` — daily portfolio value-over-time series
| column              | type | notes                                      |
|---------------------|------|--------------------------------------------|
| date                | TEXT | `YYYY-MM-DD` UTC; PK is `(date, book)`     |
| book                | TEXT | `'all'` or `'dividend'` (the value chart reads `dividend`) |
| total_value_gbp     | REAL | end-of-day value (last write of the day)   |
| total_cost_gbp      | REAL |                                            |
| price_gain_gbp      | REAL |                                            |
| total_return_gbp    | REAL |                                            |
| income_all_time_gbp | REAL |                                            |
| created_at          | TEXT | ISO                                        |

Not written while a price is missing, or may be a split's (§4 splits).
Upserted by the background checks (§5) and on each `GET /api/portfolio` for `all`
or `dividend`, so a daily point accrues. `backfill_dividend_snapshots` copies older
`all` rows to `dividend` for days before the first swing holding, when the two were
the same portfolio (also after restoring a backup from before `book` existed).

### `settings` — key/value config (seeded with defaults)
| key                  | default | meaning                                  |
|----------------------|---------|------------------------------------------|
| base_currency        | `GBP`   | home currency                            |
| benchmark_mortgage   | `5.0`   | mortgage rate % (yield benchmark)        |
| benchmark_isa        | `3.6`   | ISA/savings rate % (yield benchmark)     |
| alert_threshold_pct  | `5.0`   | default "approaching" band %             |
| us_withholding_pct   | `15`    | US tax on dividends (30 without a W-8BEN) |
| price_cache_minutes  | `20`    | TTL for price/FX cache                   |
| dividend_cache_minutes | `360` | TTL for dividend schedule cache (6h)     |
| news_cache_minutes   | `30`    | TTL for news cache                       |
| benchmark_ticker     | `SPY`   | index for the value-chart comparison     |
| notify_webhook_type  | `none`  | `none` / `mattermost` / `discord`        |
| notify_webhook_url   | (empty) | incoming-webhook URL for alerts          |
| ui_layout            | `studio` | `studio` / `cards` / `desk` / `classic` (§8a) |
| ui_theme             | `midnight` | a theme from `app/appearance.py`, or `auto` to follow the device |

---

## 5. Caching & refresh strategy

- **Lazy, request-time caching.** A service call checks the `cache` table; if the entry is
  fresh (`now - fetched_at < ttl`), it returns the cached JSON; otherwise it
  refetches, stores, and returns. On a **fetch failure** it serves the stale
  cached value if one exists (degrade gracefully) and marks `stale: true`. The key
  then backs off for 2 minutes so an outage doesn't slow every page load; a manual
  refresh clears the back-off.
- **Half an answer never replaces a whole one.** Yahoo often fails for only the profile or
  only the payment history, and an empty history from a share that has paid before is a
  failure too. `dividends._fetch_meta` keeps the last good values for what is missing,
  briefly, and nothing is pruned from the schedule meanwhile.
- **Background checks** (`services/scheduler.py`, started by `wsgi.py`, never by
  `create_app`): every `CHECK_INTERVAL_MINUTES` on weekdays 07:00-21:30 UTC, else
  every 6 h, `dashboard.run_checks` rebuilds the portfolio through the same caches,
  records the day's snapshots and sends target/stop alerts, so neither depends on
  the dashboard being open. Each gunicorn worker has the thread; a file lock
  (`<db>.checks.lock`) lets one do the work and another take over if it exits.
- **Sold positions** need no quotes, news or sparklines and raise no alerts. Their
  dividend schedule is still synced for 120 days after the last sale.
- TTLs from `settings`: prices/FX ~20 min, dividends ~6 h, news ~30 min.
- **Manual refresh** (`POST /api/refresh`) expires price/FX/dividend/news cache
  keys (optionally scoped to a ticker); the next read refetches, falling back to
  the expired value (flagged stale) if Yahoo is unavailable.
- Cache misses for different tickers are fetched concurrently
  (`services/parallel.py`, 4 threads, each with its own app context + SQLite
  connection); cache hits stay on the request thread.
- Every number from yfinance passes a finite-and-positive guard; NaN/inf are
  treated as "no data" and never cached (`cache.set_value` uses
  `allow_nan=False`).
- **News** comes from Yahoo Finance's per-ticker RSS feed
  (`feeds.finance.yahoo.com/rss/2.0/headline`, parsed with `defusedxml`, 2 MB
  cap). yfinance's own news endpoint (`finance.yahoo.com/xhr/ncp`) has returned
  404 since at least 2026-10-03 and is kept only as a fallback.
- The **frontend** polls `/api/portfolio` on a timer (default 20 min) and
  `/api/news` every 30 min; the refresh button calls `/api/refresh` then reloads.

---

## 6. API contract

All JSON responses use the envelope:
```json
{ "success": true, "data": <payload>, "error": null }
```
On error: `{ "success": false, "data": null, "error": "message" }` with an
appropriate HTTP status (400 validation / untrusted Host, 401 login required,
403 cross-site request, 404 not found, 405 method not allowed, 429 login
lockout, 502 upstream/yfinance, 500 unexpected). Every `/api/` error uses the
envelope. Error messages never include exception text or webhook URLs. JSON
responses never contain `NaN`/`Infinity` (a strict JSON provider replaces them
with `null` and logs).

Dates in requests are strict `YYYY-MM-DD`, from 1970-01-01 to today (+1 day) for
trades and up to ~3 years ahead for dividend ex/pay dates. Numbers must be
finite; shares > 0, prices/fees/amounts ≥ 0, `fx_rate`/targets/stops > 0,
alert band 0–100.

### Pages
- `GET /` — dashboard (single page).

### Read endpoints
- `GET /api/portfolio?book=all|swing|dividend` — the dashboard payload (optional `book` filter; daily snapshots are recorded only for `all`/`dividend`):
  ```
  data: {
    book_counts: { swing, dividend },
    in_two_accounts: [ticker],   // in any book: the page names their account
    summary: {
      total_value_gbp, total_cost_gbp,
      total_invested_gbp,      // sum of all purchase costs (return-% denominator)
      price_gain_gbp, price_gain_pct,   // unrealised, on the priced subset
      realised_gain_gbp,       // realised from disposals (all holdings)
      closed_trades_count, winning_trades, losing_trades, win_rate_pct,
      dividends_received_gbp_all_time,
      total_return_gbp, total_return_pct,   // unrealised + realised + dividends, / invested
      xirr_pct,                // money-weighted return
      xirr_excluded_tickers,   // holdings with undated trades (no XIRR)
      projected_annual_income_gbp,
      blended_yield_on_cost_pct, blended_yield_on_value_pct,
      income_30d_gbp, income_12m_gbp, income_all_time_gbp,
      fx_gbp_per_usd, fx_stale, prices_stale,
      prices_as_of,            // the oldest up-to-date price ("Prices from 14:32")
      stale_prices,            // [{ ticker, as_of }] Yahoo didn't renew
      fx_fallback,             // true when the hard-coded FX rate was used
      history_waits_for,       // [ticker] whose price may be a split's: today isn't stored
      values_incomplete, unpriced_tickers,   // price-gain/return cover only priced holdings
      concentration_warnings,   // [{ type:'holding'|'sector', label, pct }] (§ thresholds 25/40%; a ticker's accounts are added up)
      as_of
    },
    holdings: [ {
      id, ticker, name, sector, account_type, book, currency,
      quote_currency,         // native currency of the live quote (USD/GBP/GBp)
      shares, avg_cost_gbp_per_share, cost_gbp,
      current_price_usd,      // native quote price (name kept for the USD case)
      current_price_source, price_stale, price_as_of,
      current_value_usd, current_value_gbp,
      price_gain_gbp, price_gain_pct,   // unrealised on remaining position
      dividends_received_gbp, realised_gain_gbp,
      total_return_gbp, total_return_pct, xirr_pct,
      projected_annual_income_gbp,
      yield_on_cost_pct, yield_on_value_pct,
      beats_mortgage, beats_isa,
      allocation_pct,
      target_price, stop_loss, alert_threshold_pct,
      alert_state,            // see §7
      split_waiting,          // { split_date, new_shares, old_shares, held_alert } | null (§4)
      target_distance_pct, stop_distance_pct, range_position_pct,
      opened_date, days_held, closed_trades_count,
      fx_approximate
    } ],
    benchmarks: { mortgage_pct, isa_pct },
    sector_allocation: [ { sector, value_gbp, pct } ],   // priced holdings, grouped
    tax_years: [ { tax_year, dividend_income_gbp, dividend_allowance_gbp,
      taxable_dividend_gbp, realised_gain_gbp, cgt_allowance_gbp,
      taxable_gain_gbp } ]   // UK 6 Apr–5 Apr, newest first (estimates);
                             // GIA holdings only — ISA income/gains are tax-free
  }
  ```
- `GET /api/realised?book=all|swing|dividend&timeframe=all|month|30d|90d|ytd|tax_year|1y` —
  chronological cumulative realised P&L series (stock disposals via UK HMRC
  share matching + received dividends), period comparison summary, monthly/yearly
  breakdowns, per-ticker breakdown, closed-trades ledger, and received-dividends ledger:
  `{ book, timeframe, summary: { closed_trades_count, dividends_count,
     winning_trades, losing_trades, breakeven_trades, win_rate_pct,
     realised_stock_gain_gbp, realised_dividends_gbp, total_realised_gbp,
     total_cost_gbp, total_proceeds_gbp },
     periods: [{ key, label, timeframe, closed_trades_count, winning_trades,
     losing_trades, win_rate_pct, realised_stock_gain_gbp,
     realised_dividends_gbp, total_realised_gbp, cost_gbp, proceeds_gbp }],
     by_month: [{ month, ... }], by_year: [{ year, ... }],
     series: [{ date, stock_gain_gbp, dividends_gbp, cumulative_stock_gain_gbp,
     cumulative_dividends_gbp, cumulative_total_gbp }],
     by_ticker: [{ holding_id, ticker, book, closed_trades_count,
     dividends_count, realised_stock_gain_gbp, realised_dividends_gbp,
     total_realised_gbp }],
     closed_trades: [{ holding_id, ticker, book, open_date, close_date, shares,
     cost_gbp, proceeds_gbp, realised_pnl_gbp, realised_pnl_pct, holding_days }],
     received_dividends: [{ dividend_id, holding_id, ticker, book, ex_date,
     pay_date, date, shares, amount_gbp, source, note }] }`.
- `GET /api/allocation?book=all|swing|dividend` — `[{ ticker, account_type, value_gbp, pct }]` (also inside portfolio).
- `GET /api/snapshots?days=365` — value-over-time series (oldest→newest):
  `[{ date, total_value_gbp, total_cost_gbp, price_gain_gbp, total_return_gbp,
      income_all_time_gbp }]`. `days=0` returns all history.
- `GET /api/dividends/calendar?days=120&book=all|swing|dividend` — upcoming & pending, sorted by next
  cash event (pay date, else ex date):
  `[{ id, holding_id, ticker, ex_date, pay_date, amount_per_share, currency,
      projected_amount_gbp, shares, frequency, awaiting_payment }]`.
  Once the payment is recorded as received the announced row is hidden (the UI's
  "✓ Received" button posts a received row). `core.recorded_dividend_ids` matches on
  ex-date, or for records without one (typed in, or from a broker) on the nearest
  pay date; each such record covers one dividend.
  A dividend stays on the calendar until it is **paid**, not merely until it goes
  ex: membership uses the pay date when known, else a grace window past the ex
  date sized to the cadence (`core.pending_grace_days`: monthly 21 d, quarterly
  45 d, semiannual/annual 60 d). `awaiting_payment` is true once ex has passed
  but the dividend is still pending. `shares` / `projected_amount_gbp` use the
  shares held **before the ex-date** (`core.shares_held_before`); a holding with
  purchases but no shares at that date (sold out, or bought after ex) is
  omitted.
- `GET /api/dividends/unconfirmed?book=all|swing|dividend` — the "Dividends to
  confirm" list: past dividends you were entitled to that have left the calendar
  with nothing recorded, newest first. Same shape as the calendar, without
  `awaiting_payment`; `projected_amount_gbp` is an estimate before any tax withheld.
  Every dividend is on the calendar or on this list, never both, until it is
  recorded or dismissed.
- `GET /api/dividends/before-tax` — received payments that look like the gross amount:
  `[{ id, ticker, account_type, date, withholding_pct, amount_gbp, after_tax_gbp }]`.
- `GET /api/accounts` — `[{ account_type, label, holdings_count, shares_gbp, cash_gbp,
  cash_source, interest_rate_pct, projected_interest_gbp, interest_12m_gbp,
  interest_all_gbp, total_gbp }]`, accounts in use only. `GET /api/accounts/<type>` —
  one account, with `synced`, interest `months` and typed `entries`.
- `GET /api/ai` — `{ configured, models: [{ id, provider, name, label, web, sent_to }],
  problems, chats }`, the models a new chat can use, best first; `problems` says what is
  wrong with a service that is set up but unusable. `GET /api/ai/chats/<id>`.
- `GET /api/ai/suggestions/<message id>` — an HTML page for a sandboxed frame (§8c).
- `GET /api/connections` — `[{ id, label, state: "off"|"saved"|"server", saved_at,
  practice }]` (§8d); `id` is `t212-gia`, `t212-isa`, `claude`, `gemini`, `lumo` or `ollama`.
- `GET /api/checks` — `{ enabled, interval_minutes, last: { ran_at, ok, holdings,
  snapshots, unpriced } | null }`, the background-check status.
- `GET /api/splits/suggested` — splits to ask about, for typed holdings only: `[{ holding_id,
  ticker, account_type, split_date, new_shares, old_shares, shares_now, shares_then }]`.
- `GET /api/dividends/history?holding_id=<id>` — list of received/announced rows.
- `GET /api/news?book=all|swing|dividend` — `[{ ticker, title, link, publisher, published }]`,
  newest-first, only for held tickers.
- `GET /api/settings` — current settings map.
- `GET /api/sparklines?book=all|swing|dividend` — `{ TICKER: { points: [close…], change_pct } }`, 30d
  native-currency closes for the holdings-table mini charts.
- `GET /api/benchmark?days=365` — `{ ticker, points: [{date, close}] }` for the
  configurable benchmark index (rebased and overlaid on the value chart).
- `GET /api/backup` — downloadable JSON of all user data (holdings, purchases, splits,
  sales, dividends, settings, snapshots).
- `POST /api/restore` — **replace all** user data from a backup JSON (atomic;
  table/column names whitelisted against the schema; values type-checked per
  column, then held to the forms' rules by `services/restore.py`: dates, ranges, currencies,
  splits, and shares sold that weren't held; rejected with 400 and nothing changed if any row
  references a missing holding, a main table is absent (a file cut short), or it has no
  holdings while the app has some). Settings are checked as `PUT /api/settings` checks them;
  unusable ones get their defaults and are named in `settings_reset`. Clears market
  caches after.
- `POST /api/notify/test` — send a test message to the configured webhook.
  Alerts (target hit / stop breached) are queued on portfolio load and delivered
  on a background thread, deduped per (holding, state) for 24h; a failed delivery
  is retried no sooner than 15 min later (`services/notify.py`). Connects through
  `services/net.py` (§12).
- `GET|POST /setup` — create the password; works only while there isn't one (§12).
- `GET|POST /login`, `POST /logout`.

### Mutations
- `POST /api/holdings` `{ ticker, account_type?, book?, target_price?, stop_loss?,
  alert_threshold_pct?, notes?, shares?, price_per_share?, price_currency?,
  purchase_date?, fees? }` — creates a holding (`book` defaults to `'dividend'`);
  if `shares` given, also creates the first purchase. Returns the created holding.
- `PUT /api/holdings/<id>` — update metadata / targets / notes.
- `DELETE /api/holdings/<id>` — cascade-deletes purchases & dividends.
- `POST /api/holdings/<id>/purchases` `{ shares, price_per_share,
  price_currency?, fx_rate?, fees?, purchase_date?, note? }`.
- `PUT /api/purchases/<id>` / `DELETE /api/purchases/<id>` — shrinking or
  deleting a purchase tranche that existing sales depend on is rejected (400).
- `POST /api/holdings/<id>/sales` `{ shares, price_per_share, sale_date,
  price_currency?, fx_rate?, fees?, note? }` — record a disposal. `sale_date` is
  required; overselling is rejected (400).
- `PUT /api/sales/<id>` / `DELETE /api/sales/<id>`.
- `POST /api/holdings/<id>/splits` `{ split_date, new_shares, old_shares, ignore?,
  adjust_levels? }` — `ignore` stores it as not applied; `adjust_levels` overrides whether the
  target and stop move (§4). `DELETE /api/splits/<id>`; 400 if later sales depend on it.
- `POST /api/holdings/<id>/dividends` — manual dividend (received/correction)
  `{ ex_date?, pay_date?, amount_per_share?, currency?, amount_received_gbp?,
     shares_at_record?, frequency?, status?, note? }`. `currency` is the native
  unit of `amount_per_share` and defaults to the **holding's** currency; `GBp`
  (pence) keeps its case. Without `shares_at_record`, per-share amounts use the
  shares held before the ex-date (else pay date).
- `PUT /api/dividends/<id>` / `DELETE /api/dividends/<id>`.
- `PUT /api/dividends/<id>/dismissed` `{ dismissed: bool }` — stop or resume asking
  about a past dividend that wasn't paid to you.
- `PUT /api/dividends/<id>/tax` `{ deduct: bool }` — answer for a `before-tax` row.
- `PUT /api/accounts/<type>` `{ cash_gbp?, interest_rate_pct? }`, `DELETE` to forget the
  cash; `POST /api/accounts/<type>/interest` `{ amount_gbp, paid_date, note? }`;
  `DELETE /api/interest/<id>`. An account Trading 212 syncs refuses typed cash and
  interest.
- `PUT /api/holdings/<id>/trades-source` `{ use: "broker"|"both"|"move"|"apart" }` — settle a
  sync conflict, then sync (§8b).
- `POST /api/ai/ask` `{ message, chat_id?, web?, model? }` (`model` is an `id` from
  `GET /api/ai`, for a new chat) — answers as `text/event-stream`
  (§8c). `DELETE /api/ai/chats/<id>`.
- `PUT /api/connections/<id>` `{ key, secret?, url?, confirm? }` — try a key, then save it:
  `{ saved: true, checked, holdings?, total_value?, practice? }`, or `{ saved: false,
  looks_like, matches }` for a Trading 212 key that seems to be the other account's (send
  `confirm` to save it anyway). 400 if it doesn't work, 409 if the environment sets it.
  `DELETE` removes it.
- `POST /api/refresh` `{ ticker?: string }` — when `ticker` is omitted and
  Trading 212 credentials are configured, runs read-only T212 sync first
  (best-effort), then expires caches and triggers yfinance refetch.
- `POST /api/sync/t212` — runs optional read-only Trading 212 sync via Basic Auth
  (`/equity/account/summary`, `/equity/positions`, `/equity/history/orders`,
  `/equity/history/dividends`, `/equity/history/transactions`). Idempotent via `external_id`; stores T212 GBP
  figures without extra FX conversion. Protected by CSRF & login middleware.
  - One transaction per account: a failed sync changes nothing. After the first full import
    only new pages are read. A history too long for the rate limit (20 requests/min)
    is fetched over several syncs, resuming where it stopped; a finished history is kept
    too while a later one is cut off.
  - GBP accounts only. Two accounts, two keys, and `conflicts`: see §8b.
  - A dividend you already confirmed is adopted, not added: same holding, similar amount,
    and either paid within 7 days of your date or gone ex in the 60 days before (40 for a
    monthly payer, which goes ex again sooner). ("Received"
    often stores only the ex-date.) One dated the day it was typed can also be a payment of
    the weeks before, unless that was already here. The broker's date and figure replace
    yours (kept in `note`, and listed in `dividends_matched`). Each sync also joins pairs
    that an earlier version stored twice. **Never where the user keeps both** brokers'
    trades: the other broker pays the same dividend, so near ones are only pointed out.
  - Deleting anything that came from the broker makes the next sync read the whole history
    (`repository.reread_broker_history`), so all of it comes back and not just the newest page.
  - `splits` lists the ones recorded because they explain the broker's count exactly.
  - `needs_review` lists records not imported (spin-offs and other corporate actions,
    unexpected currencies, tickers it can't name); `mismatches` lists share counts that differ from the
    broker's. The UI shows both after a sync.
- `PUT /api/settings` — update benchmark rates, thresholds, cache minutes.

### Export
- `GET /api/export/holdings.csv?book=all|swing|dividend` — holdings + derived figures.
- `GET /api/export/dividends.csv` — full dividend history.
- `GET /api/export/sales.csv` — all disposals.

---

## 7. Alert state machine (target / stop-loss)

Computed in `core/portfolio.py` from `current_price_usd`, `target_price`,
`stop_loss`, `alert_threshold_pct` (USD comparisons):

| state                | condition                                                     |
|----------------------|---------------------------------------------------------------|
| `none`               | no targets set, or price comfortably between bands            |
| `approaching_target` | `price >= target * (1 - thr)` and `price < target`            |
| `target_hit`         | `price >= target`                                             |
| `approaching_stop`   | `price <= stop * (1 + thr)` and `price > stop`                |
| `stop_breached`      | `price <= stop`                                               |

A position that has been sold is always `none`, and so is a hit or breach that a split of the
last days explains (§4 splits). A blank band means the default from
settings. `thr = alert_threshold_pct / 100`. Breaches take priority over "approaching".
The UI colour-codes: green=target_hit, amber=approaching_*, red=stop_breached.

---

## 8. Yield & benchmark logic

- `annual_dividend_per_share_usd`: best available of, in order —
  yfinance `info.dividendRate` → `info.trailingAnnualDividendRate` → sum of
  the trailing-12-month dividends from `Ticker.dividends` → `amount_per_share *
  frequency_multiplier` from the latest known dividend. The source is recorded.
  For shares quoted in pence, Yahoo's two `info` rates are in **pounds** while its
  payment history is in pence; `market._rate_in_pence` converts them.
- `projected_annual_income_gbp = annual_div_per_share_usd * shares *
  current_fx`.
- `yield_on_cost_pct = projected_annual_income_gbp / cost_gbp * 100`.
- `yield_on_value_pct = projected_annual_income_gbp / current_value_gbp * 100`.
- `beats_mortgage = yield_on_cost_pct >= benchmark_mortgage` (compared on
  yield-on-cost, the rate the user "locked in"). `beats_isa` likewise.
- Blended portfolio yields use portfolio totals.

`frequency_multiplier`: monthly=12, quarterly=4, semiannual=2, annual=1
(default quarterly if unknown for a BDC-heavy book — but prefer real data).

---

## 8a. Layouts and themes

Two independent choices, saved as settings and picked in the Appearance panel:
- **Layout** (`static/css/layouts.css`): how the page is arranged. The HTML is the
  same for all of them. `studio` (default), `cards`, `desk`, `classic`.
- **Theme** (`static/css/themes.css`): colour only. `midnight` (default),
  `evergreen`, `carbon`, `dusk`, `terminal`, `daylight`, `broadsheet`, or `auto`.
  `terminal` is the exception: it also sets type, corners and a CRT backdrop, in
  `terminal.css`.

`app/appearance.py` is the only list of them: the panel is rendered from it and the
API validates against it. The server writes the choice onto `<html>` (login page
too), and `boot.js` runs in `<head>` to resolve `auto` and the narrow-screen card
view, so nothing flashes. Unknown saved values fall back to the defaults.

Rules when changing the UI:
- **Terminal's two rules** (from its design brief): text is pale mint and the neon
  only marks things (open tab, main button, focus, links, chart lines, one headline
  figure); the scanlines stay behind opaque blocks, never across text. Amber
  (`--signature`) is for recording a dividend and nothing else. No glow, flicker,
  typing effects, scanlines over content, prompts or cursors.
- **No colour outside `themes.css`.** Use the variables. Charts put a class on each
  mark (`s-main`, `s-ref`, `s-sell`, `s-div`, `c1`–`c8`), so a theme change repaints
  them without a redraw.
- Text must reach 4.5:1 on every ground it is used on, and `tests/test_appearance.py`
  computes this for each theme. Chart hues are checked for colour-blind separation;
  a holding keeps its hue whatever its size.
- Studio and Cards put the hero (main figure and chart) on its own colour by swapping
  the theme's `--h-*` variables in. Mixed colours have to be declared again on those
  elements (end of `themes.css`).
- Inline `style` attributes are blocked by the CSP: emit `data-w`/`data-x` and call
  `applyWidths`.
- Don't use view transitions for changes a user can click through: Chrome drops
  clicks while one runs.
- Check a new or changed layout with real company names and at 320–2560px, not
  only with sample data.

---

## 8b. Accounts and Trading 212

An account is its type (`GIA`, `ISA`, `SIPP`, `CASH_ISA`): Trading 212 gives one person
one of each. The same ticker can be in several, as separate holdings with separate
share pools.

Keys: §8d. What the API can do (docs checked 2026-12-29, v0 beta):
- **Invest and Stocks ISA only**, one key each, and nothing says which account a key is
  for. SIPP and Cash ISA are typed in.
- Interest is in `/equity/history/transactions` as `INTEREST_ON_FREE_CASH` and
  `LENDING_INTEREST`; every other type is money moving, not income. Needs the
  `history:transactions` permission; without it the rest still syncs.
- Dividend `amount` is the pounds paid; `grossAmountPerShare` is before tax, in
  `tickerCurrency`.
- A trade can be settled in USD, and is then stored in USD with that day's rate.
- The summary's `cash` leaves out money set aside for the Trading 212 card, so the balance
  is `totalValue` less the investments when that is more.
- Splits, spin-offs and mergers are not trades, and can be missing from the history
  altogether. A split is found from the share count (§4 `splits`). The rest are listed for
  the user, and the count differs until typed in.

**Typed trades are never doubled.** If every typed trade in a holding matches a broker
trade (same side, 3 days, 0.5% of the shares), they become the broker's records. Ones that
don't match stay beside the broker's if exactly they make the count equal its own: a
transfer in or a spin-off, which its history leaves out.
Otherwise nothing is imported for that holding and it is listed in `conflicts` until the
user picks "Use Trading 212's" (theirs are deleted, and kept as JSON in `meta` under
`replaced_trades:<id>`) or "Keep both". A share new to one account and typed in under the other is held back the same way
(`kind: "account"`, else `"trades"`): "Move mine" changes the holding's account, "I hold both"
imports the broker's beside it. Typed interest is kept, and the broker's starts
after the last typed entry.

---

## 8c. AI review

`services/ai.py` and `services/ai_providers/`, the Ask tab. Off until a service is
connected (§8d); the user picks a model for each new chat. Rules, for every service:
- **Read-only by construction.** The model gets a JSON snapshot as text and no tool that
  touches Vigil; its only tool is the service's own web search. Never give it a
  client-side tool that writes, or act on what it says.
- **Say what is sent, and to whom.** Tickers, amounts, dates, notes, headlines. No names,
  account numbers, keys or ids; the tests check. The setup text in `index.html`, the
  help in `connections.js` and the
  line beside the picker (`Model.sent_to`) tell the user: keep them true.
- **Append-only.** A chat keeps the service, model, instructions and web setting it
  started with, and stored blocks go back unchanged. Claude and Gemini reject a
  conversation whose beginning changed, so changing `SYSTEM_PROMPT` only affects new
  chats.
- A question and its answer are stored together when the answer is complete, or not at
  all. Each service has its own end marker; a stream without it is a failure.
- Answers are untrusted text (they can quote web pages): `markdown.js` builds DOM nodes
  with `textContent`, no HTML, no images, http(s) links only.
- Keys and the Ollama address come from the Connections panel or env (§8d), never the
  database, are never sent to the page, and are taken out of anything logged.

Adding a service: a module with the parts listed in `ai_providers/base.py`, one line in
`PROVIDERS`, its name in `SERVICES` (`ask.js`), its keys in `connections.py` and
`connections.js`, and its tests.

| | Claude | Gemini | Lumo | Ollama |
|---|---|---|---|---|
| Through | `anthropic` library | Interactions API | OpenAI-style API | `/api/chat` |
| Web search | yes | yes | yes | no |
| Cost shown | dollars | dollars | Lumo credits | none |

- **`_PRICES`** in each module is for the "About $0.04" beside an answer. Update it with
  the models.
- **`ai_providers/http.py`** reads the reply on a thread (`with_pings` for Anthropic's library), so a model that is silent for
  minutes still gives the page a ping every 10 s (Cloudflare closes a quiet connection),
  and closing the page shuts the socket, which is what makes Ollama stop working.
- **Gemini:** `store: false`, or Google keeps the chat for 55 days; so every earlier step
  is sent back exactly, signatures included. Citation positions are in bytes. Google's
  terms require its search links beside an answer that searched: they are HTML from
  outside, served by `GET /api/ai/suggestions/<id>` with their own policy (no scripts, no
  access to this site) in a sandboxed frame. This is the only page that may be framed.
- **Lumo:** formats are from Proton's published client. `reasoning_effort` and
  `stream_options` are dropped and the question sent again if it answers 400.
- **Ollama:** always send `num_ctx`. Its default can be 4,096 tokens, and it drops what
  doesn't fit without saying so. Models named `-cloud` leave the network and are labelled.
- **Gemini's website and Antigravity** (checked 2026-12-29): there is no official way to
  use the first from here, and Google forbids using Antigravity's sign-in in other
  software or its tool as a general AI backend.
- A search can come in the middle of an answer. What follows it is a new paragraph, in the
  stream (`_spaced`) and in the finished text (each `read`, or as stored for Lumo).
- The snapshot gives the average cost and the price both in pounds a share: with only the
  price in dollars beside it, Lumo wrote pounds as dollars.
- Lumo first answered for real on 2026-12-30. Claude, Gemini and Ollama have only been tested
  against stand-ins that speak the published formats. The README says so; keep it true.
  (Trading 212 was first synced with real Invest and ISA accounts on 2026-12-30.)

---

## 8d. Connections: keys for outside services

`services/connections.py`, `routes/connections.py`, `connections.js`. The panel opens from
Settings, the Ask tab's setup text, and Accounts and cash.
- Saved in `<db dir>/.connections.json`, mode 600, written whole under a lock. Not in the
  database, so in neither the JSON backup nor a database copy. A damaged file is put aside
  as `.connections.json.damaged-<time>`, never overwritten.
- **A key goes in and never comes out.** `GET /api/connections` says only whether there is
  one. No route, message or log may contain a key or part of one; the tests search for it.
- **Tried before it is kept,** with a request that costs nothing, so a mistyped key can't
  replace a working one. Proton doesn't say its request refuses a bad key, so Lumo answers
  `checked: false`.
- **The environment wins,** a whole service at a time, and then the panel can't change it.
  Read keys with `connections.value(name)` (`setting()` in the AI services), never
  `current_app.config`.
- **Trading 212:** `t212.try_key` tries the real server, then the practice one, and keeps
  which. The API doesn't say which account a key is for, and swapping the two would count
  every share twice, so its holdings are compared with those here (`looks_like`; the user
  decides), and the same account can't be connected twice (a hash of its number is kept;
  a sync compares the numbers too, which covers keys set in the environment).

---

## 9. File / module structure

```
vigil-capital/
├── CLAUDE.md                 # this file (the contract)
├── README.md                 # run/deploy instructions
├── LICENSE                   # MIT
├── SECURITY.md               # how to report a problem
├── docs/screenshots/         # README pictures, invented sample data
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .gitignore
├── .github/workflows/ci.yml  # ruff + pyright + pytest on PRs and pushes to main
├── .github/workflows/release.yml # a v1.2.3 tag tests, builds and publishes the image
├── .github/dependabot.yml    # weekly dependency/base-image/actions update PRs
├── scripts/backup.sh         # sign in, pull, validate, rotate JSON backups (cron)
├── config.py                 # env-driven configuration object
├── wsgi.py                   # `app = create_app()` for gunicorn
├── app/
│   ├── __init__.py           # create_app(): config, db init, blueprint reg, headers
│   ├── db.py                 # connection, PRAGMAs, schema DDL, init_db, migrations
│   ├── cache.py              # DB-backed TTL cache: get/set/expire/delete/clear_prefix
│   ├── appearance.py         # the list of layouts and themes, and the chosen ones
│   ├── security.py           # Host allow-list, CSRF guard, sign-in (+ password CLI)
│   ├── validation.py         # shared input parsing: dates, numbers, currencies, tickers
│   ├── repository.py         # all SQL data-access (holdings/purchases/dividends/settings)
│   ├── services/
│   │   ├── __init__.py
│   │   ├── market.py         # shared yfinance Ticker helper + error wrapping
│   │   ├── dashboard.py      # assembles portfolio, snapshot, calendar, confirm list; run_checks
│   │   ├── accounts.py       # what each account holds in shares, cash and interest
│   │   ├── ai.py             # AI review: snapshot, conversations, streaming answers
│   │   ├── ai_providers/     # base.py, http.py, and claude, gemini, lumo, ollama
│   │   ├── connections.py    # keys for Trading 212 and the AI services (§8d)
│   │   ├── splits.py         # share splits: restating trades, finding and recording them
│   │   ├── restore.py        # what a backup must pass before it replaces everything
│   │   ├── scheduler.py      # background checks: one worker leads, via a file lock
│   │   ├── fx.py             # GBP/USD and other rates (cached); back-fills trade rates
│   │   ├── prices.py         # current price + name + annual-dividend rate (cached)
│   │   ├── dividends.py      # dividend schedule/history from yfinance (cached, upserted)
│   │   ├── news.py           # per-ticker Yahoo news, merged & deduped (cached)
│   │   ├── notify.py         # webhook alerts (background delivery, deduped)
│   │   ├── net.py            # connecting to an address the user typed (§12)
│   │   ├── parallel.py       # concurrent per-ticker fetches (own app context each)
│   │   └── t212.py           # optional read-only Trading 212 sync (Basic Auth, paginated)
│   ├── core/
│   │   ├── __init__.py
│   │   └── portfolio.py      # PURE calc: holdings → computed payload (no I/O)
│   ├── routes/
│   │   ├── __init__.py
│   │   ├── views.py          # GET / (dashboard)
│   │   ├── api.py            # portfolio/calendar/news/refresh/settings/allocation
│   │   ├── crud.py           # holdings/purchases/dividends mutations
│   │   ├── accounts.py       # cash, interest, settling a sync conflict
│   │   ├── ai.py             # the Ask tab's API
│   │   ├── connections.py    # add, replace and remove keys
│   │   └── export.py         # CSV exports
│   ├── templates/
│   │   ├── base.html         # <html> carries the layout and theme
│   │   ├── _icons.html       # inline SVG icon sprite
│   │   ├── index.html
│   │   ├── setup.html        # first visit: create the password
│   │   └── login.html
│   └── static/
│       ├── css/
│       │   ├── themes.css    # colours, one block per theme
│       │   ├── style.css     # components
│       │   ├── layouts.css   # the four layouts and the narrow-screen rules
│       │   └── terminal.css  # the Terminal theme's type, corners and backdrop
│       ├── fonts/            # Archivo, JetBrains Mono (Terminal only) and their licences
│       └── js/
│           ├── boot.js       # in <head>: settles theme and row style before first paint
│           ├── app.js        # data fetch, render tables/cards, modals, refresh
│           ├── appearance.js # the Appearance panel
│           ├── ask.js        # the Ask tab
│           ├── connections.js # the Connections panel
│           ├── markdown.js   # shows AI answers as DOM nodes, never as HTML
│           └── chart.js      # SVG line chart, donut, sparkline (NOT the chart.js lib)
├── tests/
│   ├── conftest.py           # in-memory/temp DB fixture, fake market data
│   ├── test_portfolio.py     # calc engine unit tests (FX, total return, alerts, yield)
│   ├── test_repository.py    # CRUD + cascade
│   ├── test_api.py           # endpoint shape + envelope
│   ├── test_smoke.py         # all GET routes non-5xx
│   ├── test_market.py        # yfinance adapter normalisation
│   ├── test_accounts_and_tax.py # US tax, accounts, interest, two-account sync
│   ├── test_ai.py            # what the AI is sent, that it can't write, failures (Claude)
│   ├── test_ai_providers.py  # the same for Gemini, Lumo and Ollama, against stand-ins
│   ├── test_splits.py        # share splits: sums, matching the broker, asking
│   ├── test_code_review.py   # regressions from the outside review of 2026-12-30
│   ├── test_code_review_2.py # and from the second one that day; runs scripts/backup.sh
│   ├── test_code_review_3.py # and the third: value history, restore rules, currencies
│   ├── test_net.py           # webhook and AI connections, against real local servers
│   ├── test_sign_in.py       # that no route works without signing in
│   ├── test_connections.py   # keys: tried first, never sent back, swapped accounts
│   ├── test_appearance.py    # layouts/themes: saving, fallback, readable colours
│   ├── test_scheduler.py     # background checks: timing, leadership, failure
│   ├── test_t212_review.py   # T212 regressions: long histories, splits, reconciliation
│   ├── test_review_2026_12.py # regressions from the 2026-12-29 review
│   ├── test_t212.py          # mocked Trading 212 sync, rate-limits, idempotency, no double FX
│   └── test_review_fixes.py  # regressions: validation, security, restore, refresh
└── data/                     # dev DB (gitignored); prod uses /data volume
```

**Layering rule:** `routes → services/repository → db`. `core/portfolio.py` is
**pure** (takes plain dicts/lists, returns dicts; no DB, no network) so it is
trivially unit-testable. Services own all yfinance I/O and caching. Repository
owns all SQL.

---

## 10. Configuration (env vars)

The Trading 212 and AI keys here are the alternative to the Connections panel (§8d).

| env var       | default            | meaning                              |
|---------------|--------------------|--------------------------------------|
| `PORT`        | `8765`             | listen port (compose maps it)        |
| `HOST`        | `0.0.0.0`          | bind address (LAN access)            |
| `DB_PATH`     | `/data/dashboard.db` | SQLite path (volume in prod)       |
| `BASE_CURRENCY` | `GBP`            | home currency                        |
| `SECRET_KEY`  | dev fallback       | session signing key; with auth on and the default left in place, a random key is generated and kept at `<db dir>/.secret_key` |
| `LOG_LEVEL`   | `INFO`             | logging level                        |
| `GUNICORN_WORKERS` | `2`           | gunicorn worker count                |
| `AUTH_PASSWORD_HASH` | (empty)     | fixes the password here instead of on the first visit; from `python -m app.security hash-password` |
| `AUTH_PROXY_HEADER` | (empty)      | the header a sign-in proxy adds for a signed-in user, used instead of a password; needs `ALLOWED_CLIENTS` |
| `ALLOWED_HOSTS` | (empty)          | extra Host names, comma-separated (`.x.com` = subdomains, `*` = any); IPs + localhost always allowed |
| `COOKIE_SECURE` | `false`          | `true` when served over HTTPS: Secure cookie + HSTS |
| `PROXY_FIX_HOPS` | `0`             | reverse proxies in front, for `X-Forwarded-*`; set `ALLOWED_CLIENTS` with it (§12) |
| `ALLOWED_CLIENTS` | (empty)        | client IPs/CIDRs allowed to connect, comma-separated; empty = any. Checked against the direct TCP peer (never `X-Forwarded-For`); loopback always allowed; `/api/health` exempt |
| `T212_API_KEY` | (empty)           | optional Trading 212 API key (leave unset for zero-config manual mode) |
| `T212_API_SECRET` | (empty)        | optional Trading 212 API secret                                      |
| `T212_ENV`    | `demo`             | Trading 212 environment (`demo` or `live`)                           |
| `T212_ACCOUNT_TYPE` | `GIA`        | which account that key is for (`GIA` = Invest, or `ISA`) |
| `T212_ISA_API_KEY`, `T212_ISA_API_SECRET` | (empty) | a second key, for the Stocks ISA |
| `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `LUMO_API_KEY` | (empty) | each turns on an AI service; billed per question |
| `OLLAMA_URL`  | (empty)            | your Ollama server, e.g. `http://192.168.1.30:11434` |
| `OLLAMA_API_KEY` | (empty)         | only for Ollama's cloud or a proxy that asks for one |
| `AI_MODEL`, `GEMINI_MODEL`, `LUMO_MODEL`, `OLLAMA_MODEL` | (empty) | the model each offers first (`AI_MODEL` is Claude's) |
| `CHECK_INTERVAL_MINUTES` | `15`    | minutes between background alert/snapshot checks; `0` = off |
| `T212_DEFAULT_BOOK` | `swing`      | default book assigned to newly synced T212 holdings (`swing` or `dividend`) |

> SQLite + multiple gunicorn workers: WAL mode + short busy_timeout make this
> safe for this tiny single-user workload. Keep workers low (2).

---

## 11. Docker

- `Dockerfile`: `python:3.15-slim` **pinned by multi-arch digest** (amd64 +
  arm64), install `requirements.txt`, copy app,
  `EXPOSE 8765`. A root entrypoint (`docker-entrypoint.sh`) re-asserts `/data`
  ownership then drops to the non-root `appuser` (uid and gid 10001) via `gosu` before
  launching gunicorn binding `0.0.0.0:$PORT`. `init_db()` (in the app factory)
  ensures the schema exists per worker. Test/dev deps live in
  `requirements-dev.txt` and are **not** baked into the image.
- **Releases:** a `v1.2.3` tag on the public repository publishes
  `ghcr.io/ajacks-595/vigil-capital` for amd64 and arm64 (`release.yml`), which is what
  `docker-compose.yml` runs. A change to the database or settings needs a new minor version.
- `docker-compose.yml`: one service, named volume `vigil-data` → `/data`,
  `ports: "8765:8765"`, `restart: unless-stopped`, env from `.env`/defaults,
  healthcheck hitting `/api/health` (always public), `no-new-privileges`, read-only
  root filesystem, only the capabilities the entrypoint needs,
  768 MB / 1.5 CPU limits. A commented-out `dns` line is there for networks whose
  ad-blocking DNS blocks `fc.yahoo.com`; on by default it would hide local names such as
  an Ollama server's.
- `.github/dependabot.yml` opens weekly PRs for the base-image digest, pip
  requirements and (monthly) the SHA-pinned GitHub Actions; CI runs on each.

---

## 12. Security posture (single user; LAN by default)

Implemented in `app/security.py`, run before every request:
- **Host allow-list** — IP literals and `localhost` always pass; other names must
  be in `ALLOWED_HOSTS`. Blocks DNS rebinding (an attacker's hostname re-pointed
  at the LAN IP).
- **CSRF** — state-changing requests (anything but GET/HEAD/OPTIONS) are refused
  (403) when the browser's `Sec-Fetch-Site` is not `same-origin`/`none`, or —
  for older browsers without it — when `Origin` doesn't match the Host.
  Non-browser clients (no such headers) are allowed. Mutating endpoints also
  only parse JSON bodies, which a cross-site form can't send.
- **Client allow-list** — optional `ALLOWED_CLIENTS` (IPs/CIDRs). Other peers
  get 403 on everything except `/api/health`. Uses the direct peer address
  (the pre-ProxyFix `REMOTE_ADDR`), so a forged `X-Forwarded-For` can't satisfy
  it. A malformed entry fails startup.
- **Forwarded headers** (`PROXY_FIX_HOPS`): the client address and host a proxy passes on
  count only when `ALLOWED_CLIENTS` is set, as otherwise anyone could send them.
- **Sign-in, always on.** There is no setting that serves the app without it; don't add
  one, for tests or development either. One of:
  - **A password.** Without `AUTH_PASSWORD_HASH`, every page leads to `/setup`, where the
    first visitor creates it. Its hash (PBKDF2-SHA256, 600k) goes in
    `<db dir>/.password_hash`, mode 600, created atomically so only one person can win,
    and read on each request so every worker agrees. A damaged file is an error (500),
    never "no password yet". `python -m app.security reset-password` removes it.
    Session cookie `vigil_session`: HttpOnly, SameSite=Lax, Secure when `COOKIE_SECURE`;
    30 days; bound to the hash, so a new password logs everyone out. 5 failed logins per
    client → 15 min lockout (429). An attempt is counted before the password is checked
    (`cache.claim_attempt`), so guesses sent together all count.
  - **A sign-in proxy.** `AUTH_PROXY_HEADER` names the header it adds; a request without
    it gets 401. Startup fails unless `ALLOWED_CLIENTS` limits who can connect, because
    anyone else could send the header.
  - `/api/health`, `/login`, `/setup` and static files are the only public routes
    (`_PUBLIC_ENDPOINTS`); `tests/test_sign_in.py` tries every other route.
- Security response headers set on every response: `X-Content-Type-Options:
  nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
  a restrictive `Content-Security-Policy` (self only; no inline-eval; inline
  styles/scripts avoided or nonce'd).
- `Cross-Origin-Opener-Policy` and `Cross-Origin-Resource-Policy` are
  `same-origin`, and every `/api/` response is `Cache-Control: no-store`.
- `Strict-Transport-Security` is added when `COOKIE_SECURE` is set.
- All SQL uses **parameterised queries** (no string interpolation) — guards
  against injection even though input is local.
- **Addresses the user types** (the webhook, Ollama) are connected to through
  `services/net.py` only: private ones are fine, link-local ones never, as cloud servers
  keep credentials there, nor the few others known for that. Ollama's is an address and an
  optional path, with nothing after it that could swallow what Vigil adds. The name is looked up once and that address is used, so it can't
  change between the check and the connection. The certificate is still checked by name.
- yfinance failures are caught and never crash a request (502 + stale cache).
- Runs as a **non-root** user in the container.

---

## 13. Testing

- Install with `pip install -r requirements-dev.txt`, run with `pytest -q`.
- `unittest`/`pytest` tests for the pure calc engine (the financial logic is the
  highest-risk surface: FX, weighted-average cost, total return, alert states,
  yield/benchmark). The engine is dependency-free: `python3 tests/test_portfolio.py`.
- Repository tests for CRUD + cascade deletes against a temp DB.
- API tests assert the `{success,data,error}` envelope and payload shapes using
  a fake market-data layer (no live yfinance in tests).
- Smoke test enumerates GET routes and asserts non-5xx.

---

## 14. Build phases (delivered in one pass per user request)

1. CLAUDE.md, schema, Flask skeleton, Docker. ← foundation
2. Prices, FX, portfolio performance + total return.
3. Dividends, income tracking, upcoming calendar.
4. Targets/alerts, yield vs benchmark, allocation.
5. RSS/news feed.
6. UI polish, CSV export, caching & refresh logic.

---

## Project-specific repo review additions

Test patterns added after repo reviews for bug classes that had no dedicated
test. Each repo review should exercise these. The review folders and probe scripts named
here are on the maintainer's machine, not in the repository.

**2026-10-03** (review `.repo-review/2026-10-03T08-31-11Z/`)
- **Undated or out-of-order ledger events.** Assert that a sale with
  `sale_date=None` either reduces the Section 104 pool or is rejected with 400.
  Rationale: undated events sort to `date.min`, so an undated sale ran before
  the dated buys and was silently dropped.
- **Currency case round-trip on every write path.** POST a dividend with
  `currency="GBp"`, assert `GBp` is stored, and assert an omitted currency
  defaults to the holding's quote currency. Rationale: `.upper()` turned pence
  into pounds (100×) and a `USD` default FX-converted pence (79×).
- **Account wrappers.** Assert an ISA-only book yields £0 taxable dividends and
  £0 taxable gains in `tax_years`. Rationale: the tax rows ignored
  `account_type`.
- **Sales-aware share counts.** After a full disposal, assert the calendar
  `shares`, the summary income windows and the per-holding dividends all agree
  with the pool. Rationale: several paths summed purchases only.
- **Strict JSON.** Parse `/api/portfolio` with
  `json.loads(body, parse_constant=<raise>)` after stubbing a NaN quote and
  posting `shares="1e999"`. Rationale: `nan <= 0` is False, and Flask emits
  bare NaN/Infinity tokens that browsers reject.
- **Extreme date spans.** Assert `xirr()` with a 1900 or 2200 cashflow returns
  None and never raises, and that `/api/portfolio` stays 200. Rationale:
  `_xnpv` raised ZeroDivisionError and 502'd the whole dashboard.
- **Envelope on every `/api/*` error status, including 405.** Rationale: only
  404 and 500 had JSON handlers.
- **Outage behaviour.** With all quotes unavailable, assert today's snapshot is
  not overwritten. After `POST /api/refresh` followed by an upstream failure,
  assert the last good price is served as stale. Rationale: refresh deleted the
  cache rows, and the snapshot recorded £0 during the outage.
- *Status:* all eight patterns are implemented
  (`tests/test_review_fixes.py`, `tests/test_portfolio.py`), and CI runs them on
  every PR and push to main (`.github/workflows/ci.yml`).

**2026-12-29** (review `.repo-review/2026-12-29T07-06-42Z/`)
- **Migrations keep data visible, not just present.** After migrating an old
  DB, assert the *API query the UI makes* still returns the old rows. Rationale:
  the `(date, book)` snapshot migration labelled all history `all` while the
  chart requests `dividend`, so the chart went blank with no data lost.
- **Late-filled values.** With the FX history lookup failing at purchase time,
  assert a later load back-fills `fx_rate`, and that cost basis doesn't move when
  only the live FX rate changes. Rationale: same-day USD purchases stored no rate.
- **Closed positions are inert.** After a full sale, assert no alert is queued,
  a missing quote doesn't set `values_incomplete`, and the snapshot is recorded.
- **Dividend lifecycle.** Drive one dividend through announced, revised ex-date,
  ex, Yahoo moving on, paid and recorded. Assert exactly one calendar row until it
  is recorded and none after, including when the received row has no `ex_date`.
- **Blank form fields.** PUT every editable field as `""` and assert 200 or 400,
  never 500. Rationale: a blank alert band hit a NOT NULL column.
- **Out-of-range integers.** Assert huge `days`/ids give 400 or 404, not 500.
- **Overlapping UI actions (E2E).** Double-click each submit button and assert
  one row; delay the first of two filter requests and assert the last one wins.
- **Concurrent first start.** Run `init_db` from two processes on a new DB and on
  a pre-migration DB; assert neither raises.
- **Units of every Yahoo field, not only the price.** For a pence-quoted share, feed
  the yearly rate in pounds with a payment history in pence and assert the yearly
  income in £. Rationale: UK income showed 100× too low until 2026-12-29.
- **CI is green before a deploy.** Rationale: a release once went out with CI failing.
- *Status:* implemented in `tests/test_review_2026_12.py`, `tests/test_market.py`,
  `tests/test_scheduler.py` and `tests/test_t212_review.py`. The overlapping-UI-action checks are browser
  scripts, `probes/ui.py` in the review folder, and don't run in CI.

**2026-12-30** (first real sync, and an outside code review)
- **Records typed the way the page stores them.** Confirm a dividend from the calendar
  (ex-date only), then sync the broker's payment, and assert one row. Rationale: the test
  data had pay dates, which the "Received" button often doesn't store.
- **Attempts at the same moment.** Send more wrong passwords in parallel than the lockout
  allows and assert only that many are checked. Rationale: a count that is read, then
  written after a slow check, misses all the ones in between.
- **What can't be parsed is reported.** Feed an unnameable ticker through positions, orders
  and dividends and assert each is in `needs_review`. Rationale: `None` was skipped silently.
- **One company in two accounts.** Assert warnings add its accounts up, and that every list
  names the account.
- **Edits recompute what creation computes.** Change the date and currency of a USD trade
  and assert the exchange rate follows.
- *Status:* implemented in `tests/test_t212_review.py` and `tests/test_code_review.py`.
- **A split from every side.** Buy, split, sell, and assert shares, cost, gain, dividends and
  the oversell check agree; assert a published "split" that the broker's count doesn't
  confirm changes nothing. *Status:* `tests/test_splits.py`.

**2026-12-30, second review**
- **What a change of units leaves behind.** After a split, assert the target, stop-loss,
  alert state and messages, not only shares and cost; also before the split is recorded.
- **The same thing at another broker.** With "Keep both", assert that a sync leaves every
  typed row as it was. Rationale: matching was written for one broker and deleted a
  dividend from the other.
- **Any automatic change to the user's rows is reported** in the sync's result.
- **Every upstream failure in part.** Drop each half of Yahoo's answer in turn and assert that
  income, the calendar and stored amounts don't change.
- **A destructive input that is valid but empty.** Restore `{}`, no holdings, and each main
  table missing; assert 400 and nothing changed.
- **Delete, then sync.** Assert everything comes back, with more than one page of history.
- **Run the scripts**, don't read them: `backup.sh` against a real server, with a wrong
  password and an empty app.
- *Status:* `tests/test_code_review_2.py`.

**2026-12-30, third review**
- **A timestamp means one thing.** Assert that an edit to any other field, and a form saved
  unchanged, leaves `levels_set_at` as it was.
- **What the day's stored value would say.** On a split, assert the snapshot as well as the
  page, with Yahoo's list cached from before, and with the price ahead of the list.
- **A restore against the forms' rules**, one bad value at a time, and always beside it that
  Vigil's own backup restores, with broker records that break those rules (a real account has
  shares sold that its history never explains).
- **A guess is not an answer.** Drop the currency from a quote and assert the stored one stays.
- *Status:* `tests/test_code_review_3.py`.

**2026-12-30, pull request 7** (JameZUK)
- **Checked, then used.** Where an address, a file or a count is checked first and used after,
  change it in between and assert the checked one is used.
- **Test what runs.** No code path may depend on whether a test replaced something: use a real
  server on this machine instead. Rationale: the webhook tests had replaced the one call that
  mattered, and an Ollama on an IPv6 address without a port had never worked.
- **Every way to write it.** A blocked address as a number, percent-encoded, with a network
  card's name, and through a proxy; and beside them, home and VPN addresses that must work.
- *Status:* `tests/test_net.py`.
