# AutoTick — Architecture

AutoTick is a modular Python trading application. Strategies generate signals;
the trading core controls risk, orders and positions. Providers isolate the
core from AngelOne and simulated execution.

## Components

| Module (under `autotick/`) | Responsibility |
| --- | --- |
| `main.py`, `config/` | Load/validate YAML; wire components; run trading loops. |
| `engine/` | Market calendar, event dispatch, signal validation, risk, orders, exits and reconnect. |
| `strategy/`, `indicators/` | Swing CSV, GoldPetal ORB and simple strategies; ATR and moving averages. |
| `interfaces/`, `models/` | Market data, account and execution contracts; shared signals, orders, positions and trades. |
| `providers/` | ProviderFactory, shared broker sessions, AngelOne adapters, simulation and historical CSV data. |
| `persistence/` | SQLite snapshots, profile-based recovery and order reconciliation. |
| `reports/`, `utils/` | Trade reports, order/recovery audit trail and application logging. |

## Execution flow

1. `main.py` loads config; `ProviderFactory` selects providers for the mode.
2. Connect providers, recover saved Live/Paper state and subscribe to symbols.
3. Reconcile pending orders; read market data and monitor existing positions.
4. `Strategy` generates a signal; `SignalValidator` and `RiskManager` check it and size the order.
5. `TradeManager` submits via the execution provider, tracks fills and manages exits.
6. Save state, record audit/reports and repeat until session close or shutdown.
   `TradingEngine` dispatches signals; the historical runner advances the clocks directly.

## Provider selection

| Mode | Market data | Account / execution | Timing |
| --- | --- | --- | --- |
| Live | AngelOne | AngelOne | Real time |
| Paper | AngelOne | Simulated | Real time |
| Backtest | Historical | Simulated | Fast |
| Replay | Historical | Simulated | Replay speed |

## Order lifecycle and recovery

- New orders: NEW → VALIDATED → SUBMITTED → OPEN/PARTIAL → FILLED (an immediate fill may skip OPEN/PARTIAL).
- Rejections, cancellations and expiry are terminal; an immediate broker rejection goes directly from VALIDATED to REJECTED. AB4036 is logged as a cautionary-listing rejection. Broker writes are not automatically retried; failed entries are blocked for the current session.
- Fills update positions; `TradeManager` monitors stop-loss, target/ATR trailing and applicable expiry/intraday exits. Swing removes a CSV row only for a fully filled Live BUY with an active managed position and durable saved state; positions continue to be monitored.
- `RecoveryManager` restores orders, positions, trades and risk state from SQLite and reconciles with the execution provider. `ReconnectManager` recovers broker sessions; persistence failures or unresolved writes block new entries or stop the run.
- `BrokerApiAudit` captures AngelOne calls. Production masks secrets and samples frequent successes; errors are unsampled. Local debug captures available raw HTTP details in separate private logs, and is not allowed in Live.

## Related documents

[QUICK_START.md](QUICK_START.md) — configuration and operation.
[PLAN.md](PLAN.md) — remaining work and Live validation gate.
