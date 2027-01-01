"""Export just the active admin-managed pools for the shared engine installer."""
import json
from pathlib import Path
import sqlite3
import sys

from check_scripts import missing


def export(database, folder):
    if not database.exists():
        return
    with sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='pool_versions'").fetchone():
            return
        for game,raw in db.execute("SELECT s.ladder,p.rules FROM seasons s JOIN pool_versions p "
                                   "ON p.environment=s.environment WHERE s.status!='closed'"):
            if game not in ("md","ocg") or json.loads(raw)["ladder"]!=game:
                raise ValueError("invalid active pool")
            (folder/(game+".json")).write_bytes(raw)


def check(database, folder):
    for file in folder.glob("*.json"):
        lost=next(iter(missing(database,database.parent/"script",[file]).values()))
        previous=set(json.loads(file.read_bytes()).get("no_script",[]))
        if any(code not in previous for code,_ in lost):
            raise ValueError("candidate engine lacks an active script in "+file.stem)


if __name__=="__main__":
    op,db,out=sys.argv[1:]
    {"export":export,"check":check}[op](Path(db),Path(out))
