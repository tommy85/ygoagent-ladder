"""Record games for the SDK's offline check: record_games.py OUT GAMES play --server ... (the SDK's own arguments).

Run it from the SDK directory. It plays like the SDK and stops once GAMES games are recorded.
"""

import gzip
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, os.getcwd())
from ladder_sdk import __main__ as program, duel  # noqa: E402
from ladder_sdk import public_messages  # noqa: E402
from ladder_sdk._client.netduel import protocol as P  # noqa: E402

out, wanted, sys.argv[1:] = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]
games, original = [], duel.Match._receive


def receive(self, op, payload):
    number = self.played + 1
    if op == P.STOC.GAME_MSG and payload:
        if getattr(self, "taped", 0) != number and payload[0] == duel.C.MSG_START:
            self.taped = number
            deck = self.assignment["deck"]
            self.tape = {"goes_first": duel.order(self.assignment)[self.played],
                         "deck": {section: deck[section] for section in ("main", "extra", "side")}, "messages": []}
        if getattr(self, "taped", 0) == number:
            self.tape["messages"].append((payload[0], bytes(payload[1:])))
    original(self, op, payload)
    if self.played >= number:
        self.tape["messages"] = [(bytes([msg]) + body).hex()
                                 for msg, body in public_messages(self.tape["messages"])]
        games.append(self.tape)
        out.write_bytes(gzip.compress(json.dumps(games, separators=(",", ":")).encode(), mtime=0))
        if len(games) >= wanted:
            os._exit(0)


duel.Match._receive = receive
program.main()
