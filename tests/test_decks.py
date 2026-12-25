from dataclasses import replace
import json
from pathlib import Path
import re
import sqlite3
import struct

import pytest

from ladder_server import decks, kinds, pairing, replays


@pytest.fixture
def cards(tmp_path):
    path = tmp_path / "cards.cdb"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE datas(id, ot, alias, setcode, type, atk, def, level, race, attribute, category)")
        db.execute("CREATE TABLE texts(id, name)")
        for code in range(1, 31):
            db.execute("INSERT INTO datas(id, ot, alias, setcode, type, atk) VALUES(?,3,0,?,?,?)", (code, 7, 0x21, 100 * code))
        db.execute("INSERT INTO datas(id, ot, alias, setcode, type, atk) VALUES(100,3,0,7,33,100)")
        db.execute("INSERT INTO datas(id, ot, alias, setcode, type, atk) VALUES(101,3,100,7,33,100)")  # another artwork of card 100
        db.execute("INSERT INTO datas(id, ot, alias, setcode, type, atk) VALUES(200,3,0,9,?,5000)", (0x41,))  # fusion
        for code, alias in ((115, 100), (120, 100), (300, 20), (301, 300), (310, 2), (320, 21), (330, 22), (5405694, 0), (5405695, 5405694)):
            db.execute("INSERT INTO datas(id, ot, alias, setcode, type, atk) VALUES(?,3,?,7,33,100)", (code, alias))
        db.executemany("INSERT INTO texts VALUES(?,?)", [(i, f"card {i}") for i in (*range(1, 31), 100, 101, 115, 120, 200, 300, 301, 310, 320, 330, 5405694, 5405695)])
    return decks.load_cards(path)


@pytest.fixture
def environment(tmp_path):
    path = tmp_path / "e.json"
    path.write_text(json.dumps({"schema": "agent_ladder_environment/2", "id": "t", "ladder": "md", "label": "MD", "list_name": "l",
                                "effective": "2026-12-04", "pool": [*range(1, 30), 100, 200, 300, 310, 330, 5405695], "limits": {"2": 1, "3": 0, "300": 1},
                                "no_script": [22, 310]}))
    return decks.load_environment(path)


def deck(main, extra=()):
    return {"main": list(main), "extra": list(extra), "side": []}


LEGAL = [c for c in range(4, 18) for _ in range(3)][:40]


def test_legal_deck_and_icon(cards, environment):
    legal = deck(LEGAL, [200])
    assert decks.check(legal, environment, cards) == []
    assert decks.representative(legal, cards) == 17  # strongest of the most common series, not the fusion: for a deck without a type


@pytest.mark.parametrize("change, word", [
    (deck(LEGAL[:39]), "40 到 60"), (deck(LEGAL + [2, 2]), "最多 1 张"), (deck(LEGAL + [3]), "最多 0 张"),
    (deck(LEGAL + [30]), "卡池"), (deck(LEGAL + [999]), "没有 999"), (deck(LEGAL + [200]), "放错"),
    (deck(LEGAL, [4]), "放错"), (deck(LEGAL + [100, 100, 101, 101]), "card 100（100）放了 4 张"), (deck(LEGAL, [200] * 16), "最多 15 张"),
])
def test_illegal_decks(cards, environment, change, word):
    problems = decks.check(change, environment, cards)
    assert any(word in zh and en.isascii() and ja not in (zh, en) for zh, en, ja in problems)


def test_cards_of_one_name_are_three_together_and_each_has_its_own_limit(cards, environment, tmp_path):
    # 300 has the name of 20 by rule and is limited to one; 301 is another artwork of 300; 310 has the name of 2, which is limited
    assert [(cards[c].own, cards[c].base) for c in (20, 101, 300, 301, 5405695)] == [(20, 20), (100, 100), (300, 20), (300, 20), (5405695, 5405694)]
    # another artwork is up to 19 away, as 黑魔术师 has them; 20 away is a card of its own with that name
    assert [(cards[c].own, cards[c].base) for c in (115, 120)] == [(100, 100), (120, 100)]
    legal = [c for c in range(4, 17) for _ in range(3)]  # 39 cards
    zh = lambda *more: [problem[0] for problem in decks.check(deck(legal + list(more)), environment, cards)]
    assert zh(300, 20, 20) == [] and zh(20, 20, 20) == [] and zh(301, 20) == []  # the limit of 300 is not one of 20
    assert zh(300, 300) == ["card 300（300）放了 2 张，最多 1 张"] == zh(300, 301)  # an artwork is the same card
    assert zh(300, 20, 20, 20) == ["和card 20同名的卡一共放了 4 张（card 300（300）1 张、card 20（20）3 张），同名卡合计最多 3 张"]
    assert zh(20, 20, 20, 20) == ["card 20（20）放了 4 张，最多 3 张"]  # one card: said once
    both = decks.check(deck(legal + [300, 300, 20, 20]), environment, cards)
    assert [en for _, en, _ in both] == ["2 copies of card 300, the limit is 1", "4 cards with the name of card 20 (2 of 300, 2 of 20), at most 3 of one name together"]
    assert both[1][2] == "カード 20 と同名のカードが合計 4 枚あります（300 が 2 枚、20 が 2 枚）。同名カードは合計 3 枚までです"
    # the pool and the scripts are about each card too
    assert "卡池" in zh(320)[0] and "card 320" in zh(320)[0]  # 21 is in the pool, 320 with its name is not
    assert zh(5405695) == [] and "卡池" in zh(5405694)[0]  # near its alias, and yet a card of its own
    assert "脚本" in zh(310)[0] and zh(2) == [] and "最多 1 张" in zh(2, 2)[0]  # 310 waits for its script; the limit of 2 is not its own
    assert zh(330) == [] and "脚本" in zh(22)[0]  # 22 waits for its script; 330 with its name has its own
    assert zh(100, 115, 101) == [] and zh(100, 100, 115, 101) == ["card 100（100）放了 4 张，最多 3 张"]
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"schema": "agent_ladder_environment/1", "id": "t", "ladder": "md", "label": "MD", "list_name": "l",
                               "effective": "2026-12-04", "pool": [1], "limits": {}}))
    with pytest.raises(ValueError, match="build it again"):  # it merged the cards of a name
        decks.load_environment(old)


def test_ydk():
    text = "\ufeff#created by x\n#main\n1\n2\n#extra\n200\n!side\n"
    assert decks.parse_ydk(text) == {"main": [1, 2], "extra": [200], "side": []}
    with pytest.raises(decks.Refused):
        decks.parse_ydk("#main\nabc")
    assert decks.digest(deck([1, 2])) == decks.digest(deck([2, 1])) != decks.digest(deck([1], [2]))
    assert [decks.turn_of(text) for text in (text, "\ufeff#turn:second\n#main\n1", "#main\r\n1\r\n# turn: x\r\n#Turn : FIRST\r\n")] == ["first", "second", "first"]
    for wrong in ("#turn:", "#turn:2"):
        with pytest.raises(decks.Refused):
            decks.turn_of(wrong)


def test_kinds(cards, tmp_path):
    name = lambda text: {"zh": text, "en": text, "ja": text}
    (tmp_path / "themes.json").write_text(json.dumps({"themes": [
        {"id": "beasts", "name": name("Beasts"), "cards": [5, 6, 101], "need": 2, "series": ["7"]},
        {"id": "ritual", "name": name("Ritual"), "cards": [8, 9], "need": 1}]}))
    (tmp_path / "series.json").write_text(json.dumps({"7": ["七", "Seven", "7"], "9": ["九", "Nine", "9"]}))
    rules = kinds.Kinds(tmp_path / "themes.json", tmp_path / "changed.json", tmp_path / "series.json", cards)
    classify = lambda *main: rules.classify(deck(main))[1]["en"]
    assert classify(*[10] * 3, *[11] * 3) == "Seven"
    assert classify(5, 5, 10, 10, 11) == "Seven"  # two copies are one card
    assert classify(5, 6, 10, 10, 11) == "Beasts"
    assert classify(5, 101) == "Beasts"  # an alternate artwork is the same card
    assert classify(5, 6, 8) == "Beasts + Ritual"
    assert rules.classify(deck([5, 6, 8]))[1]["zh"] == "BeastsRitual"
    assert classify(10, 11) == "Other"


def test_kinds_of_series(cards, tmp_path):
    name = lambda text: {"zh": text, "en": text, "ja": text}
    for code, series in ((20, 7), (21, 9), (22, 11), (23, 12)):
        cards[code] = replace(cards[10], code=code, own=code, base=code, series=(series,))
    (tmp_path / "series.json").write_text(json.dumps({f"{n:x}": [f"S{n}"] * 3 for n in (7, 9, 11, 12)}))

    def rules(**more):
        (tmp_path / "themes.json").write_text(json.dumps({"themes": [
            {"id": "both", "name": name("Both"), "series": ["b", "c"], "copies": 6},
            {"id": "late", "name": name("Late"), "cards": [5], "need": 1, "last": True}], **more}))
        return kinds.Kinds(tmp_path / "themes.json", tmp_path / "changed.json", tmp_path / "series.json", cards)

    plain = rules()
    classify = lambda rules, *main: rules.classify(deck(main))[1]["en"]
    more, fewer = [20] * 9 + [21] * 8, [20] * 8 + [21] * 9
    assert plain.classify(deck(more))[0] == plain.classify(deck(fewer))[0] == "7+9"  # one type, whichever is more
    assert classify(plain, *[22] * 3, *[23] * 3) == "Both"  # the series count together
    assert classify(plain, 5) == "Late" and classify(plain, 5, *more) == "S7 + S9"
    before = plain.fingerprint()
    assert before == rules().fingerprint()
    changed = rules(ignore=["7"], engines=["9"], names={"9": ["九", "Nine", "9"]})
    assert before != changed.fingerprint()
    assert classify(changed, *[20] * 9) == "Other"
    assert classify(changed, *[21] * 9) == "Nine" and classify(changed, *[21] * 9, *[22] * 6) == "Both"
    assert classify(changed, *[21] * 9, 5) == "Late"


def test_a_type_is_shown_with_one_card_whichever_deck_comes(cards, tmp_path):
    name = lambda text: {"zh": text, "en": text, "ja": text}
    cards[40] = replace(cards[10], code=40, own=40, base=40, series=(0x1009, 9))  # of a part of series 9
    cards[41] = replace(cards[10], code=41, own=41, base=41, series=(11,))
    cards[42] = replace(cards[10], code=42, own=42, base=42, series=(11,), type=decks.MONSTER | decks.TOKEN, attack=9999)  # no card of a deck
    (tmp_path / "series.json").write_text(json.dumps({code: [text] * 3 for code, text in (("7", "Seven"), ("9", "Nine"), ("1009", "Part"), ("b", "Eleven"))}))
    (tmp_path / "icons.json").write_text(json.dumps({  # as tools/build_icons.py leaves it; 404 and 999 are cards that the database does not have
        "themes": {"ritual": 9, "beasts": 999}, "series": {"9": 200, "b": 404}, "names": {"ritualbeasts": 30, "plainrituals": 29}}))

    def rules(**more):
        (tmp_path / "themes.json").write_text(json.dumps({"themes": [
            {"id": "beasts", "name": name("Beasts"), "cards": [5, 6, 101], "need": 2, "series": ["7"]},
            {"id": "ritual", "name": name("Ritual"), "cards": [8, 9], "need": 1},
            {"id": "plain", "name": name("Plain"), "series": ["b"], "copies": 3}], **more}))
        return kinds.Kinds(tmp_path / "themes.json", tmp_path / "changed.json", tmp_path / "series.json", cards)

    plain = rules()
    icon = lambda rules, *main: rules.classify(deck(main))[2]
    assert icon(plain, 5, 6, 10) == icon(plain, 6, 101, 12) == 5  # the first core card, whichever of them the deck holds
    assert icon(plain, 8) == 9  # the card of the deck type of this name elsewhere
    assert icon(plain, 5, 6, 8) == 30  # and of the two together, in whichever order they are named there
    assert icon(plain, 8, *[41] * 3) == 29 and icon(plain, 5, 6, *[41] * 3) == 41  # "Plain Rituals" there; else the card of the last theme
    assert icon(plain, *[10] * 3, *[11] * 3) == icon(plain, *[1] * 3, *[2] * 3) == 30  # a series: its strongest monster, not the deck's
    assert plain.classify(deck([40] * 5))[0] == "1009" and icon(plain, *[40] * 5) == 200  # a part of a series: the card of the whole
    assert icon(plain, *[41] * 5) == 41  # the card named for it is not in the database
    assert plain.classify(deck([200]))[::2] == ("other", kinds.OTHER)
    before, partner = plain.fingerprint(), (plain.of(deck([8]), "Burn", "Bot"), plain.of(deck([8]), "Renamed", "Bot", "sparring:bot burn"))
    # a deck of a sparring partner is a type of its own, shown with the card of the type it would have
    assert partner == (("sparring:bot burn", name("Bot Burn"), 9), ("sparring:bot burn", None, 9))
    own = rules(icons={"beasts": 6, "beasts+ritual": 8, "7": 12, "other": 3, "plain": 404})
    assert own.fingerprint() != before
    assert [icon(own, 5, 6, 10), icon(own, 5, 6, 8), icon(own, *[10] * 6), icon(own, 200), icon(own, *[41] * 5)] == [6, 8, 12, 3, 41]
    assert own.of(deck([200, 4]), "Odd", "Bot")[2] == 200  # a partner's deck without a type: a card of its own, not the one of all such decks
    loose = rules(icons={"ritual + beasts": 8, "07": 12, "B": 7})  # keys as a type's key writes them: themes in order, series without zeros
    assert [icon(loose, 5, 6, 8), icon(loose, *[10] * 6), icon(loose, *[41] * 5)] == [8, 12, 41]  # Plain is a theme: the series' card is not its own
    # no theme, no number, no series that has a name; no key of a type; no card
    for wrong in ({"nothing": 8}, {"beasts+zz": 8}, {"c": 8}, {"other+7": 8}, {"beasts+beasts": 8}, {"beasts": None}, {"beasts": [8]}, {"beasts": "x"}, {"beasts": True}, [8]):
        loaded = rules(icons=wrong, ignore=["9"])
        assert icon(loaded, 5, 6, 10) == 5 and loaded.ignore == {9}  # at the start such a line is left out, and the rest of the file is used
        with pytest.raises(decks.Refused) as told:
            rules().change(json.dumps({"themes": [{"id": "beasts", "name": name("Beasts"), "cards": [5, 6], "need": 2}], "icons": wrong}))
        assert "icons" in told.value.text["en"] and "invalid literal" not in told.value.text["en"]  # says which line, not how it was read
    assert icon(rules(icons={"beasts": "6"}), 5, 6, 10) == 6  # a card as text is the card
    with pytest.raises(decks.Refused):  # an administrator is told of a card that does not exist
        own.change(json.dumps({"themes": [{"id": "beasts", "name": name("Beasts"), "cards": [5, 6], "need": 2}], "icons": {"beasts": 404}}))
    (tmp_path / "icons.json").write_text(json.dumps({"themes": {"ritual": 8}}))
    assert rules().fingerprint() != before and icon(rules(), 8) == 8  # other cards: the decks are sorted again
    (tmp_path / "icons.json").write_text("not json")
    assert icon(rules(), 8) == 8 and icon(rules(), 5, 6, 10) == 5  # the rules alone: the first core cards
    (tmp_path / "changed.json").unlink(missing_ok=True)
    for never in ({"id": "odd", "name": name("Odd"), "need": -1},  # a theme that nothing could ever show
                  {"id": "odd", "name": name("Odd"), "cards": [5], "need": -1, "series": ["7"], "copies": 3},  # and ones that every deck would be
                  {"id": "odd", "name": name("Odd"), "cards": [5], "need": 1, "series": ["7"], "copies": -1},
                  {"id": "other", "name": name("Odd"), "cards": [5], "need": 1}):  # the key of the decks without a type
        with pytest.raises(decks.Refused):
            plain.change(json.dumps({"themes": [never]}))


def test_a_database_without_a_card_of_the_rules_does_not_stop_the_service(cards, tmp_path, caplog):
    name = {"zh": "x", "en": "Beasts", "ja": "x"}
    text = json.dumps({"themes": [{"id": "beasts", "name": name, "cards": [404, 5], "need": 1}]})
    (tmp_path / "themes.json").write_text(text)
    (tmp_path / "series.json").write_text("{}")
    changed = tmp_path / "changed.json"
    load = lambda: kinds.Kinds(tmp_path / "themes.json", changed, tmp_path / "series.json", cards)
    assert load().classify(deck([5]))[0] == "beasts"
    with pytest.raises(decks.Refused):  # but an administrator is told
        load().change(text)
    assert not changed.exists()
    changed.write_text("not json")
    assert load().classify(deck([5]))[0] == "beasts"
    changed.write_bytes(b'{"themes": [\xff]}')  # written by hand, and no UTF-8
    assert load().classify(deck([5]))[0] == "beasts" and load().fingerprint() == load().fingerprint()
    caplog.clear()
    hand = load()
    assert "\ufffd" in hand.text() and hand.text() == hand.text()
    assert sum("no UTF-8" in record.getMessage() for record in caplog.records) == 1  # said, and once
    changed.unlink()
    rules = load()
    for never in ('{"themes": [], "note": "\ud800"}', '{"themes": ' + "[" * 200000 + "]" * 200000 + "}"):  # cannot be written; nested too deep to read
        with pytest.raises(decks.Refused):
            rules.change(never)
        assert not changed.exists() and rules.classify(deck([5]))[0] == "beasts"  # and the rules in use stay
    for half in ('"id": "be\\ud800"', '"id": "beasts", "note": 1'):  # written as an escape, half a pair passes as text and could not be stored
        escaped = '{"themes": [{%s, "name": {"zh": "x", "en": "Six\\ud800", "ja": "x"}, "cards": [5], "need": 1}]}' % half
        with pytest.raises(decks.Refused):
            rules.change(escaped)
        assert not changed.exists() and rules.classify(deck([5]))[0] == "beasts"
    with pytest.raises(decks.Refused):
        rules.change('{"themes": [], "names": {"7": ["x", "Seven\\ud800", "x"]}}')
    assert decks.representative(deck([404, 405]), cards) == 404


def test_replay_decks():
    body = bytes(80) + struct.pack("<4I", 8000, 5, 1, 0)
    for main, extra in (([1, 2], [3]), ([4], [])):
        body += struct.pack(f"<I{len(main)}I", len(main), *main) + struct.pack(f"<I{len(extra)}I", len(extra), *extra)
    head = b"yrp1" + struct.pack("<7I", 0x1362, 0, 0, len(body), 0, 0, 0)
    assert replays.decks(head + body) == [([1, 2], [3]), ([4], [])]
    for bad in (b"", head, head + body[:100], b"zip " + head[4:] + body):
        with pytest.raises(ValueError):
            replays.decks(bad)


def test_the_thinking_time_is_the_same_wherever_it_is_written():
    root = Path(__file__).resolve().parents[1]
    seconds = re.search(r"^Environment=PVP_TIME_LIMIT_SECONDS=(\d+)$", (root / "deploy/agent-ladder-gateway.service").read_text(), re.M).group(1)
    assert 1 <= int(seconds) <= 999  # what a room of the engine takes
    for name, words in (("docs/design.md", f"每回合思考时间共 {seconds} 秒"), ("ladder_sdk/README.md", f"每回合思考时间共 {seconds} 秒"),
                        ("ladder_sdk/README.en.md", f"{seconds} seconds of thinking time per turn"), ("ladder_sdk/README.ja.md", f"1 ターン {seconds} 秒")):
        assert words in (root / name).read_text(encoding="utf-8"), name
    assert "PVP_TIME_LIMIT_SECONDS" in (root / "patches/gateway-turn-time.patch").read_text()


def test_pairing():
    import random
    rng = random.Random(0)
    def w(slot, entry, account, elo=1500, games=0, internal=False, load=0):
        return pairing.Waiting(slot, entry, account, internal, elo, games, load)
    spar = pairing.Waiting("spar", 9, 9, False, 1500, 0, sparring=True)
    late = pairing.Waiting("late", 1, 1, False, 1500, 5, waited=pairing.PATIENCE)
    assert pairing.choose([w("x", 1, 1), spar], {}, rng) is None  # another participant may still come
    patient = pairing.Waiting("late", 1, 1, False, 1500, 5, waited=pairing.PATIENCE, patience=pairing.SECOND)
    assert pairing.choose([patient, spar], {}, rng) is None
    assert pairing.choose([late, spar], {}, rng) == ("late", "spar") and pairing.choose([spar, spar], {}, rng) is None
    alone = pairing.Waiting("alone", 1, 1, False, 1500, 5, waited=10 * pairing.SECOND, wish="never")  # it asked for participants only
    assert pairing.choose([alone, spar], {}, rng) is None and set(pairing.choose([alone, spar, w("y", 2, 2)], {}, rng)) == {"alone", "y"}
    # when rooms are short, the accounts that play the fewest matches come first, on both sides of a match
    light, heavy, middle = (pairing.Waiting(name, entry, entry, False, 1500, games, held=held) for name, entry, games, held in (
        ("light", 11, 50, 0), ("heavy", 12, 0, 3), ("middle", 13, 10, 1)))
    assert all(set(pairing.choose([heavy, middle, light], {}, rng, tight=True)) == {"light", "middle"} for _ in range(20))
    assert any("heavy" in pairing.choose([heavy, middle, light], {}, rng) for _ in range(20))  # with rooms for all, the fewest games as before
    twins = [pairing.Waiting(name, entry, 20, True, 1500, 0, left=left) for name, entry, left in (("one", 21, 1), ("two", 22, 1))]
    assert pairing.choose(twins, {}, rng) is None  # two agents of one account: the match would be one more than it may play
    assert set(pairing.choose([pairing.Waiting(w.slot, w.entry, 20, True, 1500, 0, left=2) for w in twins], {}, rng)) == {"one", "two"}
    keen = pairing.Waiting("keen", 3, 3, False, 1500, 0, wish="only")  # it asked for the partner only, and need not wait for it
    assert pairing.choose([keen, spar], {}, rng) == ("keen", "spar") and pairing.choose([keen, w("y", 2, 2)], {}, rng) is None
    assert pairing.choose([keen, alone], {}, rng) is None and set(pairing.choose([keen, w("x", 1, 1), w("y", 2, 2), spar], {}, rng)) == {"x", "y"}
    assert {pairing.choose([keen, late, spar], {}, rng) for _ in range(20)} == {("late", "spar")}  # who found nobody comes before it
    assert {frozenset(pairing.choose([late, spar, w("y", 2, 2)], {}, rng)) for _ in range(50)} == {frozenset(("late", "y"))}
    assert pairing.choose([], {}, rng) is None
    assert pairing.choose([w("x", 1, 1), w("y", 1, 1)], {}, rng) is None  # the same agent twice
    assert pairing.choose([w("x", 1, 1), w("y", 2, 1)], {}, rng) is None  # one account
    assert set(pairing.choose([w("x", 1, 1, internal=True), w("y", 2, 1, internal=True)], {}, rng)) == {"x", "y"}
    people = [w("new", 1, 1, games=0), w("near", 2, 2, 1510, 50), w("far", 3, 3, 2100, 50)]
    picks = [pairing.choose(people, {}, rng) for _ in range(2000)]
    assert all(p[0] == "new" for p in picks)
    near = sum(p[1] == "near" for p in picks)
    assert 1700 < near < 2000  # mostly close, sometimes far
    # an agent holds out for a while for whom it has met less of late than those who wait
    assert pairing.shuns([2] * 10, {2, 3}, 0) == {2} and pairing.shuns([2, 2, 3, 2], {2, 3}, 0) == set()  # 3 more matches, not 2
    assert pairing.shuns([2, 2, 2, 4, 4, 4, 5], {2, 3, 4, 5}, 0) == {2, 4}
    assert pairing.shuns([2] * 10, {2, 3}, pairing.FAIR) == set()  # it has waited long enough
    assert pairing.shuns([2] * 10, {2}, 0) == set() and pairing.shuns([], set(), 0) == set()  # nobody else is there
    assert pairing.shuns([2] * 10, {2, 3}, 0, {3}) == set() and pairing.shuns([2] * 6 + [3], {2, 3, 4}, 0, {2}) == {2}  # whom it is playing, it need not wait for
    shy = pairing.Waiting("shy", 1, 1, False, 1500, 0, waited=10 * pairing.SECOND, shuns=frozenset({2}))
    assert pairing.choose([shy, w("y", 2, 2), spar], {}, rng) is None  # neither the one it shuns, nor the partner in its place
    assert pairing.choose([w("y", 2, 2), spar, shy], {}, rng) is None  # whichever of the two comes first
    assert {frozenset(pairing.choose([shy, w("y", 2, 2), w("z", 3, 3)], {}, rng)) for _ in range(50)} == {frozenset(("shy", "z")), frozenset(("y", "z"))}
