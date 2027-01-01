"""Replays for keeping: packed with labels for the backup, and room made when the disk fills.

The replays of matches N*1000 to N*1000+999 are in replays/NNNN. keep() is run every night. It packs each of these
folders into replay-archive/NNNN.tar.gz once all its matches are a day old (a folder that still fills:
NNNN.part.tar.gz, made anew each night). A pack has the replays and labels.jsonl, one line a game: who played, with
which decks, who won and how, and the ratings. A pack never changes: a replay that comes after its folder was packed goes
into a pack of its own, NNNN-1.tar.gz and so on. keep() lists the packs in SHA256SUMS and writes every season's
ratings and void matches as they are now to ratings.json.

The machine that fetches the backup says which packs it holds (deploy/backup-door.sh). When replays and packs take
more than the limit, or the disk has few files left to give because of them (a replay is about a thousand bytes, so
a disk runs out of files long before it is full), the oldest folders are removed here, each only if the backup holds
every replay of it: their games stay listed, their replays are in the backup.
"""

import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
import time

from . import replays

SETTLED = 86400  # seconds after its last match before a folder is packed for good
ROOM = 0.8  # of the limit: removing goes on until this much is used
SPARE = 0.1  # of the files the disk can hold: with fewer free, folders are removed, until twice as many are free
PACK = r"(\d{4,})(?:-(\d+))?\.tar\.gz"  # a folder's pack, and those of the replays that came after it
# README.txt of the zip of replays that the pages hand out
ABOUT = """\
每份 .yrp 是一局的录像。labels.jsonl 里每行是一局的标签（JSON），file 是录像的文件名。

a、b     双方：agent、版本、选手、卡组、Elo
first    先攻方（a 或 b），就是录像里的 0 号玩家
winner   胜方（a 或 b），平局是 draw
loser    败方（a 或 b），平局是 null
reason   怎么结束的：lp 败方 LP 归零，deckout 败方无卡可抽，surrender 败方投降，timeout 败方超时，
         effect 由卡片效果决定，other 其他
rated    是否计分；和陪练打的不计分

掉线判负的局没有录像，不在这里。全部字段见文末链接的第 6 节。


Each .yrp is the replay of one game. labels.jsonl has a line (JSON) for each of them; file is the name of the replay.

a, b     the two sides: agent, version, player, deck, Elo
first    who went first (a or b): player 0 of the replay
winner   a or b, or draw
loser    a or b, or null after a draw
reason   how it ended: lp the loser's LP fell to 0, deckout the loser could not draw, surrender the loser gave up,
         timeout the loser ran out of time, effect a card effect decided it, other
rated    whether it counts; matches against the sparring partner do not

A game lost by disconnecting has no replay and is not here. All the fields: section 6 of the page below (in Chinese).


.yrp は 1 デュエルのリプレイです。labels.jsonl には 1 デュエルにつき 1 行のラベル（JSON）があり、file がリプレイのファイル名です。

a、b     双方：エージェント、バージョン、選手、デッキ、Elo
first    先攻の側（a か b）。リプレイのプレイヤー 0 です
winner   勝った側（a か b）。引き分けは draw
loser    負けた側（a か b）。引き分けは null
reason   終わり方：lp 敗者の LP が 0、deckout 敗者のデッキ切れ、surrender 敗者のサレンダー、timeout 敗者の時間切れ、
         effect カードの効果による決着、other その他
rated    レートに反映されるか。練習相手とのマッチは反映されません

切断による負けにはリプレイがなく、ここには入りません。すべての項目は下のページの第 6 節（中国語）にあります。


https://github.com/tommy85/ygoagent-ladder/blob/main/docs/design.md
"""


class Full(Exception):
    """Replays take more than they may and no more can go. said: what was done before that showed."""

    def __init__(self, text, said):
        super().__init__(text)
        self.said = said


def labels(store, matches, now=None):
    """One dict for each game of these matches that has a replay, in the order of the matches. A match that was
    declared void, or is not over, has its lines too, and says so: every replay that is kept has a line."""
    rows = store.all("SELECT m.*, s.ladder, s.number, COALESCE((SELECT v.environment FROM pool_boundaries v "
                     "WHERE v.season=m.season AND v.last_match>=m.id ORDER BY v.last_match LIMIT 1),s.environment) AS environment "
                     "FROM matches m JOIN seasons s ON s.id=m.season "
                     "WHERE m.id IN (SELECT value FROM json_each(?)) ORDER BY m.id", json.dumps(list(matches)))
    entries, decks, types = {}, {}, {}

    def entry(number):
        if number not in entries:
            entries[number] = store.one(
                "SELECT e.elo, e.error, e.games, g.id AS agent, g.name, g.version, c.name AS player, c.sparring FROM entries e "
                "JOIN agents g ON g.id=e.agent JOIN accounts c ON c.id=g.account WHERE e.id=?", number)
        return entries[number]

    def deck(number):
        if number not in decks:
            decks[number] = store.one("SELECT d.digest, d.name, d.cards, d.kind, k.key, k.name AS type FROM decks d "
                                      "JOIN kinds k ON k.id=d.kind WHERE d.id=?", number)
        return decks[number]

    def rated(table, key, one, kind):
        if (table, one, kind) not in types:
            types[table, one, kind] = store.one(f"SELECT elo, error FROM {table} WHERE {key}=? AND kind=?", one, kind)
        return types[table, one, kind] or {"elo": None, "error": None}

    def side(row, which):
        who, held, moved = entry(row[which]), deck(row["deck_" + which]), row["status"] == "done" and row["rated"]
        with_deck, deck_type = rated("entry_ratings", "entry", row[which], held["kind"]), rated("kind_ratings", "season", row["season"], held["kind"])
        cards = json.loads(held["cards"])
        return {"agent": who["name"], "version": who["version"], "agent_id": who["agent"], "player": who["player"], "sparring": bool(who["sparring"]),
                "deck": {"name": held["name"], "type": json.loads(held["type"]), "type_key": held["key"], "digest": held["digest"],
                         "main": cards["main"], "extra": cards["extra"]},
                "elo_before": row["before_" + which] if moved else None, "elo_after": row["after_" + which] if moved else None,
                "season_elo": who["elo"], "season_elo_error": who["error"], "season_games": who["games"],
                "deck_elo": with_deck["elo"], "deck_elo_error": with_deck["error"], "deck_type_elo": deck_type["elo"]}

    lines, now = [], time.time() if now is None else now
    for row in rows:
        sides = None
        for game in store.all("SELECT * FROM games WHERE match=? AND replay_sha256 IS NOT NULL ORDER BY number", row["id"]):
            sides = sides or {which: side(row, which) for which in "ab"}
            lines.append({"match": row["id"], "game": game["number"], "file": f"{row['id']}-{game['number']}.yrp", "sha256": game["replay_sha256"],
                          "bytes": game["replay_bytes"], "ladder": row["ladder"], "season": row["number"], "environment": row["environment"],
                          "finished": game["finished"], "status": row["status"], "void_reason": row["void_reason"], "rated": bool(row["rated"]),
                          "first": game["first"], "winner": game["winner"], "loser": {"a": "b", "b": "a"}.get(game["winner"]),
                          "reason": game["reason"], "turns": game["turns"], **sides, "labeled": now})
    return lines


def ratings(store, now=None):
    """Every season as it is now: the ratings of each agent version, of it with each deck type, and of the deck types,
    and the matches that are void. A pack's labels say how things were the night it was made; this says how they are."""
    seasons = []
    for season in store.all("SELECT * FROM seasons ORDER BY id"):
        agents = store.all("SELECT e.id AS entry, g.id AS agent_id, g.name AS agent, g.version, c.name AS player, c.sparring, e.elo, e.error, e.games "
                           "FROM entries e JOIN agents g ON g.id=e.agent JOIN accounts c ON c.id=g.account WHERE e.season=? ORDER BY e.elo DESC", season["id"])
        for agent in agents:
            agent["sparring"] = bool(agent["sparring"])
            agent["decks"] = [{"type_key": row["key"], "type": json.loads(row["name"]), "elo": row["elo"], "error": row["error"]} for row in store.all(
                "SELECT k.key, k.name, r.elo, r.error FROM entry_ratings r JOIN kinds k ON k.id=r.kind WHERE r.entry=? ORDER BY r.elo DESC", agent.pop("entry"))]
        types = [{"type_key": row["key"], "type": json.loads(row["name"]), "elo": row["elo"], "error": row["error"]} for row in store.all(
            "SELECT k.key, k.name, r.elo, r.error FROM kind_ratings r JOIN kinds k ON k.id=r.kind WHERE r.season=? ORDER BY r.elo DESC", season["id"])]
        void = [row["id"] for row in store.all("SELECT id FROM matches WHERE season=? AND status='void' ORDER BY id", season["id"])]
        seasons.append({"ladder": season["ladder"], "season": season["number"], "environment": season["environment"], "status": season["status"],
                        "first_edge": season["first_edge"], "agents": agents, "deck_types": types, "void": void})
    return {"written": time.time() if now is None else now, "seasons": seasons}


def put(path, data):
    """Whole or not at all."""
    draft = path.with_name(path.name + ".new")
    draft.write_bytes(data)
    os.replace(draft, path)


def dumps(lines):
    return "".join(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n" for line in lines).encode()


def pack(folder, target, lines, now, seen, only=None):
    """Replays of a folder, all or the named ones, and the labels of their games, as one file. seen: a time before
    the folder was looked at. The pack is dated so: a replay that comes later leaves the folder newer than its packs."""
    draft, listed = target.with_name(target.name + ".new"), tarfile.TarInfo(f"{folder.name}/labels.jsonl")
    listed.size, listed.mtime = len(lines), int(now)
    with tarfile.open(draft, "w:gz") as out:
        for path in sorted(folder.glob("*.yrp")):
            if only is None or path.name in only:
                out.add(path, f"{folder.name}/{path.name}")
        out.addfile(listed, io.BytesIO(lines))
    os.utime(draft, (seen, seen))
    os.replace(draft, target)


def members(packs):
    """The names of the replays in these packs."""
    found = set()
    for path in packs:
        with tarfile.open(path) as packed:
            found.update(name.rpartition("/")[2] for name in packed.getnames() if name.endswith(".yrp"))
    return found


def used(top):
    """Bytes and files under a directory."""
    sizes = [path.lstat().st_blocks * 512 for path in top.rglob("*") if path.is_file()] if top.is_dir() else []
    return sum(sizes), len(sizes)


def inodes(path):
    """How many files this disk can still take, and how many it can hold in all (0: it does not count them)."""
    disk = os.statvfs(path)
    return disk.f_favail, disk.f_files


def held(path):
    """{pack's name without .tar.gz: {digests the backup said it holds}}."""
    found = {}
    if path and Path(path).is_file():
        for line in Path(path).read_text(errors="replace").splitlines():
            said = re.fullmatch(r"(\d{4,}(?:-\d+)?) ([0-9a-f]{64})( \d+)?", line)
            if said:
                found.setdefault(said[1], set()).add(said[2])
    return found


def keep(data, store, limit=None, holds=None, now=None):
    """The night's work, see above. limit: bytes that replays and packs may take; without one nothing is removed for
    room. holds: the file in which the backup says what it holds. Returns what was done, a line each; raises Full if
    too much is left and the backup holds nothing more that could go."""
    now = time.time() if now is None else now
    loose, packs = Path(data) / "replays", Path(data) / "replay-archive"
    packs.mkdir(exist_ok=True)
    said, gone, backup = [], store.archived(), held(holds)
    sums = dict(reversed(line.split("  ", 1)) for line in (packs / "SHA256SUMS").read_text().splitlines()) if (packs / "SHA256SUMS").is_file() else {}
    here = {}  # folder: its packs that are on this machine: the one of the whole folder, then those of what came later, in their order
    for path in packs.iterdir():
        name = re.fullmatch(PACK, path.name)
        if name:
            here.setdefault(int(name[1]), []).append((int(name[2] or 0), path))
    here = {number: [path for _, path in sorted(found)] for number, found in here.items()}
    newest = store.one("SELECT MAX(id) AS n FROM matches")["n"] or 0
    for number, folder in sorted((int(path.name), path) for path in loose.iterdir() if path.is_dir() and re.fullmatch(r"\d{4,}", path.name)) if loose.is_dir() else []:
        whole, part, seen = packs / f"{folder.name}.tar.gz", packs / f"{folder.name}.part.tar.gz", time.time() - 1
        first = number * replays.FOLDER
        last = first + replays.FOLDER - 1
        if number not in gone and whole.name not in sums and not whole.exists():
            settled = newest > last and not store.one("SELECT 1 FROM matches WHERE id BETWEEN ? AND ? AND (status='playing' OR COALESCE(finished, created) > ?)",
                                                     first, last, now - SETTLED)
            pack(folder, whole if settled else part, dumps(labels(store, range(first, last + 1), now)), now, seen)
            if settled:
                part.unlink(missing_ok=True)
                here[number] = [whole]
                said.append(f"packed {folder.name}")
            continue
        packed = here.get(number, [])
        if packed and folder.stat().st_mtime <= max(path.stat().st_mtime for path in packed):
            continue  # nothing came since
        late = {path.name for path in folder.glob("*.yrp")} - members(packed)
        if late:
            # the next number after all there ever were: the list knows those that are gone, the disk those a night that broke off left out of it
            after = max((int(name[2]) for name in (re.fullmatch(PACK, known) for known in {*sums, *(path.name for path in packed)})
                         if name and int(name[1]) == number and name[2]), default=0)
            more = packs / f"{folder.name}-{after + 1}.tar.gz"
            lines = [line for line in labels(store, sorted({int(name.split("-")[0]) for name in late}), now) if line["file"] in late]
            pack(folder, more, dumps(lines), now, seen, late)
            sums[more.name] = hashlib.sha256(more.read_bytes()).hexdigest()
            here.setdefault(number, []).append(more)
            said.append(f"packed {more.name[:-len('.tar.gz')]}: {len(late)} replays that came after their folder was packed")
        elif packed:
            os.utime(packed[-1], (seen, seen))  # looked at, so that tomorrow it need not be
    put(packs / "ratings.json", json.dumps(ratings(store, now), ensure_ascii=False).encode())
    for path in (path for found in here.values() for path in found):
        if path.name not in sums:
            sums[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    put(packs / "SHA256SUMS", "".join(f"{digest}  {name}\n" for name, digest in sorted(sums.items())).encode())

    def backed(path):
        return sums[path.name] in backup.get(path.name[:-len(".tar.gz")], ())

    def clear(number):
        """Remove of a folder that is given up what the backup holds: those replays first, their packs last."""
        folder, safe = loose / replays.folder(number * replays.FOLDER), [path for path in here.get(number, []) if backed(path)]
        if folder.is_dir():
            inside = members(safe)
            for path in folder.glob("*.yrp"):
                if path.name in inside:
                    path.unlink()
            if not any(folder.iterdir()):
                folder.rmdir()  # else a replay is left that came late: its pack is made, and goes once the backup holds it
        for path in safe:
            path.unlink()
            here[number].remove(path)

    def weigh(number):
        """Bytes and files of a folder and its packs."""
        size, count = used(loose / replays.folder(number * replays.FOLDER))
        return size + sum(path.lstat().st_blocks * 512 for path in here.get(number, [])), count + len(here.get(number, []))

    for number in sorted(gone):  # what a removal left behind when it was stopped, and replays that came after it
        if here.get(number):
            clear(number)
    (size, count), (more, files) = used(loose), used(packs)
    size, count = size + more, count + files

    def full(removing):  # once removing has begun it goes on until there is room to spare
        if limit is None:
            return False
        free, most = inodes(packs)  # few files left counts only if replays are most of what the disk holds
        short = free < most * SPARE * (2 if removing else 1) and count * 2 > most - free
        return size > limit * (ROOM if removing else 1) or short

    if full(False):
        for number in sorted(here):
            if not full(True):
                break
            folder, packed = loose / replays.folder(number * replays.FOLDER), list(here[number])
            if number in gone or not packed or not all(backed(path) for path in packed):
                continue
            if folder.is_dir() and {path.name for path in folder.glob("*.yrp")} - members(packed):
                continue  # a replay that no pack has yet: tonight was too early for it
            before = weigh(number)
            store.archive(number, sums[packed[0].name], now)  # first: from here on the pages no longer offer these replays
            clear(number)
            size, count = size - before[0] + weigh(number)[0], count - before[1] + weigh(number)[1]
            said.append(f"removed {folder.name}: the backup holds it")
        if full(False):
            free, most = inodes(packs)
            raise Full(f"replays take {size / 2 ** 30:.2f} GB of the {limit / 2 ** 30:.2f} GB they may, the disk can take {free} more files of {most}, "
                       "and the backup holds no packed folder that could go", said)
    return said
