"""HTTP service: the participants' API, matchmaking, the gateway's callbacks and the public pages."""

import asyncio
from collections import Counter
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import tempfile
import time
import unicodedata
import zipfile

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from PIL import Image

from . import archive, decks, notify, pairing, rating, replays, sdk, usage
from .admin import Admin
from .pools import Pools
from .decks import Refused
from .kinds import Kinds
from .store import CHOOSERS, GAMES, Store

LOG = logging.getLogger("ladder")
WAIT = 25  # seconds a waiting agent's request is held
ARRIVE = 90  # both agents must be in the room by then
SETTLE = 15  # and the duel must start this much later: the engine starts it when both decks are there
GRACE = 180  # a dropped agent may come back for this long
REST = 60  # after the gateway refused a room, its two agents are not paired for this long
LONGEST = 3 * 3600
AWAY = 10  # an agent that did not ask again for this long has left the queue
FRESH = 3  # seconds a ranking is reused, so that many viewers cost one query
BATCH = 200  # matches packed at a time, when all replays are downloaded
REASONS = {0: "surrender", 1: "lp", 2: "deckout", 3: "timeout"}
ART = "https://images.ygoprodeck.com/images/cards_cropped/{}.jpg"
PLAYER = "https://neos.moecube.com"  # plays a replay in the browser, which reads the file from here: /replay?url=...
Z95 = 1.96
PLACED = rating.PLACED  # games before an agent gets a rank
PLACED_DECK = 10  # and before it gets one with a deck type
WISHES = ("never", "only")  # what a waiting slot may ask for instead of the usual: no sparring partner, or nobody else
OTHER = {"a": "b", "b": "a"}


def error(status, zh, en, ja):
    return web.json_response({"error": {"zh": zh, "en": en, "ja": ja}}, status=status)


def fail(kind, zh, en, ja):
    return kind(text=json.dumps({"error": {"zh": zh, "en": en, "ja": ja}}), content_type="application/json")


@web.middleware
async def refusals(request, handler):
    try:
        return await handler(request)
    except Refused as problem:
        return web.json_response({"error": problem.text}, status=400)
    except (KeyError, TypeError, ValueError, OverflowError):
        LOG.exception("bad request %s", request.path)
        return error(400, "请求格式不对", "malformed request", "リクエストの形式が正しくありません")


class RoomRefused(ClientError):
    """The gateway works, but does not open this room."""


def person(request):
    """Whether somebody's browser asks, going by its name: programs, the SDK among them, have others."""
    name = request.headers.get("User-Agent", "")
    return "Mozilla" in name and not re.search(r"headless|bot\b|spider|crawl", name, re.IGNORECASE)


def whole(text):
    return int(text) if re.fullmatch("[0-9]{1,18}", text) else None


def added(results):
    """The sum of the results with several decks: {first: [wins, draws, games], second: ...}."""
    results = list(results)
    return {side: [sum(result[side][i] for result in results) for i in range(3)] for side in ("first", "second")}


def seat_names(names):
    """The two names for the duel. The engine takes what follows ":" or "$" for something else, knows no characters
    beyond 16 bits, and turns away a second player of the same name."""
    first, second = (" ".join("".join("?" if ord(c) > 0xFFFF else {":": "：", "$": "＄"}.get(c, c) for c in name).split())[:19]
                     for name in names)
    number = 2
    base = second
    while second.casefold() == first.casefold():
        second, number = f"{base[:16]} {number}", number + 1
    return first, second


class Outgoing(io.RawIOBase):
    """A file that is sent while it is written: taking what is there leaves only what comes after it."""

    def __init__(self):
        self.sent, self.held = 0, io.BytesIO()

    def tell(self):
        return self.sent + self.held.tell()

    def seek(self, offset):
        return self.sent + self.held.seek(offset - self.sent)

    def write(self, data):
        return self.held.write(data)

    def take(self):
        data, self.held = self.held.getvalue(), io.BytesIO()
        self.sent += len(data)
        return data


class Ladder:
    def __init__(self, config):
        self.config = config
        self.born = time.time()
        self.data = Path(config["data"])
        self.store = Store(self.data / "ladder.sqlite3")
        self.cards = decks.load_cards(config["cards"])
        self.kinds = Kinds(Path(config["kinds"]) / "themes.json", self.data / "themes.json", Path(config["kinds"]) / "series.json", self.cards)
        sorted_by = self.data / "kinds.sha256"
        if not sorted_by.exists() or sorted_by.read_text() != self.kinds.fingerprint():  # an upgrade changed the rules
            try:
                self.sort_decks()
            except Exception:
                LOG.exception("could not sort the decks again; they keep their types")
        self.store.count_again()
        self.environments = {}
        for path in sorted(Path(config["environments"]).glob("*.json")):
            environment = decks.load_environment(path)
            self.environments[environment.id] = environment
        self.engine = Path(config["engine"]).read_text().strip()  # versions of the core, scripts and card database
        self.card_file = gzip.compress(Path(config["cards"]).read_bytes(), 6, mtime=0)  # for the SDK
        self.card_tag = f'"{hashlib.sha256(self.card_file).hexdigest()[:32]}"'
        self.waiting = {}  # slot: (entry, deck, slot, future)
        self.queued = {}  # slot: (entry, waiting since, last seen), across the many requests of one wait
        self.limited = {}  # slot: when it was last kept from a match by the limit of its key or agent
        self.holds = {}  # entry: when the wait began in which it last held out for an opponent it seldom meets
        self.sparred = {}  # slot whose last match was against a sparring partner: when somebody it could wait for was last playing
        self.quiet_until = 0  # after a message to the administrator failed
        self.opening = {}  # slot: the future of the match whose room is being opened
        self.rng = random.SystemRandom()
        self.day = {}
        self.http = None
        self.art_locks, self.art_tried = {}, set()
        self.packing = asyncio.Semaphore(1)  # one batch of replays at a time, so that downloads do not slow the service down
        self.engine_seen = 0
        self.held_until = 0  # no new rooms before this, after the gateway failed
        self.resting = {}  # slot: when it may be paired again
        self.told = {}  # slot: the match it was last given; from then on the match counts for it
        self.asking = {}  # slot: how many of its requests are waiting now
        self.leaving = set()  # slots that left before they were told the match that was being made for them
        self.keen = {}  # match that is being played: the entry that is in it because it asked for the partner only
        self.places = {}  # match that is being played: where its two slots were in the queue, for the one whose opponent leaves
        self.departing = set()  # requests to leave that are still being carried out
        self.wishes = {}  # slot in the queue: "never" or "only", if it asked for no sparring partner or for nobody else
        self.tables = {}  # (season, ranking): (when, answer)
        self.counts = Counter()  # what usage.py reads, until tally() writes it down
        self.pools = Pools(self)
        self.admin = Admin(self, config["admin_key"])
        for name in ("replays", "art"):
            (self.data / name).mkdir(parents=True, exist_ok=True)

    # Switches are files, so that they survive a restart and the update script can pause matchmaking too.
    # PAUSE: no new matches. AUTO_APPROVE: new accounts need no administrator.

    def switch(self, name):
        return (self.data / name).exists()

    def set_switch(self, name, on):
        (self.data / name).write_text("") if on else (self.data / name).unlink(missing_ok=True)  # a pause of deploy/drain.sh becomes the administrator's

    def sort_decks(self):
        """Give the decks of the running seasons their types again, after the rules changed."""
        self.store.classify_again(self.kinds.of)
        (self.data / "kinds.sha256").write_text(self.kinds.fingerprint())

    # what the administrator's figures count, see usage.py

    def count(self, what, who="", n=1):
        self.counts[rating.day(time.time()), what, str(who)] += n

    def visit(self, request):
        """Somebody looks at the ladder. An open page asks again and again: who leaves it open overnight is here on both days."""
        address = request.headers.get("X-Real-IP")
        if address and person(request):
            self.count("visit", usage.visitor(self.config["pvp_key"], rating.day(time.time()), address))

    def fetched(self, request, what):
        """A file was fetched: not its head only, and one that comes in pieces is counted once."""
        if request.method == "GET" and request.headers.get("Range", "bytes=0-").startswith("bytes=0-"):
            self.count(what)

    async def tally(self):
        if self.counts:
            self.store.count(self.counts)
            self.counts.clear()

    # gateway

    async def gateway(self, method, path, body=None):
        async with self.http.request(method, self.config["pvp_url"] + path, json=body,
                                     headers={"X-PVP-Internal-Key": self.config["pvp_key"]}) as response:
            if response.status == 404:
                return None
            if response.status >= 300:
                raise (RoomRefused if response.status <= 500 else ClientError)(f"gateway answered {response.status}: {(await response.text())[:200]}")
            return await response.json()

    async def close_session(self, match):
        if match["session"]:
            try:
                await self.gateway("POST", f"/api/sessions/{match['session']}/close")
            except (ClientError, OSError, asyncio.TimeoutError):
                LOG.warning("could not close session %s", match["session"])

    # participants

    def account(self, request):
        kind, _, key = request.headers.get("Authorization", "").partition(" ")
        account = self.store.account(key.strip()) if kind == "Bearer" else None
        if not account:
            raise fail(web.HTTPUnauthorized, "key 无效", "the key is not valid", "キーが無効です")
        if account["status"] == "pending":
            raise fail(web.HTTPForbidden, "账号正在等待管理员审批，通过后才能参赛", "the account is waiting for the administrator's approval",
                       "アカウントは管理者の承認待ちです。承認後に参加できます")
        if account["status"] != "active":
            raise fail(web.HTTPForbidden, "账号没有通过审批或已停用", "the account was declined or disabled", "アカウントは承認されなかったか、停止されています")
        return account

    @staticmethod
    def keep_free(name):
        """The sparring partner's own name; with it taken, the partner could not go online. Nor a name that begins
        with it, however it is written: the types of the partner's decks are called so."""
        if "".join(filter(str.isalnum, unicodedata.normalize("NFKC", name).casefold())).startswith("windbot"):
            raise Refused("WindBot 是陪练的名字，请换一个", "WindBot is the name of the sparring partner, choose another", "WindBot は練習相手の名前です。別の名前にしてください")

    async def register(self, request):
        body = await request.json()
        self.keep_free(" ".join(str(body["name"]).split()))
        address = request.headers.get("X-Real-IP", "")  # kept only as a keyed hash, to point out repeated registrations
        origin = address and hmac.new(self.config["pvp_key"].encode(), address.encode(), hashlib.sha256).hexdigest()[:16]
        number, key = self.store.register(body["name"], body["contact"], origin)
        status = "active" if self.switch("AUTO_APPROVE") else "pending"
        if status == "active":
            self.store.set_account(number, status=status)
        LOG.info("a new account (%s): %s %s", status, number, " ".join(body["name"].split())[:24])
        return web.json_response({"id": number, "key": key, "status": status})

    async def enter(self, request):
        account = self.account(request)
        sdk.refuse_old(request)
        body = await request.json()
        name, version = (" ".join(str(body[part]).split()) for part in ("agent", "version"))
        if not 1 <= len(name) <= 19 or not name.isprintable() or not 1 <= len(version) <= 24 or not version.isprintable():
            raise Refused("agent 名称要 1 到 19 个字，版本号 1 到 24 个字", "an agent name has 1 to 19 characters, a version 1 to 24", "エージェント名は 1～19 文字、バージョンは 1～24 文字です")
        if not account["sparring"]:
            self.keep_free(name)
        season = self.store.season(str(body["ladder"]))
        if not season or season["status"] != "open":
            raise Refused("这个天梯现在没有进行中的赛季", "this ladder has no open season", "このラダーには開催中のシーズンがありません")
        environment = self.environments[season["environment"]]
        self.count_decks(body)
        registered, problems = [], []
        for item in body["decks"]:
            deck, found = self.read_deck(item, environment, name if account["sparring"] else None)
            problems += [tuple(f"{deck['name']}: {text}" for text in problem) for problem in found]
            registered.append(deck)
        if problems:
            raise self.illegal(problems)
        used = sdk.version(request)
        entry = self.store.enter(account["id"], season["id"], name, version, registered, used)
        return web.json_response({"entry": entry, "season": season["number"], "environment": environment.id, "update": sdk.NEWEST if sdk.older(used, sdk.NEWEST) else None,
                                  "limits": {"key": pairing.PER_KEY, "agent": pairing.PER_AGENT},
                                  "decks": [{"name": d["name"], "digest": d["digest"], "turn": d["turn"]} for d in registered]})

    @staticmethod
    def count_decks(body):
        if not isinstance(body["decks"], list) or not 1 <= len(body["decks"]) <= 20:
            raise Refused("请提交 1 到 20 副卡组", "send 1 to 20 decks", "デッキは 1～20 個送ってください")

    def read_deck(self, item, environment, partner=None):
        """A deck as it is registered, and what is wrong with it."""
        title = str(item["name"]).strip()[:24] or "deck"
        deck = decks.parse_ydk(str(item["ydk"]))
        found = decks.check(deck, environment, self.cards)
        kind = self.kinds.of(deck, title, partner) if not found else ("", {}, 0)
        chosen = item.get("icon")  # the participant's own picture for this deck; a deck without one is shown with its type's
        if not found and chosen and chosen not in deck["main"] + deck["extra"]:
            found = [("图标要用卡组里的卡", "the icon must be a card of the deck", "アイコンはデッキのカードから選んでください")]
        turn = decks.turn_of(str(item["ydk"]))
        if turn not in decks.TURNS:
            found = [*found, decks.TURN_ONLY]
        icon = chosen or (0 if found else decks.representative(deck, self.cards))  # its own card also for a deck without a type
        return {"digest": decks.digest(deck), "name": title, "icon": icon, "chosen": bool(chosen), "turn": turn,
                "cards": deck, "kind": kind}, found

    async def check_decks(self, request):
        """Whether decks may play, for anybody: no account is needed and nothing is kept."""
        body = await request.json()
        season = self.store.season(str(body["ladder"]))
        if not season:
            raise Refused("没有这个天梯", "no such ladder", "このラダーはありません")
        environment = self.environments[season["environment"]]
        self.count_decks(body)
        out = []
        for item in body["decks"]:
            deck, found = self.read_deck(item, environment)
            out.append({"name": deck["name"], "ok": not found, "kind": deck["kind"][1] or None, "turn": deck["turn"],
                        "problems": [dict(zip(("zh", "en", "ja"), problem)) for problem in found[:20]]})
        return web.json_response({"environment": environment.id, "list": environment.effective, "decks": out})

    @staticmethod
    def illegal(problems):
        return Refused(*("\n".join(texts) for texts in zip(*problems[:20])))

    def assignment(self, match, slot):
        side = "a" if match["slot_a"] == slot else "b"
        deck = self.store.one("SELECT digest, name, cards FROM decks WHERE id=?", match["deck_" + side])
        return {"id": match["id"], "host": self.config["public_host"], "port": self.config["tcp_port"],
                "code": json.loads(match["codes"])[side], "games": GAMES, "rated": bool(match["rated"]),
                "first": [first == side for first in match["firsts"]],  # game by game
                "goes_first": match["firsts"][0] == side,  # in game 1: an SDK before 1.8 knows only this, and takes game 2 for the other way round
                "played": len(self.store.all("SELECT 1 FROM games WHERE match=?", match["id"])),
                "deck": {"digest": deck["digest"], "name": deck["name"], **json.loads(deck["cards"])}}

    async def wait(self, request):
        """Hold the request until this slot has a match. A slot whose match is running gets it again."""
        account = self.account(request)
        body = await request.json()
        slot = f"{account['id']}:{str(body['slot'])[:64]}"
        entry = self.store.entry(int(body["entry"]))
        if not entry or entry["account"] != account["id"]:
            raise Refused("没有这个报名记录", "no such entry", "この参加登録はありません")
        self.count("online", entry["id"])
        self.leaving.discard(slot)  # it is here
        match = self.store.match_of_slot(slot)
        deadline = time.monotonic() + WAIT
        while match and match["id"] == body.get("done"):  # played, but the gateway has not reported it yet
            if time.monotonic() > deadline:
                return web.json_response({"match": None, "season": "open"})
            await asyncio.sleep(0.5)
            match = self.store.match_of_slot(slot)
        if match:
            return self.hand(match, slot)
        if body.get("back"):  # since SDK 1.7: it came back for a match that broke off, which is over, and wants no other
            return web.json_response({"match": None, "season": "open"})
        future = self.opening.get(slot)  # asked again while its room is being opened: the same match answers both
        if not future:
            sdk.refuse_old(request)  # it was let in before the update; a match it already has is still played
            status = self.store.entry(entry["id"])["season_status"]  # now, not when the request came
            if status != "open":
                return web.json_response({"match": None, "season": status})
            old = self.waiting.pop(slot, None)
            if old and not old[3].done():
                old[3].set_result(None)
            deck = self.store.next_deck(entry["id"], body.get("deck"))
            environment = self.environments[self.store.season(entry["ladder"])["environment"]]
            problems = decks.check(json.loads(deck["cards"]), environment, self.cards)  # again, right before the match
            if problems and not body.get("deck"):
                for alternative in self.store.all("SELECT * FROM decks WHERE entry=? ORDER BY used,id", entry["id"]):
                    if not decks.check(json.loads(alternative["cards"]), environment, self.cards):
                        deck, problems = alternative, []
                        break
            if problems:
                raise self.illegal([tuple(f"{deck['name']}: {text}" for text in problem) for problem in problems])
            if body.get("turn"):  # since SDK 1.8: the agent's pick_turn, over what the deck's file says
                if body["turn"] not in decks.TURNS:
                    raise Refused(*decks.TURN_ONLY)
                deck["turn"] = body["turn"]
            future = asyncio.get_running_loop().create_future()
            since = self.queued[slot][1] if slot in self.queue_now() else time.time()
            self.waiting[slot] = (entry, deck, slot, future)
            self.seen_waiting(slot, entry, since)
            wish = body.get("sparring")  # "auto", or nothing from an older SDK: participants, and the partner when there is none
            self.wishes = {name: value for name, value in self.wishes.items() if name in self.queued and name != slot}
            self.limited = {name: value for name, value in self.limited.items() if name in self.queued}
            if isinstance(wish, str) and wish in WISHES:
                self.wishes[slot] = wish
        self.asking[slot] = self.asking.get(slot, 0) + 1
        dropped = False
        try:
            match = await asyncio.wait_for(asyncio.shield(future), WAIT)
        except asyncio.TimeoutError:
            match = None
        except asyncio.CancelledError:  # the connection is gone: its program ended, or the line broke
            dropped = True
            raise
        finally:
            self.asking[slot] -= 1
            if not self.asking[slot]:
                del self.asking[slot]
            if slot in self.waiting and self.waiting[slot][3] is future:
                del self.waiting[slot]
                self.seen_waiting(slot, entry, self.queued[slot][1])
            if dropped and slot not in self.asking and self.untold(slot):
                self.leaving.add(slot)  # start() or watch() makes the match void, unless the slot asks again before
        match = match and self.store.match_of_slot(slot)  # void by now, if one of the two left before it was told
        if match:
            return self.hand(match, slot)
        return web.json_response({"match": None, "season": "open", "queue": self.queue(slot, entry)})

    def hand(self, match, slot):
        """The answer that gives a slot its match. From here on the match counts for it: who does not come loses."""
        self.told[slot] = match["id"]
        return web.json_response({"match": self.assignment(match, slot)})

    def untold(self, slot):
        """The match that was made for this slot and that it has not been told, or True while its room is being opened.
        What a slot was told is not kept over a restart, so an older match counts as told."""
        if slot in self.opening:
            return True
        match = self.store.match_of_slot(slot)
        return match if match and self.told.get(slot) != match["id"] and match["created"] >= self.born else None

    async def withdraw(self, slot, forget=False):
        """This slot gets no match now. A match that was made for it and that it was never told is void: nobody would
        come to play it, and the other would wait and then win without a game. forget: it also loses its place in the
        queue, which a slot whose line broke keeps for a while."""
        waiting = self.waiting.pop(slot, None)
        if waiting and not waiting[3].done():
            waiting[3].set_result(None)
        if forget:
            self.queued.pop(slot, None)
        match = self.untold(slot)
        if match is True:
            self.leaving.add(slot)  # start() looks at it once the room is there
        elif match:
            self.requeue(match["id"], slot)
            await self.void(match, "left")

    def requeue(self, match, but):
        """The match is void because the slot `but` left: the other slot of it has not waited for nothing."""
        for slot, place in self.places.pop(match, {}).items():
            if place and slot != but and slot not in self.leaving:
                self.queued[slot] = (*place[:2], time.time())

    async def leave(self, request):
        """The agent's program is ending. Its slots leave the queue at once, not only when they are missed."""
        account = self.account(request)
        slots = (await request.json())["slots"]
        if not isinstance(slots, list) or len(slots) > 64:
            raise Refused("请提交不超过 64 个席位", "send at most 64 slots", "スロットは 64 個までです")
        task = asyncio.ensure_future(self.depart([f"{account['id']}:{str(name)[:64]}" for name in slots]))
        self.departing.add(task)
        task.add_done_callback(self.departing.discard)
        await asyncio.shield(task)  # the program may be gone before the rooms are closed: all of its slots leave all the same
        return web.json_response({"left": len(slots)})

    async def depart(self, slots):
        for slot in slots:
            await self.withdraw(slot, forget=True)

    def seen_waiting(self, slot, entry, since):
        self.queued = self.queue_now() | {slot: (entry, since, time.time())}

    def queue_now(self):
        """Who waits: an agent asks again and again, with short gaps between its requests."""
        return {slot: value for slot, value in self.queued.items() if slot in self.waiting or time.time() - value[2] < AWAY}

    def queue(self, slot, entry):
        """What an agent that waits is told."""
        now, wish = self.queue_now(), self.wishes.get(slot)
        others = [(name, other) for name, (other, *_) in now.items() if name != slot and other["season"] == entry["season"]]
        playing = self.running(entry["season"])
        shuns = self.shuns(slot, entry, playing, time.time(), now) if slot in now else ()
        return {"waited": round(time.time() - now[slot][1]) if slot in now else 0,
                "others": sum(wish != "only" and self.wishes.get(name) != "only" and self.fits(entry, other) for name, other in others),
                "holding": pairing.FAIR if any(self.wishes.get(name) != "only" and other["id"] in shuns for name, other in others) else 0,
                "sparring": any(other["sparring"] for _, other in others) and wish != "never"
                and (wish == "only" or not self.patient(slot, entry, playing)),
                "busy": wish != "only" and self.busy(entry, playing), "playing": len(playing), "paused": self.switch("PAUSE"),
                "limit": self.limit(entry)}

    def limit(self, entry):
        """The limit that keeps this agent from a new match now, if one does: of its key or of the agent, and how many."""
        load, held = self.loads()
        if entry["sparring"] or self.left(entry, load, held) > 0:
            return None
        return {"of": "key", "most": pairing.PER_KEY} if held.get(entry["account"], 0) >= pairing.PER_KEY else {"of": "agent", "most": pairing.PER_AGENT}

    @staticmethod
    def fits(one, other):
        """Whether these two entries are participants that may meet."""
        return not other["sparring"] and other["id"] != one["id"] and (other["account"] != one["account"] or bool(other["internal"]))

    def running(self, season):
        """The two entries of each match that is being played, and the one of them that asked for the partner only."""
        return [(self.store.entry(match["a"]), self.store.entry(match["b"]), self.keen.get(match["id"]))
                for match in self.store.playing() if match["season"] == season]

    def busy(self, entry, playing):
        """Whether somebody this one may meet is playing a third. Who plays the partner because it asked for nobody else
        is not worth the wait: it will ask for the partner again."""
        return any(self.fits(entry, other) for a, b, keen in playing if entry["id"] not in (a["id"], b["id"])
                   for other in (a, b) if other["id"] != keen)

    def patient(self, slot, entry, playing):
        """Whether this slot, after a match with the sparring partner, waits longer for somebody who is playing or has just finished."""
        if slot not in self.sparred:
            return False
        if self.busy(entry, playing):
            self.sparred[slot] = time.time()
        return time.time() - self.sparred[slot] < pairing.BACK

    # matches

    def loads(self):
        """{entry: matches it is playing now} and {account: those of all its agents}, over both ladders."""
        load, held = {}, {}
        for match in self.store.playing():
            for side in "ab":
                load[match[side]] = load.get(match[side], 0) + 1
                account = self.store.entry(match[side])["account"]
                held[account] = held.get(account, 0) + 1
        return load, held

    @staticmethod
    def left(entry, load, held):
        """How many more matches this agent may begin now. The ladder's own partner is there for all who ask."""
        if entry["sparring"]:
            return pairing.PER_KEY
        return min(pairing.PER_KEY - held.get(entry["account"], 0), pairing.PER_AGENT - load.get(entry["id"], 0))

    def waited(self, slot, now):
        """Seconds since this slot began to wait for an opponent, or since it may play again."""
        return now - max(self.queued[slot][1], self.limited.get(slot, 0))

    def shuns(self, slot, entry, playing, now, queue, begin=False):
        """The entries this slot does not take yet, see pairing.shuns. Of the slots of an agent only the one that has
        waited longest holds out, so that an agent with several slots keeps one of them for whom it seldom meets and
        plays on with the others; and an agent does so once in pairing.COOL seconds, as one with a single slot plays
        nothing meanwhile. queue: queue_now(). begin: this wait may be the one in which it holds out; else only a
        wait in which it does so already counts, as for what a slot is told while it may not even play."""
        mine = [(self.waited(other, now), other) for other, (one, *_) in queue.items() if one["id"] == entry["id"]]
        if entry["sparring"] or self.wishes.get(slot) == "only" or not mine or max(mine)[1] != slot or max(mine)[0] >= pairing.FAIR:
            return frozenset()
        online = {one["id"]: one for other, (one, *_) in queue.items() if self.wishes.get(other) != "only"}
        online |= {one["id"]: one for a, b, keen in playing for one in (a, b) if one["id"] != keen}
        meeting = {one["id"] for a, b, _ in playing if entry["id"] in (a["id"], b["id"]) for one in (a, b)}
        around = {number for number, one in online.items() if one["season"] == entry["season"] and self.fits(entry, one)}
        shuns = pairing.shuns(self.store.lately(entry["id"], pairing.LATELY), around, max(mine)[0], meeting)
        began = max(self.queued[slot][1], self.limited.get(slot, 0))  # this wait of the slot
        if shuns and began != self.holds.get(entry["id"]):
            if not begin or began - self.holds.get(entry["id"], -pairing.COOL) < pairing.COOL:
                return frozenset()
            self.holds[entry["id"]] = began
        return shuns

    def held(self):
        return self.switch("PAUSE") or time.time() < self.held_until

    async def pair(self):
        """Start matches while there are rooms and willing agents. Each room goes to the ladder whose two play the fewest
        matches now, to participants before the sparring partner: neither ladder waits until the other runs out of agents."""
        if self.held() or not self.waiting or not await self.engine_ready():  # also for one alone: it may be waiting for others to finish
            return
        seasons = {}
        for ladder in {entry["ladder"] for entry, *_ in self.waiting.values()}:
            season = self.store.season(ladder)
            if season and season["status"] == "open":
                seasons[season["id"]] = (season, self.store.pair_games(season["id"]))
        while seasons and not self.held():  # opening a room takes time, so look again before each
            (load, held), now = self.loads(), time.time()
            for slot, (entry, *_) in self.waiting.items():
                if self.left(entry, load, held) <= 0:
                    self.limited[slot] = now  # its wait for an opponent begins when it may play again
            rooms = self.config["max_rooms"] - sum(load.values()) // 2
            if rooms <= 0:
                break
            candidates, playing = {number: [] for number in seasons}, {number: self.running(number) for number in seasons}
            queue = self.queue_now()
            for slot, (entry, deck, _, future) in self.waiting.items():
                left = self.left(entry, load, held)
                if entry["ladder"] in self.pools.busy:
                    continue
                if left > 0 and entry["season"] in seasons and not future.done() and self.resting.get(slot, 0) <= now:
                    games = self.store.one("SELECT games FROM entries WHERE id=?", entry["id"])["games"]
                    candidates[entry["season"]].append(pairing.Waiting(
                        slot, entry["id"], entry["account"], bool(entry["internal"]), self.store.strength(entry["id"], deck["kind"]), games,
                        load.get(entry["id"], 0), bool(entry["sparring"]), self.waited(slot, now),
                        pairing.SECOND if self.patient(slot, entry, playing[entry["season"]]) else pairing.PATIENCE,
                        self.wishes.get(slot, "auto"), held.get(entry["account"], 0), left,
                        self.shuns(slot, entry, playing[entry["season"]], now, queue, begin=True)))
            tight = sum(not one.sparring for found in candidates.values() for one in found) > 2 * rooms
            pairs = []
            for number, found in candidates.items():
                pair = pairing.choose(found, seasons[number][1], self.rng, tight)
                if pair:
                    two = [one for one in found if one.slot in pair]
                    pairs.append((any(one.sparring for one in two), max(one.held for one in two if not one.sparring),
                                  len(playing[number]), self.rng.random(), number, pair))
            if not pairs:
                break
            *_, number, pair = min(pairs)
            if not await self.start(seasons[number][0], *pair):
                del seasons[number]

    async def engine_up(self):
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.config["engine_port"]), 3)
            writer.close()
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    async def engine_ready(self):
        """After a restart the engine needs some seconds before it lets players in."""
        if time.time() - self.engine_seen > 10:
            if not await self.engine_up():
                LOG.warning("the engine does not answer; matchmaking waits")
                self.held_until = time.time() + 5
                return False
            self.engine_seen = time.time()
        return True

    async def start(self, season, *slots):
        slots = list(slots)
        self.rng.shuffle(slots)
        people = [self.waiting[slot] for slot in slots]
        chosen = [deck for _, deck, *_ in people]
        seeds = [[secrets.randbits(32) for _ in range(8)] for _ in range(GAMES)]
        rated = not any(entry["sparring"] for entry, *_ in people)
        turns = dict(zip("ab", (deck["turn"] for deck in chosen)))
        firsts = "".join(side if turns[side] == "first" else OTHER[side] for side in CHOOSERS)
        number = self.store.create_match(season["id"], people[0][0]["id"], people[1][0]["id"], chosen[0]["id"], chosen[1]["id"],
                                         slots[0], slots[1], seeds, self.engine, rated=rated, firsts=firsts)
        if number is None:  # the season was closed meanwhile
            return False
        self.places[number], waits = {}, [self.waited(slot, time.time()) for slot in slots]
        for slot, (entry, *_) in zip(slots, people):
            if self.wishes.get(slot) == "only":
                self.keen[number] = entry["id"]
        for slot in slots:
            self.opening[slot] = self.waiting.pop(slot)[3]
            self.places[number][slot] = self.queued.pop(slot, None)
        try:
            opened = await self.open_room(season, number, people, chosen, self.plan(self.store.match(number), 1))
            if opened and self.leaving.intersection(slots):  # one of them left meanwhile, and neither has been told
                self.requeue(number, None)
                await self.void(self.store.match(number), "left")
            elif opened:
                for slot, (entry, *_), (other, *_), seconds in zip(slots, people, reversed(people), waits):
                    self.sparred.pop(slot, None)
                    if other["sparring"]:
                        self.sparred[slot] = 0
                    if rated:
                        self.count("waits", entry["id"])
                        self.count("waited", entry["id"], round(seconds))
            return opened
        finally:
            self.leaving.difference_update(slots)
            for slot in slots:
                future = self.opening.pop(slot)
                if not future.done():
                    future.set_result(self.store.match_of_slot(slot))

    async def open_room(self, season, number, people, chosen, plan):
        names = [entry["name"] for entry, *_ in people]
        body = {"room_id": f"{season['ladder']}-{season['number']}", "match_id": str(number), "engine": "native-pvp",
                "players": {side: {"name": name} for side, name in zip("ab", seat_names(names))},
                "decks": {side: {"name": deck["name"], **json.loads(deck["cards"])} for side, deck in zip("ab", chosen)},
                "continuous_series": True, "format": "nc", **plan}
        try:
            answer = await self.gateway("POST", "/api/sessions", body)
            self.store.set_session(number, answer["session"]["id"], answer["native"]["player_codes"])
        except (ClientError, OSError, asyncio.TimeoutError, KeyError, TypeError) as problem:
            LOG.exception("could not open a room for match %s", number)
            self.store.void(number, "room")
            if isinstance(problem, RoomRefused):  # something about these two; the others go on
                self.resting = {slot: until for slot, until in self.resting.items() if until > time.time()}
                self.resting.update((slot, time.time() + REST) for *_, slot, _ in people)
            else:
                self.held_until = time.time() + 20
            return False
        LOG.info("match %s starts: %s vs %s", number, *names)
        return True

    @staticmethod
    def plan(match, number):
        """What the gateway is told about a game."""
        first = match["firsts"][number - 1]
        return {"game_number": number, "seat_plan": {first: 0, OTHER[first]: 1}, "required_first_player": first,
                "seed": json.loads(match["seeds"])[number - 1], "seed_mode": "independent"}

    async def duel_event(self, request):
        """The gateway reports a finished game; the answer says what comes next. Repeats are harmless."""
        raw = await request.read()
        expected = hmac.new(self.config["pvp_key"].encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(request.headers.get("X-PVP-Signature", ""), expected):
            raise web.HTTPUnauthorized()
        event = json.loads(raw)
        over = {"ok": True, "event_id": event.get("event_id"), "next_game": None, "series_finished": True}
        match = self.store.match(int(event["match_id"]))
        if not match or match["session"] not in (None, event["session_id"]) or match["status"] == "void":
            return web.json_response(over)
        number = event["game_number"]
        replay = self.read_replay(match, event)
        if replay is False:
            LOG.error("match %s game %s: the replay does not hold the registered decks", match["id"], number)
            if not self.store.void(match["id"], "deck"):  # the replay came after the match was over: take the games back
                try:
                    self.store.annul(match["id"], "deck")
                except Refused as problem:  # its season is closed
                    LOG.error("match %s stays as it is: %s", match["id"], problem)
            return web.json_response(over)
        reason = REASONS.get(event["reason"], "effect" if event["reason"] >= 16 else "other")
        if self.store.record_game(match["id"], number, match["firsts"][number - 1], event["winner"], reason, event.get("turns")):
            LOG.info("match %s game %s: %s wins (%s)", match["id"], number, event["winner"], reason)
        if replay:
            self.keep_replay(match["id"], number, replay)
        if number < GAMES and self.store.match(match["id"])["status"] == "playing":
            return web.json_response({**over, "next_game": self.plan(match, number + 1), "series_finished": False})
        return web.json_response(over)

    def read_replay(self, match, event):
        """The replay's bytes; None if there is none yet; False if it holds other decks."""
        info = event.get("replay")
        if not isinstance(info, dict) or not info.get("path"):
            return None
        path = Path(info["path"]).resolve()
        if not path.is_relative_to(Path(self.config["pvp_replays"]).resolve()):
            LOG.error("replay path outside the gateway's directory: %s", path)
            return None
        try:
            payload = path.read_bytes()
            recorded = replays.decks(payload)
        except (OSError, ValueError) as problem:
            LOG.error("match %s game %s: unreadable replay (%s)", match["id"], event["game_number"], problem)
            return None
        if hashlib.sha256(payload).hexdigest() != info.get("sha256"):
            LOG.error("match %s: replay checksum differs", match["id"])
            return None
        first = match["firsts"][event["game_number"] - 1]
        for side, (main, extra) in zip((first, OTHER[first]), recorded):
            registered = json.loads(self.store.one("SELECT cards FROM decks WHERE id=?", match["deck_" + side])["cards"])
            if sorted(main) != sorted(registered["main"]) or sorted(extra) != sorted(registered["extra"]):
                return False
        return payload

    def replay_path(self, match, number):
        return self.data / "replays" / replays.folder(match) / f"{match}-{number}.yrp"

    def keep_replay(self, match, number, payload):
        path, digest = self.replay_path(match, number), hashlib.sha256(payload).hexdigest()
        if match // replays.FOLDER in self.store.archived() and self.store.one(
                "SELECT 1 FROM games WHERE match=? AND number=? AND replay_sha256=?", match, number, digest):
            return  # sent once more after its folder went to the backup: it is there, and is not kept here again
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            temporary = path.with_suffix(".part")
            with open(temporary, "wb") as out:
                out.write(payload)
                out.flush()
                os.fsync(out.fileno())
            temporary.rename(path)
        elif path.read_bytes() != payload:
            LOG.error("match %s game %s: another replay is already kept", match, number)
            return
        self.store.set_replay(match, number, digest, len(payload))

    async def forfeit(self, match, loser):
        for number, first in enumerate(match["firsts"], 1):
            self.store.record_game(match["id"], number, first, OTHER[loser], "disconnect")
        LOG.info("match %s: %s forfeits", match["id"], loser)
        await self.close_session(match)

    async def void(self, match, reason):
        LOG.warning("match %s is void: %s", match["id"], reason)
        self.store.void(match["id"], reason)
        await self.close_session(match)

    async def watch(self):
        """Faults void a match, and so do two no-shows; an agent that alone fails to come, to hand in its deck or to
        come back loses. While this service was down nobody could come back, so no time counts from before its start."""
        for slot in [slot for slot in self.leaving if slot not in self.opening]:  # dropped just when its room was there
            if slot in self.leaving and slot not in self.opening:  # still: it may have asked again while another was withdrawn
                self.leaving.discard(slot)
                await self.withdraw(slot)
        now, playing = time.time(), self.store.playing()
        running = {match["id"] for match in playing}
        self.told = {slot: number for slot, number in self.told.items() if number in running}
        self.places = {number: places for number, places in self.places.items() if number in running}
        self.keen = {number: entry for number, entry in self.keen.items() if number in running}
        for match in playing:
            age = now - max(match["created"], self.born)
            if not match["session"]:
                if age > 60:
                    self.store.void(match["id"], "room")
                continue
            session = await self.gateway("GET", f"/api/sessions/{match['session']}")
            if session is None or session["status"] in ("error", "closed"):
                await self.void(match, "fault")
                continue
            connections = session["connections"]
            started = session.get("game_started") or session.get("results") or session["status"] == "dueling"
            if not started:
                if age > ARRIVE:
                    here = [side for side in "ab" if connections[side]["connected"]]
                    if len(here) == 2:
                        if age <= ARRIVE + SETTLE:
                            continue
                        # an agent that is in the room and hands in no deck is not there to play
                        handed_in = session.get("deck_replacements") or {}
                        here = [side for side in here if handed_in.get(side, {}).get("replacement_count") != 0] or here
                    if len(here) == 1:
                        await self.forfeit(match, OTHER[here[0]])
                    else:
                        await self.void(match, "absent" if not here else "fault")
                continue
            gone = [side for side in "ab" if not connections[side]["connected"]
                    and now - max(connections[side].get("disconnected_at") or now, self.born) > GRACE]
            if len(gone) == 2:
                await self.void(match, "fault")
            elif gone and connections[OTHER[gone[0]]]["connected"]:
                await self.forfeit(match, gone[0])
            elif now - match["created"] > LONGEST and age > GRACE:  # a result from before a restart comes in first
                await self.void(match, "too long")

    async def accounts(self):
        dropped = self.store.drop_stale_requests()
        if dropped:
            LOG.info("%d registrations expired without approval", dropped)
        await self.announce()

    async def announce(self):
        """Tell the administrator about new requests, each once."""
        robot, rows = notify.address(self.data), self.store.all("SELECT id, name FROM accounts WHERE status='pending' AND NOT told ORDER BY created")
        if not robot or not rows or time.time() < self.quiet_until:
            return
        names = "、".join(notify.plain(row["name"]) for row in rows[:10]) + (f" 等 {len(rows)} 个" if len(rows) > 10 else "")
        port = ":8443" if self.config.get("test") else ""
        try:
            await asyncio.to_thread(notify.send, robot, f"新注册待审批：{names}。1 天内没有处理会自动清除。https://{self.config['public_host']}{port}/admin")
        except Refused as problem:
            self.quiet_until = time.time() + 600
            LOG.warning("registrations: %s", problem)
            return
        for row in rows:
            self.store.set_account(row["id"], told=1)

    async def seasons(self):
        for ladder in {environment.ladder for environment in self.environments.values()}:
            season = self.store.season(ladder)
            if not season or season["status"] == "closed":
                continue
            if season["status"] == "open" and season["ends"] and time.time() >= season["ends"]:
                self.store.close_season(ladder)
                continue
            if season["status"] == "closing":
                self.store.settle_season(season["id"])
                continue
            today = rating.day(time.time())
            if self.day.get(season["id"]) != today:
                self.store.refit(season["id"])
                self.day[season["id"]] = today

    async def loop(self, step, seconds):
        while True:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.exception("%s failed", step.__name__)
            await asyncio.sleep(seconds)

    # public pages

    def agent_view(self, row):
        return {"id": row["id"], "name": row["name"], "version": row["version"], "player": row["player"], "sparring": row["sparring"], "elo": round(row["elo"], 1),
                "error": round(Z95 * row["error"], 1), "games": row["games"]}

    def match_views(self, rows):
        """Finished matches as the pages show them. Only what these matches need is read."""
        people = self.people({row[side] for row in rows for side in "ab"})
        icons = self.icons({row["deck_" + side] for row in rows for side in "ab"})
        elo = lambda row, key: round(row[key], 1) if row["rated"] else None  # no rating moved, whatever an older version noted
        gone = self.store.archived()  # folders of replays that only the backup has now
        side = lambda row, which: {"agent": people[row[which]], "deck": icons[row["deck_" + which]],
                                   "before": elo(row, "before_" + which), "after": elo(row, "after_" + which)}
        return [{"id": row["id"], "time": row["finished"], "rated": bool(row["rated"]), "a": side(row, "a"), "b": side(row, "b"), "games": [
            {"number": g["number"], "first": g["first"], "winner": g["winner"], "reason": g["reason"], "turns": g["turns"],
             "replay": bool(g["replay_sha256"]) and row["id"] // replays.FOLDER not in gone,
             "archived": bool(g["replay_sha256"]) and row["id"] // replays.FOLDER in gone} for g in row["games"]]} for row in rows]

    def entries(self, where, *values):
        return self.store.all("SELECT e.id, e.elo, e.error, e.games, e.off, g.name, g.version, c.name AS player, c.sparring FROM entries e "
                              f"JOIN agents g ON g.id=e.agent JOIN accounts c ON c.id=g.account WHERE {where}", *values)

    def online(self):
        """The entries that wait or play now, on both ladders."""
        return {entry["id"] for entry, *_ in self.waiting.values()} | {match[side] for match in self.store.playing() for side in "ab"}

    def listed(self, season, begun, rest, *values):
        """The entries on the board: who has a rated game, and who is in begun, that is waits, plays or has played the
        sparring partner; the others have not played yet. Whom the administrator took off the board is not listed."""
        return self.entries("e.season=? AND e.off IS NULL AND (e.games OR e.id IN (SELECT value FROM json_each(?))) " + rest,
                            season["id"], json.dumps(list(begun)), *values)

    def people(self, ids):
        return {row["id"]: {key: row[key] for key in ("id", "name", "version", "player", "sparring")}
                for row in self.entries("e.id IN (SELECT value FROM json_each(?))", json.dumps(list(ids)))}

    def icons(self, ids):
        return {row["id"]: {"kind": row["kind"], "name": json.loads(row["name"]), "title": row["title"], "icon": row["icon"]}
                for row in self.store.all("SELECT d.id, d.name AS title, d.kind, k.name, "
                                          "CASE WHEN d.chosen OR k.key='other' THEN d.icon ELSE k.icon END AS icon FROM decks d JOIN kinds k ON k.id=d.kind "
                                          "WHERE d.id IN (SELECT value FROM json_each(?))", json.dumps(list(ids)))}

    def deck_types(self, season):
        """The deck types played in a season, with their ratings."""
        return {row["id"]: {"kind": row["id"], "name": json.loads(row["name"]), "icon": row["icon"], "elo": round(row["elo"], 1),
                            "error": round(Z95 * row["error"], 1)} for row in self.store.all(
            "SELECT k.*, r.elo, r.error FROM kind_ratings r JOIN kinds k ON k.id=r.kind WHERE r.season=? ORDER BY r.elo DESC", season)}

    def season_or_404(self, request):
        season = self.store.season(request.match_info["ladder"])
        if not season:
            raise fail(web.HTTPNotFound, "没有这个天梯", "no such ladder", "このラダーはありません")
        return season

    async def ladders(self, request):
        self.visit(request)
        if person(request):  # the page asks this once, when it is opened
            self.count("open")
        out = []
        for ladder in sorted({e.ladder for e in self.environments.values()}):
            season = self.store.season(ladder)
            if season:
                environment = self.environments[season["environment"]]
                out.append({"id": ladder, "list": environment.effective,
                            "season": season["number"], "status": season["status"]})
        return web.json_response({"ladders": out, "sdk": sdk.NEWEST, "player": PLAYER, "approval": not self.switch("AUTO_APPROVE"), "test": self.config.get("test", False), "host": self.config["public_host"], "port": self.config["tcp_port"]})

    async def table(self, request):
        return self.ranking(request, self.build_table)

    async def deck_table(self, request):
        return self.ranking(request, self.build_deck_table)

    def ranking(self, request, build):
        season = self.season_or_404(request)
        self.visit(request)
        key = season["id"], build.__name__
        when, body = self.tables.get(key, (0, None))
        if time.monotonic() - when > FRESH or body is None:
            body = json.dumps(build(season))
            self.tables[key] = time.monotonic(), body
        return web.json_response(text=body)

    def build_table(self, season):
        environment = self.environments[season["environment"]]
        kinds = self.deck_types(season["id"])
        results = {}  # entry: {deck type: results}
        for (entry, kind), result in self.store.results(season["id"]).items():
            results.setdefault(entry, {})[kind] = result
        total, latest = self.store.matches(season["id"], limit=1)
        playing = sum(match["season"] == season["id"] for match in self.store.playing())
        agents, online, unrated = [], self.online(), self.store.unrated(season["id"])
        # those with a rank first: who is still being placed has an Elo of a few games, which may be the highest. Who has no
        # rated game has no Elo to stand by. Who stops playing stays, and the decay takes its lead from it in the end
        for row in self.listed(season, online | unrated.keys(), "ORDER BY e.games=0, e.games<?, e.elo DESC, e.id", PLACED):
            played = results.get(row["id"], {})
            count = lambda deck: played[deck["kind"]]["first"][2] + played[deck["kind"]]["second"][2] if deck["kind"] in played else 0
            used = sorted(self.store.all("SELECT MAX(id) AS id, kind FROM decks WHERE entry=? GROUP BY kind", row["id"]),
                          key=lambda deck: (-count(deck), -deck["id"]))[:5]
            agents.append({**self.agent_view(row), **added(played.values()),
                           "placed": row["games"] >= PLACED, "online": row["id"] in online, "unrated": unrated.get(row["id"], 0),
                           "form": self.store.form(row["id"]), "decks": [deck["id"] for deck in used]})
        # whose matches the match list has, for its filter: also those that are not on the board now
        met = [{key: row[key] for key in ("id", "name", "version")} for row in
               self.entries("e.season=? ORDER BY e.games=0, e.games<?, e.elo DESC", season["id"], PLACED) if row["games"] or row["id"] in unrated]
        icons = self.icons({number for agent in agents for number in agent["decks"]})
        for agent in agents:
            agent["decks"] = [icons[number] for number in agent["decks"]]
        return {
            "list": environment.effective, "season": season["number"], "status": season["status"],
            "ends": season["ends"], "engine": self.engine, "matches": total, "playing": playing, "first_edge": round(season["first_edge"], 1),
            "decay": season["decay"], "agents": agents, "limits": {"key": pairing.PER_KEY, "agent": pairing.PER_AGENT},
            "latest": self.match_views(latest)[0] if latest else None, "met": met,
            "decks": [[kind["kind"], kind["name"]] for kind in kinds.values()]}

    def build_deck_table(self, season):
        """The second ranking: agents with a deck type. Also the types themselves, by strength."""
        kinds = self.deck_types(season["id"])
        for kind in kinds.values():
            kind |= {"first": [0, 0, 0], "second": [0, 0, 0], "agents": 0}
        ratings = self.store.all("SELECT r.*, e.off FROM entry_ratings r JOIN entries e ON e.id=r.entry WHERE e.season=? ORDER BY r.elo DESC", season["id"])
        people, results, ranks = self.people({row["entry"] for row in ratings}), self.store.results(season["id"]), []
        for row in ratings:
            kind, result = kinds[row["kind"]], results[row["entry"], row["kind"]]
            for side in ("first", "second"):
                kind[side] = [total + more for total, more in zip(kind[side], result[side])]
            if row["off"]:  # its games stay in what is known of the deck type
                continue
            kind["agents"] += 1
            ranks.append({"agent": people[row["entry"]], "kind": row["kind"], "elo": round(row["elo"], 1), "error": round(Z95 * row["error"], 1),
                          **result, "placed": result["first"][2] + result["second"][2] >= PLACED_DECK})
        for kind in kinds.values():  # as with agents: a type of a few games has a rating that says little, and comes after the others
            kind["placed"] = kind["first"][2] + kind["second"][2] >= PLACED_DECK
        return {"decks": sorted(kinds.values(), key=lambda kind: not kind["placed"]), "ranks": ranks}

    async def match_list(self, request):
        season = self.season_or_404(request)
        self.visit(request)
        number = lambda key: whole(request.query.get(key, ""))
        total, rows = self.store.matches(season["id"], number("agent"), number("deck"), number("before"),
                                         min(number("limit") or 20, 100))
        return web.json_response({"total": total, "matches": self.match_views(rows)})

    async def one_match(self, request):  # of any season: a link to a replay outlives its season
        row = self.store.finished(int(request.match_info["match"]))
        if not row:
            return error(404, "没有这一场比赛，或者它已作废", "there is no such match, or it is void", "このマッチはないか、無効になりました")
        return web.json_response(self.match_views([row])[0])

    async def agent(self, request):
        season = self.season_or_404(request)
        number = int(request.match_info["entry"])
        row = next(iter(self.entries("e.season=? AND e.id=?", season["id"], number)), None)
        if not row:
            return error(404, "没有这个 agent", "no such agent", "このエージェントはありません")
        self.visit(request)
        own, opponents = self.store.breakdown(season["id"], number)
        people = self.people(opponents)
        ranks = {one["id"]: place for place, one in enumerate(self.store.all(
            "SELECT id FROM entries WHERE season=? AND games>=? AND off IS NULL ORDER BY elo DESC, id", season["id"], PLACED), 1)}  # as on the board
        unrated = self.store.unrated(season["id"])
        versions = self.listed(season, self.online() | unrated.keys(), "AND g.name=? ORDER BY e.id DESC", row["name"])
        results = self.store.results(season["id"], [one["id"] for one in versions])
        _, recent = self.store.matches(season["id"], number, limit=10)
        history = self.store.history(number)
        step = max(1, len(history) // 400)
        points = [[GAMES * (i + 1), round(h["elo"], 1), round(Z95 * h["error"], 1)] for i, h in enumerate(history)
                  if i % step == 0 or i == len(history) - 1]
        kinds = self.deck_types(season["id"])
        strengths = {row["kind"]: {"elo": round(row["elo"], 1), "error": round(Z95 * row["error"], 1)}
                     for row in self.store.all("SELECT * FROM entry_ratings WHERE entry=?", number)}
        played = lambda item: -(item[1]["first"][2] + item[1]["second"][2])
        return web.json_response({
            **self.agent_view(row), "rank": ranks.get(number), "off": bool(row["off"]), "history": points,
            "unrated": unrated.get(number, 0),
            "versions": [{**self.agent_view(one), "rank": ranks.get(one["id"]), **added(result for (entry, _), result in results.items() if entry == one["id"])}
                         for one in versions],  # of the same name, the latest first
            "decks": [{"deck": kinds[k], **strengths[k], **v} for k, v in sorted(own.items(), key=played)],
            "opponents": [{"agent": people[k], **v} for k, v in sorted(opponents.items(), key=played)],
            "recent": self.match_views(recent)})

    async def replay(self, request):
        match, number = int(request.match_info["match"]), int(request.match_info["number"])
        game = self.store.one("SELECT g.replay_sha256 FROM games g JOIN matches m ON m.id=g.match "
                              "WHERE g.match=? AND g.number=? AND m.status='done'", match, number)
        path = self.replay_path(match, number)
        if game and game["replay_sha256"] and match // replays.FOLDER in self.store.archived():
            return error(404, "这一局的录像已经归档，不在服务器上了", "the replay of this game has been archived and is no longer on the server",
                         "このデュエルのリプレイは保管庫に移され、サーバーにはありません")
        if not game or not game["replay_sha256"] or not path.is_file():
            return error(404, "这一局没有录像", "this game has no replay", "このデュエルのリプレイはありません")
        self.fetched(request, "play" if request.headers.get("Origin") == PLAYER else "download" if person(request) else "fetch")
        return web.FileResponse(path, headers={
            "Content-Type": "application/octet-stream", "X-SHA256": game["replay_sha256"], "Access-Control-Allow-Origin": PLAYER,
            "Content-Disposition": f'attachment; filename="{match}-{number}.yrp"'})

    async def replay_archive(self, request):
        """The replays of all the matches with an agent and a deck type, the latest first, packed while they are sent.
        With them README.txt and, at the end, labels.jsonl, a line for each replay: who played, with which decks, who
        won and how, and the ratings. A file of a zip is written in one piece, so the lines wait on the disk for it."""
        season = self.season_or_404(request)
        agent, kind = (whole(request.query.get(key, "")) for key in ("agent", "deck"))
        self.fetched(request, "archive")
        response = web.StreamResponse(headers={
            "Content-Type": "application/zip", "X-Accel-Buffering": "no",  # else nginx would first store it
            "Content-Disposition": f'attachment; filename="{season["ladder"]}-season{season["number"]}-replays.zip"'})
        await response.prepare(request)
        out = Outgoing()
        packed, before = zipfile.ZipFile(out, "w", zipfile.ZIP_STORED), None
        packed.writestr(zipfile.ZipInfo("README.txt", time.localtime()[:6]), archive.ABOUT)

        def add(paths, labels):
            for path in paths:
                if path.is_file():
                    packed.write(path, path.name)
                    lines.write(labels[path.name])

        def finish():
            listed = zipfile.ZipInfo("labels.jsonl", time.localtime()[:6])
            listed.compress_type, listed.file_size = zipfile.ZIP_DEFLATED, lines.tell()
            lines.seek(0)
            with packed.open(listed, "w") as file:
                shutil.copyfileobj(lines, file)
            packed.close()

        with tempfile.TemporaryFile(dir=self.data) as lines:  # /tmp may be memory
            try:
                while True:
                    async with self.packing:
                        rows = self.store.matches(season["id"], agent, kind, before, BATCH)[1]
                        if not rows:
                            break
                        before = rows[-1]["id"]
                        labels = {line["file"]: archive.dumps([line]) for line in archive.labels(self.store, [row["id"] for row in rows])}
                        await asyncio.to_thread(add, [self.replay_path(row["id"], g["number"]) for row in rows for g in row["games"] if g["replay_sha256"]], labels)
                    await response.write(out.take())
                await asyncio.to_thread(finish)
                await response.write(out.take())
                await response.write_eof()
            except ConnectionResetError:
                LOG.info("a download of replays was given up")
        return response

    async def art(self, request):
        """A deck's icon: one download per card, then served from this machine."""
        code = int(request.match_info["code"])
        if not code or not self.store.one("SELECT icon FROM decks WHERE icon=? UNION SELECT icon FROM kinds WHERE icon=?", code, code):
            return error(404, "没有这张卡图", "no such picture", "この画像はありません")
        path = await self.picture(code)
        if not path:
            return error(404, "没有这张卡图", "no such picture", "この画像はありません")
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})

    async def picture(self, code):
        path = self.data / "art" / f"{code}.jpg"
        async with self.art_locks.setdefault(code, asyncio.Lock()):
            if path.is_file():
                return path
            for candidate in dict.fromkeys((code, self.cards[code].own if code in self.cards else code)):
                try:
                    async with self.http.get(ART.format(candidate)) as response:
                        payload = await response.read() if response.status == 200 else b""
                except (ClientError, OSError, asyncio.TimeoutError):
                    payload = b""
                try:
                    with Image.open(io.BytesIO(payload), formats=["JPEG"]) as picture:
                        picture.thumbnail((264, 264))
                        picture.convert("RGB").save(path, "JPEG", quality=82)
                    return path
                except (OSError, Image.DecompressionBombError):
                    path.unlink(missing_ok=True)
        return None

    async def pictures(self):
        """Fetch new icons before anybody looks at them; try each once, later attempts come with the page."""
        for row in self.store.all("SELECT d.icon FROM decks d JOIN kinds k ON k.id=d.kind WHERE d.chosen OR k.key='other' UNION SELECT icon FROM kinds"):
            if row["icon"] not in self.art_tried:
                self.art_tried.add(row["icon"])
                await self.picture(row["icon"])

    async def page(self, _request):
        return web.FileResponse(Path(self.config["web"]) / "index.html", headers={"Cache-Control": "no-cache"})

    async def files(self, request):
        if request.match_info["name"] == "cards.cdb.gz":
            if request.headers.get("If-None-Match") == self.card_tag:
                return web.Response(status=304, headers={"ETag": self.card_tag})
            return web.Response(body=self.card_file, content_type="application/gzip", headers={"ETag": self.card_tag})
        path = self.config["sdk"] if request.match_info["name"] == "sdk.zip" else None
        if not path or not Path(path).is_file():
            return error(404, "没有这个文件", "no such file", "このファイルはありません")
        self.fetched(request, "sdk")
        return web.FileResponse(path, headers={"Content-Disposition": f'attachment; filename="{request.match_info["name"]}"'})

    async def background(self, app):
        self.http = ClientSession(timeout=ClientTimeout(total=30))
        tasks = [asyncio.create_task(self.loop(step, seconds)) for step, seconds in
                 ((self.pair, 1), (self.watch, 5), (self.seasons, 10), (self.pictures, 10), (self.accounts, 60), (self.tally, 60))]
        yield
        tasks.extend(self.pools.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.http.close()
        await self.tally()

    def app(self):
        app = web.Application(client_max_size=256 * 1024, middlewares=[refusals])
        app.cleanup_ctx.append(self.background)
        app.add_routes([
            web.get("/", self.page),
            web.get("/files/{name}", self.files),
            web.get("/static/duelframe/{mode}/v1/{file}", self.pools.file),
            web.static("/static", Path(self.config["web"]) / "static"),
            web.post("/api/register", self.register),
            web.post("/api/check", self.check_decks),
            web.post("/api/enter", self.enter),
            web.post("/api/wait", self.wait),
            web.post("/api/leave", self.leave),
            web.post("/api/internal/duel-events", self.duel_event),
            web.get("/api/ladders", self.ladders),
            web.get("/api/ladders/{ladder}", self.table),
            web.get("/api/ladders/{ladder}/matches", self.match_list),
            web.get("/api/ladders/{ladder}/decks", self.deck_table),
            web.get("/api/ladders/{ladder}/replays.zip", self.replay_archive),
            web.get(r"/api/ladders/{ladder}/agents/{entry:\d{1,18}}", self.agent),
            web.get(r"/api/matches/{match:\d{1,18}}", self.one_match),
            web.get(r"/api/replays/{match:\d{1,18}}-{number:\d}.yrp", self.replay),
            web.get(r"/art/{code:\d{1,18}}.jpg", self.art),
            *self.admin.routes(),
        ])
        return app
