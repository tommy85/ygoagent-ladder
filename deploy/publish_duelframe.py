"""Install an approved DuelFrame data release under the ladder's existing static route.

Run as a deployment operator. The input consists of an index and the named
archive, validated by DuelFrame's build command before transfer. No Python,
game files, models or executable attachments are accepted as data members.
"""
import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile

SCHEMAS = {
    "cards.json": "duelframe.cards/1",
    "md/pool.json": "duelframe.pool/1",
    "md/declarations.json": "duelframe.declarations/1",
    "md/effects.json": "mirrorforce.md.effects/21",
    "md/order.json": "duelframe.md.order/1",
    "md/traits.json": "duelframe.traits/1",
    "md/hand_limit.json": "mirrorforce_v7_ordinary_hand_limit/v2",
    "room/asks.json": "mirrorforce.room.asks/4",
}
OCG = {"ocg/pool.json":"duelframe.pool/1"}
HEX = re.compile("[a-f0-9]{64}")
LIMIT = 16 * 1024 * 1024


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def require(value, message):
    if not value:
        raise ValueError(message)


def parse(raw):
    def fields(pairs):
        obj = dict(pairs)
        require(len(obj)==len(pairs),"duplicate JSON field")
        return obj

    def invalid(_):
        raise ValueError("non-finite number")
    return json.loads(raw.decode("utf8"),object_pairs_hook=fields,parse_constant=invalid)


def source_file(folder, name, limit):
    path = folder/name
    require(not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= limit,"invalid release file")
    with path.open("rb") as f:
        data = f.read(limit+1)
    require(0 < len(data) <= limit,"invalid release length")
    return data


def verified(source, expected, environment="md"):
    require(environment in ("md","ocg"),"unknown environment")
    schemas = SCHEMAS if environment=="md" else OCG
    raw = source_file(source,"index.json",16384)
    require(digest(raw)==expected,"approval digest does not match index")
    m = parse(raw)
    require(set(m)=={"schema","environment","revision","id","files","archive","bytes"}
            and m["schema"]=="duelframe.tables/1" and m["environment"]==environment
            and type(m["revision"]) is int and 0 < m["revision"] < 2**53
            and type(m["bytes"]) is int and 0 < m["bytes"] <= LIMIT and set(m["files"])==schemas.keys()
            and HEX.fullmatch(m["archive"]),"unsupported manifest")
    require(m["id"]==digest(json.dumps(m["files"],sort_keys=True,separators=(",",":")).encode()),
            "data identity mismatch")
    archive = source_file(source,m["archive"]+".zip",LIMIT)
    require(digest(archive)==m["archive"] and len(archive)==m["bytes"],"corrupt package")
    sources = {}
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        require(len(z.namelist())==len(schemas) and set(z.namelist())==schemas.keys(),"unexpected data files")
        for member in z.infolist():
            require(0 < member.file_size <= LIMIT and member.filename==member.orig_filename
                    and member.compress_type in (0,8),"invalid data entry")
            data = z.read(member)
            obj = parse(data)
            require(digest(data)==m["files"][member.filename] and isinstance(obj,dict)
                    and obj.get("schema")==schemas[member.filename], "incompatible table schema or digest")
            sources[member.filename] = obj
    table = sources[environment+"/pool.json"]
    require(table.get("environment")==environment and set(table)=={"schema","environment","pool","limits","no_script",
            "rules","rules_sha256","cards","database","source_database","columns"}
            and all(HEX.fullmatch(table[k]) for k in ("database","source_database","rules_sha256"))
            and table["columns"]==["passcode","original","name_code","type","attribute","race","level","attack","defense","setcode"]
            and table["rules"].startswith(environment+"-"),"wrong ladder rules")
    pool = set(table["pool"])
    require(pool and len(pool)==len(table["pool"]) and all(type(x) is int and x>0 for x in pool)
            and set(table["no_script"])<=pool and all(k.isdecimal() and int(k) in pool and type(v) is int and v in range(3)
                 for k,v in table["limits"].items()),"invalid ladder pool")
    rows = table["cards"]
    require(len(rows)==len({r[0] for r in rows}) and all(len(r)==10 and all(type(x) is int for x in r)
            and r[1] in pool for r in rows) and pool=={r[1] for r in rows}
            and pool<={r[0] for r in rows},"invalid ladder card rows")
    if environment=="ocg":
        return raw,m,archive
    source = sources["md/effects.json"]["source"]
    require(all(HEX.fullmatch(source[key]) for key in ("cards","scripts"))
            and all(sources[n]["source"] == source for n in ("md/order.json","md/traits.json","room/asks.json"))
            and source["cards"] == table["source_database"] == sources["cards.json"]["source"]["cards"]
            and source["cards"] == sources["md/declarations.json"]["cards"]
            and source["scripts"] == sources["cards.json"]["relation_source"]
            and HEX.fullmatch(sources["md/hand_limit.json"]["scripts_sha256"]),"mixed table sources")
    return raw,m,archive


def install_file(path, data):
    # Only data approved for public distribution is ever staged here.
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as temp:
        tmp = Path(temp.name)
        temp.write(data)
        temp.flush()
        os.fsync(temp.fileno())
    try:
        tmp.chmod(0o644)
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def publish(source, static, approved, environment="md"):
    raw,m,archive = verified(source,approved,environment)
    require(static.is_dir() and not static.is_symlink(),"missing ladder static directory")
    folder = static
    for component in ("duelframe",environment,"v1"):
        folder = folder/component
        require(not folder.is_symlink(),"unexpected data directory")
        folder.mkdir(exist_ok=True)
        folder.chmod(0o755)
    fd = os.open(folder,os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        current = folder/"index.json"
        old = None
        if current.exists():
            old = source_file(folder,"index.json",16384)
            require(old==raw or parse(old)["revision"] < m["revision"],"stale or reused release number")
        bundle = folder/(m["archive"]+".zip")
        if bundle.exists():
            require(source_file(folder,bundle.name,LIMIT)==archive,"published package differs")
        else:
            install_file(bundle,archive)
        named = folder/(approved+".json")
        if not named.exists():
            install_file(named,raw)
        else:
            require(source_file(folder,named.name,16384)==raw,"immutable manifest changed")
        if old!=raw:
            install_file(current,raw)
        version = dict(environment=environment,version=m["revision"],id=m["id"],manifest=approved)
        install_file(folder/"version.json",json.dumps(version,sort_keys=True,separators=(",",":")).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    return dict(environment=environment,revision=m["revision"],id=m["id"],bytes=m["bytes"])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source",type=Path)
    p.add_argument("--sha256",required=True,help="approved SHA-256 of index.json from the release build")
    p.add_argument("--test",action="store_true",help="use the isolated test ladder")
    p.add_argument("--environment",choices=("md","ocg"),required=True)
    args = p.parse_args()
    name = "agent-ladder-test" if args.test else "agent-ladder"
    print(json.dumps(publish(args.source,Path("/opt")/name/"ladder/web/static",args.sha256,args.environment)))


if __name__=="__main__":
    main()
