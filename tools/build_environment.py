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
from ladder_server.decks import limit_code  # noqa: E402

TOKEN = 0x4000
STATUS = {"Forbidden": 0, "Limited 1": 1, "Limited 2": 2}
# Rows whose passcode the source has wrong or leaves out.
MD_FIXES = {"Barrel Dragon": 81480460, "Paleozoic Anomalocaris": 61307542, "Black Luster Soldier": 5405694}


def base_cards(path):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        return {code: (ot, alias or code, kind) for code, ot, alias, kind in
                db.execute("SELECT id, ot, alias, type FROM datas")}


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
            code = MD_FIXES.get(row["name"], 0)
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
    cards = base_cards(args.cards)
    pool, limits, unresolved = (ocg if args.ladder == "ocg" else md)(args, cards)
    base = lambda code: cards[code][1] if code in cards else code
    merged = {}
    for code, count in limits.items():  # alternate artworks must agree
        printed = limit_code(code, base(code))
        if merged.setdefault(printed, count) != count:
            raise SystemExit(f"conflicting limits for {printed}")
    files = [args.cards, *filter(None, [args.lflist]), *args.md_cards]
    pool_codes = {base(code) for code in pool}
    value = {
        "schema": "agent_ladder_environment/1", "id": args.id, "ladder": args.ladder, "label": args.label,
        "list_name": args.list_name, "effective": args.effective, "as_of": args.as_of, "sources": args.source,
        "source_sha256": {Path(f).name: hashlib.sha256(Path(f).read_bytes()).hexdigest() for f in files},
        "unresolved": sorted(unresolved), "limits": {str(k): merged[k] for k in sorted(merged)},
        "pool": sorted(pool_codes),
    }
    args.out.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    counts = {n: sum(v == n for v in merged.values()) for n in (0, 1, 2)}
    print(json.dumps({"out": str(args.out), "pool": len(value["pool"]), "limits": counts,
                      "limits outside the pool": sum(base(k) not in pool_codes for k in merged),
                      "unresolved": unresolved}, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
