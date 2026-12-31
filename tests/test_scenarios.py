"""Examples must take the same two paths as a live decision."""
import json
import os
from pathlib import Path
import py_compile
import socket
import sqlite3
import struct
import subprocess
import sys
from types import SimpleNamespace as Obj

import pytest

import ladder_sdk as sdk
from ladder_sdk._client.netduel.board import SELECT_MESSAGES

ROOT = Path(__file__).resolve().parents[1]
AGENT = Obj(choose=lambda state: 0)


def test_independent_prompts_match_wire_replies_and_check_every_selector(monkeypatch):
    def fail(*args,**kwargs):
        pytest.fail("no connections or recorded games in scenario mode")
    monkeypatch.setattr(socket,"socket",fail)
    monkeypatch.setattr(socket,"getaddrinfo",fail)
    monkeypatch.setattr("ladder_sdk.checking.RECORDED",Obj(read_bytes=fail))
    starts = []
    high = sdk.check_scenarios(Obj(choose=AGENT.choose,new_game=starts.append,game_over=fail))
    rows = sdk.list_scenarios()
    assert len({case["name"] for case in rows}) == len(rows) == 34
    assert {r.msg for r in high.results} == set(SELECT_MESSAGES)
    assert [r.name for r in high.results] == [c["name"] for c in rows if not c["needs_cards"]]
    assert high.ok and high.passed == len(starts) == 33 and not high.failed
    assert high.interface == "choose"
    result = {r.name:r for r in high.results}
    assert result["empty-chain"].calls == 0 and result["empty-chain"].reply == "ffffffff"
    assert result["pick-two"].calls == 2 and result["pick-two"].reply == "020001"
    assert result["sum-exact"].reply == "020000"
    assert result["places"].calls == 2 and len(result["places"].reply) == 12
    assert json.loads(json.dumps(high.as_dict()))["seconds"] >= 0

    expected = iter(high.results)
    seen = []
    def open_seat(info):
        item = next(expected)
        assert len(info["main"]) == 40 and len(info["extra"]) == 15
        assert info["player"] == item.player == int(not info["goes_first"])
        def answer(messages):
            msg,body = messages[-1]
            assert msg == item.msg
            assert messages[0][0] == 4
            if msg == 16:
                assert body[3:11] == bytes(8)
            if item.name == "blind-search":
                assert [k for k,_ in messages[-4:]] == [31,50,32,13]
                assert messages[-3][1][:4] == bytes(4)
            seen.append(item.name)
            return bytes.fromhex(item.reply)
        return Obj(answer=answer)
    low = sdk.check_scenarios(Obj(open_seat=open_seat,choose=fail))
    assert low.ok and low.interface == "open_seat" and seen == list(result)
    assert all(r.calls == 1 and r.reply == result[r.name].reply for r in low.results)


def test_visibility_and_copy_identity():
    observed = []
    def choose(s):
        observed.append(([s.public_code(a) for a in s.actions],[a.spec for a in s.actions],s.reveals))
        return s.n-1
    report = sdk.check_scenarios(Obj(choose=choose),cases=["blind-hand","shown-hand","shuffled-hand",
        "shown-extra","banished","grave-copies","blind-search"])
    assert report.ok
    assert observed[0][0] == observed[2][0] == [0]*5
    assert all(observed[1][0]) and observed[2][2]
    assert len(set(observed[3][0])) == 5 and all(observed[3][0])
    assert observed[4][0][0] and observed[4][0][1] == 0
    assert len(set(observed[5][0])) == 1 and observed[5][1] == ["g1","g2"]
    assert report.results[5].reply == "0101"
    assert len(observed[6][2]) == 3 and all(c.location == 1 for c in observed[6][2])


def test_each_failure_has_a_diagnostic_and_later_cases_still_run():
    done = []
    def choose(state):
        done.append(state.msg)
        if state.msg == 14:
            state.actions.reverse()
        if state.msg == 13:
            raise SystemExit("private text")
        return False if state.msg == 12 else 0
    report = sdk.check_scenarios(Obj(choose=choose),cases=["options","yes-no","effect","main","options"])
    assert not report.ok and report.passed == 1 and report.failed == 3
    assert done == [14,13,12,11]
    assert [r.error["code"] for r in report.results[:-1]] == ["mutation","callback","index"]
    assert report.results[2].error["player"] == 0
    assert "private text" not in json.dumps(report.as_dict())
    bad = sdk.check_scenarios(Obj(open_seat=lambda info:Obj(answer=lambda m:b"")),cases="chain")
    assert bad.failed == 1 and bad.results[0].error["hook"] == "answer"
    assert bad.results[0].error["code"] == "response"
    assert bad.results[0].error["hint"] and bad.results[0].error["prompt"] == "MSG_SELECT_CHAIN"
    for names in ([],["does-not-exist"],[None]):
        with pytest.raises(sdk.CheckError) as exc:
            sdk.check_scenarios(AGENT,cases=names)
        assert exc.value.code == "case"


def test_catalogue_is_explicit_and_read_only(tmp_path):
    result = sdk.check_scenarios(AGENT,cases="catalogue").results[0]
    assert result.needs_cards and not result.ok and result.error["code"] == "catalogue"
    db = tmp_path/"cards.cdb"
    with pytest.raises(sdk.CheckError) as exc:
        sdk.check_scenarios(AGENT,cards=db)
    assert exc.value.code == "cards" and not db.exists()
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE datas(id, alias, setcode, type, level, atk, def, race, attribute);
        INSERT INTO datas VALUES (125,0,0,2,0,0,0,0,0),(126,0,0,1,3,0,0,1,1),(127,0,0,1,2,0,0,1,1);
        CREATE TABLE texts(id, name);
    """)
    conn.close()
    before = db.read_bytes()
    result = sdk.check_scenarios(AGENT,cases="catalogue",cards=db).results[0]
    assert result.ok and result.reply == struct.pack("<I",126).hex()
    assert db.read_bytes() == before


def cli(cwd,*args,lang="en",status=0):
    proc = subprocess.run([sys.executable,"-B","-m","ladder_sdk","check",*args],cwd=cwd,
        env=dict(os.environ,PYTHONPATH=str(ROOT),LADDER_LANG=lang,LADDER_URL="invalid-url"),
        text=True,capture_output=True)
    assert proc.returncode == status, (proc.stdout,proc.stderr)
    return proc


@pytest.mark.parametrize("lang,expected",[("zh","对方展示"),("ja","相手手札"),("en","revealed hand")])
def test_localised_listing_does_not_import_an_agent(tmp_path,lang,expected):
    report = cli(tmp_path,"--list-cases","--json","--agent","missing.py",lang=lang)
    assert len(json.loads(report.stdout)["cases"]) == 34
    assert expected in report.stdout


def test_cli_returns_one_machine_report_and_never_uses_the_server(tmp_path):
    agent = tmp_path/"bot.py"
    src = 'print("agent log")\ndef choose(s): return 9\n'
    agent.write_text(src)
    stamp = agent.stat().st_mtime_ns
    py_compile.compile(str(agent),doraise=True,invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    agent.write_text(src.replace("9","0"))
    os.utime(agent,ns=(stamp,stamp))
    proc = cli(tmp_path,"--agent",str(agent),"--scenarios","--server","invalid-url","--json")
    report = json.loads(proc.stdout)
    assert report["ok"] and report["passed"] == 33 and report["sample"] is None
    assert "agent log" in proc.stderr
    agent.write_text(src)
    proc = cli(tmp_path,"--json","--agent",str(agent),"--case","chain","--case","yes-no",status=1)
    report = json.loads(proc.stdout)
    assert not report["ok"] and report["failed"] == 2
    assert [row["name"] for row in report["results"]] == ["chain","yes-no"]
    assert report["results"][0]["error"]["code"] == "index"
    for args in (("--quick",),("--list-cases",),("--deck","missing.ydk")):
        failure = cli(tmp_path,"--json","--scenarios",*args,status=1)
        assert json.loads(failure.stdout)["code"] == "scenario_options"
    assert "shown-hand" in cli(tmp_path,"--case","shown-hand").stdout
    assert "empty-chain" in cli(tmp_path,"--list-cases").stdout
