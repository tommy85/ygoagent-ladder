"""Atomic, per-environment rules and DuelFrame snapshots for an open season."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
import io
import json
import logging
from pathlib import Path
import re
import time
import zipfile

from aiohttp import web

from . import decks, pool_build
from .decks import Refused
from tools.build_duelframe_pool import encoded, sha

LOG = logging.getLogger("ladder")
MODES = ("md","ocg")


@contextmanager
def update_lock(config):
    """Serialize the short commit with the installer and shared script update."""
    name = "agent-ladder-test" if config.get("test") else "agent-ladder"
    path = Path("/run/lock")/(name+".lock")
    if not path.exists():
        yield
        return
    import fcntl
    with path.open("rb") as lock:
        fcntl.flock(lock,fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield


@lru_cache(maxsize=8)
def static_rules(folder, mode, archive):
    if not re.fullmatch("[a-f0-9]{64}",archive):
        raise ValueError("invalid static archive id")
    payload = (folder/(archive+".zip")).read_bytes()
    if sha(payload)!=archive:
        raise ValueError("static archive checksum mismatch")
    with zipfile.ZipFile(io.BytesIO(payload)) as file:
        pool = json.loads(file.read(mode+"/pool.json"))
    return pool["rules"],pool["rules_sha256"]


class Pools:
    def __init__(self, ladder):
        self.ladder = ladder
        self.store = ladder.store
        self.static = Path(ladder.config["web"])/"static"/"duelframe"
        self.tasks = {}
        self.busy = set()
        self.status = {}
        for row in self.store.all("SELECT rules FROM pool_versions ORDER BY revision"):
            env = decks.decode_environment(row["rules"])
            ladder.environments[env.id] = env

    def current(self, mode):
        season = self.store.season(mode)
        return season, self.ladder.environments.get(season["environment"]) if season else None

    def installed(self, mode):
        _,env = self.current(mode)
        row = env and self.store.one("SELECT revision,environment,manifest,digest,archive,published FROM pool_versions "
                                     "WHERE ladder=? AND environment=?",mode,env.id)
        folder = self.static/mode/"v1"
        if (folder/"index.json").is_file():
            index = (folder/"index.json").read_bytes()
            info = json.loads(index)
            if (env and (not row or info["revision"]>row["revision"])
                    and static_rules(folder,mode,info["archive"])==(env.id,env.sha256)):
                return dict(revision=info["revision"],manifest=index,digest=sha(index),
                            archive=info["archive"],published=None)
        return row

    def snapshot(self, mode, current):
        if not current:
            return None
        if current["published"] is None:
            payload = (self.static/mode/"v1"/(current["archive"]+".zip")).read_bytes()
        else:
            payload = self.store.one("SELECT payload FROM pool_versions WHERE ladder=? AND revision=?",
                                     mode,current["revision"])["payload"]
        return current["manifest"],payload

    def describe(self):
        result = {}
        for mode in MODES:
            season,env = self.current(mode)
            if not env:
                continue
            current = self.installed(mode)
            result[mode] = dict(effective=env.effective, pool=len(env.pool), limits=len(env.limits),
                                missing=len(env.no_script), revision=current["revision"] if current else 0,
                                open=season["status"]=="open", **self.status.get(mode,{}))
        return result

    async def file(self, request):
        mode = request.match_info["mode"]
        name = request.match_info["file"]
        if mode not in MODES or not re.fullmatch(r"index\.json|version\.json|[a-f0-9]{64}\.(?:json|zip)",name):
            raise web.HTTPNotFound()
        current = self.installed(mode)
        blob = None
        if not current and name in ("index.json","version.json"):
            raise web.HTTPNotFound()
        if current:
            if name=="index.json":
                blob = current["manifest"]
            elif name=="version.json":
                blob = encoded(dict(environment=mode,version=current["revision"],manifest=current["digest"],
                                    id=json.loads(current["manifest"])["id"]))
        if blob is None and name not in ("index.json","version.json"):
            column,field = ("archive","payload") if name.endswith(".zip") else ("digest","manifest")
            match = self.store.one(f"SELECT {field} FROM pool_versions WHERE ladder=? AND {column}=?",mode,name.split(".")[0])
            if match:
                blob = match[field]
        headers = {"Cache-Control":"no-cache"}
        if blob is not None:
            return web.Response(body=blob,content_type="application/zip" if name.endswith(".zip") else "application/json",
                                headers=headers)
        f = self.static/mode/"v1"/name
        if not f.is_file() or f.is_symlink():
            raise web.HTTPNotFound()
        return web.FileResponse(f,headers=headers)

    def request(self, mode):
        if mode not in MODES:
            raise Refused("请选择 MD 或 OCG","Choose MD or OCG","MD または OCG を選択してください")
        if mode in self.tasks:
            return
        season,prev = self.current(mode)
        if not prev or season["status"]!="open":
            raise Refused("需要开放的赛季","No open season","開催中のシーズンがありません")
        self.status[mode] = dict(state="fetch",checked=time.time())
        self.tasks[mode] = asyncio.create_task(self.refresh(mode,season,prev))

    async def refresh(self, mode, season, previous):
        status=self.status[mode]
        try:
            now=datetime.now(timezone.utc)
            base=self.installed(mode)
            latest=self.store.one("SELECT max(revision) n FROM pool_versions WHERE ladder=?",mode)["n"] or 0
            static=self.static/mode/"v1"/"index.json"
            static_version=json.loads(static.read_bytes())["revision"] if static.is_file() else 0
            version=max(int(now.strftime("%Y%m%d"))*100+1,latest+1,static_version+1)
            seed=self.snapshot(mode,base)
            database=Path(self.ladder.config["cards"]).resolve()
            result=await asyncio.to_thread(pool_build.build,mode,previous,database,seed,version,now)
            if not result:
                status.update(state="same")
                return
            raw,manifest,payload=result
            new=decks.decode_environment(raw)
            if new.ladder!=mode or not new.pool<=self.ladder.cards.keys():
                raise ValueError("restart with the updated common database")
            status.update(state="wait",added=len(new.pool-previous.pool),
                          changed=sum(previous.limits.get(k)!=new.limits.get(k)
                                      for k in previous.limits.keys() | new.limits.keys()))
            self.busy.add(mode)
            while self.ladder.running(season["id"]):
                await asyncio.sleep(1)
            with update_lock(self.ladder.config):
                if (base!=self.installed(mode) or sha(database.read_bytes())!=json.loads(raw)["source_sha256"]["cards.cdb"]
                        or self.ladder.admin.deploying()):
                    raise ValueError("the base tables changed during refresh")
                self.activate(season,new,version,raw,manifest,payload)
            status.update(state="done")
        except Exception as exc:
            LOG.exception("pool refresh failed for %s",mode)
            status.update(state="failed",detail=str(exc)[:240])
        finally:
            self.busy.discard(mode)
            self.tasks.pop(mode,None)

    def activate(self,season,new,version,raw,manifest,payload):
        mode=new.ladder
        info=json.loads(manifest)
        if (info["environment"]!=mode or info["revision"]!=version or info["archive"]!=sha(payload)
                or new.sha256!=sha(raw)):
            raise ValueError("rules and client data do not match")
        with self.store.transaction():
            current=self.store.season(mode)
            if (not current or current["status"]!="open" or current["id"]!=season["id"]
                    or current["environment"]!=season["environment"]
                    or self.store.one("SELECT 1 FROM matches WHERE season=? AND status='playing'",season["id"])):
                raise ValueError("season changed during refresh")
            db=self.store.db
            db.execute("INSERT INTO pool_versions VALUES(?,?,?,?,?,?,?,?,?)",
                       (mode,version,new.id,raw,manifest,sha(manifest),info["archive"],payload,time.time()))
            db.execute("INSERT OR IGNORE INTO pool_boundaries SELECT ?,MAX(id),? FROM matches WHERE season=? GROUP BY season",
                       (season["id"],current["environment"],season["id"]))
            db.execute("UPDATE seasons SET environment=?,environment_sha256=? WHERE id=?",(new.id,new.sha256,season["id"]))
        self.ladder.environments[new.id]=new
        self.ladder.tables.clear()
        # Re-enter through the normal deck validator before pairing.
        for key,(entry,_,_,future) in list(self.ladder.waiting.items()):
            if entry["season"]==season["id"]:
                self.ladder.waiting.pop(key)
                if not future.done():
                    future.set_result(None)
