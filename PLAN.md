# AutoTick — Remaining Work

Implemented: Live/Paper/Backtest/Replay, Swing CSV consumption after confirmed
durable BUY fills, order rejection handling, session-level duplicate prevention,
margin/risk sizing checks, and sanitized production API logging.
Offline regression tests cover these paths; real-account behavior is unverified.

## December follow-up (F1–F7)

- F1–F6: regression coverage for stale Swing triggers, working-order subscriptions,
  combined sizing caps, weighted partial fills and SL/target/ATR activation,
  close-stamped historical ATR, and invalid numeric data isolation.
- F7: the read-only state audit checks local quantities against known cumulative
  net fills. Before reusing an existing state database, verify each saved
  position and working order against actual broker order/trade history.
  Matching local totals alone do not prove ownership; no automatic repair.
  Actual existing EC2 state remains unverified.

## Before Live deployment

- Verify complete order/recovery lifecycle: AB4036 and rejected/uncertain writes,
  persistent restriction/dedup policy, failed exits, repeated partial fills,
  cancellation after partial fill, and restart recovery. Audit modify/cancel.
- Test SQLite/CSV interruption on EC2/Windows and independent position monitoring;
  verify historical CSV candle-close timestamp accuracy; verify both
  sizing caps, market cutoff with missing LTP, derivative expiry and ATR protection.
- Improve risk-block reasons, fill/position heartbeat logs and unknown broker
  record handling; review endpoint rate budgets, quote batching and stale data.
- Rotate the previously exposed broker key; verify Windows ACL (PowerShell/Git Bash)
  and EC2 logs. Offline tests cover immediate partial exits, SQLite connection closure,
  exchange timezone conversion and CSV import interruption.
- The persisted state loaders remain unchanged (B2 deferred until the user reviews
  five successful Paper-day logs and explicitly approves B2).
- Run full pytest and five complete Paper market days: confirm zero real broker
  orders, restart without duplicate entries, reconcile audit/report/state, and
  confirm daily Swing shutdown. Keep evidence; resolve failures before approval.

No Live approval, merge, or deployment is implied. See [QUICK_START.md](QUICK_START.md).

