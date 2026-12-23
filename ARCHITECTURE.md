# AutoTick — Architecture

AutoTick is a modular Python trading application. Strategies generate signals;
the trading core controls risk, orders and positions. Providers isolate the
core from AngelOne and simulated execution.

## Components

| Module (under `autotick/`) | Responsibility |
| --- | --- |
| `main.py`, `config/` | Load/validate YAML; wire components; run trading loops. |
| `engine/` | Market calendar, signal validation, risk, orders, exits and reconnect. |
| `strategy/`, `indicators/` | Swing CSV, GoldPetal ORB and simple strategies; ATR. |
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
   Signals are validated directly; the historical runner advances the clocks directly.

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
- Both configured quantity and maximum position-value caps apply together, including margin-aware sizing. Nonfinite prices/signals/configuration values are rejected; invalid ticks do not stop other symbols.
- Fills use cumulative broker average prices to derive incremental prices and update the managed weighted average. Fixed SL and activation/target levels follow the current weighted entry price; an activated trailing stop cannot loosen. Working entry/exit orders keep Swing subscriptions active, even after a partial position closes.
- Fills update positions; `TradeManager` monitors stop-loss, target/ATR trailing and applicable expiry/intraday exits. Swing removes a CSV row only for a fully filled Live BUY with an active managed position and durable saved state; positions continue to be monitored.
- Swing revalidates the current master CSV before a new entry; missing/invalid CSV blocks new orders without suppressing existing exits.
- ATR activation is separate from the configured fixed target: after activation threshold, missing/invalid ATR falls back to the configured target (zero disables fallback). With valid ATR, trailing takes over and freezes the activation ATR. Historical 15-minute timestamps denote candle closes; Live/Paper candle opens require the full interval to finish.
- SL/TSL are software-polled, normally every configured loop interval plus API/processing time. There is no broker-side stop guarantee, or monitoring while disconnected/stopped/market closed.
- `RecoveryManager` restores orders, positions, trades and risk state from SQLite and reconciles with the execution provider without increasing managed quantities to match aggregate account holdings. `ReconnectManager` recovers broker sessions; persistence failures or unresolved writes block new entries or stop the run.
- `BrokerApiAudit` captures AngelOne calls when enabled and its log sink is operational. Production masks secrets and samples frequent successes; errors are unsampled. Raw credential logging is no longer supported.


