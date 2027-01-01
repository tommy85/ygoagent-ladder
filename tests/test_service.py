"""The service against a stand-in gateway: matchmaking, callbacks, scoring, forfeits and voids."""

import asyncio
import hashlib
import hmac
import http.server
import io
import json
import os
import random
import sqlite3
import struct
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
import zipfile

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from ladder_server import app as service, decks, notify, pairing, rating, sdk, usage, watch
from ladder_server.store import Store

KEY = "secret"
YDK = "#main\n" + "\n".join(str(c) for c in range(1, 15) for _ in range(3)) + "\n#extra\n!side\n"


def replay_of(*mains):
    body = bytes(80) + struct.pack("<4I", 8000, 5, 1, 0)
    for main in mains:
        body += struct.pack(f"<I{len(main)}I", len(main), *main) + struct.pack("<I", 0)
    return b"yrp1" + struct.pack("<7I", 0x1362, 0, 0, len(body), 0, 0, 0) + body


class Gateway:
    def __init__(self):
        self.sessions, self.closed, self.broken = {}, [], False
        self.slow, self.fails = asyncio.Event(), False  # cleared: rooms do not open; fails: they do not open in the end either
        self.slow.set()
        self.refused = None  # a player whose rooms are refused

    def app(self):
        app = web.Application()
        app.add_routes([web.get("/health", self.health), web.post("/api/sessions", self.create), web.get("/api/sessions/{id}", self.get),
                        web.post("/api/sessions/{id}/close", self.close)])
        return app

    async def create(self, request):
        assert request.headers["X-PVP-Internal-Key"] == KEY
        if self.broken:
            raise web.HTTPServiceUnavailable()
        body = await request.json()
        await self.slow.wait()
        if self.fails:
            raise web.HTTPServiceUnavailable()
        if self.refused in [player["name"] for player in body["players"].values()]:
            raise web.HTTPInternalServerError()
        name = f"s{len(self.sessions) + 1}"
        self.sessions[name] = {"body": body, "status": "waiting", "connections": {
            side: {"connected": False, "disconnected_at": None} for side in "ab"}}
        return web.json_response({"session": {"id": name}, "native": {"player_codes": {"a": name + "a", "b": name + "b"}}})

    async def health(self, _request):
        return web.json_response({"ok": True})

    async def get(self, request):
        return web.json_response(self.sessions[request.match_info["id"]])

    async def close(self, request):
        self.closed.append(request.match_info["id"])
        return web.json_response({})


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "FRESH", -1)
    monkeypatch.setattr(service, "PLACED", 2)
    with sqlite3.connect(tmp_path / "cards.cdb") as db:
        db.execute("CREATE TABLE datas(id, ot, alias, setcode, type, atk)")
        db.execute("CREATE TABLE texts(id, name)")
        db.executemany("INSERT INTO datas VALUES(?,3,0,1,33,?)", [(i, i) for i in range(1, 20)])
    for name in ("environments", "kinds", "web/static", "pvp"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "web/index.html").write_text("page")
    (tmp_path / "ENGINE").write_text("core test")
    (tmp_path / "kinds/themes.json").write_text(json.dumps({"themes": [
        {"id": "sixteen", "name": {"zh": "十六", "en": "Sixteen", "ja": "16"}, "cards": [16], "need": 1}]}))
    (tmp_path / "kinds/series.json").write_text(json.dumps({"1": ["一", "One", "1"]}))
    for ladder in ("md", "ocg"):
        (tmp_path / f"environments/{ladder}.json").write_text(json.dumps({
            "schema": "agent_ladder_environment/2", "id": ladder + "-1", "ladder": ladder, "label": ladder, "list_name": "l",
            "effective": "2026-12-04", "pool": list(range(1, 20)), "limits": {"15": 0}}))
    store = Store(tmp_path / "data/ladder.sqlite3")
    for ladder in ("md", "ocg"):
        store.open_season(decks.load_environment(tmp_path / f"environments/{ladder}.json"))
    return tmp_path, store


def scenario(world, body, **options):
    path, store = world

    async def run():
        gateway = Gateway()
        async with TestServer(gateway.app()) as backend:
            ladder = service.Ladder({
                "data": path / "data", "cards": path / "cards.cdb", "environments": path / "environments", "kinds": path / "kinds", "web": path / "web",
                "sdk": path / "sdk.zip", "engine": path / "ENGINE", "pvp_url": str(backend.make_url("")).rstrip("/"), "pvp_key": KEY, "pvp_replays": path / "pvp",
                "public_host": "h", "tcp_port": 6009, "max_rooms": options.get("rooms", 4),
                "admin_key": "admin-key", "engine_port": backend.port})
            async with TestClient(TestServer(ladder.app())) as client:
                await body(Bench(path, store, gateway, ladder, client))
    asyncio.run(run())


class Bench:
    def __init__(self, path, store, gateway, ladder, client):
        self.path, self.store, self.gateway, self.ladder, self.client = path, store, gateway, ladder, client

    async def post(self, url, body, key=None, status=200):
        response = await self.client.post(url, json=body, headers={"Authorization": "Bearer " + key} if key else {})
        value = await response.json()
        assert response.status == status, value
        return value

    async def get(self, url, status=200):
        response = await self.client.get(url)
        assert response.status == status
        return await response.json()

    async def agent(self, name, ladder="md", internal=False, ydk=YDK):
        account = await self.post("/api/register", {"name": "acc " + name, "contact": "member " + name})
        key = account["key"]
        self.store.set_account(account["id"], status="active", internal=internal)
        entered = await self.post("/api/enter", {"ladder": ladder, "agent": name, "version": "1",
                                                 "decks": [{"name": "deck " + name, "ydk": ydk}]}, key)
        return {"key": key, "entry": entered["entry"], "deck": entered["decks"][0]["digest"], "name": name}

    def wait(self, agent, slot="s", **more):
        return self.post("/api/wait", {"entry": agent["entry"], "slot": slot, "deck": agent["deck"], **more}, agent["key"])

    async def pair(self, one, two, turns=({}, {})):
        first, second = await asyncio.gather(self.wait(one, **turns[0]), self.wait(two, **turns[1]))
        return first["match"], second["match"]

    async def event(self, match, number, winner, replay=None, session=None, sign=KEY, **more):
        session = session or self.store.match(match)["session"]
        info = None
        if replay is not None:
            file = self.path / "pvp" / f"{match}-{number}-{len(replay)}.yrp"
            file.write_bytes(replay)
            info = {"path": str(file), "sha256": hashlib.sha256(replay).hexdigest()}
        raw = json.dumps({"event_id": f"e{number}", "session_id": session, "match_id": str(match), "game_number": number,
                          "winner": winner, "reason": 1, "turns": 4, "replay": info, **more}).encode()
        return await self.client.post("/api/internal/duel-events", data=raw, headers={
            "X-PVP-Signature": hmac.new(sign.encode(), raw, hashlib.sha256).hexdigest()})


MAIN = [c for c in range(1, 15) for _ in range(3)]
GOOD = replay_of(MAIN, MAIN)


def test_a_match_from_pairing_to_the_page(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        one, two = await t.pair(a, b)
        assert one["id"] == two["id"] and one["code"] != two["code"] and one["goes_first"] != two["goes_first"]
        assert (await t.wait(a))["match"]["code"] == one["code"]  # a restarted agent gets its match back
        room = t.gateway.sessions["s1"]["body"]
        assert "time_limit" not in room  # the thinking time of a turn is the gateway's own setting, see deploy/agent-ladder-gateway.service
        assert room["seat_plan"] == {"a": 0, "b": 1} and room["continuous_series"] and len(room["decks"]["a"]["main"]) == 42
        reply = await (await t.event(one["id"], 1, "a", GOOD)).json()
        assert reply["next_game"]["seat_plan"] == {"b": 0, "a": 1} and reply["next_game"]["game_number"] == 2
        assert reply["next_game"]["seed"] != room["seed"]
        again = await (await t.event(one["id"], 1, "b", GOOD)).json()  # a repeat changes nothing
        assert again["next_game"] == reply["next_game"]
        assert (await t.get("/api/ladders/md"))["matches"] == 0  # half a match is not public
        await t.get(f"/api/matches/{one['id']}", 404)
        assert (await (await t.event(one["id"], 2, "a")).json())["series_finished"]
        table = await t.get("/api/ladders/md")
        assert table["matches"] == 1 and [x["games"] for x in table["agents"]] == [2, 2]
        winner = table["agents"][0]
        assert winner["elo"] > 1500 > table["agents"][1]["elo"] and winner["first"] == [1, 0, 1] and winner["form"] == ["w", "w"]
        assert winner["placed"] and winner["decks"][0]["name"]["en"] == "One" and winner["player"] == "acc " + winner["name"]
        assert table["latest"]["a"]["agent"]["player"].startswith("acc ") and "member" not in json.dumps(table)
        await t.event(one["id"], 2, "a", GOOD)  # the late replay is attached, the score is not counted twice
        assert (await t.get("/api/ladders/md"))["agents"][0]["elo"] == winner["elo"]
        games = (await t.get("/api/ladders/md/matches"))["matches"][0]["games"]
        assert [g["replay"] for g in games] == [True, True] and [g["winner"] for g in games] == ["a", "a"]
        download = await t.client.get(f"/api/replays/{one['id']}-2.yrp")
        assert await download.read() == GOOD and "attachment" in download.headers["Content-Disposition"]
        assert await t.get(f"/api/matches/{one['id']}") == (await t.get("/api/ladders/md/matches"))["matches"][0]
        # the player, a page of another site, may read a replay, and nothing else here
        player = (await t.get("/api/ladders"))["player"]
        assert player.startswith("https://") and download.headers["Access-Control-Allow-Origin"] == player
        for path in ("/api/ladders/md", "/api/ladders/md/replays.zip", "/api/admin/overview"):
            other = await t.client.get(path, headers={"Origin": player})
            assert "Access-Control-Allow-Origin" not in other.headers, path
        archive = await t.client.get("/api/ladders/md/replays.zip")
        assert (await archive.read())[:2] == b"PK"
        page = await t.get(f"/api/ladders/md/agents/{winner['id']}")
        assert page["rank"] == 1 and len(page["history"]) == 1 and page["opponents"][0]["agent"]["name"] in "AB"
        assert (await t.get("/api/ladders/ocg"))["matches"] == 0
        by_deck = await t.get("/api/ladders/md/decks")
        assert by_deck["decks"][0]["agents"] == 2 and by_deck["decks"][0]["first"] == [1, 0, 2]
        assert [r["agent"]["name"] for r in by_deck["ranks"]] == [winner["name"], table["agents"][1]["name"]]
        assert by_deck["ranks"][0]["first"] == [1, 0, 1] and not by_deck["ranks"][0]["placed"]
        kind = table["decks"][0][0]
        assert (await t.get(f"/api/ladders/md/matches?deck={kind}"))["total"] == 1
        assert (await t.get("/api/ladders/md/matches?deck=99"))["total"] == 0
        cards = await t.client.get("/files/cards.cdb.gz")
        assert (await cards.read())[:2] == b"\x1f\x8b"
        assert (await t.client.get("/files/cards.cdb.gz", headers={"If-None-Match": cards.headers["ETag"]})).status == 304
    scenario(world, body)


@pytest.mark.parametrize("told_by", ["file", "program"])
@pytest.mark.parametrize("second", ["", "A", "B", "AB"])  # who chooses to go second
def test_each_side_decides_in_one_game_who_goes_first(world, monkeypatch, second, told_by):
    mains = {"A": MAIN, "B": MAIN[3:] + [16] * 3}

    async def body(t):
        wants = {name: "second" if name in second else "first" for name in "AB"}
        # what the program asks for with a match goes before the deck's file
        lines = wants if told_by == "file" else {name: "first" if wants[name] == "second" else "second" for name in "AB"}
        people = [await t.agent(name, ydk="\n".join([f"#Turn: {lines[name].title()}", "#main", *map(str, mains[name]), "#extra", "!side", ""])) for name in "AB"]
        turns = [{"turn": wants[name]} if told_by == "program" else {} for name in "AB"]

        async def play():
            given = dict(zip("AB", await t.pair(*people, turns)))
            match = t.store.match(given["A"]["id"])
            side = {name: "a" if match["a"] == agent["entry"] else "b" for name, agent in zip("AB", people)}
            other = {"A": "B", "B": "A"}
            deciding = sorted("AB", key=side.get)  # a in the first game, b in the second
            firsts = [other[name] if name in second else name for name in deciding]
            for name in "AB":
                assert given[name]["first"] == [first == name for first in firsts] and given[name]["goes_first"] == (firsts[0] == name)
            return match, side, firsts, other

        match, side, firsts, other = await play()
        plan = t.gateway.sessions["s1"]["body"]
        for number, first in enumerate(firsts, 1):
            assert (plan["game_number"], plan["required_first_player"]) == (number, side[first])
            assert plan["seat_plan"] == {side[first]: 0, side[other[first]]: 1} and plan["seed"] == json.loads(match["seeds"])[number - 1]
            plan = (await (await t.event(match["id"], number, side["A"], replay_of(mains[first], mains[other[first]]))).json())["next_game"]
        assert plan is None
        shown = (await t.get("/api/ladders/md/matches"))["matches"][0]
        assert [(g["first"], g["replay"]) for g in shown["games"]] == [(side[first], True) for first in firsts]
        for agent in (await t.get("/api/ladders/md"))["agents"]:
            assert agent["first"][2] == firsts.count(agent["name"]) and agent["second"][2] == firsts.count(other[agent["name"]])
        match, side, firsts, _ = await play()  # and one that nobody plays: only B comes
        monkeypatch.setattr(service, "ARRIVE", -1)
        t.gateway.sessions["s2"]["connections"][side["B"]] = {"connected": True}
        await t.ladder.watch()
        assert t.store.all("SELECT first, winner FROM games WHERE match=? ORDER BY number", match["id"]) == [{"first": side[first], "winner": side["B"]} for first in firsts]
    scenario(world, body)


def test_who_goes_second_by_choice_has_no_handicap(world):
    """Whoever decides wins, in every game. C goes second in all of them, and that alone does not lift it above D."""
    async def body(t):
        a, b, d = [await t.agent(name) for name in "ABD"]
        c = await t.agent("C", ydk="#turn:second\n" + YDK)
        for pair in ((a, b), (c, d)) * 4:
            match = (await t.pair(*pair))[0]["id"]
            for number, decides in enumerate("ab", 1):
                await t.event(match, number, decides)
        elo = {agent["name"]: agent["elo"] for agent in (await t.get("/api/ladders/md"))["agents"]}
        assert elo["C"] == pytest.approx(elo["D"], abs=0.1) and t.store.season("md")["first_edge"] > 50
    scenario(world, body)


def test_a_finished_match_is_not_handed_out_again(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = (await t.pair(a, b))[0]["id"]
        asked = asyncio.create_task(t.post("/api/wait", {"entry": a["entry"], "slot": "s", "deck": a["deck"], "done": match}, a["key"]))
        await asyncio.sleep(0.7)
        assert not asked.done()
        for number in (1, 2):
            await t.event(match, number, "a")
        again = await t.wait(b)
        assert again["match"]["id"] == (await asked)["match"]["id"] != match
    scenario(world, body)


async def until(condition):
    async def poll():
        while not condition():
            await asyncio.sleep(0.02)
    await asyncio.wait_for(poll(), 10)


def test_a_slot_that_asks_again_while_its_room_opens_gets_the_same_match(world):
    async def body(t):
        a, b, c = [await t.agent(name) for name in "ABC"]
        t.gateway.slow.clear()
        asked = [asyncio.create_task(t.wait(p)) for p in (a, b)]
        await until(lambda: t.store.playing())
        asked += [asyncio.create_task(t.wait(a)), asyncio.create_task(t.wait(c))]
        await asyncio.sleep(0.5)
        t.gateway.slow.set()
        one, two, again, other = [answer["match"] for answer in await asyncio.gather(*asked)]
        assert one["id"] == two["id"] == again["id"] and one["code"] == again["code"] and other is None
        assert len(t.store.playing()) == 1 and not t.ladder.opening
    scenario(world, body)


def test_a_slot_that_left_gets_no_match(world):
    async def body(t):
        a, b, c = [await t.agent(name) for name in "ABC"]
        matches = lambda: [(row["status"], row["void_reason"]) for row in t.store.all("SELECT status, void_reason FROM matches ORDER BY id")]

        def leave(agent):
            return t.post("/api/leave", {"slots": ["s", "never seen"]}, agent["key"])

        t.ladder.set_switch("PAUSE", True)
        asked = [asyncio.create_task(t.wait(p)) for p in (a, b)]
        await until(lambda: len(t.ladder.waiting) == 2)
        assert await leave(a) == {"left": 2}  # its program is ending: out of the queue at once; B's slot of the same name stays
        assert len(t.ladder.waiting) == len(t.ladder.queue_now()) == 1 and (await asked[0])["match"] is None
        t.gateway.slow.clear()
        asked[0] = asyncio.create_task(t.wait(a))
        await until(lambda: len(t.ladder.waiting) == 2)
        t.ladder.set_switch("PAUSE", False)
        await until(lambda: t.store.playing())
        await leave(a)  # while their room is being opened: neither knows of the match yet, so there is none
        t.gateway.slow.set()
        assert [answer["match"] for answer in await asyncio.gather(*asked)] == [None, None]
        assert matches() == [("void", "left")] and t.gateway.closed == ["s1"] and not t.ladder.leaving and not t.ladder.opening
        assert len(t.ladder.queue_now()) == 1  # B has not waited for nothing
        t.ladder.set_switch("PAUSE", True)
        gone = asyncio.create_task(t.wait(c))
        await until(lambda: t.ladder.waiting)
        gone.cancel()  # a program that ended without a word: its request is dropped, long before it would run out
        await until(lambda: not t.ladder.waiting)
        assert not t.ladder.leaving
        for back, outcome in ((False, ("void", "left")), (True, ("playing", None))):
            t.ladder.set_switch("PAUSE", True)
            t.gateway.slow.clear()
            asked = [asyncio.create_task(t.wait(p)) for p in (b, c)]
            await until(lambda: len(t.ladder.waiting) == 2)
            t.ladder.set_switch("PAUSE", False)
            await until(lambda: len(matches()) == 2 + back)
            asked[1].cancel()  # dropped while their room is being opened
            await until(lambda: t.ladder.leaving)
            if back:  # the line had only broken, and it asks again before the room is there: the match is played
                asked[1] = asyncio.create_task(t.wait(c))
                await until(lambda: not t.ladder.leaving)
            t.gateway.slow.set()
            answers = [answer["match"] for answer in await asyncio.gather(*asked[:1 + back])]
            assert matches()[1 + back] == outcome and [bool(answer) for answer in answers] == [back] * (1 + back)
        row = t.store.match(answers[1]["id"])
        slot = row["slot_a"] if row["a"] == c["entry"] else row["slot_b"]
        assert t.ladder.told[slot] == row["id"]
        await leave(c)  # it was told: the match stands, and who does not come loses it
        await t.ladder.watch()
        assert matches()[2] == ("playing", None) and (await t.wait(b))["match"]["id"] == answers[0]["id"]
        del t.ladder.told[slot]
        t.ladder.leaving.add(slot)  # dropped in the moment between the room and the answer
        assert not any(entry["id"] == b["entry"] for entry, *_ in t.ladder.queue_now().values())
        await t.ladder.watch()
        assert matches()[2] == ("void", "left") and not t.ladder.leaving
        assert any(entry["id"] == b["entry"] for entry, *_ in t.ladder.queue_now().values())  # B was told, and has not waited for nothing
        t.ladder.leaving.update(("one slot", "another slot"))  # two that were dropped at once
        seen, withdraw = [], t.ladder.withdraw

        async def withdraw_one(name, forget=False):
            seen.append(name)
            t.ladder.leaving.clear()  # the second asks again while the first is withdrawn, as wait() notes for a slot that is here
        t.ladder.withdraw = withdraw_one
        await t.ladder.watch()
        assert len(seen) == 1
        t.ladder.withdraw = withdraw
        # a program that is gone before its request to leave is through: all of its slots leave all the same
        t.ladder.set_switch("PAUSE", True)
        asked = [asyncio.create_task(t.post("/api/wait", {"entry": a["entry"], "slot": name, "deck": a["deck"]}, a["key"])) for name in ("s", "s2")]
        await until(lambda: len(t.ladder.waiting) == 2)
        held = asyncio.Event()

        async def depart_slowly(slots, depart=t.ladder.depart):
            await held.wait()
            await depart(slots)
        t.ladder.depart = depart_slowly
        going = asyncio.create_task(t.post("/api/leave", {"slots": ["s", "s2"]}, a["key"]))
        await until(lambda: t.ladder.departing)
        going.cancel()
        await asyncio.sleep(0.2)
        held.set()
        await until(lambda: not t.ladder.waiting and not t.ladder.departing)
        assert [answer["match"] for answer in await asyncio.gather(*asked)] == [None, None]
        t.ladder.set_switch("PAUSE", False)
        await t.post("/api/leave", {"slots": "s"}, a["key"], status=400)
        await t.post("/api/leave", {"slots": ["s"]}, "no key", status=401)
    scenario(world, body)


@pytest.mark.parametrize("broken", [False, True])
def test_closing_the_season_does_not_take_an_assigned_match_away(world, monkeypatch, broken):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        t.gateway.slow.clear()
        asked = [asyncio.create_task(t.wait(p)) for p in (a, b)]
        await until(lambda: t.ladder.opening)
        monkeypatch.setattr(service, "WAIT", 5)
        t.store.close_season("md")
        again = asyncio.create_task(t.wait(a))
        await asyncio.sleep(0.3)
        assert not again.done()
        t.gateway.fails = broken
        t.gateway.slow.set()
        matches = [answer["match"] for answer in await asyncio.gather(*asked, again)]
        if broken:
            assert matches == [None] * 3 and (await t.wait(a))["season"] == "closing"
        else:
            assert len({match["id"] for match in matches}) == 1
    scenario(world, body)


def test_the_season_may_close_while_the_last_match_is_being_settled(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = (await t.pair(a, b))[0]["id"]
        asked = asyncio.create_task(t.post("/api/wait", {"entry": a["entry"], "slot": "s", "deck": a["deck"], "done": match}, a["key"]))
        await asyncio.sleep(0.3)
        t.store.close_season("md")
        for number in (1, 2):
            await t.event(match, number, "a")
        assert (await asked) == {"match": None, "season": "closing"} and not t.ladder.waiting
    scenario(world, body)


def test_no_room_opens_after_the_season_was_closed(world):
    async def body(t):
        people = [await t.agent(name) for name in "ABCD"]
        t.ladder.engine_seen, port, t.ladder.config["engine_port"] = 0, t.ladder.config["engine_port"], 1
        t.gateway.slow.clear()
        asked = [asyncio.create_task(t.wait(p)) for p in people]
        await until(lambda: len(t.ladder.waiting) == 4)
        t.ladder.config["engine_port"], t.ladder.held_until = port, 0
        await until(lambda: t.store.playing())
        t.store.close_season("md")
        t.gateway.slow.set()
        answers = await asyncio.gather(*asked)
        assert sum(x["match"] is not None for x in answers) == 2
        assert t.store.one("SELECT COUNT(*) AS n FROM matches")["n"] == 1
    scenario(world, body)


def test_a_game_decays_from_its_own_day(world, monkeypatch):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = (await t.pair(a, b))[0]["id"]
        for number in (1, 2):
            await t.event(match, number, "a")
        midnight = (rating.day(time.time()) * rating.DAY) - rating.DAY_OFFSET
        for number, finished in ((1, midnight - 1), (2, midnight + 1)):
            t.store.db.execute("UPDATE games SET finished=? WHERE match=? AND number=?", (finished, match, number))
        t.store.count_again()
        seen, fit = [], rating.fit
        monkeypatch.setattr(rating, "fit", lambda combinations, totals, *more: seen.append(totals) or fit(combinations, totals, *more))
        t.store.refit(t.store.season("md")["id"])
        assert sorted(weight for _, weight in seen[0].values()) == [0.9, 1]
    scenario(world, body)


def test_a_replay_that_was_kept_but_not_entered_is_entered_by_the_next_report(world, monkeypatch):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = (await t.pair(a, b))[0]["id"]
        with monkeypatch.context() as patch:
            patch.setattr(t.ladder.store, "set_replay", lambda *_: 1 / 0)
            assert (await t.event(match, 1, "a", GOOD)).status == 500
        kept = lambda: t.store.one("SELECT replay_sha256, replay_bytes FROM games WHERE match=? AND number=1", match)
        assert t.ladder.replay_path(match, 1).is_file() and kept()["replay_sha256"] is None
        await t.event(match, 1, "a", GOOD + b"\0")  # another replay of the same game changes nothing
        assert kept()["replay_sha256"] is None
        await t.event(match, 1, "a", GOOD)
        assert kept() == {"replay_sha256": hashlib.sha256(GOOD).hexdigest(), "replay_bytes": len(GOOD)}
    scenario(world, body)


def test_deck_types_follow_the_rules_and_change_with_them(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        with_16 = YDK.replace("13\n13\n13", "16\n16\n16")
        entered = await t.post("/api/enter", {"ladder": "md", "agent": "B", "version": "1", "decks": [{"name": "deck A", "ydk": with_16}]}, b["key"])
        match = (await t.pair(a, {**b, "deck": entered["decks"][0]["digest"]}))[0]
        for number in (1, 2):
            await t.event(match["id"], number, "a")
        names = lambda answer: sorted(kind["name"]["en"] for kind in answer["decks"])
        before = await t.get("/api/ladders/md/decks")
        assert names(before) == ["One", "Sixteen + One"] and len(before["ranks"]) == 2  # a combined type
        await t.post("/api/admin/login", {"key": "admin-key"})
        rules = json.loads((await t.get("/api/admin/overview"))["themes"])
        for bad in ("nonsense", "{}", json.dumps({"themes": [{**rules["themes"][0], "cards": [999]}]})):
            await t.post("/api/admin/act", {"action": "themes", "text": bad}, status=400)
        rules["themes"][0]["cards"] = [1]
        await t.post("/api/admin/act", {"action": "themes", "text": json.dumps(rules)})
        after = await t.get("/api/ladders/md/decks")
        assert names(after) == ["Sixteen + One"] and after["decks"][0]["agents"] == 2
        await t.post("/api/admin/act", {"action": "themes", "text": ""})
        assert names(await t.get("/api/ladders/md/decks")) == names(before)
        rules["themes"][0]["name"]["en"] = "New"
        (t.path / "kinds/themes.json").write_text(json.dumps(rules))
        service.Ladder(t.ladder.config)  # an upgrade that brings other rules: the decks are sorted again at the start
        t.ladder.tables.clear()
        assert names(await t.get("/api/ladders/md/decks")) == ["New + One"]
    scenario(world, body)


def test_each_deck_of_a_sparring_partner_is_a_type_of_its_own(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 1.5)
    monkeypatch.setattr(pairing, "PATIENCE", 0)

    async def body(t):
        a = await t.agent("A")
        account = await t.post("/api/register", {"name": "acc Bot", "contact": "the ladder"})
        t.store.set_account(account["id"], status="active", sparring=1)
        lists = [{"name": "Burn", "ydk": YDK}, {"name": "Rainbow", "ydk": YDK.replace("13\n13\n13", "16\n16\n16")}]
        entered = await t.post("/api/enter", {"ladder": "md", "agent": "Bot", "version": "1", "decks": lists}, account["key"])
        kinds = lambda: sorted(json.loads(row["name"])["en"] for row in t.store.all("SELECT k.name FROM decks d JOIN kinds k ON k.id=d.kind"))
        assert kinds() == ["Bot Burn", "Bot Rainbow", "One"]  # the participant has the cards of Burn, and they are "One" there
        renamed = [{"name": "Fire", "ydk": YDK}]  # the same list under another name, and the agent's name written otherwise
        await t.post("/api/enter", {"ladder": "md", "agent": "bot", "version": "1", "decks": renamed}, account["key"])
        assert kinds() == ["Bot Burn", "Bot Rainbow", "One"] and t.store.one("SELECT COUNT(*) AS n FROM kinds WHERE key LIKE 'sparring:%'")["n"] == 2
        bot = {"key": account["key"], "entry": entered["entry"], "deck": entered["decks"][0]["digest"]}
        match = (await t.pair(a, bot))[0]
        for number in (1, 2):
            await t.event(match["id"], number, "a")
        board = await t.get("/api/ladders/md/decks")
        assert board["decks"] == [] and board["ranks"] == []  # the match is not rated, so neither type has a strength
        shown = (await t.get("/api/ladders/md/matches"))["matches"][0]
        assert {shown[side]["deck"]["name"]["en"] for side in "ab"} == {"Bot Burn", "One"}  # the match says which deck it was
        assert (await t.post("/api/check", {"ladder": "md", "decks": lists[:1]}))["decks"][0]["kind"]["en"] == "One"  # what anybody is told
        t.ladder.sort_decks()  # as after a change of the rules
        assert kinds() == ["Bot Burn", "Bot Rainbow", "One"]
    scenario(world, body)


def test_the_scores_are_the_games_added_up(world, monkeypatch):
    async def body(t):
        people = [await t.agent(name, ydk="#turn:second\n" * (name == "C") + YDK) for name in "ABC"]
        now = [time.time()]
        monkeypatch.setattr("ladder_server.store.time.time", lambda: now[0])
        for i, winners in enumerate(("ab", "aa", ("draw", "b"), "ba", "bb", "ab")):
            match = (await t.pair(*(people[(i + j) % 3] for j in (0, 1))))[0]["id"]
            for number, winner in enumerate(winners, 1):
                await t.event(match, number, winner)
            now[0] += 30000

        def picture():
            """The tallies, and the same read from the games."""
            season, seen = t.store.season("md")["id"], {}
            for game in t.store.all("SELECT m.*, g.number, g.first, g.winner, g.finished AS at FROM matches m JOIN games g ON g.match=m.id WHERE m.status='done'"):
                kind = {side: t.store.one("SELECT kind FROM decks WHERE id=?", game["deck_" + side])["kind"] for side in "ab"}
                first, second = game["first"], service.OTHER[game["first"]]
                ceded = (game["number"], first) in ((1, "b"), (2, "a"))
                row = seen.setdefault((game[first], kind[first], game[second], kind[second], ceded), [0, 0, 0, 0.0])
                for i, more in enumerate((game["winner"] == first, game["winner"] == "draw", 1, 0.9 ** (rating.day(now[0]) - rating.day(game["at"])))):
                    row[i] += more
            kept = {(r["first"], r["first_kind"], r["second"], r["second_kind"], r["ceded"]): [
                r["wins"], r["draws"], r["games"], r["weight"] * 0.9 ** (rating.day(now[0]) - r["day"])] for r in t.store.all("SELECT * FROM tallies WHERE season=?", season)}
            assert kept.keys() == seen.keys() and all(kept[key] == pytest.approx(seen[key]) for key in seen)
            return kept

        before = picture()
        assert sum(row[2] for row in before.values()) == 12 and sum(row[1] for row in before.values()) == 1
        assert sum(row[2] for key, row in before.items() if key[-1]) == 4  # the games in which C decided
        elo = lambda: [row["elo"] for row in t.store.all("SELECT elo FROM entries ORDER BY id")]
        t.store.refit(t.store.season("md")["id"])
        ratings, form = elo(), t.store.form(people[0]["entry"])
        assert form == [{"a": {"a": "w", "b": "l"}, "b": {"a": "l", "b": "w"}}[side].get(g["winner"], "d") for m in t.store.all("SELECT * FROM matches ORDER BY id")
                        for side in "ab" if m[side] == people[0]["entry"] for g in t.store.all("SELECT * FROM games WHERE match=? ORDER BY number", m["id"])]
        pages = ["/api/ladders/md/matches" + query for query in ("", f"?agent={people[0]['entry']}", f"?agent={people[0]['entry']}&before=4&deck=1", "?limit=2")]
        listed = [[m["id"] for m in (await t.get(page))["matches"]] for page in pages]
        involved = [m["id"] for m in t.store.all("SELECT id FROM matches WHERE ? IN (a, b) ORDER BY id DESC", people[0]["entry"])]
        assert listed == [[6, 5, 4, 3, 2, 1], involved, [number for number in involved if number < 4], [6, 5]]
        older = lambda: t.store.one("SELECT 1 FROM sqlite_master WHERE name='scores'")
        t.store.db.execute("CREATE TABLE scores(season)")  # what an older version calls them
        for change, opens in (("DELETE FROM tallies", lambda: Store(world[0] / "data/ladder.sqlite3")),  # any command, right after the update
                              ("UPDATE tallies SET wins=0", lambda: service.Ladder(t.ladder.config))):  # the service, after an older version ran in between
            assert older()  # only the service takes them away: an older one may still be running before that
            t.store.db.execute(change)
            opens()
            t.store.refit(t.store.season("md")["id"])
            after = picture()
            assert after.keys() == before.keys() and all(after[key] == pytest.approx(before[key]) for key in before) and elo() == pytest.approx(ratings)
        assert not older()
        rules = {"themes": [{"id": "all", "name": {"zh": "全", "en": "All", "ja": "全"}, "cards": [1], "need": 1}]}
        await t.post("/api/admin/login", {"key": "admin-key"})
        await t.post("/api/admin/act", {"action": "themes", "text": json.dumps(rules)})
        assert picture().keys() != before.keys()
    scenario(world, body)


def test_all_replays_in_one_download(world, monkeypatch):
    monkeypatch.setattr(service, "BATCH", 1)

    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        names = []
        for _ in range(3):
            match = (await t.pair(a, b))[0]["id"]
            for number in (1, 2):
                await t.event(match, number, "a", GOOD)
            names = [f"{match}-1.yrp", f"{match}-2.yrp"] + names
        for query, wanted in (("", names), (f"?agent={a['entry']}", names), ("?agent=99", [])):
            answer = await t.client.get("/api/ladders/md/replays.zip" + query)
            with zipfile.ZipFile(io.BytesIO(await answer.read())) as archive:
                assert archive.namelist() == ["README.txt", *wanted, "labels.jsonl"] and archive.testzip() is None
                assert all(archive.read(name) == GOOD and not archive.getinfo(name).flag_bits & 8 for name in wanted)
                assert [json.loads(line)["file"] for line in archive.read("labels.jsonl").decode().splitlines()] == wanted  # one line a replay
    scenario(world, body)


def test_a_key_and_an_agent_play_four_matches_at_once_and_no_more(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 3)

    async def body(t):
        heavy, other, bot = await t.agent("H"), await t.agent("Q"), await t.agent("Bot")
        t.store.db.execute("UPDATE accounts SET sparring=1 WHERE name='acc Bot'")  # the partner: an opponent for each slot, whoever asks
        wait = lambda agent, slot, wish="only": t.post("/api/wait", {"entry": agent["entry"], "slot": slot, "deck": agent["deck"], "sparring": wish}, agent["key"])
        partner = lambda count, first: [wait(bot, f"b{first + i}", "auto") for i in range(count)]
        again = await t.post("/api/enter", {"ladder": "md", "agent": "H", "version": "1", "decks": [{"name": "deck H", "ydk": YDK}]}, heavy["key"])
        assert again["limits"] == {"key": 4, "agent": 4} and (await t.get("/api/ladders/md"))["limits"] == {"key": 4, "agent": 4}
        answers = await asyncio.gather(*(wait(heavy, f"s{i}") for i in range(5)), wait(other, "s"), *partner(6, 0))
        mine = answers[:5]
        assert sum(bool(answer["match"]) for answer in mine) == 4 and answers[5]["match"]
        assert sum(bool(answer["match"]) for answer in answers[6:]) == 5  # the ladder's own partner plays as many as ask for it
        waiting = next(answer for answer in mine if not answer["match"])
        assert waiting["queue"]["limit"] == {"of": "key", "most": 4}  # the fifth slot of the key stays in the queue, and is told why
        # the four count for the whole key: another agent of it, on the other ladder, waits too
        second = await t.post("/api/enter", {"ladder": "ocg", "agent": "H2", "version": "1", "decks": [{"name": "deck H2", "ydk": YDK}]}, heavy["key"])
        there = await t.agent("P", "ocg")
        mine, theirs = await t.pair({**heavy, "entry": second["entry"], "deck": second["decks"][0]["digest"]}, there)
        assert mine is None and theirs is None
        # one of the four ends: now the key may begin one more
        over = next(answer["match"]["id"] for answer in answers[:5] if answer["match"])
        for number in (1, 2):
            await t.event(over, number, "a", GOOD)
        fifth, _ = await asyncio.gather(wait(heavy, "s9"), *partner(1, 10))
        assert fifth["match"] and sum(match["a"] == heavy["entry"] or match["b"] == heavy["entry"] for match in t.store.playing()) == 4
        # an agent has its own limit, which shows when the key's is higher
        monkeypatch.setattr(pairing, "PER_KEY", 6)
        sixth, _ = await asyncio.gather(wait(heavy, "s10"), *partner(1, 20))
        assert sixth["match"] is None and sixth["queue"]["limit"] == {"of": "agent", "most": 4}
    scenario(world, body, rooms=12)


def test_a_free_room_goes_to_the_ladder_that_plays_less(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 3)

    async def body(t):
        md, ocg = [await t.agent(f"M{i}") for i in range(4)], [await t.agent(f"O{i}", "ocg") for i in range(2)]
        answers = await asyncio.gather(*(t.wait(agent, slot) for agent in md for slot in "xy"), *(t.wait(agent) for agent in ocg))
        # two rooms, and eight slots of one ladder that could fill them: the two of the other ladder get one all the same
        assert sum(bool(answer["match"]) for answer in answers[:8]) == 2 and all(answer["match"] for answer in answers[8:])
    scenario(world, body, rooms=2)


def test_the_time_a_slot_was_kept_by_the_limit_is_not_time_without_an_opponent(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 1)
    monkeypatch.setattr(pairing, "PER_KEY", 1)
    monkeypatch.setattr(pairing, "PATIENCE", 3)

    async def body(t):
        h, q, bot = await t.agent("H"), await t.agent("Q"), await t.agent("Bot")
        t.store.db.execute("UPDATE accounts SET sparring=1 WHERE name='acc Bot'")
        for _ in range(5):  # a wait here is as short as the pause between two rounds of pairing
            one, _ = await t.pair(h, q)
            if one:
                break
        both = lambda: asyncio.gather(t.wait(h, "y"), t.wait(bot, "b"))
        for _ in range(4):  # longer than a slot waits for a participant before it takes the partner
            kept, partner = await both()
            assert kept["match"] is None and kept["queue"]["limit"] == {"of": "key", "most": 1} and partner["match"] is None
        for number in (1, 2):
            await t.event(one["id"], number, "a", GOOD)
        free, _ = await both()
        assert free["match"] is None and free["queue"]["limit"] is None  # it may play now, and first waits for a participant as any slot does
        for _ in range(6):
            free, partner = await both()
            if free["match"]:
                break
        assert free["match"] and free["match"]["id"] == partner["match"]["id"]
    scenario(world, body)


def test_a_deck_is_shown_with_the_card_of_its_type_unless_its_participant_named_one(world):
    path, store = world

    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        enter = lambda agent, **more: t.post("/api/enter", {"ladder": "md", "agent": agent["name"], "version": "1", "decks": [
            {"name": "deck " + agent["name"], "ydk": YDK, **more}]}, agent["key"])
        await enter(b, icon=3)
        one, _ = await t.pair(a, b)
        for number in (1, 2):
            await t.event(one["id"], number, "a", GOOD)

        async def shown():
            latest = (await t.get("/api/ladders/md"))["latest"]
            return {latest[side]["agent"]["name"]: latest[side]["deck"]["icon"] for side in "ab"}
        assert await shown() == {"A": 19, "B": 3}  # the strongest monster of the series, which neither deck holds; and B's own
        assert [kind["icon"] for kind in (await t.get("/api/ladders/md/decks"))["decks"]] == [19]
        await enter(a, icon=5)
        await enter(b)
        assert await shown() == {"A": 5, "B": 19}
        assert (await t.client.get("/art/0.jpg")).status == 404
    scenario(world, body)
    # a database from before: a type had the card picked from the deck that came last, and a deck did not say whether its own was named
    store.db.execute("ALTER TABLE decks DROP COLUMN chosen")
    store.db.execute("UPDATE kinds SET icon=(SELECT icon FROM decks WHERE name='deck B')")
    again = Store(path / "data/ladder.sqlite3")
    assert {row["name"]: row["chosen"] for row in again.all("SELECT name, chosen FROM decks")} == {"deck A": 1, "deck B": 0}


def test_ladders_do_not_mix_and_accounts_do_not_play_themselves(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 2.5)

    async def body(t):
        a, b = await t.agent("A", "md"), await t.agent("B", "ocg")
        assert await t.pair(a, b) == (None, None)
        entered = await t.post("/api/enter", {"ladder": "md", "agent": "A2", "version": "1", "decks": [{"name": "d", "ydk": YDK}]}, a["key"])
        assert await t.pair(a, {**a, "entry": entered["entry"]}) == (None, None)
    scenario(world, body)


def test_refusals(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        illegal = YDK.replace("14\n14\n14", "15\n14\n14")
        bad = {"ladder": "md", "agent": "A", "version": "1", "decks": [{"name": "d", "ydk": illegal}]}
        good = {**bad, "agent": "X", "decks": [{"name": "d", "ydk": YDK}]}
        assert "最多 0 张" in (await t.post("/api/enter", bad, a["key"], 400))["error"]["zh"]
        assert "别的账号" in (await t.post("/api/enter", {**bad, "decks": [{"name": "d", "ydk": YDK}]}, b["key"], 400))["error"]["zh"]
        await t.post("/api/wait", {"entry": a["entry"], "slot": "s"}, b["key"], 400)
        await t.post("/api/wait", {"entry": a["entry"], "slot": "s"}, "wrong", 401)
        for name, contact in (("x", ""), ("", "someone"), ("acc A", "someone"), ("x", "Member  a")):  # one account per member
            await t.post("/api/register", {"name": name, "contact": contact}, status=400)
        account = await t.post("/api/register", {"name": "x", "contact": "someone"})
        number, key = account["id"], account["key"]
        assert "审批" in (await t.post("/api/enter", good, key, 403))["error"]["zh"]
        t.store.set_account(number, status="active")
        await t.post("/api/enter", good, key)
        t.store.set_account(number, status="disabled")
        await t.post("/api/enter", good, key, 403)
        assert key not in json.dumps(t.store.all("SELECT * FROM accounts"))
    scenario(world, body)


def test_the_list_is_checked_again_before_every_match(world):
    async def body(t):
        a = await t.agent("A")
        environment = t.ladder.environments["md-1"]
        environment.limits[3] = 1  # the list changed after the deck was registered
        answer = await t.post("/api/wait", {"entry": a["entry"], "slot": "s", "deck": a["deck"]}, a["key"], 400)
        assert "最多 1 张" in answer["error"]["zh"] and "the limit is 1" in answer["error"]["en"] and "1 枚まで" in answer["error"]["ja"] and t.ladder.waiting == {}
    scenario(world, body)


def test_callbacks_must_be_signed_and_replays_must_hold_the_registered_decks(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = (await t.pair(a, b))[0]["id"]
        assert (await t.event(match, 1, "a", sign="other")).status == 401
        assert t.store.all("SELECT * FROM games") == []
        reply = await (await t.event(match, 1, "a", replay_of(MAIN, MAIN[1:] + [16]))).json()
        assert reply["series_finished"] and t.store.match(match)["void_reason"] == "deck"
        assert (await t.get("/api/ladders/md"))["matches"] == 0
        await t.get(f"/api/replays/{match}-1.yrp", 404)
        # the gateway may send a replay late, when the match is over and rated: its games are taken back
        won = []
        for _ in range(2):  # a wins both, on whichever side it sits
            won.append((await t.pair(a, b))[0]["id"])
            for number in (1, 2):
                await t.event(won[-1], number, "a" if t.store.match(won[-1])["a"] == a["entry"] else "b", GOOD)
        kept, late = won
        rated = lambda: t.store.one("SELECT games, elo FROM entries WHERE id=?", a["entry"])
        before = rated()
        for _ in range(2):  # sent twice, as the gateway does when it gets no answer
            assert (await t.event(late, 2, "a", replay_of(MAIN, MAIN[1:] + [16]))).status == 200
        assert (t.store.match(late)["status"], t.store.match(late)["void_reason"]) == ("void", "deck")
        assert before["games"] == 4 and rated()["games"] == 2 and rated()["elo"] < before["elo"]
        await t.post("/api/admin/login", {"key": "admin-key"})
        await t.post("/api/admin/act", {"action": "restore", "id": late})  # the administrator may see it otherwise
        assert rated()["games"] == 4 and t.store.match(late)["void_reason"] is None
        t.store.close_season("md")
        await t.ladder.seasons()
        assert t.store.season("md")["status"] == "closed"
        assert (await t.event(kept, 2, "a", replay_of(MAIN, MAIN[1:] + [16]))).status == 200  # a closed season stays as it is
        assert t.store.match(kept)["status"] == "done"
    scenario(world, body)


def test_absent_agents_void_and_dropped_agents_lose(world, monkeypatch):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = (await t.pair(a, b))[0]["id"]
        await t.ladder.watch()
        assert t.store.match(match)["status"] == "playing"
        monkeypatch.setattr(service, "ARRIVE", -1)
        await t.ladder.watch()
        assert t.store.match(match)["void_reason"] == "absent" and t.gateway.closed == ["s1"]
        late = (await t.pair(a, b))[0]["id"]
        t.gateway.sessions["s2"]["connections"]["b"] = {"connected": True}
        await t.ladder.watch()  # only b came
        assert [game["winner"] for game in t.store.all("SELECT winner FROM games WHERE match=?", late)] == ["b", "b"]
        monkeypatch.setattr(service, "ARRIVE", 90)
        first, _ = await t.pair(a, b)
        session = t.gateway.sessions["s3"]
        session["status"] = "dueling"
        session["connections"]["a"] = {"connected": False, "disconnected_at": time.time() - 10}
        session["connections"]["b"] = {"connected": True, "disconnected_at": None}
        await t.event(first["id"], 1, "a", GOOD)
        await t.ladder.watch()
        assert t.store.match(first["id"])["status"] == "playing"  # still allowed to come back
        back = lambda: t.post("/api/wait", {"entry": a["entry"], "slot": "s", "deck": a["deck"], "back": first["id"]}, a["key"])
        assert (await back())["match"]["id"] == first["id"]
        session["connections"]["a"]["disconnected_at"] -= 200
        t.ladder.born -= 1000
        await t.ladder.watch()
        games = t.store.all("SELECT winner, reason FROM games WHERE match=? ORDER BY number", first["id"])
        assert games == [{"winner": "a", "reason": "lp"}, {"winner": "b", "reason": "disconnect"}]
        began = time.monotonic()  # who comes back for that match alone is told at once that it is over, and is in no queue
        assert await back() == {"match": None, "season": "open"} and time.monotonic() - began < 1 and not t.ladder.queue_now()
        third, _ = await t.pair(a, b)
        t.gateway.sessions["s4"].update(status="dueling", connections={
            side: {"connected": False, "disconnected_at": time.time() - 500} for side in "ab"})
        t.ladder.born = time.time() - 100  # nobody could come back while this service was down
        await t.ladder.watch()
        assert t.store.match(third["id"])["status"] == "playing"
        t.ladder.born -= 1000
        await t.ladder.watch()
        assert t.store.match(third["id"])["void_reason"] == "fault"  # both gone: a server fault
    scenario(world, body)


def test_an_agent_in_the_room_must_hand_in_its_deck(world, monkeypatch):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        for number, (first, second, outcome) in enumerate(((1, 0, "a"), (0, 1, "b"), (0, 0, None), (1, 1, None)), 1):
            match = (await t.pair(a, b))[0]["id"]
            t.gateway.sessions[f"s{number}"].update(
                connections={side: {"connected": True, "disconnected_at": None} for side in "ab"},
                deck_replacements={"a": {"replacement_count": first}, "b": {"replacement_count": second}})
            monkeypatch.setattr(service, "ARRIVE", -1)
            await t.ladder.watch()
            assert t.store.match(match)["status"] == "playing"  # the last one may just have come in
            monkeypatch.setattr(service, "ARRIVE", -100)
            await t.ladder.watch()
            assert {x["winner"] for x in t.store.all("SELECT winner FROM games WHERE match=?", match)} == ({outcome} if outcome else set())
            assert t.store.match(match)["void_reason"] == (None if outcome else "fault")
    scenario(world, body)


def test_rooms_are_limited_and_a_broken_gateway_voids(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 2.5)

    async def body(t):
        people = [await t.agent(name) for name in "ABCD"]
        answers = await asyncio.gather(*(t.wait(p) for p in people))
        assert sum(x["match"] is not None for x in answers) == 2
        t.ladder.config["max_rooms"] = 9
        t.ladder.held_until = 0
        t.gateway.broken = True
        idle = [p for p, x in zip(people, answers) if x["match"] is None]
        assert await t.pair(*idle) == (None, None)
        assert t.store.one("SELECT COUNT(*) AS n FROM matches WHERE void_reason='room'")["n"] >= 1
    scenario(world, body, rooms=1)


def test_a_refused_room_does_not_hold_the_others_up(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 2.5)

    async def body(t):
        a, b, c, d = [await t.agent(name) for name in "ABCD"]
        t.gateway.refused = "A"
        assert await t.pair(a, b) == (None, None) and not t.ladder.held()
        assert await t.pair(a, b) == (None, None)
        assert t.store.one("SELECT COUNT(*) AS n FROM matches")["n"] == 1  # they rest before the next try
        assert (await t.pair(c, d))[0]
        t.ladder.resting, t.gateway.refused = {}, None
        assert (await t.pair(a, b))[0]
    scenario(world, body)


@pytest.mark.parametrize("names, seats", [
    (("A", "B"), ("A", "B")), (("a:b", "$x"), ("a：b", "＄x")), (("x\U0001f600", "x\U0001f601"), ("x?", "x? 2")),
    (("Mirror", "Mirror"), ("Mirror", "Mirror 2")), (("m" * 19, "m" * 19), ("m" * 19, "m" * 16 + " 2")), (("mirror", "Mirror"), ("mirror", "Mirror 2"))])
def test_the_names_in_the_duel(names, seats):
    assert service.seat_names(names) == seats and all(len(name) <= 19 for name in seats)


def test_two_versions_of_one_agent_may_meet(world):
    async def body(t):
        a = await t.agent("A", internal=True)
        entered = await t.post("/api/enter", {"ladder": "md", "agent": " A ", "version": " 2", "decks": [{"name": "d", "ydk": YDK}]}, a["key"])
        met = await asyncio.gather(t.wait(a, "one"), t.wait({**a, "entry": entered["entry"]}, "two"))
        assert met[0]["match"]["id"] == met[1]["match"]["id"]
        assert {p["name"] for p in t.gateway.sessions["s1"]["body"]["players"].values()} == {"A", "A 2"}
        assert {x["name"] for x in t.store.all("SELECT name FROM agents")} == {"A"}
    scenario(world, body)


def test_matchmaking_waits_for_the_engine(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        port, t.ladder.config["engine_port"] = t.ladder.config["engine_port"], 1
        assert await t.pair(a, b) == (None, None)
        assert not t.store.playing() and t.ladder.held_until > time.time()
        t.ladder.config["engine_port"], t.ladder.held_until = port, 0
        assert (await t.pair(a, b))[0]
    scenario(world, body)


def test_a_trial_comes_before_season_one(world, tmp_path):
    environment = decks.load_environment(tmp_path / "environments/ocg.json")
    store = Store(tmp_path / "trial.sqlite3")
    store.open_season(environment, trial=True)
    assert store.season("ocg")["number"] == 0
    store.close_season("ocg")
    store.settle_season(store.season("ocg")["id"])
    with pytest.raises(Exception, match="trial"):
        store.open_season(environment, trial=True)
    store.open_season(environment)
    assert store.season("ocg")["number"] == 1


def test_season_end(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = (await t.pair(a, b))[0]["id"]
        t.store.close_season("md")
        await t.ladder.seasons()
        assert t.store.season("md")["status"] == "closing"  # waits for the running match
        for number in (1, 2):
            await t.event(match, number, "a")
        assert (await t.wait(a))["season"] == "closing"
        await t.ladder.seasons()
        assert t.store.season("md")["status"] == "closed"
        environment = next(e for e in t.ladder.environments.values() if e.ladder == "md")
        t.store.open_season(environment)
        assert t.store.season("md")["number"] == 2 and (await t.get("/api/ladders/md"))["matches"] == 0
        assert (await t.get(f"/api/matches/{match}"))["id"] == match  # a link to its replay still works
    scenario(world, body)


def test_requests_nobody_approves_expire(world):
    async def body(t):
        a = await t.agent("A")
        old = [(await t.post("/api/register", {"name": name, "contact": "member " + name}))["id"] for name in "XY"][0]
        t.store.db.execute("UPDATE accounts SET created=created-90000 WHERE name IN ('acc A', 'X')")
        await t.ladder.accounts()
        assert {x["name"] for x in t.store.all("SELECT name FROM accounts")} == {"Y", "acc A"}
        again = await t.post("/api/register", {"name": "X", "contact": "another member"})
        assert 10_000_000 <= again["id"] < 100_000_000 and again["id"] != old
        await t.post("/api/admin/login", {"key": "admin-key"})  # the page of the administrator still shows the request that expired
        await t.post("/api/admin/act", {"action": "approve", "account": old}, status=400)
        assert t.store.account(again["key"])["status"] == "pending" and t.store.account(a["key"])
    scenario(world, body)


def test_the_administrator_asks_for_new_cards(world):
    async def body(t):
        act = lambda status=200, **what: t.post("/api/admin/act", what, status=status)
        cards = lambda: t.get("/api/admin/overview")
        await act(401, action="cards-update")
        assert not (t.path / "data/UPDATE_CARDS").exists()
        await t.post("/api/admin/login", {"key": "admin-key"})
        assert (await cards())["cards"] == {"asked": False, "auto": False}  # nobody looked yet
        await act(action="cards-update")
        await act(action="cards-auto")
        assert (t.path / "data/UPDATE_CARDS").exists() and (t.path / "data/AUTO_CARDS").exists()  # deploy/update-cards.sh sees them
        (t.path / "data/cards.json").write_text(json.dumps({"state": "failed", "step": "try", "detail": "c1.lua is gone"}))
        assert (await cards())["cards"] == {"state": "failed", "step": "try", "detail": "c1.lua is gone", "asked": True, "auto": True}
        await act(action="cards-by-hand")
        (t.path / "data/cards.json").write_text("{")
        assert (await cards())["cards"] == {"asked": True, "auto": False}
    scenario(world, body)


def test_the_pause_of_an_update_is_not_lifted_by_hand(world):
    async def body(t):
        pause = t.path / "data/PAUSE"
        act = lambda status=200, **what: t.post("/api/admin/act", what, status=status)

        async def seen():
            page = await t.get("/api/admin/overview")
            return page["paused"], page["deploying"]
        await t.post("/api/admin/login", {"key": "admin-key"})
        assert await seen() == (False, False)
        await act(action="pause")
        assert await seen() == (True, False)
        await act(action="resume")
        pause.write_text("deploy\n")  # as deploy/drain.sh does
        assert await seen() == (True, True)
        assert "自动恢复" in (await act(400, action="resume"))["error"]["zh"] and pause.exists()
        await act(action="pause")  # now it is the administrator's own, and the update leaves it
        assert await seen() == (True, False) and pause.read_text() == ""
        pause.write_text("deploy\n")
        os.utime(pause, (time.time() - 7300,) * 2)  # the update did not live to lift it
        assert await seen() == (True, False)
        await act(action="resume")
        assert await seen() == (False, False)
    scenario(world, body)


def test_limits_and_odd_requests(world, monkeypatch):
    monkeypatch.setattr("ladder_server.store.PENDING_NEAR", 2)
    monkeypatch.setattr("ladder_server.store.AGENTS", 2)

    async def body(t):
        a = await t.agent("A")
        for name, address, status in (("W", "1", 200), ("X", "1", 200), ("Y", "1", 400), ("Z", "2", 200)):
            answer = await t.client.post("/api/register", json={"name": name, "contact": "member " + name}, headers={"X-Real-IP": address})
            assert answer.status == status
        enter = lambda version, status: t.post("/api/enter", {"ladder": "md", "agent": "A", "version": version, "decks": [{"name": "d", "ydk": YDK}]}, a["key"], status)
        await enter("2", 200)
        assert "2" in (await enter("3", 400))["error"]["zh"]
        await enter("1", 200)
        for path in ("/api/replays/{}-1.yrp", "/art/{}.jpg", "/api/ladders/md/agents/{}"):
            for number in ("9" * 18, "9" * 40):
                assert (await t.client.get(path.format(number))).status == 404
        for number in ("9" * 18, "9" * 40, "²"):
            assert (await t.client.get("/api/ladders/md/matches", params={"agent": number, "before": number})).status == 200
    scenario(world, body)


def test_a_database_from_before_keys_could_be_shown(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY, name TEXT, key_hash TEXT, contact TEXT, origin TEXT, status TEXT, "
                   "internal INTEGER, created REAL)")
        db.execute("INSERT INTO accounts VALUES(1, 'old', ?, 'c', '', 'active', 0, 1)", (hashlib.sha256(b"ladder-old").hexdigest(),))
    store = Store(path)
    assert store.account("ladder-old")["name"] == "old"
    with pytest.raises(decks.Refused):
        store.key(1)
    key = store.new_key(1)
    assert Store(path).key(1) == key and store.account(key)["id"] == 1 and not store.account("ladder-old")
    assert (tmp_path / "account.secret").stat().st_mode & 0o777 == 0o600


def test_two_programs_open_an_old_database_at_once(tmp_path):
    for number in range(10):
        path, failed = tmp_path / f"old{number}.sqlite3", []
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY, name TEXT, key_hash TEXT, contact TEXT, origin TEXT, status TEXT, "
                       "internal INTEGER, created REAL)")
        start = threading.Barrier(3)

        def opens():
            start.wait()
            try:
                Store(path)
            except Exception as problem:
                failed.append(problem)

        threads = [threading.Thread(target=opens) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not failed


def test_sdk_versions(world, monkeypatch):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")  # from before SDKs told their version
        enter = {"ladder": "md", "agent": "A", "version": "1", "decks": [{"name": "d", "ydk": YDK}]}

        async def go(url, body, version, agent=a):
            answer = await t.client.post(url, json=body, headers={"Authorization": "Bearer " + agent["key"], "X-Ladder-SDK": version})
            return answer.status, await answer.json()

        def shown():
            return t.store.one("SELECT sdk FROM agents WHERE name='A'")["sdk"]

        assert (await t.get("/api/ladders"))["sdk"] == sdk.NEWEST and shown() == ""
        assert (await t.post("/api/enter", enter, a["key"]))["update"] == sdk.NEWEST
        for version, update in ((sdk.NEWEST, None), ("9999.0", None), ("1.0", sdk.NEWEST), ("0.10.2", sdk.NEWEST), ("<b>1.1</b>", sdk.NEWEST)):
            status, answer = await go("/api/enter", enter, version)
            assert (status, answer["update"], shown()) == (200, update, version if version[0] != "<" else "")
        await go("/api/enter", enter, "1.0")
        match = (await t.pair(a, b))[0]["id"]
        await t.post("/api/admin/login", {"key": "admin-key"})
        agents = {x["name"]: [{key: agent[key] for key in ("name", "sdk", "old")} for agent in x["agents"]] for x in (await t.get("/api/admin/overview"))["accounts"]}
        assert agents == {"acc A": [{"name": "A 1", "sdk": "1.0", "old": True}], "acc B": [{"name": "B 1", "sdk": "", "old": True}]}
        monkeypatch.setattr(sdk, "OLDEST", "1.1")
        wait = {"entry": a["entry"], "slot": "s", "deck": a["deck"]}
        assert (await go("/api/wait", wait, "1.0"))[1]["match"]["id"] == match  # still played to the end
        t.store.void(match, "admin")
        for url, body in (("/api/enter", enter), ("/api/wait", wait)):
            for version in ("", "1.0"):
                status, answer = await go(url, body, version)
                assert status == 400 and "/files/sdk.zip" in answer["error"]["zh"] and sdk.NEWEST in answer["error"]["en"]
        assert not t.ladder.waiting and (await go("/api/enter", enter, "1.1"))[0] == 200
    scenario(world, body)


async def finish(t, pair, winners):
    match = (await t.pair(*pair))[0]["id"]
    for number, winner in enumerate(winners, 1):
        await t.event(match, number, winner, GOOD)
    return match


def test_a_finished_match_can_be_voided_and_restored(world):
    async def body(t):
        a, b, c = [await t.agent(name) for name in "ABC"]
        act = lambda status=200, **what: t.post("/api/admin/act", what, status=status)
        await t.post("/api/admin/login", {"key": "admin-key"})
        season = t.store.season("md")["id"]

        async def picture():
            t.store.refit(season)
            pages = [await t.get("/api/ladders/md" + page) for page in ("", "/decks", *(f"/agents/{x['entry']}" for x in (a, b, c)))]
            for page in pages:
                page.pop("latest", None)
            return t.store.all("SELECT * FROM tallies ORDER BY 1, 2, 3, 4, 5, 6"), t.store.all("SELECT id, elo, error, games FROM entries ORDER BY id"), pages

        await finish(t, (a, b), "aa")
        before = await picture()
        cheated = await finish(t, (b, a), "ba")
        only = await finish(t, (a, c), "bb")
        full = await picture()
        await act(action="void", id=only)
        assert t.store.one("SELECT elo, error, games FROM entries WHERE id=?", c["entry"]) == {"elo": rating.CENTER, "error": rating.PRIOR, "games": 0}
        await act(action="void", id=cheated)
        now = await picture()
        assert now[0] == before[0] and [r["elo"] for r in now[1]] == pytest.approx([r["elo"] for r in before[1]]) and now[2][0]["matches"] == 1
        assert [m["id"] for m in (await t.get("/api/ladders/md/matches"))["matches"]] == [1]
        await t.get(f"/api/replays/{cheated}-1.yrp", 404)
        seen = await t.get("/api/admin/overview")
        assert [(m["id"], m["void_reason"], m["games"]) for m in seen["void"]] == [(only, "admin", 2), (cheated, "admin", 2)] and [m["id"] for m in seen["done"]] == [1]
        await act(400, action="void", id=cheated)  # twice
        await act(400, action="void", id=99)
        for match in (cheated, only):
            await act(action="restore", id=match)
        assert await picture() == full
        await act(400, action="restore", id=only)
        running = (await t.pair(a, b))[0]["id"]
        await t.event(running, 1, "a", GOOD)
        await act(action="void", id=running)
        await act(400, action="restore", id=running)  # it was never finished
        t.store.close_season("md")
        await t.ladder.seasons()
        assert t.store.season("md")["status"] == "closed"
        await act(400, action="void", id=only)
    scenario(world, body)


def test_an_agent_holds_out_for_whom_it_has_met_less_of_late(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 1.5)
    monkeypatch.setattr(pairing, "COOL", 0)

    async def body(t):
        a, b, c, d = [await t.agent(name) for name in "ABCD"]
        for _ in range(pairing.MORE):
            await finish(t, (a, b), "ab")  # nobody else is online: the two meet again and again
        assert t.store.lately(a["entry"], 10) == [b["entry"]] * pairing.MORE and t.store.lately(c["entry"], 10) == []
        busy = (await t.pair(c, d))[0]["id"]
        one, two = await asyncio.gather(t.wait(a), t.wait(b))  # c and d are online, and a and b have not met them
        assert one["match"] is None and two["match"] is None and one["queue"]["holding"] == two["queue"]["holding"] == pairing.FAIR
        waits = dict(t.ladder.holds)
        assert set(waits) == {a["entry"], b["entry"]}
        for number in (1, 2):
            await t.event(busy, number, "a", GOOD)
        answers = await asyncio.gather(*(t.wait(x) for x in (a, b, c, d)))
        met = [answer["match"] and answer["match"]["id"] for answer in answers]
        assert met[0] != met[1] or met[0] is None  # not each other, whoever else it is
        assert any(met) and t.store.lately(c["entry"], 10)[-1] == d["entry"]
        for match in t.store.playing():
            t.store.void(match["id"], "admin")
        # of the slots of an agent, the one that has waited longest holds out; the others play on
        again = (await t.pair(c, d))[0]["id"]
        first = asyncio.gather(t.wait(a), t.wait(b))
        await asyncio.sleep(0.2)
        one, two = await asyncio.gather(t.wait(a, "second"), t.wait(b, "second"))
        assert one["match"] and one["match"]["id"] == two["match"]["id"] and [answer["match"] for answer in await first] == [None, None]
        t.store.void(one["match"]["id"], "admin")
        monkeypatch.setattr(pairing, "FAIR", 0.5)  # and when it has waited that long, it takes whoever is there
        one, two = await t.pair(a, b)
        assert one and one["id"] == two["id"] and again in [match["id"] for match in t.store.playing()]
        t.store.void(one["id"], "admin")
        monkeypatch.setattr(pairing, "FAIR", 30)
        monkeypatch.setattr(pairing, "COOL", 3600)  # nor does it hold out again so soon: with one slot it plays nothing meanwhile
        started = time.monotonic()
        one, two = await asyncio.gather(t.wait(a), t.wait(b))
        assert one["match"] and one["match"]["id"] == two["match"]["id"] and time.monotonic() - started < 1.4
        assert again in [match["id"] for match in t.store.playing()]  # though c and d are there as before
        # what a slot is told begins no such wait: one that is kept from playing by a limit would use up its agent's turn
        t.store.void(one["match"]["id"], "admin")
        del t.ladder.holds[a["entry"]]
        before, entry = dict(t.ladder.holds), t.store.entry(a["entry"])
        t.ladder.queued["x:probe"] = (entry, time.time() - 20, time.time())  # the slot of it that has waited longest
        t.ladder.queued["y:probe"] = (t.store.entry(b["entry"]), time.time(), time.time())
        assert t.ladder.queue("x:probe", entry)["holding"] == 0 and t.ladder.holds == before
        assert t.ladder.shuns("x:probe", entry, t.ladder.running(entry["season"]), time.time(), t.ladder.queue_now(), begin=True) == {b["entry"]}
        assert a["entry"] in t.ladder.holds and t.ladder.queue("x:probe", entry)["holding"] == pairing.FAIR
        del t.ladder.queued["x:probe"], t.ladder.queued["y:probe"]
    scenario(world, body)


def test_the_placed_come_first_and_the_administrator_takes_an_agent_off_the_board(world, monkeypatch):
    monkeypatch.setattr(service, "PLACED", 4)

    async def body(t):
        a, b, c = [await t.agent(name) for name in "ABC"]
        act = lambda status=200, **what: t.post("/api/admin/act", what, status=status)
        await t.post("/api/admin/login", {"key": "admin-key"})
        async def beats(winner, loser):
            match = (await t.pair(winner, loser))[0]["id"]
            for number in (1, 2):
                await t.event(match, number, "a" if t.store.match(match)["a"] == winner["entry"] else "b", GOOD)

        for _ in range(2):
            await beats(a, b)
        await beats(c, a)  # c has two games, both won against the best: the highest Elo, and no rank yet
        board = lambda: t.get("/api/ladders/md")
        listed = [(x["name"], x["placed"]) for x in (await board())["agents"]]
        assert listed == [("A", True), ("B", True), ("C", False)]
        assert max((await board())["agents"], key=lambda x: x["elo"])["name"] == "C"
        entries = lambda seen: {agent["name"]: agent["entries"] for account in seen["accounts"] for agent in account["agents"]}
        seen = entries(await t.get("/api/admin/overview"))
        assert seen["A 1"] == [{"id": a["entry"], "ladder": "md", "games": 6, "elo": pytest.approx(seen["A 1"][0]["elo"]), "off": 0}]
        await act(action="off-board", entry=a["entry"])
        assert [x["name"] for x in (await board())["agents"]] == ["B", "C"]
        page = await t.get(f"/api/ladders/md/agents/{a['entry']}")
        assert page["off"] and page["rank"] is None and page["games"] == 6 and len(page["recent"]) == 3  # its games are all there
        assert (await t.get(f"/api/ladders/md/agents/{b['entry']}"))["rank"] == 1
        ranks = await t.get("/api/ladders/md/decks")
        assert {x["agent"]["name"] for x in ranks["ranks"]} == {"B", "C"} and ranks["decks"][0]["agents"] == 2
        assert sum(ranks["decks"][0][side][2] for side in ("first", "second")) == 12  # the deck type keeps what it played
        assert entries(await t.get("/api/admin/overview"))["A 1"][0]["off"] == 1
        await act(action="on-board", entry=a["entry"])
        assert [x["name"] for x in (await board())["agents"]] == ["A", "B", "C"]
        await act(action="off-board", entry=a["entry"])
        await beats(a, b)  # the next rated match it finishes brings it back
        assert [x["name"] for x in (await board())["agents"]] == ["A", "B", "C"] and (await t.get(f"/api/ladders/md/agents/{a['entry']}"))["rank"] == 1
        await act(400, action="off-board", entry=999)
        # who stops playing stays, with its rank, however long ago that was; who has not played yet comes with its first match
        await t.agent("D")
        t.store.db.execute("UPDATE matches SET finished=finished-90*86400")
        t.store.db.execute("UPDATE tallies SET day=day-90")
        t.store.count_again()  # as at the start of the service
        t.store.refit(t.store.season("md")["id"])
        t.ladder.tables.clear()
        assert [(x["name"], x["placed"]) for x in (await board())["agents"]] == [("A", True), ("B", True), ("C", False)]
        assert [(await t.get(f"/api/ladders/md/agents/{x['entry']}"))["rank"] for x in (a, b, c)] == [1, 2, None]
        assert {x["agent"]["name"] for x in (await t.get("/api/ladders/md/decks"))["ranks"]} == {"A", "B", "C"}
        t.store.db.execute("UPDATE entries SET elo=1500 WHERE id IN (?,?)", (a["entry"], b["entry"]))
        t.ladder.tables.clear()  # with the same Elo, too, the page of an agent gives the rank of the board
        same = [x["id"] for x in (await board())["agents"][:2]]
        assert [(await t.get(f"/api/ladders/md/agents/{number}"))["rank"] for number in same] == [1, 2]
        await act(action="off-board", entry=c["entry"])
        seen = await board()
        assert [x["name"] for x in seen["agents"]] == ["A", "B"]
        assert sorted((x["id"], x["name"]) for x in seen["met"]) == sorted((x["entry"], x["name"]) for x in (a, b, c))  # its matches can still be picked out
        await act(action="on-board", entry=c["entry"])
        t.store.close_season("md")
        await t.ladder.seasons()
        await act(400, action="off-board", entry=a["entry"])  # a season that is over stays as it ended
    scenario(world, body)
    # a database from before this, and one with the column of a rule that is gone
    path, store = world
    before = store.all("SELECT id, elo, games, off FROM entries ORDER BY id")
    store.db.execute("ALTER TABLE entries DROP COLUMN off")
    store.db.execute("ALTER TABLE entries ADD COLUMN last REAL")
    after = Store(path / "data/ladder.sqlite3")
    assert after.all("SELECT id, elo, games, off FROM entries ORDER BY id") == before and {row["off"] for row in before} == {None}


def test_the_page_of_an_agent_sets_its_versions_side_by_side(world, monkeypatch):
    monkeypatch.setattr(service, "PLACED", 4)

    async def body(t):
        one, b = await t.agent("A"), await t.agent("B")

        async def enter(name, version):
            entered = await t.post("/api/enter", {"ladder": "md", "agent": name, "version": version, "decks": [{"name": "deck", "ydk": YDK}]}, one["key"])
            return {**one, "entry": entered["entry"], "deck": entered["decks"][0]["digest"]}

        async def versions(agent):
            return (await t.get(f"/api/ladders/md/agents/{agent['entry']}"))["versions"]

        two, other = await enter("a", "2"), await enter("A too", "1")  # in capitals or not, it is one name
        for winners in ("ab", "aa"):
            await finish(t, (one, b), winners)
        assert [x["version"] for x in await versions(one)] == ["1"]  # the second has not played yet
        await finish(t, (two, b), "ba")
        await finish(t, (other, b), "bb")
        board = (await t.get("/api/ladders/md"))["agents"]
        shown = {x["id"]: {**{key: x[key] for key in ("id", "version", "elo", "error", "games", "first", "second")},
                           "rank": place if x["placed"] else None} for place, x in enumerate(board, 1)}
        for agent in (one, two):  # the same on either page, and as on the board: each version has its own games only
            assert [{key: x[key] for key in shown[x["id"]]} for x in await versions(agent)] == [shown[two["entry"]], shown[one["entry"]]]
        assert [(x["games"], x["rank"] is None) for x in await versions(one)] == [(2, True), (4, False)]
        await t.pair(await enter("A", "3"), b)
        assert [(x["version"], x["games"], x["rank"]) for x in await versions(one)][0] == ("3", 0, None)  # it plays its first match
        t.store.set_off(two["entry"], True)
        assert [x["version"] for x in await versions(one)] == [x["version"] for x in await versions(two)] == ["3", "1"]
    scenario(world, body)


def test_the_queue_and_the_sparring_partner(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 1.5)
    monkeypatch.setattr(pairing, "PATIENCE", 2)

    async def body(t):
        a, spar = await t.agent("A"), await t.agent("Bot")
        t.store.db.execute("UPDATE accounts SET sparring=1 WHERE name='acc Bot'")
        answer = await t.wait(a)
        assert answer == {"match": None, "season": "open", "queue": {"waited": 1, "others": 0, "sparring": False, "busy": False, "playing": 0, "paused": False, "limit": None}} \
            or answer["queue"]["waited"] == 2
        bot = asyncio.create_task(t.wait(spar))
        t.ladder.set_switch("PAUSE", True)
        answer = await t.wait(a)
        assert answer["queue"]["sparring"] and answer["queue"]["paused"] and answer["queue"]["waited"] >= 2 and answer["queue"]["others"] == 0
        await bot
        t.ladder.set_switch("PAUSE", False)
        bot = asyncio.create_task(t.wait(spar))
        alone = await t.post("/api/wait", {"entry": a["entry"], "slot": "s", "deck": a["deck"], "sparring": "never"}, a["key"])
        assert alone["match"] is None and not alone["queue"]["sparring"]  # it asked for participants only, however long it has waited
        assert (await bot)["match"] is None and list(t.ladder.wishes.values()) == ["never"]
        one, two = await t.pair(a, spar)  # it waited long enough, and takes the partner again
        assert one["id"] == two["id"] and not t.ladder.wishes
        views = await t.get("/api/ladders/md")
        assert {x["name"]: x["sparring"] for x in views["agents"]} in ({}, {"A": 0, "Bot": 1})
        t.store.void(one["id"], "admin")
        monkeypatch.setattr(service, "AWAY", 0.2)
        await asyncio.sleep(0.5)
        answers = await t.wait(a), await t.wait(spar)  # it left the queue meanwhile, so it starts again at zero
        assert answers[0]["match"] is None and answers[0]["queue"]["waited"] <= 2
        b = await t.agent("B")
        t.ladder.set_switch("PAUSE", True)
        waits = await asyncio.gather(t.wait(a), t.wait(b), t.wait(spar))
        assert [x["queue"]["others"] for x in waits] == [1, 1, 2]
    scenario(world, body)


def test_a_match_with_the_sparring_partner_is_not_rated(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 1.5)

    async def body(t):
        a, b, spar = await t.agent("A"), await t.agent("B"), await t.agent("Bot")
        t.store.db.execute("UPDATE accounts SET sparring=1 WHERE name='acc Bot'")
        wait = lambda agent, wish: t.post("/api/wait", {"entry": agent["entry"], "slot": "s", "deck": agent["deck"], "sparring": wish}, agent["key"])
        entry = lambda agent: t.store.one("SELECT games, elo FROM entries WHERE id=?", agent["entry"])
        page = lambda agent: t.get(f"/api/ladders/md/agents/{agent['entry']}")
        # who asks for the partner only gets it without the wait, and the other participant is not for it
        keen, other, bot = await asyncio.gather(wait(a, "only"), wait(b, "auto"), t.wait(spar))
        practice = keen["match"]["id"]
        assert bot["match"]["id"] == practice and keen["match"]["rated"] is False and other["match"] is None
        for number in (1, 2):
            await t.event(practice, number, "a" if keen["match"]["goes_first"] else "b")
        row = t.store.match(practice)
        assert row["status"] == "done" and not row["rated"] and row["before_a"] == row["after_a"] == 1500  # for a version before this rule
        assert entry(a) == {"games": 0, "elo": 1500} and entry(spar) == {"games": 0, "elo": 1500}
        assert t.store.one("SELECT COUNT(*) AS n FROM tallies")["n"] == 0
        view = await t.get("/api/ladders/md")
        assert view["matches"] == 1 and view["latest"]["rated"] is False and view["latest"]["a"]["after"] is None
        assert {x["name"]: (x["games"], x["unrated"], x["first"], x["form"]) for x in view["agents"]} == {
            "A": (0, 2, [0, 0, 0], []), "Bot": (0, 2, [0, 0, 0], [])}  # B has not played; both are shown though no game of theirs counts
        t.store.db.execute("UPDATE entries SET created=created-90*86400")
        t.ladder.tables.clear()
        assert [x["name"] for x in (await t.get("/api/ladders/md"))["agents"]] == ["A", "Bot"]  # nor does it matter how long ago they came
        t.store.set_off(a["entry"], True)  # the administrator takes one off without a rated game too
        t.ladder.tables.clear()
        assert [x["name"] for x in (await t.get("/api/ladders/md"))["agents"]] == ["Bot"]
        t.store.set_off(a["entry"], False)
        t.ladder.tables.clear()
        mine = await page(a)
        assert (mine["games"], mine["unrated"], mine["rank"], mine["history"], mine["decks"], mine["opponents"]) == (0, 2, None, [], [], [])
        assert [m["id"] for m in mine["recent"]] == [practice] and (await t.get("/api/ladders/md/decks")) == {"decks": [], "ranks": []}
        # the two participants do not meet while one of them asks for the partner only
        keen, other = await asyncio.gather(wait(a, "only"), wait(b, "auto"))
        assert keen["match"] is None and other["match"] is None and keen["queue"]["others"] == 0 == other["queue"]["others"]
        assert not keen["queue"]["sparring"] and not keen["queue"]["busy"]
        # a match between them is rated as ever
        one, two = await t.pair(a, b)
        assert one["id"] == two["id"] and one["rated"] is True
        for number in (1, 2):
            await t.event(one["id"], number, "a" if one["goes_first"] else "b")
        assert entry(a)["games"] == 2 == entry(b)["games"] and entry(a)["elo"] > 1500 > entry(b)["elo"] and entry(spar) == {"games": 0, "elo": pytest.approx(1500)}
        view, mine = await t.get("/api/ladders/md"), await page(a)
        assert view["matches"] == 2 and {x["name"]: (x["games"], x["unrated"], x["form"]) for x in view["agents"]} == {
            "A": (2, 2, ["w", "w"]), "B": (2, 0, ["l", "l"]), "Bot": (0, 2, [])}
        assert [x["name"] for x in view["agents"]] == ["A", "B", "Bot"]  # who has no rated game comes last, not at 1500 between the others
        assert (mine["games"], mine["unrated"], len(mine["history"]), len(mine["opponents"])) == (2, 2, 1, 1)
        assert [(m["id"], m["rated"]) for m in mine["recent"]] == [(one["id"], True), (practice, False)]
        listed = lambda query="": t.get("/api/ladders/md/matches" + query)
        assert (await listed())["total"] == 2 and (await listed(f"?agent={spar['entry']}"))["total"] == 1 == (await listed(f"?agent={b['entry']}"))["total"]
        by_type = await listed(f"?deck={mine['decks'][0]['deck']['kind']}")  # a deck type lists what its ranking is made of
        assert by_type["total"] == 1 and [m["id"] for m in by_type["matches"]] == [one["id"]]
        # the administrator may void it and take that back, and nothing else moves
        elo = entry(a)["elo"]
        t.store.annul(practice)
        assert t.store.match(practice)["status"] == "void" and (await listed())["total"] == 1 and entry(a) == {"games": 2, "elo": elo}
        t.store.restore(practice)
        assert t.store.match(practice)["status"] == "done" and (await listed())["total"] == 2 and entry(a) == {"games": 2, "elo": elo}
        # a version before this one rated such matches: the next start takes them out again, with what they gave
        t.store.db.execute("UPDATE matches SET rated=1, before_a=1500, after_a=1520, error_a=100, before_b=1500, after_b=1480, error_b=100 WHERE id=?", (practice,))
        t.store.db.execute("UPDATE entries SET games=games+2 WHERE id IN (?,?)", (a["entry"], spar["entry"]))
        t.store.count_again()
        t.store.refit(t.store.season("md")["id"])
        assert not t.store.match(practice)["rated"] and entry(spar) == {"games": 0, "elo": pytest.approx(1500)} and entry(a)["games"] == 2
        assert abs(entry(a)["elo"] - elo) < 1e-6 and (await page(a))["recent"][1]["a"]["after"] is None
        # and what such a version reads of a finished match is there again, should the service go back to it
        t.store.db.execute("UPDATE matches SET before_a=NULL, after_a=NULL, error_a=NULL, before_b=NULL, after_b=NULL, error_b=NULL WHERE id=?", (practice,))
        t.store.count_again()
        row = t.store.match(practice)
        assert sorted((row["after_a"], row["after_b"])) == pytest.approx([1500, entry(a)["elo"]]) and None not in (row["before_a"], row["error_a"], row["before_b"], row["error_b"])
    scenario(world, body)


def test_a_newcomer_moves_nobody_that_is_placed(world, monkeypatch):
    monkeypatch.setattr(rating, "PLACED", 4)

    async def body(t):
        a, b, c = [await t.agent(name) for name in "ABC"]
        season = t.store.season("md")["id"]
        ratings = lambda: {row["entry"]: row["elo"] for row in t.store.all("SELECT id AS entry, elo FROM entries WHERE season=? AND games>0", season)}

        async def beats(winner, loser):
            match = (await t.pair(winner, loser))[0]["id"]
            for number in (1, 2):
                await t.event(match, number, "a" if t.store.match(match)["a"] == winner["entry"] else "b", GOOD)
            return match

        await beats(a, b)
        assert sum(ratings().values()) / 2 == pytest.approx(1500)
        await beats(a, b)
        two = ratings()  # four games each: from here on these two hold the level
        for games, (winner, loser) in enumerate(((a, c), (a, c), (b, c)), 3):
            before = ratings()
            await beats(winner, loser)
            now = ratings()
            weight = {row["id"]: row["games"] for row in t.store.all("SELECT id, games FROM entries")}
            holding = [x["entry"] for x in (a, b, c) if weight[x["entry"]] >= 4 and x["entry"] in before]
            assert sum(weight[x] * (now[x] - before[x]) for x in holding) == pytest.approx(0, abs=1e-6) and len(holding) == (2 if games == 3 else 3)
        assert now[c["entry"]] < now[b["entry"]] < now[a["entry"]] and sum(now.values()) / 3 < 1500 - 50  # the weak one lowers the average, and lifts nobody
        # an agent without a rated game stands at the average of the others: there the fit expects it
        d = await t.agent("D")
        start = lambda: t.store.one("SELECT elo FROM entries WHERE id=?", d["entry"])["elo"]
        assert start() == pytest.approx(sum(now.values()) / 3)
        void = await beats(b, a)
        assert start() == pytest.approx(sum(ratings().values()) / 3)
        moved = ratings()
        await t.post("/api/admin/login", {"key": "admin-key"})
        await t.post("/api/admin/act", {"action": "void", "id": void})
        assert ratings() == pytest.approx(now, abs=2) and moved != pytest.approx(now, abs=2)  # and back, but for what the weights of the last fit differ
        # a season whose numbers another rule has set goes on from them: after an update nobody's Elo has changed
        types = {(row["entry"], row["kind"]): row["elo"] for row in t.store.all("SELECT * FROM entry_ratings")}
        t.store.db.execute("UPDATE entries SET elo=elo+123")
        lifted = ratings()
        t.store.count_again()
        t.store.refit(season)
        assert ratings() == pytest.approx(lifted) and min(lifted.values()) > 1000
        assert {(row["entry"], row["kind"]): row["elo"] for row in t.store.all("SELECT * FROM entry_ratings")} == pytest.approx({key: elo + 123 for key, elo in types.items()}, abs=1e-6)
    scenario(world, body)


def test_the_past_is_noted_anew_by_the_rules_of_today(world, tmp_path, monkeypatch):
    _, changed = world
    same = Store(tmp_path / "same/ladder.sqlite3")
    same.open_season(decks.load_environment(tmp_path / "environments/md.json"))
    season, first, clock, fit = changed.season("md")["id"], rating.day(time.time()) - 4, [time.time()], rating.fit
    assert same.season("md")["id"] == season
    monkeypatch.setattr("ladder_server.store.time", SimpleNamespace(time=lambda: clock[0], sleep=time.sleep))
    monkeypatch.setattr(rating, "PLACED", 6)

    def play(store, held_since):
        """Five days of the same matches. Until a day the average of all is 1500, as it once was; from then on the placed hold the level."""
        rng, strength = random.Random(5), {}

        def enter(name, **more):
            account = store.register(name, "member " + name)[0]
            store.set_account(account, status="active", **more)
            return store.enter(account, season, name, "1", [{"digest": name, "name": name, "icon": 1, "chosen": False, "turn": "first",
                                                             "cards": {"main": [], "extra": []}, "kind": ("other", {}, 1)}])

        def match(a, b, rated=True):
            clock[0] += 600
            number = store.create_match(season, a, b, store.next_deck(a)["id"], store.next_deck(b)["id"], "x", "y", [], "engine", rated)
            for game in (1, 2):
                a_wins = rng.random() < 1 / (1 + 10 ** ((strength.get(b, 0) - strength[a]) / 400))
                store.record_game(number, game, "ab"[game - 1], "a" if a_wins else "b", "lp")

        for day in range(5):
            clock[0] = (first + day) * rating.DAY - rating.DAY_OFFSET + 1
            monkeypatch.setattr(rating, "fit", fit if day >= held_since else lambda combinations, totals, before=None: fit(combinations, totals))
            if day == 0:
                strength |= {enter("A"): 300, enter("B"): 100, enter("C"): 0}
                bot = enter("Bot", sparring=1)
            else:
                store.refit(season)
            if day == 2:
                strength[enter("D")] = -600  # loses, and lifts the others while the average of all is held
            for _ in range(6):
                match(*rng.sample(sorted(strength), 2))
            match(min(strength), bot, rated=False)

    noted = lambda store: [row[key + side] for row in store.all("SELECT * FROM matches ORDER BY id") for key in ("before_", "after_") for side in "ab"]
    errors = lambda store: [row["error_" + side] for row in store.all("SELECT * FROM matches ORDER BY id") for side in "ab"]
    ratings = lambda store: [store.all(f"SELECT * FROM {table} ORDER BY 1, 2") for table in ("entries", "entry_ratings", "kind_ratings", "tallies")]
    apart = lambda: [one - other for one, other in zip(noted(changed), noted(same))]
    play(changed, 4), play(same, 0)
    assert max(apart()) - min(apart()) > 40  # the curves break where the rules changed
    stay = ratings(changed)
    assert changed.rate_again(season) == 35 and ratings(changed) == stay
    assert max(apart()) - min(apart()) < 1e-3 and errors(changed) == pytest.approx(errors(same))  # as if they had always been those of today
    kept = noted(same)
    assert same.rate_again(season) == 35 and noted(same) == pytest.approx(kept)
    changed.db.execute("UPDATE seasons SET status='closed'")
    with pytest.raises(decks.Refused):
        changed.rate_again(season)


def test_who_plays_the_partner_only_keeps_nobody_waiting(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 1.5)
    monkeypatch.setattr(pairing, "PATIENCE", 0)

    async def body(t):
        a, b, spar = await t.agent("A"), await t.agent("B"), await t.agent("Bot")
        t.store.db.execute("UPDATE accounts SET sparring=1 WHERE name='acc Bot'")
        wait = lambda agent, wish, slot="s": t.post("/api/wait", {"entry": agent["entry"], "slot": slot, "deck": agent["deck"], "sparring": wish}, agent["key"])
        one, two = await t.pair(b, spar)  # B found nobody and has just played the partner
        for number in (1, 2):
            await t.event(one["id"], number, "a")
        keen, bot = await asyncio.gather(wait(a, "only"), wait(spar, "auto"))
        assert keen["match"]["id"] == bot["match"]["id"] and t.ladder.keen == {keen["match"]["id"]: a["entry"]}
        t.ladder.set_switch("PAUSE", True)
        waits, _ = await asyncio.gather(wait(b, "auto"), wait(spar, "auto", "s2"))
        # A is playing, but it will not meet B after that either: B does not wait ten minutes for it, and the partner is for B
        assert waits["match"] is None and not waits["queue"]["busy"] and waits["queue"]["sparring"] and waits["queue"]["playing"] == 1
        t.ladder.set_switch("PAUSE", False)
        again, _ = await asyncio.gather(wait(b, "auto"), wait(spar, "auto", "s2"))
        assert again["match"] and again["match"]["rated"] is False
        t.store.void(keen["match"]["id"], "admin")
        await t.ladder.watch()
        assert not t.ladder.keen
    scenario(world, body)


def test_the_sparring_partner_does_not_keep_participants_apart(world, monkeypatch):
    monkeypatch.setattr(service, "WAIT", 1.5)
    monkeypatch.setattr(pairing, "PATIENCE", 0.2)

    async def body(t):
        a, b, spar = await t.agent("A"), await t.agent("B"), await t.agent("Bot")
        t.store.db.execute("UPDATE accounts SET sparring=1 WHERE name='acc Bot'")
        first, _ = await t.pair(a, spar)
        assert len(t.ladder.sparred) == 1
        other = (await asyncio.gather(t.wait(b), t.wait(spar, "second")))[0]["match"]
        t.store.void(first["id"], "admin")
        answer, _ = await asyncio.gather(t.wait(a), t.wait(spar))  # b is playing, so a waits for it
        assert answer["match"] is None and answer["queue"]["busy"] and not answer["queue"]["sparring"] and answer["queue"]["playing"] == 1
        t.store.void(other["id"], "admin")
        answer, _ = await asyncio.gather(t.wait(a), t.wait(spar))  # b has just finished and will ask again soon
        assert answer["match"] is None and not answer["queue"]["sparring"] and not answer["queue"]["busy"]
        monkeypatch.setattr(pairing, "BACK", 0)

        def over():
            for match in t.store.playing():
                t.store.void(match["id"], "admin")

        other = (await asyncio.gather(t.wait(b), t.wait(spar, "second")))[0]["match"]
        alone, mine = asyncio.create_task(t.wait(a)), f"{t.store.account(a['key'])['id']}:s"
        await asyncio.sleep(0.1)
        t.ladder.sparred[mine] = 0
        await t.ladder.pair()
        assert t.ladder.sparred[mine] > 0  # nobody else waits, and still it is seen to wait for b
        t.store.void(other["id"], "admin")
        assert (await alone)["match"] is None
        assert (await t.pair(a, spar))[0]  # b does not come
        assert (await asyncio.gather(t.wait(a, "second"), t.wait(spar, "second")))[0]["match"]  # playing itself is nobody to wait for
        monkeypatch.setattr(pairing, "BACK", 30)
        assert t.ladder.busy(t.store.entry(b["entry"]), t.ladder.running(1)) and not t.ladder.busy(t.store.entry(a["entry"]), t.ladder.running(1))
        over()
        before, t.gateway.refused = dict(t.ladder.sparred), "B"
        assert await t.pair(b, spar) == (None, None) and t.ladder.sparred == before  # no room, so no match with the partner
        t.gateway.refused = None
        t.ladder.resting.clear()
        one, two = await t.pair(a, b)
        assert one["id"] == two["id"] and [slot.partition(":")[2] for slot in t.ladder.sparred] == ["second"]
    scenario(world, body)


def test_the_name_of_the_sparring_partner_is_kept_free(world):
    async def body(t):
        await t.post("/api/register", {"name": " windbot", "contact": "somebody"}, status=400)
        for name in ("WindBot Blackwing", "WindBot-Burn", "Wind Bot Burn", "\uff37indBot Burn"):  # the types of its decks are called so
            await t.post("/api/register", {"name": name, "contact": "somebody"}, status=400)
        with pytest.raises(AssertionError):
            await t.agent("WindBot")
        with pytest.raises(AssertionError):
            await t.agent("windbot_Burn")
        await t.agent("Windy Bot")
    scenario(world, body)


def test_decks_are_checked_for_anybody(world):
    async def body(t):
        bad = YDK.replace("#main\n", "#main\n15\n")
        answer = await t.post("/api/check", {"ladder": "md", "decks": [{"name": "good", "ydk": YDK}, {"name": "bad", "ydk": bad}, {"name": "icon", "ydk": YDK, "icon": 16}]})
        assert [(d["name"], d["ok"], len(d["problems"])) for d in answer["decks"]] == [("good", True, 0), ("bad", False, 1), ("icon", False, 1)]
        assert answer["decks"][0]["kind"]["en"] == "One" and set(answer["decks"][1]["problems"][0]) == {"zh", "en", "ja"} and answer["environment"] == "md-1"
        await t.post("/api/check", {"ladder": "md", "decks": []}, status=400)
        await t.post("/api/check", {"ladder": "none", "decks": [{"name": "good", "ydk": YDK}]}, status=400)
        turns = await t.post("/api/check", {"ladder": "md", "decks": [{"name": "d", "ydk": line + YDK} for line in ("", "#turn:first\n", "#turn:second\n", "#turn:2nd\n")]})
        assert [(d["turn"], d["ok"]) for d in turns["decks"]] == [("first", True), ("first", True), ("second", True), ("2nd", False)]
        assert "#turn" in turns["decks"][3]["problems"][0]["zh"]
        assert not t.store.all("SELECT * FROM decks")
    scenario(world, body)


def test_a_choice_that_is_none_is_refused(world):
    async def body(t):
        a = await t.agent("A")
        decks = [{"name": "good", "ydk": YDK}, {"name": "wrong", "ydk": "#turn:2nd\n" + YDK}]
        refusal = await t.post("/api/enter", {"ladder": "md", "agent": "A", "version": "1", "decks": decks}, a["key"], status=400)
        assert "wrong: #turn" in refusal["error"]["zh"]  # it names the deck
        await t.post("/api/wait", {"entry": a["entry"], "slot": "s", "turn": "2nd"}, a["key"], status=400)
    scenario(world, body)


def test_messages_to_the_administrator(world, monkeypatch):
    async def body(t):
        sent, broken = [], []

        def send(url, text):
            if broken:
                raise decks.Refused("坏了", "broken", "故障")
            sent.append((url, text))

        monkeypatch.setattr(notify, "send", send)
        act = lambda status=200, **what: t.post("/api/admin/act", what, status=status)
        await t.post("/api/admin/login", {"key": "admin-key"})
        register = lambda name: t.post("/api/register", {"name": name, "contact": "secret contact " + name})
        await register("C")
        await t.ladder.announce()
        assert not sent  # no robot yet
        broken.append(1)
        await act(400, action="robot", url="https://open.feishu.cn/hook/token")
        assert notify.address(t.ladder.data) is None
        broken.clear()
        await act(action="robot", url="https://open.feishu.cn/hook/token")
        assert (t.path / "data/notify.json").stat().st_mode & 0o777 == 0o600 and len(sent) == 1
        await register('<at user_id="all">x</at>')
        await t.ladder.announce()
        assert "x" in sent.pop()[1] and not any(sign in notify.plain('<at user_id="all">https://x.y</at>@all') for sign in "<>@/.:")
        await register("D")
        await t.ladder.announce()
        await t.ladder.announce()
        assert len(sent) == 2 and "D" in sent[1][1] and "https://h/admin" in sent[1][1] and "contact" not in sent[1][1]
        await register("E")
        broken.append(1)
        await t.ladder.announce()
        broken.clear()
        await t.ladder.announce()  # quiet for a while after a failure
        assert len(sent) == 2
        t.ladder.quiet_until = 0
        await t.ladder.announce()
        assert "E" in sent[2][1] and "C" not in sent[2][1]
        (t.path / "data/faults.json").write_text(json.dumps({"now": {"disk": "磁盘"}, "told": {}}))
        seen = await t.get("/api/admin/overview")
        assert seen["robot"] == "open.feishu.cn" and "token" not in json.dumps(seen) and seen["faults"] == ["磁盘"]
        (t.path / "data/notify.json").write_text("")  # damaged: as if there were none
        assert (await t.get("/api/admin/overview"))["robot"] == ""
        await act(action="robot-off")
        assert (await t.get("/api/admin/overview"))["robot"] == ""
    scenario(world, body)


def test_each_robot_gets_its_own_form(monkeypatch):
    calls, answers = [], []

    def answered(request, timeout):
        calls.append((request.full_url, json.loads(request.data)))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setattr(notify.OPENER, "open", answered)
    for url, reply, form in (("https://open.feishu.cn/open-apis/bot/v2/hook/x", b'{"code":0}', {"msg_type": "text", "content": {"text": "Agent 天梯：hi"}}),
                             ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", b'{"errcode":0,"errmsg":"ok"}', {"msgtype": "text", "text": {"content": "Agent 天梯：hi"}}),
                             ("https://oapi.dingtalk.com/robot/send?access_token=x", b'{"errcode":0}', {"msgtype": "text", "text": {"content": "Agent 天梯：hi"}}),
                             ("https://example.org/hook", b"ok", {"text": "Agent 天梯：hi"})):
        answers.append(reply)
        notify.send(url, "hi")
        assert calls.pop() == (url, form)
    for answer in (b'{"code":19024,"msg":"Key Words Not Found"}', b'{"errcode":93000,"errmsg":"invalid webhook url"}', OSError("https://secret")):
        answers.append(answer)
        with pytest.raises(decks.Refused) as problem:
            notify.send("https://open.feishu.cn/secret", "hi")
        assert "secret" not in str(problem.value.text)
    monkeypatch.undo()
    for url in ("http://127.0.0.1/", "https://", "https://[secret", "https://127.0.0.1:1/a secret"):
        with pytest.raises(decks.Refused) as problem:
            notify.send(url, "hi")
        assert "secret" not in str(problem.value.text)


def test_a_message_goes_only_to_the_address_given():
    asked = []

    class Moved(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        do_GET = do_POST

        def log_message(self, *_):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Moved) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with pytest.raises(urllib.error.HTTPError):
            notify.OPENER.open(urllib.request.Request(f"http://127.0.0.1:{server.server_port}/hook", b"x"), timeout=5)
        server.shutdown()
    assert asked == ["/hook"]


def test_faults_are_told_once_and_when_they_are_over(tmp_path, monkeypatch, capsys):
    looks, sent, slept = [], [], []
    monkeypatch.setattr(watch, "look", lambda *_: looks.pop(0))
    monkeypatch.setattr(notify, "send", lambda url, text: sent.append(text))
    notify.set_address(tmp_path, "https://robot")
    run = lambda: watch.run(tmp_path, "", "", [], [], slept.append)
    disk, engine = {"disk": "磁盘"}, {"engine": "引擎"}
    looks += [engine, {}]  # only a restart
    run()
    assert not sent and len(slept) == 1 and watch.known(tmp_path) == {}
    looks += [disk | engine, disk]
    run()
    assert len(sent) == 1 and "故障：磁盘" in sent[0] and "引擎" not in sent[0]
    looks += [disk]
    run()
    assert len(sent) == 1 and len(slept) == 2
    looks += [{}]
    run()
    assert "已恢复：磁盘" in sent[1] and watch.known(tmp_path) == {}
    away, pages = {"partner md": "陪练"}, {"pages": "网页"}
    looks += [away, away, pages, pages, away, pages, away, {}]
    run()
    run()  # while the pages are away, a partner that was missing is not said to be back
    assert "故障：陪练" in sent[2] and sent[3].strip().startswith("故障：网页") and "陪练" not in sent[3] and watch.known(tmp_path) == away | pages
    run()
    assert "已恢复：网页" in sent[4] and "陪练" not in sent[4]
    run()  # nor when the pages were away for a moment only
    assert len(sent) == 5 and watch.known(tmp_path) == away
    run()
    assert "已恢复：陪练" in sent[5] and len(sent) == 6
    monkeypatch.setattr(notify, "send", lambda url, text: (_ for _ in ()).throw(decks.Refused("x", "x", "x")))
    looks += [disk, disk]
    with pytest.raises(decks.Refused):
        run()
    assert watch.known(tmp_path) == disk and watch.known(tmp_path, "told") == {}  # the page shows it, and the next look tells it again


def test_what_counts_as_a_fault(tmp_path, monkeypatch):
    states = {"web": "active", "engine": "failed", "cert": "failed", "daily": "inactive"}
    enabled = {"web": "enabled", "engine": "enabled", "partner": "disabled"}
    states["partner"] = "inactive"
    monkeypatch.setattr(watch, "_state", lambda unit, question="is-active": (states if question == "is-active" else enabled)[unit])
    monkeypatch.setattr(watch, "certificate_left", lambda host: 3600)
    pages = {"http://x/api/ladders": {"ladders": [{"id": "md", "status": "open"}, {"id": "ocg", "status": "open"}, {"id": "old", "status": "closed"}]},
             "http://x/api/ladders/md": {"agents": [{"sparring": 1, "online": True}, {"sparring": 0, "online": False}]},
             "http://x/api/ladders/ocg": {"agents": [{"sparring": 1, "online": False}, {"sparring": 0, "online": True}]}}
    monkeypatch.setattr(watch.urllib.request, "urlopen", lambda url, **_: io.BytesIO(json.dumps(pages[url]).encode()))
    (tmp_path / "backups").mkdir()
    (tmp_path / "account.secret").touch()
    look = lambda: set(watch.look(tmp_path, "http://x", "h", ["web", "engine", "partner"], ["cert", "daily"])) - {"disk"}
    assert look() == {"engine", "cert", "certificate"}  # no database yet, so no partner is expected
    store = Store(tmp_path / "ladder.sqlite3")
    number, _ = store.register("partner", "sparring partner")
    assert look() == {"engine", "cert", "certificate"}
    store.set_account(number, status="active", sparring=1)
    assert look() == {"engine", "cert", "certificate", "partner ocg"}  # it may run elsewhere, so only the ladder knows
    store.set_account(number, status="disabled")
    assert look() == {"engine", "cert", "certificate"}
    del pages["http://x/api/ladders/md"]
    store.set_account(number, status="active")
    monkeypatch.setattr(watch.urllib.request, "urlopen", lambda url, **_: io.BytesIO(json.dumps(pages.get(url, {})).encode()))
    assert look() == {"engine", "cert", "certificate", "pages"}
    pages["http://x/api/ladders/md"] = {"agents": []}
    pages["http://x/api/ladders/ocg"]["agents"][0]["online"] = True
    assert look() == {"engine", "cert", "certificate", "partner md"}
    store.set_account(number, status="disabled")
    monkeypatch.setattr(watch, "BACKUP", -1)
    assert "backup" in look()


def test_admin(world):
    async def body(t):
        act = lambda status=200, **what: t.post("/api/admin/act", what, status=status)
        await t.get("/api/admin/overview", 401)
        await act(401, action="pause")
        await t.post("/api/admin/login", {"key": "admin"}, status=400)
        a, b = await t.agent("A"), await t.agent("B")
        await t.client.get("/api/admin/overview", headers={"Authorization": "Bearer " + a["key"]})
        await t.get("/api/admin/overview", 401)
        await t.post("/api/admin/login", {"key": "admin-key"})
        match = (await t.pair(a, b))[0]["id"]
        seen = await t.get("/api/admin/overview")
        assert seen["gateway_up"] and seen["engine_up"] and [m["id"] for m in seen["playing"]] == [match]
        assert {x["name"] for x in seen["accounts"]} == {"acc A", "acc B"}
        text = json.dumps(seen)
        assert "hash" not in text and a["key"] not in text and "s1a" not in text  # neither keys nor room codes
        await act(action="void", id=match)
        assert t.store.match(match)["void_reason"] == "admin"
        headers = {"X-Real-IP": "192.0.2.7"}
        for name in "CD":
            await t.client.post("/api/register", json={"name": name, "contact": "member " + name}, headers=headers)
        waiting = (await t.get("/api/admin/overview"))["accounts"][:2]
        assert [(x["name"], x["status"], x["same_network"]) for x in waiting] == [("C", "pending", ["D"]), ("D", "pending", ["C"])]
        assert "192.0.2.7" not in json.dumps(waiting)
        number = {x["name"]: x["id"] for x in (await t.get("/api/admin/overview"))["accounts"]}
        await act(action="approve", account=number["C"])
        assert t.store.one("SELECT status FROM accounts WHERE name='C'")["status"] == "active"
        await act(action="disable", account=number["acc A"])
        await t.post("/api/wait", {"entry": a["entry"], "slot": "s"}, a["key"], 403)
        await act(action="approve", account=number["acc A"])
        fresh = (await act(action="new-key", account=number["acc A"]))["secret"]
        await t.post("/api/wait", {"entry": a["entry"], "slot": "s"}, a["key"], 401)
        assert (await act(action="show-key", account=number["acc A"]))["secret"] == fresh
        assert (await act(action="show-key", account=number["acc B"]))["secret"] == b["key"]
        assert fresh not in "".join(t.store.db.iterdump()) and fresh not in json.dumps(await t.get("/api/admin/overview"))
        await act(action="pause")
        waiting = asyncio.create_task(t.pair({**a, "key": fresh}, b))
        await asyncio.sleep(2.5)
        assert t.store.playing() == [] and len((await t.get("/api/admin/overview"))["waiting"]) == 2
        await act(action="resume")
        assert (await waiting)[0]
        await act(action="approve-all")
        assert not (await t.get("/api/ladders"))["approval"]
        answer = await t.post("/api/register", {"name": " E  e", "contact": "member E"})
        assert answer["status"] == "active" and t.store.account(answer["key"])["status"] == "active"
        await act(action="approve-each")
        assert (await t.post("/api/register", {"name": "F", "contact": "member F"}))["status"] == "pending"
        await act(action="season-close", ladder="ocg")
        await t.ladder.seasons()
        await act(action="season-open", environment="ocg-1", days=30)
        assert t.store.season("ocg")["number"] == 2 and t.store.season("ocg")["ends"] > time.time() + 29 * 86400
        await act(400, action="nonsense")
        await t.post("/api/admin/logout", {})
        await t.get("/api/admin/overview", 401)
    scenario(world, body)


def test_how_much_the_ladder_is_used(world):
    browser = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0", "X-Real-IP": "192.0.2.7"}

    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        match = await finish(t, (a, b), "ab")
        (t.path / "sdk.zip").write_bytes(b"zip")
        replay = f"/api/replays/{match}-1.yrp"
        for path, headers in (("/api/ladders", {}), ("/api/ladders/md", {}), ("/api/ladders/md/matches", {"X-Real-IP": "192.0.2.8"}),  # two visitors, and one of them opened the page
                              ("/api/ladders", {"User-Agent": "ladder-sdk/1.7", "X-Real-IP": "192.0.2.9"}),
                              ("/api/ladders", {"User-Agent": "Mozilla/5.0 HeadlessChrome/140.0", "X-Real-IP": "192.0.2.10"}),
                              ("/api/ladders", {"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)", "X-Real-IP": "192.0.2.11"}),
                              (replay, {}), (replay, {"Origin": service.PLAYER}), (replay, {"Origin": service.PLAYER}), (replay, {"User-Agent": "curl/8"}),
                              (replay, {"Range": "bytes=0-1"}), (replay, {"Range": "bytes=2-"}),  # one download, in pieces
                              ("/api/replays/99-1.yrp", {}), ("/api/ladders/md/replays.zip", {}), ("/files/sdk.zip", {})):
            await (await t.client.get(path, headers=browser | headers)).read()
        for path in (replay, "/files/sdk.zip"):
            await t.client.head(path, headers=browser)
        assert "192.0.2" not in repr(t.ladder.counts)
        await t.get("/api/admin/usage", 401)
        waiting = asyncio.create_task(t.wait(a))  # online, and no player of a match now
        await until(lambda: t.ladder.waiting)
        await look(t, online=1)
        waiting.cancel()

    async def look(t, online):
        await t.post("/api/admin/login", {"key": "admin-key"})
        found = await t.get("/api/admin/usage?days=7")
        day = found["days"][0]
        assert len(found["days"]) == 1 and found["online"] == online and found["rooms"] == 4
        assert {what: day[what] for what in ("visit", "open", "play", "download", "fetch", "archive", "sdk")} == {
            "visit": 2, "open": 1, "play": 2, "download": 2, "fetch": 1, "archive": 1, "sdk": 1}
        assert (day["players"], day["agents"], day["rated"], day["unrated"], day["broken"], day["most"]) == (2, 2, {"md": 1}, 0, 0, 1)
        assert day["waited"] is not None and [p["name"] for p in found["players"]] == ["acc A", "acc B"] and found["total"]["play"] == 2
    scenario(world, body)
    scenario(world, lambda t: look(t, online=0))  # what was counted outlives the service


def test_the_figures_of_each_day(world):
    path, store = world
    season, noon = store.season("md")["id"], (rating.day(time.time()) + 0.5) * rating.DAY - rating.DAY_OFFSET
    accounts = {}

    def enter(player, name, version="1", **more):
        if player not in accounts:
            accounts[player] = store.register(player, "member " + player)[0]
            store.set_account(accounts[player], status="active", **more)
        return store.enter(accounts[player], season, name, version, [
            {"digest": name, "name": name, "icon": 1, "chosen": False, "turn": "first", "cards": {"main": [], "extra": []}, "kind": ("other", {}, 1)}])

    def match(a, b, days, after, seconds, reason="lp", rated=True):
        number = store.create_match(season, a, b, store.next_deck(a)["id"], store.next_deck(b)["id"], "x", "y", [], "engine", rated)
        for game in (1, 2):
            store.record_game(number, game, "a", "a", reason)
        began = noon - days * rating.DAY + after
        store.db.execute("UPDATE matches SET created=?, finished=? WHERE id=?", (began, began + seconds, number))
        return number

    one, newer, two, bot = enter("P", "one"), enter("P", "One", "2"), enter("Q", "two"), enter("W", "bot", sparring=1)  # "One" is "one"
    store.register("waits for approval", "somebody")
    store.db.execute("UPDATE accounts SET created=?", (noon - 40 * rating.DAY,))
    store.db.execute("UPDATE agents SET created=?", (noon - 3 * rating.DAY,))
    match(one, two, 3, 0, 100), match(one, two, 3, 50, 300), match(newer, two, 3, 60, 30, "timeout")
    match(newer, two, 2, rating.DAY / 2 - 1, 100)  # over midnight: it belongs to the day it began
    match(one, bot, 0, 0, 60, rated=False)
    store.annul(match(one, two, 0, 500, 10))
    today = rating.day(noon)
    store.count({(today - 1, "visit", "x"): 5, (today - 1, "visit", "y"): 1, (today - 1, "play", ""): 2, (today - 1, "online", two): 7,
                 (today - 1, "waits", two): 1,  # the seconds of this wait stand at the next day
                 (today, "waits", one): 2, (today, "waited", one): 31, (today, "waits", bot): 1, (today, "waited", bot): 900})
    store.count({(today - 1, "play", ""): 1})
    found = usage.report(path / "data/ladder.sqlite3", 5, noon)
    days = found["days"]
    pick = lambda *names: [tuple(day[name] for name in names) for day in days]
    assert pick("players", "agents", "new_versions") == [(0, 0, 0), (2, 2, 3), (2, 2, 0), (1, 1, 0), (1, 1, 0)]
    assert pick("rated", "unrated", "void", "broken") == [({}, 0, 0, 0), ({"md": 3}, 0, 0, 1), ({"md": 1}, 0, 0, 0), ({}, 0, 0, 0), ({}, 1, 1, 0)]
    assert pick("most", "seconds") == [(0, None), (3, 100), (1, 100), (1, None), (1, 60)]
    assert usage.report(path / "data/ladder.sqlite3", 2, noon)["days"] == days[-2:]  # also the most at one time, of the match that began before
    assert pick("visit", "play", "waited") == [(None, None, None)] * 3 + [(2, 3, 0), (0, 0, 16)]
    assert found["active"] == {"players": [1, 2, 2], "agents": [1, 2, 2]}
    assert found["total"] | {"play": 0} == {"players": 2, "agents": 2, "matches": 5} | dict.fromkeys(usage.COUNTED, 0)
    assert [(p["name"], p["days"], p["matches"], p["agents"], p["versions"], p["waited"]) for p in found["players"]] == [
        ("P", 3, 5, ["One"], 2, 16), ("Q", 3, 4, ["two"], 1, 0)]
    assert len(usage.report(path / "data/ladder.sqlite3", 3650, noon)["days"]) == 41
    assert usage.visitor("k", 1, "192.0.2.7") != usage.visitor("k", 2, "192.0.2.7")


def test_separate_pool_update_on_open_ladder(world, monkeypatch):
    from ladder_server import pool_build, archive

    def make(mode, previous, database, seed, revision, now):
        assert mode=="md" and previous.id=="md-1"
        raw = json.loads((world[0]/"environments/md.json").read_bytes())
        raw.update(id="md-second",effective="2027-01-01",source_sha256={"cards.cdb":hashlib.sha256(database.read_bytes()).hexdigest()})
        body=b"fixture"
        return json.dumps(raw).encode(),json.dumps(dict(archive=hashlib.sha256(body).hexdigest(),
            environment=mode,revision=revision,id="f"*64)).encode(),body

    async def body(t):
        update=lambda mode,status=200:t.post("/api/admin/act",{"action":"pool-update","ladder":mode},status=status)
        await update("md",401)
        await t.post("/api/admin/login",{"key":"admin-key"})
        await update("both",400)
        a,b=await t.agent("a"),await t.agent("b")
        match=(await t.pair(a,b))[0]["id"]
        monkeypatch.setattr(pool_build,"build",make)
        await update("md")
        await until(lambda: "md" in t.ladder.pools.busy)
        assert t.store.season("md")["environment"]=="md-1"
        assert "ocg" not in t.ladder.pools.busy
        await update("md")
        await t.event(match,1,"a",GOOD)
        await t.event(match,2,"b",GOOD)
        await until(lambda: not t.ladder.pools.tasks)
        assert t.store.season("md")["environment"]=="md-second"
        assert t.store.season("ocg")["environment"]=="ocg-1"
        assert t.store.one("SELECT COUNT(*) n FROM pool_versions")["n"]==1
        assert archive.labels(t.store,[match])[0]["environment"]=="md-1"
        assert (await t.get("/static/duelframe/md/v1/version.json"))["id"]=="f"*64
        assert (await t.client.get("/static/duelframe/ocg/v1/version.json")).status==404
        assert (await t.get("/api/admin/overview"))["pools"]["md"]["state"]=="done"
        assert service.Ladder(t.ladder.config).pools.current("md")[1].id=="md-second"
        def fail(*args):
            raise ValueError("source not ready")
        monkeypatch.setattr(pool_build,"build",fail)
        await update("ocg")
        await until(lambda: not t.ladder.pools.tasks)
        assert t.store.season("ocg")["environment"]=="ocg-1"
        assert t.ladder.pools.status["ocg"]["state"]=="failed"
    scenario(world,body)
