"""Replays for keeping: labels, packs for the backup, and what goes when the disk fills."""

import hashlib
import io
import json
import tarfile
import zipfile

import pytest

from ladder_server import app as service
from ladder_server import archive, replays
from test_service import GOOD, MAIN, scenario, world  # noqa: F401


async def played(t, a, b, winner="a"):
    one, _ = await t.pair(a, b)
    for number in (1, 2):
        await t.event(one["id"], number, winner, GOOD)
    return one["id"]


def sums(data):
    return dict(reversed(line.split("  ")) for line in (data / "replay-archive/SHA256SUMS").read_text().splitlines())


def packs(data, of="*"):
    return sorted(path.name for path in (data / "replay-archive").glob(of + ".tar.gz"))


def test_each_replay_has_a_label_and_a_full_folder_is_packed(world, monkeypatch):
    monkeypatch.setattr(replays, "FOLDER", 2)  # matches 0 and 1 share a folder, 2 and 3 the next

    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        first, second = await played(t, a, b), await played(t, b, a, "b")
        assert (first, second) == (1, 2) and t.ladder.replay_path(1, 1).parent.name == "0000" and t.ladder.replay_path(2, 1).parent.name == "0001"
        data = t.path / "data"
        now = t.store.match(second)["finished"]
        assert archive.keep(data, t.store, now=now + archive.SETTLED - 60) == []  # the first folder's last match is not a day old
        with tarfile.open(data / "replay-archive/0000.part.tar.gz") as pack:
            lines = [json.loads(line) for line in pack.extractfile("0000/labels.jsonl").read().decode().splitlines()]
        assert sorted(path.name for path in (data / "replays/0000").iterdir()) == ["1-1.yrp", "1-2.yrp"]  # the labels are in the pack only
        one = lines[0]
        assert [(line["match"], line["game"], line["file"]) for line in lines] == [(1, 1, "1-1.yrp"), (1, 2, "1-2.yrp")]
        assert one["ladder"] == "md" and one["season"] == 1 and one["status"] == "done" and one["rated"] and one["first"] == "a" and one["winner"] == "a" and one["turns"] == 4
        assert one["sha256"] == t.store.one("SELECT replay_sha256 AS s FROM games WHERE match=1 AND number=1")["s"] and one["bytes"] == len(GOOD)
        winner, loser = (one[side] for side in "ab")
        assert winner["agent"] in "AB" and winner["version"] == "1" and winner["player"] == "acc " + winner["agent"] and not winner["sparring"]
        assert winner["deck"]["main"] == MAIN and winner["deck"]["extra"] == [] and winner["deck"]["type"]["en"] == "One" and winner["deck"]["name"].startswith("deck ")
        assert sorted(winner["deck"]) == ["digest", "extra", "main", "name", "type", "type_key"]
        assert winner["elo_before"] == 1500 and winner["elo_after"] > 1500 > loser["elo_after"]
        # the ratings as they are when the labels are written: after the second match, which the other one won
        entry = lambda name: t.store.one("SELECT e.elo, e.games FROM entries e JOIN agents g ON g.id=e.agent WHERE g.name=?", name)
        assert winner["season_elo"] == entry(winner["agent"])["elo"] and winner["season_games"] == 4
        assert winner["deck_elo"] is not None and winner["deck_type_elo"] is not None and "member" not in json.dumps(lines)
        assert sorted(path.name for path in (data / "replay-archive").iterdir()) == ["0000.part.tar.gz", "0001.part.tar.gz", "SHA256SUMS", "ratings.json"]
        season = json.loads((data / "replay-archive/ratings.json").read_text())["seasons"][0]
        assert season["ladder"] == "md" and {x["agent"] for x in season["agents"]} == {"A", "B"} and season["agents"][0]["decks"][0]["type"]["en"] == "One"
        assert season["deck_types"][0]["type_key"] and season["void"] == [] and (data / "replay-archive/SHA256SUMS").read_text() == ""

        assert archive.keep(data, t.store, now=now + archive.SETTLED + 60) == ["packed 0000"]  # the newest folder goes on filling
        assert sorted(path.name for path in (data / "replay-archive").iterdir()) == ["0000.tar.gz", "0001.part.tar.gz", "SHA256SUMS", "ratings.json"]
        with tarfile.open(data / "replay-archive/0000.tar.gz") as pack:
            assert pack.getnames() == ["0000/1-1.yrp", "0000/1-2.yrp", "0000/labels.jsonl"] and pack.extractfile("0000/1-1.yrp").read() == GOOD
        listed = (data / "replay-archive/SHA256SUMS").read_text().split()
        assert listed[1] == "0000.tar.gz" and len(listed[0]) == 64
        before = (data / "replay-archive/0000.tar.gz").read_bytes()
        assert archive.keep(data, t.store, now=now + 9 * archive.SETTLED) == [] and (data / "replay-archive/0000.tar.gz").read_bytes() == before

        # the zip of replays carries the labels of all that is in it in one file, also when it is packed in several goes
        for batch in (200, 1):
            monkeypatch.setattr(service, "BATCH", batch)
            answer = await t.client.get("/api/ladders/md/replays.zip")
            with zipfile.ZipFile(io.BytesIO(await answer.read())) as packed:
                assert packed.namelist() == ["README.txt", "2-1.yrp", "2-2.yrp", "1-1.yrp", "1-2.yrp", "labels.jsonl"] and packed.testzip() is None
                listed = [json.loads(line) for line in packed.read("labels.jsonl").decode().splitlines()]
                assert [line["file"] for line in listed] == ["2-1.yrp", "2-2.yrp", "1-1.yrp", "1-2.yrp"] and listed[0]["b"]["deck"]["main"] == MAIN
                about = packed.read("README.txt").decode()
                assert all(about.count(f"\n{field} ") == 3 and field in listed[0] for field in ("first", "winner", "loser", "reason", "rated"))

        # a match that is declared void keeps its replays; its lines say so, and so does the night's list for the packs that are made
        assert archive.labels(t.store, [first])[0]["a"]["elo_before"] == 1500
        t.store.annul(first)
        void = archive.labels(t.store, [first])
        assert [(line["status"], line["void_reason"], line["a"]["elo_before"], line["b"]["elo_after"]) for line in void] == [("void", "admin", None, None)] * 2
        archive.keep(data, t.store, now=now + 9 * archive.SETTLED)
        assert json.loads((data / "replay-archive/ratings.json").read_text())["seasons"][0]["void"] == [first]
    scenario(world, body)


def test_a_label_says_who_lost_and_how(world):
    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        ways = [(1, "a", "b", "lp"), (0, "b", "a", "surrender"), (3, "a", "b", "timeout"), (2, "b", "a", "deckout"), (0x10, "a", "b", "effect"), (1, "draw", None, "lp")]
        for at in range(0, len(ways), 2):
            match = (await t.pair(a, b))[0]["id"]
            for number, (code, winner, _, _) in enumerate(ways[at:at + 2], 1):
                await t.event(match, number, winner, GOOD, reason=code)
        said = [(line["winner"], line["loser"], line["reason"]) for line in archive.labels(t.store, range(1, 9))]
        assert said == [way[1:] for way in ways] and all(reason in archive.ABOUT for _, _, reason in said)
    scenario(world, body)


def test_a_folder_goes_only_when_the_disk_is_full_and_the_backup_holds_it(world, monkeypatch):
    monkeypatch.setattr(replays, "FOLDER", 2)

    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        for _ in range(3):
            await played(t, a, b)  # matches 1, 2, 3: folders 0000 and 0001
        await played(t, a, b)  # match 4 begins folder 0002
        data, holds = t.path / "data", t.path / "holds"
        late = t.store.match(4)["finished"] + archive.SETTLED + 60
        assert archive.keep(data, t.store, now=late) == ["packed 0000", "packed 0001"]
        assert archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late) == []  # room enough: nothing goes
        with pytest.raises(archive.Full, match="the backup holds no packed folder") as full:
            archive.keep(data, t.store, limit=1, holds=holds, now=late)  # full, but nothing is held
        assert full.value.said == [] and t.store.archived() == set()
        holds.write_text(f"0000 {'0' * 64} 1\nnot a line\n0001 {sums(data)['0001.tar.gz']} 2\n")  # of 0000 the backup has something else
        files = archive.used(data / "replays")[1] + archive.used(data / "replay-archive")[1]
        monkeypatch.setattr(archive, "inodes", lambda path: (1, 10 ** 6))  # the disk has few files left, but not because of replays
        assert archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late) == [] and t.store.archived() == set()
        monkeypatch.setattr(archive, "inodes", lambda path: (1, files + 2))  # because of them: as if the limit were passed
        with pytest.raises(archive.Full) as full:
            archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late)  # 0001 went, and still there are too few
        assert full.value.said == ["removed 0001: the backup holds it"]
        monkeypatch.setattr(archive, "inodes", lambda path: (10 ** 6, 2 * 10 ** 6))
        assert t.store.archived() == {1} and not (data / "replays/0001").exists() and not (data / "replay-archive/0001.tar.gz").exists()
        assert (data / "replays/0000/1-1.yrp").is_file() and (data / "replay-archive/0000.tar.gz").is_file() and (data / "replays/0002/4-1.yrp").is_file()
        games = {match["id"]: match["games"] for match in (await t.get("/api/ladders/md/matches"))["matches"]}
        assert [(g["replay"], g["archived"]) for g in games[2]] == [(False, True)] * 2 and [(g["replay"], g["archived"]) for g in games[1]] == [(True, False)] * 2
        gone = await t.client.get("/api/replays/2-1.yrp")
        assert gone.status == 404 and "archived" in (await gone.json())["error"]["en"]
        assert (await t.client.get("/api/replays/1-1.yrp")).status == 200
        with zipfile.ZipFile(io.BytesIO(await (await t.client.get("/api/ladders/md/replays.zip")).read())) as packed:
            assert sorted(packed.namelist()) == ["1-1.yrp", "1-2.yrp", "4-1.yrp", "4-2.yrp", "README.txt", "labels.jsonl"]
            assert {json.loads(line)["match"] for line in packed.read("labels.jsonl").decode().splitlines()} == {1, 4}
        assert "0001.tar.gz" in sums(data)  # the list remembers what was packed
        assert archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late + 60) == []  # and a folder that went is not made again

        # the gateway sends a replay of that folder once more: the backup has it, and it is not kept here again
        assert (await t.event(2, 1, "a", GOOD, event_id="again")).status == 200 and not (data / "replays/0001").exists()
        # a replay that was never here comes after its folder went: it gets a pack, and goes once the backup holds that
        (data / "replays/0001").mkdir()
        (data / "replays/0001/3-2.yrp").write_bytes(GOOD)
        assert archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late + 120) == ["packed 0001-1: 1 replays that came after their folder was packed"]
        assert archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late + 180) == [] and (data / "replays/0001/3-2.yrp").is_file()
        with holds.open("a") as out:
            out.write(f"0001-1 {sums(data)['0001-1.tar.gz']} 3\n")
        assert archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late + 240) == []
        assert not (data / "replays/0001").exists() and packs(data, "0001*") == [] and "0001-1.tar.gz" in sums(data)
    scenario(world, body)


def test_a_replay_that_comes_after_its_folder_was_packed_reaches_the_backup_before_the_folder_goes(world, monkeypatch):
    monkeypatch.setattr(replays, "FOLDER", 2)

    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        one, _ = await t.pair(a, b)
        await t.event(one["id"], 1, "a", GOOD)
        await t.event(one["id"], 2, "a")  # the result of the second game, without its replay
        await played(t, a, b)  # match 2 begins the next folder
        data, holds = t.path / "data", t.path / "holds"
        late = t.store.match(2)["finished"] + archive.SETTLED + 60
        assert archive.keep(data, t.store, now=late) == ["packed 0000"]
        whole = (data / "replay-archive/0000.tar.gz").read_bytes()
        assert (await t.event(one["id"], 2, "a", GOOD, event_id="late")).status == 200 and (data / "replays/0000/1-2.yrp").is_file()
        holds.write_text(f"0000 {sums(data)['0000.tar.gz']}\n")
        with pytest.raises(archive.Full) as full:  # the backup holds the folder's pack, but not this replay: the folder stays
            archive.keep(data, t.store, limit=1, holds=holds, now=late)
        assert full.value.said == ["packed 0000-1: 1 replays that came after their folder was packed"] and t.store.archived() == set()
        assert (data / "replay-archive/0000.tar.gz").read_bytes() == whole and sorted(path.name for path in (data / "replays/0000").iterdir()) == ["1-1.yrp", "1-2.yrp"]
        with tarfile.open(data / "replay-archive/0000-1.tar.gz") as pack:
            assert pack.getnames() == ["0000/1-2.yrp", "0000/labels.jsonl"]
            assert [json.loads(line)["file"] for line in pack.extractfile("0000/labels.jsonl").read().decode().splitlines()] == ["1-2.yrp"]
        with pytest.raises(archive.Full) as full:  # the next night: nothing new, and the new pack is not held yet
            archive.keep(data, t.store, limit=1, holds=holds, now=late)
        assert full.value.said == [] and packs(data, "0000*") == ["0000-1.tar.gz", "0000.tar.gz"] and t.store.archived() == set()
        # a night that broke off before it wrote its list, and then one more replay: the pack that is there is not written over
        first, listed = (data / "replay-archive/0000-1.tar.gz").read_bytes(), data / "replay-archive/SHA256SUMS"
        listed.write_text("".join(line for line in listed.read_text().splitlines(True) if "0000-1" not in line))
        (data / "replays/0000/1-9.yrp").write_bytes(GOOD)
        with pytest.raises(archive.Full) as full:
            archive.keep(data, t.store, limit=1, holds=holds, now=late)
        assert full.value.said == ["packed 0000-2: 1 replays that came after their folder was packed"]
        assert (data / "replay-archive/0000-1.tar.gz").read_bytes() == first and {"0000-1.tar.gz", "0000-2.tar.gz"} <= sums(data).keys()
        with holds.open("a") as out:
            out.write(f"0000-1 {sums(data)['0000-1.tar.gz']}\n0000-2 {sums(data)['0000-2.tar.gz']}\n")
        with pytest.raises(archive.Full) as full:  # now all of it is held
            archive.keep(data, t.store, limit=1, holds=holds, now=late)
        assert full.value.said == ["removed 0000: the backup holds it"] and t.store.archived() == {0}
        assert not (data / "replays/0000").exists() and packs(data, "0000*") == []
        assert t.store.one("SELECT sha256 FROM archived WHERE folder=0")["sha256"] == hashlib.sha256(whole).hexdigest()  # of the folder's own pack
    scenario(world, body)


def test_a_removal_that_was_stopped_is_finished_the_next_night(world, monkeypatch):
    monkeypatch.setattr(replays, "FOLDER", 2)

    async def body(t):
        a, b = await t.agent("A"), await t.agent("B")
        await played(t, a, b)
        await played(t, a, b)
        data, holds = t.path / "data", t.path / "holds"
        late = t.store.match(2)["finished"] + archive.SETTLED + 60
        assert archive.keep(data, t.store, now=late) == ["packed 0000"]
        holds.write_text(f"0000 {sums(data)['0000.tar.gz']}\n")
        t.store.archive(0, sums(data)["0000.tar.gz"], late)  # as if it had stopped right after writing this down
        assert (data / "replays/0000/1-1.yrp").is_file() and (await t.client.get("/api/replays/1-1.yrp")).status == 404
        assert archive.keep(data, t.store, limit=2 ** 40, holds=holds, now=late) == []  # there is room, and still it is finished
        assert not (data / "replays/0000").exists() and packs(data, "0000*") == []
    scenario(world, body)
