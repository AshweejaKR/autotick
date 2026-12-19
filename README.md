# AutoTick

Python 3.10+ algorithmic trading framework for AngelOne (SmartAPI), NSE/MCX,
with CSV Swing and GoldPetal ORB strategies.

| Mode | Market data | Execution |
| --- | --- | --- |
| Live | Broker | Real orders |
| Paper | Broker | Simulated |
| Backtest | Historical CSV | Simulated |
| Replay | Historical CSV | Simulated with replay timing |

Features: risk sizing, stop-loss/target/ATR trailing, SQLite recovery, order
reconciliation, automatic Swing watchlist cleanup, reports and broker API logs.

**Start here:** [QUICK_START.md](QUICK_START.md) — Windows/EC2 commands,
configuration, watchlists, logging and safe operation.

**Architecture:** [ARCHITECTURE.md](ARCHITECTURE.md) — components, providers and order flow.

**Status:** [PLAN.md](PLAN.md) — remaining work and validation gate. The packaged
configuration is Live; change it to Paper for initial testing. This maintenance
branch has offline regression coverage but is not approved for Live deployment.

## Layout

- `autotick/config/`: YAML settings and watchlist template.
- `autotick/strategy/`, `engine/`, `providers/`: signals, risk/order handling and broker adapters.
- `autotick/persistence/`, `reports/`: recovery and output.
- `tests/`: offline pytest suite; GitHub Actions runs it on push and pull request.

Never commit credentials, runtime watchlists, SQLite state or private logs.
