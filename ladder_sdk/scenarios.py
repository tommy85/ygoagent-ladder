"""Feed independent prompts through the online Match and agent callbacks."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import time

from ._fixtures import deck, fixtures
from .checking import _Probe
from .text import say
from .validation import CheckError, _NAMES, _pool


def _description(case):
    return dict(name=case.name,title=case.title,msg=case.msg,prompt=_NAMES[case.msg],
                player=case.player,needs_cards=case.needs_cards)


def list_scenarios():
    """Return case metadata in stable execution order, including optional catalogue checks."""
    return [_description(case) for case in fixtures()]


@dataclass
class ScenarioResult:
    name: str
    title: str
    msg: int
    prompt: str
    player: int
    needs_cards: bool
    calls: int = 0
    reply: str | None = None
    error: dict | None = None

    @property
    def ok(self):
        return self.error is None

    def as_dict(self):
        return dict(ok=self.ok,**asdict(self))


@dataclass
class ScenarioReport:
    interface: str
    results: list[ScenarioResult]
    seconds: float

    @property
    def passed(self):
        return sum(item.ok for item in self.results)

    @property
    def failed(self):
        return len(self.results) - self.passed

    @property
    def ok(self):
        return bool(self.results) and self.failed == 0

    def as_dict(self):
        return dict(ok=self.ok,interface=self.interface,passed=self.passed,failed=self.failed,
                    seconds=self.seconds,results=[item.as_dict() for item in self.results])


def _select(cases,with_cards):
    available = {case.name:case for case in fixtures()}
    if cases is None:
        return [case for case in available.values() if with_cards or not case.needs_cards]
    names = [cases] if isinstance(cases,str) else list(cases)
    if not names or any(not isinstance(name,str) or name not in available for name in names):
        raise CheckError("case",say("运行 check --list-cases 查看场景名。请至少指定一个有效的名称。",
                                    "Run check --list-cases and specify one or more valid names.",
                                    "check --list-cases で確認し、有効な名前を 1 つ以上指定してください。"),
                         hook="--case")
    return [available[name] for name in dict.fromkeys(names)]


def check_scenarios(agent, *, cases=None, cards=None):
    """Run all self-contained cases or the named subset, independently of recorded games.

    On a per-case error continue with a fresh Match and return that case's
    CheckError.as_dict(). The agent module itself is loaded only once.
    Invalid global arguments or hooks raise CheckError before any case runs.
    """
    chosen = _select(cases,cards is not None)
    pool = _pool(cards)
    initial = _Probe(agent,False,pool)
    results = []
    start = time.monotonic()
    for i,case in enumerate(chosen,1):
        probe = initial if i == 1 else _Probe(agent,False,pool)
        row = ScenarioResult(**_description(case))
        try:
            if case.needs_cards and pool is None:
                raise CheckError("catalogue",say("该场景需要本地卡表。加 --cards cards.cdb 或改用 announce-card。",
                                                "Supply --cards cards.cdb for this case or run announce-card instead.",
                                                "このケースには --cards cards.cdb が必要です。代わりに announce-card も使えます。"),
                                 hook="cards",msg=case.msg)
            packets = (bytes([msg])+body for msg,body in case.packets())
            probe.run(packets,i,case.player,deck(),"scenario",False)
            if probe.report.board_warnings or probe.report.responses != 1 or probe.last_reply is None:
                raise ValueError("inconsistent SDK fixture")
            row.reply = probe.last_reply.hex()
        except (Exception,SystemExit) as exc:
            if isinstance(exc,CheckError):
                error = exc
            else:
                error = CheckError("fixture",say("请检查 SDK 和卡表版本，并附带场景名反馈问题。",
                                                  "Check SDK and catalogue versions and report the case name.",
                                                  "SDK とカード情報を確認し、ケース名を添えて報告してください。"),
                                   hook="SDK",actual=type(exc).__name__)
            probe.annotate(error)
            row.error = error.as_dict()
        row.calls = probe.calls
        results.append(row)
    return ScenarioReport(initial.report.interface,results,time.monotonic()-start)
