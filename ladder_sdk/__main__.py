"""python -m ladder_sdk register | check | play"""

import argparse
import contextlib
import hashlib
import importlib
import importlib.util
import json
import operator
import os
from pathlib import Path
from types import SimpleNamespace
import random
import signal
import sys
import threading
import time
import traceback

from . import __version__
from .lobby import Lobby, LobbyError
from .slots import claim
from .text import LANGUAGE, say

SERVER = os.environ.get("LADDER_URL", "")
CACHE = Path(os.environ.get("LADDER_CACHE", Path.home() / ".cache" / "ladder_sdk"))
LEAVE = 10  # seconds that leaving waits for the agent to come back from the step it is working on


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


def read_decks(paths):
    decks = []
    for path in map(Path, paths):
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as problem:
            raise SystemExit(say(f"读不了卡组文件 {path}：{problem}", f"cannot read the deck {path}: {problem}", f"デッキ {path} を読めません：{problem}"))
        icon = next((int(line.split(":", 1)[1]) for line in text.splitlines()
                     if line.lower().startswith("#icon:") and line.split(":", 1)[1].strip().isdigit()), None)
        name = next((line.split(":", 1)[1].strip() for line in text.splitlines() if line.lower().startswith("#name:")), path.stem)
        decks.append({"name": name, "ydk": text, "icon": icon})
    return decks


class AgentImportError(SystemExit):
    """A safe diagnostic from the SDK, distinct from an agent calling sys.exit()."""


def load(name):
    """name: a module, or the path of a Python file."""
    path = Path(name)
    explicit = path.suffix == ".py"
    folder, module = (path.resolve().parent, path.stem) if explicit else (os.getcwd(), name)
    if explicit and not path.is_file():
        raise AgentImportError(say(f"找不到 --agent 文件 {name}。",f"No such --agent file {name}.",
                                   f"--agent のファイル {name} が見つかりません。"))
    sys.path.insert(0, str(folder))
    wanted = module
    try:
        if explicit:
            # An already imported module or a file in the current
            # directory with the same stem is not the requested agent.
            key = "_ladder_agent_"+hashlib.sha256(os.fsencode(path.resolve())).hexdigest()
            spec = importlib.util.spec_from_file_location(key,path.resolve())
            if spec is None or spec.loader is None:
                raise ImportError("invalid Python module path")
            module = importlib.util.module_from_spec(spec)
            sys.modules[key] = module
            try:
                # A same-size edit inside the same second can leave a timestamp
                # pyc looking current. An explicit path always means that source.
                source = path.resolve()
                exec(compile(source.read_bytes(),str(source),"exec",dont_inherit=True),module.__dict__)
            except BaseException:
                sys.modules.pop(key,None)
                raise
        else:
            module = importlib.import_module(module)
    except ModuleNotFoundError as problem:
        if explicit or problem.name != wanted:  # something the agent itself imports
            raise
        raise AgentImportError(say(f"{folder} 里没有 {wanted}.py。--agent 写你的模块名，先试跑可以用自带的 example_agent",
                             f"there is no {wanted}.py in {folder}. --agent names your module; example_agent comes with the SDK",
                             f"{folder} に {wanted}.py がありません。--agent には自分のモジュール名を書きます。example_agent は付属しています")) from None
    if not callable(getattr(module, "choose", None)) and not callable(getattr(module, "open_seat", None)):
        raise AgentImportError(say(f"请在 {name} 中实现 choose(state) 或 open_seat(info)。",
                                   f"Define choose(state) or open_seat(info) in {name}.",
                                   f"{name} に choose(state) または open_seat(info) を実装してください。"))
    return module


def second(deck):
    """What to say of a deck whose file has #turn:second. A server before 1.8 does not tell."""
    return say("（选后攻）", " (chooses to go second)", "（後攻を選択）") if deck.get("turn") == "second" else ""


class Picker:
    """What to offer for the next match: the deck of the agent's pick_deck, else each in turn, and whether to go first
    or second with it: what the agent's pick_turn says, else the deck's file."""

    def __init__(self, module, decks):
        self.module, self.decks, self.count, self.lock = module, decks, 0, threading.Lock()

    def ask(self, name, value, otherwise):
        """What the agent's own function answers, if it has one."""
        function = getattr(self.module, name, None)
        try:
            return function(value) if function else otherwise
        except Exception:
            traceback.print_exc()
            raise SystemExit(say(f"agent 的 {name} 出错，停止参赛。", f"the agent's {name} failed; leaving.", f"エージェントの {name} でエラーが発生したため終了します。")) from None

    def __call__(self):
        with self.lock:
            index = self.ask("pick_deck", [d["name"] for d in self.decks], self.count % len(self.decks))
            self.count += 1
            try:
                index = None if isinstance(index, bool) else operator.index(index)  # any whole number, as NumPy's
            except TypeError:
                index = None
            if index is None or not 0 <= index < len(self.decks):
                raise SystemExit(say("pick_deck(names) 要返回卡组的序号", "pick_deck(names) must return a deck index", "pick_deck(names) はデッキの番号を返してください"))
            deck = self.decks[index]
            turn = self.ask("pick_turn", deck["name"], None)
        if turn not in ("first", "second", None):
            raise SystemExit(say('pick_turn(name) 要返回 "first"（先攻）、"second"（后攻）或 None', 'pick_turn(name) must return "first", "second" or None',
                                 'pick_turn(name) は "first"（先攻）、"second"（後攻）、None のどれかを返してください'))
        return deck["digest"], turn or deck.get("turn")  # of a server before 1.8 the decks come back without it


AGAIN = (1, 2, 3, 5, 5, 10, 10, 15, 30)  # seconds before each further try to get back into a match: soon at first, as a new connection often gets through where the old one is stuck


class Queue:
    """Says why no match comes: at the first answer, whenever the reason changes, and every five minutes."""

    def __init__(self, sparring="auto"):
        self.said, self.until, self.sparring = None, 0, sparring

    def __call__(self, queue):
        limit = queue.get("limit")  # since SDK 1.6: the key or the agent plays as many matches as it may
        holding = queue.get("holding")  # since SDK 1.7: seconds it waits at most for an opponent it has met less of late than those who wait
        reason = queue["paused"], bool(queue["others"]), queue["sparring"], queue["busy"], bool(limit), bool(holding)
        if reason == self.said and time.monotonic() < self.until:
            return
        self.said, self.until = reason, time.monotonic() + 300
        waited, playing = queue["waited"], queue["playing"]
        waited = say(f"{waited} 秒", f"{waited} s", f"{waited} 秒") if waited < 60 else say(f"{waited // 60} 分钟", f"{waited // 60} min", f"{waited // 60} 分")
        if queue["paused"]:
            why = "管理员暂停了匹配，恢复后自动开始", "matchmaking is paused by the administrator and will go on by itself", "管理者がマッチングを一時停止しています。再開後、自動で始まります"
        elif limit:
            most, whose = limit["most"], limit["of"] == "key"
            why = ((f"这个 key 已有 {most} 场在打，到了同时能打的上限，等一场打完再开" if whose else f"这个 agent 已有 {most} 场在打，到了同时能打的上限，等一场打完再开"),
                   (f"this key is playing {most} matches, the most it may at once; the next starts when one ends" if whose
                    else f"this agent is playing {most} matches, the most it may at once; the next starts when one ends"),
                   (f"このキーは同時に行える上限の {most} マッチを対戦中です。1 つ終わると次が始まります" if whose
                    else f"このエージェントは同時に行える上限の {most} マッチを対戦中です。1 つ終わると次が始まります"))
        elif holding:
            why = (f"在等的选手最近遇到得多，先等最近少遇到的对手，最多 {holding} 秒", f"those who wait were met often of late; holding out up to {holding} s for an opponent met less",
                   f"待機中の相手とは最近よく対戦しているため、対戦の少ない相手を最大 {holding} 秒待ちます")
        elif queue["others"]:
            why = f"另有 {queue['others']} 个 agent 在等，正在安排房间", f"{queue['others']} more waiting, a room comes next", f"ほかに {queue['others']} 体が待機中です。ルームを準備しています"
        elif queue["sparring"] and self.sparring == "only":
            why = "马上由陪练来打（不计分）", "the sparring partner comes next (not rated)", "まもなく練習相手と対戦します（レートには反映されません）"
        elif queue["sparring"]:
            why = ("没有别的选手在等，马上由陪练来打（不计分）", "no other participant is waiting, the sparring partner comes next (not rated)",
                   "ほかの参加者がいないため、まもなく練習相手と対戦します（レートには反映されません）")
        elif self.sparring == "only":
            why = ("陪练正在打别的比赛，或者不在线，空出来就开打", "the sparring partner is playing others or is offline; your match comes when it is free",
                   "練習相手は対戦中かオフラインです。空きしだい始まります")
        elif queue["busy"]:
            why = "别的选手正在比赛，等他们打完就开打", "the other participants are playing; your match comes when they finish", "ほかの参加者は対戦中です。終わりしだい始まります"
        else:
            why = "没有别的选手在等，保持在线，有人上线就开打", "no other participant is waiting; stay online and you play when one comes", "ほかの参加者がいません。このまま待てば、参加者が来たときに始まります"
        log(say(f"排队中（已等 {waited}，{playing} 场在打）：{why[0]}", f"in the queue ({waited}, {playing} matches being played): {why[1]}",
                f"待機中（{waited}経過、対戦中 {playing} マッチ）：{why[2]}"))


class Left(Exception):
    """The program is leaving, and the slot takes up nothing new."""


class Seats:
    """Which slots are in the participant's code, and their matches. Leaving ends the matches and waits for those
    slots: a thread that is still inside a native library, such as the runtime of a model, when Python ends takes the
    program down with it ("terminate called without an active exception", and a core dump).

    Nothing here asks a thread whether it has ended. Up to Python 3.12, a Ctrl+C that interrupts Thread.join() marks
    the thread as ended while it runs on, and every later join() and is_alive() repeats that."""

    def __init__(self, slots):
        self.stop, self.leaving, self.over, self.games = threading.Event(), threading.Event(), threading.Event(), {}
        self.free = threading.Condition()  # told when a slot comes out of the participant's code
        self.running = set(slots)
        self.inside = set(self.running)
        if not self.running:
            self.over.set()

    def out(self, slot, ended=False):
        with self.free:
            self.inside.discard(slot)
            if ended:
                self.running.discard(slot)
                if not self.running:
                    self.over.set()
            self.free.notify_all()

    @contextlib.contextmanager
    def outside(self, slot):
        """Around waiting for the ladder or for a connection: a slot that waits there can simply be dropped."""
        self.out(slot)
        yield
        with self.free:
            if self.leaving.is_set():  # not after a stop for another reason: the match a slot is given then is played
                raise Left
            self.inside.add(slot)

    def leave(self, tell=None):
        """False if a slot is still in the participant's code after LEAVE seconds, or when asked to leave once more.
        tell: lets the ladder know, so that it gives the slots that wait no match which nobody would play."""
        try:
            deadline = time.monotonic() + LEAVE
            with self.free:
                self.leaving.set()
                self.stop.set()
                for game in list(self.games.values()):
                    game.leave()
            try:
                if tell:
                    tell()
            except Exception:  # the ladder cannot be reached, or it is an older one: it will miss the slots by itself
                pass
            with self.free:
                return self.free.wait_for(lambda: not self.inside, max(0, deadline - time.monotonic()))
        except KeyboardInterrupt:
            return False


def interrupted(*_signal):
    raise KeyboardInterrupt


def quietly(step, *said):
    """While leaving: the terminal or the pipe that reads the output may be gone already."""
    try:
        step(*said)
    except (OSError, ValueError):
        pass


def run_slot(lobby, args, entry, picker, module, cards, slot, seats):
    try:
        play_slot(lobby, args, entry, picker, module, cards, slot, seats)
    except Left:
        pass
    except SystemExit as problem:  # from Picker, or the agent called sys.exit(): in a thread Python would drop it without a word
        seats.stop.set()
        log(problem.code if isinstance(problem.code, str) else
            say(f"agent 自己结束了程序（{problem.code}），停止参赛。", f"the agent asked to exit ({problem.code}); leaving.", f"エージェントが終了を要求しました（{problem.code}）。終了します。"))
    except Exception:  # not the agent: play_slot and Picker answer for it
        seats.stop.set()
        traceback.print_exc()
        log(say("SDK 出错，停止参赛。请把上面的信息发给管理员。", "the SDK failed; leaving. Please send the lines above to the administrator.", "SDK でエラーが発生したため終了します。上の内容を管理者に送ってください。"))
    finally:
        seats.out(slot, ended=True)


def play_slot(lobby, args, entry, picker, module, cards, slot, seats):
    from .duel import Match, order
    sparring = getattr(args, "sparring", "auto")
    failures, last, done, tell, stop = 0, None, None, Queue(sparring), seats.stop
    deck, turn = picker()
    while failures or not stop.is_set():  # when another slot stops the program, a match that broke off is still taken up again
        try:
            with seats.outside(slot):
                answer = lobby.wait(entry, slot, deck, done, sparring, last if stop.is_set() else None, turn)
        except LobbyError as problem:
            log(say(f"天梯拒绝了请求：{problem}", f"the ladder refused: {problem}", f"ラダーに拒否されました：{problem}"))
            stop.set()
            return
        match = answer["match"]
        if match is None:
            if answer.get("season", "open") != "open":
                log(say("赛季已结束", "the season is over", "シーズンは終了しました"))
                return
            if "queue" in answer:
                tell(answer["queue"])
            failures = 0  # the match that broke off is over
            continue
        if match["id"] != last:
            failures, last, tell = 0, match["id"], Queue(sparring)
            unrated = ("（对陪练，不计分）", " (against the sparring partner, not rated)", "（練習相手と対戦、レートには反映されません）") if match.get("rated") is False else ("", "", "")
            places = [(f"第 {number} 局{'先攻' if first else '后攻'}", f"{'first' if first else 'second'} in game {number}", f"第 {number} デュエルは{'先攻' if first else '後攻'}")
                      for number, first in enumerate(order(match), 1)]
            zh, en, ja = ("，".join(p[0] for p in places), ", ".join(p[1] for p in places), "、".join(p[2] for p in places))
            log(say(f"第 {match['id']} 场，使用 {match['deck']['name']}，{zh}{unrated[0]}", f"match {match['id']} with {match['deck']['name']}, going {en}{unrated[1]}",
                    f"第 {match['id']} マッチ、使用デッキ {match['deck']['name']}、{ja}{unrated[2]}"))
        def finished(result, number=match["id"]):
            outcome = ("胜", "won", "勝ち") if result.won else ("平", "drew", "引き分け") if result.won is None else ("负", "lost", "負け")
            log(say(f"第 {number} 场：{outcome[0]}，{result.turns} 回合", f"match {number}: {outcome[1]} in {result.turns} turns",
                    f"第 {number} マッチ：{outcome[2]}、{result.turns} ターン"))

        def joined(number=match["id"]):
            nonlocal failures
            if failures:
                log(say(f"第 {number} 场已重新连上，接着打", f"match {number}: connected again, the game goes on", f"第 {number} マッチに再接続しました。対戦を続けます"))
            failures = 0

        try:
            game = seats.games[slot] = Match(match, module, cards, args.name, finished=finished, joined=joined)
            if seats.leaving.is_set():
                return
            game.play(lambda: seats.outside(slot))
        except Left:
            raise
        except (OSError, TimeoutError) as problem:
            if seats.leaving.is_set():
                return
            failures += 1
            pause = AGAIN[min(failures, len(AGAIN)) - 1]
            log(say(f"第 {match['id']} 场连接断开（对手离开或网络中断）：{problem}。{pause} 秒后自动重连，不用重启程序",
                    f"match {match['id']}: disconnected (the opponent left, or the network failed): {problem}. Connecting again in {pause} s; leave the program running",
                    f"第 {match['id']} マッチの接続が切れました（相手の退出、または通信エラー）：{problem}。{pause} 秒後に自動で再接続します。プログラムはそのままにしてください"))
            with seats.outside(slot):
                seats.leaving.wait(pause)
            continue
        except Exception:
            traceback.print_exc()
            log(say("agent 出错，停止参赛。没打完的这一场会判负。", "the agent failed; leaving. The unfinished match will count as lost.", 
                    "エージェントでエラーが発生したため終了します。途中のマッチは負けになります。"))
            stop.set()
            return
        finally:
            seats.games.pop(slot, None)
        failures, done = 0, match["id"]
        deck, turn = picker()


def play(args):
    from ._client.netduel.cards import CardPool
    module = load(args.agent)
    lobby = Lobby(args.server, Path(args.key_file).read_text().strip(), args.ca_file)
    decks = read_decks(args.deck)
    entered = lobby.enter(args.ladder, args.name, args.version, decks)
    names = ", ".join(d["name"] + second(d) for d in entered["decks"])
    number = entered["season"]  # 0 is the trial before season 1
    season = say(f"第 {number} 赛季", f"season {number}", f"シーズン {number}") if number else say("试运行", "trial", "試験運用")
    log(say(f"已报名 {args.ladder} {season}：{args.name} {args.version}，卡组 {names}",
            f"entered {args.ladder} {season}: {args.name} {args.version}, decks {names}",
            f"{args.ladder} {season}に参加しました：{args.name} {args.version}、デッキ {names}"))
    if args.sparring == "never":
        log(say("只和别的选手打，不和陪练打（--sparring never）。没有人在等时会一直排队。", "playing other participants only, never the sparring partner (--sparring never); it waits while nobody else does.",
                "ほかの参加者とだけ対戦し、練習相手とは対戦しません（--sparring never）。相手がいない間は待ち続けます。"))
    elif args.sparring == "only":
        log(say("只和陪练打，不和别的选手打（--sparring only）。和陪练的比赛不计分。", "playing the sparring partner only, no other participant (--sparring only). Matches against it are not rated.",
                "練習相手とだけ対戦し、ほかの参加者とは対戦しません（--sparring only）。練習相手とのマッチはレートに反映されません。"))
    newest = entered.get("update")
    if newest:
        log(say(f"SDK 有新版 {newest}，现在用的是 {__version__}，可以继续比赛。下载：{lobby.url}/files/sdk.zip",
                f"SDK {newest} is out, this is {__version__}; you can go on playing. Download: {lobby.url}/files/sdk.zip",
                f"SDK {newest} が公開されています（使用中は {__version__}）。このまま参加できます。ダウンロード：{lobby.url}/files/sdk.zip"))
    cards = CardPool(lobby.card_database(CACHE))
    picker = Picker(module, entered["decks"])
    most = (entered.get("limits") or {}).get("agent")  # since server 1.6: how many matches an agent may play at once
    if most and args.parallel > most:
        log(say(f"同一个 agent 同时最多打 {most} 场，--parallel {args.parallel} 按 {most} 处理。规则见 AGENTS.md。",
                f"an agent plays at most {most} matches at once: --parallel {args.parallel} is taken as {most}. The rules are in AGENTS.en.md.",
                f"1 つのエージェントが同時に行えるのは {most} マッチまでです。--parallel {args.parallel} は {most} として扱います。ルールは AGENTS.ja.md にあります。"))
        args.parallel = most
    slots = [claim(CACHE / "slots", entered["entry"]) for _ in range(args.parallel)]
    seats = Seats(slot for slot, _ in slots)
    for slot, _ in slots:
        threading.Thread(target=run_slot, daemon=True, args=(lobby, args, entered["entry"], picker, module, cards, slot, seats)).start()
    try:
        signal.signal(signal.SIGTERM, interrupted)  # ended by the system or by kill: leave as after Ctrl+C
    except ValueError:  # play() runs in a thread of somebody's own program
        pass
    try:
        while not seats.over.wait(1):
            pass
    except KeyboardInterrupt:
        left = False
        try:  # whatever happens here, Python must not end while a slot is in the agent
            quietly(log, say("已退出。3 分钟内没有重新上线，正在打的比赛会判负。", "stopped; a running match counts as lost unless you are back within 3 minutes.",
                             "終了しました。3 分以内に戻らなければ、進行中のマッチは負けになります。"))
            left = seats.leave(lambda: lobby.leave([slot for slot, _ in slots]))
            if not left:
                quietly(log, say("agent 这一步还没有算完，不再等它，直接结束进程。", "the agent is still working on its step; ending the program without waiting for it.",
                                 "エージェントの処理がまだ終わっていないため、待たずにプログラムを終了します。"))
        finally:
            if not left:
                quietly(sys.stdout.flush)
                quietly(sys.stderr.flush)
                os._exit(0)  # without Python's own shutdown: it would end the thread inside the agent's library, and that can crash


def check(args):
    """A server is only needed for explicit online deck or catalogue checks."""
    from .checking import check_agent, replay_recorded
    from .validation import CheckError
    offline = getattr(args,"offline",False)
    quick = getattr(args,"quick",False)
    machine = getattr(args,"json",False)
    listing = getattr(args,"list_cases",False)
    cases = getattr(args,"case",None)
    scenarios = getattr(args,"scenarios",False) or bool(cases)
    if scenarios or listing:
        from .scenarios import check_scenarios, list_scenarios
        if (listing and scenarios) or quick or args.deck:
            raise CheckError("scenario_options",say(
                "请分开使用 --list-cases、--scenarios 或 --case、--quick 和 --deck。场景检查只读取本地卡表。",
                "Run the case list, scenarios, quick replay and deck checks separately. Scenarios only use local cards.",
                "一覧、ケース実行、短縮再生、デッキ確認は別々に実行してください。ケースはローカルのカード情報を使います。"),
                hook="check")
        if listing:
            rows = list_scenarios()
            if machine:
                return dict(ok=True,cases=rows)
            for row in rows:
                suffix = "  [--cards]" if row["needs_cards"] else ""
                print(f"{row['name']}  {row['prompt']}  {row['title']}{suffix}")
            return
        offline = True
    if offline and args.deck:
        raise CheckError("offline_deck",say("离线检查请去掉 --deck。核验卡组参赛资格需要 --server 和 --ladder。",
                                            "Omit --deck offline. Check eligibility separately with --server and --ladder.",
                                            "オフラインでは --deck を外してください。デッキの参加資格は --server と --ladder で確認します。"))
    lobby = Lobby(args.server, ca_file=args.ca_file) if args.server and not offline else None
    refused = False
    decks = []
    if args.deck:
        if not lobby or not args.ladder:
            raise CheckError("deck_options",say("检查卡组要写 --server 和 --ladder", "checking decks needs --server and --ladder", "デッキの確認には --server と --ladder が必要です"))
        try:
            available = read_decks(args.deck)
        except SystemExit as exc:
            raise CheckError("deck_file",str(exc),hook="--deck") from exc
        answer = lobby.check(args.ladder, available)
        for deck in answer["decks"]:
            refused |= not deck["ok"]
            decks.append(dict(name=deck["name"],ok=deck["ok"],problems=[p[LANGUAGE] for p in deck["problems"]]))
            kind = (deck["kind"] or {}).get(LANGUAGE, "")
            print(say(f"卡组 {deck['name']}（{kind}）：可以参赛", f"deck {deck['name']} ({kind}): may play", f"デッキ {deck['name']}（{kind}）：参加できます") + second(deck) if deck["ok"] else
                  say(f"卡组 {deck['name']}：不合规", f"deck {deck['name']}: may not play", f"デッキ {deck['name']}：参加できません"))
            for problem in deck["problems"]:
                print("  " + problem[LANGUAGE])
    sample = None if args.agent is not None else ("example_agent.py" if Path("example_agent.py").is_file() else "builtin")
    try:
        if sample == "builtin":
            module = SimpleNamespace(choose=lambda state: 0)
        else:
            module = load(args.agent or sample)
    except (Exception,SystemExit) as exc:
        hint = say("请检查 --agent 指定的文件、模型依赖以及 choose(state) 或 open_seat(info) 入口。",
                   "Check the --agent path, model dependencies and the choose(state) or open_seat(info) entry point.",
                   "--agent のパス、モデルの依存関係、choose(state) または open_seat(info) を確認してください。")
        if isinstance(exc,ModuleNotFoundError) and exc.name:
            hint += " " + say("缺少模块 ", "Missing module ", "不足しているモジュール ") + exc.name
        elif isinstance(exc,AgentImportError):
            hint = str(exc)
        raise CheckError("import",hint,hook="--agent",actual=type(exc).__name__) from exc
    cards = args.cards or (lobby.card_database(CACHE) if lobby else None)
    if sample and not machine:
        print(say(f"正在自检 {sample}。用 --agent 指定你的程序。",
                  f"Self-test with {sample}. Use --agent to check your program.",
                  f"{sample} で自己テストします。自分のプログラムは --agent で指定してください。"))
    if scenarios:
        report = check_scenarios(module,cards=cards,cases=cases)
        if machine:
            return dict(report.as_dict(),sample=sample)
        for result in report.results:
            if result.ok:
                print(f"[{say('通过','pass','合格')}] {result.name}  {result.title}  {result.prompt}  {result.reply}")
            else:
                error = result.error
                print(f"[{error['code']}] {result.name}  {result.prompt}  {error['hook']}  {error['hint']}")
        print(say(f"{report.interface} 场景检查通过 {report.passed} 项，失败 {report.failed} 项。",
                  f"{report.interface} scenarios passed {report.passed}, failed {report.failed}.",
                  f"{report.interface} のケースは成功 {report.passed} 件、失敗 {report.failed} 件です。"))
        if not report.ok:
            raise SystemExit(1)
        return
    if quick or machine or offline:
        report = check_agent(module,cards=cards,quick=quick)
        if machine:
            result = dict(report.as_dict(),ok=not refused,sample=sample,decks=decks)
            if refused:
                result.update(code="deck_refused",hook="--deck",
                              hint=say("请按 decks 的 problems 修改卡组。","Correct the deck issues listed in decks[].problems.",
                                       "decks[].problems に従ってデッキを修正してください。"))
            return result
        decisions,seconds = report.decisions,report.seconds
        if quick:
            print(say(f"{report.interface} 快检通过，先攻和后攻共 {report.responses} 个询问。去掉 --quick 可检查完整录像和 game_over。",
                      f"{report.interface} passed {report.responses} prompts across both opening seats. Omit --quick to include game_over.",
                      f"{report.interface} は両席の序盤で {report.responses} 件の質問を通過しました。game_over の確認には --quick を外します。"))
        else:
            print(say(f"{report.interface} 已验证 {report.completed} 局共 {report.responses} 个询问。",
                      f"{report.interface} passed {report.responses} prompts in {report.completed} complete games.",
                      f"{report.interface} は {report.completed} 局で {report.responses} 件の質問を通過しました。"))
    else:
        decisions, seconds = replay_recorded(module, cards)
    average = f"{seconds / max(1, decisions) * 1000:.1f}"
    print(say(f"通过：{decisions} 次决策，平均每次 {average} 毫秒", f"passed: {decisions} decisions, {average} ms each", 
              f"合格：{decisions} 回の選択、平均 {average} ミリ秒"))
    if refused:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(prog="ladder_sdk", description=say("Agent 天梯 SDK", "Agent ladder SDK", "エージェントラダー SDK"))
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register", help=say("注册账号并取得 key", "register an account and get its key", "アカウントを登録してキーを受け取る"))
    register.add_argument("--account", required=True, help=say("账号名，也是榜上显示的选手名", "account name, shown in public as the player", "アカウント名。選手名として公開されます"))
    register.add_argument("--contact", required=True, help=say("你在群里的昵称或号码，只有管理员能看到", "your name or number in the group, shown to the administrator only",
                                                                   "グループでの名前か番号。管理者だけに表示されます"))
    register.add_argument("--key-file", default="key.txt")
    tested = commands.add_parser("check", help=say("用录制的对局在本地检查 agent", "test the agent offline on recorded games", "記録したデュエルでエージェントを確認する"))
    tested.add_argument("--agent", help=say("模块名或 .py 路径，默认运行示例", "module or .py path, defaults to the example", "モジュール名か .py パス。省略時はサンプル"))
    tested.add_argument("--offline",action="store_true",help=say("SDK 不连接天梯，忽略 LADDER_URL", "skip server access, ignoring LADDER_URL", "LADDER_URL を無視し、サーバーに接続しません"))
    tested.add_argument("--quick",action="store_true",help=say("先攻和后攻各跑两个回合", "replay two turns from each starting seat", "先攻と後攻それぞれの 2 ターンを再生"))
    tested.add_argument("--scenarios",action="store_true",help=say("离线逐项测独立决策场景", "run independent decision cases offline", "独立した判断ケースをオフラインで確認"))
    tested.add_argument("--case",action="append",help=say("按名称运行场景，可重复", "run a named scenario, repeatable", "名前でケースを実行、複数指定可"))
    tested.add_argument("--list-cases",action="store_true",help=say("列出场景，不加载模型", "list scenarios without loading the model", "モデルを読み込まずにケースを表示"))
    tested.add_argument("--json",action="store_true",help=say("将检查报告以 JSON 写入标准输出", "write a JSON report to stdout", "確認結果を JSON で標準出力に書き出します"))
    tested.add_argument("--cards", type=Path, help=say("本地 cards.cdb，内置录像可省略", "local cards.cdb, optional for the built-in replays", "ローカルの cards.cdb。付属記録では省略可"))
    tested.add_argument("--ladder", choices=["md", "ocg"], help=say("检查卡组时，按哪个天梯的规则", "whose rules the decks are checked by", "デッキをどのラダーの規則で確認するか"))
    tested.add_argument("--deck", action="append", help=say("顺便检查 .ydk 卡组能否参赛，可重复", "also check whether a .ydk deck may play, may be repeated", ".ydk デッキが参加できるかも確認する。複数指定可"))
    online = commands.add_parser("play", help=say("上线参赛", "go online and play", "オンラインで参加する"))
    online.add_argument("--agent", default="example_agent", help=say("你的代码：含有 choose(state) 的模块名或 .py 文件，只在本机运行", "your code: module or .py file with choose(state); it runs here only", "自分のコード：choose(state) のあるモジュール名または .py ファイル。このマシンで動くだけです"))
    online.add_argument("--name", required=True, help=say("agent 在榜上的名字，自己起；选手由 key 认出", "name of the agent on the table, of your choosing; the key says who you are", "順位表に出るエージェントの名前。参加者はキーで識別されます"))
    online.add_argument("--version", required=True, help=say("agent 的版本号，换了模型就换，每个版本单独计分", "version of the agent: change it whenever the model changes, each is rated on its own", "エージェントのバージョン。モデルを変えたら変更する。レートはバージョンごと"))
    online.add_argument("--ladder", required=True, choices=["md", "ocg"])
    online.add_argument("--deck", action="append", required=True, help=say(".ydk 文件，可重复", ".ydk file, may be repeated", ".ydk ファイル、複数指定可"))
    online.add_argument("--key-file", default="key.txt")
    online.add_argument("--parallel", type=int, default=1, help=say("同时打几场，最多 4 场；大于 1 时 choose 会被多个线程调用", "matches at once, at most 4; above 1, choose is called from several threads", 
                        "同時に行うマッチ数（4 まで）。2 以上では choose が複数スレッドから呼ばれる"))
    online.add_argument("--sparring", choices=["auto", "never", "only"], default="auto", help=say(
        "和陪练打不打。auto（默认）：有别的选手就打选手，没有就打陪练；never：只打别的选手；only：只打陪练。和陪练的比赛不计分",
        "whether to play the sparring partner. auto (default): participants, and the partner when there is none; never: participants only; "
        "only: the partner only. Matches against the partner are not rated",
        "練習相手と対戦するか。auto（既定）：参加者がいれば参加者と、いなければ練習相手と。never：参加者とだけ。only：練習相手とだけ。練習相手とのマッチはレートに反映されません"))
    for command in (register, online, tested):
        command.add_argument("--server", default=None if command is tested else SERVER, required=not SERVER and command is not tested, help=say("天梯网址", "ladder address", "ラダーの URL"))
        command.add_argument("--ca-file", help=say("自签证书文件", "CA file for a private certificate", "自己署名証明書のファイル"))
    args = parser.parse_args()
    try:
        if args.command == "register":
            path = Path(args.key_file)
            if path.exists():
                raise SystemExit(say(f"{path} 已存在，请换一个文件名", f"{path} exists, choose another file name", f"{path} は既にあります。別のファイル名にしてください"))
            answer = Lobby(args.server, ca_file=args.ca_file).register(args.account, args.contact)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as out:
                out.write(answer["key"] + "\n")
            print(say(f"注册成功，账号 ID 是 {answer['id']}，key 已存到 {path}", f"registered; your account ID is {answer['id']}, the key is in {path}",
                      f"登録しました。アカウント ID は {answer['id']}、キーは {path} に保存しました"))
            if answer["status"] == "pending":
                print(say("管理员审批通过后就能参赛", "you can play once the administrator approves the account", "管理者の承認後に参加できます"))
        elif args.command == "check":
            from .validation import CheckError
            if args.deck and not args.server and not args.offline:
                args.server = SERVER
            try:
                with contextlib.redirect_stdout(sys.stderr) if args.json else contextlib.nullcontext():
                    report = check(args)
            except CheckError as error:
                if not args.json:
                    raise SystemExit(str(error)) from None
                report = error.as_dict()
            except (LobbyError,OSError) as error:
                if not args.json:
                    raise
                report = CheckError("server",say("请检查 --server 和 --ca-file，单独检查模型请用 --offline。",
                                                  "Check --server and --ca-file or use --offline for the agent only.",
                                                  "--server と --ca-file を確認するか --offline を使ってください。"),
                                    actual=type(error).__name__,hook="--server").as_dict()
            if args.json:
                print(json.dumps(report,ensure_ascii=False))
                if not report["ok"]:
                    raise SystemExit(1)
        else:
            play(args)
    except FileNotFoundError as problem:
        raise SystemExit(say(f"找不到文件：{problem.filename}", f"no such file: {problem.filename}", f"ファイルがありません：{problem.filename}"))
    except LobbyError as problem:
        raise SystemExit(say(f"天梯拒绝了请求：{problem}", f"the ladder refused: {problem}", f"ラダーに拒否されました：{problem}"))


if __name__ == "__main__":
    main()
