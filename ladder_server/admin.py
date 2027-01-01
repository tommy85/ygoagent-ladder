"""The administrator's side: one overview and a few actions, behind a key of its own."""

import asyncio
from collections import deque
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import time

from aiohttp import ClientError, web

from . import notify, sdk, usage, watch
from .decks import Refused

LOG = logging.getLogger("ladder")
SESSION = 12 * 3600


class Recent(logging.Handler):
    """The last lines of the log, for the page."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = deque(maxlen=200)

    def emit(self, record):
        self.lines.append({"time": record.created, "level": record.levelname, "text": record.getMessage()[:500]})


class Admin:
    def __init__(self, ladder, key):
        self.ladder, self.store, self.key = ladder, ladder.store, key
        self.sessions = {}
        self.cookie = "admin-test" if ladder.config.get("test") else "admin"  # cookies do not tell ports apart
        self.recent = Recent()
        LOG.addHandler(self.recent)

    def routes(self):
        return [web.get("/admin", self.page), web.post("/api/admin/login", self.login), web.post("/api/admin/logout", self.logout),
                web.get("/api/admin/overview", self.overview), web.get("/api/admin/usage", self.usage), web.post("/api/admin/act", self.act)]

    def allow(self, request):
        token = request.cookies.get(self.cookie, "")
        if self.sessions.get(token, 0) < time.time():
            self.sessions.pop(token, None)
            raise web.HTTPUnauthorized(text=json.dumps({"error": {
                "zh": "请先登录", "en": "log in first", "ja": "先にログインしてください"}}), content_type="application/json")

    async def page(self, _request):
        return web.FileResponse(Path(self.ladder.config["web"]) / "admin.html", headers={
            "Cache-Control": "no-cache", "Content-Security-Policy": "frame-ancestors 'none'"})

    async def login(self, request):
        body = await request.json()
        if not hmac.compare_digest(str(body["key"]).strip().encode(), self.key.encode()):
            await asyncio.sleep(1)
            LOG.warning("admin: a login with a wrong key")
            raise Refused("密钥不对", "wrong key", "キーが違います")
        now = time.time()
        self.sessions = {token: until for token, until in self.sessions.items() if until > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + SESSION
        response = web.json_response({"ok": True})
        response.set_cookie(self.cookie, token, max_age=SESSION, path="/api/admin", httponly=True, samesite="Strict",
                            secure=request.headers.get("X-Forwarded-Proto") == "https")
        return response

    async def logout(self, request):
        self.sessions.pop(request.cookies.get(self.cookie, ""), None)
        return web.json_response({"ok": True})

    # reading

    async def gateway_up(self):
        try:
            return await self.ladder.gateway("GET", "/health") is not None
        except (ClientError, OSError, asyncio.TimeoutError, ValueError):
            return False

    def machine(self):
        memory = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        size = lambda name: int(memory[name].split()[0]) * 1024
        disk = shutil.disk_usage(self.ladder.data)
        database = sum(path.stat().st_size for path in self.ladder.data.glob("ladder.sqlite3*"))
        backups = sorted((self.ladder.data / "backups").glob("*.sqlite3"))
        return {"load": os.getloadavg()[0], "cpus": os.cpu_count(), "memory_used": size("MemTotal") - size("MemAvailable"),
                "memory_total": size("MemTotal"), "disk_used": disk.used, "disk_total": disk.total, "database": database,
                "backup": backups[-1].stat().st_mtime if backups else None,
                **self.store.one("SELECT COUNT(replay_sha256) AS replays, COALESCE(SUM(replay_bytes), 0) AS replay_bytes FROM games")}

    def cards(self):
        """What deploy/update-cards.sh found and did, and what it was told."""
        try:
            value = json.loads((self.ladder.data / "cards.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            value = {}
        return {**value, "asked": self.ladder.switch("UPDATE_CARDS"), "auto": self.ladder.switch("AUTO_CARDS")}

    def deploying(self):
        """Whether deploy/install.sh or update-cards.sh holds the pause. It lifts it itself; after two hours it did not live to do so."""
        pause = self.ladder.data / "PAUSE"
        try:
            return pause.read_text() == "deploy\n" and time.time() - pause.stat().st_mtime < 7200
        except (OSError, ValueError):
            return False

    async def overview(self, request):
        self.allow(request)
        engine, gateway = await asyncio.gather(self.ladder.engine_up(), self.gateway_up())
        matches = ("SELECT m.id, s.ladder, ga.name AS a, gb.name AS b, m.created, m.finished, m.void_reason, "
                   "(SELECT COUNT(*) FROM games g WHERE g.match=m.id) AS games FROM matches m JOIN seasons s ON s.id=m.season "
                   "JOIN entries ea ON ea.id=m.a JOIN entries eb ON eb.id=m.b JOIN agents ga ON ga.id=ea.agent "
                   "JOIN agents gb ON gb.id=eb.agent WHERE m.status=? ORDER BY m.id DESC LIMIT ?")
        void = matches.replace("ORDER BY", "ORDER BY (SELECT COUNT(*) FROM games g WHERE g.match=m.id)=2 DESC,")  # those that can be restored first
        accounts = self.store.all("SELECT id, name, contact, origin, internal, sparring, status, created FROM accounts ORDER BY status!='pending', created")
        shared = {}
        for account in accounts:
            shared.setdefault(account["origin"], []).append(account["name"])
        for account in accounts:
            origin = account.pop("origin")
            account["same_network"] = [name for name in shared[origin] if name != account["name"]] if origin else []
            account["agents"] = [{"name": f"{r['name']} {r['version']}", "sdk": r["sdk"], "old": sdk.older(r["sdk"], sdk.NEWEST), "entries": self.store.all(
                "SELECT e.id, s.ladder, e.games, e.elo, e.off IS NOT NULL AS off FROM entries e JOIN seasons s ON s.id=e.season "
                "WHERE e.agent=? AND s.status != 'closed' ORDER BY s.ladder", r["id"])} for r in self.store.all(
                "SELECT id, name, version, sdk FROM agents WHERE account=? ORDER BY id", account["id"])]
        environments = [{"id": e.id, "ladder": e.ladder, "effective": e.effective, "pool": len(e.pool), "limits": len(e.limits),
                         "no_script": len(e.no_script)} for e in self.ladder.environments.values()]
        return web.json_response({
            "now": time.time(), "test": self.ladder.config.get("test", False), "engine": self.ladder.engine, "engine_up": engine, "gateway_up": gateway,
            "paused": self.ladder.switch("PAUSE"), "deploying": self.deploying(), "auto_approve": self.ladder.switch("AUTO_APPROVE"), "rooms": self.ladder.config["max_rooms"], "machine": self.machine(),
            "waiting": [{"ladder": entry["ladder"], "agent": f"{entry['name']} {entry['version']}", "deck": deck["name"]}
                        for entry, deck, *_ in self.ladder.waiting.values()],
            "playing": self.store.all(matches, "playing", 100), "done": self.store.all(matches, "done", 10), "void": self.store.all(void, "void", 30),
            "robot": notify.host(notify.address(self.ladder.data) or ""), "faults": list(watch.known(self.ladder.data).values()),
            "accounts": accounts,
            "seasons": self.store.all("SELECT s.ladder, s.number, s.environment, s.status, s.started, s.ends, s.decay, "
                                      "(SELECT COUNT(*) FROM matches m WHERE m.season=s.id AND m.status='done') AS matches, "
                                      "(SELECT COUNT(*) FROM matches m WHERE m.season=s.id AND m.status='void') AS void "
                                      "FROM seasons s ORDER BY s.id DESC"),
            "themes": self.ladder.kinds.text(), "themes_changed": self.ladder.kinds.changed.exists(),
            "environments": environments, "pools": self.ladder.pools.describe(), "cards": self.cards(), "log": list(self.recent.lines)[::-1]})

    async def usage(self, request):
        self.allow(request)
        await self.ladder.tally()
        found = await asyncio.to_thread(usage.report, self.ladder.data / "ladder.sqlite3", min(max(int(request.query.get("days", 30)), 1), 3650))
        return web.json_response({
            **found, "now": time.time(), "test": self.ladder.config.get("test", False), "rooms": self.ladder.config["max_rooms"],
            "online": len({row["name"].lower() for row in self.ladder.entries("e.id IN (SELECT value FROM json_each(?)) AND NOT c.sparring", json.dumps(list(self.ladder.online())))})})

    # actions

    async def act(self, request):
        self.allow(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        body = await request.json()
        action, answer = body["action"], {"ok": True}
        if action == "new-key":
            answer["secret"] = self.store.new_key(int(body["account"]))
        elif action == "show-key":
            answer["secret"] = self.store.key(int(body["account"]))
        elif action in ("approve", "disable"):
            self.store.set_account(int(body["account"]), status="active" if action == "approve" else "disabled")
        elif action in ("internal", "external"):
            self.store.set_account(int(body["account"]), internal=action == "internal")
        elif action in ("off-board", "on-board"):
            self.store.set_off(int(body["entry"]), action == "off-board")
            self.ladder.tables.clear()  # the rankings are read again at once
        elif action == "void":
            match = self.store.match(int(body["id"]))
            if match and match["status"] == "playing":
                await self.ladder.void(match, "admin")
            else:
                self.store.annul(int(body["id"]))
        elif action == "restore":
            self.store.restore(int(body["id"]))
        elif action == "robot":  # kept only if it takes a message
            url = str(body["url"]).strip()
            await asyncio.to_thread(notify.send, url, "通知已接通。有新注册或故障时会发到这里。")
            notify.set_address(self.ladder.data, url)
        elif action == "robot-off":
            notify.set_address(self.ladder.data, None)
        elif action in ("pause", "resume"):
            if action == "resume" and self.deploying():
                raise Refused("正在安装或更新，完成后会自动恢复匹配", "the ladder is being updated; matchmaking resumes by itself afterwards",
                              "更新中です。終わるとマッチングは自動で再開します")
            self.ladder.set_switch("PAUSE", action == "pause")
        elif action in ("approve-all", "approve-each"):
            self.ladder.set_switch("AUTO_APPROVE", action == "approve-all")
        elif action == "pool-update":
            self.ladder.pools.request(body.get("ladder"))
        elif action == "cards-update":  # a system service sees the file and does it
            self.ladder.set_switch("UPDATE_CARDS", True)
        elif action in ("cards-auto", "cards-by-hand"):
            self.ladder.set_switch("AUTO_CARDS", action == "cards-auto")
        elif action == "season-close":
            self.store.close_season(body["ladder"])
        elif action == "season-open":
            days = float(body["days"]) if body.get("days") else None
            self.store.open_season(self.ladder.environments[body["environment"]], days and time.time() + days * 86400)
        elif action == "themes":
            self.ladder.kinds.change(str(body["text"]))
            self.ladder.sort_decks()
        else:
            raise Refused("没有这个操作", "no such action", "この操作はありません")
        LOG.info("admin: %s %s", action, " ".join(str(body[k]) for k in ("account", "id", "ladder", "environment") if k in body))
        return web.json_response(answer)
