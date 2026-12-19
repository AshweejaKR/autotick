# -*- coding: utf-8 -*-
"""
Created on Sun Aug 23 18:15:19 2026

@author: ashwe

Configuration validation for AutoTick.
"""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from autotick.config.secrets import load_secrets
from autotick.config.broker_api import BrokerApiSettings


class ConfigValidationError(ValueError):
    """Raised when configuration values are invalid."""


_VALID_MODES = {"live", "paper", "backtest", "replay"}
_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_VALID_POSITION_TYPES = {"INTRADAY", "POSITIONAL"}
_VALID_ATR_INTERVALS = {"15m", "1d"}
_VALID_SCHEDULE_TYPES = {"DAILY", "WEEKLY", "ALWAYS_OPEN"}
_VALID_DAYS = {"MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"}


def _require(config: dict[str, Any], key: str, path: str = "") -> Any:
    if key not in config:
        name = f"{path}.{key}" if path else key
        raise ConfigValidationError(f"Missing required configuration: {name}")
    return config[key]


def _mapping(config: dict[str, Any], key: str, path: str = "") -> dict[str, Any]:
    value = _require(config, key, path)
    if not isinstance(value, dict):
        name = f"{path}.{key}" if path else key
        raise ConfigValidationError(f"{name} must be a mapping")
    return value


def _number(value: Any, name: str, *, positive: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigValidationError(f"{name} must be a number")
    if positive and value <= 0:
        raise ConfigValidationError(f"{name} must be greater than 0")


def _hhmm(value: Any, name: str) -> time:
    if not isinstance(value, str):
        raise ConfigValidationError(f"{name} must be a HH:MM string")
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError as exc:
        raise ConfigValidationError(f"{name} must use HH:MM format") from exc


def _day(value: Any, name: str) -> str:
    if not isinstance(value, str) or value.upper() not in _VALID_DAYS:
        raise ConfigValidationError(f"{name} must be one of: {', '.join(sorted(_VALID_DAYS))}")
    return value.upper()


def _validate_session(session: dict[str, Any], position_type: str) -> None:
    schedule_type = _require(session, "schedule_type", "session")
    if not isinstance(schedule_type, str) or schedule_type.upper() not in _VALID_SCHEDULE_TYPES:
        raise ConfigValidationError(
            f"session.schedule_type must be one of: {', '.join(sorted(_VALID_SCHEDULE_TYPES))}"
        )
    schedule_type = schedule_type.upper()

    timezone = _require(session, "timezone", "session")
    if not isinstance(timezone, str) or not timezone.strip():
        raise ConfigValidationError("session.timezone must be a non-empty IANA timezone")
    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ConfigValidationError(f"Unknown session.timezone: {timezone}") from exc

    closed_dates = session.get("closed_dates", [])
    if not isinstance(closed_dates, list):
        raise ConfigValidationError("session.closed_dates must be a list")
    for value in closed_dates:
        if not isinstance(value, str):
            raise ConfigValidationError("session.closed_dates must contain YYYY-MM-DD strings")
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise ConfigValidationError(
                "session.closed_dates must contain valid YYYY-MM-DD dates"
            ) from exc

    if schedule_type == "DAILY":
        trading_days = _require(session, "trading_days", "session")
        if not isinstance(trading_days, list) or not trading_days:
            raise ConfigValidationError("session.trading_days must be a non-empty list")
        normalized_days = [_day(value, "session.trading_days") for value in trading_days]
        if len(set(normalized_days)) != len(normalized_days):
            raise ConfigValidationError("session.trading_days must not contain duplicates")
        market_start = _hhmm(_require(session, "market_start", "session"), "session.market_start")
        market_end = _hhmm(_require(session, "market_end", "session"), "session.market_end")
        square_off_value = session.get("square_off_time")
        if square_off_value is None and position_type == "INTRADAY":
            raise ConfigValidationError(
                "session.square_off_time is required for INTRADAY positions"
            )
        square_off = (
            _hhmm(square_off_value, "session.square_off_time")
            if square_off_value is not None
            else None
        )
        if market_start >= market_end:
            raise ConfigValidationError("session.market_start must be before session.market_end")
        if square_off is not None and not market_start <= square_off <= market_end:
            raise ConfigValidationError("session.square_off_time must be inside market hours")

    if schedule_type == "WEEKLY":
        start_day = _day(_require(session, "week_start_day", "session"), "session.week_start_day")
        end_day = _day(_require(session, "week_end_day", "session"), "session.week_end_day")
        start_time = _hhmm(_require(session, "week_start_time", "session"), "session.week_start_time")
        end_time = _hhmm(_require(session, "week_end_time", "session"), "session.week_end_time")
        if start_day == end_day and start_time == end_time:
            raise ConfigValidationError("weekly session start and end must differ")

        break_start = session.get("daily_break_start")
        break_end = session.get("daily_break_end")
        if (break_start is None) != (break_end is None):
            raise ConfigValidationError(
                "session.daily_break_start and session.daily_break_end must be set together"
            )
        if break_start is not None:
            parsed_start = _hhmm(break_start, "session.daily_break_start")
            parsed_end = _hhmm(break_end, "session.daily_break_end")
            if parsed_start == parsed_end:
                raise ConfigValidationError("daily break start and end must differ")

    only_market_hours = _require(session, "only_market_hours", "session")
    if not isinstance(only_market_hours, bool):
        raise ConfigValidationError("session.only_market_hours must be boolean")
    startup_wait_minutes = session.get("startup_wait_minutes", 30)
    _number(startup_wait_minutes, "session.startup_wait_minutes")
    if startup_wait_minutes < 0:
        raise ConfigValidationError("session.startup_wait_minutes must not be negative")
    _number(_require(session, "replay_speed", "session"), "session.replay_speed", positive=True)


def validate_config(config: dict[str, Any]) -> None:
    """Validate the AutoTick YAML configuration."""
    mode = _require(config, "mode")
    if mode not in _VALID_MODES:
        raise ConfigValidationError(f"mode must be one of: {', '.join(sorted(_VALID_MODES))}")

    broker = _require(config, "broker")
    if not isinstance(broker, str) or not broker.strip():
        raise ConfigValidationError("broker must be a non-empty string")

    strategy = _require(config, "strategy")
    if not isinstance(strategy, str) or not strategy.strip():
        raise ConfigValidationError("strategy must be a non-empty string")
    strategy_name = strategy.strip().lower()

    market = _mapping(config, "market")
    symbols = _require(market, "symbols", "market")
    if isinstance(symbols, str):
        if not symbols.strip():
            raise ConfigValidationError("market.symbols must not be empty")
    elif isinstance(symbols, list):
        if strategy_name != "swing" and not symbols:
            raise ConfigValidationError("market.symbols must not be empty")
        if not all(isinstance(item, str) and item.strip() for item in symbols):
            raise ConfigValidationError("market.symbols must contain non-empty strings")
    else:
        raise ConfigValidationError("market.symbols must be a string or list of strings")

    exchange = _require(market, "exchange", "market")
    if not isinstance(exchange, str) or not exchange.strip():
        raise ConfigValidationError("market.exchange must be a non-empty string")

    _number(_require(config, "capital"), "capital", positive=True)

    trade = _mapping(config, "trade")
    quantity = trade.get("quantity")
    max_position_value = trade.get("max_position_value")
    if quantity is None and max_position_value is None:
        raise ConfigValidationError(
            "trade.quantity or trade.max_position_value is required"
        )
    if quantity is not None and (
        isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0
    ):
        raise ConfigValidationError("trade.quantity must be a positive integer")
    if max_position_value is not None:
        _number(max_position_value, "trade.max_position_value", positive=True)
    position_type = trade.get("position_type", "POSITIONAL")
    if not isinstance(position_type, str) or position_type.upper() not in _VALID_POSITION_TYPES:
        raise ConfigValidationError("trade.position_type must be INTRADAY or POSITIONAL")
    expiry_exit = trade.get("expiry_exit")
    if expiry_exit is not None:
        if not isinstance(expiry_exit, dict):
            raise ConfigValidationError("trade.expiry_exit must be a mapping")
        enabled = expiry_exit.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigValidationError("trade.expiry_exit.enabled must be boolean")
        days_before = expiry_exit.get("trading_days_before", 1)
        if (
            isinstance(days_before, bool)
            or not isinstance(days_before, int)
            or days_before < 0
        ):
            raise ConfigValidationError(
                "trade.expiry_exit.trading_days_before must be a non-negative integer"
            )
        _hhmm(expiry_exit.get("time", "23:00"), "trade.expiry_exit.time")
        contracts = expiry_exit.get("contracts", {})
        if not isinstance(contracts, dict):
            raise ConfigValidationError("trade.expiry_exit.contracts must be a mapping")
        for symbol, expiry in contracts.items():
            if not isinstance(symbol, str) or not symbol or symbol != symbol.upper():
                raise ConfigValidationError("trade.expiry_exit.contracts symbols must be uppercase")
            if not isinstance(expiry, str):
                raise ConfigValidationError(f"Expiry for {symbol} must be a YYYY-MM-DD string")
            try:
                parsed = date.fromisoformat(expiry)
            except ValueError as exc:
                raise ConfigValidationError(f"Expiry for {symbol} must be a valid YYYY-MM-DD date") from exc
            if parsed.isoformat() != expiry:
                raise ConfigValidationError(f"Expiry for {symbol} must use YYYY-MM-DD format")
        if (
            enabled
            and position_type.upper() == "POSITIONAL"
            and mode in {"backtest", "replay"}
        ):
            configured_symbols = [symbols] if isinstance(symbols, str) else symbols
            missing = [
                symbol for symbol in configured_symbols
                if symbol.upper().endswith(("FUT", "CE", "PE"))
                and symbol.upper() not in contracts
            ]
            if missing:
                raise ConfigValidationError(
                    f"trade.expiry_exit.contracts requires expiry for {', '.join(missing)}"
                )

    risk = _mapping(config, "risk")
    _number(_require(risk, "max_loss", "risk"), "risk.max_loss")
    max_trades = _require(risk, "max_trades_per_day", "risk")
    if isinstance(max_trades, bool) or not isinstance(max_trades, int) or max_trades <= 0:
        raise ConfigValidationError("risk.max_trades_per_day must be a positive integer")
    for key in ("risk_per_trade_pct", "stoploss_pct", "target_pct"):
        value = _require(risk, key, "risk")
        _number(value, f"risk.{key}")
        if value < 0 or value > 100:
            raise ConfigValidationError(f"risk.{key} must be between 0 and 100")
    trailing_activation_pct = risk.get("trailing_activation_pct")
    if trailing_activation_pct is not None:
        _number(trailing_activation_pct, "risk.trailing_activation_pct")
        if trailing_activation_pct < 0 or trailing_activation_pct > 100:
            raise ConfigValidationError(
                "risk.trailing_activation_pct must be between 0 and 100"
            )
    atr_period = _require(risk, "trailing_atr_period", "risk")
    if isinstance(atr_period, bool) or not isinstance(atr_period, int) or atr_period <= 0:
        raise ConfigValidationError("risk.trailing_atr_period must be a positive integer")
    atr_interval = _require(risk, "trailing_atr_interval", "risk")
    if not isinstance(atr_interval, str) or atr_interval.lower() not in _VALID_ATR_INTERVALS:
        raise ConfigValidationError("risk.trailing_atr_interval must be 15m or 1d")
    atr_multiplier = _require(risk, "trailing_atr_multiplier", "risk")
    _number(atr_multiplier, "risk.trailing_atr_multiplier")
    if atr_multiplier < 0:
        raise ConfigValidationError("risk.trailing_atr_multiplier must not be negative")
    if risk["target_pct"] == 0 and atr_multiplier == 0:
        raise ConfigValidationError(
            "risk.target_pct and risk.trailing_atr_multiplier cannot both be 0"
        )

    if strategy_name == "swing":
        strategy_config = _mapping(config, "strategy_config")
        csv_file = _require(strategy_config, "csv_file", "strategy_config")
        if not isinstance(csv_file, str) or not csv_file.strip():
            raise ConfigValidationError(
                "strategy_config.csv_file must be a non-empty path"
            )
        if trailing_activation_pct is None or trailing_activation_pct <= 0:
            raise ConfigValidationError(
                "swing strategy requires risk.trailing_activation_pct greater than 0"
            )
        if atr_multiplier <= 0:
            raise ConfigValidationError(
                "swing strategy requires risk.trailing_atr_multiplier greater than 0"
            )

    engine = _mapping(config, "engine")
    _number(_require(engine, "loop_sleep_s", "engine"), "engine.loop_sleep_s", positive=True)

    reconnect = _mapping(config, "reconnect")
    reconnect_enabled = _require(reconnect, "enabled", "reconnect")
    if not isinstance(reconnect_enabled, bool):
        raise ConfigValidationError("reconnect.enabled must be boolean")
    initial_delay = _require(reconnect, "initial_delay_s", "reconnect")
    max_delay = _require(reconnect, "max_delay_s", "reconnect")
    _number(initial_delay, "reconnect.initial_delay_s", positive=True)
    _number(max_delay, "reconnect.max_delay_s", positive=True)
    if max_delay < initial_delay:
        raise ConfigValidationError(
            "reconnect.max_delay_s must not be lower than reconnect.initial_delay_s"
        )
    auth_attempts = _require(reconnect, "auth_max_attempts", "reconnect")
    if isinstance(auth_attempts, bool) or not isinstance(auth_attempts, int) or auth_attempts <= 0:
        raise ConfigValidationError("reconnect.auth_max_attempts must be a positive integer")

    simulated = config.get("simulated")
    if simulated is not None:
        if not isinstance(simulated, dict):
            raise ConfigValidationError("simulated must be a mapping")
        if simulated.get("ui_data_enabled") or simulated.get("broker_auto_fetch"):
            raise ConfigValidationError("simulated control-panel options are no longer supported")
        margin_pct = simulated.get("margin_pct", 100)
        _number(margin_pct, "simulated.margin_pct", positive=True)
        if margin_pct > 100:
            raise ConfigValidationError("simulated.margin_pct must not exceed 100")

    session = _mapping(config, "session")
    _validate_session(session, position_type.upper())
    if (
        expiry_exit is not None
        and expiry_exit.get("enabled", True)
        and str(session["schedule_type"]).upper() == "DAILY"
    ):
        expiry_time = _hhmm(
            expiry_exit.get("time", "23:00"),
            "trade.expiry_exit.time",
        )
        market_start = _hhmm(session["market_start"], "session.market_start")
        market_end = _hhmm(session["market_end"], "session.market_end")
        if not market_start <= expiry_time <= market_end:
            raise ConfigValidationError(
                "trade.expiry_exit.time must be inside market hours"
            )

    broker_access = mode in {"live", "paper"}
    if broker_access:
        broker_config = _mapping(config, "broker_config")
        if broker not in broker_config or not isinstance(broker_config[broker], dict):
            raise ConfigValidationError(f"broker_config.{broker} must be configured")
        if broker.strip().lower() == "angelone":
            credentials_file = broker_config[broker].get("credentials_file")
            if not isinstance(credentials_file, str) or not credentials_file.strip():
                raise ConfigValidationError("broker_config.angelone.credentials_file is required")
            try:
                load_secrets(credentials_file)
            except ValueError as exc:
                raise ConfigValidationError(str(exc)) from exc

    if mode in {"backtest", "replay"}:
        backtest = config.get("backtest", {})
        csv_config = backtest.get("csv", {})
        if csv_config and not isinstance(csv_config.get("enabled", False), bool):
            raise ConfigValidationError("backtest.csv.enabled must be boolean")
        if csv_config.get("enabled"):
            data_file = csv_config.get("data_file")
            if not isinstance(data_file, str) or not data_file.strip():
                raise ConfigValidationError("backtest.csv.data_file is required when enabled")

    persistence = _mapping(config, "persistence")
    persistence_enabled = _require(persistence, "enabled", "persistence")
    if not isinstance(persistence_enabled, bool):
        raise ConfigValidationError("persistence.enabled must be boolean")
    state_path = _require(persistence, "state_path", "persistence")
    if not isinstance(state_path, str) or not state_path.strip():
        raise ConfigValidationError("persistence.state_path must be a non-empty string")
    if persistence_enabled and Path(state_path).suffix.lower() != ".db":
        raise ConfigValidationError("persistence.state_path must use a .db file")

    reports = config.get("reports", {})
    if not isinstance(reports, dict):
        raise ConfigValidationError("reports must be a mapping")
    reports_enabled = reports.get("enabled", False)
    if not isinstance(reports_enabled, bool):
        raise ConfigValidationError("reports.enabled must be boolean")
    report_user = reports.get("user_id", "")
    if not isinstance(report_user, str):
        raise ConfigValidationError("reports.user_id must be a string")
    output_dir = reports.get("output_dir", "reports")
    if not isinstance(output_dir, str):
        raise ConfigValidationError("reports.output_dir must be a string")
    if reports_enabled and not output_dir.strip():
        raise ConfigValidationError("reports.output_dir must be a non-empty string when enabled")

    logging_config = _mapping(config, "logging")
    logging_enabled = _require(logging_config, "enabled", "logging")
    if not isinstance(logging_enabled, bool):
        raise ConfigValidationError("logging.enabled must be boolean")

    timestamp = _require(logging_config, "timestamp", "logging")
    if not isinstance(timestamp, bool):
        raise ConfigValidationError("logging.timestamp must be boolean")

    level = _require(logging_config, "level", "logging")
    if not isinstance(level, str) or level.upper() not in _VALID_LOG_LEVELS:
        raise ConfigValidationError(
            f"logging.level must be one of: {', '.join(sorted(_VALID_LOG_LEVELS))}"
        )

    log_file = _require(logging_config, "log_file", "logging")
    if logging_enabled and (not isinstance(log_file, str) or not log_file.strip()):
        raise ConfigValidationError("logging.log_file must be a non-empty string when enabled")

    try:
        BrokerApiSettings.from_config(logging_config, mode)
    except ValueError as exc:
        raise ConfigValidationError(str(exc)) from exc

    if mode == "live":
        required_flags = (
            (persistence_enabled, "persistence.enabled"),
            (reconnect_enabled, "reconnect.enabled"),
            (session["only_market_hours"], "session.only_market_hours"),
            (logging_enabled, "logging.enabled"),
        )
        for value, name in required_flags:
            if value is not True:
                raise ConfigValidationError(f"{name} must be true in live mode")
