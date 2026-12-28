# Astra Quant — V10 Dynamic

Single-strategy BTC and ETH simulator for a continuously running Linux host. **Compose runs paper trading only.** Neither container needs secrets or Kraken CLI. A separate, optional supervised host command can access Kraken Futures production. It is not a daemon; the worker and dashboard never trigger it.

The default **Shadow $11** portfolio converts USD 11 to EUR at the first successful market snapshot, then keeps that initial EUR basis across restarts. It is a fixed simulated budget, not a connection to a private account. Changes in free margin or FX do not reset it. On upgrade it starts at the next sample without fabricating past positions. Below-step decisions leave positions unchanged without fees.

Three independent EUR 100, 250 and 500 reference portfolios run the **same Dynamic signal**. Each portfolio starts half in each asset's virtual ledger. Ledgers compound independently, without transfers, annual resets or buying spot assets. The amounts are not funds to deposit.

## Production stack on a VPS (Komodo + Traefik)

`deploy/docker-compose.yml` is the public deployment: the same two hardened containers behind the Traefik edge proxy, at **https://bot.alessandrobrunoh.it**. Nothing is published; Traefik (external network `proxy`, entrypoint `websecure`, certificate resolver `le`) is the only way in, and it reaches the dashboard on port 8787. The worker has no inbound path. Both containers run as UID 10001 with a read-only root filesystem, no capabilities, `no-new-privileges`, memory and PID limits, and rotated logs. SQLite stays in the `paper` volume: writable by the worker, read-only for the dashboard. No Kraken credentials are involved; the stack is paper-only.

```sh
cp deploy/.env.example deploy/.env      # chmod 600, then set DASHBOARD_USERS
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml ps
```

Compose reads `deploy/.env` next to the file. In Komodo, point the stack at the repository with `deploy/docker-compose.yml` as the compose path and paste the same variables into its environment, or keep `deploy/.env` on the server. Settings:

| Variable | Default | Purpose |
|---|---|---|
| `APP_DOMAIN` | `bot.alessandrobrunoh.it` | Router rule and the only `Host` the dashboard answers |
| `DASHBOARD_USERS` | required | Traefik basic-auth users, comma-separated `user:hash` |
| `IMAGE_TAG` | `latest` | Image tag built or pulled for both containers |
| `TAKER_FEE` | `0.0005` | Simulated taker fee per fill |

The dashboard has no login of its own, so Traefik basic auth is its only access control and the `:?` check stops Compose if it is unset. Generate a hash with `openssl passwd -apr1` and use a long password without commas, spaces or `:`. Compose interpolates `$` in `.env`, so **every `$` of the hash must be written as `$$`** (`admin:$$apr1$$...`); the container then receives the real `$`. The hash is passed to the Traefik container as a label: treat it as a secret and never commit `deploy/.env`. Create the DNS record for the domain before the first start so the certificate is issued; while issuance is pending the router answers with Traefik's default certificate.

The dashboard starts only after the worker reports healthy, and `docker compose ... ps` shows both health checks. The worker's `start_period` is five minutes because the first start downloads Coinbase history back to 2017. To inspect or back up, use the same `docker compose -f deploy/docker-compose.yml exec ...` commands described below. With a remote Docker context, prefix them with `docker context use <name>` or `DOCKER_HOST`.

## Operating the stack

`deploy/docker-compose.yml` is the only Compose file. The commands below assume the following export from the repository root. Keep Traefik settings in `deploy/.env`, separate from any local exchange credentials. To reuse an existing repository-root `data/paper.sqlite`, set `PAPER_STORAGE=../data` in `deploy/.env` **before** starting the stack. Do not start a second writer.

Use Docker Engine with Compose v2 or newer. Enable Docker at boot, synchronize the host clock with NTP, keep the machine awake and allow outbound HTTPS to `api.exchange.coinbase.com`, `futures.kraken.com` and `api.kraken.com`. Run from the repository root:

```sh
export COMPOSE_FILE=deploy/docker-compose.yml
docker compose config -q
docker compose up -d --build
docker compose logs -f --tail=30 dynamic
```

Ctrl-C exits log viewing, not the service. First startup downloads daily Coinbase history from July 2017, rebuilds indicator memory and **immediately simulates today's decision** at current prices if all checks pass. No past trades are invented. The next decision is on the first successful cycle of the next UTC day. No archive is required.

### Private web dashboard

Compose serves the dashboard through Traefik only. For a local Python worker without Docker, run `python -m astra.dashboard` in a second terminal with the same `ASTRA_DATA` as the worker. Open **http://127.0.0.1:8787/** on that host. For a remote Python process, keep this SSH tunnel connected:

```sh
ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 user@server
```

`PORT` overrides the Python server's local port. The dashboard has no login of its own: keep it on loopback or behind authenticated Traefik. Stopping the dashboard does not stop Dynamic.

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

### V11 paper trial

`astra/trial.py` compares two **simulated** BTC-only accounts on the same signal, prices, fees and funding, each starting from EUR 500 converted to USD at the first sample. Both size positions like the live bot (nearest contract step, at least one, reversals flatten first). They differ only in their exits:

- **v10:** the live exits, a stop at 4 and a take profit at 6 daily volatilities from the average entry.
- **v11:** no take profit; the stop trails the best price since entry at the same distance and never loosens.

Exit prices are set once per UTC day and checked against the mid price every cycle, so spikes between two samples are missed. The isolated-margin limit on the live stop is not modelled. The trial has its own journal, `trial.sqlite`; a failure is logged and never affects the paper sample that live trading reads. It cannot send orders. Results appear in `python -m astra status` and in the Telegram `/paper` command; `/v11` adds the last simulated trades.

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

## Optional supervised Kraken Futures host process

For a **one-shot production account status**, explicitly run the `account-check` service in the `account` profile. This runs `astra.live status`, not the readiness check or an order loop. It reads the same paper storage as the worker. Only the temporary job mounts the root `.env` read-only (override its path via `KRAKEN_ENV_FILE`). Use a dedicated query-only Futures key: the mount protects the file from writes but does not restrict exchange permissions. Never copy credentials into a Docker image, Traefik labels or `deploy/.env`.

```sh
chmod 600 .env
mkdir -p live-state
export OPERATOR_UID=$(id -u) OPERATOR_GID=$(id -g)
docker compose -f deploy/docker-compose.yml run --build --no-deps --rm -T account-check
```

Account, positions, open orders, fills, cancellation and order submission use signed HTTPS directly to `https://futures.kraken.com/derivatives/api/v3/`. No CLI binary is installed in Docker. The client signs the exact URL-encoded body, uses nanosecond nonces and does not follow redirects or automatically retry. The status command only reads the exchange. A `STOP` after the account summary indicates a local reconciliation failure. A successful status does **not** mean trading is authorized.

**Production, not a sandbox.** `python -m astra.live` runs separately on a trusted host with the Python dependencies below. It does not require Kraken CLI or Lab. Never schedule it. Use one dedicated account, one host and one persistent checkout. Do not mix in discretionary trades or switch accounts. The **estimated gross notional** limit at review time is the account's margin equity. Funding, fees, price movement, liquidation and cross collateral can affect other funds; this is not an exchange loss guarantee. The dashboard displays simulated positions only.

The host reads `KRAKEN_FUTURES_API_KEY` and `KRAKEN_FUTURES_API_SECRET` from the process environment or plain assignments in an ignored, owner-only `.env`. Never paste secrets into commands, the README or tickets. Prefer read-only credentials for inspection. Never grant withdrawals or transfers. Use the same `ASTRA_DATA` directory as the running worker. `PAPER_STORAGE=../data` shares the host journal instead of the named volume; pre-create the directory with write access for UID 10001 and read access for the operator. Switching storage does not migrate an existing journal.

Read-only production checks (no order submission):

```sh
python -m astra.live status
python -m astra.live check
```

`status` reads margin, positions and open orders, checking them against `live-state/live.sqlite`. Protect and back up that directory separately. `check` additionally requires a recent, unpaused Dynamic sample from the current UTC day and no unresolved worker error. It reports whether each asset has an order eligible for review, or why not. A single valid sample is sufficient; there is no seven-day or profitability requirement. Both commands are read-only at Kraken and do not test production submission.

**Unattended mode:** the `live` Compose profile runs `python -m astra.live run` as a daemon. Every 120 seconds it reads Kraken margin, positions and orders, reconciles them with `live-state/live.sqlite`, and submits Dynamic's change for each asset **without a confirmation prompt**, at most once per UTC day and asset. Live changes round to the **nearest** contract step, falling back to rounding toward zero when that would exceed the asset's equity share. By operator choice the bot always holds **at least one step** in the signal's direction if it fits that budget, however weak the signal. On small accounts this can be several times the exposure Dynamic requested. The paper ledgers and archive replay still round toward zero, so live and paper positions can differ. It never retries an ambiguous submission, and skips the cycle on any error. Create the empty `live-state` directory first and export `OPERATOR_UID`/`OPERATOR_GID` so it can write its journal. `touch data/PAUSE` stops new orders without closing positions. Start it explicitly: `docker compose --profile live up -d live`. This mode sends real orders with real funds. Optional Telegram integration (order executed, skipped cycle, startup alerts, plus `/status`, `/segnali`, `/ordini`, `/errori`, `/paper`, `/pausa`, `/riprendi`, `/help` commands) is active when `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set in the same `.env`; otherwise they are skipped silently.

**BTC only:** real orders trade `TRADED` in `astra/live.py`, currently BTC with the whole margin equity. The paper ledgers, dashboard and archive replay still run both assets. Positions in other assets are neither traded nor protected by the bot.

**Dynamic exits:** every open position gets a reduce-only stop loss and take profit resting on Kraken for its full size, at 4 and 6 daily volatilities (20-day sigma) from the average entry. They move when volatility changes the price by more than 1%. The stop stays between 5% and 12%, and with isolated margin within 80% of the estimated distance to liquidation. Both trigger on the mark price and exit at market, so they work while this host is offline but do **not** guarantee the exit price. They are checked at the start and end of each cycle, including while paused, and restored if missing. Replacements are placed before old exits are cancelled. After an exit executes, the bot waits until the next UTC day, when Dynamic may open again. Closing a bot position by hand still causes journal drift and blocks new orders.

`review --asset BTC` on the same host command is **not a dry run**. Only use after independent validation of Kraken's execution and recovery responses. It refreshes Kraken margin equity and splits it equally between traded assets. Increases require enough free margin for the full incremental order notional plus a buffer, sufficient depth, and compliance with per-asset and gross exposure limits. Free margin is not the sizing base because opening a position consumes it; leveraged buying power and the fixed paper budget do not determine live size. Only a typed confirmation in an interactive terminal can authorize the displayed fill-or-kill limit order **and** its exits. A changed proposal expires. Supervise positions directly in Kraken, including when a gate, outage or pause prevents local review.

Before any mutation an intent is durably reserved per UTC day and asset. Reversals only flatten via reduce-only; the next opening must wait. A timeout, rejection, partial or ambiguous result blocks further activity. `recover` reads recent fills and can mark a pending intent filled only with the recorded exchange ID, exact quantity, symbol, side and matching account positions. It never submits orders. If evidence is missing or conflicting, audit the client ID, exchange history and journal manually. Never discard the database or retry blindly. Stop execution and recovery in production still need end-to-end verification; automated tests mock these calls.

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
