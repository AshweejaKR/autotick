"""Broker audit writer. API errors always bypass production sampling."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import uuid
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from autotick.config.broker_api import BrokerApiSettings
from autotick.providers.brokers.angelone import http_capture
from autotick.utils.broker_redaction import MASK, redact_text, remember_fields, remember_secret, sanitize

logger = logging.getLogger(__name__)
AUTH = {"generateSession", "generateToken", "terminateSession", "getProfile", "renewAccessToken"}
ALWAYS = AUTH - {"getProfile"} | {
    "placeOrder", "placeOrderFullResponse", "modifyOrder", "cancelOrder",
    "position", "holding", "allholding", "rmsLimit", "getMarginApi", "estimateCharges",
    "instrumentMaster",
}
_WRITE = {"placeOrder", "placeOrderFullResponse", "modifyOrder", "cancelOrder",
          "convertPosition", "gttCreateRule", "gttModifyRule", "gttCancelRule"}
_DEBUG_FILE = re.compile(r"broker_api_debug_\d{8}_\d{6}_\d+_[a-f0-9]{8}\.log(?:\.\d+)?\Z")


def _restrict_windows(path: Path) -> None:
    # Avoid GNU whoami on Git Bash/MSYS PATH. SystemRoot is set by Windows.
    system_root = Path(os.environ.get("SystemRoot", ""))
    if not system_root.is_absolute():
        raise OSError("Cannot resolve Windows system directory")
    system = system_root / "System32"
    result = subprocess.run([str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
                            capture_output=True, text=True, check=True)
    sid = re.search(r"S-1-\d+(?:-\d+)+", result.stdout)
    if not sid:
        raise OSError("Cannot determine Windows user SID")
    subprocess.run([str(system / "icacls.exe"), str(path), "/inheritance:r",
                    "/grant:r", f"*{sid[0]}:(F)"], capture_output=True, check=True)


def _restrict(path: Path) -> None:
    if os.name == "nt":
        _restrict_windows(path)
    else:
        path.chmod(0o600)


class _PrivateHandler(RotatingFileHandler):
    def _open(self):
        path = Path(self.baseFilename)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            _restrict(path)
            return os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise

    def handleError(self, record):
        # logging.Handler's default error path can print the entire secret record.
        logger.error("Broker API log write failed; record not written")


def _prune_debug(directory: Path, days: int) -> None:
    cutoff = time.time() - days * 86400
    for path in directory.iterdir():
        if _DEBUG_FILE.fullmatch(path.name) and not path.is_symlink() and path.is_file():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                logger.warning("Could not remove an expired local debug log")


def _error_reason(operation: str, value) -> str | None:
    if value is None:
        return "missing_response"
    if not isinstance(value, dict):
        if operation == "instrumentMaster" and isinstance(value, list):
            return None
        return "malformed_response"
    if value.get("status") is not True:
        return "broker_rejection" if value.get("status") is False else "malformed_response"
    data = value.get("data")
    if operation == "placeOrderFullResponse" and (not isinstance(data, dict) or not data.get("orderid")):
        return "malformed_response"
    if operation in {"rmsLimit", "getProfile", "getMarginApi", "estimateCharges", "generateToken"} and not isinstance(data, dict):
        return "malformed_response"
    if operation == "generateSession" and (not isinstance(data, dict) or not data.get("refreshToken")):
        return "malformed_response"
    if operation == "ltpData" and (not isinstance(data, dict) or not data.get("ltp")):
        return "malformed_response"
    if operation in {"position", "holding", "allholding", "orderBook", "tradeBook", "getCandleData", "searchScrip"} and data is not None and not isinstance(data, list):
        return "malformed_response"
    return None


class BrokerApiAudit:
    def __init__(self, settings: BrokerApiSettings, *, trading_mode: str = "readonly"):
        settings.validate_environment(trading_mode)
        self.settings = settings
        self.counts: dict[str, int] = defaultdict(int)
        self.last_logged: dict[str, float] = {}
        self._latest = ContextVar("broker_last_attempt", default=None)
        self.handler = None
        self.path = None
        if not settings.enabled:
            return
        try:
            settings.directory.mkdir(parents=True, exist_ok=True)
            if settings.debug:
                _prune_debug(settings.directory, settings.debug_retention_days)
            prefix = "broker_api_debug" if settings.debug else "broker_api"
            stamp = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y%m%d_%H%M%S")
            self.path = settings.directory / f"{prefix}_{stamp}_{os.getpid()}_{uuid.uuid4().hex[:8]}.log"
            self.handler = _PrivateHandler(self.path, maxBytes=settings.max_bytes,
                                           backupCount=settings.backup_count, encoding="utf-8")
            http_capture.install_requests_capture()
            if settings.debug:
                logger.warning("LOCAL DEBUG: broker API log contains actual credentials; keep private")
        except Exception as exc:
            self.close()
            # Do not emit raw exception text or subprocess output.
            if settings.debug:
                raise RuntimeError(
                    f"Cannot initialize private local debug API logging ({type(exc).__name__})"
                ) from None
            logger.error("Could not initialize production broker API logging (%s)", type(exc).__name__)

    def close(self) -> None:
        if self.handler is not None:
            self.handler.close()
            self.handler = None
        self._latest.set(None)

    def _selected(self, operation: str, count: int, now: float) -> bool:
        if self.settings.debug or operation in ALWAYS:
            return True
        if operation == "ltpData":
            return count % self.settings.ltp_every == 0
        interval = self.settings.intervals_s.get(operation, self.settings.default_interval_s)
        return operation not in self.last_logged or now - self.last_logged[operation] >= interval

    def invoke(self, func, *args, attempt: int = 1, operation: str | None = None, **kwargs):
        name = operation or getattr(func, "__name__", "unknown")
        if self.settings.debug and name in _WRITE:
            raise RuntimeError("Local debug cannot invoke a real broker write")
        if self.handler is None:
            return func(*args, **kwargs)
        self.counts[name] += 1
        started = time.monotonic()
        if name in AUTH:
            for value in args:
                remember_secret(value)
            remember_fields(kwargs)
        request = {"args": args, "kwargs": kwargs}
        token = http_capture.begin()
        value = None
        failure = None
        exc = None
        try:
            value = func(*args, **kwargs)
            failure = _error_reason(name, value)
            return value
        except Exception as error:
            exc = error
            failure = "exception"
            raise
        finally:
            exchanges = http_capture.finish(token)
            try:
                if name != "instrumentMaster":
                    remember_fields(value)
                # The SDK may throw before returning the auth response.
                if name in AUTH:
                    for item in exchanges:
                        remember_fields(http_capture.parse_json(item.get("response_body")))
                if exc is not None and getattr(exc, "response", None) is not None and not exchanges:
                    response = exc.response
                    if isinstance(response, dict):
                        value = response
                        remember_fields(response)
                    else:
                        exchanges.append({
                            "http_status": getattr(response, "status_code", None),
                            "response_headers": dict(getattr(response, "headers", {}) or {}),
                            "response_body": getattr(response, "content", None),
                        })
                diagnostic = value if isinstance(value, dict) else {}
                if failure:
                    for item in reversed(exchanges):
                        body = http_capture.parse_json(item.get("response_body"))
                        if isinstance(body, dict) and body.get("status") is False:
                            diagnostic = body
                            if failure in {"missing_response", "malformed_response"}:
                                failure = "broker_rejection"
                            break
                if any((item.get("http_status") or 0) >= 400 for item in exchanges):
                    failure = failure or "http_error"
                event = {
                    "timestamp": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
                    "broker": "angelone", "mode": self.settings.mode, "operation": name,
                    "call_id": uuid.uuid4().hex, "attempt": attempt, "call_count": self.counts[name],
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                    "classification": failure or "success", "request": request, "response": value,
                    "broker_error_code": diagnostic.get("errorcode"),
                    "broker_message": diagnostic.get("message"),
                    "exception": {"type": type(exc).__name__, "message": str(exc)} if exc else None,
                    "http": exchanges,
                }
                self._latest.set(event)
                if failure or self._selected(name, self.counts[name], started):
                    self._write(event)
                    if not failure:
                        self.last_logged[name] = started
            except Exception:
                logger.error("Broker API audit failed; original broker outcome preserved")

    def _write(self, event: dict) -> None:
        if self.handler is None:
            return
        debug = self.settings.debug
        name = event["operation"]
        failure = event["classification"] != "success"
        output = dict(event)
        output["http"] = [
            http_capture.format_exchange(item, debug=debug, limit=self.settings.debug_max_body_bytes,
                                         summary=name == "instrumentMaster" and not debug)
            for item in event["http"]
        ]
        if not debug:
            if name in AUTH:
                # Authentication/profile positional arguments and all identity payloads are sensitive.
                output["request"] = {"arguments": MASK}
                response = event["response"]
                output["response"] = {k: response.get(k) for k in ("status", "errorcode", "message")} if isinstance(response, dict) else None
                for exchange in output["http"]:
                    for key in ("request_body", "response_body"):
                        body = exchange.get(key)
                        exchange[key] = ({k: body.get(k) for k in ("status", "errorcode", "message")} if isinstance(body, dict) else None)
            if name == "instrumentMaster" and isinstance(event["response"], list):
                output["response"] = {"rows": len(event["response"])}
            output = sanitize(output)
        if name == "instrumentMaster" and isinstance(event["response"], list):
            # Raw HTTP body already contains the complete download in local_debug.
            # Do not serialize a duplicate multi-megabyte list.
            if not debug or event["http"]:
                output["response"] = {"rows": len(event["response"])}
        output["response_available"] = output["response"] is not None or any(
            item.get("response_body") is not None for item in output["http"])
        line = json.dumps(output, ensure_ascii=True, default=lambda v: {"unavailable_type": type(v).__name__})
        record = logging.LogRecord("broker_api", logging.INFO, "", 0, line, (), None)
        self.handler.handle(record)
        if failure:
            logger.error("Broker API failure operation=%s call_id=%s classification=%s code=%s",
                         name, event["call_id"], event["classification"],
                         redact_text(event.get("broker_error_code") or "-"))

    def adapter_error(self, before, exc: Exception) -> None:
        event = self._latest.get()
        if event is None or event is before or event["classification"] != "success":
            return
        event["classification"] = "adapter_error"
        event["exception"] = {"type": type(exc).__name__, "message": str(exc)}
        try:
            self._write(event)
        except Exception:
            logger.error("Broker API adapter error audit failed")


def audit_errors(func):
    """Associate adapter decoding failures with the last API attempt, even if sampled out."""
    @wraps(func)
    def wrapped(self, *args, **kwargs):
        session = getattr(self, "session", self)
        audit = getattr(session, "api_audit", None)
        if not isinstance(audit, BrokerApiAudit):
            return func(self, *args, **kwargs)
        before = audit._latest.get()
        try:
            return func(self, *args, **kwargs)
        except Exception as exc:
            audit.adapter_error(before, exc)
            raise
    return wrapped
