# Vigil Capital

[![CI](https://github.com/ajacks-595/vigil-capital/actions/workflows/ci.yml/badge.svg)](https://github.com/ajacks-595/vigil-capital/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](Dockerfile)

A self-hosted dashboard for your shares and dividends: what they're worth, what they
pay, and what you've actually made. It's made for one UK investor with a home server.

- **Counts in pounds.** US, UK and European shares, with the currency gain or loss included.
- **Knows the UK rules.** HMRC share matching, tax years and allowances, and US tax taken
  from dividends.
- **Keeps to itself.** One container and one SQLite file. No tracking, and the page loads
  nothing from other sites.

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
  accounts, but only one person's. It works out share splits, but can't import spin-offs or
  mergers: after a sync, Vigil lists any share count that differs from Trading 212's.
- **The AI review is experimental.** Proton Lumo has been used for real, but Claude, Gemini
  and Ollama have only been tested against stand-ins built from their documentation. Any of
  them can get a figure wrong, so check before you act on an answer.
- Both are off until you add a key.

## Features

**Holdings and trades**
- Two books, **Swing** and **Dividends**, each with its own tab, totals and allocation.
- Several purchases per holding, with average cost, fees and exchange rates. Edit any of them later.
- Share splits, such as 3 for 1. Vigil spots them, and asks before changing what you typed in.
- Price gain and total return (price plus dividends) in £ and %, and the yearly rate (XIRR).
- Targets and stop-losses, with alerts to Mattermost or Discord. Prices are checked in the
  background, so the page needn't be open.

**Dividends**
- Expected income, and yield on cost and on value beside your mortgage and savings rates.
- A calendar of coming payments, and a list of past ones to confirm.
- US dividends shown after the 15% taken at source (30% without a W-8BEN, none in a SIPP).

**Money made and UK tax**
- Profit from sales, dividends and interest by month, tax year or any period, with every closed trade.
- Same-day, 30-day and Section 104 share matching.
- A tax-year estimate for shares outside an ISA or SIPP.

**Accounts and Trading 212**
- Invest, Stocks ISA, SIPP and Cash ISA, with cash and interest. A share can be in more than one.
- Optional read-only Trading 212 sync for Invest and Stocks ISA: trades, dividends, cash and
  interest. Its API doesn't cover the SIPP or Cash ISA.

**AI review (optional, experimental)**
- Ask Claude, Gemini, Proton Lumo or a model on your own Ollama server about your holdings.
  It reads a snapshot and can't change anything. All but Ollama charge per question.

**Looks and data**
- Four layouts and seven themes, light and dark, and a phone view.
- News for your tickers, CSV exports, and a full backup you can restore.

## Quick start (Docker — recommended)

```bash
mkdir vigil-capital && cd vigil-capital
curl -O https://raw.githubusercontent.com/ajacks-595/vigil-capital/main/docker-compose.yml
docker compose up -d
```

It downloads a ready-made image for Intel, AMD or ARM (a 64-bit Raspberry Pi).

Then open `http://<server-ip>:8765` and create your password straight away. Until you do,
nothing else on the page works, and whoever opens it first chooses it.

- To update: `docker compose pull && docker compose up -d`. Download a backup first.
- For other settings, save [`.env.example`](.env.example) beside it as `.env` and edit that.
- To build it yourself, clone the repository, uncomment `build: .` in `docker-compose.yml` and
  run `docker compose up -d --build`.
- Data persists in the `vigil-data` named volume (`docker volume ls`).
- Change the exposed port by setting `PORT` in `.env` (container always listens
  on 8765 internally; the left side of the compose port mapping is the host).
- `restart: unless-stopped` keeps it running across reboots.
- Health endpoint: `GET /api/health` (used by the compose healthcheck).

### Backup / restore
**Settings → Download backup** saves a JSON file with every holding,
purchase, sale, dividend, cash balance, setting and snapshot. **Restore** replaces all data
from such a file. It's atomic: an invalid, cut-short or empty file is rejected and nothing
changes.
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
# Or use Export on the page: Holdings, Dividends or Sales CSV
```

To restore, copy a `dashboard.db` back into the volume and restart. The
container entrypoint re-asserts `/data` ownership to the app user on every
start, so a file restored as root is fixed automatically — no manual `chown`.

## Local development (no Docker)

Needs Python 3.12 or newer (the image uses 3.15) and an internet connection for prices.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python wsgi.py                 # http://localhost:8765
# or: gunicorn wsgi:app --bind 0.0.0.0:8765
```

The dev DB is created at `./data/dashboard.db` (gitignored).

## Using it
1. **Add holding:** enter a ticker as Yahoo writes it (`NVDA`, `MAIN`, or `LGEN.L` for
   London), pick the book and account, and add your first purchase if you like. Enter the
   price you paid: in pounds, in pence, or in dollars with the exchange rate.
2. **Manage** (on each holding): add, edit or remove purchases, sales and dividends, and set a
   target or stop-loss. Trades need a date, because UK share matching goes by date, and you
   can't sell more than you held that day.
3. **Settings:** the rates to compare with, alerts, how often prices are fetched, and backups.
4. **Settings → Connections** *(optional)*: your Trading 212 and AI keys. Each is checked, then
   kept in a file on your server that only Vigil can read. It's never shown again and isn't in
   your backups, so add your keys again if you move to a new server. You can set them in
   `.env` instead: see `.env.example`.
5. **Sync T212** appears once Trading 212 is connected. New tickers go in the Swing book unless
   `T212_DEFAULT_BOOK=dividend`. Only accounts in pounds work. If trades you typed in don't
   match Trading 212's, Vigil asks which to use, so nothing is counted twice.
6. **Refresh** fetches new prices now, and syncs Trading 212 if it's connected. Otherwise prices
   are up to 20 minutes old.

## How it counts
Everything is in pounds. Your return includes the change in the exchange rate, because that's
what you gained or lost: cost is what you paid in pounds on the day, and value uses today's
rate. Share prices, targets and stop-losses stay in the currency the share trades in: dollars,
pence or euros.

[CLAUDE.md](CLAUDE.md) is the full technical reference: the data model, the API and every rule
behind the figures. It has that name because AI coding tools read it too.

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
ALLOWED_CLIENTS=172.18.0.5                # that proxy's address
```

Without `ALLOWED_CLIENTS`, anyone who can reach the port could make up the address and host a
proxy passes on. Vigil then ignores them, so wrong passwords from everyone behind the proxy
count together.

Then run `docker compose up -d`. `/api/health` stays open for the container healthcheck.

To let only specific machines connect at all (for example your reverse proxy
and your desktop), set `ALLOWED_CLIENTS=192.168.1.10,192.168.1.20` (IPs or CIDRs).
Everyone else gets 403. `/api/health` stays open, and the check uses the real
connecting address, so a forged `X-Forwarded-For` header can't get around it.

For an internet-facing deployment, an access layer in front of the app (for
example Cloudflare Access) is still recommended as defence in depth. Details
are in [CLAUDE.md §12](CLAUDE.md). To report a security problem, see [SECURITY.md](SECURITY.md).

## No prices?
Ad-blocking DNS such as AdGuard or Pi-hole often blocks `fc.yahoo.com`, which Yahoo's prices
need. Allow it there, or uncomment the `dns` line in `docker-compose.yml`.

## Licence
[MIT](LICENSE). The bundled fonts, Archivo and JetBrains Mono, are under the SIL Open Font
License: see `app/static/fonts/`.
