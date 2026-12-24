"""Cards of the environments that need a script the engine does not have. They must be listed as no_script (--write does it)."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ladder_server import decks  # noqa: E402

NORMAL, TOKEN, EFFECT, PENDULUM = 0x10, 0x4000, 0x20, 0x1000000


def missing(cards, scripts, environments):
    have = {path.stem for path in Path(scripts).glob("c*.lua")}
    with sqlite3.connect(f"file:{cards}?mode=ro", uri=True) as db:
        rows = dict(db.execute("SELECT id, type FROM datas"))
        names = dict(db.execute("SELECT id, name FROM texts"))
    out = {}
    for path in environments:
        environment = decks.load_environment(path)  # the pool has each card by itself, so each needs its own script
        lost = []
        for code in sorted(environment.pool):
            kind = rows.get(code, 0)
            if kind & (NORMAL | TOKEN) and not kind & (EFFECT | PENDULUM):
                continue
            if code not in rows or f"c{code}" not in have:
                lost.append((code, names.get(code)))
        out[environment.id] = lost
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cards", required=True)
    parser.add_argument("--scripts", required=True)
    parser.add_argument("--write", action="store_true", help="record the found cards in the environment files")
    parser.add_argument("environments", nargs="+", type=Path)
    args = parser.parse_args()
    unlisted = False
    for path, lost in zip(args.environments, missing(args.cards, args.scripts, args.environments).values()):
        value, codes = json.loads(path.read_text(encoding="utf-8")), [code for code, _ in lost]
        print(path.name, "cards without a script:", len(lost), lost[:40])
        if value.get("no_script", []) != codes:
            unlisted = True
            if args.write:
                path.write_text(json.dumps({**value, "no_script": codes}, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    raise SystemExit(unlisted and not args.write)
