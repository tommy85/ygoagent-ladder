"""The release is independent of the web process, trainer and SDK payload."""
import hashlib
import io
import json
import sqlite3
from pathlib import Path
import zipfile

import pytest

from deploy.publish_duelframe import SCHEMAS, parse, publish
from tools.build_duelframe_pool import build


def candidate(folder, number, *, extra=False, bad_schema=False, mixed=False):
    source = dict(cards="a"*64,scripts="b"*64)
    data = {name:json.dumps(dict(schema=("broken" if bad_schema and name=="cards.json" else schema),
                version=number, source=source, scripts_sha256="c"*64, relation_source=source["scripts"],
                cards=("d"*64 if mixed else source["cards"]))).encode() for name,schema in SCHEMAS.items()}
    data["md/pool.json"] = json.dumps(dict(schema=SCHEMAS["md/pool.json"],environment="md",rules="md-test",
        database="f"*64,source_database="a"*64,rules_sha256="e"*64,pool=[1],limits={},no_script=[],
        columns=["passcode","original","name_code","type","attribute","race","level","attack","defense","setcode"],
        cards=[[1]*10])).encode()
    content = io.BytesIO()
    with zipfile.ZipFile(content,"w") as z:
        for name,raw in data.items():
            z.writestr(name,raw)
        if extra:
            z.writestr("extra.txt",b"unexpected")
    archive = content.getvalue()
    sha = lambda blob:hashlib.sha256(blob).hexdigest()
    files = {n:sha(v) for n,v in data.items()}
    identity = sha(json.dumps(files,sort_keys=True,separators=(",",":")).encode())
    index = dict(schema="duelframe.tables/1",environment="md",revision=number,id=identity,
                 archive=sha(archive),bytes=len(archive),files=files)
    raw = json.dumps(index).encode()
    (folder/"index.json").write_bytes(raw)
    (folder/(index["archive"]+".zip")).write_bytes(archive)
    return sha(raw)


def test_publication_selects_only_data_and_is_idempotent(tmp_path):
    static = tmp_path/"static"
    static.mkdir()
    sdk = static/"sdk.zip"
    sdk.write_bytes(b"previous")
    folder = static/"duelframe/md/v1"
    approved = candidate(tmp_path,10)
    with pytest.raises(ValueError):
        publish(tmp_path,static,"0"*64)
    assert not folder.exists()
    for _ in range(2):
        assert publish(tmp_path,static,approved)["revision"] == 10
    raw = (folder/"index.json").read_bytes()
    for version,extra in [(9,False),(11,True)]:
        with pytest.raises(ValueError):
            publish(tmp_path,static,candidate(tmp_path,version,extra=extra))
        assert (folder/"index.json").read_bytes() == raw
    for opt in ("bad_schema","mixed"):
        with pytest.raises(ValueError):
            publish(tmp_path,static,candidate(tmp_path,11,**{opt:True}))
        assert (folder/"index.json").read_bytes() == raw
    publish(tmp_path,static,candidate(tmp_path,12))
    assert (folder/"index.json").read_bytes() == (tmp_path/"index.json").read_bytes()
    status = json.loads((folder/"version.json").read_bytes())
    assert status["environment"]=="md" and status["version"]==12
    assert (folder/(status["manifest"]+".json")).read_bytes() == (tmp_path/"index.json").read_bytes()
    assert len(list(folder.glob("*.zip")))==2 and sdk.read_bytes()==b"previous"
    deploy = (Path(__file__).resolve().parents[1]/"deploy/install.sh").read_text()
    assert "--exclude /web/static/duelframe/" in deploy


def test_checksum_rejects_incomplete_archives_and_replaced_tables(tmp_path):
    static = tmp_path/"static"
    static.mkdir()
    approved = candidate(tmp_path,1)
    package, = tmp_path.glob("*.zip")
    package.write_bytes(package.read_bytes()[:-2])
    with pytest.raises(ValueError,match="corrupt package"):
        publish(tmp_path,static,approved)
    assert not list(static.iterdir())


@pytest.mark.parametrize("bad",[b'{"schema":"1","schema":"2"}',b'{"k":NaN}',b'[Infinity]'])
def test_rejects_ambiguous_json(bad):
    with pytest.raises(ValueError):
        parse(bad)


def test_ocg_and_md_do_not_share_versions_or_members(tmp_path):
    database,env = tmp_path/"cards.cdb",tmp_path/"environment.json"
    db = sqlite3.connect(database)
    db.executescript("""
        CREATE TABLE datas(id,alias,type,setcode,atk,attribute,race,level,def);
        INSERT INTO datas VALUES (1000,0,1,0,2000,1,2,5,1000),
            (1001,1000,1,0,2000,1,2,5,1000),(2000,0,2,0,0,0,0,0,0);
        CREATE TABLE texts(id,name);
    """)
    db.close()
    ref = tmp_path/"reference.db"
    ref.write_bytes(database.read_bytes())
    env.write_text(json.dumps(dict(schema="agent_ladder_environment/2",id="ocg-test",ladder="ocg",label="test",
                                  source_sha256={"cards.cdb":hashlib.sha256(ref.read_bytes()).hexdigest()},
                                  list_name="test",effective="2026-12-01",pool=[1000],limits={"1000":2})))
    ocg,static = tmp_path/"ocg",tmp_path/"static"
    static.mkdir()
    release = build(env,database,ocg,5)
    assert release["pool"]==1 and release["rows"]==2
    publish(tmp_path,static,candidate(tmp_path,9),"md")
    publish(ocg,static,release["manifest"],"ocg")
    for name,version in (("md",9),("ocg",5)):
        data = json.loads((static/"duelframe"/name/"v1/version.json").read_text())
        assert data["environment"]==name and data["version"]==version
    with pytest.raises(ValueError):
        publish(ocg,static,release["manifest"],"md")
    wal = database.with_name(database.name+"-wal")
    wal.touch()
    with pytest.raises(ValueError,match="clean database"):
        build(env,database,tmp_path/"dirty",6)
    wal.unlink()
    db = sqlite3.connect(database)
    db.execute("UPDATE datas SET atk=3100 WHERE id=1000")
    db.commit()
    db.close()
    with pytest.raises(ValueError,match="digest"):
        build(env,database,tmp_path/"bad",6)
    with pytest.raises(ValueError,match="rows changed"):
        build(env,database,tmp_path/"bad",6,reference=ref,deployed_sha256=hashlib.sha256(database.read_bytes()).hexdigest())
    db = sqlite3.connect(database)
    db.execute("UPDATE datas SET atk=2000,setcode=4099 WHERE id=1000")
    db.commit()
    db.close()
    path = tmp_path/"new"
    updated = build(env,database,path,6,reference=ref,deployed_sha256=hashlib.sha256(database.read_bytes()).hexdigest())
    publish(path,static,updated["manifest"],"ocg")
    with zipfile.ZipFile(path/(updated["archive"]+".zip")) as archive:
        assert json.loads(archive.read("ocg/pool.json"))["cards"][0][-1]==4099
