# Vigil Capital

A self-hosted dashboard for your shares and dividends: what they're worth, what they
pay, and what you've actually made. It counts in pounds, handles US and UK shares, and is
made for one UK investor running it on a home server.

![The Dividends tab: value, chart and holdings](docs/screenshots/dividends.png)

| Money made | Terminal theme | On a phone |
|---|---|---|
| ![The Money made tab](docs/screenshots/money-made.png) | ![The Terminal theme](docs/screenshots/terminal.png) | ![The Dividends tab on a phone](docs/screenshots/phone.png) |

*The screenshots show invented holdings, prices and amounts.*

## Before you run it
- **Signing in is always required.** The first time you open it, you create the password.
  Do that straight after installing: until then, whoever opens it first chooses it.
- **This isn't financial or tax advice.** Any figure can be wrong, including the tax-year
  estimates and share matching. Check them against your broker's records and HMRC's
  guidance.
- **Prices come from Yahoo Finance**, through the unofficial yfinance library. Yahoo's
  data is meant for personal use. It can be late or wrong, and can stop working without
  notice.
- **The Trading 212 sync is new.** It has been checked against real Invest and Stocks ISA
  accounts, but only one person's. It can't import share splits, spin-offs or mergers:
  after a sync, Vigil lists any share count that differs from Trading 212's.
- **The AI review is experimental.** Proton Lumo has been used for real, but Claude, Gemini
  and Ollama have only been tested against stand-ins built from their documentation. Any of
  them can get a figure wrong, so check before you act on an answer.
- Both are off until you add a key.

> Architecture, data model, and API contract live in **[CLAUDE.md](CLAUDE.md)**.

## Features
- **Three-tab portfolio layout:** **Short-Term / Swing** (default tab) with its own totals and active positions (`days_held` highlighting ≥14d holdings and target/stop proximity indicators); **Dividends** tab with the income calendar, yield vs. mortgage/ISA benchmarks, allocation donut, UK tax year summary, and news; **Money Made** tab showing profit from selling stocks + dividend income across timeframes (`This month`, `30d`, `90d`, `This year`, `Tax year`, `12m`, `All`), a side-by-side **Profit by period** comparison table, a **Monthly / Yearly breakdown**, cumulative chart, per-ticker breakdown, closed-trades ledger, and received-dividends ledger.
- Holdings with multiple purchase tranches → weighted-average cost (in GBP).
- Live prices + automatic GBP/USD conversion.
- Per-holding **price gain/loss** *and* **total return** (price + dividends) in £ and %.
- **Realised profit over time** — chronological cumulative chart, period comparison table, and monthly/yearly breakdown of realised stock gains, received dividends, and total return, filterable by book (`swing`, `dividend`, `all`) and timeframe (`month`, `30d`, `90d`, `ytd`, `tax_year`, `1y`, `all`).
- **Optional read-only Trading 212 sync** — positions, filled orders, dividends, cash and interest from your Invest and Stocks ISA accounts (the API doesn't cover the SIPP or Cash ISA). Connect them under **Settings → Connections**, then use `⇄ Sync T212` or `⟳ Refresh`.
- Dividend schedule (ex/pay dates, frequency), **projected income**, and
  **received-income tracking** (30d / 12m / all-time) with manual correction.
- **Upcoming dividend calendar** across all holdings, date-ordered, plus a
  **Dividends to confirm** list of past payments you haven't recorded yet, each
  with an estimated amount.
- **Target-sell / stop-loss** monitoring with "approaching" and "breached" flags.
- **Background checks** every 15 minutes on weekdays: alerts and the daily value
  point don't depend on the page being open (`CHECK_INTERVAL_MINUTES`, `0` = off).
- **Yield on cost / on value** vs configurable benchmarks (mortgage, ISA).
- **Allocation** table + donut chart.
- **Income after US tax:** US dividends show what reaches you, after the 15% taken at
  source (30% without a W-8BEN, none in a SIPP). Set another rate per holding.
- **Accounts and cash:** Invest, Stocks ISA, SIPP and Cash ISA, with cash balances and
  interest counted in Money made. The same share can be in more than one.
- **AI review (optional, experimental):** ask Claude, Gemini, Proton Lumo or a model on your own Ollama
  server about your holdings, trends and risks, and choose per chat. It reads a snapshot
  and can't change anything. Connect them under **Settings → Connections**; all but
  Ollama charge per question.
- **Four layouts and seven themes**, chosen under **Appearance** and saved for every
  device: Studio, Cards, Desk (dense) or Classic, in Midnight, Evergreen, Carbon,
  Dusk, Terminal, Daylight or Broadsheet, or matching your device's light/dark setting.
- Per-ticker **news feed** (Yahoo Finance RSS), auto-refreshed.
- **Disposals** with UK share matching (same-day, 30-day "bed & breakfast",
  then Section 104 pool), realised gains, XIRR, and a UK tax-year estimate
  (GIA holdings only — ISA is tax-free).
- **CSV export** of holdings, dividends and sales; full JSON **backup/restore**.
- All data in **SQLite on a named Docker volume** — survives rebuilds.
- 15–30 min caching of all external calls; **manual refresh** forces a re-fetch.

## Quick start (Docker — recommended)

```bash
cp .env.example .env          # optional: tweak PORT, benchmarks, etc.
docker compose up -d --build
```

Then open `http://<server-ip>:8765` and create your password straight away. Until you do,
nothing else on the page works, and whoever opens it first chooses it.

- Data persists in the `vigil-data` named volume (`docker volume ls`).
- Change the exposed port by setting `PORT` in `.env` (container always listens
  on 8765 internally; the left side of the compose port mapping is the host).
- `restart: unless-stopped` keeps it running across reboots.
- Health endpoint: `GET /api/health` (used by the compose healthcheck).

### Backup / restore
**⚙ Settings → Download backup** saves a JSON file with every holding,
purchase, sale, dividend, setting and snapshot. **Restore** replaces all data
from such a file. It's atomic: an invalid file is rejected and nothing changes.
Keep a copy somewhere other than the Docker host, because the volume is the
only other copy of your data.

**Automated:** `scripts/backup.sh` pulls a backup, checks it's complete, and
keeps 30 days of history. Run it from cron on a *different* machine than the one
hosting the app:

```bash
# crontab -e  (daily at 03:17)
17 3 * * * VIGIL_URL=http://<app-host>:8765 VIGIL_PASSWORD_FILE=$HOME/.vigil-password /path/to/vigil-capital/scripts/backup.sh >> ~/backups/vigil-capital/backup.log 2>&1
```

`VIGIL_PASSWORD_FILE` is a file holding your Vigil password. Make it readable only by you
(`chmod 600`). Behind a sign-in proxy the script can't sign in, so copy the database.

The SQLite DB and CSV exports also work as a backup:

```bash
# Copy the live DB out of the volume
docker compose cp vigil:/data/dashboard.db ./backup-dashboard.db
# Or use the in-app CSV exports: Export ▾ → Holdings CSV / Dividends CSV
```

To restore, copy a `dashboard.db` back into the volume and restart. The
container entrypoint re-asserts `/data` ownership to the app user on every
start, so a file restored as root is fixed automatically — no manual `chown`.

## Local development (no Docker)

Requires Python 3.12+. yfinance needs outbound internet.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python wsgi.py                 # http://localhost:8765
# or: gunicorn wsgi:app --bind 0.0.0.0:8765
```

The dev DB is created at `./data/dashboard.db` (gitignored).

## Using it
1. **+ Add holding** — enter a ticker (e.g. `NVDA`, `MAIN`, `ARCC`), pick the **Book** (`Short-Term / Swing` or `Dividends`), and optionally an opening tranche. Enter the price per share **in £** (what you actually paid); use USD only if you know the dollar price and FX rate.
2. **Manage** (per row) — switch book, add/remove tranches, record sales, set
   target/stop-loss, and record dividends actually received (enter the real £
   amount for accuracy). Trades need a date (it defaults to today): share
   matching is chronological, and a sale for more shares than you held is
   rejected.
3. **⚙ Settings** — benchmark rates, alert band %, and cache intervals.
4. **⚙ Settings → Connections** *(optional)* — add your Trading 212 and AI keys. Each is checked, then kept in a file on your server that only Vigil can read. It's never shown again and isn't in your backups, so add your keys again if you move to a new server. You can set them in `.env` instead: see `.env.example`.
5. **⇄ Sync T212** *(optional)* — appears once Trading 212 is connected. Runs a read-only idempotent sync. New tickers go in the Swing book unless `T212_DEFAULT_BOOK=dividend`. GBP accounts only. Trades you typed that don't match Trading 212's are never doubled: the app asks which to use. Share splits aren't imported: the app lists them, and any share count that differs from the broker's, after the sync.
6. **⟳ Refresh** — runs Trading 212 sync (if connected) and forces a live yfinance re-fetch (otherwise market data is cached ~20 min).

## Currency & return model (important)
Home currency is GBP. A UK investor's return legitimately includes FX movement,
so we do **not** strip it out: cost basis is the GBP you paid, current value uses
the live FX rate, and the difference (price + FX) is the reported gain. Targets,
stop-losses, and the quoted price are shown in **USD** (the number you watch).
Full detail in [CLAUDE.md §3](CLAUDE.md).

## Tests

```bash
pip install -r requirements-dev.txt   # runtime deps + pytest
pytest -q
```

The pure financial engine needs no third-party packages and can be run alone:

```bash
python3 tests/test_portfolio.py
```

The financial calculation engine (`app/core/portfolio.py`) is pure and has the
heaviest test coverage (FX, weighted-average cost, total return, alerts, yields).

## Security
Always on, with no configuration needed:
- **CSRF protection:** state-changing requests from other websites are refused.
- **Host-header allow-list:** blocks DNS-rebinding attacks. Opening the app by
  IP address or `localhost` always works. If you use a hostname, add it to
  `ALLOWED_HOSTS`, or you'll get *"untrusted Host header"*.

**Signing in can't be turned off.** There are two ways to do it:

**1. A password (the default).** You create it on your first visit. Only a hash of it is
kept (PBKDF2-SHA256, 600k iterations), on the data volume.
- Five wrong passwords lock that client out for 15 minutes. A sign-in lasts 30 days.
- Forgotten it, or want a new one? This removes it and signs everyone out. Then open the
  app and create another:
  ```bash
  docker compose exec vigil python -m app.security reset-password
  ```
- To fix the password in `.env` instead, make a hash with
  `docker compose run --rm vigil python -m app.security hash-password` and set
  `AUTH_PASSWORD_HASH='...'`. Keep the single quotes, as the hash contains `$`.

**2. Your own sign-in proxy** (Authentik, Authelia and the like), so you don't sign in
twice. Vigil then refuses any request without the header the proxy adds for a signed-in
user:

```bash
AUTH_PROXY_HEADER=Remote-User     # the header your proxy adds
ALLOWED_CLIENTS=172.18.0.5        # only the proxy's address: anyone else allowed
                                  # to connect could add the header themselves
```

The app won't start with the first and not the second. Make sure the proxy removes that
header from what visitors send.

If you open the app by a name or over HTTPS, also set:

```bash
ALLOWED_HOSTS=vigil-capital.example.com   # the hostname you browse to
COOKIE_SECURE=true                        # when served over HTTPS
PROXY_FIX_HOPS=1                          # when behind one reverse proxy/tunnel
```

Then run `docker compose up -d`. `/api/health` stays open for the container healthcheck.

To let only specific machines connect at all (for example your reverse proxy
and your desktop), set `ALLOWED_CLIENTS=192.168.1.10,192.168.1.20` (IPs or CIDRs).
Everyone else gets 403. `/api/health` stays open, and the check uses the real
connecting address, so a forged `X-Forwarded-For` header can't get around it.

For an internet-facing deployment, an access layer in front of the app (for
example Cloudflare Access) is still recommended as defence in depth. Details
are in [CLAUDE.md §12](CLAUDE.md).

## Licence
[MIT](LICENSE). The bundled fonts, Archivo and JetBrains Mono, are under the SIL Open Font
License: see `app/static/fonts/`.
