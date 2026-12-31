"""HTTP side of the ladder: account key, entering a season, waiting for matches."""

import gzip
import hashlib
import http.client
import json
from pathlib import Path
import ssl
import time
import urllib.error
import urllib.request

from . import __version__
from .observation import SeatHistory
from .text import LANGUAGE, say


class LobbyError(RuntimeError):
    """The server refused the request; trying again will not help."""


class Lobby:
    def __init__(self, url, key=None, ca_file=None):
        self.url, self.key = url.rstrip("/"), key
        self.context = ssl.create_default_context(cafile=ca_file) if self.url.startswith("https:") else None

    def _open(self, path, body=None, timeout=60):
        headers = {"User-Agent": "ladder-sdk", "X-Ladder-SDK": __version__}
        if path == "/api/wait":
            # A compatible room can reproduce the joining client's
            # stream in diagnostics even when its own SDK is different.
            headers["X-Ladder-Observation"] = str(SeatHistory.projection)
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        request = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(), headers)
        return urllib.request.urlopen(request, timeout=timeout, context=self.context)

    def call(self, path, body=None, timeout=60):
        try:
            with self._open(path, body, timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as problem:
            text = problem.read().decode("utf-8", "replace")
            if problem.code >= 500 or problem.code == 429:
                raise ConnectionError(say(f"服务器暂时不可用（{problem.code}）", f"the server is unavailable ({problem.code})", f"サーバーを利用できません（{problem.code}）")) from None
            try:
                text = json.loads(text)["error"][LANGUAGE]
            except (ValueError, KeyError, TypeError):
                pass
            raise LobbyError(text or f"HTTP {problem.code}") from None

    def patiently(self, *args, log=print, **kwargs):
        """The same call, repeated through network trouble."""
        return self._again(lambda: self.call(*args, **kwargs), log)

    @staticmethod
    def _again(step, log=print):
        delay = 1
        while True:
            try:
                return step()
            except (OSError, ValueError, EOFError, http.client.HTTPException) as problem:  # URLError and timeouts are OSErrors
                log(say(f"连接天梯失败：{problem}，{delay} 秒后重试", f"cannot reach the ladder: {problem}; trying again in {delay} s", 
                        f"ラダーに接続できません：{problem}。{delay} 秒後に再試行します"))
                time.sleep(delay)
                delay = min(60, delay * 2)

    def register(self, name, contact):
        return self.call("/api/register", {"name": name, "contact": contact})

    def check(self, ladder, decks):
        """Whether the decks may play. Needs no key."""
        return self.patiently("/api/check", {"ladder": ladder, "decks": decks})

    def enter(self, ladder, agent, version, decks):
        return self.patiently("/api/enter", {"ladder": ladder, "agent": agent, "version": version, "decks": decks})

    def wait(self, entry, slot, deck, done=None, sparring="auto", back=None, turn=None):
        """done: the match just played here; the server may learn of its end a little later than the agents do.
        sparring: "auto" to meet participants, and the ladder's sparring partner when there is none; "never" for
        participants only; "only" for the partner only.
        back: the match that broke off here, to get it again if it still runs and no other one.
        turn: "first" or "second", for the game in which this side decides who goes first; None for what the deck was entered with."""
        return self.patiently("/api/wait", {"entry": entry, "slot": slot, "deck": deck, "done": done, "sparring": sparring,
                                            **({"back": back} if back else {}), **({"turn": turn} if turn else {})})

    def leave(self, slots):
        """The program is ending: the ladder takes these slots out of its queue at once. A slot that only stops asking
        may still be given a match for some seconds, which nobody would come to play."""
        return self.call("/api/leave", {"slots": slots}, timeout=3)

    def card_database(self, directory):
        """The server's card database, downloaded again only when it changed."""
        return self._again(lambda: self._card_database(directory))

    def _card_database(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path, tag = directory / "cards.cdb", directory / "cards.cdb.etag"
        request = urllib.request.Request(self.url + "/files/cards.cdb.gz", headers={"User-Agent": "ladder-sdk"})
        if path.is_file() and tag.is_file():
            request.add_header("If-None-Match", tag.read_text())
        try:
            with urllib.request.urlopen(request, timeout=300, context=self.context) as response:
                payload, etag = gzip.decompress(response.read()), response.headers.get("ETag", "")
        except urllib.error.HTTPError as problem:
            if problem.code == 304:
                return path
            if problem.code < 500 and problem.code != 429:
                raise LobbyError(f"HTTP {problem.code}") from None
            raise
        if payload[:15] != b"SQLite format 3":
            raise ConnectionError(say("卡片数据库下载不完整", "the card database download is incomplete", "カードデータのダウンロードが不完全です"))
        temporary = path.with_name(f"cards.{hashlib.sha256(payload).hexdigest()[:12]}.part")
        temporary.write_bytes(payload)
        temporary.replace(path)
        tag.write_text(etag)
        return path
