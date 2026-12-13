"""Regression coverage for durable Live Swing watchlist consumption."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autotick.main import _consume_filled_swing_entries, _reload_swing_symbols
from autotick.models.order import Order, OrderSide, OrderStatus
from autotick.models.position import Position, PositionStatus
from autotick.persistence import PersistenceError
from autotick.strategy.swing_strategy import (
    load_swing_watchlist, remove_filled_swing_symbols,
)

DAY = date(2026, 12, 13)


def setup(tmp_path, status=OrderStatus.FILLED, mode="live"):
    path = tmp_path / "watchlist.csv"
    path.write_text("symbol,trigger_price,note\n campus-eq ,210,keep?\nJWL-EQ,245,other\n")
    config = {
        "mode": mode, "strategy": "swing", "market": {"exchange": "NSE"},
        "strategy_config": {"csv_file": str(path)},
    }
    order = Order("one", "CAMPUS-EQ", "NSE", OrderSide.BUY, 23,
                  status=status, filled_quantity=23 if status == OrderStatus.FILLED else 5)
    position = Position("CAMPUS-EQ", "NSE", 23, 210)
    trades = Mock()
    trades.get_orders.return_value = [order]
    trades.get_positions.return_value = [position]
    trades.entered_symbols.return_value = {"CAMPUS-EQ"}
    risk = Mock()
    persistence = SimpleNamespace(failed=False, save=Mock(return_value=True))
    return path, config, trades, risk, persistence


def test_save_before_removal_and_restart(tmp_path):
    path, config, trades, risk, persistence = setup(tmp_path)
    def save(*args):
        assert "CAMPUS-EQ" in load_swing_watchlist(path)
        return False  # unchanged snapshot is already durable
    persistence.save.side_effect = save
    assert _consume_filled_swing_entries(config, trades, risk, persistence, DAY) == {"CAMPUS-EQ"}
    assert load_swing_watchlist(path) == {"JWL-EQ": 245}
    assert "JWL-EQ,245,other" in path.read_text()
    assert _consume_filled_swing_entries(config, trades, risk, persistence, DAY) == set()
    assert persistence.save.call_count == 1
    symbols = ["JWL-EQ"]
    providers = Mock()
    _reload_swing_symbols(providers, config, symbols, trades, DAY)
    assert symbols == ["CAMPUS-EQ", "JWL-EQ"]
    providers.market_data.subscribe.assert_called_once_with(["CAMPUS-EQ"])


@pytest.mark.parametrize("status", [OrderStatus.NEW, OrderStatus.SUBMITTED,
    OrderStatus.OPEN, OrderStatus.PARTIAL, OrderStatus.REJECTED,
    OrderStatus.CANCELLED, OrderStatus.EXPIRED])
def test_nonfilled_entries_remain(tmp_path, status):
    path, config, trades, risk, persistence = setup(tmp_path, status)
    assert not _consume_filled_swing_entries(config, trades, risk, persistence, DAY)
    assert "CAMPUS-EQ" in load_swing_watchlist(path)
    persistence.save.assert_not_called()


@pytest.mark.parametrize("mode", ["paper", "backtest", "replay"])
def test_nonlive_modes_do_not_consume(tmp_path, mode):
    path, config, trades, risk, persistence = setup(tmp_path, mode=mode)
    assert not _consume_filled_swing_entries(config, trades, risk, persistence, DAY)
    assert "CAMPUS-EQ" in load_swing_watchlist(path)


def test_closed_history_does_not_consume_new_watchlist_row(tmp_path):
    path, config, trades, risk, persistence = setup(tmp_path)
    trades.get_positions.return_value[0].status = PositionStatus.CLOSED
    assert not _consume_filled_swing_entries(config, trades, risk, persistence, DAY)
    assert "CAMPUS-EQ" in load_swing_watchlist(path)


def test_persistence_failure_retains_csv(tmp_path):
    path, config, trades, risk, persistence = setup(tmp_path)
    persistence.save.side_effect = PersistenceError("disk unavailable")
    assert not _consume_filled_swing_entries(config, trades, risk, persistence, DAY)
    assert "CAMPUS-EQ" in load_swing_watchlist(path)
    risk.block_for_persistence_failure.assert_called_once()


def test_no_persistence_does_not_consume(tmp_path):
    path, config, trades, risk, _ = setup(tmp_path)
    assert not _consume_filled_swing_entries(config, trades, risk, None, DAY)
    assert "CAMPUS-EQ" in load_swing_watchlist(path)


def test_failed_csv_replace_is_safe(tmp_path, monkeypatch):
    import autotick.strategy.swing_strategy as swing
    path, config, trades, risk, persistence = setup(tmp_path)
    original = path.read_bytes()
    def fail(*args):
        raise OSError("disk unavailable")
    monkeypatch.setattr(swing.os, "replace", fail)
    assert not _consume_filled_swing_entries(config, trades, risk, persistence, DAY)
    assert path.read_bytes() == original
    risk.activate_kill_switch.assert_called_once()
    assert not list(tmp_path.glob("*.tmp"))


def test_removing_last_row_preserves_header(tmp_path):
    path = tmp_path / "watchlist.csv"
    path.write_text("symbol,trigger_price\nINFY-EQ,100\n")
    assert remove_filled_swing_symbols(path, {"INFY-EQ"}) == {"INFY-EQ"}
    assert load_swing_watchlist(path) == {}
    assert path.read_text().strip() == "symbol,trigger_price"
