# -*- coding: utf-8 -*-
"""
Created on Sat Sep 12 19:28:09 2026

@author: ashwe
"""

from __future__ import annotations

import csv
from datetime import date, datetime, timezone

from autotick.engine.risk_manager import RiskManager
from autotick.engine.trade_manager import TradeManager
from autotick.models.market import MarketTick
from autotick.models.order import Order, OrderSide
from autotick.persistence.recovery import RecoveryManager
from autotick.providers.brokers.simulated import (
    SimulatedAccountProvider,
    SimulatedExecutionProvider,
    SimulatedMarketDataProvider,
    SimulatedSession,
)
from autotick.reports.audit import AuditTrail


def test_audit_timestamp_uses_ist_log_format() -> None:
    timestamp = datetime(2026, 9, 24, 12, 30, 1, tzinfo=timezone.utc)

    assert AuditTrail._timestamp(timestamp) == "2026-09-24 18:00:01"


def test_audit_records_order_states_and_recovery(tmp_path, make_config) -> None:
    config = make_config(reports=True)
    now = datetime(2026, 9, 13, 9, 15, tzinfo=timezone.utc)
    session = SimulatedSession()
    market = SimulatedMarketDataProvider(session)
    market.set_tick(MarketTick("INFY-EQ", "NSE", 100, 10, now))
    account = SimulatedAccountProvider(session, config["capital"])
    execution = SimulatedExecutionProvider(session)
    risk = RiskManager(config)
    trades = TradeManager(execution, risk)
    recovery = RecoveryManager(config, trades, risk, account, execution)

    trades.create_order(Order("ENTRY-1", "INFY-EQ", "NSE", OrderSide.BUY, 5))
    recovery.recover(date(2026, 9, 13))

    path = tmp_path / "reports" / "simulated_tester_test_paper_audit.csv"
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["status"] for row in rows[:3]] == ["VALIDATED", "SUBMITTED", "FILLED"]
    assert rows[-1]["event"] == "RECOVERY"
    assert rows[-1]["details"] == "recovered=False;changed_orders=0;unresolved_orders=0"


def test_audit_csv_exact_columns_and_values(make_config, monkeypatch):
    from autotick.models.order import OrderStatus

    config = make_config(reports=True)
    audit = AuditTrail(config, SimulatedExecutionProvider(SimulatedSession()))
    monkeypatch.setattr(audit, "_timestamp", lambda: "2026-12-18 09:30:00")
    order = Order("TEST-1", "INFY-EQ", "NSE", OrderSide.BUY, 5, price=100,
                  status=OrderStatus.FILLED)
    audit.record_order(order)
    audit.record_recovery(True, 2, 1)
    audit.record_expiry_exit(order, date(2026, 12, 18),
                             datetime(2026, 12, 18, 15, 30))
    expected = [
        "timestamp,event,order_id,symbol,exchange,side,quantity,status,price,intent,details",
        "2026-12-18 09:30:00,ORDER_STATE,TEST-1,INFY-EQ,NSE,BUY,5,FILLED,100,ENTRY,",
        "2026-12-18 09:30:00,RECOVERY,,,,,,,,,recovered=True;changed_orders=2;unresolved_orders=1",
        "2026-12-18 09:30:00,EXPIRY_EXIT,TEST-1,INFY-EQ,NSE,BUY,5,FILLED,100,ENTRY,expiry=2026-12-18;cutoff=2026-12-18T15:30:00",
    ]
    assert audit.path.read_bytes() == ("\r\n".join(expected) + "\r\n").encode("utf-8")
