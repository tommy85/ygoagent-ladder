"""SQLite storage. Every change that affects a rating happens in one transaction."""

import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time

from . import rating
from .decks import Refused

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL COLLATE NOCASE,
  key_hash TEXT UNIQUE NOT NULL, key_seed TEXT NOT NULL DEFAULT '', contact TEXT UNIQUE NOT NULL, origin TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'active', 'disabled')),
  internal INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS seasons(id INTEGER PRIMARY KEY, ladder TEXT NOT NULL, number INTEGER NOT NULL,
  environment TEXT NOT NULL, environment_sha256 TEXT NOT NULL, decay REAL NOT NULL, first_edge REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK(status IN ('open', 'closing', 'closed')), started REAL NOT NULL, ends REAL, closed REAL,
  UNIQUE(ladder, number));
CREATE UNIQUE INDEX IF NOT EXISTS one_running_season ON seasons(ladder) WHERE status != 'closed';
CREATE TABLE IF NOT EXISTS agents(id INTEGER PRIMARY KEY, account INTEGER NOT NULL REFERENCES accounts(id),
  name TEXT NOT NULL COLLATE NOCASE, version TEXT NOT NULL, created REAL NOT NULL, UNIQUE(name, version));
CREATE TABLE IF NOT EXISTS entries(id INTEGER PRIMARY KEY, season INTEGER NOT NULL REFERENCES seasons(id),
  agent INTEGER NOT NULL REFERENCES agents(id), elo REAL NOT NULL, error REAL NOT NULL, games INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL, off REAL, UNIQUE(season, agent));
CREATE TABLE IF NOT EXISTS kinds(id INTEGER PRIMARY KEY, ladder TEXT NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL,
  icon INTEGER NOT NULL, UNIQUE(ladder, key));
CREATE TABLE IF NOT EXISTS kind_ratings(season INTEGER NOT NULL REFERENCES seasons(id), kind INTEGER NOT NULL REFERENCES kinds(id),
  elo REAL NOT NULL, error REAL NOT NULL, PRIMARY KEY(season, kind));
CREATE TABLE IF NOT EXISTS entry_ratings(entry INTEGER NOT NULL REFERENCES entries(id), kind INTEGER NOT NULL REFERENCES kinds(id),
  elo REAL NOT NULL, error REAL NOT NULL, PRIMARY KEY(entry, kind));
CREATE TABLE IF NOT EXISTS decks(id INTEGER PRIMARY KEY, entry INTEGER NOT NULL REFERENCES entries(id),
  digest TEXT NOT NULL, name TEXT NOT NULL, icon INTEGER NOT NULL, chosen INTEGER NOT NULL DEFAULT 0, cards TEXT NOT NULL,
  kind INTEGER NOT NULL REFERENCES kinds(id),
  used REAL NOT NULL DEFAULT 0, UNIQUE(entry, digest));
CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY, season INTEGER NOT NULL REFERENCES seasons(id),
  a INTEGER NOT NULL REFERENCES entries(id), b INTEGER NOT NULL REFERENCES entries(id),
  deck_a INTEGER NOT NULL REFERENCES decks(id), deck_b INTEGER NOT NULL REFERENCES decks(id),
  slot_a TEXT NOT NULL, slot_b TEXT NOT NULL, seeds TEXT NOT NULL,
  engine TEXT NOT NULL, session TEXT, codes TEXT, status TEXT NOT NULL CHECK(status IN ('playing', 'done', 'void')),
  created REAL NOT NULL, finished REAL, void_reason TEXT,
  before_a REAL, after_a REAL, error_a REAL, before_b REAL, after_b REAL, error_b REAL);
CREATE INDEX IF NOT EXISTS matches_by_season ON matches(season, status, id);
CREATE INDEX IF NOT EXISTS matches_playing ON matches(status) WHERE status = 'playing';
CREATE INDEX IF NOT EXISTS matches_a ON matches(a, status);
CREATE INDEX IF NOT EXISTS matches_b ON matches(b, status);
CREATE INDEX IF NOT EXISTS matches_by_time ON matches(created);
CREATE TABLE IF NOT EXISTS games(match INTEGER NOT NULL REFERENCES matches(id), number INTEGER NOT NULL,
  first TEXT NOT NULL CHECK(first IN ('a', 'b')), winner TEXT NOT NULL CHECK(winner IN ('a', 'b', 'draw')),
  reason TEXT NOT NULL, turns INTEGER, replay_sha256 TEXT, replay_bytes INTEGER, finished REAL NOT NULL,
  PRIMARY KEY(match, number));
CREATE TABLE IF NOT EXISTS tallies(season INTEGER NOT NULL REFERENCES seasons(id),
  first INTEGER NOT NULL REFERENCES entries(id), first_kind INTEGER NOT NULL REFERENCES kinds(id),
  second INTEGER NOT NULL REFERENCES entries(id), second_kind INTEGER NOT NULL REFERENCES kinds(id), ceded INTEGER NOT NULL,
  wins INTEGER NOT NULL, draws INTEGER NOT NULL, games INTEGER NOT NULL, day INTEGER NOT NULL, score REAL NOT NULL, weight REAL NOT NULL,
  PRIMARY KEY(season, first, first_kind, second, second_kind, ceded)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS tallies_by_second ON tallies(season, second, second_kind, first, first_kind, wins, draws, games);
CREATE TABLE IF NOT EXISTS archived(folder INTEGER PRIMARY KEY, sha256 TEXT NOT NULL, removed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pool_versions(
  ladder TEXT NOT NULL, revision INTEGER NOT NULL, environment TEXT NOT NULL UNIQUE,
  rules BLOB NOT NULL, manifest BLOB NOT NULL, digest TEXT NOT NULL, archive TEXT NOT NULL,
  payload BLOB NOT NULL, published REAL NOT NULL, PRIMARY KEY(ladder,revision));
CREATE TABLE IF NOT EXISTS pool_boundaries(
  season INTEGER NOT NULL REFERENCES seasons(id), last_match INTEGER NOT NULL,
  environment TEXT NOT NULL, PRIMARY KEY(season,last_match));
CREATE TABLE IF NOT EXISTS counts(day INTEGER NOT NULL, what TEXT NOT NULL, who TEXT NOT NULL, n INTEGER NOT NULL,
  PRIMARY KEY(day, what, who)) WITHOUT ROWID;
"""  # tallies: the finished matches added up, so that no page and no rating reads them all. It can always be made again
#      from the games. wins and draws are those of the agent going first; score and weight have decayed up to that day.
#      ceded: the agent going second had the choice (CHOOSERS) and gave the first turn away.
#      seasons.first_edge: what having that choice is worth, see rating.py; the name is from when nobody could choose.
GAMES = 2
CHOOSERS = "ab"  # who chooses in each game of a match who goes first; matches.firsts has the outcome in the same form
PENDING = 200  # requests that may wait for the administrator
PENDING_NEAR = 5  # and from one address
AGENTS = 200  # agent versions of one account in a season
EXPIRES = 86400  # and for how long


def hashed(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def own_secret(path):
    """Account keys are made from this. It is a file of its own, so that a copy of the database gives no key away."""
    if not path.exists():
        draft = path.with_name(f"{path.name}.{secrets.token_hex(4)}")
        with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(secrets.token_bytes(32))
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(draft, path)  # whole or not at all, and never over another one
        except FileExistsError:
            pass
        draft.unlink()
    return path.read_bytes()


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        for again in range(100, -1, -1):  # SQLite does not wait here when another program opens a new database too
            try:
                self.db.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if not again:
                    raise
                time.sleep(0.05)
        self.db.executescript("PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL;" + SCHEMA)
        with self.transaction():  # the service and a command may open an old database at the same time
            for table, column, kind in (("accounts", "key_seed", "TEXT NOT NULL DEFAULT ''"),
                                        ("agents", "sdk", "TEXT NOT NULL DEFAULT ''"),  # version it last went online with
                                        ("accounts", "sparring", "INTEGER NOT NULL DEFAULT 0"),  # the ladder's own agents, for when nobody else waits
                                        ("accounts", "told", "INTEGER NOT NULL DEFAULT 0"),  # the administrator got a message about it
                                        ("matches", "rated", "INTEGER NOT NULL DEFAULT 1"),  # 0: against the sparring partner; no rating learns of it
                                        ("matches", "firsts", f"TEXT NOT NULL DEFAULT '{CHOOSERS}'"),  # who goes first, a letter a game
                                        ("decks", "chosen", "INTEGER NOT NULL DEFAULT 0"),  # its participant named the icon: it is not its type's
                                        ("decks", "turn", "TEXT NOT NULL DEFAULT 'first'"),  # first or second: what its participant chooses with it
                                        ("entries", "off", "REAL")):  # when the administrator took it off the rankings; its next rated match brings it back
                if column not in {row["name"] for row in self.all(f"PRAGMA table_info({table})")}:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                    if column == "chosen":  # until now a type took the icon of the deck that came last: another one was named, or
                        # was picked from an earlier deck by a rule that is gone, and that deck gets its type's when it is entered again
                        self.db.execute("UPDATE decks SET chosen = icon != (SELECT icon FROM kinds WHERE id=decks.kind)")
            if not self.one("SELECT 1 FROM tallies"):  # new with this version, or nobody has played yet
                self._count_again()
            for side in "ab":  # the matches no rating counts are in no score: these find them, and count them, without a walk
                self.db.execute(f"CREATE INDEX IF NOT EXISTS matches_unrated_{side} ON matches(season, {side}) WHERE status='done' AND rated=0")
        self.secret = own_secret(Path(path).with_name("account.secret"))

    def all(self, sql, *values):
        return [dict(row) for row in self.db.execute(sql, values)]

    def one(self, sql, *values):
        row = self.db.execute(sql, values).fetchone()
        return dict(row) if row else None

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # accounts

    def register(self, name, contact, origin=""):
        """A new account waits for the administrator. contact: who this is in the group, shown to the administrator only.

        Returns its number and its key. The number never changes and stands for the account everywhere; the name is only shown.
        It is drawn at random, so the number of a request that expired does not come back with another person's.
        """
        name, contact = (" ".join(text.split()) if isinstance(text, str) else "" for text in (name, contact))
        if not 1 <= len(name) <= 24 or not name.isprintable():
            raise Refused("账号名要 1 到 24 个字", "an account name has 1 to 24 characters", "アカウント名は 1～24 文字です")
        if not 2 <= len(contact) <= 40 or not contact.isprintable():
            raise Refused("请填写你在群里的昵称或号码（2 到 40 个字）", "give your name or number in the group (2 to 40 characters)",
                          "グループでの名前か番号を入力してください（2～40 文字）")
        seed, key = self._draw_key()
        with self.transaction():
            if self.one("SELECT 1 FROM accounts WHERE name=?", name):
                raise Refused("这个账号名已被使用", "this account name is taken", "このアカウント名は使われています")
            if self.one("SELECT 1 FROM accounts WHERE contact=?", contact.casefold()):
                raise Refused("这个群身份已经注册过账号，每人只能有一个账号。丢了 key 请找管理员重发",
                              "this group member already has an account; one account each. Ask the administrator if you lost your key",
                              "このメンバーは登録済みです。アカウントは一人一つです。キーをなくした場合は管理者に連絡してください")
            if self.one("SELECT COUNT(*) AS n FROM accounts WHERE status='pending'")["n"] >= PENDING \
                    or origin and self.one("SELECT COUNT(*) AS n FROM accounts WHERE status='pending' AND origin=?", origin)["n"] >= PENDING_NEAR:
                raise Refused("等待审批的申请太多，请稍后再试", "too many requests are waiting, try again later",
                              "承認待ちの申請が多すぎます。しばらくしてから試してください")
            number = None
            while number is None or self.one("SELECT 1 FROM accounts WHERE id=?", number):
                number = 10_000_000 + secrets.randbelow(90_000_000)
            self.db.execute("INSERT INTO accounts(id, name, key_hash, key_seed, contact, origin, created) VALUES(?,?,?,?,?,?,?)",
                            (number, name, hashed(key), seed, contact.casefold(), origin, time.time()))
        return number, key

    def drop_stale_requests(self):
        """Accounts nobody approved in time; the name and the group identity are free again."""
        return self.db.execute("DELETE FROM accounts WHERE status='pending' AND created<?", (time.time() - EXPIRES,)).rowcount

    def set_account(self, number, **values):
        """status: pending, active or disabled; internal: whether its agents may play each other; sparring: see pairing."""
        for column in values:
            if column not in ("status", "internal", "sparring", "told"):
                raise KeyError(column)
            if not self.db.execute(f"UPDATE accounts SET {column}=? WHERE id=?", (values[column], number)).rowcount:
                raise Refused("没有这个账号", "no such account", "このアカウントはありません")

    def set_off(self, entry, off):
        """Take an agent off the rankings of its season, or put it back. Its games stay where they are, in the list of
        matches and in the ratings of its opponents; the next rated match it finishes puts it back by itself."""
        running = "season IN (SELECT id FROM seasons WHERE status != 'closed')"
        if not self.db.execute(f"UPDATE entries SET off=? WHERE id=? AND {running}", (time.time() if off else None, entry)).rowcount:
            raise Refused("进行中的赛季里没有这个 agent", "no such agent in a running season", "開催中のシーズンにこのエージェントはいません")

    def _key(self, seed):
        return "ladder-" + base64.urlsafe_b64encode(hmac.digest(self.secret, seed.encode(), "sha256")).decode().rstrip("=")

    def _draw_key(self):
        seed = secrets.token_hex(16)
        return seed, self._key(seed)

    def new_key(self, number):
        seed, key = self._draw_key()
        if not self.db.execute("UPDATE accounts SET key_hash=?, key_seed=? WHERE id=?", (hashed(key), seed, number)).rowcount:
            raise Refused("没有这个账号", "no such account", "このアカウントはありません")
        return key

    def key(self, number):
        """The key in force, for the administrator."""
        row = self.one("SELECT key_hash, key_seed FROM accounts WHERE id=?", number)
        if not row:
            raise Refused("没有这个账号", "no such account", "このアカウントはありません")
        key = self._key(row["key_seed"])
        if hashed(key) != row["key_hash"]:  # issued before keys could be shown, or the secret was replaced
            raise Refused("这个 key 查不出来，请重发一个", "this key cannot be shown, issue a new one", "このキーは表示できません。再発行してください")
        return key

    def account(self, key):
        return self.one("SELECT * FROM accounts WHERE key_hash=?", hashed(key))

    # seasons and entries

    def season(self, ladder):
        """The running season, else the last one."""
        return self.one("SELECT * FROM seasons WHERE ladder=? ORDER BY status='closed', number DESC LIMIT 1", ladder)

    def open_season(self, environment, ends=None, decay=rating.DECAY, trial=False):
        """A trial is number 0 and comes before season 1."""
        with self.transaction():
            last = self.one("SELECT number, status FROM seasons WHERE ladder=? ORDER BY number DESC", environment.ladder)
            if last and last["status"] != "closed":
                raise Refused("当前赛季还没结束", "the current season is still running", "現在のシーズンがまだ終わっていません")
            if last and trial:
                raise Refused("试运行只能在第 1 赛季之前", "a trial comes before season 1", "試験運用はシーズン 1 の前だけです")
            number = 0 if trial else last["number"] + 1 if last else 1
            self.db.execute("INSERT INTO seasons(ladder, number, environment, environment_sha256, decay, status, started, ends)"
                            " VALUES(?,?,?,?,?,'open',?,?)", (environment.ladder, number, environment.id, environment.sha256, decay, time.time(), ends))

    def close_season(self, ladder):
        """Stop new matches; the season is closed once the running ones end."""
        if not self.db.execute("UPDATE seasons SET status='closing' WHERE ladder=? AND status='open'", (ladder,)).rowcount:
            raise Refused("没有进行中的赛季", "no open season", "開催中のシーズンがありません")

    def settle_season(self, season):
        with self.transaction():
            if self.one("SELECT 1 FROM matches WHERE season=? AND status='playing'", season):
                return False
            now = time.time()
            self._refit(season, now)
            self.db.execute("UPDATE seasons SET status='closed', closed=? WHERE id=? AND status='closing'", (now, season))
        return True

    def enter(self, account, season, name, version, decks, sdk=""):
        """Register (or update) an agent version with its decks. decks: see read_deck in app.py."""
        now = time.time()
        with self.transaction():
            owner = self.one("SELECT account FROM agents WHERE name=?", name)
            if owner and owner["account"] != account:
                raise Refused("这个 agent 名称属于别的账号", "this agent name belongs to another account", "このエージェント名は別のアカウントのものです")
            self.db.execute("INSERT OR IGNORE INTO agents(account, name, version, created) VALUES(?,?,?,?)",
                            (account, name, version, now))
            agent = self.one("SELECT id FROM agents WHERE name=? AND version=?", name, version)["id"]
            self.db.execute("UPDATE agents SET sdk=? WHERE id=?", (sdk, agent))
            if not self.one("SELECT 1 FROM entries WHERE season=? AND agent=?", season, agent) and self.one(
                    "SELECT COUNT(*) AS n FROM entries e JOIN agents g ON g.id=e.agent WHERE e.season=? AND g.account=?", season, account)["n"] >= AGENTS:
                raise Refused(f"一个账号每赛季最多 {AGENTS} 个 agent 版本", f"an account has at most {AGENTS} agent versions in a season",
                              f"1 アカウントにつき、1 シーズンのエージェントのバージョンは {AGENTS} 個までです")
            self.db.execute("INSERT OR IGNORE INTO entries(season, agent, elo, error, created) VALUES(?,?,?,?,?)",
                            (season, agent, self._start(season), rating.PRIOR, now))
            entry = self.one("SELECT id FROM entries WHERE season=? AND agent=?", season, agent)["id"]
            ladder = self.one("SELECT ladder FROM seasons WHERE id=?", season)["ladder"]
            for deck in decks:
                if self.db.execute("UPDATE decks SET name=?, icon=?, chosen=?, turn=? WHERE entry=? AND digest=?",
                                   (deck["name"], deck["icon"], deck["chosen"], deck["turn"], entry, deck["digest"])).rowcount:
                    continue
                self.db.execute("INSERT INTO decks(entry, digest, name, icon, chosen, turn, cards, kind) VALUES(?,?,?,?,?,?,?,?)",
                                (entry, deck["digest"], deck["name"], deck["icon"], deck["chosen"], deck["turn"], json.dumps(deck["cards"]), self._kind(ladder, *deck["kind"])))
        return entry

    def _kind(self, ladder, key, name, icon):
        self.db.execute("INSERT INTO kinds(ladder, key, name, icon) VALUES(?,?,?,?) ON CONFLICT(ladder, key) DO UPDATE SET name=excluded.name, icon=excluded.icon",
                        (ladder, key, json.dumps(name, ensure_ascii=False), icon))
        return self.one("SELECT id FROM kinds WHERE ladder=? AND key=?", ladder, key)["id"]

    def classify_again(self, classify):
        """The rules for deck types changed: sort the decks of the running seasons anew and fit those seasons again."""
        with self.transaction():
            for deck in self.all("SELECT d.id, d.cards, d.name AS title, s.ladder, g.name AS agent, a.sparring, k.key FROM decks d "
                                 "JOIN kinds k ON k.id=d.kind JOIN entries e ON e.id=d.entry JOIN seasons s ON s.id=e.season "
                                 "JOIN agents g ON g.id=e.agent JOIN accounts a ON a.id=g.account WHERE s.status != 'closed'"):
                key, name, icon = classify(json.loads(deck["cards"]), deck["title"], deck["agent"] if deck["sparring"] else None, deck["key"])
                if name is None:  # the type stays, with the card it is shown with now
                    self.db.execute("UPDATE kinds SET icon=? WHERE ladder=? AND key=?", (icon, deck["ladder"], key))
                else:
                    self.db.execute("UPDATE decks SET kind=? WHERE id=?", (self._kind(deck["ladder"], key, name, icon), deck["id"]))
            self._count_again()
            for season in self.all("SELECT id FROM seasons WHERE status != 'closed'"):
                self._refit(season["id"], time.time())

    def strength(self, entry, kind):
        """The expected Elo of an agent with this deck type, for pairing."""
        row = self.one("SELECT elo FROM entry_ratings WHERE entry=? AND kind=?", entry, kind)
        if row:
            return row["elo"]
        season = self.one("SELECT season, elo FROM entries WHERE id=?", entry)
        deck = self.one("SELECT elo FROM kind_ratings WHERE season=? AND kind=?", season["season"], kind)
        return season["elo"] + (deck["elo"] - rating.CENTER if deck else 0)

    def entry(self, entry):
        return self.one("SELECT e.*, g.name, g.version, g.account, c.internal, c.sparring, s.ladder, s.status AS season_status "
                        "FROM entries e JOIN agents g ON g.id=e.agent JOIN accounts c ON c.id=g.account "
                        "JOIN seasons s ON s.id=e.season WHERE e.id=?", entry)

    def next_deck(self, entry, wanted=None):
        """The deck asked for, else the one that has waited longest."""
        row = wanted and self.one("SELECT * FROM decks WHERE entry=? AND digest=?", entry, wanted)
        return row or self.one("SELECT * FROM decks WHERE entry=? ORDER BY used, id LIMIT 1", entry)

    # matches

    def create_match(self, season, a, b, deck_a, deck_b, slot_a, slot_b, seeds, engine, rated=True, firsts=CHOOSERS):
        """The number of the new match; None if the season is no longer open. rated: False for a match that no rating counts.
        firsts: who goes first in each game."""
        now = time.time()
        with self.transaction():
            if self.one("SELECT status FROM seasons WHERE id=?", season)["status"] != "open":
                return None
            for deck in (deck_a, deck_b):
                self.db.execute("UPDATE decks SET used=? WHERE id=?", (now, deck))
            return self.db.execute(
                "INSERT INTO matches(season, a, b, deck_a, deck_b, slot_a, slot_b, seeds, engine, status, created, rated, firsts) "
                "VALUES(?,?,?,?,?,?,?,?,?,'playing',?,?,?)",
                (season, a, b, deck_a, deck_b, slot_a, slot_b, json.dumps(seeds), engine, now, int(bool(rated)), firsts)).lastrowid

    def set_session(self, match, session, codes):
        self.db.execute("UPDATE matches SET session=?, codes=? WHERE id=?", (session, json.dumps(codes), match))

    def match(self, match):
        return self.one("SELECT * FROM matches WHERE id=?", match)

    def playing(self):
        return self.all("SELECT * FROM matches WHERE status='playing'")

    def match_of_slot(self, slot):
        return self.one("SELECT * FROM matches WHERE status='playing' AND session IS NOT NULL AND (slot_a=? OR slot_b=?)",
                        slot, slot)

    def pair_games(self, season):
        out = {}
        for row in self.all("SELECT first, second, SUM(games) AS n FROM tallies WHERE season=? GROUP BY 1, 2", season):
            pair = frozenset((row["first"], row["second"]))
            out[pair] = out.get(pair, 0) + row["n"]
        return out

    def void(self, match, reason):
        return bool(self.db.execute("UPDATE matches SET status='void', void_reason=?, finished=? WHERE id=? AND status='playing'",
                                    (reason, time.time(), match)).rowcount)

    def record_game(self, match, number, first, winner, reason, turns=None):
        """True if the game is new. The second game of a match finishes it and refits the season."""
        now = time.time()
        with self.transaction():
            row = self.match(match)
            if row["status"] != "playing" or number not in range(1, GAMES + 1):
                return False
            new = self.db.execute("INSERT OR IGNORE INTO games(match, number, first, winner, reason, turns, finished) "
                                  "VALUES(?,?,?,?,?,?,?)", (match, number, first, winner, reason, turns, now)).rowcount
            if self.one("SELECT COUNT(*) AS n FROM games WHERE match=?", match)["n"] == GAMES:
                self._finish(row, now)
        return bool(new)

    def set_replay(self, match, number, sha256, size):
        self.db.execute("UPDATE games SET replay_sha256=?, replay_bytes=? WHERE match=? AND number=? AND replay_sha256 IS NULL",
                        (sha256, size, match, number))

    def _finish(self, row, now):
        before = {side: self.one("SELECT elo FROM entries WHERE id=?", row[side])["elo"] for side in "ab"}
        self.db.execute("UPDATE matches SET status='done', finished=? WHERE id=?", (now, row["id"]))
        if row["rated"]:  # else it is kept and shown with its replays, and the ratings, the results and the games of an entry stay
            for side in "ab":
                self.db.execute("UPDATE entries SET games=games+?, off=NULL WHERE id=?", (GAMES, row[side]))
            self._count("m.id=?", row["id"])
            self._refit(row["season"], now)
        # noted for a match that moved nothing too: a version of the service before this rule reads these of every finished match
        after = {side: self.one("SELECT elo, error FROM entries WHERE id=?", row[side]) for side in "ab"}
        self.db.execute("UPDATE matches SET before_a=?, after_a=?, error_a=?, before_b=?, after_b=?, error_b=? WHERE id=?",
                        (before["a"], after["a"]["elo"], after["a"]["error"],
                         before["b"], after["b"]["elo"], after["b"]["error"], row["id"]))

    def refit(self, season):
        """Also run when the day turns, so that the decay shows without a new match."""
        with self.transaction():
            self._refit(season, time.time())

    def annul(self, match, reason="admin"):
        """Void a finished match: its games no longer count, and the season is rated without them. Its replays are kept."""
        with self.transaction():
            row = self.match(match)
            if not row or row["status"] != "done":
                raise Refused("没有这场打完的比赛", "no such finished match", "終了したマッチの中にありません")
            self._recount(row, -1, reason)

    def restore(self, match):
        """Take back annul."""
        with self.transaction():
            row = self.match(match)
            if not row or row["status"] != "void" or self.one("SELECT COUNT(*) AS n FROM games WHERE match=?", match)["n"] != GAMES:
                raise Refused("这场比赛不能恢复", "this match cannot be restored", "このマッチは元に戻せません")
            self._recount(row, 1)

    def _still_runs(self, season):
        if self.one("SELECT status FROM seasons WHERE id=?", season)["status"] == "closed":
            raise Refused("这个赛季已经结束，成绩不能再改", "this season is over, its results are final", "このシーズンは終了しており、成績は変更できません")

    def _recount(self, row, sign, reason=None):
        self._still_runs(row["season"])
        self.db.execute("UPDATE matches SET status=?, void_reason=? WHERE id=?", ("done" if sign > 0 else "void", reason, row["id"]))
        if not row["rated"]:
            return
        for side in "ab":
            self.db.execute("UPDATE entries SET games=games+? WHERE id=?", (sign * GAMES, row[side]))
        a, b = row["a"], row["b"]
        self.db.execute("DELETE FROM tallies WHERE season=? AND ((first=? AND second=?) OR (first=? AND second=?))", (row["season"], a, b, b, a))
        self._count("m.status='done' AND ((m.a=? AND m.b=?) OR (m.a=? AND m.b=?))", a, b, b, a)
        self._refit(row["season"], time.time())

    def _count(self, which, *values):
        """Add the games of these matches to the tallies. A match that is not rated is in none."""
        key = ("season", "first", "first_kind", "second", "second_kind", "ceded")
        for new in self.all(
                "SELECT m.season, s.decay, CASE g.first WHEN 'a' THEN m.a ELSE m.b END AS first, CASE g.first WHEN 'a' THEN da.kind ELSE db.kind END AS first_kind, "
                "CASE g.first WHEN 'a' THEN m.b ELSE m.a END AS second, CASE g.first WHEN 'a' THEN db.kind ELSE da.kind END AS second_kind, "
                f"g.first != substr('{CHOOSERS}', g.number, 1) AS ceded, CAST((g.finished + ?) / ? AS INTEGER) AS day, "
                "SUM(g.winner=g.first) AS wins, SUM(g.winner='draw') AS draws, COUNT(*) AS games "
                "FROM matches m JOIN seasons s ON s.id=m.season JOIN games g ON g.match=m.id JOIN decks da ON da.id=m.deck_a "
                f"JOIN decks db ON db.id=m.deck_b WHERE m.rated AND ({which}) GROUP BY 1, 3, 4, 5, 6, 7, 8", rating.DAY_OFFSET, rating.DAY, *values):
            place = [new[name] for name in key]
            old = self.one(f"SELECT * FROM tallies WHERE {' AND '.join(name + '=?' for name in key)}", *place) or {
                "wins": 0, "draws": 0, "games": 0, "day": new["day"], "score": 0.0, "weight": 0.0}
            day = max(old["day"], new["day"])
            aged, fresh = (new["decay"] ** (day - part["day"]) for part in (old, new))
            self.db.execute("INSERT OR REPLACE INTO tallies VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                *place, *(old[name] + new[name] for name in ("wins", "draws", "games")), day,
                aged * old["score"] + fresh * (new["wins"] + new["draws"] / 2), aged * old["weight"] + fresh * new["games"]))

    def count_again(self):
        """At every start of the service, as an older version may have run in between."""
        with self.transaction():
            self.db.execute("DROP TABLE IF EXISTS scores")  # what an older version has for tallies, and makes anew when it starts
            self._count_again()

    def _count_again(self):
        # a version that rated the matches of the sparring partner may have made some; a closed season stays as it ended
        running = "season IN (SELECT id FROM seasons WHERE status != 'closed')"
        partner = "SELECT e.id FROM entries e JOIN agents g ON g.id=e.agent JOIN accounts c ON c.id=g.account WHERE c.sparring"
        self.db.execute(f"UPDATE matches SET rated=0 WHERE rated AND {running} AND (a IN ({partner}) OR b IN ({partner}))")
        played = " + ".join(f"(SELECT COUNT(*) FROM matches WHERE {side}=entries.id AND status='done' AND rated)" for side in "ab")
        self.db.execute(f"UPDATE entries SET games=? * ({played}) WHERE {running}", (GAMES,))
        for side in "ab":  # what a version before this rule reads of every finished match
            noted = ", ".join(f"{name}_{side}=(SELECT {value} FROM entries WHERE id=matches.{side})"
                              for name, value in (("before", "elo"), ("after", "elo"), ("error", "error")))
            self.db.execute(f"UPDATE matches SET {noted} WHERE status='done' AND rated=0 AND after_{side} IS NULL")
        self.db.execute("DELETE FROM tallies")
        self._count("m.status='done'")

    def rate_again(self, season):
        """Note the ratings before and after every finished match of a season anew, as if the rules of today had held since
        its first day. For after a change of the rules, which leaves a break in the curves of the agents. The ratings of
        today stay, and the past is put on their level. The season is played through on a copy, about a minute for 4,000
        matches, and the service may go on meanwhile. Returns the number of matches."""
        self._still_runs(season)
        with tempfile.TemporaryDirectory() as room:
            again = Store(Path(room) / "ladder.sqlite3")
            self.db.backup(again.db)
            elos = lambda: {row["id"]: row["elo"] for row in again.all("SELECT id, elo FROM entries WHERE season=? AND games>0", season)}
            with again.transaction():
                now = time.time()
                again._refit(season, now)
                stay = elos()
                matches = again.all("SELECT * FROM matches WHERE season=? AND status='done' ORDER BY finished, id", season)
                again.db.execute("DELETE FROM tallies WHERE season=?", (season,))
                again.db.execute("DELETE FROM entry_ratings WHERE entry IN (SELECT id FROM entries WHERE season=?)", (season,))
                again.db.execute("UPDATE entries SET games=0, elo=?, error=? WHERE season=?", (rating.CENTER, rating.PRIOR, season))
                today = rating.day(matches[0]["finished"] if matches else now)
                for match in [*matches, None]:
                    moment = match["finished"] if match else now
                    while today < rating.day(moment):  # the service refits at midnight
                        today += 1
                        again._refit(season, today * rating.DAY - rating.DAY_OFFSET)
                    if match:
                        again._finish(match, moment)
                apart = [stay[entry] - elo for entry, elo in elos().items()]
                noted = again.all("SELECT * FROM matches WHERE season=? AND status='done'", season)
            again.db.close()
        level = sum(apart) / len(apart) if apart else 0.0
        if any(abs(one - level) > 0.01 for one in apart):  # the same games by the same rules: only the level can differ
            raise RuntimeError(f"the ratings of today do not follow from the matches; nothing was changed: {sorted(apart)}")
        with self.transaction():
            self.db.executemany("UPDATE matches SET before_a=?, after_a=?, error_a=?, before_b=?, after_b=?, error_b=? WHERE id=? AND status='done'",
                                [(row["before_a"] + level, row["after_a"] + level, row["error_a"],
                                  row["before_b"] + level, row["after_b"] + level, row["error_b"], row["id"]) for row in noted])
        return len(noted)

    def _start(self, season):
        """The Elo of an agent without a rated game: the average of those that have one, where the prior of the fit puts it."""
        return self.one("SELECT AVG(elo) AS n FROM entries WHERE season=? AND games>0", season)["n"] or rating.CENTER

    def _refit(self, season, now):
        decay = self.one("SELECT decay FROM seasons WHERE id=?", season)["decay"]
        today = rating.day(now)
        rows = self.all("SELECT * FROM tallies WHERE season=?", season)
        combinations = sorted({(row[side], row[side + "_kind"]) for row in rows for side in ("first", "second")})
        entries, kinds = (sorted(set(ids)) for ids in zip(*combinations)) if combinations else ([], [])
        index = {combination: i for i, combination in enumerate(combinations)}
        totals = {}
        for row in rows:
            aged = decay ** max(0, today - row["day"])
            chooser, other, score = "first", "second", row["score"]
            if row["ceded"]:
                chooser, other, score = other, chooser, row["weight"] - score
            total = totals.setdefault(tuple(index[row[side], row[side + "_kind"]] for side in (chooser, other)), [0.0, 0.0])
            total[0] += aged * score
            total[1] += aged * row["weight"]
        holding = {row["entry"]: row["elo"] for row in self.all("SELECT DISTINCT r.entry, e.elo FROM entry_ratings r JOIN entries e ON e.id=r.entry "
                                                                "WHERE e.season=? AND e.games>=?", season, rating.PLACED)}
        fitted = rating.fit([(entries.index(entry), kinds.index(kind)) for entry, kind in combinations], totals,
                            {i: holding[entry] for i, entry in enumerate(entries) if entry in holding})
        self.db.executemany("UPDATE entries SET elo=?, error=? WHERE id=?",
                            [(*value, entry) for value, entry in zip(fitted.agents, entries)])
        self.db.execute("UPDATE entries SET elo=?, error=? WHERE season=? AND games=0", (self._start(season), rating.PRIOR, season))
        self.db.execute("DELETE FROM kind_ratings WHERE season=?", (season,))
        self.db.execute("DELETE FROM entry_ratings WHERE entry IN (SELECT id FROM entries WHERE season=?)", (season,))
        self.db.executemany("INSERT INTO kind_ratings VALUES(?,?,?,?)",
                            [(season, kind, *value) for value, kind in zip(fitted.kinds, kinds)])
        self.db.executemany("INSERT INTO entry_ratings VALUES(?,?,?,?)",
                            [(*combination, *value) for value, combination in zip(fitted.combinations, combinations)])
        self.db.execute("UPDATE seasons SET first_edge=? WHERE id=?", (fitted.choice, season))

    # reading

    def results(self, season, entries=None):
        """{(entry, deck type): {first: [wins, draws, games], second: ...}}, for the agents of a season or for some of them."""
        out = {}
        for side in ("first", "second"):
            wins = "wins" if side == "first" else "games-wins-draws"
            some, values = ("", ()) if entries is None else (f"AND {side} IN (SELECT value FROM json_each(?))", (json.dumps(entries),))
            for row in self.all(f"SELECT {side} AS entry, {side}_kind AS kind, SUM({wins}) AS wins, SUM(draws) AS draws, SUM(games) AS games "
                                f"FROM tallies WHERE season=? {some} GROUP BY 1, 2", season, *values):
                out.setdefault((row["entry"], row["kind"]), {"first": [0, 0, 0], "second": [0, 0, 0]})[side] = [row["wins"], row["draws"], row["games"]]
        return out

    def breakdown(self, season, entry):
        """This entry's results per own deck type and per opponent, as {key: {first: [wins, draws, games], second: ...}}."""
        decks, opponents = {}, {}
        for side, other, wins in (("first", "second", "wins"), ("second", "first", "games-wins-draws")):
            for row in self.all(f"SELECT {side}_kind AS kind, {other} AS opponent, {wins} AS wins, draws, games FROM tallies WHERE season=? AND {side}=?",
                                season, entry):
                for table, key in ((decks, row["kind"]), (opponents, row["opponent"])):
                    total = table.setdefault(key, {"first": [0, 0, 0], "second": [0, 0, 0]})[side]
                    for i, name in enumerate(("wins", "draws", "games")):
                        total[i] += row[name]
        return decks, opponents

    def lately(self, entry, matches):
        """The opponents of an entry in its last rated matches, those being played among them, the newest first."""
        last = " UNION ALL ".join(
            f"SELECT * FROM (SELECT id, {other} AS opponent FROM matches WHERE {side}=? AND status='{status}' AND rated ORDER BY id DESC LIMIT ?)"
            for side, other in (("a", "b"), ("b", "a")) for status in ("done", "playing"))  # each by its index, as in form()
        return [row["opponent"] for row in self.all(f"SELECT opponent FROM ({last}) ORDER BY id DESC LIMIT ?", *(entry, matches) * 4, matches)]

    def form(self, entry, games=10):
        """The last results of an entry, the oldest first: w, d or l."""
        last = " UNION ALL ".join(f"SELECT * FROM (SELECT id, '{side}' AS side FROM matches WHERE {side}=? AND status='done' AND rated ORDER BY id DESC LIMIT ?)"
                                  for side in "ab")
        rows = self.all(f"SELECT CASE g.winner WHEN 'draw' THEN 'd' WHEN m.side THEN 'w' ELSE 'l' END AS result FROM ({last}) m "
                        "JOIN games g ON g.match=m.id ORDER BY m.id DESC, g.number DESC LIMIT ?", entry, games, entry, games, games)
        return [row["result"] for row in reversed(rows)]

    def matches(self, season, entry=None, kind=None, before=None, limit=20):
        """How many finished matches there are with this agent and deck type, and the latest of them. Those that are
        not rated are among them, but not under a deck type: the types are ranked, and those matches are no part of it."""
        played, where = ["season=?"], ["status='done'"]
        counted, values = [season], []
        if entry:
            played.append("(first=? OR second=?)")
            counted += [entry, entry]
        if kind:
            played.append("(first_kind=? OR second_kind=?)")
            counted += [kind, kind]
            where.append("(deck_a IN (SELECT id FROM decks WHERE kind=?) OR deck_b IN (SELECT id FROM decks WHERE kind=?))")
            values += [kind, kind]
        total = self.one("SELECT COALESCE(SUM(games), 0) AS n FROM tallies WHERE " + " AND ".join(played), *counted)["n"] // GAMES
        if kind:
            where.append("rated")
        else:
            total += sum(self.unrated(season, entry).values()) // GAMES // (1 if entry else 2)
        if not total:
            return 0, []
        if before:
            where.append("id<?")
            values.append(before)
        # an agent's matches are found from both seats, each by its index; one search for either seat would walk the season
        parts = [("a", entry), ("b", entry)] if entry else [("season", season)]
        rows = self.all(" UNION ALL ".join(f"SELECT * FROM (SELECT * FROM matches WHERE {column}=? AND {' AND '.join(where)} ORDER BY id DESC LIMIT ?)"
                                           for column, _ in parts) + " ORDER BY id DESC LIMIT ?",
                        *(value for _, number in parts for value in (number, *values, limit)), limit)
        for row in rows:
            row["games"] = self.all("SELECT * FROM games WHERE match=? ORDER BY number", row["id"])
        return total, rows

    def finished(self, match):
        """A finished match of any season, or None."""
        row = self.one("SELECT * FROM matches WHERE id=? AND status='done'", match)
        return row and {**row, "games": self.all("SELECT * FROM games WHERE match=? ORDER BY number", match)}

    def archived(self):
        """The folders of replays that are no longer here: the backup has them (archive.py)."""
        return {row["folder"] for row in self.all("SELECT folder FROM archived")}

    def archive(self, folder, sha256, now):
        self.db.execute("INSERT OR REPLACE INTO archived VALUES(?,?,?)", (folder, sha256, now))

    def count(self, counts):
        """{(day, what, who): how many more}, see usage.py."""
        with self.transaction():
            self.db.executemany("INSERT INTO counts VALUES(?,?,?,?) ON CONFLICT(day, what, who) DO UPDATE SET n=n+excluded.n",
                                [(*key, n) for key, n in counts.items()])

    def unrated(self, season, entry=None):
        """{entry: games it finished that no rating counts}, for a season or for one entry of it."""
        out = {}
        for side in "ab":
            for row in self.all(f"SELECT {side} AS entry, COUNT(*) AS n FROM matches WHERE season=? AND status='done' AND rated=0 "
                                f"{'AND ' + side + '=?' if entry else ''} GROUP BY 1", season, *([entry] if entry else [])):
                out[row["entry"]] = out.get(row["entry"], 0) + GAMES * row["n"]
        return out

    def history(self, entry):
        return self.all("SELECT CASE a WHEN ? THEN after_a ELSE after_b END AS elo, CASE a WHEN ? THEN error_a ELSE error_b END "
                        "AS error, finished FROM matches WHERE status='done' AND rated AND (a=? OR b=?) ORDER BY finished, id",
                        entry, entry, entry, entry)
