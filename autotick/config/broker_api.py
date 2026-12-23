"""Validated, mutually exclusive broker API logging settings."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

INTERVALS = {"orderBook": 60, "tradeBook": 60, "getCandleData": 300,
             "searchScrip": 300, "getProfile": 900}


@dataclass(frozen=True)
class BrokerApiSettings:
    mode: str = "production"
    enabled: bool = True
    directory: Path = Path("logs")
    ltp_every: int = 50
    default_interval_s: int = 300
    intervals_s: dict[str, int] = field(default_factory=lambda: dict(INTERVALS))
    max_bytes: int = 20 * 1024 * 1024
    backup_count: int = 5
    def __post_init__(self) -> None:
        if self.mode != "production":
            raise ValueError("local_debug removed; logging.broker_api.mode must be production")

    @classmethod
    def from_config(cls, logging_config: dict, trading_mode: str) -> BrokerApiSettings:
        options = logging_config.get("broker_api", {})
        if not isinstance(options, dict):
            raise ValueError("logging.broker_api must be a mapping")
        known = {"mode", "enabled", "ltp_every", "default_interval_s", "intervals_s",
                 "max_bytes", "backup_count"}
        if set(options) - known:
            raise ValueError("Unknown logging.broker_api setting")
        mode = options.get("mode", "production")
        enabled = options.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("logging.broker_api.enabled must be boolean")

        def integer(name: str, default: int, minimum: int = 1) -> int:
            value = options.get(name, default)
            if type(value) is not int or value < minimum:
                raise ValueError(f"logging.broker_api.{name} must be an integer >= {minimum}")
            return value

        custom = options.get("intervals_s", {})
        if not isinstance(custom, dict) or any(
            not isinstance(k, str) or type(v) is not int or v < 1 for k, v in custom.items()
        ):
            raise ValueError("logging.broker_api.intervals_s must map endpoints to positive seconds")
        path = logging_config.get("log_file") or "logs/autotick.log"
        return cls(mode=mode, enabled=enabled, directory=Path(path).parent,
                   ltp_every=integer("ltp_every", 50),
                   default_interval_s=integer("default_interval_s", 300),
                   intervals_s={**INTERVALS, **custom},
                   max_bytes=integer("max_bytes", 20 * 1024 * 1024),
                   backup_count=integer("backup_count", 5))

    @classmethod
    def standalone(cls, *, readonly: bool = True) -> BrokerApiSettings:
        return cls.from_config(
            {"broker_api": {"mode": os.environ.get("AUTOTICK_BROKER_API_MODE", "production")}},
            "readonly" if readonly else "live",
        )
