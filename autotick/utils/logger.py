# -*- coding: utf-8 -*-
"""
Created on Sun Aug 23 15:50:13 2026

@author: ashwe
"""

from __future__ import annotations

"""Centralized logging utilities for AutoTick.

Provides:
- Console + rotating file handlers
- Configurable log level
- Consistent log format
- Colored console output
- Custom DONE level for successful completions
- Reusable get_logger()
- Reusable log_call decorator
"""

import logging
import time
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, TypeVar, cast

import pendulum as pdlm

from autotick.utils.broker_redaction import redact_text


DEFAULT_LOG_DIR = Path("logs")
DEFAULT_TIMEZONE = "Asia/Kolkata"
DEFAULT_LOG_LEVEL = logging.INFO
DEFAULT_LOG_FORMAT = (
    "[%(asctime)s] [%(levelname)s] [%(filename)s:%(lineno)d] %(message)s"
)
DEFAULT_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
DONE_LEVEL = 25
COLOR_RESET = "\033[0m"
COLOR_RED = "\033[31m"
COLOR_YELLOW = "\033[33m"
COLOR_WHITE = "\033[37m"
COLOR_GREEN = "\033[32m"

F = TypeVar("F", bound=Callable[..., Any])


class AutoTickLogger(logging.Logger):
    """Logger with a green DONE level for successful operations."""

    def done(self, message: object, *args: Any, **kwargs: Any) -> None:
        if self.isEnabledFor(DONE_LEVEL):
            self._log(DONE_LEVEL, message, args, **kwargs)

    def console_only(self, message: object, *args: Any, **kwargs: Any) -> None:
        """Write an INFO message to the console but not the log file."""
        if self.isEnabledFor(logging.INFO):
            extra = dict(kwargs.pop("extra", {}) or {})
            extra["console_only"] = True
            self._log(logging.INFO, message, args, extra=extra, **kwargs)


class ExcludeConsoleOnlyFilter(logging.Filter):
    """Drop records explicitly marked for console-only output."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(record, "console_only", False)


class SafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


class ColorFormatter(SafeFormatter):
    """Color user-facing console levels while keeping file logs plain."""

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        if record.levelno >= logging.ERROR:
            color = COLOR_RED
        elif record.levelno >= logging.WARNING:
            color = COLOR_YELLOW
        elif record.levelno == DONE_LEVEL:
            color = COLOR_GREEN
        elif record.levelno == logging.INFO:
            color = COLOR_WHITE
        else:
            return message
        return f"{color}{message}{COLOR_RESET}"


logging.addLevelName(DONE_LEVEL, "DONE")
logging.setLoggerClass(AutoTickLogger)


def _timestamp_log_path(log_path: Path) -> Path:
    """Append an Asia/Kolkata timestamp to a configured log filename."""
    date_time = pdlm.now(DEFAULT_TIMEZONE).strftime("%Y%m%d_%H%M%S")
    suffix = log_path.suffix or ".log"
    return log_path.with_name(f"{log_path.stem}_{date_time}{suffix}")


def _create_log_file_name() -> Path:
    """Create the default timestamped log filename."""
    date_time = pdlm.now(DEFAULT_TIMEZONE).strftime("%Y%m%d_%H%M%S")
    return DEFAULT_LOG_DIR / f"logger_file_{date_time}.log"


def _resolve_log_level(level: str | int) -> int:
    """Convert a string/int log level into a logging level constant."""
    if isinstance(level, int):
        return level

    if level.upper() == "DONE":
        return DONE_LEVEL

    resolved = getattr(logging, level.upper(), None)
    if not isinstance(resolved, int):
        raise ValueError(f"Invalid log level: {level}")

    return resolved


def configure_logging(
    *,
    level: str | int = DEFAULT_LOG_LEVEL,
    log_file: str | Path | None = None,
    console: bool = True,
    file: bool = True,
    timestamp: bool = False,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
    """Configure centralized application logging.

    Call this once during application startup.
    """
    resolved_level = _resolve_log_level(level)

    root_logger = logging.getLogger()
    root_logger.setLevel(resolved_level)

    # Prevent duplicate output if configuration is repeated.
    root_logger.handlers.clear()

    formatter = SafeFormatter(
        fmt=DEFAULT_LOG_FORMAT,
        datefmt=DEFAULT_DATE_FORMAT,
    )
    console_formatter = ColorFormatter(
        fmt=DEFAULT_LOG_FORMAT,
        datefmt=DEFAULT_DATE_FORMAT,
    )

    if console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(resolved_level)
        console_handler.setFormatter(console_formatter)
        root_logger.addHandler(console_handler)

    if file:
        if log_file:
            log_path = Path(log_file)
            if timestamp:
                log_path = _timestamp_log_path(log_path)
        else:
            log_path = _create_log_file_name()

        log_path.parent.mkdir(parents=True, exist_ok=True)

        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(resolved_level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(ExcludeConsoleOnlyFilter())
        root_logger.addHandler(file_handler)

    # Keep AutoTick DEBUG logs while suppressing third-party HTTP debug output.
    for logger_name in ("urllib3", "requests", "SmartApi"):
        logging.getLogger(logger_name).setLevel(logging.WARNING)


def get_logger(name: str) -> AutoTickLogger:
    """Return a named AutoTick logger."""
    return cast(AutoTickLogger, logging.getLogger(name))


def log_call(
    *,
    log_args: bool = False,
    log_result: bool = False,
) -> Callable[[F], F]:
    """Log call entry, optional args/result, failures, and elapsed time.

    Avoid log_args/log_result for functions carrying passwords, tokens,
    account identifiers, or other sensitive values.
    """

    def decorator(func: F) -> F:
        func_logger = logging.getLogger(func.__module__)

        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()

            try:
                if log_args:
                    func_logger.debug(
                        "%s called args=%r kwargs=%r",
                        func.__qualname__,
                        args,
                        kwargs,
                    )
                else:
                    func_logger.debug(
                        "%s called",
                        func.__qualname__,
                    )

                result = func(*args, **kwargs)

                if log_result:
                    func_logger.debug(
                        "%s returned %r",
                        func.__qualname__,
                        result,
                    )

                return result

            except Exception:
                func_logger.exception(
                    "%s failed",
                    func.__qualname__,
                )
                raise

            finally:
                elapsed_ms = (time.perf_counter() - start) * 1000
                func_logger.debug(
                    "%s completed in %.2f ms",
                    func.__qualname__,
                    elapsed_ms,
                )

        return cast(F, wrapper)

    return decorator
