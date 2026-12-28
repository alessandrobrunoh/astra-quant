"""Push-only Telegram notifications. Optional; never raises into the caller."""

import json
import logging
import os
from pathlib import Path
from urllib.request import Request, urlopen

NAME = "Astra Quant"
PREFIX = "TELEGRAM_"


def settings():
    values = {k: os.getenv(k, "") for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}
    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ")
            if key in values and not values[key]:
                values[key] = value.strip().strip("\"'")
    return values if all(values.values()) else None


def send(text):
    keys = settings()
    if not keys:
        logging.info("Telegram not configured; notification skipped")
        return False
    body = json.dumps({"chat_id": keys["TELEGRAM_CHAT_ID"], "text": text}).encode()
    url = "https://api.telegram.org/bot" + keys["TELEGRAM_BOT_TOKEN"] + "/sendMessage"
    try:
        with urlopen(Request(url, data=body, headers={"Content-Type": "application/json"}),
                     timeout=10) as reply:
            return reply.status == 200
    except OSError:
        logging.exception("Telegram notification failed")
        return False
