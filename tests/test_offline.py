"""Exercise the public participant boundary without a server, key or CDB."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
from types import SimpleNamespace as Obj

import pytest

import ladder_sdk as sdk
from ladder_sdk._client.netduel import constants as C
from ladder_sdk._client.netduel.actions import SelectContext, parse_select
from ladder_sdk._client.netduel.board import SELECT_MESSAGES

ROOT = Path(__file__).resolve().parents[1]


def i32(n):
    return struct.pack("<i",n)


def test_offline_calls_use_both_openings_and_never_use_a_socket(monkeypatch):
    def fail(*args,**kwargs):
        pytest.fail("unexpected network access")
    monkeypatch.setattr(socket,"socket",fail)
    monkeypatch.setattr(socket,"getaddrinfo",fail)
    events,seen = [],set()
    def choose(s):
        assert s.player == s.our_player
        assert s.turn_player == s.board.turn_player
        assert 0 <= s.extra["round_index"] and s.n == len(s.actions)
        assert all(a.msg == s.msg and s.public_code(a) == s.public_code(i) for i,a in enumerate(s.actions))
        seen.add((s.player,s.turn,s.turn_player))
        return s.n-1
    agent = Obj(choose=choose,pick_deck=lambda names:0,pick_turn=lambda name:"first",
                new_game=lambda info:events.append(info),game_over=lambda result:events.append(result))
    fast = sdk.check_agent(agent)
    assert fast.players == [0,1] and fast.quick and not fast.completed
    assert fast.responses == sum(fast.prompts.values()) == 60
    assert fast.decisions and {t for _,t,_ in seen} <= {1,2}
    assert [x["goes_first"] for x in events] == [True,False]
    assert json.loads(json.dumps(fast.as_dict()))["ok"]
    seen.clear()
    events.clear()
    full = sdk.check_agent(agent,quick=False)
    assert full.completed == full.games == 4 and len(events) == 8
    assert full.responses == 2494 and full.decisions > fast.decisions
    assert any(t>2 for _,t,_ in seen)
    assert sum(x["decisions"] for x in events[1::2]) == full.decisions
    assert set(events[0]) == {"match","deck","game","goes_first"}
    assert set(events[1]) == {"winner","won","lp","our_player","win_reason","turns","decisions",
                              "auto_responses","forced_actions","seconds","went_first","error"}


class RawSeat:
    def __init__(self,info):
        self.ctx = SelectContext(our_player=info["player"],full_phase_menu=True,
                                 full_card_sort_menu=True,auto_end_phase_discard=False)

    def answer(self,messages):
        assert isinstance(messages,list)
        assert all(isinstance(msg,int) and isinstance(body,bytes) for msg,body in messages)
        assert not any(msg in (81,120) for msg,_ in messages)
        p = parse_select(*messages[-1],self.ctx)
        data = p.auto_response
        while data is None:
            data = p.selector.choose(0)
        return data


def test_raw_seat_has_precedence_and_the_full_wire_is_checked():
    seen = []
    def open_seat(info):
        assert set(info) == {"match","game","deck","goes_first","player","main","extra"}
        seen.append(info["player"])
        return RawSeat(info)
    report = sdk.check_agent(Obj(open_seat=open_seat,choose=lambda s:pytest.fail("wrong interface")),quick=False)
    assert report.interface == "open_seat" and seen == report.players
    assert report.decisions == report.responses == 2494


@pytest.mark.parametrize("value",[True,False,1.0,None,"0",-1,99999,[0]])
def test_bad_index_includes_current_prompt_and_original_range(value):
    with pytest.raises(sdk.CheckError) as caught:
        sdk.check_agent(Obj(choose=lambda s:value))
    err = caught.value
    assert err.code == "index" and err.hook == "choose"
    assert err.game == 1 and err.player == 0 and err.decision == 1
    assert err.packet > 0 and err.turn == 1 and err.round_index == 0
    assert err.as_dict()["prompt"].startswith("MSG_")
    assert "int 0.." in str(err) and "state.actions" in str(err)


@pytest.mark.parametrize("value",[0,b"",bytearray(4),bytes(1),bytes(10),bytes(256)])
def test_raw_replies_are_checked_before_the_recording_advances(value):
    with pytest.raises(sdk.CheckError) as caught:
        sdk.check_agent(Obj(open_seat=lambda info:Obj(answer=lambda packets:value)))
    e = caught.value
    assert e.code == "response" and e.hook == "answer" and e.decision == 1
    assert e.player == 0 and e.msg in SELECT_MESSAGES and e.expected and e.hint


@pytest.mark.parametrize("hooks,code",[
    ({}, "hook"), ({"choose":lambda:0},"signature"), ({"open_seat":lambda info:None},"hook"),
    ({"choose":lambda s:0,"game_over":lambda a,b:None},"signature"),
    ({"choose":lambda s:0,"pick_deck":lambda names:True},"deck"),
    ({"choose":lambda s:0,"pick_turn":lambda name:"random"},"turn"),
    ({"choose":lambda s:s.actions.reverse()},"mutation"),
    ({"choose":lambda s:setattr(s.actions[0],"code",-1)},"mutation"),
])
def test_contract_diagnostics(hooks,code):
    with pytest.raises(sdk.CheckError) as caught:
        sdk.check_agent(Obj(**hooks))
    assert caught.value.code == code


def test_agent_exception_reports_source_without_echoing_user_values():
    def choose(state):
        raise RuntimeError("private value")
    with pytest.raises(sdk.CheckError) as caught:
        sdk.check_agent(Obj(choose=choose))
    err = caught.value
    assert err.code == "callback" and __file__.split(os.sep)[-1] in err.hint
    assert "private value" not in json.dumps(err.as_dict()) and isinstance(err.__cause__,RuntimeError)


def test_full_check_reaches_errors_in_game_over():
    def done(result):
        raise ValueError()
    agent = Obj(choose=lambda s:0,game_over=done)
    assert sdk.check_agent(agent).quick
    with pytest.raises(sdk.CheckError) as caught:
        sdk.check_agent(agent,quick=False)
    assert caught.value.hook == "game_over" and caught.value.msg == C.MSG_WIN


def test_individual_question_validation_covers_every_selector():
    seen = set()
    def verify(n,body,valid,bad):
        seen.add(n)
        for value in valid:
            assert sdk.validate_response(n,body,value) is None
        for value in bad:
            with pytest.raises(sdk.CheckError) as caught:
                sdk.validate_response(n,body,value)
            assert caught.value.msg == n and caught.value.code=="response", (n,value)
    card = struct.pack("<I4B",10,0,2,0,1)
    second = struct.pack("<I4B",10,0,2,1,2)
    cancel = i32(-1)
    verify(10,bytes((0,0,0,1,1)),[i32(2),i32(3)],[i32(0),i32(1)])
    verify(11,bytes((0,0,0,0,0,0,0,1,1,1)),[i32(6),i32(7)],[i32(8),bytes(1)])
    verify(12,bytes(1)+card+i32(0),[i32(0),i32(1)],[cancel,i32(2)])
    verify(13,bytes(1)+i32(100),[i32(0),i32(1)],[bytes(1),i32(2)])
    verify(14,bytes((0,2))+i32(10)+i32(11),[i32(1)],[i32(2),i32(10)])
    verify(15,bytes((0,0,1,2,2))+card+second,[bytes([1,0]),bytes([2,1,0])],
           [bytes([1,2]),bytes([2,1,1]),bytes([1]),bytes([1,1,0]),cancel])
    verify(16,bytes(11),[cancel],[i32(0)])
    verify(16,bytes((0,1,1))+bytes(8)+bytes((0,1))+card+i32(0),[i32(0)],[cancel])
    verify(18,bytes((0,2))+i32(-4),[bytes([0,4,0,0,4,1])],[bytes([0,4,0,0,4,0]),bytes([0,4,1])])
    verify(19,bytes(1)+i32(99)+bytes([5]),[i32(1),i32(4)],[i32(0),i32(2),i32(5)])
    verify(20,bytes((0,1,2,1,2))+card+second,[bytes([1,1]),cancel],[bytes([1,0]),bytes([2,0,1])])
    sort = bytes([0,2])+card[:-1]+second[:-1]
    verify(21,sort,[bytes([1,0])],[bytes([0,0]),bytes([2,1])])
    verify(22,bytes.fromhex("000100020002")+card[:-1]+bytes([1,0])+second[:-1]+bytes([2,0]),
           [bytes([0,0,2,0]),bytes([1,0,1,0])],[bytes([2,0,0,0]),bytes([1,0])])
    body = bytes(2)+i32(5)+bytes((1,1,1))+card[:-1]+i32(2)+bytes([2])+card[:-1]+i32(3)+second[:-1]+i32(4)
    verify(23,body,[bytes([2,0,0])],[bytes([2,0,1]),bytes([1,0]),bytes([2,9,0])])
    verify(24,bytes((0,1))+i32(-2),[bytes([0,4,0])],[bytes([1,4,0]),bytes([0,4,1])])
    verify(25,sort,[bytes([0,1]),bytes([255])],[bytes([0,0]),bytes([1])])
    verify(26,bytes((0,1,0,1,2,1))+card+bytes([1])+second,[bytes([1,1]),cancel],[bytes([1,2]),bytes([0])])
    verify(132,bytes([0]),[i32(1),i32(3)],[i32(0),i32(4)])
    verify(140,bytes((0,2))+i32(7),[i32(3),i32(6)],[i32(1),i32(7),i32(9)])
    verify(141,bytes((0,1))+i32(5),[i32(1),i32(4)],[i32(0),i32(3)])
    verify(142,bytes((0,2))+i32(55)+i32(0x40000100),[i32(55)],[i32(0),i32(56)])
    verify(143,bytes((0,2))+i32(10)+i32(90),[i32(1)],[i32(90),i32(2)])
    assert seen == set(SELECT_MESSAGES)


def test_card_catalogue_error_describes_the_local_input(tmp_path):
    body = bytes((0,1))+i32(1)
    with pytest.raises(sdk.CheckError,match="cards.cdb"):
        sdk.validate_response(142,body,i32(15))
    with pytest.raises(sdk.CheckError,match="cards.cdb"):
        sdk.check_agent(Obj(choose=lambda s:0),cards=tmp_path/"absent.cdb")


def test_raw_question_checks_the_wire_even_when_a_label_cannot_be_decoded():
    sdk.validate_response(13,bytes(5),i32(1))
    sdk.validate_response(14,bytes([0,1])+i32(10015),i32(0))
    for bad in (bytes(4),bytes(6),bytes([2])+i32(100)):
        with pytest.raises(sdk.CheckError) as caught:
            sdk.validate_response(13,bad,i32(1))
        assert caught.value.code == "question"


def test_explicit_agent_cannot_fall_back_to_a_different_file(tmp_path):
    def check(path):
        return subprocess.run([sys.executable,"-B","-m","ladder_sdk","check","--offline","--quick",
                               "--agent",str(path),"--json"],cwd=ROOT,capture_output=True,text=True)
    p = tmp_path/"example_agent.py"
    missing = check(p)
    assert missing.returncode == 1 and json.loads(missing.stdout)["code"] == "import"
    p.write_text("def choose(s): return -1")
    assert json.loads(check(p).stdout)["code"] == "index"
    q = tmp_path/"json.py"
    q.write_text("def choose(s): return 0")
    assert json.loads(check(q).stdout)["ok"]
    p = tmp_path/"model.2.py"
    p.write_text("def choose(s): return True")
    assert json.loads(check(p).stdout)["code"] == "index"


def test_cli_offline_ignores_network_config_and_emits_one_json_result(tmp_path):
    module = tmp_path/"sample_policy.py"
    def run(implementation, *options):
        module.write_text("print('agent log')\n"+implementation)
        return subprocess.run([sys.executable,"-B","-m","ladder_sdk","check","--offline","--quick",
                               "--agent",str(module),"--json",*options],cwd=ROOT,capture_output=True,text=True,
                              env=dict(os.environ,LADDER_LANG="en",LADDER_URL="http://127.0.0.1:1",
                                       LADDER_CACHE=str(tmp_path/"cache")))
    result = run("def choose(state): return 0\n","--server","http://127.0.0.1:1")
    assert result.returncode == 0 and "agent log" in result.stderr
    data = json.loads(result.stdout)
    assert data["ok"] and data["responses"]==60 and not (tmp_path/"cache").exists()
    result = run("def choose(state): return '0'\n")
    data = json.loads(result.stdout)
    assert result.returncode==1 and not data["ok"] and data["code"]=="index"
    assert "Traceback" not in result.stderr and data["msg"] in SELECT_MESSAGES
    result = run("def choose(state): return 0\n","--deck","x.ydk")
    assert result.returncode and json.loads(result.stdout)["code"] == "offline_deck"
