import argparse
import logging
import os
import time

from . import service, store
from .replay import verify


def main():
    parser = argparse.ArgumentParser(description="V10 Dynamic · paper only")
    parser.add_argument("command", choices=["run", "once", "status", "replay", "pause", "resume"])
    parser.add_argument("--archive", default=os.getenv("V10_ARCHIVE"))
    args = parser.parse_args()
    if args.command == "replay":
        if not args.archive:
            parser.error("replay requires --archive")
        verify(args.archive)
        return
    db = store.connect()
    if args.command in ("pause", "resume"):
        store.pause(db, "paper", args.command == "pause")
        print("PAPER:", args.command, "requested for next cycle")
        return
    if args.command == "status":
        raise SystemExit(0 if service.status(db) else 1)
    fee = float(os.getenv("TAKER_FEE", ".0005"))
    if not 0 <= fee < .1:
        parser.error("Invalid TAKER_FEE fraction")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # The lock dies with this connection, which also carries every write.
    if not store.lock(db, "astra-paper"):
        parser.error("Another paper worker is running")
    while True:
        try:
            state = service.cycle(db, args.archive, fee)
            logging.info("PAPER %s", {k: round(a["nav"], 2) for k, a in state["accounts"].items()})
        except Exception as exc:
            db.execute("INSERT INTO errors(ts,message) VALUES(%s,%s)", (int(time.time()), str(exc)))
            logging.exception("PAPER cycle failed")
            if args.command == "once":
                raise
        if args.command == "once":
            service.status(db)
            return
        time.sleep(120)


if __name__ == "__main__":
    main()
