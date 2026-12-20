# -*- coding: utf-8 -*-
"""
Created on Mon Aug 24 22:07:58 2026

@author: ashwe
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from uuid import uuid4

from autotick.engine.risk_manager import RiskManager
from autotick.interfaces.execution import ExecutionProvider
from autotick.models.order import Order, OrderIntent, OrderSide, OrderStatus
from autotick.models.position import Position, PositionStatus, PositionType
from autotick.models.trade import Trade
from autotick.reports import AuditTrail, ReportManager
from autotick.utils.logger import get_logger

logger = get_logger(__name__)


@dataclass(slots=True)
class _ExitLevels:
    stop_loss: float
    target: float
    highest_price: float
    trailing_stop: float | None = None
    trailing_atr: float | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Summarize startup differences requiring runner action."""

    changed_orders: int = 0
    closed_positions: int = 0
    unknown_orders: int = 0
    unknown_positions: int = 0
    unresolved_orders: int = 0
    blocked_symbols: frozenset[str] = frozenset()


class TradeManager:
    """Own normalized order and position lifecycle."""

    _TRANSITIONS = {
        OrderStatus.NEW: {OrderStatus.VALIDATED},
        OrderStatus.VALIDATED: {OrderStatus.SUBMITTED, OrderStatus.REJECTED},
        OrderStatus.SUBMITTED: {
            OrderStatus.OPEN,
            OrderStatus.PARTIAL,
            OrderStatus.FILLED,
            OrderStatus.REJECTED,
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
        },
        OrderStatus.OPEN: {
            OrderStatus.REJECTED,
            OrderStatus.PARTIAL,
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
        },
        OrderStatus.PARTIAL: {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
        },
    }

    def __init__(
        self,
        execution: ExecutionProvider,
        risk_manager: RiskManager | None = None,
    ) -> None:
        self.execution = execution
        self.risk_manager = risk_manager
        self._reporter = (
            ReportManager(risk_manager.config, execution)
            if risk_manager is not None
            else None
        )
        self._audit = (
            AuditTrail(risk_manager.config, execution)
            if risk_manager is not None
            else None
        )
        self._orders: dict[str, Order] = {}
        self._positions: dict[tuple[str, str], Position] = {}
        self._trades: dict[str, Trade] = {}
        self._exit_levels: dict[tuple[str, str], _ExitLevels] = {}

    def create_order(self, order: Order) -> Order:
        validated = self.update_order_state(order, OrderStatus.VALIDATED)
        original_id = validated.order_id
        provider_order = self.execution.place_order(replace(validated))
        if provider_order.status == OrderStatus.REJECTED:
            if provider_order.order_id != original_id:
                self._orders.pop(original_id, None)
            return self.update_order_state(
                replace(provider_order, status=OrderStatus.VALIDATED),
                OrderStatus.REJECTED,
            )
        if provider_order.order_id != original_id:
            self._orders.pop(original_id, None)
        submitted = self.update_order_state(
            replace(
                provider_order,
                status=OrderStatus.VALIDATED,
                filled_quantity=None,
            ),
            OrderStatus.SUBMITTED,
        )
        if provider_order.status == OrderStatus.SUBMITTED:
            return submitted
        return self.update_order_state(
            replace(submitted, filled_quantity=provider_order.filled_quantity),
            provider_order.status,
        )

    def track_order(self, order: Order) -> None:
        if order.order_id:
            self._orders[order.order_id] = order

    def modify_order(self, order: Order) -> Order:
        if order.order_id not in self._orders:
            raise KeyError(f"Unknown order_id: {order.order_id}")
        updated = self.execution.modify_order(order)
        updated.status = self._orders[order.order_id].status
        self.track_order(updated)
        return updated

    def cancel_order(self, order_id: str) -> bool:
        if order_id not in self._orders:
            return False
        cancelled = self.execution.cancel_order(order_id)
        if cancelled:
            self.update_order_state(self._orders[order_id], OrderStatus.CANCELLED)
        return cancelled

    def update_order_state(self, order: Order, status: OrderStatus) -> Order:
        current = self._orders.get(order.order_id, order)
        previous_filled = self._filled_quantity(current)
        filled_quantity = self._filled_quantity(order, status)
        changed_fill = filled_quantity > previous_filled
        if current.status == status and not changed_fill:
            return current
        if current.status != status and status not in self._TRANSITIONS.get(current.status, set()):
            raise ValueError(f"Invalid order transition: {current.status} -> {status}")
        updated = replace(
            order,
            status=status,
            status_updated_at=order.status_updated_at or datetime.now(),
            filled_quantity=filled_quantity or None,
        )
        self.track_order(updated)
        if self._audit is not None:
            self._audit.record_order(updated)
        if status == OrderStatus.FILLED:
            self._record_trade(updated)
        if changed_fill:
            if updated.intent == OrderIntent.ENTRY:
                if previous_filled == 0 and self.risk_manager is not None:
                    self.risk_manager.record_entry()
                self._apply_entry_fill(updated, filled_quantity - previous_filled)
            else:
                self._apply_exit_fill(updated, filled_quantity - previous_filled)
        if (
            updated.intent == OrderIntent.EXIT
            and status in {
                OrderStatus.REJECTED,
                OrderStatus.CANCELLED,
                OrderStatus.EXPIRED,
            }
        ):
            key = (updated.symbol, updated.exchange)
            position = self._positions.get(key)
            if position is not None and position.status == PositionStatus.EXIT_PENDING:
                self._positions[key] = replace(position, status=PositionStatus.OPEN)
        return updated

    def get_order(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def get_orders(self) -> list[Order]:
        return list(self._orders.values())

    def export_state(self) -> dict:
        """Return managed state for persistence."""
        return {
            "orders": self.get_orders(),
            "positions": self.get_positions(),
            "trades": self.get_trades(),
            "exit_levels": [
                {
                    "symbol": symbol,
                    "exchange": exchange,
                    "stop_loss": levels.stop_loss,
                    "target": levels.target,
                    "highest_price": levels.highest_price,
                    "trailing_stop": levels.trailing_stop,
                    "trailing_atr": levels.trailing_atr,
                }
                for (symbol, exchange), levels in self._exit_levels.items()
            ],
        }

    def restore_state(
        self,
        orders: list[Order],
        positions: list[Position],
        trades: list[Trade],
        exit_levels: list[dict],
    ) -> None:
        """Replace managed state from one validated snapshot."""
        self._orders = {order.order_id: order for order in orders}
        self._positions = {
            self._position_key(position): position for position in positions
        }
        self._trades = {trade.trade_id: trade for trade in trades}
        self._exit_levels = {
            (item["symbol"], item["exchange"]): _ExitLevels(
                stop_loss=float(item["stop_loss"]),
                target=float(item["target"]),
                highest_price=float(item["highest_price"]),
                trailing_stop=(
                    float(item["trailing_stop"])
                    if item.get("trailing_stop") is not None
                    else None
                ),
                trailing_atr=(
                    float(item["trailing_atr"])
                    if item.get("trailing_atr") is not None
                    else None
                ),
            )
            for item in exit_levels
        }

    def entered_symbols(self, trading_date: date) -> set[str]:
        """Return symbols entered or pending on one trading day."""
        active = {
            position.symbol
            for position in self._positions.values()
            if position.quantity != 0
            and position.status in {
                PositionStatus.OPEN,
                PositionStatus.EXIT_PENDING,
            }
        }
        return active | {
            order.symbol
            for order in self._orders.values()
            if order.intent == OrderIntent.ENTRY
            and order.status
            in {
                OrderStatus.SUBMITTED,
                OrderStatus.OPEN,
                OrderStatus.PARTIAL,
                OrderStatus.FILLED,
            }
            and order.status_updated_at is not None
            and order.status_updated_at.date() == trading_date
        }

    def get_position(self, symbol: str, exchange: str) -> Position | None:
        return self._positions.get((symbol, exchange))

    def get_exit_prices(
        self,
        symbol: str,
        exchange: str,
    ) -> tuple[float, float, float | None] | None:
        levels = self._exit_levels.get((symbol, exchange))
        if levels is None:
            return None
        return levels.stop_loss, levels.target, levels.trailing_stop

    def has_active_trade(self, symbol: str, exchange: str) -> bool:
        position = self._positions.get((symbol, exchange))
        if position is not None and position.status in {
            PositionStatus.OPEN,
            PositionStatus.EXIT_PENDING,
        }:
            return True
        return any(
            order.symbol == symbol
            and order.exchange == exchange
            and order.intent == OrderIntent.ENTRY
            and order.status in {
                OrderStatus.SUBMITTED,
                OrderStatus.OPEN,
                OrderStatus.PARTIAL,
            }
            for order in self._orders.values()
        )

    def reconcile_orders(self) -> list[Order]:
        pending = {
            order_id: order
            for order_id, order in self._orders.items()
            if order.status in {
                OrderStatus.SUBMITTED,
                OrderStatus.OPEN,
                OrderStatus.PARTIAL,
            }
        }
        if not pending:
            return []

        changed = []
        for broker_order in self.execution.get_orders():
            current = pending.get(broker_order.order_id)
            if current is None:
                continue
            if current.status == broker_order.status and self._filled_quantity(broker_order) <= self._filled_quantity(current):
                continue
            price = broker_order.price or current.price
            changed.append(
                self.update_order_state(
                    replace(
                        current,
                        price=price,
                        filled_quantity=broker_order.filled_quantity,
                    ),
                    broker_order.status,
                )
            )
        return changed

    def monitor_exit(
        self,
        symbol: str,
        exchange: str,
        price: float,
        trailing_atr: float | None = None,
    ) -> tuple[Order, str] | None:
        """Submit an exit when fixed or trailing protection is hit."""
        key = (symbol, exchange)
        position = self._positions.get(key)
        levels = self._exit_levels.get(key)
        if (
            price <= 0
            or position is None
            or position.status != PositionStatus.OPEN
            or levels is None
            or self.risk_manager is None
        ):
            return None

        is_long = position.quantity > 0
        entry_side = OrderSide.BUY if is_long else OrderSide.SELL
        reason = None
        if (is_long and price <= levels.stop_loss) or (
            not is_long and price >= levels.stop_loss
        ):
            reason = "STOP_LOSS"
        elif levels.trailing_stop is not None:
            improved = (
                price > levels.highest_price
                if is_long
                else price < levels.highest_price
            )
            if improved:
                levels.highest_price = price
                if levels.trailing_atr is not None:
                    candidate = self.risk_manager.trailing_stop(
                        price,
                        levels.trailing_atr,
                        entry_side,
                    )
                    updated_stop = (
                        max(levels.trailing_stop, candidate)
                        if is_long
                        else min(levels.trailing_stop, candidate)
                    )
                    if updated_stop != levels.trailing_stop:
                        logger.debug(
                            "Updated TSL %.2f to %.2f",
                            levels.trailing_stop,
                            updated_stop,
                        )
                        levels.trailing_stop = updated_stop
            if (is_long and price <= levels.trailing_stop) or (
                not is_long and price >= levels.trailing_stop
            ):
                reason = "TRAILING_STOP"
        elif (is_long and price >= levels.target) or (
            not is_long and price <= levels.target
        ):
            if self.risk_manager.trailing_enabled and trailing_atr is not None:
                levels.highest_price = (
                    max(levels.highest_price, price)
                    if is_long
                    else min(levels.highest_price, price)
                )
                levels.trailing_atr = trailing_atr
                candidate = self.risk_manager.trailing_stop(
                    levels.highest_price,
                    trailing_atr,
                    entry_side,
                )
                levels.trailing_stop = (
                    max(levels.stop_loss, candidate)
                    if is_long
                    else min(levels.stop_loss, candidate)
                )
                return None
            if self.risk_manager.trailing_enabled and self.risk_manager.target_pct == 0:
                return None
            reason = "TARGET"

        if reason is None:
            return None
        return self._submit_exit(position, price), reason

    def exit_for_expiry(
        self,
        symbol: str,
        exchange: str,
        price: float,
        expiry: date,
        cutoff: datetime,
    ) -> Order | None:
        """Submit one market exit for an open derivative position."""
        position = self._positions.get((symbol, exchange))
        if position is None or position.status != PositionStatus.OPEN:
            return None
        order = self._submit_exit(position, price)
        if self._audit is not None:
            self._audit.record_expiry_exit(order, expiry, cutoff)
        return order

    @staticmethod
    def _filled_quantity(order: Order, status: OrderStatus | None = None) -> int:
        state = status or order.status
        if state == OrderStatus.FILLED:
            return order.quantity
        return max(0, min(order.quantity, int(order.filled_quantity or 0)))

    def _apply_entry_fill(self, order: Order, quantity: int) -> None:
        price = float(order.price or 0)
        if price <= 0 or quantity <= 0:
            return
        key = (order.symbol, order.exchange)
        signed_quantity = quantity if order.side == OrderSide.BUY else -quantity
        existing = self._positions.get(key)
        if existing is not None and existing.quantity:
            if existing.quantity * signed_quantity < 0:
                raise ValueError("Entry fill direction conflicts with open position")
            total_quantity = existing.quantity + signed_quantity
            average_price = (
                existing.average_price * abs(existing.quantity) + price * quantity
            ) / abs(total_quantity)
            position = self.update_position(
                replace(
                    existing,
                    quantity=total_quantity,
                    average_price=average_price,
                    position_type=order.position_type,
                )
            )
        else:
            position = self.open_position(
                Position(
                    symbol=order.symbol,
                    exchange=order.exchange,
                    quantity=signed_quantity,
                    average_price=price,
                    position_type=order.position_type,
                )
            )
        if self.risk_manager is not None and key not in self._exit_levels:
            levels = _ExitLevels(
                stop_loss=self.risk_manager.stop_loss(price, order.side),
                target=self.risk_manager.target(price, order.side),
                highest_price=price,
            )
            self._exit_levels[key] = levels
            logger.debug(
                "Entry levels %s: entry_price=%.2f stop_loss=%.2f target=%.2f",
                order.symbol,
                price,
                levels.stop_loss,
                levels.target,
            )

    def _apply_exit_fill(self, order: Order, quantity: int) -> None:
        key = (order.symbol, order.exchange)
        position = self._positions.get(key)
        if position is None or order.price is None or quantity <= 0:
            return
        if abs(position.quantity) < quantity:
            raise ValueError("Exit fill exceeds open position quantity")
        direction = 1 if position.quantity > 0 else -1
        pnl = (float(order.price) - position.average_price) * quantity * direction
        remaining = position.quantity - quantity * direction
        closed = remaining == 0
        self._positions[key] = replace(
            position,
            quantity=remaining,
            realized_pnl=position.realized_pnl + pnl,
            unrealized_pnl=0.0,
            status=PositionStatus.CLOSED if closed else PositionStatus.EXIT_PENDING,
        )
        if self.risk_manager is not None:
            self.risk_manager.record_realized_pnl(pnl)
        if closed:
            self._exit_levels.pop(key, None)
            self._report_completed_trade(order, pnl)

    def _report_completed_trade(self, exit_order: Order, pnl: float) -> None:
        if self._reporter is None:
            return
        exit_trade = next(
            (trade for trade in self._trades.values() if trade.order_id == exit_order.order_id),
            None,
        )
        entry_orders = [
            order
            for order in self._orders.values()
            if order.symbol == exit_order.symbol
            and order.exchange == exit_order.exchange
            and order.intent == OrderIntent.ENTRY
            and order.status == OrderStatus.FILLED
            and order.status_updated_at is not None
            and exit_order.status_updated_at is not None
            and order.status_updated_at <= exit_order.status_updated_at
        ]
        if exit_trade is None or not entry_orders:
            return
        entry_order = max(entry_orders, key=lambda item: item.status_updated_at)
        entry_trade = next(
            (trade for trade in self._trades.values() if trade.order_id == entry_order.order_id),
            None,
        )
        if entry_trade is not None:
            self._reporter.record(entry_trade, exit_trade, pnl)

    def _record_trade(self, order: Order) -> None:
        trade = Trade(
            trade_id=str(uuid4()),
            order_id=order.order_id,
            symbol=order.symbol,
            exchange=order.exchange,
            side=order.side,
            quantity=order.quantity,
            price=float(order.price or 0.0),
            timestamp=order.status_updated_at or datetime.now(),
        )
        self._trades[trade.trade_id] = trade

    def _submit_exit(self, position: Position, price: float) -> Order:
        order = self.create_order(
            Order(
                order_id=str(uuid4()),
                symbol=position.symbol,
                exchange=position.exchange,
                side=OrderSide.SELL if position.quantity > 0 else OrderSide.BUY,
                quantity=abs(position.quantity),
                price=price,
                intent=OrderIntent.EXIT,
                position_type=position.position_type,
            )
        )
        if order.status in {
            OrderStatus.SUBMITTED,
            OrderStatus.OPEN,
            OrderStatus.PARTIAL,
        }:
            key = self._position_key(position)
            current = self._positions.get(key)
            if current is not None and current.quantity:
                self._positions[key] = replace(current, status=PositionStatus.EXIT_PENDING)
        return order

    @staticmethod
    def _position_key(position: Position) -> tuple[str, str]:
        return position.symbol, position.exchange

    def open_position(self, position: Position) -> Position:
        opened = replace(position, status=PositionStatus.OPEN)
        self._positions[self._position_key(opened)] = opened
        return opened

    def update_position(self, position: Position) -> Position:
        if position.quantity == 0:
            position = replace(position, unrealized_pnl=0.0, status=PositionStatus.CLOSED)
        else:
            position = replace(position, status=PositionStatus.OPEN)
        self._positions[self._position_key(position)] = position
        return position

    def close_position(self, symbol: str, exchange: str) -> Position:
        key = (symbol, exchange)
        position = self._positions.get(key)
        if position is None:
            raise KeyError(f"Unknown position: {symbol}:{exchange}")
        closed = replace(position, quantity=0, unrealized_pnl=0.0, status=PositionStatus.CLOSED)
        self._positions[key] = closed
        self._exit_levels.pop(key, None)
        return closed

    def square_off_intraday(self) -> list[Order]:
        """Submit exit orders only for open intraday positions."""
        orders = []
        for key, position in list(self._positions.items()):
            if (
                position.quantity == 0
                or position.position_type != PositionType.INTRADAY
                or position.status != PositionStatus.OPEN
            ):
                continue
            order = self.create_order(Order(
                order_id=str(uuid4()),
                symbol=position.symbol,
                exchange=position.exchange,
                side=OrderSide.SELL if position.quantity > 0 else OrderSide.BUY,
                quantity=abs(position.quantity),
                intent=OrderIntent.EXIT,
                position_type=position.position_type,
            ))
            if order.status in {
                OrderStatus.SUBMITTED,
                OrderStatus.OPEN,
                OrderStatus.PARTIAL,
            }:
                current = self._positions.get(key)
                if current is not None and current.quantity:
                    self._positions[key] = replace(
                        current,
                        status=PositionStatus.EXIT_PENDING,
                    )
            orders.append(order)
        return orders

    def get_positions(self) -> list[Position]:
        return list(self._positions.values())

    def get_trades(self) -> list[Trade]:
        return list(self._trades.values())

    def realized_pnl(self) -> float:
        return sum(position.realized_pnl for position in self._positions.values())

    def unrealized_pnl(self) -> float:
        return sum(position.unrealized_pnl for position in self._positions.values())

    def total_exposure(self) -> float:
        return sum(abs(position.quantity * position.average_price) for position in self._positions.values())

    def reconcile_startup(self, trading_date: date) -> ReconciliationResult:
        """Reconcile only known AutoTick records against provider truth."""
        provider_orders = {
            order.order_id: order
            for order in self.execution.get_orders()
            if order.order_id
        }
        known_ids = set(self._orders)
        unknown_order_ids = set(provider_orders) - known_ids
        unknown_orders = len(unknown_order_ids)
        changed_orders = 0
        unresolved_orders = 0
        pending_statuses = {
            OrderStatus.SUBMITTED,
            OrderStatus.OPEN,
            OrderStatus.PARTIAL,
        }

        for order_id, current in list(self._orders.items()):
            if current.status not in pending_statuses:
                continue
            provider_order = provider_orders.get(order_id)
            if provider_order is None:
                updated_at = current.status_updated_at
                if updated_at is not None and updated_at.date() < trading_date:
                    self.update_order_state(current, OrderStatus.EXPIRED)
                    changed_orders += 1
                else:
                    unresolved_orders += 1
                continue
            if provider_order.status == current.status:
                continue
            if provider_order.status in self._TRANSITIONS.get(current.status, set()):
                self.update_order_state(
                    replace(
                        current,
                        price=provider_order.price or current.price,
                        filled_quantity=provider_order.filled_quantity,
                    ),
                    provider_order.status,
                )
                changed_orders += 1
            else:
                unresolved_orders += 1

        provider_positions: dict[tuple[str, str], Position] = {}
        for position in self.execution.get_positions():
            if position.quantity != 0:
                provider_positions[self._position_key(position)] = position
        for position in self.execution.get_holdings():
            if position.quantity != 0:
                provider_positions.setdefault(self._position_key(position), position)

        managed_keys = {
            key
            for key, position in self._positions.items()
            if position.quantity != 0
            and position.status in {
                PositionStatus.OPEN,
                PositionStatus.EXIT_PENDING,
            }
        }
        unknown_position_keys = set(provider_positions) - managed_keys
        unknown_positions = len(unknown_position_keys)
        closed_positions = 0
        for key in managed_keys:
            saved = self._positions[key]
            provider_position = provider_positions.get(key)
            if provider_position is None:
                self.close_position(*key)
                self._exit_levels.pop(key, None)
                closed_positions += 1
                continue
            status = (
                PositionStatus.EXIT_PENDING
                if saved.status == PositionStatus.EXIT_PENDING
                else PositionStatus.OPEN
            )
            self._positions[key] = replace(provider_position, status=status)

        broker_trades = [
            trade
            for trade in self.execution.get_trades()
            if trade.order_id in known_ids
        ]
        broker_order_ids = {trade.order_id for trade in broker_trades}
        self._trades = {
            trade_id: trade
            for trade_id, trade in self._trades.items()
            if trade.order_id not in broker_order_ids
        }
        self._trades.update({trade.trade_id: trade for trade in broker_trades})

        blocking_order_statuses = {
            OrderStatus.SUBMITTED,
            OrderStatus.OPEN,
            OrderStatus.PARTIAL,
            OrderStatus.FILLED,
        }
        blocked_order_symbols = {
            provider_orders[order_id].symbol
            for order_id in unknown_order_ids
            if provider_orders[order_id].status in blocking_order_statuses
        }
        return ReconciliationResult(
            changed_orders=changed_orders,
            closed_positions=closed_positions,
            unknown_orders=unknown_orders,
            unknown_positions=unknown_positions,
            unresolved_orders=unresolved_orders,
            blocked_symbols=frozenset(
                blocked_order_symbols
                | {symbol for symbol, _ in unknown_position_keys}
            ),
        )
