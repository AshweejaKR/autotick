"""Regression coverage for the December maintenance findings."""
from dataclasses import replace
from datetime import datetime, timezone
from contextlib import closing
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from autotick.engine.market_session import CalendarSessionManager
from autotick.engine.risk_manager import RiskManager
from autotick.engine.trade_manager import TradeManager
from autotick.models.market import MarketTick
from autotick.models.order import OrderStatus
from autotick.models.position import Position, PositionStatus
from autotick.persistence.sqlite_store import SQLiteStateStore, PersistenceError
from autotick.providers.brokers.angelone import api_audit
from autotick.strategy.context import StrategyContext
from autotick.strategy.mcx_goldpetal_orb import MCXGoldPetalORBStrategy
from autotick.strategy import swing_strategy


@pytest.mark.parametrize("quantity,exit_price", [(5, 97), (-5, 103)])
@pytest.mark.parametrize("final_status", [OrderStatus.FILLED, OrderStatus.CANCELLED])
def test_immediate_partial_exit_keeps_position(make_config, quantity, exit_price, final_status):
    execution = SimpleNamespace(place_order=lambda order: replace(
        order, status=OrderStatus.PARTIAL, filled_quantity=2))
    risk = RiskManager(make_config())
    manager = TradeManager(execution, risk)
    position = manager.open_position(Position("TEST-EQ", "NSE", quantity, 100))
    order = manager._submit_exit(position, exit_price)
    current = manager.get_position("TEST-EQ", "NSE")
    direction = 1 if quantity > 0 else -1
    assert (current.quantity, current.realized_pnl, current.status) == (
        3 * direction, -6, PositionStatus.EXIT_PENDING)
    assert risk.daily_pnl == -6

    # Cumulative fills must not be applied twice.
    manager.update_order_state(order, OrderStatus.PARTIAL)
    assert manager.get_position("TEST-EQ", "NSE").quantity == 3 * direction
    order = manager.update_order_state(replace(order, filled_quantity=3), OrderStatus.PARTIAL)
    assert manager.get_position("TEST-EQ", "NSE").quantity == 2 * direction
    filled = 5 if final_status == OrderStatus.FILLED else 4
    manager.update_order_state(replace(order, filled_quantity=filled), final_status)
    current = manager.get_position("TEST-EQ", "NSE")
    assert (current.quantity, current.realized_pnl, current.status) == (
        (5 - filled) * direction, -3 * filled,
        PositionStatus.CLOSED if filled == 5 else PositionStatus.OPEN)
    assert risk.daily_pnl == -3 * filled


def test_sqlite_closes_connections_and_preserves_transactions(tmp_path, monkeypatch):
    store = SQLiteStateStore(tmp_path / "state.db")
    connections = []
    connect = store._connect

    def capture():
        connection = connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(store, "_connect", capture)
    assert store.save("a", {"x": 1})
    assert store.load("a") == {"x": 1}
    store.clear("a")
    assert store.load("a") is None
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")

    assert store.save("a", {"x": 1})
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON state_snapshots "
                           "BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    with pytest.raises(PersistenceError):
        store.save("a", {"x": 2})
    assert store.load("a") == {"x": 1}
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


def test_exchange_calendar_uses_local_time():
    calendar = CalendarSessionManager({"square_off_time": "15:15"})
    calendar.configure_mode("backtest")
    utc = datetime(2026, 12, 18, 4, tzinfo=timezone.utc)
    ist = utc.astimezone(ZoneInfo("Asia/Kolkata"))
    assert calendar.is_market_open(utc) == calendar.is_market_open(ist) == True
    assert calendar.current_session(utc) == "open"
    calendar.update_time(utc)
    assert calendar.now().hour == 9
    assert calendar.should_square_off(datetime(2026, 12, 18, 9, 50, tzinfo=timezone.utc))
    # This UTC Sunday is already Monday at the exchange.
    boundary = datetime(2026, 12, 20, 20, tzinfo=timezone.utc)
    assert calendar.is_trading_day(boundary)
    assert calendar.daily_market_end(boundary).date().isoformat() == "2026-12-21"
    assert calendar.next_open(boundary).hour == 9
    assert calendar.is_market_open(datetime(2026, 12, 18, 9, 30))


def test_mcx_missing_timestamp_is_controlled_setup_error():
    market = SimpleNamespace(get_bars=lambda *args: pytest.fail("missing timestamp must stop setup"))
    strategy = MCXGoldPetalORBStrategy()
    strategy.initialize(StrategyContext(
        market, "GOLDPETAL", MarketTick("GOLDPETAL", "MCX", 100, 1, None)))
    with pytest.raises(RuntimeError, match="Current market tick"):
        strategy.on_initial_setup()


def test_import_fsync_failure_keeps_source_and_master(tmp_path, monkeypatch):
    master = tmp_path / "swing_watchlist.csv"
    source = tmp_path / "swing_watchlist_import_20261218_180000.csv"
    master.write_text("symbol,trigger_price,note\nA-EQ,100,keep\n")
    source.write_text("symbol,trigger_price\nB-EQ,200\n")
    before = master.read_bytes()
    def fail(_fd):
        raise OSError("sync failed")
    monkeypatch.setattr(swing_strategy.os, "fsync", fail)
    with pytest.raises(OSError, match="sync failed"):
        swing_strategy.load_swing_watchlist(master, import_pending=True)
    assert master.read_bytes() == before
    assert source.exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_import_preserves_mode_and_columns(tmp_path):
    master = tmp_path / "swing_watchlist.csv"
    source = tmp_path / "swing_watchlist_import_20261218_180000.csv"
    master.write_text("symbol,trigger_price,note\nA-EQ,100,keep\n")
    source.write_text("symbol,trigger_price\nB-EQ,200\n")
    master.chmod(0o640)
    before_mode = master.stat().st_mode & 0o777
    assert swing_strategy.load_swing_watchlist(master, import_pending=True) == {
        "A-EQ": 100, "B-EQ": 200}
    assert master.stat().st_mode & 0o777 == before_mode
    assert master.read_text().splitlines() == [
        "symbol,trigger_price,note", "A-EQ,100,keep", "B-EQ,200.0,"]
    assert not source.exists()


def test_windows_acl_uses_system_binaries_not_path(tmp_path, monkeypatch):
    # Do not change os.name (would affect pathlib). Test native command construction directly.
    root = tmp_path / "Windows"
    monkeypatch.setenv("SystemRoot", str(root))
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout='"domain\\user","S-1-5-21-123"')
    monkeypatch.setattr(api_audit.subprocess, "run", run)
    path = tmp_path / "private.log"
    api_audit._restrict_windows(path)
    assert calls[0] == [str(root / "System32" / "whoami.exe"), "/user", "/fo", "csv", "/nh"]
    assert calls[1] == [str(root / "System32" / "icacls.exe"), str(path),
                        "/inheritance:r", "/grant:r", "*S-1-5-21-123:(F)"]


def test_import_detects_concurrent_master_change(tmp_path, monkeypatch):
    master = tmp_path / "swing_watchlist.csv"
    source = tmp_path / "swing_watchlist_import_20261218_180000.csv"
    master.write_text("symbol,trigger_price\nA-EQ,100\n")
    source.write_text("symbol,trigger_price\nB-EQ,200\n")
    fsync = swing_strategy.os.fsync

    def concurrent_edit(fd):
        fsync(fd)
        master.write_text("symbol,trigger_price\nC-EQ,3000\n")

    monkeypatch.setattr(swing_strategy.os, "fsync", concurrent_edit)
    with pytest.raises(OSError, match="changed during import"):
        swing_strategy.load_swing_watchlist(master, import_pending=True)
    assert source.exists()
    assert master.read_text() == "symbol,trigger_price\nC-EQ,3000\n"


def test_import_directory_sync_failure_is_retryable(tmp_path, monkeypatch):
    master = tmp_path / "swing_watchlist.csv"
    source = tmp_path / "swing_watchlist_import_20261218_180000.csv"
    master.write_text("symbol,trigger_price\nA-EQ,100\n")
    source.write_text("symbol,trigger_price\nB-EQ,200\n")
    def fail(_path):
        raise OSError("directory sync failed")
    with monkeypatch.context() as patch:
        patch.setattr(swing_strategy, "_sync_directory", fail)
        with pytest.raises(OSError, match="directory sync failed"):
            swing_strategy.load_swing_watchlist(master, import_pending=True)
        assert source.exists()
        # Already-added row must not allow deleting source before sync succeeds.
        with pytest.raises(OSError, match="directory sync failed"):
            swing_strategy.load_swing_watchlist(master, import_pending=True)
        assert source.exists()
    assert swing_strategy.load_swing_watchlist(master, import_pending=True) == {
        "A-EQ": 100, "B-EQ": 200}
    assert not source.exists()


def test_historical_csv_offsets_normalized_to_exchange(tmp_path):
    from autotick.providers.historical import HistoricalProvider
    data = tmp_path / "history.csv"
    data.write_text("symbol,exchange,interval,timestamp,open,high,low,close,volume\n"
                    "TEST-EQ,NSE,1m,2026-12-18T04:00:00+00:00,100,100,100,100,1\n"
                    "TEST-EQ,NSE,1m,2026-12-18T09:31:00,101,101,101,101,1\n")
    provider = HistoricalProvider.from_csv(str(data), timezone="Asia/Kolkata")
    assert [value.strftime("%H:%M") for value in provider.timestamps()] == ["09:30", "09:31"]
    provider.update_time(datetime(2026, 12, 18, 9, 31))
    assert provider.get_tick("TEST-EQ").ltp == 101
    assert len(provider.get_bars("TEST-EQ", "1m", datetime(2026, 12, 18, 9, 30))) == 2


@pytest.mark.parametrize("mode", ["production", "local_debug"])
def test_acl_failure_diagnostics_do_not_leak_secrets(tmp_path, monkeypatch, caplog, mode):
    from autotick.config.broker_api import BrokerApiSettings
    monkeypatch.setenv("AUTOTICK_ENV", "test")
    def fail(_path):
        raise OSError("SECRET_DO_NOT_LOG")
    monkeypatch.setattr(api_audit, "_restrict", fail)
    settings = BrokerApiSettings(directory=tmp_path, mode=mode)
    if mode == "local_debug":
        with pytest.raises(RuntimeError, match="OSError") as exc:
            api_audit.BrokerApiAudit(settings, trading_mode="paper")
        assert "SECRET_DO_NOT_LOG" not in str(exc.value)
    else:
        audit = api_audit.BrokerApiAudit(settings, trading_mode="paper")
        assert audit.handler is None
        assert "OSError" in caplog.text
    assert "SECRET_DO_NOT_LOG" not in caplog.text


def test_mixed_intervals_do_not_use_future_close(tmp_path):
    from autotick.providers.historical import HistoricalProvider

    data = tmp_path / "history.csv"
    data.write_text("symbol,exchange,interval,timestamp,open,high,low,close,volume\n"
                    "TEST-EQ,NSE,1d,2026-12-17T15:30:00+05:30,90,100,90,95,100\n"
                    "TEST-EQ,NSE,1d,2026-12-18T15:30:00+05:30,95,125,95,125,100\n"
                    "TEST-EQ,NSE,1m,2026-12-18T09:30:00+05:30,99,100,99,100,1\n")
    provider = HistoricalProvider.from_csv(str(data))
    provider.update_time(datetime(2026, 12, 18, 9, 30))
    assert provider.get_tick("TEST-EQ").ltp == 100
    assert [bar.close for bar in provider.get_bars("TEST-EQ", "1d")] == [95]
    provider.update_time(datetime(2026, 12, 18, 15, 30))
    assert provider.get_tick("TEST-EQ").ltp == 125
    assert [bar.close for bar in provider.get_bars("TEST-EQ", "1d")] == [95, 125]
