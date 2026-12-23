from __future__ import annotations

from abc import ABC, abstractmethod

from autotick.models.order import Order
from autotick.models.position import Position
from autotick.models.trade import Trade


class ExecutionProvider(ABC):
    """Template contract for order execution providers."""

    @abstractmethod
    def place_order(self, order: Order) -> Order:
        """Submit an order and return its normalized state."""

    @abstractmethod
    def modify_order(self, order: Order) -> Order:
        """Modify an existing order."""

    @abstractmethod
    def cancel_order(self, order_id: str) -> bool:
        """Cancel one order."""

    @abstractmethod
    def get_order(self, order_id: str) -> Order | None:
        """Return one normalized order."""

    @abstractmethod
    def get_orders(self) -> list[Order]:
        """Return normalized orders."""

    @abstractmethod
    def get_positions(self) -> list[Position]:
        """Return normalized positions."""

    @abstractmethod
    def get_holdings(self) -> list[Position]:
        """Return normalized holdings."""

    @abstractmethod
    def get_trades(self) -> list[Trade]:
        """Return normalized trades."""
