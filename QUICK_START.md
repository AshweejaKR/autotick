# AutoTick — Quick User Guide

Run commands from the repository root. Python 3.10+ required (CI uses 3.12).
**Before first start set `mode: paper`**; the shipped default is Live and can
submit real orders. The maintenance branch is for validation, not yet approved
for Live deployment.

## 1. Windows / local setup (PowerShell)

```powershell
git clone -b fix/december-order-safety https://github.com/AshweejaKR/autotick.git
cd autotick
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test,watchlist]"
.\.venv\Scripts\python.exe -m pytest -q
```

Use an installed Python version >= 3.10 if 3.12 is unavailable. For an existing
checkout, review `git status` and update the feature branch with `git pull --ff-only`.
GitHub authentication may be required for a private repo.

## 2. Configure (same on Windows and EC2)

Edit `autotick/config/default.yaml`. Relative paths are **relative to that YAML
file's directory**, not the shell's working directory.

| Setting | Purpose |
| --- | --- |
| `mode` | paper, live, backtest, replay |
| `broker`, `strategy`, `market.exchange` | angelone, swing, NSE (default); strategies: swing, mcx_goldpetal_orb, simple |
| `strategy_config.csv_file` | swing_watchlist.csv; Swing symbols come from CSV |
| `capital`, `trade.max_position_value` and/or `trade.quantity` | Both sizing caps apply when configured, even with broker margin |
| `trade.position_type` | POSITIONAL (NSE DELIVERY) or INTRADAY |
| `risk.max_loss`, `max_trades_per_day` | Daily risk/trade limits |
| `risk.risk_per_trade_pct`, `stoploss_pct`, `target_pct` | Risk sizing and exit settings |
| `risk.trailing_activation_pct`, `trailing_atr_*` | ATR trailing protection |
| `simulated.margin_pct` | Paper/backtest margin model |
| `session.market_start`, `market_end`, `closed_dates` | IST trading schedule and holidays |
| `persistence`, `reports`, `logging`, `reconnect` | State, output and recovery; keep enabled for Live |

For derivatives, configure exact contracts and quoted YYYY-MM-DD expiry dates
under `trade.expiry_exit.contracts`, set `trade.expiry_exit.enabled`,
`trading_days_before` and `time` inside market hours, and configure holidays;
broker expiry has priority. Missing expiry can block entries.
For INTRADAY set `session.square_off_time`. Keep one exchange per run.

Create ignored `autotick/config/angelone_keys.env` with your own values:

```dotenv
API_KEY=YOUR_API_KEY
CLIENT_ID=YOUR_CLIENT_ID
PASSWORD=YOUR_PASSWORD
TOTP_SECRET=YOUR_TOTP_SECRET
```

TOTP_SECRET is the secret, not the changing OTP. Never commit/share this file.
Backtest/Replay need no broker credentials: enable `backtest.csv.enabled`,
set `backtest.csv.data_file`, and supply CSV columns
`symbol,exchange,interval,timestamp,open,high,low,close,volume` (ISO timestamp).
Naive timestamps are exchange-local; offset timestamps are converted to
`session.timezone`. Use candle closing timestamps (when OHLCV is available),
not opening/midnight labels for unfinished bars. Validate input data before
Backtest/Replay. Use `session.replay_speed` for Replay and separate test paths.

## 3. Swing watchlist

Create the ignored runtime CSV **only if absent** (PowerShell):

```powershell
if (-not (Test-Path autotick/config/swing_watchlist.csv)) { Copy-Item autotick/config/swing_watchlist.example.csv autotick/config/swing_watchlist.csv }
```

Columns: `symbol,trigger_price`. Add exact NSE symbols (e.g. `INFY-EQ`) and
positive trigger prices after review. Swing signals when LTP exceeds trigger.
The empty header-only template cannot trigger entries.

- Place `swing_watchlist_import_YYYYMMDD_HHMMSS.csv` files beside the master
  before startup. Imports add missing symbols, preserve existing triggers and
  delete only successfully processed files. Invalid imports disable new Swing entries.
- Live removes a managed BUY only after fully filled, state durably saved and
  an active position exists; rejected/partial/pending rows stay. Active trades
  remain monitored independently. Paper/Backtest/Replay do not consume Live rows.
- If the master CSV is missing or invalid at startup, market-open reload, entry setup or pre-order validation of a cached trigger, Swing entries are disabled
  for that run, but saved/reconciled positions stay subscribed and protected by
  exit monitoring. Restore the CSV and restart; review any persisted risk kill switch before allowing entries.
- A removed symbol or a raised trigger blocks an entry based on stale data. Working orders keep their subscriptions after partial exits until resolved.
- Use one runner per master CSV. Do not edit it while running; imports wait for
  restart. If a write fails or a position closed externally, review retained rows.
- Windows watchlist builder: run
  `.\.venv\Scripts\python.exe -m autotick.swing_watchlist_tool` (or the BAT with
  venv active). Select keys, validate symbols/prices, create/review import;
  optional SCP uploads the CSV only to the EC2 master folder. No credentials sent.

## 4. Run and stop

```powershell
.\.venv\Scripts\python.exe -m autotick.main
# Custom configuration:
.\.venv\Scripts\python.exe -m autotick.main --config path/to/config.yaml
```

Paper uses real market data but simulated orders. Stop with Ctrl+C; do not
force-kill or delete saved state. Swing Live/Paper ends at configured market
close (default 15:30 IST), keeps positional holdings open and saves state.
Start next market day within the configured pre-open window (default 30 minutes)
or during market hours. Closing the app does not close broker positions.

The separate `python -m autotick.swing_verification_main`
entry point uses `swing_verification.yaml` (shipped Live; review before use).

## 5. AWS EC2 (Amazon Linux)

From Windows, connect using your own key and Elastic/public IP:

```powershell
ssh -i "C:\path\key.pem" ec2-user@YOUR_EC2_IP
```

On EC2, check OS and Python. For Amazon Linux 2023, install if needed;
use a supported installed Python >= 3.10 instead of replacing system Python.
[AWS Python notes](https://docs.aws.amazon.com/linux/al2023/ug/python.html).

```bash
cat /etc/os-release
sudo dnf install -y git python3.12 python3.12-pip tmux  # AL2023 only, if missing
python3.12 --version
git clone -b fix/december-order-safety https://github.com/AshweejaKR/autotick.git
cd autotick
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
python -m pytest -q
test -e autotick/config/swing_watchlist.csv || cp autotick/config/swing_watchlist.example.csv autotick/config/swing_watchlist.csv
umask 077
vi autotick/config/angelone_keys.env
chmod 600 autotick/config/angelone_keys.env
vi autotick/config/default.yaml
```

Keep `mode: paper` for validation, `logging.broker_api.mode: production`.
Confirm no other runner/cron service is active. Run in a persistent terminal:

```bash
pgrep -af 'autotick.main|autotick.swing_verification_main'
tmux new -s autotick
# Inside tmux, from repo root:
source .venv/bin/activate
python -m autotick.main
```

Detach: Ctrl+B then D. Reattach: `tmux attach -t autotick`. Stop with Ctrl+C
inside tmux; allow normal shutdown. For default log paths use
`ls -lt autotick/config/logs/` and `tail -f "autotick/config/logs/your-log-file.log"`
(replace filename). Default state/reports are beside the config under `state/`
and `reports/`. Custom paths may differ.

**Update existing EC2 checkout:** stop runner, back up config, watchlist and
SQLite state privately (including any journal/WAL files; use the configured
paths), check `git status`, then `git pull --ff-only` on the intended branch.
Check changes and restore watchlist if removed; never overwrite live data.
Reinstall with `python -m pip install -e ".[test]"`, run pytest, then restart
in Paper. Do not force-reset a dirty checkout. Avoid duplicate runners.

### Existing state audit (F7) — before reuse

Stop the runner and use a private, consistent SQLite backup (including uncheckpointed
WAL data). Run the following against the backup, not the operating database:

```bash
python -m autotick.state_audit /path/to/state-backup.db
```

The audit reads snapshots without changing them, compares signed cumulative
order fills to saved managed quantities and flags working orders or mismatches.
An exit code of 1 requires investigation; 0 only means no local quantity
mismatch was detected. Cross-check independently with actual broker order/trade
history and manual trades before any restart with existing state. Do not
automatically repair, delete, or blindly reuse the database. B2 remains deferred
until five successful Paper-day logs and explicit approval.

### Exit protection

Fixed SL and target/activation levels use the managed weighted entry price.
Once trailing activates, its ATR is frozen and its stop never loosens.
If ATR is unavailable at the activation threshold, the actual configured
target is the fallback; target_pct = 0 leaves fixed SL active. Historical
15-minute timestamps are candle closes, not candle opens. Stops are polled
by software; delayed quotes, outages and market closures can prevent timely
exits, and the trigger price is not a guaranteed fill price.

## 6. Broker API logs (same default.yaml)

- **With broker API audit enabled and the log sink operational, errors/exceptions/rejections are unsampled.**
  Logs include input, available broker response, code, HTTP status, latency and
  exception. When no response arrives it is marked unavailable; unsafe unstructured bodies
  are omitted in production.
- Production: mask secrets; every order write, position, holdings, balance, margin,
  charges, authentication and instrument-master call. Successful LTP every 50
  attempts; orderBook/tradeBook every 60s, candles/search every 300s, profile every
  900s, other endpoints every 300s (first eligible success then interval).
  Auth/master output is summarized. Tune with `logging.broker_api` settings.
- Logs rotate at 20 MiB with five backups by default. Only sanitized production logging is supported. Remove legacy `debug_retention_days` and `debug_max_body_bytes` settings, use `mode: production` under `logging.broker_api`, and clear any old `AUTOTICK_BROKER_API_MODE=local_debug` override. Secure or remove old private raw logs separately; the application no longer creates them.

**Migration:** WEEKLY schedules and the manual provider test script were removed. Use DAILY or ALWAYS_OPEN. Reconciliation never expands the saved managed quantity to the account total; verify previously saved quantities against known AutoTick order fills before restarting, especially if you traded the same instrument manually. The broker reports aggregate positions, not ownership by runner.

Before Live approval, complete [PLAN.md](PLAN.md)'s five-day Paper soak and
remaining safety checks. No automatic order-write retry; investigate uncertain
broker outcomes before restart. Do not deploy the feature branch directly to Live.

