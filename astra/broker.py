"""Kraken Futures REST v3. Only offline workspace evidence uses the CLI."""

import base64
import hashlib
import hmac
from http.client import HTTPSConnection, HTTPException
import json
from functools import lru_cache
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlencode

from .market import SYMBOL


WORKSPACE = "astra-dynamic"
KEYS = ("KRAKEN_FUTURES_API_KEY", "KRAKEN_FUTURES_API_SECRET")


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


def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("KRAKEN_")}
    try:
        result = subprocess.run(["kraken", *args, "-o", "json"], env=env, timeout=12,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=False)
        payload = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise Blocked(f"Kraken {args[1]} unavailable; no automatic retry") from None
    if result.returncode or not isinstance(payload, dict) or payload.get("error"):
        raise Blocked(f"Kraken {args[1]} failed; check the CLI and account")
    return payload


def futures(endpoint, **fields):
    """Sign the exact form bytes sent. Never follow redirects or retry a mutation."""
    if endpoint in {"accounts", "openpositions", "openorders", "fills"} and not fields:
        method = "GET"
    elif endpoint in {"sendorder", "cancelallordersafter"} and fields:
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


def evidence():
    # 0.5.1 explicitly refuses Futures paper mutations inside a workspace.
    # A same-named spot experiment must never authorize perpetual orders.
    workspaces = cli("workspace", "list")["workspaces"]
    mode = next((w["mode"] for w in workspaces if w["name"] == WORKSPACE), None)
    if mode != "live":
        raise Blocked(f"{WORKSPACE} has not passed Kraken workspace promotion")
    # `show` verifies the experiment seal. Never invoke `promote` here.
    cli("lab", "show", WORKSPACE, "--workspace", WORKSPACE)
    result = cli("lab", "compare", WORKSPACE, "--workspace", WORKSPACE)
    sessions = result["sessions"]
    passed = {s["session"] for s in sessions if not s.get("error") and s["verdict"]["pass"] is True
              and set(s["source"].get("symbols", [])) == set(SYMBOL.values())}
    if (not result.get("frozen") or result.get("experiment") != WORKSPACE
            or result.get("pass_count") != len(passed) or len(passed) < 2 or not any(
            s["session"] in passed and s["source"]["kind"] == "live" for s in sessions)):
        raise Blocked("Two verified PF_XBTUSD/PF_ETHUSD passes required, including a live-data paper pass")
    return result
