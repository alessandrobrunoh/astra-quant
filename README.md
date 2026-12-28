# Astra Quant — V10-final

One strategy for Kraken's BTC/USD linear perpetual (`PF_XBTUSD`). The default
deployment computes a daily signal, simulates a single EUR 500 account and
serves a read-only **paper** dashboard. The optional `live` profile trades
**real funds without prompting**. It keeps its own order journal and uses
Kraken margin equity, never the EUR 500 simulation balance. All state is in
PostgreSQL.

## What V10-final does

- **Signals** (`astra/strategy.py`): only complete UTC Coinbase BTC-USD and
  ETH-USD days. ETH is required for the joint bearish filter, not traded.
  Daily history starts in July 2017; the component bands start with the
  2018-01-01 decision. Missing days or undefined indicators block decisions.
- **Sizing:** daily return volatility is the sample standard deviation over
  20 days. The risk factor is `0.5 × min(1, 0.02 / sigma)`, halved after a
  move of at least 6% among the last three close-to-close returns.
- **Direction:** A blends 10/40-day trend and 20-day breakout with mean
  reversion, filtered by SMA100. B requires trend confirmation; shorts
  require both BTC and ETH below SMA100. P averages the signs of 20/60/120-day
  momentum. Each component keeps its previous filtered weight for same-sign
  changes under five percentage points. The target is `25% A + 25% B + 50% P`,
  doubled only if all three momentum votes agree with its direction and the
  risk factor is at least 0.40. A negative weight is a short, not a forecast
  probability.
- **Quantity:** change only the difference to target. Round to the nearest
  0.0001 BTC, truncating if the rounded result would exceed the budget.
  A nonzero target gets at least one lot if affordable. This can substantially
  oversize weak signals on small accounts. A reversal flattens first.
- **Exits:** stop at `4 × sigma` (5–12%), take profit at `6 × sigma`
  (maximum 50%), from average entry. Neither follows the best price.
  An exit blocks reentry until the next UTC day. Live triggers also account
  for isolated margin and tick precision, as described below.

## Docker Compose deployment

Use `deploy/docker-compose.yml` (Docker Compose 2.24+). It runs `postgres`,
the paper worker `dynamic`, the `dashboard` and, optionally, `live`. It needs
the external `proxy` network and Traefik (`websecure`, resolver `le`). Only
the dashboard is routed. Set DNS and `APP_DOMAIN` before startup. In Komodo,
use the same Compose path and paste the variables into the stack environment.
No file or directory has to be created or copied on the server.

```sh
test -f deploy/.env || cp deploy/.env.example deploy/.env
chmod 600 deploy/.env
# Set DASHBOARD_USERS and POSTGRES_PASSWORD before starting. Never use the example hash.
export COMPOSE_FILE=deploy/docker-compose.yml
docker compose config -q
docker compose up -d --build
docker compose ps
docker compose logs -f --tail=30 dynamic
docker compose exec dynamic python -m astra status
```

| Variable | Default | Purpose |
|---|---|---|
| `APP_DOMAIN` | `bot.alessandrobrunoh.it` | Router rule and the only `Host` the dashboard answers |
| `DASHBOARD_USERS` | required | Traefik basic-auth users, comma-separated `user:hash` |
| `POSTGRES_PASSWORD` | required | Database password, for example from `openssl rand -hex 24`; applied when the volume is created |
| `IMAGE_TAG` | `latest` | Image tag built or pulled for the Astra containers |
| `TAKER_FEE` | `0.0005` | Simulated taker fee per fill, as a fraction |
| `COMPOSE_PROFILES` | empty | `live` also starts the bot that sends real orders |
| `KRAKEN_FUTURES_API_KEY`, `KRAKEN_FUTURES_API_SECRET` | empty | Required by `live`; passed only to `live` and `account-check` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | empty | Optional notifications and commands of `live` |

Traefik basic auth is the only web access control. Use `openssl passwd -apr1`
interactively and escape each `$` of the hash as `$$` in `deploy/.env`. Treat
that file as a secret: never commit it or put exchange keys in labels or images.

The Astra containers run as UID 10001 and PostgreSQL as UID 70, all with
read-only root filesystems. PostgreSQL is reachable only through an internal
network; the services share one database user and the dashboard opens
read-only transactions. A failed health check does not restart a process
automatically. A sample older than 420 seconds is unhealthy. The first start
downloads history back to 2017, so allow up to five minutes.

## Persistence and maintenance

The named volume `postgres` holds the paper account, the live journal and the
pause flags. Advisory locks allow one paper worker and one live process per
database. Keep the same Compose project name when upgrading. `docker compose
down -v` erases everything. Another PostgreSQL major version needs a dump and
restore.

```sh
docker compose exec -T postgres pg_dump -U astra -Fc astra > astra.dump
docker compose exec dynamic python -m astra pause
docker compose exec dynamic python -m astra resume
```

Keep backups off-host and outside Git. To restore, stop `dynamic`,
`dashboard` and `live`, then:

```sh
docker compose exec -T postgres pg_restore -U astra -d astra --clean --if-exists < astra.dump
```

A restored journal does not know about later orders: expect a drift block and
audit it against Kraken. Earlier versions kept SQLite files; these are neither
imported nor deleted, and the paper account restarts from EUR 500.

`candles` and `signals` cache daily inputs, `samples` contains versioned UTC
snapshots, `paper_events` daily decisions and intraday exits, `closes` daily
marks and `errors` worker failures. `intents`, `stops` and `events` are the
live journal; `pauses` holds the pause flags. Timestamps are Unix seconds.
A pause prevents new decisions but does not close positions or disable exits.
Missed days are not filled with fictitious trades. Back up and run the tests
before updates. Logs rotate; database history does not.

## Paper account and dashboard

The worker checks prices and exits about every 120 seconds. It starts flat,
converts EUR 500 to USD once and converts marked equity back to EUR for
display. It buys at ask, sells at bid and charges `TAKER_FEE` per fill.
Funding uses absolute USD per BTC prorated by elapsed time. Recent missing
rates trigger retry; up to four older missing hours are flagged and estimated
at zero. Larger gaps require inspection. Paper exits use sampled mid prices,
so spikes between samples are missed. No liquidation, partial fills, tax or
FX fees are simulated.

The dashboard refreshes every minute. `/report/{period}/{page}` accepts
periods 1, 7, 30, 365 or 0 (all) and a zero-based history page. The 24H
chart uses intraday observations. Longer ranges use the last sample of
each completed UTC day plus the latest sample. Optional Yahoo Finance
benchmarks (`BTC-EUR`, `VWCE.DE`) use up to one year of daily EUR closes,
rebased at the first matching point, carrying missing quotes up to five days.
The worker does not use this feed. The dashboard never reads the live journal.

## Local use and tests

Use Python 3.12, a synchronized clock, HTTPS access to
`api.exchange.coinbase.com`, `futures.kraken.com` and `api.kraken.com`, and a
throwaway PostgreSQL server. No credentials are required.

```sh
docker run -d --rm --name astra-test-pg -p 127.0.0.1:55432:5432 -e POSTGRES_USER=astra -e POSTGRES_PASSWORD=test postgres:18-alpine
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
export PGHOST=127.0.0.1 PGPORT=55432 PGUSER=astra PGPASSWORD=test PGDATABASE=astra
python -m astra once
python -m astra run
```

Tests use `ASTRA_TEST_DSN` (default: the container above) and a temporary
schema each. `once` writes a real paper sample, so never point it at the
permanent database. In another terminal with the same environment:

```sh
python -m astra status
python -m astra.dashboard
```

Open http://127.0.0.1:8787/ (`PORT` overrides the port). Keep the local
server on loopback; it has no login.

## Replay

The optional V10B archive is not included. Replay reads data, not archived
code, and never opens a trading account or writes to the database.

```sh
export V10_ARCHIVE="$HOME/Documents/V10B.zip"
python -m astra replay
python -m astra replay --hourly
python -m unittest discover -s tests -v
unset V10_ARCHIVE
```

The offline replay starts each window flat with EUR 500 and uses the
archived Kraken perpetual from 2022-03-23 through 2026-12-27. `--hourly`
downloads public hourly Kraken candles for the 2026 window only; it does not
change the signal frequency. The previous day's signal trades at the open.
Existing exits are checked first; ambiguous bars take the stop first.
The full day's available funding is charged on the post-open position;
missing funding is zero, with coverage printed. Most pre-December 2025
funding is unavailable. The base case uses 5 bps each for fees and slippage;
stress doubles both. These are historical simulations, not forecasts.
With the reference archive the daily base replay ends at EUR 974.22 for the
full period and EUR 712.95 for 2026. `run` and `once` can optionally use
`--archive` to seed missing spot history on an empty database.

## Kraken Futures production access

Private calls use signed REST v3 directly, without following redirects or
retrying. Use one dedicated account and one live instance. Compose passes the
keys from `deploy/.env`; a host command reads them from the environment or an
ignored, owner-only root `.env`, with `PG*` pointing at the worker's database.
Prefer read-only keys for inspection; never grant withdrawals or transfers.

```sh
docker compose stop live
docker compose run --build --rm -T account-check
```

`python -m astra.live status` reads Kraken margin, positions and orders and
checks the journal. It cannot run while `live` holds the lock. `check` also
checks the latest unpaused V10-final signal (same UTC day, at most 300 seconds
old), worker errors and trade eligibility. Both are read-only at Kraken, though
they can rebuild an empty journal. A successful check is not authorization to
trade.

**Real orders:** `review --asset BTC` requires interactive confirmation.
The `live` Compose profile runs `python -m astra.live run` **without
confirmation**. Never run two instances, even on different hosts. Both use
Kraken margin equity, check free margin, maintenance, gross exposure and
displayed size, and reserve a single intent per UTC day and asset before
submitting a fill-or-kill limit order. A timeout, rejection, partial or
ambiguous result blocks further activity. `recover` reads recent fills and
requires a matching exchange ID, quantity, symbol, side and account position;
never discard the journal or blindly resubmit.

**Empty journal:** on a new server or after losing the database, the bot
rebuilds its journal from Kraken's recent fills and its resting exits, only if
the last fill of the position carries the bot's own client ID. A position
opened or changed by hand is never adopted: it causes drift and blocks orders.

Live exits are separate reduce-only market-on-trigger orders resting at
Kraken, checked before and after each cycle, including during pauses. An
isolated position's stop is capped at 80% of estimated liquidation room.
Exit levels are replaced for size changes or price changes over 1%.
This is not a guaranteed loss cap: placement can fail, liquidation can
precede execution and fills can slip. Supervise positions directly at Kraken.

Optional Telegram notifications use `TELEGRAM_BOT_TOKEN` and a numeric
`TELEGRAM_CHAT_ID`. Only a private message whose sender and chat both match
that ID can invoke `/status`, `/segnali`, `/ordini`, `/errori`, `/paper`,
`/pausa`, `/riprendi` or `/help`. `/paper` is simulated, `/status` is real.
Telegram pause is independent of worker pause; both must be clear before new
orders are possible.
