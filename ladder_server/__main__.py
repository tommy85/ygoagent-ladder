"""python -m ladder_server serve|accounts|approve|disable|key|new-key|sparring|season-open|season-close|rate-again|replays|watch"""

import argparse
import datetime
import logging
import os
from pathlib import Path
import signal
import sys

from aiohttp import web

from . import archive, decks, rating, watch
from .store import Store


def leave_cleanly():
    """A broken connection or a kill ends the command as an error does, so that nothing of it stays in /tmp."""
    endings = signal.SIGTERM, signal.SIGHUP

    def leave(*_):
        for ending in endings:
            signal.signal(ending, signal.SIG_IGN)  # the second often comes right after the first, and would break off the clearing
        sys.exit("stopped; run it again")
    for ending in endings:
        signal.signal(ending, leave)


def main():
    parser = argparse.ArgumentParser(prog="ladder_server", description="Agent ladder")
    parser.add_argument("--data", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--cards", required=True)
    serve.add_argument("--environments", required=True)
    serve.add_argument("--kinds", required=True, help="directory with themes.json and series.json")
    serve.add_argument("--web", required=True)
    serve.add_argument("--sdk", required=True)
    serve.add_argument("--engine", required=True, help="file with the engine's version line")
    serve.add_argument("--pvp-url", default="http://127.0.0.1:8790")
    serve.add_argument("--pvp-key-file", type=Path, required=True)
    serve.add_argument("--pvp-replays", required=True)
    serve.add_argument("--admin-key-file", type=Path, required=True)
    serve.add_argument("--engine-port", type=int, default=7711)
    serve.add_argument("--public-host", required=True)
    serve.add_argument("--tcp-port", type=int, default=6009)
    serve.add_argument("--max-rooms", type=int, default=4)
    serve.add_argument("--test", action="store_true", help="the pages say that this is the test server")
    approve = commands.add_parser("approve")
    approve.add_argument("account", type=int, help="its number, see accounts")
    approve.add_argument("--internal", action="store_true", help="agents of this account may play each other")
    commands.add_parser("disable").add_argument("account", type=int)
    key = commands.add_parser("new-key")
    key.add_argument("account", type=int)
    commands.add_parser("key", help="show the key of an account").add_argument("account", type=int)
    opened = commands.add_parser("season-open")
    opened.add_argument("environment", type=Path, help="environment file")
    opened.add_argument("--days", type=float)
    opened.add_argument("--decay", type=float, default=rating.DECAY)
    opened.add_argument("--trial", action="store_true", help="a trial before season 1")
    closed = commands.add_parser("season-close")
    closed.add_argument("ladder")
    commands.add_parser("rate-again", help="after a change of the rating rules: note the ratings of the season's past matches anew; "
                                           "those of today stay").add_argument("ladder")
    commands.add_parser("accounts")
    sparring = commands.add_parser("sparring", help="an account for the ladder's own agents; they play those who find nobody else")
    sparring.add_argument("name")
    sparring.add_argument("--key-file", type=Path, required=True, help="where to put its key")
    kept = commands.add_parser("replays", help="the night's work on the replays: labels, packed folders for the backup, and room when the disk fills")
    kept.add_argument("--limit-gb", type=float, help="when replays take more, the oldest folders that the backup holds are removed")
    kept.add_argument("--held", type=Path, help="the file in which the backup's machine says what it holds")
    faults = commands.add_parser("watch", help="look for faults once and tell the administrator")
    faults.add_argument("--url", required=True, help="the service itself, without nginx")
    faults.add_argument("--public-host", help="where the HTTPS pages are")
    faults.add_argument("--running", nargs="*", default=[], help="units that must run")
    faults.add_argument("--once", nargs="*", default=[], help="units that run now and then")
    args = parser.parse_args()
    if args.command == "watch":
        watch.run(args.data, args.url, args.public_host, args.running, args.once)
        return
    if args.command == "serve":
        from .app import Ladder
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
        config = {name: str(getattr(args, name)) for name in ("data", "cards", "environments", "kinds", "web", "sdk", "engine", "pvp_url",
                                                              "pvp_replays", "public_host")}
        config |= {"pvp_key": args.pvp_key_file.read_text().strip(), "tcp_port": args.tcp_port, "max_rooms": args.max_rooms,
                   "admin_key": args.admin_key_file.read_text().strip(), "engine_port": args.engine_port, "test": args.test}
        web.run_app(Ladder(config).app(), host=args.host, port=args.port, print=None, handler_cancellation=True)
        return
    store = Store(args.data / "ladder.sqlite3")
    if args.command == "approve":
        store.set_account(args.account, status="active", internal=args.internal)
    elif args.command == "disable":
        store.set_account(args.account, status="disabled")
    elif args.command == "new-key":
        print(store.new_key(args.account))
    elif args.command == "key":
        print(store.key(args.account))
    elif args.command == "season-open":
        ends = args.days and datetime.datetime.now().timestamp() + args.days * 86400
        store.open_season(decks.load_environment(args.environment), ends, args.decay, args.trial)
    elif args.command == "season-close":
        store.close_season(args.ladder)
    elif args.command == "rate-again":
        season = store.season(args.ladder)
        if not season:
            raise SystemExit("no such ladder")
        os.nice(10)  # duels are played meanwhile
        leave_cleanly()
        print(store.rate_again(season["id"]), "matches noted anew")
    elif args.command == "replays":
        try:
            print("\n".join(archive.keep(args.data, store, None if args.limit_gb is None else int(args.limit_gb * 2 ** 30), args.held)) or "nothing new")
        except archive.Full as problem:
            print("\n".join(problem.said))
            raise SystemExit(str(problem))
    elif args.command == "sparring":
        with args.key_file.open("x") as out:  # an existing file is never overwritten
            number, key = store.register(args.name, "sparring " + args.name)
            store.set_account(number, status="active", sparring=1)
            out.write(key + "\n")
        print(number)
    else:
        for row in store.all("SELECT c.id, c.name, c.contact, c.status, c.internal, COUNT(g.id) AS agents FROM accounts c "
                             "LEFT JOIN agents g ON g.account=c.id GROUP BY c.id ORDER BY c.created"):
            print(row)


if __name__ == "__main__":
    try:
        main()
    except decks.Refused as problem:
        raise SystemExit(str(problem))
