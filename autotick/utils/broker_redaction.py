"""Keep credentials and broker identity out of production and application logs."""
from __future__ import annotations

import json
import re
from urllib.parse import quote, quote_plus
from threading import RLock
from typing import Any

MASK = "[REDACTED]"
_values: set[str] = set()
_lock = RLock()

# Instrument identifiers are deliberately not treated as authentication tokens.
_SECRET_KEYS = {
    "authorization", "proxyauthorization", "cookie", "setcookie", "apikey",
    "privatekey", "password", "pin", "mpin", "tpin", "otp", "totp", "totpsecret",
    "secret", "jwt", "jwttoken", "refreshtoken", "accesstoken", "feedtoken",
    "authtoken", "authkey", "sessionkey", "token", "sessiontoken", "sessionid", "clientcode", "clientid", "userid",
    "accountid", "accountnumber", "accountno", "bankaccount", "bankaccountno",
    "ifsc", "pan", "aadhaar", "aadhar", "email", "emailid", "mobile", "mobileno",
    "phone", "phonenumber", "name", "clientname", "address", "dob", "birthdate",
    "clientlocalip", "clientpublicip", "macaddress", "ipaddress",
}

def secret_key(key: object) -> bool:
    name = re.sub(r"[^a-z0-9]", "", str(key).lower())
    if name.startswith("x"):
        name = name[1:]
    return name in _SECRET_KEYS or any(
        text in name for text in ("password", "apikey", "privatekey", "refreshtoken",
                                  "accesstoken", "feedtoken", "jwttoken", "secret")
    )


def remember_secret(value: object) -> None:
    if isinstance(value, str) and len(value) >= 4:
        with _lock:
            _values.add(value)
            if value.lower().startswith("bearer "):
                _values.add(value[7:])


def remember_fields(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if secret_key(key):
                # Generic numeric token fields can be tradable instrument IDs;
                # mask that field, but don't register the token as an auth secret.
                if not (str(key).lower() == "token" and str(item).isdigit()):
                    remember_secret(item)
            else:
                remember_fields(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            remember_fields(item)


def redact_text(value: object) -> str:
    text = str(value)
    # SDK parse exceptions embed arbitrary response bytes; the audit separately
    # preserves structured responses (or size metadata in production).
    text = re.sub(
        r"(?im)(could(?:n't| not) parse the JSON response received from the server:)[^\n]*",
        r"\1 [RESPONSE BODY OMITTED]", text,
    )
    text = re.sub(
        r"(?im)(unknown content-type[^\n]*?with response:)[^\n]*",
        r"\1 [RESPONSE BODY OMITTED]", text,
    )
    # Replace longer secrets before shorter overlapping values.
    with _lock:
        values = sorted(_values, key=len, reverse=True)
    for secret in values:
        for variant in {secret, quote(secret, safe=''), quote_plus(secret), json.dumps(secret)[1:-1]}:
            text = text.replace(variant, MASK)
    text = re.sub(r"(?i)\bBearer\s+[^\s,;\"'<>]+", "Bearer " + MASK, text)
    text = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", MASK, text)
    text = re.sub(r"(?i)\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b", MASK, text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", MASK, text)
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", MASK, text)
    # Also mask credentials embedded in error strings from third-party SDKs.
    def mask_field(match: re.Match) -> str:
        return match[1] + (MASK if secret_key(match[2]) else match[3])
    return re.sub(
        r'''(?i)(([\w-]+)["']?\s*[:=]\s*)("[^"\r\n]*"|'[^'\r\n]*'|[^\s,;\}\]&]+)''',
        mask_field, text,
    )


def sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {redact_text(k): MASK if secret_key(k) else sanitize(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    if value is None or type(value) in (int, float, bool):
        return value
    return {"unavailable_type": type(value).__name__}
