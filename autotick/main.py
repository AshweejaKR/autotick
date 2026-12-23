"""AutoTick command-line entry point and mode runner."""

from __future__ import annotations

import argparse
from contextlib import suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

from autotick.config.loader import load_config
from autotick.engine import (
    EventDispatcher,
    ReconnectManager,
    ReconnectStopped,
    RiskManager,
    SignalValidator,
    TradeManager,
    TradingEngine,
)
from autotick.engine.expiry import ExpiryState, resolve_expiry_state
from autotick.indicators import AverageTrueRange
from autotick.models import (
    EventType,
    Order,
    OrderIntent,
    OrderSide,
    OrderStatus,
    PositionType,
    PositionStatus,
    SignalType,
)
from autotick.persistence import PersistenceError, RecoveryManager, RecoveryResult
from autotick.providers.factory import ProviderFactory
from autotick.providers.session_pool import (
    BrokerAuthenticationError,
    BrokerError,
    BrokerWriteUncertainError,
)
from autotick.strategy.base import Strategy
from autotick.strategy.context import StrategyContext
from autotick.strategy.mcx_goldpetal_orb import MCXGoldPetalORBStrategy
from autotick.strategy.simple_strategy import SimpleStrategy
from autotick.strategy.swing_strategy import (
    SwingStrategy, load_swing_watchlist, remove_filled_swing_symbols,
)
from autotick.utils.logger import configure_logging, get_logger, log_call

logger = get_logger(__name__)
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config" / "default.yaml"
EXIT_STATUS_INTERVAL_S = 60.0
SWING_HEARTBEAT_INTERVAL_S = 300.0
_exit_status_last_logged: dict[tuple[str, str], float] = {}
_swing_heartbeat_last_logged: float | None = None
_expiry_warnings_logged: set[tuple[str, str, str]] = set()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="AutoTick algorithmic trading framework"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    return parser.parse_args()


def _symbols(value: str | list[str]) -> list[str]:
    return value if isinstance(value, list) else [value]


def _is_swing(config: dict) -> bool:
    return str(config["strategy"]).strip().lower() == "swing"


def _order_logger(order: Order):
    return logger.error if order.status == OrderStatus.REJECTED else logger.info


def _log_exit_status(
    symbol: str,
    exchange: str,
    stop_loss: float,
    price: float,
    target: float,
) -> None:
    """Show an active exit range on the console at a limited rate."""
    key = (symbol, exchange)
    now = monotonic()
    last_logged = _exit_status_last_logged.get(key)
    if last_logged is not None and now - last_logged < EXIT_STATUS_INTERVAL_S:
        return
    logger.console_only(
        "MCX_ORB_GOLDPETAL EXIT RANGE symbol=%s stop_loss=%.2f <-- "
        "current=%.2f --> target=%.2f",
        symbol,
        stop_loss,
        price,
        target,
    )
    _exit_status_last_logged[key] = now


def _swing_heartbeat_due() -> bool:
    """Return True once per heartbeat interval after the initial Swing setup."""
    global _swing_heartbeat_last_logged
    now = monotonic()
    if _swing_heartbeat_last_logged is None:
        _swing_heartbeat_last_logged = now
        return False
    if now - _swing_heartbeat_last_logged < SWING_HEARTBEAT_INTERVAL_S:
        return False
    _swing_heartbeat_last_logged = now
    return True


def _startup_wait_seconds(calendar, config: dict, now: datetime) -> float | None:
    """Return a short pre-market wait, or None when startup must exit."""
    window_minutes = float(config["session"].get("startup_wait_minutes", 30))
    if window_minutes <= 0 or calendar.current_session(now) != "pre_market":
        return None
    seconds = (calendar.next_open(now) - now).total_seconds()
    return seconds if 0 < seconds <= window_minutes * 60 else None


def _configured_symbols(config: dict, *, import_pending: bool = False) -> list[str]:
    """Return static symbols or the latest validated swing CSV symbols."""
    if not _is_swing(config):
        return _symbols(config["market"]["symbols"])
    watchlist = load_swing_watchlist(
        config["strategy_config"]["csv_file"], import_pending=import_pending,
    )
    if watchlist:
        logger.info("Swing watchlist loaded symbols=%s", len(watchlist))
    else:
        logger.warning("Swing watchlist is empty; no new entries will be placed")
    return sorted(watchlist)


def _new_strategy(config: dict) -> Strategy:
    if _is_swing(config):
        return SwingStrategy(config["strategy_config"]["csv_file"])
    if str(config["strategy"]).strip().lower() == "mcx_goldpetal_orb":
        return MCXGoldPetalORBStrategy()
    if str(config["strategy"]).strip().lower() == "simple":
        return SimpleStrategy()
    raise ValueError(f"Unsupported strategy: {config['strategy']}")


class SwingWatchlistError(ValueError):
    """Watchlist became unavailable during entry strategy setup."""


def _setup_strategy(providers, symbol: str, config: dict) -> Strategy | None:
    """Create one strategy when its tick and completed daily bars are ready."""
    strategy = _new_strategy(config)
    logger.debug(
        "_setup_strategy entry symbol=%s strategy_class=%s",
        symbol,
        type(strategy).__name__,
    )
    tick = providers.market_data.get_tick(symbol)
    if tick is None:
        logger.debug("_setup_strategy exit symbol=%s reason=no_tick", symbol)
        return None

    logger.debug("_setup_strategy created symbol=%s strategy=%s", symbol, type(strategy).__name__)
    strategy.initialize(StrategyContext(providers.market_data, symbol, tick=tick))
    strategy.on_market_open()
    try:
        strategy.on_initial_setup()
    except (OSError, ValueError) as exc:
        if not _is_swing(config):
            raise
        raise SwingWatchlistError(str(exc)) from exc
    except RuntimeError as exc:
        logger.debug("Strategy waiting for %s data: %s", symbol, exc)
        logger.debug("_setup_strategy exit symbol=%s reason=waiting", symbol)
        return None
    logger.debug("_setup_strategy exit symbol=%s strategy=%s", symbol, type(strategy).__name__)
    return strategy


@log_call()
def _setup_strategies(
    providers,
    symbols: list[str],
    config: dict,
) -> dict[str, Strategy]:
    strategies: dict[str, Strategy] = {}
    for symbol in symbols:
        strategy = _setup_strategy(providers, symbol, config)
        if strategy is not None:
            strategies[symbol] = strategy
    return strategies


@log_call(log_result=True)
def _place_order(
    trades: TradeManager,
    risk: RiskManager,
    signal,
    position_type: PositionType,
    margin_aware: bool = False,
) -> Order:
    order = Order(
        order_id=str(uuid4()),
        symbol=signal.symbol,
        exchange=signal.exchange,
        side=(
            OrderSide.BUY
            if signal.signal_type == SignalType.BUY
            else OrderSide.SELL
        ),
        quantity=risk.position_size(float(signal.price or 0), margin_aware),
        price=signal.price,
        position_type=position_type,
    )
    return trades.create_order(
        risk.validate_order(order, signal.price, margin_aware)
    )


def _reconcile_orders(trades: TradeManager, entered: set[str]) -> None:
    """Refresh pending orders and allow retries after failed entries."""
    failed = {OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.EXPIRED}
    for order in trades.reconcile_orders():
        if order.intent == OrderIntent.ENTRY and order.status in failed:
            entered.add(order.symbol)  # Failed entry requires a new session/review.


def _remove_closed_swing_symbols(
    providers,
    symbols: list[str],
    strategies: dict[str, Strategy] | None,
    trades: TradeManager,
    exchange: str,
) -> None:
    """Unsubscribe Swing symbols once a reconciled or immediate exit closes them."""
    for symbol in list(symbols):
        position = trades.get_position(symbol, exchange)
        if position is None or position.status != PositionStatus.CLOSED:
            continue
        providers.market_data.unsubscribe([symbol])
        symbols.remove(symbol)
        if strategies is not None:
            strategies.pop(symbol, None)
        logger.info("Swing symbol removed after position close: %s", symbol)


def _save_state(
    persistence: RecoveryManager | None,
    risk: RiskManager,
    trading_date: date,
    last_processed_at: datetime | None = None,
) -> bool:
    """Return whether state is durable (including an unchanged snapshot)."""
    if persistence is None or getattr(persistence, "failed", False):
        return False
    try:
        persistence.save(trading_date, last_processed_at)
    except PersistenceError:
        risk.block_for_persistence_failure()
        logger.exception("State persistence failed; new entries blocked")
        return False
    return not getattr(persistence, "failed", False)


def _consume_filled_swing_entries(
    config: dict,
    trades: TradeManager,
    risk: RiskManager,
    persistence: RecoveryManager | None,
    trading_date: date,
) -> set[str]:
    """Consume live pending-entry rows only after confirmed managed fills are saved."""
    if persistence is None or getattr(persistence, "failed", False):
        return set()
    if not _is_swing(config) or str(config.get("mode", "")).lower() != "live":
        return set()
    exchange = config["market"]["exchange"]
    latest = {}
    for order in trades.get_orders():
        if order.exchange == exchange and order.intent == OrderIntent.ENTRY:
            latest[order.symbol] = order
    candidates = {
        position.symbol
        for position in trades.get_positions()
        if position.exchange == exchange
        and position.quantity > 0
        and position.status in {PositionStatus.OPEN, PositionStatus.EXIT_PENDING}
        and (order := latest.get(position.symbol)) is not None
        and order.side == OrderSide.BUY
        and order.status == OrderStatus.FILLED
        and order.quantity > 0
        and (order.filled_quantity or 0) >= order.quantity
    }
    if not candidates:
        return set()
    path = config["strategy_config"]["csv_file"]
    try:
        candidates.intersection_update(load_swing_watchlist(path))
        if not candidates or not _save_state(persistence, risk, trading_date):
            return set()
        removed = remove_filled_swing_symbols(path, candidates)
    except (OSError, ValueError):
        risk.activate_kill_switch()
        logger.exception("Swing watchlist consumption failed; new entries blocked")
        return set()
    if removed:
        logger.info("Swing filled entries removed from CSV: %s", sorted(removed))
    return removed


def _square_off_if_due(
    providers,
    trades: TradeManager,
    position_type: PositionType,
    now: datetime,
) -> bool:
    """Square off intraday positions and block new intraday entries after cutoff."""
    if (
        position_type != PositionType.INTRADAY
        or not providers.calendar_session.should_square_off(now)
    ):
        return False
    orders = trades.square_off_intraday()
    if orders:
        logger.warning("Intraday square-off submitted orders=%s", len(orders))
    return True


def _trailing_atr(providers, risk: RiskManager, symbol: str, now: datetime | None) -> float | None:
    """Calculate ATR from the latest completed configured candles."""
    if not risk.trailing_enabled or now is None:
        return None
    interval = risk.trailing_atr_interval
    bars = providers.market_data.get_bars(symbol, interval)
    if interval == "1d":
        completed = [bar for bar in bars if bar.timestamp.date() < now.date()]
    else:
        completed = [
            bar
            for bar in bars
            if _comparable_time(bar.timestamp) + timedelta(minutes=15)
            <= _comparable_time(now)
        ]
    value = AverageTrueRange(risk.trailing_atr_period).calculate(completed)
    if value is None:
        fallback = (
            "target exit will be used"
            if risk.target_pct > 0
            else "fixed stop remains active"
        )
        logger.warning(
            "ATR unavailable for %s interval=%s period=%s; %s",
            symbol,
            interval,
            risk.trailing_atr_period,
            fallback,
        )
    return value


def _comparable_time(value: datetime) -> datetime:
    """Compare provider timestamps safely when CSV bars are timezone-naive."""
    return value.replace(tzinfo=None)


def _reload_swing_symbols(
    providers,
    config: dict,
    symbols: list[str],
    trades: TradeManager,
    trading_date: date,
) -> None:
    """Apply the daily CSV watchlist while retaining every managed position."""
    desired = set(_configured_symbols(config))
    desired.update(trades.entered_symbols(trading_date))
    updated = sorted(desired)
    added = sorted(set(updated) - set(symbols))
    removed = sorted(set(symbols) - set(updated))
    if removed:
        providers.market_data.unsubscribe(removed)
    if added:
        providers.market_data.subscribe(added)
    symbols[:] = updated
    logger.info(
        "Swing watchlist reloaded active=%s added=%s removed=%s",
        len(symbols),
        added,
        removed,
    )


def _process_symbols(
    providers,
    symbols: list[str],
    strategies: dict[str, Strategy],
    trades: TradeManager,
    risk: RiskManager,
    entered: set[str],
    position_type: PositionType,
    config: dict,
    engine: TradingEngine | None = None,
    allow_entries: bool = True,
) -> None:
    mode = config["mode"]
    heartbeat_due = _is_swing(config) and _swing_heartbeat_due()
    heartbeat_parts: list[str] = []
    logger.debug(
        "_process_symbols entry mode=%s symbols=%s strategies=%s entered=%s",
        mode,
        symbols,
        sorted(strategies),
        sorted(entered),
    )
    for symbol in list(symbols):
        logger.debug("_process_symbols symbol entry symbol=%s", symbol)
        tick = providers.market_data.get_tick(symbol)
        if heartbeat_due:
            strategy = strategies.get(symbol)
            trigger = getattr(strategy, "trigger_price", None)
            ltp_text = (
                f"{tick.ltp:.2f}"
                if tick is not None and tick.ltp is not None and tick.ltp > 0
                else "N/A"
            )
            trigger_text = f"{trigger:.2f}" if trigger is not None else "N/A"
            heartbeat_parts.append(
                f"{symbol} ltp={ltp_text} trigger={trigger_text}"
            )
        if tick is None or tick.ltp is None or tick.ltp <= 0:
            logger.warning(
                "Skipping invalid tick symbol=%s ltp=%s",
                symbol,
                getattr(tick, "ltp", None),
            )
            continue

        logger.debug(
            "_process_symbols tick symbol=%s exchange=%s ltp=%s",
            symbol,
            tick.exchange,
            tick.ltp,
        )
        exit_prices = trades.get_exit_prices(symbol, tick.exchange)
        active_position = trades.get_position(symbol, tick.exchange)
        expiry_state = ExpiryState()
        if (
            position_type == PositionType.POSITIONAL
            and config.get("trade", {}).get("expiry_exit", {}).get("enabled", False)
        ):
            expiry_state = resolve_expiry_state(
                providers.market_data,
                symbol,
                providers.calendar_session.now(),
                providers.calendar_session,
                config,
            )
            if (
                expiry_state.block_entry
                and expiry_state.expiry is None
                and active_position is not None
                and active_position.status in {PositionStatus.OPEN, PositionStatus.EXIT_PENDING}
            ):
                risk.activate_kill_switch()
                warning_key = (symbol, tick.exchange, "open position expiry unknown")
                if warning_key not in _expiry_warnings_logged:
                    logger.critical(
                        "Open derivative position %s has no expiry metadata or configured date; "
                        "verify expiry and close before expiry. New entries blocked.",
                        symbol,
                    )
                    _expiry_warnings_logged.add(warning_key)

        if (
            expiry_state.exit_due
            and expiry_state.expiry is not None
            and expiry_state.cutoff is not None
            and active_position is not None
        ):
            order = trades.exit_for_expiry(
                symbol,
                tick.exchange,
                tick.ltp,
                expiry_state.expiry,
                expiry_state.cutoff,
            )
            if order is not None:
                if order.status == OrderStatus.FILLED:
                    position = trades.get_position(symbol, tick.exchange)
                    logger.done(
                        "%s EXPIRY_EXIT %s filled %s: %s qty=%s "
                        "expiry=%s exit_price=%.2f pnl=%.2f funds=%.2f",
                        mode.upper(),
                        order.side.value,
                        order.order_id,
                        symbol,
                        order.quantity,
                        expiry_state.expiry,
                        order.price,
                        position.realized_pnl,
                        providers.account.get_balance(),
                    )
                else:
                    _order_logger(order)(
                        "%s EXPIRY_EXIT %s order %s: %s qty=%s expiry=%s "
                        "status=%s",
                        mode.upper(),
                        order.side.value,
                        order.order_id,
                        symbol,
                        order.quantity,
                        expiry_state.expiry,
                        order.status.value,
                    )
                continue

        exit_status_key = (symbol, tick.exchange)
        if active_position is None:
            _exit_status_last_logged.pop(exit_status_key, None)
        if (
            str(config["strategy"]).strip().lower() == "mcx_goldpetal_orb"
            and exit_prices is not None
            and active_position is not None
        ):
            _log_exit_status(
                symbol,
                tick.exchange,
                exit_prices[0],
                tick.ltp,
                exit_prices[1],
            )
        trailing_atr = None
        if (
            exit_prices is not None
            and active_position is not None
            and risk.trailing_enabled
            and exit_prices[2] is None
            and (
                (
                    active_position.quantity > 0
                    and tick.ltp >= exit_prices[1]
                )
                or (
                    active_position.quantity < 0
                    and tick.ltp <= exit_prices[1]
                )
            )
        ):
            trailing_atr = _trailing_atr(
                providers,
                risk,
                symbol,
                tick.timestamp,
            )
        exit_result = trades.monitor_exit(
            symbol,
            tick.exchange,
            tick.ltp,
            trailing_atr,
        )
        updated_prices = trades.get_exit_prices(symbol, tick.exchange)
        if trailing_atr is not None and exit_result is None:
            if updated_prices is not None and updated_prices[2] is not None:
                logger.info(
                    "ATR trailing stop activated %s: interval=%s period=%s "
                    "atr=%.2f multiplier=%.2f stop=%.2f",
                    symbol,
                    risk.trailing_atr_interval,
                    risk.trailing_atr_period,
                    trailing_atr,
                    risk.trailing_atr_multiplier,
                    updated_prices[2],
                )
        if exit_result is not None:
            order, reason = exit_result
            if order.status == OrderStatus.FILLED:
                position = trades.get_position(symbol, tick.exchange)
                logger.done(
                    "%s %s %s filled %s: %s qty=%s entry_price=%.2f "
                    "exit_price=%.2f value=%.2f pnl=%.2f funds=%.2f",
                    mode.upper(),
                    reason,
                    order.side.value,
                    order.order_id,
                    symbol,
                    order.quantity,
                    position.average_price,
                    order.price,
                    float(order.price) * order.quantity,
                    position.realized_pnl,
                    providers.account.get_balance(),
                )
                if _is_swing(config) and not trades.has_active_trade(
                    symbol,
                    tick.exchange,
                ):
                    _remove_closed_swing_symbols(
                        providers,
                        symbols,
                        strategies,
                        trades,
                        tick.exchange,
                    )
            else:
                _order_logger(order)(
                    "%s %s %s order %s: %s qty=%s exit_price=%.2f status=%s",
                    mode.upper(),
                    reason,
                    order.side.value,
                    order.order_id,
                    symbol,
                    order.quantity,
                    order.price,
                    order.status.value,
                )
            logger.debug("_process_symbols symbol exit symbol=%s reason=exit_order", symbol)
            continue

        if not allow_entries:
            logger.debug("Strategy skipped symbol=%s reason=intraday_square_off", symbol)
            continue

        if expiry_state.block_entry:
            warning_key = (
                symbol,
                tick.exchange,
                expiry_state.reason or "expiry entry block",
            )
            if warning_key not in _expiry_warnings_logged:
                logger.warning(
                    "Derivative entry blocked for %s: %s expiry=%s cutoff=%s",
                    symbol,
                    expiry_state.reason,
                    expiry_state.expiry,
                    expiry_state.cutoff,
                )
                _expiry_warnings_logged.add(warning_key)
            continue

        active_trade = trades.has_active_trade(symbol, tick.exchange)
        already_entered = symbol in entered
        if active_trade or already_entered:
            logger.debug(
                "Strategy skipped symbol=%s active_trade=%s already_entered=%s",
                symbol,
                active_trade,
                already_entered,
            )
            continue

        strategy = strategies.get(symbol)
        if strategy is None:
            logger.debug("Strategy missing for %s; setup requested", symbol)
            strategy = _setup_strategy(providers, symbol, config)
            if strategy is None:
                logger.debug("_process_symbols symbol exit symbol=%s reason=strategy_not_ready", symbol)
                continue
            strategies[symbol] = strategy

        logger.debug(
            "Calling strategy.on_tick symbol=%s strategy=%s",
            symbol,
            type(strategy).__name__,
        )
        strategy.context.tick = tick
        signal = strategy.on_tick(tick)
        logger.debug(
            "strategy.on_tick returned symbol=%s strategy=%s signal=%r",
            symbol,
            type(strategy).__name__,
            signal,
        )
        if signal is None or signal.signal_type not in {
            SignalType.BUY,
            SignalType.SELL,
        }:
            logger.debug("_process_symbols symbol exit symbol=%s reason=no_entry_signal", symbol)
            continue

        if engine is None:
            SignalValidator.validate(signal)
        else:
            engine.emit(EventType.SIGNAL, signal)
        margin_aware = mode.lower() == "live" and bool(
            getattr(providers.execution, "uses_broker_margin", False)
        )
        if signal.price is None or not risk.can_trade(signal.price, margin_aware):
            logger.debug(
                "Order blocked by risk limits: %s price=%s capital=%s kill_switch=%s trade_count=%s",
                symbol, signal.price, risk.capital, risk.kill_switch, risk.trade_count,
            )
            continue

        order = _place_order(
            trades,
            risk,
            signal,
            position_type,
            margin_aware,
        )
        entered.add(symbol)  # Do not retry confirmed rejection in this session.
        if order.status == OrderStatus.FILLED:
            exit_prices = trades.get_exit_prices(symbol, tick.exchange)
            if exit_prices is None:
                risk.activate_kill_switch()
                logger.error(
                    "Filled entry has no usable fill price or exit levels: %s; new entries blocked",
                    symbol,
                )
                continue
            stop_loss, target, _ = exit_prices
            if str(config["strategy"]).strip().lower() == "mcx_goldpetal_orb":
                logger.debug(
                    "MCX_ORB_GOLDPETAL POSITION OPEN symbol=%s side=%s qty=%s "
                    "entry=%.2f stop_loss=%.2f target=%.2f",
                    symbol,
                    order.side.value,
                    order.quantity,
                    order.price,
                    stop_loss,
                    target,
                )
            logger.done(
                "%s %s filled %s: %s qty=%s entry_price=%.2f value=%.2f "
                "stop_loss=%.2f target=%.2f funds=%.2f",
                mode.upper(),
                order.side.value,
                order.order_id,
                symbol,
                order.quantity,
                order.price,
                float(order.price) * order.quantity,
                stop_loss,
                target,
                providers.account.get_balance(),
            )
        else:
            _order_logger(order)(
                "%s %s order %s: %s qty=%s entry_price=%.2f status=%s funds=%.2f",
                mode.upper(),
                order.side.value,
                order.order_id,
                symbol,
                order.quantity,
                order.price,
                order.status.value,
                providers.account.get_balance(),
            )
        logger.debug("_process_symbols symbol exit symbol=%s order_status=%s", symbol, order.status.value)
    if heartbeat_due:
        logger.info(
            "SWING heartbeat active=%s %s",
            len(symbols),
            " | ".join(heartbeat_parts) if heartbeat_parts else "no symbols",
        )
    logger.debug("_process_symbols exit")


def _run_realtime(
    providers,
    config: dict,
    symbols: list[str],
    trades: TradeManager,
    risk: RiskManager,
    position_type: PositionType,
    recovery: RecoveryResult | None = None,
    persistence: RecoveryManager | None = None,
    state_manager: RecoveryManager | None = None,
    reconnect: ReconnectManager | None = None,
    stop_event: Event | None = None,
    engine: TradingEngine | None = None,
    swing_watchlist_ready: bool = True,
) -> date:
    strategies: dict[str, Strategy] | None = None
    blocked = set(recovery.blocked_symbols) if recovery else set()
    entered = set(recovery.entered_symbols) | blocked if recovery else set()
    trading_date = (
        recovery.trading_date
        if recovery is not None
        else providers.calendar_session.now().date()
    )
    loop_sleep = float(config["engine"]["loop_sleep_s"])
    loop_count = 0
    swing_run = _is_swing(config)
    market_closed_logged = False
    last_watchlist_date: date | None = None
    logger.debug(
        "_run_realtime entry symbols=%s trading_date=%s blocked=%s entered=%s loop_sleep=%s",
        symbols,
        trading_date,
        sorted(blocked),
        sorted(entered),
        loop_sleep,
    )

    while stop_event is None or not stop_event.is_set():
        loop_count += 1
        now = providers.calendar_session.now()
        swing_close = providers.calendar_session.daily_market_end(now) if swing_run else None
        if swing_close is not None and now >= swing_close:
            logger.info("Configured market_end reached at %s; stopping Swing runner", now)
            break
        market_open = providers.calendar_session.is_market_open(now)
        logger.debug(
            "_run_realtime loop=%s now=%s market_open=%s strategies=%s entered=%s blocked=%s",
            loop_count,
            now,
            market_open,
            sorted(strategies or {}),
            sorted(entered),
            sorted(blocked),
        )
        if config["session"]["only_market_hours"] and not market_open:
            next_open = providers.calendar_session.next_open(now)
            startup_wait = _startup_wait_seconds(
                providers.calendar_session, config, now
            )
            if startup_wait is not None:
                if not market_closed_logged:
                    logger.info(
                        "Pre-market startup at %s; waiting for market open at %s",
                        now,
                        next_open,
                    )
                    market_closed_logged = True
                wait_seconds = min(60.0, max(1.0, startup_wait))
                if stop_event is None:
                    sleep(wait_seconds)
                else:
                    stop_event.wait(wait_seconds)
                continue
            logger.info(
                "Market is closed at %s; next open is %s. Exiting realtime runner.",
                now,
                next_open,
            )
            break
        market_closed_logged = False

        if now.date() != trading_date and market_open:
            for strategy in (strategies or {}).values():
                strategy.on_market_close()
            risk.reset_daily_state()
            entered = set(blocked)
            strategies = None
            trading_date = now.date()
            logger.debug("_run_realtime new trading day=%s", trading_date)

        try:
            if swing_run and swing_watchlist_ready and market_open and last_watchlist_date != now.date():
                try:
                    _reload_swing_symbols(
                        providers,
                        config,
                        symbols,
                        trades,
                        now.date(),
                    )
                except (OSError, ValueError) as exc:
                    swing_watchlist_ready = False
                    risk.activate_kill_switch()
                    logger.error(
                        "Swing watchlist reload rejected; new entries disabled and "
                        "current symbols kept: %s",
                        exc,
                    )
                else:
                    strategies = None
                    last_watchlist_date = now.date()

            if strategies is None:
                logger.debug("_run_realtime setting up strategies")
                strategies = (
                    {}
                    if swing_run and not swing_watchlist_ready
                    else _setup_strategies(providers, symbols, config)
                )
                logger.debug("_run_realtime strategies ready=%s", sorted(strategies))

            if not config["session"]["only_market_hours"] or market_open:
                balance = providers.account.get_balance()
                logger.debug("_run_realtime balance=%s", balance)
                risk.update(balance)
                _reconcile_orders(trades, entered)
                if swing_run:
                    if swing_watchlist_ready:
                        entered.update(_consume_filled_swing_entries(
                            config, trades, risk, persistence, trading_date,
                        ))
                    _remove_closed_swing_symbols(
                        providers,
                        symbols,
                        strategies,
                        trades,
                        config["market"]["exchange"],
                    )
                allow_entries = not _square_off_if_due(
                    providers,
                    trades,
                    position_type,
                    now,
                )
                _process_symbols(
                    providers,
                    symbols,
                    strategies,
                    trades,
                    risk,
                    entered,
                    position_type,
                    config,
                    engine,
                    allow_entries and swing_watchlist_ready,
                )
                if swing_run and swing_watchlist_ready:
                    entered.update(_consume_filled_swing_entries(
                        config, trades, risk, persistence, trading_date,
                    ))
                _save_state(persistence, risk, trading_date)
        except SwingWatchlistError as exc:
            swing_watchlist_ready = False
            strategies = {}
            risk.activate_kill_switch()
            logger.error("Swing strategy setup failed; entries disabled, exit monitoring continues: %s", exc)
            _save_state(persistence, risk, trading_date)
            continue
        except BrokerError as exc:
            logger.debug("_run_realtime broker error=%s", type(exc).__name__)
            if reconnect is None or state_manager is None:
                raise
            uncertain_write = isinstance(exc, BrokerWriteUncertainError)
            try:
                reconciled = reconnect.recover(
                    exc,
                    lambda: state_manager.reconcile(trading_date),
                )
            except ReconnectStopped:
                logger.done("Broker recovery stopped by shutdown request")
                break
            except BrokerAuthenticationError:
                risk.activate_kill_switch()
                _save_state(persistence, risk, trading_date)
                logger.error(
                    "Broker authentication recovery exhausted; safe shutdown started"
                )
                break

            blocked.update(reconciled.blocked_symbols)
            entered = set(reconciled.entered_symbols) | blocked
            strategies = None
            if swing_run:
                _remove_closed_swing_symbols(
                    providers,
                    symbols,
                    strategies,
                    trades,
                    config["market"]["exchange"],
                )
                if swing_watchlist_ready:
                    entered.update(_consume_filled_swing_entries(
                        config, trades, risk, persistence, trading_date,
                    ))
            _save_state(persistence, risk, trading_date)
            logger.debug(
                "_run_realtime recovery completed blocked=%s entered=%s",
                sorted(blocked),
                sorted(entered),
            )
            if uncertain_write:
                risk.activate_kill_switch()
                _save_state(persistence, risk, trading_date)
                logger.error(
                    "Broker write result remains uncertain; state reconciled and "
                    "safe shutdown started"
                )
                break
            continue

        wait_seconds = loop_sleep
        if swing_close is not None:
            wait_seconds = min(
                wait_seconds,
                max(0.0, (swing_close - providers.calendar_session.now()).total_seconds()),
            )
        if stop_event is None:
            sleep(wait_seconds)
        else:
            stop_event.wait(wait_seconds)
    logger.debug("_run_realtime exit trading_date=%s loops=%s", trading_date, loop_count)
    return trading_date


def _run_historical(
    providers,
    config: dict,
    symbols: list[str],
    trades: TradeManager,
    risk: RiskManager,
    position_type: PositionType,
    persistence: RecoveryManager | None = None,
    engine: TradingEngine | None = None,
) -> date | None:
    logger.debug("_run_historical entry symbols=%s", symbols)
    timestamps = providers.market_data.timestamps()
    strategies: dict[str, Strategy] = {}
    entered: set[str] = set()
    trading_date = None
    last_processed_at = None

    for value in timestamps:
        logger.debug("_run_historical loop timestamp=%s", value)
        providers.calendar_session.wait_until(value)
        providers.calendar_session.update_time(value)
        providers.market_data.update_time(value)
        value = providers.calendar_session.now()
        last_processed_at = value

        if trading_date != value.date():
            for strategy in strategies.values():
                strategy.on_market_close()
            if trading_date is not None:
                risk.reset_daily_state()
            entered.clear()
            strategies = _setup_strategies(providers, symbols, config)
            trading_date = value.date()

        if config["session"]["only_market_hours"]:
            if not providers.calendar_session.is_market_open(value):
                continue
        _reconcile_orders(trades, entered)
        if _is_swing(config):
            _remove_closed_swing_symbols(
                providers,
                symbols,
                strategies,
                trades,
                config["market"]["exchange"],
            )
        risk.update(providers.account.get_balance())
        allow_entries = not _square_off_if_due(
            providers,
            trades,
            position_type,
            value,
        )
        _process_symbols(
            providers,
            symbols,
            strategies,
            trades,
            risk,
            entered,
            position_type,
            config,
            engine,
            allow_entries,
        )
    if trading_date is not None:
        _save_state(persistence, risk, trading_date, last_processed_at)
    logger.debug("_run_historical exit trading_date=%s", trading_date)
    return trading_date


def _run_providers(
    providers,
    config: dict,
    stop_event: Event | None = None,
) -> None:
    mode = config["mode"].lower()
    risk = RiskManager(config)
    trades = TradeManager(providers.execution, risk)
    swing_watchlist_ready = True
    try:
        symbols = _configured_symbols(config, import_pending=True)
    except (OSError, ValueError) as exc:
        if not _is_swing(config):
            raise
        symbols = []
        swing_watchlist_ready = False
        logger.critical(
            "Swing watchlist unavailable at startup: %s; new entries disabled. "
            "Recovery and exit monitoring will continue; restore the CSV and restart.",
            exc,
        )
    logger.debug("_run_providers entry mode=%s symbols=%s", mode, symbols)
    dispatcher = EventDispatcher()
    dispatcher.register(EventType.SIGNAL, lambda event: SignalValidator.validate(event.data))
    engine = TradingEngine(
        providers,
        dispatcher,
        loop_sleep_s=float(config["engine"]["loop_sleep_s"]),
        risk_manager=risk,
    )
    state_manager = RecoveryManager(
        config,
        trades,
        risk,
        providers.account,
        providers.execution,
    )
    persistence = state_manager if config["persistence"]["enabled"] else None
    reconnect = (
        ReconnectManager(
            providers.broker_session,
            providers.market_data,
            symbols,
            config["reconnect"],
            stop_event,
        )
        if mode in {"live", "paper"}
        and config["reconnect"]["enabled"]
        and providers.broker_session is not None
        else None
    )
    position_type = PositionType(
        config["trade"].get("position_type", "POSITIONAL").upper()
    )

    runtime_date = (
        date.min
        if mode in {"backtest", "replay"}
        else providers.calendar_session.now().date()
    )
    persistence_ready = False
    try:
        if (
            mode in {"live", "paper"}
            and config["session"]["only_market_hours"]
        ):
            now = providers.calendar_session.now()
            if not providers.calendar_session.is_market_open(now):
                next_open = providers.calendar_session.next_open(now)
                if _startup_wait_seconds(providers.calendar_session, config, now) is None:
                    logger.warning(
                        "Market is closed at %s; next open is %s. Provider setup skipped.",
                        now,
                        next_open,
                    )
                    return
                logger.info(
                    "Pre-market startup at %s; providers will wait for market open at %s",
                    now,
                    next_open,
                )

        startup_reconnected = False
        try:
            logger.debug("_run_providers connecting market data")
            providers.market_data.connect()
            logger.debug("_run_providers connecting account")
            providers.account.connect()
            recovery = (
                persistence.recover(runtime_date)
                if persistence is not None
                else RecoveryResult(runtime_date)
            )
            logger.debug(
                "_run_providers recovery complete entered=%s blocked=%s",
                sorted(recovery.entered_symbols),
                sorted(recovery.blocked_symbols),
            )
            if _is_swing(config):
                symbols[:] = sorted(set(symbols) | set(recovery.entered_symbols))
            providers.market_data.subscribe(symbols)
            logger.debug("_run_providers subscribed symbols=%s", symbols)
        except BrokerError as exc:
            logger.debug("_run_providers startup broker error=%s", type(exc).__name__)
            if reconnect is None:
                raise
            try:
                recovery = reconnect.recover(
                    exc,
                    lambda: (
                        persistence.recover(runtime_date)
                        if persistence is not None
                        else state_manager.reconcile(runtime_date)
                    ),
                )
            except ReconnectStopped:
                logger.done("Broker startup recovery stopped by shutdown request")
                return
            except BrokerAuthenticationError:
                risk.activate_kill_switch()
                logger.error(
                    "Broker authentication recovery exhausted before state recovery; "
                    "startup stopped without replacing saved state"
                )
                return
            startup_reconnected = True
        if startup_reconnected and _is_swing(config):
            recovered_symbols = sorted(
                set(recovery.entered_symbols) - set(symbols)
            )
            if recovered_symbols:
                providers.market_data.subscribe(recovered_symbols)
                symbols[:] = sorted(set(symbols) | set(recovered_symbols))
        if not swing_watchlist_ready:
            risk.activate_kill_switch()
            logger.warning(
                "Swing entries remain disabled for this run; recovered positions "
                "stay subscribed for exit protection"
            )
        persistence_ready = persistence is not None
        if _is_swing(config) and swing_watchlist_ready:
            _consume_filled_swing_entries(
                config, trades, risk, persistence, runtime_date,
            )
        if mode in {"backtest", "replay"}:
            logger.debug("_run_providers entering historical runner")
            runtime_date = _run_historical(
                providers,
                config,
                symbols,
                trades,
                risk,
                position_type,
                persistence,
                engine,
            )
        else:
            logger.debug("_run_providers entering realtime runner")
            runtime_date = _run_realtime(
                providers,
                config,
                symbols,
                trades,
                risk,
                position_type,
                recovery,
                persistence,
                state_manager,
                reconnect,
                stop_event,
                engine,
                swing_watchlist_ready,
            )
    finally:
        logger.debug("_run_providers shutdown entry runtime_date=%s", runtime_date)
        if (
            persistence_ready
            and runtime_date is not None
            and mode not in {"backtest", "replay"}
        ):
            _save_state(persistence, risk, runtime_date)
        with suppress(Exception):
            providers.market_data.unsubscribe(symbols)
        with suppress(Exception):
            providers.account.disconnect()
        with suppress(Exception):
            providers.market_data.disconnect()
        if providers.broker_session is not None:
            with suppress(Exception):
                providers.broker_session.logout()
        logger.done("AutoTick provider shutdown completed")
        logger.debug("_run_providers exit")


def main(config_path: str | Path | None = None) -> None:
    print("..... main start .....")
    try:
        if config_path is None:
            args = _parse_args()
            config_path = args.config
        config_path = Path(config_path).expanduser().resolve()
        config = load_config(config_path)
        logging_config = config["logging"]
        configure_logging(
            level=logging_config["level"],
            log_file=logging_config["log_file"],
            file=logging_config["enabled"],
            timestamp=logging_config["timestamp"],
        )

        mode = config["mode"].lower()
        logger.debug(
            "main entry config=%s strategy=%s",
            config_path,
            config["strategy"],
        )
        logger.done("Configuration loaded from %s", config_path)
        logger.info("Starting mode=%s", mode.upper())

        logger.debug("main creating providers mode=%s", mode)
        providers = ProviderFactory.create_bundle(mode, config)
        logger.debug(
            "main providers created market_data=%s account=%s execution=%s",
            type(providers.market_data).__name__,
            type(providers.account).__name__,
            type(providers.execution).__name__,
        )
        try:
            _run_providers(providers, config)
        finally:
            if mode in {"live", "paper"}:
                with suppress(Exception):
                    ProviderFactory.close_broker_session(config["broker"])
    except KeyboardInterrupt:
        logger.done("AutoTick stopped by user")
    except Exception:
        logger.exception("AutoTick runner failed")
        raise
    finally:
        logger.debug("main exit")
        print("..... main   end .....")


if __name__ == "__main__":
    main()

