"""Generate and verify one effective ruleset and its matching client data."""
from datetime import datetime, timezone, timedelta
import io
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
from urllib.request import Request, urlopen
import zipfile

from deploy.publish_duelframe import verified
from tools.build_duelframe_pool import card_rows, encoded, sha
from tools.build_environment import ocg, own_cards, STATUS
from tools.check_scripts import missing
from . import decks

MD = "https://www.masterduelmeta.com/api/v1/"
OCG = "https://raw.githubusercontent.com/mycard/ygopro/server/lflist.conf"
PRINTS = Path(__file__).resolve().parents[1]/"tools/md_prints.json"


def fetch(url):
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0 (Agent Ladder)"}), timeout=45) as response:
        data = response.read(8*1024*1024+1)
    if not 0 < len(data) <= 8*1024*1024:
        raise ValueError("unexpected size of card list")
    return data


def md_sources(get):
    rows = {}
    for page in range(1, 31):
        batch = json.loads(get(MD+"cards?fields=name,konamiID,gameId,banStatus,release,rarity&sort=_id&limit=3000&page="+str(page)))
        if not isinstance(batch,list):
            raise ValueError("invalid MD page")
        if not batch:
            break
        for row in batch:
            if row["_id"] in rows:
                raise ValueError("overlapping MD pages")
            rows[row["_id"]] = row
    else:
        raise ValueError("MD catalogue incomplete")
    changes = json.loads(get(MD+"banlist-changes?limit=4&sort=-date"))
    return rows,changes


def moment(s):
    value = datetime.fromisoformat(s.replace("Z","+00:00"))
    if value.tzinfo is None:
        raise ValueError("missing effective timezone")
    return value


def md_rules(rows, changes, mapping, now):
    """The public feed can display next month's restrictions early."""
    status = {i:r.get("banStatus") for i,r in rows.items()}
    effective = None
    for change in sorted(changes,key=lambda x:moment(x["date"]),reverse=True):
        date = moment(change["date"])
        active = date<=now
        if active:
            effective = date.astimezone(timezone(timedelta(hours=9))).date().isoformat()
        for item in change["changes"]:
            ident = item["card"]["_id"]
            if ident not in status or status[ident] not in (item.get("from"),item.get("to")):
                raise ValueError("inconsistent pending MD restriction")
            status[ident] = item.get("to" if active else "from")
        if active:
            break
    if effective is None:
        raise ValueError("missing effective MD list")
    pool, limits = set(), {}
    for key,row in rows.items():
        if not row.get("release") or moment(row["release"])>now:
            continue
        mid = int(row["gameId"])
        if mid not in mapping:
            raise ValueError(f"update MD conversion catalogue first (ID {mid})")
        code = mapping[mid]
        pool.add(code)
        count = STATUS[status[key]] if status[key] else 3
        if limits.setdefault(code,count)!=count:
            raise ValueError("conflicting MD restrictions")
    return effective,pool,{k:v for k,v in limits.items() if v!=3}


def ocg_rules(folder, raw, database, now):
    conf = folder/"lflist.conf"
    conf.write_bytes(raw)
    dates = {}
    for line in raw.decode("utf-8-sig").splitlines():
        match = re.fullmatch(r"!(20\d\d)\.(\d{1,2})",line.strip())
        if match:
            date = datetime(int(match[1]),int(match[2]),1,tzinfo=timezone(timedelta(hours=9)))
            if date<=now:
                dates[date] = line.strip()[1:]
    date = max(dates)
    section = raw.decode("utf-8-sig").split("!"+dates[date]+"\n",1)
    if len(section)!=2 or "\n!" not in section[1]:
        raise ValueError("missing end of OCG list")
    lines = section[1].split("\n!",1)[0].splitlines()
    if ([x.strip() for x in lines if x.startswith("#")] != ["#forbidden","#limit","#semi limit"]
            or any(not re.fullmatch(r"\d+\s+[012](?:\s+.*)?",x) for x in lines if x.strip() and not x.startswith("#"))):
        raise ValueError("incomplete OCG list")
    cards = own_cards(database)
    pool,limits,_ = ocg(SimpleNamespace(lflist=conf,list=dates[date]),cards)
    merged = {}
    for code,count in limits.items():
        if merged.setdefault(cards[code][1],count)!=count:
            raise ValueError("conflicting OCG restrictions")
    return date.date().isoformat(),{cards[x][1] for x in pool},merged


def read_seed(index, payload):
    info = json.loads(index)
    if info["environment"]!="md" or sha(payload)!=info["archive"]:
        raise ValueError("invalid MD base data")
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        blobs = {name:z.read(name) for name in info["files"]}
    if {name:sha(raw) for name,raw in blobs.items()}!=info["files"]:
        raise ValueError("invalid MD base file")
    return blobs


def add_prints(data, pairs):
    mapping,art = dict(data["md"]),dict(data["md_artworks"])
    for mid,base in pairs:
        if (mid<=0 or mid==base or base in art or base not in mapping or
                mapping.get(mid,mapping[base])!=mapping[base] or art.get(mid,base)!=base):
            raise ValueError("inconsistent MD artwork")
        mapping[mid],art[mid] = mapping[base],base
    data["md"] = sorted(mapping.items())
    data["md_artworks"] = sorted(art.items())
    return mapping


def adapt(data, rows):
    """Keep the script generator's source pin and verify the live CDB overlay."""
    stats = {k:v for k,*v in data["cards"]}
    series = {k:v for k,*v in data["series"]}
    art = dict(data["artworks"])
    for row in rows:
        code,base = row[:2]
        if code not in stats and code!=base and base in stats and row[3:9]==stats[base]:
            stats[code],art[code] = stats[base],base
        if art.get(code,code)!=base or stats.get(code)!=row[3:9]:
            raise ValueError(f"conversion data needed for {code}")
        series[code] = sorted({row[9]>>i & 65535 for i in range(0,64,16)}-{0})
    data["cards"] = [[k,*v]for k,v in sorted(stats.items())]
    data["artworks"] = sorted(art.items())
    data["series"] = [[k,*v]for k,v in sorted(series.items()) if v]


def package(blobs, game, revision):
    files = {k:sha(v) for k,v in blobs.items()}
    output = io.BytesIO()
    with zipfile.ZipFile(output,"w") as z:
        for name,data in sorted(blobs.items()):
            entry = zipfile.ZipInfo(name,(2026,1,1,0,0,0))
            entry.create_system=3
            entry.external_attr=0o100644<<16
            z.writestr(entry,data,compress_type=zipfile.ZIP_DEFLATED)
    payload=output.getvalue()
    info=dict(schema="duelframe.tables/1",environment=game,revision=revision,id=sha(encoded(files)),
              files=files,archive=sha(payload),bytes=len(payload))
    index=encoded(info)
    with tempfile.TemporaryDirectory()as tmp:
        root=Path(tmp)
        (root/"index.json").write_bytes(index)
        (root/(info["archive"]+".zip")).write_bytes(payload)
        verified(root,sha(index),game)
    return index,payload


def build(game, previous, database, seed, revision, now=None, get=fetch):
    now = now or datetime.now(timezone.utc)
    blobs, hashes = {}, {}
    def download(url):
        raw=get(url)
        hashes[url]=sha(raw)
        return raw
    old = {}
    if seed:
        index,payload = seed
        if game=="md":
            blobs=read_seed(index,payload)
            old=json.loads(blobs["md/pool.json"])
        else:
            with zipfile.ZipFile(io.BytesIO(payload))as z:
                old=json.loads(z.read("ocg/pool.json"))
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        dbhash=sha(database.read_bytes())
        if game=="md":
            fmt=json.loads(blobs["cards.json"])
            mapping=add_prints(fmt,json.loads(PRINTS.read_bytes()))
            effective,pool,limits=md_rules(*md_sources(download),mapping,now)
            source=fmt["source"]["cards"]
        elif game=="ocg":
            effective,pool,limits=ocg_rules(folder,download(OCG),database,now)
            source=dbhash
        else:
            raise ValueError("unknown card environment")
        if (effective<previous.effective or not previous.pool<=pool or not set(limits)<=pool
                or effective==previous.effective and any(limits.get(k)!=previous.limits.get(k) for k in previous.pool)
                or len(limits)<len(previous.limits)*0.75 or len(pool)>len(previous.pool)*1.1):
            raise ValueError("outdated, incomplete or incompatible card pool")
        rules=dict(schema=decks.SCHEMA,id=f"{game}-{effective}-{revision}",ladder=game,
                   label=previous.label,list_name=effective+" 禁卡表",effective=effective,
                   as_of=now.date().isoformat(),sources=sorted(hashes),source_sha256={"cards.cdb":dbhash,**hashes},
                   unresolved=[],pool=sorted(pool),limits={str(k):v for k,v in limits.items()})
        path=folder/"rules.json"
        path.write_bytes(encoded(rules))
        lost=next(iter(missing(database,database.parent/"script",[path]).values()))
        rules["no_script"]=[k for k,_ in lost]
        if (set(rules["no_script"])-previous.no_script)&previous.pool:
            raise ValueError("existing card lost its script")
        rows=card_rows(database,dbhash,pool)
        if game=="md":
            original = {x[0]:x[:9] for x in old["cards"]}
            if any(x[0] in original and x[:9]!=original[x[0]] for x in rows):
                raise ValueError("existing MD card properties changed, update conversion data")
            adapt(fmt,rows)
            fmt["source"]["md"]["md-print-extensions.json"]=sha(PRINTS.read_bytes())
            blobs["cards.json"]=encoded(fmt)
        policy=dict(schema="duelframe.pool/1",environment=game,database=dbhash,source_database=source,
                    columns=["passcode","original","name_code","type","attribute","race","level","attack","defense","setcode"],
                    cards=rows,pool=rules["pool"],limits=rules["limits"],no_script=rules["no_script"])
        if (previous.effective==effective and old.get("rules")==previous.id and
                all(old.get(k)==v for k,v in policy.items()) and
                (game=="ocg" or json.loads(seed[0])["files"]["cards.json"]==sha(blobs["cards.json"]))):
            return None
        raw=encoded(rules)
        policy.update(rules=rules["id"],rules_sha256=sha(raw))
        blobs[game+"/pool.json"]=encoded(policy)
        index,payload=package(blobs,game,revision)
        return raw,index,payload
