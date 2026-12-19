"""Capture requests transport evidence only during an audited SDK invocation.

Requests returns decoded HTTP entity bytes, not raw TLS/wire packets. No extra
network request is made. The ContextVar prevents capturing unrelated traffic.
"""
from __future__ import annotations

import base64
import json
from contextvars import ContextVar
from threading import Lock
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from autotick.utils.broker_redaction import remember_fields, sanitize

_http: ContextVar[list[dict] | None] = ContextVar("broker_http", default=None)
_install_lock = Lock()


def begin():
    return _http.set([])


def finish(token) -> list[dict]:
    result = _http.get() or []
    _http.reset(token)
    return result


def install_requests_capture() -> None:
    """Install once; the wrapper is inert outside a broker audit context."""
    import requests

    with _install_lock:
        original = requests.Session.send
        if getattr(original, "_autotick_capture", False):
            return

        def send(session, request, **kwargs):
            captured = _http.get()
            if captured is None:
                return original(session, request, **kwargs)
            try:
                response = original(session, request, **kwargs)
            except Exception as exc:
                try:
                    _record_requests(getattr(exc, "request", None) or request,
                                     getattr(exc, "response", None), exc)
                except Exception:
                    pass  # Audit must never change a broker result.
                raise
            try:
                for item in [*response.history, response]:
                    _record_requests(item.request or request, item)
            except Exception:
                pass
            return response

        send._autotick_capture = True
        requests.Session.send = send


def _record_requests(request, response, error=None) -> None:
    captured = _http.get()
    if captured is None:
        return
    if response is not None and any(item.get("_response") is response for item in captured):
        return
    # Don't consume streamed bodies that the SDK has not read.
    content = response.content if response is not None and response._content_consumed else None
    captured.append({
        "_response": response,
        "method": request.method, "url": request.url,
        "request_headers": dict(request.headers),
        "request_body": request.body,
        "http_status": response.status_code if response is not None else None,
        "response_headers": dict(response.headers) if response is not None else None,
        "response_body": content,
        "transport_error": type(error).__name__ if error is not None else None,
    })


def record_download(url: str, response, body: bytes | None) -> None:
    captured = _http.get()
    if captured is not None:
        captured.append({
            "method": "GET", "url": url, "request_headers": None, "request_body": None,
            "http_status": getattr(response, "status", getattr(response, "code", None)),
            "response_headers": dict(response.headers) if getattr(response, "headers", None) else None,
            "response_body": body,
        })


def parse_json(body: Any) -> Any:
    if isinstance(body, (str, bytes, bytearray)):
        try:
            return json.loads(body)
        except (ValueError, UnicodeError):
            pass
    return None


def raw_body(body: Any, limit: int) -> Any:
    if body is None:
        return None
    if isinstance(body, str):
        body = body.encode("utf-8")
    if not isinstance(body, (bytes, bytearray)):
        return {"unavailable_type": type(body).__name__}
    size = len(body)
    cut = body[:limit] if limit else body
    try:
        content = cut.decode("utf-8")
        encoding = "utf-8"
    except UnicodeError:
        content = base64.b64encode(cut).decode("ascii")
        encoding = "base64"
    return {"body": content, "encoding": encoding, "size_bytes": size, "truncated": len(cut) < size}


def format_exchange(exchange: dict, *, debug: bool, limit: int, summary: bool = False) -> dict:
    url = exchange.get("url") or ""
    result = {k: exchange.get(k) for k in ("method", "http_status", "transport_error")}
    if debug:
        result.update(url=url, request_headers=exchange.get("request_headers"),
                      response_headers=exchange.get("response_headers"),
                      request_body=raw_body(exchange.get("request_body"), limit),
                      response_body=raw_body(exchange.get("response_body"), limit))
        return result
    # Omit query and all headers from production logs, including GET token parameters.
    parsed = urlsplit(url)
    result["url"] = urlunsplit((parsed.scheme, parsed.hostname or "", parsed.path, "", ""))
    for key in ("request_body", "response_body"):
        body = exchange.get(key)
        if body is None:
            result[key] = None
        elif summary:
            result[key] = {"size_bytes": len(body)}
        else:
            payload = parse_json(body)
            remember_fields(payload)
            result[key] = sanitize(payload) if payload is not None else {
                "unstructured_body_omitted": True, "size_bytes": len(body)
            }
    return sanitize(result)
