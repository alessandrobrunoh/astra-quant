import argparse
import fcntl
import logging
import os
from pathlib import Path
import time

from . import service, trial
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
    directory = Path(os.getenv("ASTRA_DATA", "data"))
    directory.mkdir(parents=True, exist_ok=True)
    if args.command in ("pause", "resume"):
        flag = directory / "PAUSE"
        if args.command == "pause":
            flag.touch()
        else:
            flag.unlink(missing_ok=True)
        print("PAPER:", args.command, "requested for next cycle")
        return
    db = service.connect(directory / "paper.sqlite")
    if args.command == "status":
        healthy = service.status(db)
        print(*trial.lines(directory), sep="\n")
        raise SystemExit(0 if healthy else 1)
    fee = float(os.getenv("TAKER_FEE", ".0005"))
    if not 0 <= fee < .1:
        parser.error("Invalid TAKER_FEE fraction")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with (directory / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            try:
                state = service.cycle(db, directory, args.archive, fee)
                logging.info("PAPER %s", {k: round(a["nav"], 2) for k, a in state["accounts"].items()})
            except Exception as exc:
                with db:
                    db.execute("INSERT INTO errors VALUES(?,?)", (int(time.time()), str(exc)))
                logging.exception("PAPER cycle failed")
                if args.command == "once":
                    raise
            if args.command == "once":
                service.status(db)
                return
            time.sleep(120)


if __name__ == "__main__":
    main()
