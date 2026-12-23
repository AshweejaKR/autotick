"""Regression tests for F1–F7, using no real broker."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autotick import main
from autotick.engine.risk_manager import RiskManager
from autotick.engine.signal_validator import SignalValidator, SignalValidationError
from autotick.engine.trade_manager import TradeManager
from autotick.models.market import MarketBar, MarketTick
from autotick.models.order import Order, OrderSide, OrderStatus
from autotick.models.position import PositionType, PositionStatus
from autotick.models.signal import Signal, SignalType
from autotick.persistence.sqlite_store import SQLiteStateStore
from autotick.providers.historical import HistoricalProvider
from autotick.state_audit import audit_database
from autotick.strategy.context import StrategyContext
from autotick.strategy.swing_strategy import SwingStrategy

NOW = datetime(2026, 12, 23, 10)
SYMBOL = "TEST-EQ"


def filled_execution():
    broker = Mock()
    broker.place_order.side_effect = lambda order: replace(order, status=OrderStatus.FILLED)
    return broker


def partial_entry(trades, side=OrderSide.BUY):
    order = Order("entry", SYMBOL, "NSE", side, 4, price=100, status=OrderStatus.SUBMITTED)
    trades.track_order(order)
    return trades.update_order_state(replace(order, filled_quantity=1), OrderStatus.PARTIAL)


@pytest.mark.parametrize("change", ["delete", "invalid", "removed", "raised"])
def test_cached_swing_trigger_cannot_trade_after_watchlist_change(make_config, tmp_path, change):
    cfg = make_config()
    path = tmp_path / "swing.csv"
    path.write_text("symbol,trigger_price\nTEST-EQ,100\n")
    cfg.update(strategy="swing", strategy_config={"csv_file": str(path)})
    risk = RiskManager(cfg)
    broker = filled_execution()
    trades = TradeManager(broker, risk)
    tick = MarketTick(SYMBOL, "NSE", 110, 1, NOW)
    market = Mock()
    market.get_tick.return_value = tick
    strategy = SwingStrategy(path)
    strategy.initialize(StrategyContext(market, SYMBOL, tick=tick))
    strategy.on_initial_setup()
    if change == "delete":
        path.unlink()
    else:
        path.write_text({
            "invalid": "bad\n",
            "removed": "symbol,trigger_price\nOTHER-EQ,100\n",
            "raised": "symbol,trigger_price\nTEST-EQ,120\n",
        }[change])
    providers = SimpleNamespace(market_data=market, execution=broker)
    main._process_symbols(providers, [SYMBOL], {SYMBOL: strategy}, trades, risk,
                          set(), PositionType.POSITIONAL, cfg)
    broker.place_order.assert_not_called()
    if change in ("delete", "invalid"):
        assert risk.kill_switch


def test_pending_entry_remains_subscribed_after_partial_position_exit(make_config):
    trades = TradeManager(filled_execution(), RiskManager(make_config()))
    entry = partial_entry(trades)
    assert trades.monitor_exit(SYMBOL, "NSE", 90)[1] == "STOP_LOSS"
    symbols = [SYMBOL]
    market = Mock()
    main._remove_closed_swing_symbols(SimpleNamespace(market_data=market), symbols, {},
                                      trades, "NSE")
    market.unsubscribe.assert_not_called()
    assert symbols == [SYMBOL]
    assert SYMBOL in trades.entered_symbols(date(2027, 1, 1))
    trades.update_order_state(replace(entry, price=115, filled_quantity=4), OrderStatus.FILLED)
    pos = trades.get_position(SYMBOL, "NSE")
    assert pos.quantity == 3 and pos.average_price == 120
    assert trades.monitor_exit(SYMBOL, "NSE", 90)[1] == "STOP_LOSS"


@pytest.mark.parametrize("margin", [False, True])
def test_both_sizing_limits_apply(make_config, margin):
    cfg = make_config(capital=10_000, quantity=2, max_position_value=5_000)
    cfg["risk"]["risk_per_trade_pct"] = 100
    risk = RiskManager(cfg)
    assert risk.position_size(100, margin) == 2
    assert risk.position_size(3000, margin) == 1
    assert risk.position_size(6000, margin) == 0


@pytest.mark.parametrize("side,early,target", [(OrderSide.BUY, 104, 110), (OrderSide.SELL, 96, 90)])
def test_atr_fallback_uses_actual_target(make_config, side, early, target):
    cfg = make_config()
    cfg["risk"].update(target_pct=10, trailing_activation_pct=3.5, trailing_atr_multiplier=2.5)
    trades = TradeManager(filled_execution(), RiskManager(cfg))
    trades.create_order(Order("entry", SYMBOL, "NSE", side, 4, price=100))
    assert trades.monitor_exit(SYMBOL, "NSE", early, None) is None
    assert trades.monitor_exit(SYMBOL, "NSE", target, None)[1] == "TARGET"


@pytest.mark.parametrize("side,average,expected_stop", [(OrderSide.BUY, 115, 106.375), (OrderSide.SELL, 85, 91.375)])
def test_partial_fill_average_and_stop_update(make_config, side, average, expected_stop):
    cfg = make_config()
    cfg["risk"]["stoploss_pct"] = 7.5
    trades = TradeManager(filled_execution(), RiskManager(cfg))
    entry = partial_entry(trades, side)
    final = trades.update_order_state(replace(entry, price=average, filled_quantity=4), OrderStatus.FILLED)
    assert trades.get_position(SYMBOL, "NSE").average_price == average
    assert trades.get_exit_prices(SYMBOL, "NSE")[0] == pytest.approx(expected_stop)
    trades.update_order_state(final, OrderStatus.FILLED)
    assert abs(trades.get_position(SYMBOL, "NSE").quantity) == 4


def test_partial_exit_cumulative_average_updates_pnl(make_config):
    execution = filled_execution()
    risk = RiskManager(make_config())
    trades = TradeManager(execution, risk)
    trades.create_order(Order("entry", SYMBOL, "NSE", OrderSide.BUY, 4, price=100))
    trades._reporter = Mock()
    execution.place_order.side_effect = lambda order: replace(order, price=90, status=OrderStatus.PARTIAL, filled_quantity=1)
    exit_order, _ = trades.monitor_exit(SYMBOL, "NSE", 90)
    trades.update_order_state(replace(exit_order, price=95, filled_quantity=4), OrderStatus.FILLED)
    assert risk.daily_pnl == pytest.approx(-20)
    assert trades.get_position(SYMBOL, "NSE").realized_pnl == pytest.approx(-20)
    assert trades._reporter.record.call_args.args[2] == pytest.approx(-20)


def test_activate_trailing_then_partial_fill_does_not_loosen_stop(make_config):
    cfg = make_config()
    cfg["risk"].update(target_pct=10, trailing_activation_pct=3.5, trailing_atr_multiplier=2)
    trades = TradeManager(filled_execution(), RiskManager(cfg))
    entry = partial_entry(trades)
    assert trades.monitor_exit(SYMBOL, "NSE", 110, 2) is None
    earlier = trades.get_exit_prices(SYMBOL, "NSE")[2]
    trades.update_order_state(replace(entry, price=95, filled_quantity=4), OrderStatus.FILLED)
    assert trades.get_exit_prices(SYMBOL, "NSE")[2] >= earlier


def test_atr_respects_historical_close_and_live_open_timestamp(make_config):
    cfg = make_config()
    cfg["risk"].update(trailing_atr_period=1, trailing_atr_interval="15m", trailing_atr_multiplier=2)
    risk = RiskManager(cfg)
    bars = [MarketBar(SYMBOL, "NSE", 100, 105, 95, 100, 1, NOW-timedelta(minutes=15)),
            MarketBar(SYMBOL, "NSE", 100, 110, 90, 105, 1, NOW)]
    historical = HistoricalProvider({(SYMBOL, "15m"): bars})
    historical.update_time(NOW)
    assert main._trailing_atr(SimpleNamespace(market_data=historical), risk, SYMBOL, NOW) == 20
    live = SimpleNamespace(get_bars=lambda *args: bars)
    assert main._trailing_atr(SimpleNamespace(market_data=live), risk, SYMBOL, NOW) is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), "bad", None])
def test_bad_tick_does_not_stop_later_position_exit(make_config, bad):
    cfg = make_config()
    broker = filled_execution()
    trades = TradeManager(broker, RiskManager(cfg))
    trades.create_order(Order("entry", SYMBOL, "NSE", OrderSide.BUY, 2, price=100))
    market = Mock()
    market.get_tick.side_effect = lambda symbol: MarketTick(symbol, "NSE", bad if symbol == "BAD" else 90, 1, NOW)
    providers = SimpleNamespace(market_data=market, execution=broker, account=Mock())
    main._process_symbols(providers, ["BAD", SYMBOL], {}, trades, trades.risk_manager,
                          set(), PositionType.POSITIONAL, cfg, allow_entries=False)
    assert trades.get_position(SYMBOL, "NSE").status == PositionStatus.CLOSED


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_signal_and_risk_size_rejected(make_config, bad):
    with pytest.raises(SignalValidationError, match="finite"):
        SignalValidator.validate(Signal(SYMBOL, "NSE", SignalType.BUY, price=bad))
    assert RiskManager(make_config()).position_size(bad) == 0


@pytest.mark.parametrize("saved", [3, 103])
def test_existing_state_audit_read_only(tmp_path, saved):
    path = tmp_path / "state.db"
    store = SQLiteStateStore(path)
    payload = {"trade_manager": {
        "orders": [{"order_id": "one", "symbol": SYMBOL, "exchange": "NSE",
                    "position_type": "POSITIONAL", "quantity": 3, "filled_quantity": 3,
                    "status": "FILLED", "side": "BUY"}],
        "positions": [{"symbol": SYMBOL, "exchange": "NSE", "position_type": "POSITIONAL",
                       "quantity": saved}],
    }}
    store.save("test", payload)
    before = path.read_bytes()
    findings = audit_database(path)
    assert bool(findings) == (saved == 103)
    assert path.read_bytes() == before

def test_late_entry_fill_preserves_pending_exit_then_reopens_remaining(make_config):
    execution = filled_execution()
    trades = TradeManager(execution, RiskManager(make_config()))
    entry = partial_entry(trades)
    execution.place_order.side_effect = lambda order: replace(order, status=OrderStatus.OPEN)
    exit_order, _ = trades.monitor_exit(SYMBOL, "NSE", 90)
    trades.update_order_state(replace(entry, price=100, filled_quantity=4), OrderStatus.FILLED)
    assert trades.get_position(SYMBOL, "NSE").status == PositionStatus.EXIT_PENDING
    assert trades.monitor_exit(SYMBOL, "NSE", 89) is None
    trades.update_order_state(exit_order, OrderStatus.FILLED)
    pos = trades.get_position(SYMBOL, "NSE")
    assert (pos.quantity, pos.status) == (3, PositionStatus.OPEN)
    assert trades.monitor_exit(SYMBOL, "NSE", 89) is not None
