"""Export the deployed ladder environment as numeric data, without card text or artwork files."""
import argparse
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ladder_server.decks import load_cards, load_environment  # noqa: E402


def encoded(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def card_rows(database, expected, pool):
    """Use one verified, private SQLite snapshot for the alias and property queries."""
    if any(database.with_name(database.name+ext).exists() for ext in ("-wal","-journal")):
        raise ValueError("export a clean database snapshot first")
    raw = database.read_bytes()
    if sha(raw)!=expected:
        raise ValueError("card database does not match the approved digest")
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp)/"cards.cdb"
        snapshot.write_bytes(raw)
        catalogue = load_cards(snapshot)
        with closing(sqlite3.connect(snapshot.as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
            query = "SELECT id,attribute,race,level,def,setcode FROM datas ORDER BY id"
            for code,attr,race,level,defense,series in db.execute(query):
                card = catalogue[code]
                if card.own in pool:
                    rows.append([code,card.own,card.base,card.type,attr or 0,race or 0,level or 0,
                                 card.attack,defense or 0,series or 0])
    if {row[1] for row in rows}!=pool or not pool.issubset({row[0] for row in rows}):
        raise ValueError("database does not cover the current card pool")
    return rows


def build(environment, database, out, version, *, reference=None, deployed_sha256=None):
    rules = environment.read_bytes()
    env = load_environment(environment)
    if (env.sha256 != sha(rules) or env.ladder not in ("ocg","md") or not env.id.startswith(env.ladder+"-")
            or type(version) is not int or not 0<version<2**53 or not env.no_script<=env.pool
            or not env.limits.keys()<=env.pool):
        raise ValueError("expected a stable ladder environment and a positive version number")
    source = json.loads(rules)["source_sha256"]["cards.cdb"]
    installed = deployed_sha256 or source
    rows = card_rows(database,installed,env.pool)
    if source != installed:
        # The server may have installed an updated database independently
        # of the eligibility list. Check every in-pool printing. A series
        # update is exported explicitly, never inherited from the old DB.
        if reference is None:
            raise ValueError("supply the original database referenced by the eligibility list")
        previous = card_rows(reference,source,env.pool)
        if [x[:-1] for x in previous] != [x[:-1] for x in rows]:
            raise ValueError("the ladder card rows changed, rebuild the environment and its mappings together")
    data = dict(schema="duelframe.pool/1",environment=env.ladder,rules=env.id,rules_sha256=env.sha256,
                database=installed,source_database=source,columns=["passcode","original","name_code","type",
                "attribute","race","level","attack","defense","setcode"],cards=rows,
                pool=sorted(env.pool),limits=env.limits,no_script=sorted(env.no_script))
    raw = encoded(data)
    out.mkdir(parents=True,exist_ok=False)
    result = dict(environment=env.ladder,version=version,pool=len(env.pool),rows=len(rows),rules=env.id,
                  database=installed,pool_sha256=sha(raw))
    if env.ladder=="md":
        # The DuelFrame builder joins this file to the full conversion tables.
        (out/"pool.json").write_bytes(raw)
        return result
    name = "ocg/pool.json"
    stream = io.BytesIO()
    with zipfile.ZipFile(stream,"w") as z:
        info = zipfile.ZipInfo(name,(2026,1,1,0,0,0))
        info.create_system = 3
        info.external_attr = 0o100644 << 16
        z.writestr(info,raw,compress_type=zipfile.ZIP_DEFLATED)
    archive = stream.getvalue()
    files = {name:sha(raw)}
    index = dict(schema="duelframe.tables/1",environment=env.ladder,revision=version,id=sha(encoded(files)),
                 files=files,archive=sha(archive),bytes=len(archive))
    (out/(index["archive"]+".zip")).write_bytes(archive)
    (out/"index.json").write_bytes(encoded(index))
    return dict(result,manifest=sha(encoded(index)),id=index["id"],archive=index["archive"],bytes=len(archive))


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("environment","database","out"):
        parser.add_argument("--"+key,type=Path,required=True)
    parser.add_argument("--version",type=int,required=True)
    parser.add_argument("--reference",type=Path,help="original cards.cdb if the ladder has since updated it")
    parser.add_argument("--deployed-sha256",help="verified digest of the deployed database")
    args = parser.parse_args()
    print(json.dumps(build(args.environment,args.database,args.out,args.version,
                           reference=args.reference,deployed_sha256=args.deployed_sha256)))
