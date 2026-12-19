# December 2026 maintenance backlog

Branch: `fix/december-order-safety`. Review before merge; not approved for Live deployment.

## Evidence

- 27 Nov, 30 Nov and 1 Dec: ACE-EQ order rejection followed by invalid REJECTED -> SUBMITTED transition and runner shutdown. Dec 1 SDK response AB4036 indicates exchange cautionary listing.
- 2–3 Dec: CAMPUS-EQ, UTTAMSUGAR-EQ and CORDELIA-EQ entries; subsequent recoveries reported three positions. Actual account state must be verified by runtime recovery, not assumed from these historical logs.
- 10–11 Dec: repeated AONESTEELS-EQ signals without order placement; likely zero affordable quantity, exact risk reason was not logged. Two recovered read timeouts reported on Dec 10. Both sessions completed; purchased stocks remained in CSV.
- Broker records and deployed SQLite are not prerequisites for code changes. Never delete actual persisted state.

## TODO status

Implementation status reflects branch review and prior maintenance report; no passing test run is implied.

| ID | Work | State / next action |
|---|---|---|
| 01 | REJECTED -> SUBMITTED crash | Placement path fixed; regression verification pending |
| 02 | Broker order mutation | Placement copy fixed; audit modify/cancel and all adapters |
| 03 | OPEN -> REJECTED | Transition added; test reconciliation and partial exits |
| 04 | AB4036 | Rejection classified; verify restriction block policy |
| 05 | Duplicate rejected orders | Session-level suppression; persist safe restriction/review policy |
| 06 | Uncertain writes | Handling added; verify restart and no duplicate writes |
| 07 | Risk and margin caps | Partial; verify fixed quantity and margin sizing together |
| 08 | Failed exits | Partial; restore remaining open position, critical alert, dedup and tests |
| 09 | Automatic CSV removal | Implemented for durable, confirmed Live BUY fills with active managed positions; tests added, execution pending |
| 10 | Independent position monitoring | Existing recovery and subscription union retained; regression coverage added, execution pending |
| 11 | Repeated trigger warnings | Five-minute throttle implemented; verify per symbol |
| 12 | Risk block logging | Partial; include reason, available/required funds and quantity with throttling |
| 13 | Broker error logging | Separate API log implemented; all failures recorded, production sampling, local raw debug; offline regression coverage |
| 14 | Reconciled fill logging | Pending: log actual quantity, execution price, status and order ID |
| 15 | Endpoint rate limits | Pending: per-endpoint budgets, bounded read backoff and timeout tests |
| 16 | Batch quotes | Pending: validate broker-supported batch LTP, fallback and stale quote handling |
| 17 | Credential redaction | Production API/app log masking and SDK duplicate suppression implemented; rotate previously exposed key manually; raw debug specifically approved and local-only |
| 18 | Position heartbeat | Pending: pending entries vs active positions, entry/SL/TSL/P&L |
| 19 | ATR protection | Review pending; initial trailing stop may be below entry; do not silently change parameters |

## Broker API diagnostic logging

See [BROKER_API_LOGGING.md](BROKER_API_LOGGING.md) for rules, local-only raw credential capture, and configuration. No real broker calls or EC2 deployment for testing.

## Watchlist lifecycle

- Live mode only, with successful SQLite persistence. Paper, Backtest and Replay must not consume the Live CSV.
- A fully FILLED managed BUY entry with positive filled quantity and an active long position is eligible; NEW, SUBMITTED, OPEN, PARTIAL, REJECTED, CANCELLED and EXPIRED remain.
- Save state before atomic same-directory CSV replacement. Preserve other rows and columns, including the header when empty.
- Startup after reconciliation, normal loop before exits, after entry processing, and reconnect perform idempotent cleanup. Existing active managed filled entries are eligible on restart.
- A failed save leaves CSV unchanged. A failed CSV write leaves original intact and blocks new entries while continuing position monitoring. Review before restarting.
- Managed positions remain subscribed independently of pending rows; closing positions removes runtime subscriptions.
- Closed historical entries alone never delete a newly added row. If external closure occurs between state save and CSV cleanup, retain the row for manual review rather than deleting based on old history.
- Use one runner per watchlist; use timestamped import files, not concurrent edits to the master. Atomic replacement does not provide a cross-process lock.
- No live CSV or SQLite data changed by this development commit.

## Verification gate

Run `python -m pytest -q`, including `tests/test_swing_watchlist_consumption.py`. Verify state save before CSV replacement, partial/rejected retention, restart cleanup, independent subscriptions, non-Live isolation, disk failure and empty header. Add end-to-end tests for actual runner lifecycle and restart after interruption. Complete remaining items and five-day Paper soak before approval. No automatic merge, live order, or EC2 deployment.

### CI notes

The pre-consumption branch had 122 passing and two failing tests (margin-aware sizing expectation and incomplete heartbeat mock). The initial consumption commit ran 140 tests: 133 passed, seven failed, including five integration compatibility regressions. Follow-up restores compatibility with the persistence test double and minimal runner configs, corrects the risk-cap test to assert both independent caps, and gives the no-position heartbeat mock an explicit no-exit result. Verify the follow-up commit's CI before merging.
