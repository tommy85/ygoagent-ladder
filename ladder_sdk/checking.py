"""Offline agent contract checks over the bundled single-seat recordings."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
import gzip
import inspect
import json
import operator
from pathlib import Path
import time
import traceback
from types import SimpleNamespace

from ._client.netduel import constants as C, protocol as P
from ._client.netduel.board import SELECT_MESSAGES
from .duel import Match
from .observation import public_message
from .text import say
from .validation import CheckError, _pool, _received, validate_response

RECORDED = Path(__file__).with_name("recorded.json.gz")


@dataclass
class CheckReport:
    interface: str
    quick: bool
    games: int = 0
    completed: int = 0
    decisions: int = 0
    responses: int = 0
    seconds: float = 0.0
    prompts: dict[int,int] = field(default_factory=dict)
    players: list[int] = field(default_factory=list)
    board_warnings: int = 0

    def as_dict(self):
        return dict(ok=True,**asdict(self))


def _invoke(hook, func, arg):
    try:
        return func(arg)
    except (Exception,SystemExit) as exc:
        site = traceback.extract_tb(exc.__traceback__)[-1]
        at = f"{Path(site.filename).name}:{site.lineno}"
        if isinstance(exc, AttributeError) and exc.name and exc.name.isidentifier():
            at += f" ({exc.name})"
        raise CheckError("callback",say(f"请检查 {at}，对照 API.md 中 {hook} 的参数和字段。",
                                        f"Inspect {at} and the arguments and fields of {hook} in API.en.md.",
                                        f"{at} と API.ja.md の {hook} の引数と項目を確認してください。"),
                         hook=hook,actual=type(exc).__name__) from exc


def _check_hook(name, func):
    if not callable(func):
        raise CheckError("hook",say("请实现可调用的接口函数。","Implement the hook as a callable.",
                                   "呼び出し可能な関数を実装してください。"),
                         hook=name,expected=f"{name}(…)",actual=_received(func))
    try:
        signature = inspect.signature(func)
    except (ValueError,TypeError):
        return  # Native callables may have no Python signature.
    try:
        signature.bind(None)
    except TypeError as exc:
        raise CheckError("signature",say("请让这个函数接受一个位置参数。","Accept one positional argument.",
                                         "位置引数を 1 つ受け取るようにしてください。"),
                         hook=name,expected=f"{name}(…)") from exc


def _pick(module):
    pick = getattr(module,"pick_deck",None)
    if pick is not None:
        answer = _invoke("pick_deck",pick,["recorded"])
        try:
            index = None if isinstance(answer,bool) else operator.index(answer)
        except TypeError:
            index = None
        if index != 0:
            raise CheckError("deck",say("请返回 names 的有效下标。离线测试只提供一副卡组。",
                                        "Return a valid index into names. The offline fixture offers one deck.",
                                        "names の添字を返してください。オフラインではデッキは 1 つです。"),
                             hook="pick_deck",expected="0",actual=_received(answer))
    turn = getattr(module,"pick_turn",None)
    if turn is not None:
        answer = _invoke("pick_turn",turn,"recorded")
        if answer is not None and (not isinstance(answer,str) or answer not in ("first","second")):
            raise CheckError("turn",say("请返回小写的先后攻选择或 None。",
                                        "Return the lowercase turn preference or None.",
                                        "小文字で先攻・後攻を指定するか None を返してください。"),
                             hook="pick_turn",expected="'first' | 'second' | None",actual=_received(answer))


class _Probe:
    """Observe the normal SDK callbacks. Keep the original sample order even if the agent plays differently."""

    def __init__(self,module,quick,cards):
        self.module,self.cards = module,cards
        self.low = getattr(module,"open_seat",None) is not None
        self.report = CheckReport("open_seat" if self.low else "choose",quick)
        self.game = self.player = self.turn = self.packet = self.msg = self.round = self.step = None
        self.prompt_counts = Counter()
        self.last_reply = None
        self.calls = 0
        self.agent = SimpleNamespace()
        for hook in ("pick_deck","pick_turn","new_game","game_over",self.report.interface):
            func = getattr(module,hook,None)
            if func is not None or hook == self.report.interface:
                _check_hook(hook,func)
        for hook in ("new_game","game_over"):
            func = getattr(module,hook,None)
            if func is not None:
                setattr(self.agent,hook,lambda value,h=hook,f=func:_invoke(h,f,value))
        if self.low:
            self.agent.open_seat = self.open_seat
        else:
            self.agent.choose = self.choose

    def annotate(self,error):
        error.game,error.player,error.turn = self.game,self.player,self.turn
        error.packet,error.round_index,error.decision = self.packet,self.round,self.step
        if error.msg is None:
            error.msg = self.msg

    def open_seat(self, info):
        seat = _invoke("open_seat",self.module.open_seat,info)
        method = getattr(seat,"answer",None)
        _check_hook("answer",method)

        def answer(messages):
            self.step = self.report.decisions+1
            if not messages or messages[-1] != public_message(self.msg,self.body):
                raise CheckError("batch",say("请检查录制消息的分组。","Check the recorded message grouping.",
                                            "記録されたメッセージの区切りを確認してください。"),hook="SDK")
            self.calls += 1
            response = _invoke("answer",method,messages)
            validate_response(self.msg,self.body,response,cards=self.cards)
            self.report.decisions += 1
            return response
        return SimpleNamespace(answer=answer)

    def choose(self,state):
        self.round = state.extra["round_index"]
        self.step = self.report.decisions+1
        if (state.msg != self.msg or state.player != self.player or state.our_player != self.player
                or state.n < 1 or state.turn_player != state.board.turn_player):
            raise CheckError("state",say("请检查单席录像与 SDK 版本。","Check the single-seat recording and SDK version.",
                                        "自席の記録と SDK のバージョンを確認してください。"),hook="SDK")
        before = [(id(a),vars(a).copy()) for a in state.actions]
        self.calls += 1
        choice = _invoke("choose",self.module.choose,state)
        if (type(state.actions) is not list or len(state.actions)!=len(before)
                or any(id(a)!=key or vars(a)!=fields for a,(key,fields) in zip(state.actions,before))):
            raise CheckError("mutation",say("请复制候选后再排序或屏蔽，返回原列表的下标。",
                                            "Sort or mask a copy and return the original menu index.",
                                            "候補のコピーを並べ替え、元の一覧の添字を返してください。"),hook="choose")
        if type(choice) is not int or not 0 <= choice < len(before):
            raise CheckError("index",say("请返回本轮 state.actions 的从零开始的 Python int 下标。模型标量先用 int() 转换。",
                                         "Return a zero-based Python int into this round's state.actions. Convert model scalars with int().",
                                         "この段階の state.actions に対する 0 始まりの Python int を返してください。スカラーは int() で変換します。"),
                             hook="choose",expected=f"int 0..{len(before)-1}",actual=_received(choice))
        self.report.decisions += 1
        return choice

    def send(self,op,data):
        if op != P.CTOS.RESPONSE or self.msg not in SELECT_MESSAGES or self.sent:
            raise CheckError("wire",say("每个询问只应产生一条回复。","Check for duplicate or unexpected replies.",
                                        "質問への応答は 1 件だけです。"),hook="SDK")
        if not self.low:
            validate_response(self.msg,self.body,data,cards=self.cards)
        self.sent = True
        self.last_reply = data
        self.report.responses += 1
        self.prompt_counts[self.msg] += 1

    def close(self):
        pass

    def replay(self,game,number):
        packets = (bytes.fromhex(packet) for packet in game["messages"])
        self.run(packets,number,int(not game["goes_first"]),game["deck"],"recorded",not self.report.quick)

    def run(self,packets,number,player,deck,name,require_result):
        self.game,self.player,self.turn = number,player,0
        self.packet = self.msg = self.round = self.step = None
        assignment = dict(id=number,host="",port=0,code="",games=1,played=0,goes_first=player==0,
                          deck=dict(deck,name=name))
        match = Match(assignment,self.agent,self.cards,"check")
        match.running,match.stream,match.client.stream = False,self,self
        self.report.games += 1
        self.report.players.append(self.player)
        for i,data in enumerate(packets,1):
            if self.report.quick and data[0] == C.MSG_NEW_TURN and self.turn == 2:
                break  # Two whole turns of the recording, with no fabricated result.
            self.packet,self.msg,self.body = i,data[0],data[1:]
            self.round = self.step = None
            self.sent = False
            self.turn += self.msg == C.MSG_NEW_TURN
            match._receive(P.STOC.GAME_MSG,data)
            if self.msg in SELECT_MESSAGES and not self.sent:
                raise CheckError("wire",say("询问未返回回复。","A prompt produced no response.",
                                            "質問への応答がありません。"),hook=self.report.interface)
        if match.played:
            self.report.completed += 1
        elif require_result:
            raise CheckError("recording",say("内置录像缺少终局。请重新安装 SDK。","Missing result. Reinstall the SDK.",
                                              "記録に終局がありません。SDK を再インストールしてください。"),hook="SDK")
        self.report.board_warnings += len(match.client.board_problems)


def check_agent(agent, *, cards=None, quick=True):
    """Check a module or an object with the same callbacks as an online agent.

    No account, server, or external card database is required for the
    bundled games. quick=True checks both opening seats through turn two.
    quick=False additionally reaches game_over in every complete game.
    """
    if type(quick) is not bool:
        raise TypeError("quick must be bool")
    probe = _Probe(agent,quick,_pool(cards))
    start = time.monotonic()
    try:
        _pick(agent)
        games = json.loads(gzip.decompress(RECORDED.read_bytes()))
        for number,game in enumerate(games,1):
            if quick and int(not game["goes_first"]) in probe.report.players:
                continue
            probe.replay(game,number)
            if quick and len(probe.report.players) == 2:
                break
        if not probe.report.decisions or set(probe.report.players)!={0,1}:
            raise CheckError("recording",say("内置录像不完整，请重新安装 SDK。",
                                              "The bundled games are incomplete. Reinstall the SDK.",
                                              "記録が不完全です。SDK を再インストールしてください。"),hook="SDK")
    except CheckError as error:
        probe.annotate(error)
        raise
    except Exception as exc:
        error = CheckError("recording",say("请检查 SDK 文件和本地卡表。可省略 --cards 使用内置录像。",
                                            "Check the SDK installation or local catalogue. Omit --cards for the built-in games.",
                                            "SDK またはカードデータを確認してください。付属の記録なら --cards を省略できます。"),
                           actual=type(exc).__name__,hook="SDK")
        probe.annotate(error)
        raise error from exc
    probe.report.seconds = time.monotonic()-start
    probe.report.prompts = dict(sorted(probe.prompt_counts.items()))
    return probe.report


def replay_recorded(module, cards=None):
    """Backward-compatible full check, returning (policy calls, total seconds)."""
    report = check_agent(module,cards=cards,quick=False)
    return report.decisions,report.seconds
