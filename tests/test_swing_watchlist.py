from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import autotick.main as main_module
import autotick.strategy.swing_strategy as swing_module
from autotick.engine.market_session import CalendarSessionManager
from autotick.engine.risk_manager import RiskManager
from autotick.engine.trade_manager import TradeManager
from autotick.models.market import MarketTick
from autotick.models.order import Order, OrderSide
from autotick.models.position import PositionStatus
from autotick.models.signal import SignalType
from autotick.persistence.recovery import RecoveryManager
from autotick.providers.brokers.simulated import (
    SimulatedAccountProvider,
    SimulatedExecutionProvider,
    SimulatedMarketDataProvider,
    SimulatedSession,
)
from autotick.providers.factory import ProviderBundle
from autotick.strategy.swing_strategy import SwingStrategy, load_swing_watchlist


def _csv(tmp_path, filename, rows):
    path = tmp_path / filename
    path.write_text("symbol,trigger_price\n" + rows, encoding="utf-8")
    return path


def test_imports_multiple_files_oldest_first_and_preserves_existing_rows(tmp_path):
    path = tmp_path / "swing_watchlist.csv"
    original = "symbol,trigger_price,note\ninfy-eq,100.00,keep"
    path.write_text(original, encoding="utf-8")
    newest = _csv(tmp_path, "swing_watchlist_import_20260930_180000.csv",
                  "TCS-EQ,999\nHDFC-EQ,300\n")
    oldest = _csv(tmp_path, "swing_watchlist_import_20260929_180000.csv",
                  "INFY-EQ,999\nTCS-EQ,200\ntcs-eq,201\n")
    untouched = _csv(tmp_path, "swing_watchlist_import_notes.csv", "OTHER-EQ,400\n")

    assert load_swing_watchlist(path, import_pending=True) == {
        "INFY-EQ": 100, "TCS-EQ": 200, "HDFC-EQ": 300,
    }
    assert path.read_text(encoding="utf-8").startswith(original + "\n")
    assert not oldest.exists() and not newest.exists()
    assert untouched.exists()
    assert load_swing_watchlist(path) == {"INFY-EQ": 100, "TCS-EQ": 200, "HDFC-EQ": 300}


@pytest.mark.parametrize("rows", ["INFY-EQ,999\ninfy-eq,888\n", ""])
def test_duplicate_only_or_empty_import_is_deleted_without_rewriting_master(tmp_path, rows):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    original = path.read_bytes()
    source = _csv(tmp_path, "swing_watchlist_import_20260930_180000.csv", rows)

    assert load_swing_watchlist(path, import_pending=True) == {"INFY-EQ": 100}
    assert path.read_bytes() == original
    assert not source.exists()


@pytest.mark.parametrize("value", ["bad", "0", "-1", "nan", "inf"])
def test_invalid_import_keeps_entire_source_and_master_unchanged(tmp_path, value):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    original = path.read_bytes()
    source = _csv(tmp_path, "swing_watchlist_import_20260930_180000.csv",
                  f"TCS-EQ,200\nBAD-EQ,{value}\n")

    with pytest.raises(ValueError):
        load_swing_watchlist(path, import_pending=True)
    assert source.exists()
    assert path.read_bytes() == original


def test_invalid_headers_are_retained(tmp_path):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    source = tmp_path / "swing_watchlist_import_20260930_180000.csv"
    source.write_text("symbol,price\nTCS-EQ,200\n", encoding="utf-8")

    with pytest.raises(ValueError, match="requires symbol,trigger_price"):
        load_swing_watchlist(path, import_pending=True)
    assert source.exists()
    assert load_swing_watchlist(path) == {"INFY-EQ": 100}


def test_import_accepts_bom_and_normalizes_headers_and_symbols(tmp_path):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    source = tmp_path / "swing_watchlist_import_20260930_180000.csv"
    source.write_text("symbol , trigger_price\n tcs-eq ,200\n", encoding="utf-8-sig")

    assert load_swing_watchlist(path, import_pending=True) == {"INFY-EQ": 100, "TCS-EQ": 200}
    assert not source.exists()


def test_failed_atomic_save_keeps_source_and_master(tmp_path, monkeypatch):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    original = path.read_bytes()
    source = _csv(tmp_path, "swing_watchlist_import_20260930_180000.csv", "TCS-EQ,200\n")

    def unavailable(*args):
        raise OSError("disk unavailable")

    monkeypatch.setattr(swing_module.os, "replace", unavailable)
    with pytest.raises(OSError, match="disk unavailable"):
        load_swing_watchlist(path, import_pending=True)
    assert source.exists()
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp"))


def test_failed_delete_can_be_reprocessed_without_duplicate_rows(tmp_path, monkeypatch):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    source = _csv(tmp_path, "swing_watchlist_import_20260930_180000.csv", "TCS-EQ,200\n")
    unlink = Path.unlink

    def locked(self, *args, **kwargs):
        if self == source:
            raise PermissionError("import is locked")
        return unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked)
        with pytest.raises(PermissionError, match="import is locked"):
            load_swing_watchlist(path, import_pending=True)
    saved = path.read_bytes()
    assert source.exists()
    assert load_swing_watchlist(path, import_pending=True) == {"INFY-EQ": 100, "TCS-EQ": 200}
    assert path.read_bytes() == saved
    assert not source.exists()


def test_invalid_later_file_keeps_earlier_successful_import(tmp_path):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    first = _csv(tmp_path, "swing_watchlist_import_20260929_180000.csv", "TCS-EQ,200\n")
    second = _csv(tmp_path, "swing_watchlist_import_20260930_180000.csv", "BAD-EQ,bad\n")

    with pytest.raises(ValueError):
        load_swing_watchlist(path, import_pending=True)
    assert not first.exists() and second.exists()
    assert load_swing_watchlist(path) == {"INFY-EQ": 100, "TCS-EQ": 200}


def test_startup_imports_but_daily_reload_and_strategy_setup_do_not(tmp_path, make_config, monkeypatch):
    path = _csv(tmp_path, "swing_watchlist.csv", "")
    source = _csv(tmp_path, "swing_watchlist_import_20260929_180000.csv", "INFY-EQ,100\n")
    config = make_config()
    config.update({
        "strategy": "swing", "strategy_config": {"csv_file": str(path)},
        "engine": {"loop_sleep_s": 1}, "reconnect": {"enabled": False},
        "session": {"schedule_type": "ALWAYS_OPEN", "only_market_hours": False},
    })
    config["persistence"]["enabled"] = False
    session = SimulatedSession()
    calendar = CalendarSessionManager(config["session"])
    providers = ProviderBundle(
        SimulatedMarketDataProvider(session), SimulatedAccountProvider(session, 1000),
        SimulatedExecutionProvider(session), calendar,
    )

    def realtime(providers, config, symbols, trades, *args):
        assert symbols == ["INFY-EQ"]
        assert not source.exists()
        later = _csv(tmp_path, "swing_watchlist_import_20260930_180000.csv", "TCS-EQ,200\n")
        main_module._reload_swing_symbols(providers, config, symbols, trades, calendar.now().date())
        assert symbols == ["INFY-EQ"]
        strategy = SwingStrategy(path)
        strategy.context = SimpleNamespace(symbol="INFY-EQ")
        strategy.on_initial_setup()
        assert strategy.trigger_price == 100
        signal = strategy.on_tick(MarketTick("INFY-EQ", "NSE", 101, 1, calendar.now()))
        assert signal.signal_type == SignalType.BUY
        assert later.exists()
        assert load_swing_watchlist(path) == {"INFY-EQ": 100}
        return calendar.now().date()

    monkeypatch.setattr(main_module, "_run_realtime", realtime)
    main_module._run_providers(providers, config)


@pytest.mark.parametrize("watchlist_state", ["missing", "invalid"])
def test_unavailable_watchlist_recovers_position_and_keeps_stop_loss(
    tmp_path, make_config, monkeypatch, watchlist_state
):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\n")
    config = make_config(mode="paper")
    config.update({
        "strategy": "swing",
        "strategy_config": {"csv_file": str(path)},
        "engine": {"loop_sleep_s": 1},
        "reconnect": {"enabled": False},
        "session": {
            "schedule_type": "ALWAYS_OPEN",
            "timezone": "Asia/Kolkata",
            "only_market_hours": False,
        },
    })
    config["persistence"]["enabled"] = True
    now = datetime(2026, 12, 23, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    seed_session = SimulatedSession()
    seed_market = SimulatedMarketDataProvider(seed_session)
    seed_market.set_tick(MarketTick("INFY-EQ", "NSE", 100, 1, now))
    seed_account = SimulatedAccountProvider(seed_session, config["capital"])
    seed_execution = SimulatedExecutionProvider(seed_session)
    seed_risk = RiskManager(config)
    seed_trades = TradeManager(seed_execution, seed_risk)
    seed_trades.create_order(
        Order("ENTRY-1", "INFY-EQ", "NSE", OrderSide.BUY, 1)
    )
    seed_recovery = RecoveryManager(
        config, seed_trades, seed_risk, seed_account, seed_execution
    )
    assert seed_recovery.save(now.date(), now) is True

    if watchlist_state == "missing":
        path.unlink()
    else:
        path.write_text("symbol,price\nINFY-EQ,100\n", encoding="utf-8")

    session = SimulatedSession()
    market = SimulatedMarketDataProvider(session)
    account = SimulatedAccountProvider(session, config["capital"])
    execution = SimulatedExecutionProvider(session)
    calendar = CalendarSessionManager(config["session"])
    monkeypatch.setattr(calendar, "now", lambda: now)
    providers = ProviderBundle(market, account, execution, calendar)

    def realtime(
        providers, config, symbols, trades, risk, position_type, recovery, *args
    ):
        assert symbols == ["INFY-EQ"]
        assert recovery.recovered is True
        assert risk.kill_switch is True
        position = trades.get_position("INFY-EQ", "NSE")
        assert position is not None and position.status == PositionStatus.OPEN

        providers.market_data.set_tick(
            MarketTick("INFY-EQ", "NSE", 90, 1, now)
        )
        order, reason = trades.monitor_exit("INFY-EQ", "NSE", 90)
        assert reason == "STOP_LOSS"
        assert order is not None
        assert trades.get_position("INFY-EQ", "NSE").status == PositionStatus.CLOSED
        return now.date()

    monkeypatch.setattr(main_module, "_run_realtime", realtime)
    main_module._run_providers(providers, config)


def test_duplicate_master_rows_still_rejected(tmp_path):
    path = _csv(tmp_path, "swing_watchlist.csv", "INFY-EQ,100\ninfy-eq,200\n")
    with pytest.raises(ValueError, match="Duplicate swing symbol"):
        load_swing_watchlist(path)



@pytest.mark.parametrize("when", ["reload", "setup"])
@pytest.mark.parametrize("state", ["missing", "invalid"])
def test_realtime_watchlist_loss_executes_managed_stop_loss(tmp_path, make_config, monkeypatch, when, state):
    from datetime import timedelta
    from autotick.models.order import OrderIntent, OrderStatus
    from autotick.models.position import PositionType

    path = _csv(tmp_path, "swing_watchlist.csv", "TCS-EQ,100\n")
    config = make_config()
    config.update(strategy="swing", strategy_config={"csv_file": str(path)},
                  engine={"loop_sleep_s": 2}, session={"only_market_hours": True})
    clock = [datetime(2026, 12, 23, 15, 29, 58, tzinfo=ZoneInfo("Asia/Kolkata"))]
    session = SimulatedSession()
    market = SimulatedMarketDataProvider(session)
    account = SimulatedAccountProvider(session, config["capital"])
    execution = SimulatedExecutionProvider(session)
    risk = RiskManager(config)
    trades = TradeManager(execution, risk)
    calendar = CalendarSessionManager()
    monkeypatch.setattr(calendar, "now", lambda: clock[0])
    monkeypatch.setattr(main_module, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + timedelta(seconds=seconds)))
    providers = ProviderBundle(market, account, execution, calendar)
    market.set_tick(MarketTick("INFY-EQ", "NSE", 100, 1, clock[0]))
    trades.create_order(Order("managed", "INFY-EQ", "NSE", OrderSide.BUY, 1))
    market.set_tick(MarketTick("INFY-EQ", "NSE", 90, 1, clock[0]))
    market.set_tick(MarketTick("TCS-EQ", "NSE", 110, 1, clock[0]))
    symbols = ["INFY-EQ", "TCS-EQ"]
    market.subscribe(symbols)

    def damage():
        if state == "missing":
            path.unlink()
        else:
            path.write_text("invalid,header\n", encoding="utf-8")
    if when == "reload":
        damage()
    else:
        reload = main_module._reload_swing_symbols
        def reload_then_damage(*args):
            reload(*args)
            damage()
        monkeypatch.setattr(main_module, "_reload_swing_symbols", reload_then_damage)

    main_module._run_realtime(providers, config, symbols, trades, risk, PositionType.POSITIONAL)
    assert risk.kill_switch
    assert trades.get_position("INFY-EQ", "NSE").status == PositionStatus.CLOSED
    assert trades.get_position("TCS-EQ", "NSE") is None
    exits = [o for o in trades.get_orders() if o.intent == OrderIntent.EXIT]
    assert len(exits) == 1 and exits[0].status == OrderStatus.FILLED
