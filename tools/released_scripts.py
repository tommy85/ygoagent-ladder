"""Find exact script counterparts for released cards in the current seasons.

Output is a list of numeric source and destination pairs. The caller copies
only regular, already staged Lua files. Neither database nor card pool changes.
"""

import argparse
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3


DATA = ("ot", "alias", "setcode", "type", "atk", "def", "level", "race", "attribute", "category")
TEXT = ("desc", *(f"str{i}" for i in range(1, 17)))
QUERY = ("SELECT d.id," + ",".join("d." + k for k in DATA) + "," +
         ",".join("t." + k for k in TEXT) + " FROM datas d LEFT JOIN texts t ON d.id = t.id")
MAX_RELEASED = 99_999_999
NORMAL, TOKEN, EFFECT, PENDULUM = 0x10, 0x4000, 0x20, 0x1000000
GET_ID = re.compile(rb"local\s+s\s*,\s*id(?:\s*,\s*o)?\s*=\s*GetID\(\)")


def signatures(path):
    """Match the complete rules data and effect text. Translated titles can differ."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        for code, *values in db.execute(QUERY):
            data, text = values[:len(DATA)], values[len(DATA):]
            if type(code) is not int or code <= 0:
                continue
            if (data[1] != 0 or any(type(v) is not int for v in data)
                    or not isinstance(text[0], str) or not text[0].strip()
                    or any(t is not None and not isinstance(t, str) for t in text)):
                # An invalid second declaration must invalidate this
                # source even if another database has a complete row.
                yield code, None
                continue
            yield code, (*data, *(v or "" for v in text))


def portable(script):
    """Require a self-naming script. Do not rewrite hard-coded references."""
    if script.is_symlink() or not script.is_file():
        return False
    raw = script.read_bytes()
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(b"--"):
            # Do not interpret the body of a Lua long comment as code.
            if re.match(rb"--\[=*\[", line):
                return False
            continue
        if not GET_ID.fullmatch(line):
            return False
        break
    else:
        return False
    # Also detect c123... table references and quoted script filenames.
    for token in re.findall(rb"0[xX][0-9a-fA-F]+|[0-9]+", raw):
        value = int(token, 16 if token[:2].lower() == b"0x" else 10)
        if MAX_RELEASED < value <= 999_999_999:
            return False
    return True


def mappings(cards, scripts, pre, environments):
    pool = set()
    for env in environments:
        data = json.loads(env.read_text(encoding="utf8"))
        if data["schema"] != "agent_ladder_environment/2":
            raise ValueError("unknown card pool format")
        pool.update(data["pool"])
    official, early, sources = defaultdict(set), defaultdict(set), defaultdict(set)
    for code, signature in signatures(cards):
        if signature is None:
            continue
        kind = signature[DATA.index("type")]
        if code <= MAX_RELEASED and (not kind & (NORMAL | TOKEN) or kind & (EFFECT | PENDULUM)):
            official[signature].add(code)
    for file in sorted(pre.glob("*.cdb")):
        if file.is_symlink() or not file.is_file():
            continue
        for code, signature in signatures(file):
            if MAX_RELEASED < code <= 999_999_999:
                sources[code].add(signature)
                if signature is not None:
                    early[signature].add(code)
    for signature, released in official.items():
        if len(released) != 1 or len(early.get(signature, ())) != 1:
            continue
        target, source = next(iter(released)), next(iter(early[signature]))
        if target not in pool or len(sources[source]) != 1:
            continue
        if (scripts / f"c{target}.lua").exists():
            continue
        candidate = scripts / f"c{source}.lua"
        original = pre / "script" / candidate.name
        if (portable(candidate) and not original.is_symlink() and original.is_file()
                and candidate.read_bytes() == original.read_bytes()):
            yield source, target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("cards", "scripts", "pre"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("environments", type=Path, nargs="+")
    options = parser.parse_args()
    for pair in sorted(mappings(options.cards, options.scripts, options.pre, options.environments)):
        print(*pair)
