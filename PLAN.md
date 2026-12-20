# AutoTick — Remaining Work

Implemented: Live/Paper/Backtest/Replay, Swing CSV consumption after confirmed
durable BUY fills, order rejection handling, session-level duplicate prevention,
margin/risk sizing checks, and separate production/local-debug API logging.
Offline regression tests cover these paths; real-account behavior is unverified.

## Before Live deployment

- Verify complete order/recovery lifecycle: AB4036 and rejected/uncertain writes,
  persistent restriction/dedup policy, failed exits, repeated partial fills,
  cancellation after partial fill, and restart recovery. Audit modify/cancel.
- Test SQLite/CSV interruption on EC2/Windows and independent position monitoring;
  validate historical candle availability (mixed-interval lookahead); verify both
  sizing caps, market cutoff with missing LTP, derivative expiry and ATR protection.
- Improve risk-block reasons, fill/position heartbeat logs and unknown broker
  record handling; review endpoint rate budgets, quote batching and stale data.
- Rotate the previously exposed broker key; verify Windows ACL (PowerShell/Git Bash)
  and EC2 logs. Offline tests cover immediate partial exits, SQLite connection closure,
  exchange timezone conversion and CSV import interruption.
- Run full pytest and five complete Paper market days: confirm zero real broker
  orders, restart without duplicate entries, reconcile audit/report/state, and
  confirm daily Swing shutdown. Keep evidence; resolve failures before approval.

No Live approval, merge, or deployment is implied. See [QUICK_START.md](QUICK_START.md).
