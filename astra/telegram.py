"""Telegram: verbose push notifications plus a small command interface."""

import json
import logging
import threading
import time
from urllib.request import Request, urlopen

from . import notify


def api(token, method, **payload):
    body = json.dumps(payload).encode() if payload else None
    url = "https://api.telegram.org/bot" + token + "/" + method
    try:
        with urlopen(Request(url, data=body, headers={"Content-Type": "application/json"}),
                     timeout=40 if method == "getUpdates" else 10) as reply:
            return json.load(reply) if reply.status == 200 else {}
    except OSError:
        logging.exception("Telegram %s failed", method)
        return {}


def poll(token, reply):
    """Long-poll in a daemon thread; call reply(text) for every message. One instance only."""
    offset = None

    def loop():
        nonlocal offset
        while True:
            data = api(token, "getUpdates", timeout=25, allowed_updates=["message"], **({"offset": offset} if offset else {}))
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                text = (update.get("message") or {}).get("text", "")
                if text.startswith("/"):
                    try:
                        answer = reply(text.split()[0].split("@")[0].lower())
                    except Exception as exc:  # a command must never kill the poller
                        answer = f"Errore nel comando: {type(exc).__name__}"
                    api(token, "sendMessage", chat_id=update["message"]["chat"]["id"], text=answer or "Nessun dato.")
            if not data.get("ok"):
                time.sleep(5)

    threading.Thread(target=loop, daemon=True).start()


def start(reply):
    keys = notify.settings()
    if keys:
        poll(keys["TELEGRAM_BOT_TOKEN"], reply)
