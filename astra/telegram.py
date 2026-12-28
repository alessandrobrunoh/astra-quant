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


def poll(token, chat_id, reply):
    """Only accept commands from the configured owner's private conversation."""
    if not chat_id.isdecimal() or int(chat_id) <= 0:
        logging.error("Telegram commands require a private numeric chat ID")
        return
    offset = None

    def loop():
        nonlocal offset
        while True:
            data = api(token, "getUpdates", timeout=25, allowed_updates=["message"], **({"offset": offset} if offset else {}))
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                sender = message.get("from") or {}
                if (chat.get("type") != "private" or str(chat.get("id")) != chat_id
                        or str(sender.get("id")) != chat_id or sender.get("is_bot")):
                    continue
                text = message.get("text") or ""
                if text.startswith("/"):
                    try:
                        answer = reply(text.split()[0].split("@")[0].lower())
                    except Exception as exc:  # a command must never kill the poller
                        answer = f"Errore nel comando: {type(exc).__name__}"
                    api(token, "sendMessage", chat_id=chat["id"], text=answer or "Nessun dato.")
            if not data.get("ok"):
                time.sleep(5)

    threading.Thread(target=loop, daemon=True).start()


def start(reply):
    keys = notify.settings()
    if keys:
        poll(keys["TELEGRAM_BOT_TOKEN"], keys["TELEGRAM_CHAT_ID"], reply)
