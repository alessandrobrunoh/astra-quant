# Astra Quant — V10 Dynamic

Single-strategy, **paper-only** BTC and ETH simulator for a continuously running Linux host. It reads public market data over HTTPS and records simulated fills locally. There are no private exchange endpoints, API keys, real orders or live trading switch. Neither Kraken CLI nor OpenMarket is required on the host.

The default **Shadow $11** portfolio converts USD 11 to EUR at the first successful market snapshot, then keeps that initial EUR basis across restarts. It is a fixed simulated budget, not a connection to a private account. Changes in free margin or FX do not reset it. On upgrade it starts at the next sample without fabricating past positions. Below-step decisions leave positions unchanged without fees.

Three independent EUR 100, 250 and 500 reference portfolios run the **same Dynamic signal**. Each portfolio starts half in each asset's virtual ledger. Ledgers compound independently, without transfers, annual resets or buying spot assets. The amounts are not funds to deposit.

## Deploy with Docker Compose

No `.env` is required. To override defaults, run `cp .env.example .env` once before deployment and edit `DASHBOARD_PORT` (default 8787) or `TAKER_FEE` (default 0.0005). Compose reads `.env` automatically; direct Python commands use exported environment variables instead. **Do not create or supply Kraken Spot or Futures credentials.** Both feeds are public.

Use Docker Engine with Compose v2 or newer. Enable Docker at boot, synchronize the host clock with NTP, keep the machine awake and allow outbound HTTPS to `api.exchange.coinbase.com`, `futures.kraken.com` and `api.kraken.com`. Run from the repository root:

```sh
docker compose config -q
docker compose up -d --build
docker compose logs -f --tail=30 dynamic
```

Ctrl-C exits log viewing, not the service. First startup downloads daily Coinbase history from July 2017, rebuilds indicator memory and **immediately simulates today's decision** at current prices if all checks pass. No past trades are invented. The next decision is on the first successful cycle of the next UTC day. No archive is required.

### Private web dashboard

Open **http://127.0.0.1:8787/** on the host. For a remote machine run this on your laptop, keep SSH connected and open the same local URL:

```sh
ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 user@server
```

Replace the last `8787` with the server's `DASHBOARD_PORT` if changed. The dashboard has no login: keep it on loopback, use a trusted host and never forward its port publicly. Local users can read it. It runs in its own container with a read-only database mount; stopping it (`docker compose stop dashboard`) does not stop Dynamic. To run without Docker, use `python -m astra.dashboard` in a second terminal with the same `ASTRA_DATA` as the worker; `PORT` overrides the local port.

Select starting capital and a chart range. The page refreshes every minute. The 24H chart uses intraday samples; longer ranges show completed UTC days and the latest sample. Summary returns, drawdowns and transaction costs are since inception, not limited to the chart window. Funding is cumulative from the displayed timestamp (older journals start counting on upgrade). Signed exposure and negative funding costs indicate short exposure and funding received respectively. The decision log includes skipped orders.

With at least two completed days, daily charts request up to one year of public EUR prices from Yahoo Finance (`query1.finance.yahoo.com`, `BTC-EUR` and `VWCE.DE`, cached for 30 minutes). Each benchmark starts at portfolio equity on its first matching close; missing quotes carry forward for at most five days. These are illustrative price comparisons without fees, not simulated purchases. Latest intraday portfolio equity is not a benchmark close. If quotes are unavailable, the dashboard still shows the ledger. Only public symbols and a fixed range are requested, never journal contents. The worker does not use this feed.

```sh
docker compose ps
docker compose exec dynamic python -m astra status
docker compose exec dynamic python -m astra pause
docker compose exec dynamic python -m astra resume
docker compose restart dynamic
docker compose stop dynamic
docker compose start dynamic
```

Run `status` over SSH for a terminal dashboard. It shows the last sample, next UTC boundary, equity, return, peak, current and worst sampled drawdown, gross/net EUR exposure, recent curve, lots, signed target and actual weight per leg. Daily drawdown uses the last available sample of each completed UTC day, not the exact exchange close. The sparkline rescales each portfolio independently. A negative weight is a short, not a loss. `monitor` means no decision on this sample; see `decisions` for earlier fills.

Pause takes effect at the next cycle, persists across restarts and **does not flatten positions**. Prices and funding continue to affect equity. Resuming can execute today's pending decision but cannot repeat a completed one. Missed days update indicator history only.

The process sleeps 120 seconds after each cycle. Compose restarts exited containers unless explicitly stopped. A health check reports stale data after 420 seconds, unresolved cycle errors, missing signals or a stopped leg. A paused, up-to-date process is healthy. **Unhealthy is not an automatic restart**: monitor `docker compose ps` and logs externally. Public API failures are logged and retried. Check host time, connectivity, missing candles, funding history and contract changes before intervening.

## Persistence and maintenance

The container runs as UID 10001 with a read-only root filesystem. Keep one writer and a local named volume `paper` mounted at `/data`. SQLite and an exclusive file lock protect the journal. Keep the same Compose project name when upgrading; another name creates a separate volume. Do not use `docker compose down -v` unless you intend to erase the forward test.

Online backup using SQLite's snapshot API:

```sh
docker compose exec dynamic python -c 'import sqlite3 as s; s.connect("/data/paper.sqlite").backup(s.connect("/data/backup.sqlite"))'
docker compose cp dynamic:/data/backup.sqlite ./backup.sqlite
```

Keep the backup off the host and outside Git. Save the `PAUSE` flag separately if needed. To restore, stop the writer, restore the backup as `paper.sqlite` in a fresh volume writable by UID 10001, then start with the same version and check `status`. A restored journal cannot know about decisions made after the backup. Before updates, back up, run tests, then `docker compose up -d --build`. Logs rotate; SQLite history does not. Monitor disk usage.

Inspect the latest decisions without installing a database client:

```sh
docker compose exec dynamic python -c 'import sqlite3; db=sqlite3.connect("file:/data/paper.sqlite?mode=ro",uri=True); print(*db.execute("SELECT datetime(ts, ?), capital, asset, payload FROM decisions ORDER BY ts DESC LIMIT 6", ("unixepoch",)),sep="\n")'
```

Timestamps are Unix seconds. `candles` stores normalized source rows, `signals` stores daily indicators and weights, `decisions` includes fills and below-step skips, `samples` stores quotes, FX, version, fee, funding, positions and portfolio equity, `closes` records completed days and `errors` records failures. Decisions and the corresponding sample commit together. The current strategy version is `dynamic-1`; use a new journal when changing strategy rules.

## Local use and verification

Use Python 3.12 on Linux/macOS (POSIX locks), or the supplied image.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
ASTRA_DATA=data/smoke python -m astra once
python -m astra run
```

`once` writes a real **paper** sample, so isolate smoke tests from permanent data. Default local directory: `data/`. `TAKER_FEE` is a fraction, default `0.0005` (0.05% per fill), not a claim about any user's fee tier. Set it before starting Compose and recreate the container to change it. No secrets are needed.

### Frozen replay

The reference dataset is not distributed in this repository. For the original V10 or byte-identical V10B archive, run locally:

```sh
export V10_ARCHIVE="$HOME/Documents/V10B.zip"
python -m astra replay --archive "$V10_ARCHIVE"
python -m unittest discover -s tests -v
unset V10_ARCHIVE
```

Replay reads data files only, does not execute archived code, does not access the network and never seeds the paper ledger. The two archive-dependent tests skip when `V10_ARCHIVE` is unset. `run` and `once` can optionally use `--archive` or `V10_ARCHIVE` to seed **only** spot indicator history on an empty database. Subsequent missing days come from Coinbase. Revised public candles can differ from the frozen archive.

Expected results: all 3,283 daily closes from 2018-01-01 through 2026-12-27 must agree within EUR 0.01 for each capital:

| Initial EUR | Final EUR | Historical CAGR | Close drawdown |
|---:|---:|---:|---:|
| 100 | 447.27 | 18.14% | -16.54% |
| 250 | 1,120.68 | 18.16% | -16.26% |
| 500 | 2,252.93 | 18.23% | -16.26% |

Replay uses Coinbase spot as an execution proxy before 2022-03-23, Kraken perpetual prices thereafter with spot fallback, theoretical opens, prior-day ECB USD/EUR for sizing and same-day FX for P&L. Missing funding is zero; archived funding begins in December 2025. These are development-period results, not independent evidence of future returns.

## Signal and execution model

1. `astra/strategy.py` validates both daily Coinbase USD series, excludes today's candle and computes targets for the following UTC day. Breakouts retain the last direction beyond the previous 20 highs/lows. Bands start with the 2018-01-01 target. Rebuilding the full series preserves memory across restarts.
2. Sizing `V = 0.5 × shock_factor × min(1, 0.02 / sigma)` uses the 20-day sample standard deviation of daily simple returns. Any absolute return of at least 6% in the last three days halves sizing.
3. A blends 10/40 SMA trend and breakout with 20-day mean reversion at absolute z-score ≥ 1.5. The trend weight rises linearly from zero to one as 20-day efficiency rises from 0.20 to 0.40. A must agree with the 100-day SMA direction. B follows confirmed trends; its shorts require both assets below SMA100. P uses the mean sign of 20/60/120-day price changes.
4. Each component keeps its previous filtered value for same-sign changes strictly below 0.05. Dynamic doubles `0.25 A + 0.25 B + 0.50 P` only when all momentum votes agree with its direction and `V ≥ 0.40`. This applies independently to longs and shorts. No final band or intraday signal.
5. `astra/market.py` checks Kraken `PF_XBTUSD` and `PF_ETHUSD` linear contract metadata, ticker snapshots and EUR/USD. Spreads above 20 basis points, insufficient displayed size or invalid data block execution. The FX observation uses request time; Kraken spot ticker does not supply an independent quote timestamp.
6. `astra/accounting.py` marks existing lots at mid, converts incremental USD P&L at current FX and trades only the difference to target. Changes truncate toward zero in steps of 0.0001 BTC and 0.001 ETH. Paper buys pay ask, sells receive bid. Spread and fee are each charged once. These steps are not a guarantee of exchange order acceptance.
7. `astra/service.py` persists one decision per UTC day, capital and asset. Absolute hourly funding is prorated over elapsed seconds on previously held quantities, positive rates charged to longs. Current and previous hour gaps trigger retry; up to four older missing hours per asset per recovery interval are explicitly logged and estimated at zero. Larger gaps require review. A nonpositive leg is stopped. `astra/__main__.py` owns scheduling, lock and commands.

This is not an exchange matching engine. There is no margin or liquidation model, hard drawdown cap, stop loss, tax calculation, FX conversion fee, guaranteed fill or external notification service. Overnight gaps, data outages and price changes between samples can hide larger losses. Only the journal created after startup is a forward test.
