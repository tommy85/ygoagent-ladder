"""Build one environment file (card pool and limits) from downloaded sources.

ocg: a YGOPro lflist.conf (one named list) and cards.cdb.
md:  masterduelmeta.com card exports (released cards and their ban status) and cards.cdb.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ladder_server import decks  # noqa: E402

TOKEN = 0x4000
STATUS = {"Forbidden": 0, "Limited 1": 1, "Limited 2": 2}
# Rows whose passcode the source has wrong or leaves out, by name or by the game's own number of the card.
MD_FIXES = {"Barrel Dragon": 81480460, "Paleozoic Anomalocaris": 61307542,
            "19092": 5405695}  # 混沌战士, the Normal Monster: a card of its own beside the Ritual Monster of that name


def own_cards(path):
    """Every card with the card it is: an alternate artwork is the card it pictures, a card that has another's name by rule is itself."""
    own = {code: card.own for code, card in decks.load_cards(path).items()}
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        return {code: (ot, own[code], kind) for code, ot, kind in db.execute("SELECT id, ot, type FROM datas")}


def ocg(args, cards):
    limits, current = {}, None
    for line in Path(args.lflist).read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("!"):
            current = line[1:].strip()
        elif current == args.list and (row := re.match(r"(\d+)\s+([012])\b", line)):
            limits[int(row[1])] = int(row[2])
    if not limits:
        raise SystemExit(f"no list named {args.list}")
    pool = {code for code, (ot, _, kind) in cards.items() if ot & 1 and not kind & TOKEN}
    return pool, limits, []


def md(args, cards):
    pool, limits, unresolved = set(), {}, []
    rows = [row for path in args.md_cards for row in json.loads(Path(path).read_bytes())]
    for row in rows:
        if not row.get("release") or row["release"][:10] > args.as_of:
            continue
        code = int(row.get("konamiID") or 0)
        if code not in cards:
            code = MD_FIXES.get(str(row.get("gameId")), MD_FIXES.get(row["name"], 0))
        if code not in cards:
            unresolved.append(row["name"])
            continue
        pool.add(code)
        if row.get("banStatus"):
            limits[code] = STATUS[row["banStatus"]]
    return pool, limits, unresolved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ladder", choices=["ocg", "md"])
    parser.add_argument("--id", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--list-name", required=True)
    parser.add_argument("--effective", required=True)
    parser.add_argument("--as-of", required=True, help="date the sources were downloaded, YYYY-MM-DD")
    parser.add_argument("--cards", required=True)
    parser.add_argument("--lflist")
    parser.add_argument("--list")
    parser.add_argument("--md-cards", nargs="*", default=[])
    parser.add_argument("--source", action="append", default=[], help="where the data came from")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    cards = own_cards(args.cards)
    pool, limits, unresolved = (ocg if args.ladder == "ocg" else md)(args, cards)
    own = lambda code: cards[code][1] if code in cards else code
    merged = {}
    for code, count in limits.items():  # one entry per card; its artworks must agree, cards that only share its name have their own
        if merged.setdefault(own(code), count) != count:
            raise SystemExit(f"conflicting limits for {own(code)}")
    files = [args.cards, *filter(None, [args.lflist]), *args.md_cards]
    value = {
        "schema": decks.SCHEMA, "id": args.id, "ladder": args.ladder, "label": args.label,
        "list_name": args.list_name, "effective": args.effective, "as_of": args.as_of, "sources": args.source,
        "source_sha256": {Path(f).name: hashlib.sha256(Path(f).read_bytes()).hexdigest() for f in files},
        "unresolved": sorted(unresolved), "limits": {str(k): merged[k] for k in sorted(merged)},
        "pool": sorted({own(code) for code in pool}),
    }
    args.out.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    counts = {n: sum(v == n for v in merged.values()) for n in (0, 1, 2)}
    print(json.dumps({"out": str(args.out), "pool": len(value["pool"]), "limits": counts,
                      "limits outside the pool": sum(k not in set(value["pool"]) for k in merged),
                      "unresolved": unresolved}, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
