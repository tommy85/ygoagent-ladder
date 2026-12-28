"""Only exact matches for already released, playable cards may use temporary scripts."""
import json
import sqlite3

import pytest

from tools.released_scripts import DATA, TEXT, mappings


SCRIPT = b"-- example\nlocal s,id,o=GetID()\nfunction s.initial_effect(c) end\n"


def database(path, rows):
    con = sqlite3.connect(path)
    try:
        con.execute("CREATE TABLE datas (id INTEGER PRIMARY KEY, " + ",".join(DATA) + ")")
        con.execute("CREATE TABLE texts (id INTEGER PRIMARY KEY, name, " + ",".join(TEXT) + ")")
        for code, name, edited in rows:
            data = dict.fromkeys(DATA, 0)
            data.update(ot=1, type=33, level=4)
            text = dict.fromkeys(TEXT, "")
            text.update(desc="The same published effect.", str1="First prompt")
            for key, value in edited.items():
                (data if key in data else text)[key] = value
            for table, fields in (("datas", [code, *data.values()]), ("texts", [code, name, *text.values()])):
                con.execute(f"INSERT INTO {table} VALUES (" + ",".join("?" for _ in fields) + ")", fields)
        con.commit()
    finally:
        con.close()


def candidates(root, *, change=None, pool=(17,), source=SCRIPT, staged=None, new=(), old=(), native=False):
    scripts = root / "merged"
    scripts.mkdir()
    pre = root / "pre"
    (pre / "script").mkdir(parents=True)
    name = "c100020001.lua"
    (pre / "script" / name).write_bytes(source)
    (scripts / name).write_bytes(staged if staged is not None else source)
    if native:
        (scripts / "c17.lua").write_bytes(b"already available")
    cards, environment = root / "cards.cdb", root / "env.json"
    database(cards, [(17, "released", {}), *old])
    database(pre / "set.cdb", [(100020001, "alternate local title", change or {}), *new])
    environment.write_text(json.dumps(dict(schema="agent_ladder_environment/2", pool=pool)))
    return list(mappings(cards, scripts, pre, [environment]))


def test_matches_exact_effect_and_rules_even_when_translated_title_changed(tmp_path):
    assert candidates(tmp_path) == [(100020001, 17)]
    assert not (tmp_path / "merged/c17.lua").exists()


@pytest.mark.parametrize("change", [
    {"level": 3}, {"alias": 1}, {"ot": 3}, {"setcode": 42}, {"desc": "Other effect."}, {"str1": "Other prompt"},
    {"str16": "extra line"}, {"desc": None}, {"type": 1}, {"category": 120}, {"def": 300}, {"atk": 0.5},
])
def test_rule_prompt_or_effect_mismatch(tmp_path, change):
    assert candidates(tmp_path, change=change) == []


@pytest.mark.parametrize("options", [
    dict(pool=[100020001]), dict(pool=[]), dict(native=True), dict(staged=SCRIPT + b"\n"),
    dict(source=b"function c100020001.initial_effect(c) end"), dict(source=SCRIPT + b"return 100020001"),
    dict(source=b"--[[\nlocal s,id,o=GetID()\n]]\n"), dict(source=b"--[=[\n" + SCRIPT + b"]=]"),
    dict(source=b"-- no script\n"),
    dict(source=SCRIPT + b"aux.Stringid(100020005,0)"), dict(source=SCRIPT + b"return 0x5f62f20"),
    dict(new=[(100020002, "same rules", {})]), dict(old=[(18, "another", {})]),
])
def test_does_not_expand_a_pool_overwrite_or_guess(tmp_path, options):
    assert candidates(tmp_path, **options) == []


@pytest.mark.parametrize("change", [{"str4": "different"}, {"alias": 999}, {"desc": None}, {"atk": 0.5}, None])
def test_conflicting_declarations_of_a_temporary_number_are_ambiguous(tmp_path, change):
    assert candidates(tmp_path) == [(100020001, 17)]
    path = tmp_path / "pre/conflict.cdb"
    database(path, [(100020001, "new", change or {})])
    if change is None:
        con = sqlite3.connect(path)
        con.execute("DELETE FROM texts")
        con.commit()
        con.close()
    assert not list(mappings(tmp_path / "cards.cdb", tmp_path / "merged", tmp_path / "pre", [tmp_path / "env.json"]))
