"""Offline F7 quantity audit of a stopped runner's SQLite backup (read-only)."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def quantity_findings(state: dict) -> list[str]:
    """Compare saved quantities with signed cumulative fills, not account totals."""
    net = defaultdict(int)
    saved = {}
    findings = []
    seen = set()
    for order in state["orders"]:
        key = (order["symbol"], order["exchange"], order["position_type"])
        order_id = order["order_id"]
        if order_id in seen:
            findings.append(f"{key}: duplicate order ID")
            continue
        seen.add(order_id)
        quantity = order["quantity"]
        filled = order.get("filled_quantity")
        status = order["status"]
        if status == "FILLED":
            if filled not in (None, quantity):
                findings.append(f"{key}: inconsistent final fill quantity")
            filled = quantity
        elif filled is None and status == "PARTIAL":
            findings.append(f"{key}: missing partial fill quantity")
        filled = 0 if filled is None else filled
        if (type(quantity) is not int or type(filled) is not int
                or not 0 <= filled <= quantity or order["side"] not in ("BUY", "SELL")):
            findings.append(f"{key}: invalid order fill evidence")
            continue
        net[key] += filled if order["side"] == "BUY" else -filled
        if status in ("SUBMITTED", "OPEN", "PARTIAL"):
            findings.append(f"{key}: working order; verify current broker fills")

    for position in state["positions"]:
        key = (position["symbol"], position["exchange"], position["position_type"])
        if key in saved:
            findings.append(f"{key}: duplicate saved position")
        quantity = position["quantity"]
        if type(quantity) is not int:
            findings.append(f"{key}: invalid saved quantity")
            continue
        saved[key] = quantity

    for key in sorted(net.keys() | saved.keys()):
        if net.get(key, 0) != saved.get(key, 0):
            findings.append(f"{key}: saved={saved.get(key, 0)} known net fills={net.get(key, 0)}")
    return findings


def audit_database(path: Path) -> list[str]:
    """Read existing snapshots without invoking or modifying runtime recovery."""
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("SQLite integrity check failed")
        rows = connection.execute(
            "SELECT schema_version, payload FROM state_snapshots ORDER BY profile_key"
        ).fetchall()
    if not rows:
        return ["No saved profiles; no existing-state evidence"]
    findings = []
    for index, (version, payload) in enumerate(rows, 1):
        if version != 1:
            findings.append(f"Profile {index}: unsupported schema version")
            continue
        findings.extend(
            f"Profile {index}: {finding}"
            for finding in quantity_findings(json.loads(payload)["trade_manager"])
        )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="Private consistent SQLite backup")
    args = parser.parse_args()
    try:
        findings = audit_database(args.database)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        print(f"Audit failed: {type(exc).__name__}; do not reuse state")
        return 1
    for finding in findings:
        print(finding)
    if not findings:
        print("Saved quantities match locally recorded net fills.")
    print("Verify all fills against broker order/trade history; matching totals do not prove ownership.")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
