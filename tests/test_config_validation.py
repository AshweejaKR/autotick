from __future__ import annotations

import pytest

from autotick.config.validator import ConfigValidationError
from autotick.config.validator import validate_config


def _goldpetal_config() -> dict:
    return {
        "mode": "backtest",
        "broker": "simulated",
        "strategy": "mcx_goldpetal_orb",
        "market": {
            "symbols": ["GOLDPETAL30SEP26FUT"],
            "exchange": "MCX",
        },
        "capital": 5_000,
        "trade": {"quantity": 1, "position_type": "POSITIONAL"},
        "risk": {
            "max_loss": -2_000,
            "max_trades_per_day": 5,
            "risk_per_trade_pct": 20,
            "stoploss_pct": 2,
            "target_pct": 5,
            "trailing_atr_period": 14,
            "trailing_atr_interval": "1d",
            "trailing_atr_multiplier": 2.5,
        },
        "engine": {"loop_sleep_s": 1},
        "reconnect": {
            "enabled": False,
            "initial_delay_s": 1,
            "max_delay_s": 60,
            "auth_max_attempts": 3,
        },
        "session": {
            "schedule_type": "DAILY",
            "timezone": "Asia/Kolkata",
            "trading_days": ["MON", "TUE", "WED", "THU", "FRI"],
            "closed_dates": [],
            "market_start": "09:15",
            "market_end": "23:30",
            "square_off_time": "23:20",
            "only_market_hours": True,
            "startup_wait_minutes": 30,
            "replay_speed": 1.0,
        },
        "backtest": {"csv": {"enabled": False, "data_file": ""}},
        "persistence": {"enabled": False, "state_path": "state.db"},
        "logging": {
            "enabled": False,
            "level": "DEBUG",
            "log_file": "",
            "timestamp": True,
        },
    }


@pytest.mark.parametrize("case", ["default", "no_square_off", "nse"])
def test_valid_goldpetal_configs(case: str) -> None:
    config = _goldpetal_config()
    if case == "no_square_off":
        config["session"].pop("square_off_time")
    elif case == "nse":
        config["market"] = {"symbols": ["SBIN-EQ"], "exchange": "NSE"}
    validate_config(config)


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("intraday", "required for INTRADAY"),
        ("negative_days", "non-negative integer"),
        ("late_expiry", "inside market hours"),
    ],
)
def test_invalid_session_and_expiry_configs(case: str, match: str) -> None:
    config = _goldpetal_config()
    if case == "intraday":
        config["trade"]["position_type"] = "INTRADAY"
        config["session"].pop("square_off_time")
    else:
        config["trade"]["expiry_exit"] = {
            "enabled": True,
            "trading_days_before": -1 if case == "negative_days" else 1,
            "time": "23:00" if case == "negative_days" else "23:45",
            **({"contracts": {"GOLDPETAL30SEP26FUT": "2026-09-30"}} if case == "late_expiry" else {}),
        }
    with pytest.raises(ConfigValidationError, match=match):
        validate_config(config)


def test_historical_derivative_requires_configured_expiry() -> None:
    config = _goldpetal_config()
    config["trade"]["expiry_exit"] = {"enabled": True, "contracts": {}}

    with pytest.raises(ConfigValidationError, match="requires expiry for GOLDPETAL"):
        validate_config(config)

    config["trade"]["expiry_exit"]["contracts"] = {
        "GOLDPETAL30SEP26FUT": "2026-09-30"
    }
    for mode in ("backtest", "replay"):
        config["mode"] = mode
        validate_config(config)


@pytest.mark.parametrize("expiry", ["2026-02-30", "30SEP2026", 20260930])
def test_configured_expiry_requires_iso_date(expiry) -> None:
    config = _goldpetal_config()
    config["trade"]["expiry_exit"] = {
        "enabled": True,
        "contracts": {"GOLDPETAL30SEP26FUT": expiry},
    }

    with pytest.raises(ConfigValidationError, match="Expiry for GOLDPETAL"):
        validate_config(config)


@pytest.mark.parametrize("profile", ["default.yaml", "swing_verification.yaml"])
def test_shipped_profiles_validate_offline(tmp_path, profile):
    from pathlib import Path
    from shutil import copyfile
    from autotick.config.loader import load_config

    source = Path(__file__).resolve().parents[1] / "autotick" / "config" / profile
    target = tmp_path / profile
    copyfile(source, target)
    (tmp_path / "angelone_keys.env").write_text(
        "API_KEY=fake\nCLIENT_ID=fake\nPASSWORD=fake\nTOTP_SECRET=FAKE\n",
        encoding="utf-8")
    config = load_config(target)
    assert config["mode"] == "live"
    assert config["logging"]["broker_api"]["mode"] == "production"
    assert config["persistence"]["enabled"] is True
    assert config["strategy_config"]["csv_file"] == str(tmp_path / "swing_watchlist.csv")


@pytest.mark.parametrize("section,key,value,message", [
    ("session", "only_market_hours", 1, "session.only_market_hours must be boolean"),
    ("trade", "quantity", True, "trade.quantity must be a positive integer"),
    ("risk", "max_trades_per_day", 0, "risk.max_trades_per_day must be a positive integer"),
    ("risk", "trailing_atr_period", True, "risk.trailing_atr_period must be a positive integer"),
    ("reconnect", "enabled", 1, "reconnect.enabled must be boolean"),
    ("reconnect", "auth_max_attempts", True, "reconnect.auth_max_attempts must be a positive integer"),
    ("persistence", "enabled", 1, "persistence.enabled must be boolean"),
    ("reports", "enabled", 1, "reports.enabled must be boolean"),
    ("logging", "enabled", 1, "logging.enabled must be boolean"),
    ("logging", "timestamp", 1, "logging.timestamp must be boolean"),
])
def test_validation_messages_and_types(section, key, value, message):
    config = _goldpetal_config()
    config.setdefault(section, {})[key] = value
    with pytest.raises(ConfigValidationError) as exc:
        validate_config(config)
    assert str(exc.value) == message



def test_unknown_strategy_is_rejected():
    from autotick.main import _new_strategy
    with pytest.raises(ValueError, match="Unsupported strategy"):
        _new_strategy({"strategy": "swign"})
    config = _goldpetal_config()
    config["strategy"] = "swign"
    with pytest.raises(ConfigValidationError, match="Unsupported strategy"):
        validate_config(config)

def test_weekly_schedule_no_longer_supported():
    from autotick.engine.market_session import CalendarSessionManager
    config = _goldpetal_config()
    config["session"]["schedule_type"] = "WEEKLY"
    with pytest.raises(ConfigValidationError, match="schedule_type"):
        validate_config(config)
    with pytest.raises(ValueError, match="schedule type"):
        CalendarSessionManager(config["session"])


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_configuration_rejected(bad):
    config = _goldpetal_config()
    config["engine"]["loop_sleep_s"] = bad
    with pytest.raises(ConfigValidationError, match="finite"):
        validate_config(config)
