"""Offline broker API audit and transport regression coverage."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from autotick.config.broker_api import BrokerApiSettings
from autotick.models.order import Order, OrderIntent, OrderSide, OrderStatus
from autotick.providers.brokers.angelone.api_audit import BrokerApiAudit
from autotick.providers.brokers.angelone.execution import AngelOneExecutionProvider
from autotick.providers.brokers.angelone.market_data import AngelOneMarketDataProvider
from autotick.providers.brokers.angelone.session import AngelOneSession
from autotick.providers.session_pool import BrokerWriteUncertainError
from autotick.utils.logger import SafeFormatter

KEY = "FAKE_PRIVATE_KEY_987"
JWT = "FAKE_ACCESS_TOKEN_654"
REFRESH = "FAKE_REFRESH_TOKEN_987"
PASSWORD = "FAKE_PASSWORD_123"
CLIENT = "FAKE_CLIENT_123"


def named(name, result):
    def func(*args, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result
    func.__name__ = name
    return func


def ok(data=None):
    return {"status": True, "data": data, "errorcode": "", "message": "SUCCESS"}


@pytest.fixture
def audit_factory(tmp_path, monkeypatch):
    audits = []

    def make(mode="production", **overrides):
        if mode == "local_debug":
            monkeypatch.setenv("AUTOTICK_ENV", "test")
        settings = replace(BrokerApiSettings(directory=tmp_path, mode=mode), **overrides)
        audit = BrokerApiAudit(settings, trading_mode="paper")
        audits.append(audit)
        return audit

    yield make
    for audit in audits:
        audit.close()


def records(audit):
    return [json.loads(line) for line in audit.path.read_text().splitlines()]


def session_with(audit, client=None):
    session = object.__new__(AngelOneSession)
    session.api_audit = audit
    session.client = client
    session._throttle = lambda: None
    session._connected = True
    return session


def test_production_all_critical_calls_and_ltp_50th(audit_factory):
    audit = audit_factory()
    for endpoint in ("placeOrderFullResponse", "modifyOrder", "cancelOrder", "position",
                     "holding", "allholding", "rmsLimit", "getMarginApi", "estimateCharges"):
        for _ in range(2):
            audit.invoke(named(endpoint, ok({"orderid": "123"} if endpoint not in
                                          {"position", "holding", "allholding"} else [])),
                         {"symboltoken": "13587"})
    for i in range(1, 101):
        response = ok({"ltp": 123.45})
        if i in (10, 50):
            response = {"status": False, "errorcode": "AB4036", "message": "test"}
        audit.invoke(named("ltpData", response), "NSE", "ACE-EQ", "13587")
    ltp = [row for row in records(audit) if row["operation"] == "ltpData"]
    assert [row["call_count"] for row in ltp] == [10, 50, 100]
    assert [row["classification"] for row in ltp] == ["broker_rejection", "broker_rejection", "success"]
    assert len(records(audit)) == 21
    assert records(audit)[0]["request"]["args"][0]["symboltoken"] == "13587"


def test_interval_sampling_and_failure_override(audit_factory, monkeypatch):
    audit = audit_factory()
    clock = [0.0]
    monkeypatch.setattr("autotick.providers.brokers.angelone.api_audit.time.monotonic", lambda: clock[0])
    for at, response in ((0, ok([])), (20, ok([])), (30, None), (59, ok([])), (60, ok([]))):
        clock[0] = at
        audit.invoke(named("orderBook", response))
        audit.invoke(named("tradeBook", ok([])))
    assert [(r["operation"], r["call_count"]) for r in records(audit)] == [
        ("orderBook", 1), ("tradeBook", 1), ("orderBook", 3),
        ("orderBook", 5), ("tradeBook", 5),
    ]


def test_ab4036_and_write_no_retry(audit_factory):
    audit = audit_factory()
    rejected = {"status": False, "errorcode": "AB4036", "message": "Cautionary listing", "data": None}
    client = SimpleNamespace(placeOrderFullResponse=named("placeOrderFullResponse", rejected))
    session = session_with(audit, client)
    session.get_instrument = lambda *_: ("ACE-EQ", "13587")
    order = Order("", "ACE-EQ", "NSE", OrderSide.BUY, 3, intent=OrderIntent.EXIT)
    result = AngelOneExecutionProvider(session).place_order(order)
    assert result.status == OrderStatus.REJECTED
    assert records(audit)[0]["response"]["errorcode"] == "AB4036"
    assert records(audit)[0]["request"]["args"][0]["symboltoken"] == "13587"
    attempts = []

    def cancelOrder(*args):
        attempts.append(True)
        raise TimeoutError("broker timeout")

    with pytest.raises(BrokerWriteUncertainError):
        session.call_once(cancelOrder, "123", "NORMAL")
    assert attempts == [True]
    assert records(audit)[-1]["response_available"] is False


def test_retry_failures_each_logged(audit_factory, monkeypatch):
    audit = audit_factory()
    session = session_with(audit)
    attempts = []

    def ltpData():
        attempts.append(1)
        if len(attempts) < 3:
            raise TimeoutError("temporary timeout")
        return ok({"ltp": 100})

    monkeypatch.setattr("autotick.providers.brokers.angelone.session.sleep", lambda _: None)
    assert session.call(ltpData)["data"]["ltp"] == 100
    assert [r["attempt"] for r in records(audit)] == [1, 2]
    assert audit.counts["ltpData"] == 3


def test_adapter_parse_error_overrides_ltp_sampling(audit_factory):
    audit = audit_factory()
    client = SimpleNamespace(ltpData=named("ltpData", ok({"ltp": "bad"})))
    session = session_with(audit, client)
    session.get_instrument = lambda *_: ("ACE-EQ", "13587")
    with pytest.raises(ValueError):
        AngelOneMarketDataProvider(session).get_tick("ACE-EQ")
    event, = records(audit)
    assert event["classification"] == "adapter_error"
    assert event["response"]["data"]["ltp"] == "bad"


def _fake_http(monkeypatch):
    """Real Requests serialization and SDK code; HTTPAdapter.send never accesses network."""
    calls = []

    def send(adapter, request, **kwargs):
        calls.append(request)
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response.headers["Set-Cookie"] = "test_secret_cookie"
        if "loginByPassword" in request.url:
            payload = ok({"jwtToken": JWT, "refreshToken": REFRESH, "feedToken": "fake_feed_secret"})
        elif "getProfile" in request.url:
            payload = ok({"clientcode": CLIENT, "email": "private@example.com", "name": "Private Name"})
        elif "generateTokens" in request.url:
            payload = ok({"jwtToken": JWT, "refreshToken": REFRESH, "feedToken": "fake_feed_secret"})
        elif "getLtpData" in request.url:
            payload = ok({"ltp": 203.10})
        elif "placeOrder" in request.url:
            payload = {"status": False, "message": "Exchange caution", "errorcode": "AB4036", "data": None}
        else:
            payload = ok({"availablecash": "1234.50"})
        response._content = json.dumps(payload).encode()
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    # SDK imports with an IP lookup; block that network call too.
    monkeypatch.setattr(requests, "get", lambda *_a, **_kw: SimpleNamespace(text="127.0.0.1"))
    return calls


@pytest.mark.parametrize("mode", ["production", "local_debug"])
def test_real_sdk_transport_profiles(mode, audit_factory, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    calls = _fake_http(monkeypatch)
    audit = audit_factory(mode, ltp_every=2)
    client = AngelOneSession._create_client(KEY)
    session = session_with(audit, client)
    session._connected = False
    session.client_id = CLIENT
    session.password = PASSWORD
    session.totp_secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    session.login()
    session.call(client.ltpData, "NSE", "ACE-EQ", "13587")
    session.call(client.ltpData, "NSE", "ACE-EQ", "13587")
    session.call(client.rmsLimit)
    session.refresh()
    session.logout()
    rows = records(audit)
    content = audit.path.read_text()
    assert len(calls) == 7  # login also calls getProfile internally
    assert all(r["mode"] == mode for r in rows)
    assert rows[0]["operation"] == "generateSession"
    assert len(rows[0]["http"]) == 2
    assert all(h["http_status"] == 200 for h in rows[0]["http"])
    assert not list(tmp_path.glob("broker_api_debug*.log" if mode == "production" else "broker_api_20*.log"))
    secret_values = (KEY, JWT, REFRESH, PASSWORD, CLIENT, "test_secret_cookie", "fake_feed_secret")
    if mode == "production":
        assert all(secret not in content for secret in secret_values)
        assert '"request_headers"' not in content and '"response_headers"' not in content
        assert [r["call_count"] for r in rows if r["operation"] == "ltpData"] == [2]
    else:
        assert all(secret in content for secret in secret_values)
        assert rows[0]["http"][0]["request_headers"]["X-PrivateKey"] == KEY
        assert rows[0]["http"][1]["request_headers"]["Authorization"] == "Bearer " + JWT
        assert [r["call_count"] for r in rows if r["operation"] == "ltpData"] == [1, 2]
    assert "1234.50" in content
    # SmartAPI's own files must not contain any credentials, in either mode.
    for path in (tmp_path / "logs").rglob("*.log"):
        assert all(secret not in path.read_text() for secret in secret_values)
    if os.name != "nt":
        assert audit.path.stat().st_mode & 0o777 == 0o600


def test_sdk_discarded_http_response_is_retained(audit_factory, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _fake_http(monkeypatch)
    audit = audit_factory()
    client = AngelOneSession._create_client(KEY)
    response = audit.invoke(client.placeOrder, {"symboltoken": "13587"})
    assert response is None  # SmartAPI convenience method discards rejections
    event, = records(audit)
    assert event["response"] is None
    assert event["response_available"] is True
    assert event["http"][0]["response_body"]["errorcode"] == "AB4036"


def test_debug_guard_and_settings_validation(audit_factory, monkeypatch):
    monkeypatch.delenv("AUTOTICK_ENV", raising=False)
    options = {"broker_api": {"mode": "local_debug"}}
    with pytest.raises(ValueError, match="local_debug"):
        BrokerApiSettings.from_config(options, "paper")
    monkeypatch.setenv("AUTOTICK_ENV", "local")
    with pytest.raises(ValueError, match="local_debug"):
        BrokerApiSettings.from_config(options, "live")
    with pytest.raises(ValueError):
        BrokerApiSettings.from_config({"broker_api": {"mode": "both"}}, "paper")
    with pytest.raises(ValueError):
        BrokerApiSettings.from_config({"broker_api": {"ltp_every": 0}}, "paper")
    with pytest.raises(ValueError):
        BrokerApiSettings.from_config({"broker_api": {"intervals_s": {"orderBook": -1}}}, "paper")
    audit = audit_factory("local_debug")
    session = session_with(audit)
    with pytest.raises(ValueError, match="prohibits"):
        session.call_once(lambda: pytest.fail("No real writes in local_debug"))
    assert records(audit) == []


def test_debug_retention_rotation_permissions(audit_factory, tmp_path):
    stale = tmp_path / "broker_api_debug_20260101_000000_123_abcdef12.log.1"
    preserve = tmp_path / "broker_api_20260101_000000_123_abcdef12.log"
    app = tmp_path / "autotick.log"
    for path in (stale, preserve, app):
        path.write_text("test")
        os.utime(path, (1, 1))
    audit = audit_factory("local_debug", max_bytes=300, backup_count=2)
    assert not stale.exists() and preserve.exists() and app.exists()
    for i in range(6):
        audit.invoke(named("ltpData", ok({"ltp": i + 1})))
    assert len(list(tmp_path.glob(audit.path.name + "*"))) == 3
    if os.name != "nt":
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in tmp_path.glob(audit.path.name + "*"))


def test_normal_log_masks_secrets_even_in_debug(audit_factory):
    import logging
    audit = audit_factory("local_debug")
    audit.invoke(named("generateSession", ok({"jwtToken": JWT, "refreshToken": REFRESH})),
                 CLIENT, PASSWORD, "123456")
    record = logging.LogRecord("autotick", logging.ERROR, "", 0,
                               "SDK Authorization: Bearer %s; password=%s", (JWT, PASSWORD), None)
    message = SafeFormatter().format(record)
    assert JWT not in message and PASSWORD not in message
    assert JWT in audit.path.read_text()


def test_audit_write_failure_does_not_change_broker_outcome(audit_factory, monkeypatch):
    audit = audit_factory()
    session = session_with(audit)
    calls = []

    def cancelOrder():
        calls.append(1)
        return ok({"orderid": "123"})

    def failure(*_):
        raise OSError("disk full")

    monkeypatch.setattr(audit.handler, "handle", failure)
    assert session.call_once(cancelOrder)["data"]["orderid"] == "123"
    assert calls == [1]


@pytest.mark.parametrize("mode", ["production", "local_debug"])
def test_transport_non_json_error_body(mode, audit_factory, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _fake_http(monkeypatch)
    audit = audit_factory(mode)
    client = AngelOneSession._create_client(KEY)
    original = b"<html>temporary unavailable</html>"

    def send(adapter, request, **kwargs):
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 503
        response.headers["Content-Type"] = "text/html"
        response._content = original
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(Exception):
        audit.invoke(client.ltpData, "NSE", "ACE-EQ", "13587")
    event, = records(audit)
    assert event["classification"] == "exception"
    assert event["http"][0]["http_status"] == 503
    if mode == "local_debug":
        assert event["http"][0]["response_body"]["body"] == original.decode()
    else:
        assert event["http"][0]["response_body"]["unstructured_body_omitted"] is True


def test_exception_response_object_is_captured_without_http_hook(audit_factory):
    audit = audit_factory()
    error = RuntimeError("broker exception")
    error.response = {"status": False, "errorcode": "AB4036", "data": None}
    with pytest.raises(RuntimeError):
        audit.invoke(named("ltpData", error))
    row, = records(audit)
    assert row["response_available"] and row["broker_error_code"] == "AB4036"


def test_raw_body_limit_and_binary_capture(audit_factory):
    from autotick.providers.brokers.angelone.http_capture import raw_body
    assert raw_body(b"abcdefgh", 3) == {"body": "abc", "encoding": "utf-8", "size_bytes": 8, "truncated": True}
    assert raw_body(b"\xff\x00", 0)["encoding"] == "base64"


def test_instrument_master_metadata_vs_raw(audit_factory, monkeypatch):
    import io
    body = b'[{"instrumenttype":"FUTCOM","symbol":"GOLD","exch_seg":"MCX","expiry":"19DEC2026"}]'
    class Response(io.BytesIO):
        status = 200
        headers = {"Content-Type": "application/json"}
    monkeypatch.setattr("autotick.providers.brokers.angelone.session.urlopen",
                        lambda *_a, **_kw: Response(body))
    for mode in ("production", "local_debug"):
        audit = audit_factory(mode)
        session = session_with(audit)
        contracts = session._load_contracts()
        assert ("GOLD", "MCX") in contracts
        event, = records(audit)
        assert event["response"] == {"rows": 1}
        if mode == "production":
            assert event["http"][0]["response_body"] == {"size_bytes": len(body)}
        else:
            assert event["http"][0]["response_body"]["body"] == body.decode()
