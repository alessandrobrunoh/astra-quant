"""Kraken Futures REST v3."""

import base64
import hashlib
import hmac
from http.client import HTTPSConnection, HTTPException
import json
from functools import lru_cache
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlencode

KEYS = ("KRAKEN_FUTURES_API_KEY", "KRAKEN_FUTURES_API_SECRET")
LOCK = threading.Lock()


class Blocked(RuntimeError):
    pass


@lru_cache(maxsize=1)
def credentials():
    values = {}
    if Path(".env").exists():
        for line in Path(".env").read_text().splitlines():
            name, _, value = line.partition("=")
            name = name.strip().removeprefix("export ")
            if name in KEYS:
                values[name] = value.strip().strip("\"'")
    for key in KEYS:
        values[key] = os.getenv(key, values.get(key, ""))
        if not values[key] or any(c.isspace() for c in values[key]):
            raise Blocked("Missing or malformed Futures credentials")
    return values


def futures(endpoint, **fields):
    # The Telegram thread shares this key: keep nonces in arrival order.
    with LOCK:
        return request(endpoint, fields)


def request(endpoint, fields):
    """Sign the exact form bytes sent. Never follow redirects or retry a mutation."""
    if endpoint in {"accounts", "openpositions", "openorders", "fills"} and not fields:
        method = "GET"
    elif endpoint in {"sendorder", "cancelorder"} and fields:
        method = "POST"
    else:
        raise Blocked("Unsupported Futures request")
    keys = credentials()
    path = "/api/v3/" + endpoint
    body = urlencode(fields).encode("ascii")
    nonce = str(time.time_ns())
    digest = hashlib.sha256(body + nonce.encode() + path.encode()).digest()
    try:
        secret = base64.b64decode(keys[KEYS[1]], validate=True)
    except ValueError:
        raise Blocked("Invalid Futures secret encoding") from None
    signature = hmac.digest(secret, digest, "sha512")
    headers = {"APIKey": keys[KEYS[0]], "Nonce": nonce,
               "Authent": base64.b64encode(signature).decode("ascii"),
               "User-Agent": "astra-quant/1.0", "Accept": "application/json"}
    if method == "POST":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    conn = HTTPSConnection("futures.kraken.com", timeout=12)
    try:
        conn.request(method, "/derivatives" + path, body=body or None, headers=headers)
        reply = conn.getresponse()
        if reply.status != 200:
            raise Blocked(f"Futures {endpoint}: HTTP {reply.status}; no automatic retry")
        response = json.load(reply)
    except (OSError, HTTPException, ValueError):
        raise Blocked(f"Futures {endpoint}: response unavailable; no automatic retry") from None
    finally:
        conn.close()
    if not isinstance(response, dict) or response.get("result") != "success":
        raise Blocked(f"Futures {endpoint} failed; verify account and journal before retrying")
    return response
