import argparse
import logging
import os
import time

from . import VERSION, service, store
from .replay import replay


def main():
    parser = argparse.ArgumentParser(description=f"{VERSION} · paper only")
    parser.add_argument("command", choices=["run", "once", "status", "replay", "pause", "resume"])
    parser.add_argument("--archive", default=os.getenv("V10_ARCHIVE"))
    parser.add_argument("--hourly", action="store_true", help="replay 2026 with public Kraken hourly bars")
    args = parser.parse_args()
    if args.command == "replay":
        if not args.archive:
            parser.error("replay requires --archive")
        replay(args.archive, args.hourly)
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
            logging.info("PAPER %s EUR %.2f", VERSION, state["account"]["nav"])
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
