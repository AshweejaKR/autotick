"""Average true range indicator for AutoTick."""

from __future__ import annotations

from collections.abc import Sequence

from autotick.models.market import MarketBar


class AverageTrueRange:
    """Wilder average true range using normalized market bars."""

    def __init__(self, period: int = 14) -> None:
        if period <= 0:
            raise ValueError("period must be greater than zero")
        self.period = period

    def calculate(self, bars: Sequence[MarketBar]) -> float | None:
        """Calculate Wilder ATR from chronological bars."""
        if len(bars) < self.warmup_period():
            return None
        ranges = [
            self._true_range(bar, previous.close)
            for previous, bar in zip(bars, bars[1:])
        ]
        value = sum(ranges[: self.period]) / self.period
        for true_range in ranges[self.period :]:
            value = (value * (self.period - 1) + true_range) / self.period
        return value

    def warmup_period(self) -> int:
        """Return bars needed for the first ATR value."""
        return self.period + 1

    @staticmethod
    def _true_range(bar: MarketBar, previous_close: float) -> float:
        return max(
            bar.high - bar.low,
            abs(bar.high - previous_close),
            abs(bar.low - previous_close),
        )

