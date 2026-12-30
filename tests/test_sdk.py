import gzip
import http.client
import http.server
import io
import itertools
import json
import random
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ladder_sdk import __main__ as command, __version__, duel, lobby
from ladder_sdk._client.netduel import actions
from ladder_sdk.slots import claim

ROOT = Path(__file__).resolve().parents[1]


def test_a_refused_join_is_tried_again():
    match = duel.Match.__new__(duel.Match)
    with pytest.raises(OSError):  # the slot reconnects after an OSError; any other error ends the program
        match._receive(duel.P.STOC.ERROR_MSG, bytes([duel.P.ERRMSG.JOINERROR, 0, 0, 0, 0, 0, 0, 0]))


def test_a_restarted_program_gets_its_slots_back(tmp_path):
    first, held = claim(tmp_path, 7)
    second, also_held = claim(tmp_path, 7)
    other, _ = claim(tmp_path, 8)
    assert len({first, second, other}) == 3
    held.close()  # the program that held the first slot ended
    again, _ = claim(tmp_path, 7)
    assert again == first
    also_held.close()


@pytest.mark.parametrize("told", [{}, {"first": [True, True]}, {"first": [False, False]}])  # {}: a server before 1.8
def test_a_seat_reads_the_raw_messages(told):
    seats, sent, results = [], [], []

    class Seat(dict):  # empty, so it counts as false
        def __init__(self, info):
            self.info, self.heard = info, []
            seats.append(self)

        def answer(self, messages):
            self.heard.append(messages)
            return b"\x01\x00\x00\x00"

    module = SimpleNamespace(open_seat=Seat)
    match = duel.Match({"id": 1, "host": "", "port": 0, "code": "", "games": 2, "played": 0, "goes_first": True, **told,
                        "deck": {"name": "d", "main": [1, 2], "extra": [3]}}, module, SimpleNamespace(cards={}), "x", finished=results.append)
    match.stream = match.client.stream = SimpleNamespace(send=lambda op, raw=b"": sent.append((op, bytes(raw))))
    match.client.host_info, match.running = None, False
    game = duel.P.STOC.GAME_MSG
    for player in (0, 1):
        start = bytes([duel.C.MSG_START, player, 5]) + struct.pack("<2i4H", 8000, 8000, 40, 15, 40, 15)
        turn, ask = bytes([duel.C.MSG_NEW_TURN, 0]), bytes([duel.C.MSG_SELECT_YESNO, player]) + struct.pack("<I", 30)
        for message in (start, turn, ask, ask, bytes([duel.C.MSG_WIN, 0, 0])):
            match._receive(game, message)
        seat = seats[player]
        assert seat.info["player"] == player and seat.info["game"] == player + 1 and seat.info["main"] == [1, 2]
        assert seat.info["goes_first"] == (told["first"][player] if told else player == 0)
        assert seat.heard == [[(m[0], m[1:]) for m in (start, turn, ask)], [(ask[0], ask[1:])]]
    assert sent == [(duel.P.CTOS.RESPONSE, b"\x01\x00\x00\x00")] * 4 and match.played == 2
    assert [(r.decisions, r.auto_responses) for r in results] == [(2, 0)] * 2


def test_answers_the_client_gives_itself_are_no_decisions():
    results = []
    match = duel.Match({"id": 1, "host": "", "port": 0, "code": "", "games": 1, "played": 0, "goes_first": True,
                        "deck": {"name": "d", "main": [1], "extra": []}},
                       SimpleNamespace(choose=lambda state: 1 / 0), SimpleNamespace(cards={}), "x", finished=results.append)
    match.stream = match.client.stream = SimpleNamespace(send=lambda *_: None)
    match.running = False
    start = bytes([duel.C.MSG_START, 0, 5]) + struct.pack("<2i4H", 8000, 8000, 40, 15, 40, 15)
    for message in (start, bytes([duel.C.MSG_SELECT_CHAIN]) + bytes(11), bytes([duel.C.MSG_WIN, 0, 0])):
        match._receive(duel.P.STOC.GAME_MSG, message)
    assert [(r.decisions, r.auto_responses) for r in results] == [(0, 1)]


def test_a_seat_needs_an_answer_method():
    agent = duel.Agent(SimpleNamespace(open_seat=lambda info: None), {})
    with pytest.raises(duel.DuelError, match="answer"):
        agent.bind(SimpleNamespace(result=SimpleNamespace(our_player=0), main=[], extra=[]))


@pytest.mark.parametrize("arrivals, waits", [([], [30]), ([27], [30, 3]), ([12] * 9, [30, 18, 6])])
def test_a_room_that_does_not_let_the_agent_in_is_left_in_time(monkeypatch, arrivals, waits):
    """arrivals: the seconds between the messages of a room that never says that the agent is in."""
    now, seen, arrivals, options = [100.0], [], list(arrivals), []

    class Stream:
        sock = SimpleNamespace(setsockopt=lambda *option: options.append(option))

        def recv(self, timeout):
            seen.append(timeout)
            if not arrivals or arrivals[0] > timeout:
                now[0] += timeout
                raise TimeoutError
            now[0] += arrivals.pop(0)
            return duel.P.STOC.CHAT, bytes(6)

        def close(self):
            pass

    match = duel.Match({"id": 1, "host": "", "port": 0, "code": "c", "games": 2, "played": 0, "goes_first": True,
                        "deck": {"name": "d", "main": [1], "extra": []}},
                       SimpleNamespace(choose=lambda state: 0), SimpleNamespace(cards={}), "x")
    monkeypatch.setattr(duel, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(match.client, "connect", lambda: setattr(match.client, "stream", Stream()))
    with pytest.raises(TimeoutError):
        match.play()
    assert seen == waits and now[0] == 130
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in options  # else a dead connection would keep the seat


def test_leaving_ends_a_match_at_once():
    room = socket.create_server(("127.0.0.1", 0))
    match = duel.Match({"id": 1, "host": "127.0.0.1", "port": room.getsockname()[1], "code": "c", "games": 2, "played": 0, "goes_first": True,
                        "deck": {"name": "d", "main": [1], "extra": []}},
                       SimpleNamespace(choose=lambda state: 0), SimpleNamespace(cards={}), "x")
    threading.Timer(0.3, match.leave).start()
    started = time.monotonic()
    with pytest.raises(OSError):  # the room says nothing, and the wait for it would last 30 seconds
        match.play()
    assert time.monotonic() - started < 5
    with pytest.raises(OSError):  # and a match that was left is not taken up again
        match.play()
    room.close()


def test_leaving_waits_for_the_slots_that_are_in_the_agent(monkeypatch):
    started, entered, release, waiting, gate = [], threading.Event(), threading.Event(), threading.Event(), threading.Event()

    class Game:
        def __init__(self, match, *_rest, **_more):
            started.append(match["id"])
            self.left = False

        def leave(self):
            self.left = True

        def play(self, connecting):
            with connecting():
                pass
            entered.set()
            assert release.wait(5)  # the agent is at its step
            if self.left:
                raise BrokenPipeError

    class Ladder:
        def wait(self, *_asked):
            waiting.set()
            assert gate.wait(5)
            return {"match": {"id": 1, "deck": {"name": "d"}, "goes_first": True}}

    def slot():
        seats = command.Seats(["s"])
        threading.Thread(target=command.run_slot, daemon=True, args=(
            Ladder(), SimpleNamespace(name="x"), 1, lambda: ("deck", None), None, None, "s", seats)).start()
        return seats

    monkeypatch.setattr(duel, "Match", Game)
    monkeypatch.setattr(command, "LEAVE", 0.3)
    monkeypatch.setattr(command, "log", lambda text: None)
    gate.set()
    seats = slot()
    assert entered.wait(5) and not seats.leave() and not seats.over.is_set()  # Python must not end under the agent
    release.set()
    assert seats.leave() and seats.over.wait(5) and started == [1] and not seats.games
    gate.clear()
    waiting.clear()
    seats = slot()
    assert waiting.wait(5) and seats.leave()  # a slot that waits for the ladder is not waited for,
    gate.set()
    assert seats.over.wait(5) and started == [1]  # and it does not take up the match it is given then
    gate.clear()
    waiting.clear()
    seats = slot()
    assert waiting.wait(5)
    seats.stop.set()  # another slot failed: this one plays the match it is given, and then ends
    gate.set()
    assert seats.over.wait(5) and started == [1, 1] and command.Seats([]).over.is_set()


@pytest.mark.parametrize("busy, deaf, waited_for", [(1.5, False, True), (1.5, True, True), (60, False, False)])
def test_a_program_that_is_ended_leaves_in_order(tmp_path, busy, deaf, waited_for):
    """The agent is at a step when the program is told to end: it is waited for, for LEAVE seconds at most, also when
    nobody reads the output any more (deaf). Run this with every Python the SDK serves: up to 3.12 an interrupted
    Thread.join() takes the slot for ended."""
    with sqlite3.connect(tmp_path / "cards.cdb") as db:
        db.execute("CREATE TABLE datas(id, alias, setcode, type, level, atk, def, race, attribute)")
        db.execute("CREATE TABLE texts(id, name)")
    cards, room = gzip.compress((tmp_path / "cards.cdb").read_bytes()), socket.create_server(("127.0.0.1", 0))
    match = {"id": 1, "host": "127.0.0.1", "port": room.getsockname()[1], "code": "c", "games": 2, "played": 0, "goes_first": True,
             "deck": {"name": "d", "main": [1], "extra": []}}
    answers = {"/api/enter": {"entry": 1, "season": 1, "environment": "e", "update": None, "decks": [{"name": "d", "digest": "x"}]},
               "/api/wait": {"match": match}, "/api/leave": {"left": 1}}
    asked = []

    class Ladder(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.reply(cards)

        def do_POST(self):
            asked.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.reply(json.dumps(answers[self.path]).encode())

        def reply(self, body):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_text):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ladder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    (tmp_path / "slow_agent.py").write_text(
        "import time\nfrom pathlib import Path\n\n\ndef new_game(info):\n"
        f"    time.sleep({busy})\n    Path(__file__).with_name('stepped').touch()\n\n\ndef choose(state):\n    return 0\n")
    (tmp_path / "key").write_text("key")
    program = subprocess.Popen(
        [sys.executable, "-u", "-m", "ladder_sdk", "play", "--server", f"http://127.0.0.1:{server.server_port}", "--key-file", str(tmp_path / "key"),
         "--ladder", "md", "--agent", str(tmp_path / "slow_agent.py"), "--name", "x", "--version", "1", "--deck", str(ROOT / "example.ydk"),
         *["--sparring", "never"] * deaf],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=ROOT,
        env={"LADDER_LANG": "en", "LADDER_CACHE": str(tmp_path / "cache"), "PYTHONDONTWRITEBYTECODE": "1", "PATH": ""})
    try:
        said = ""
        while "match 1 with" not in said:
            line = program.stdout.readline()
            assert line, said
            said += line
        time.sleep(0.3)  # now the slot is in new_game
        if deaf:
            program.stdout.close()
        started = time.monotonic()
        program.send_signal(signal.SIGTERM)
        if deaf:
            program.wait(timeout=command.LEAVE + 20)
        else:
            said += program.communicate(timeout=command.LEAVE + 20)[0]
        took = time.monotonic() - started
    finally:
        program.kill()
        server.shutdown()
        room.close()
    assert program.returncode == 0 and (tmp_path / "stepped").exists() == waited_for and "Traceback" not in said, said
    assert busy - 1 < took < busy + 5 if waited_for else took < command.LEAVE + 8, took
    assert deaf or ("stopped;" in said and ("without waiting" in said) != waited_for), said
    waits = [body["slot"] for path, body in asked if path == "/api/wait"]
    assert {body["sparring"] for path, body in asked if path == "/api/wait"} == {"never" if deaf else "auto"}  # the choice goes with every request
    assert [body for path, body in asked if path == "/api/leave"] == [{"slots": waits[:1]}]  # the ladder is told, whatever comes after


def test_leaving_tells_the_ladder_before_it_waits():
    seats, order = command.Seats(["s", "t"]), []
    seats.games["s"] = SimpleNamespace(leave=lambda: order.append("game"))
    seats.out("s")
    seats.out("t")

    def tell():
        order.append("ladder" if seats.leaving.is_set() and seats.stop.is_set() else "too early")
        raise OSError("the ladder cannot be reached")

    assert seats.leave(tell) and order == ["game", "ladder"]  # and it leaves also when the ladder cannot be told


def test_a_name_beyond_16_bits_can_be_sent():
    match = duel.Match({"id": 1, "host": "", "port": 0, "code": "c", "games": 2, "played": 0, "goes_first": True,
                        "deck": {"name": "d", "main": [1], "extra": []}},
                       SimpleNamespace(choose=lambda state: 0), SimpleNamespace(cards={}), "\U0001f600 x")
    assert duel.P.decode_name(duel.P.player_info(match.client.name)) == "? x"


def test_network_trouble_is_waited_out(monkeypatch, tmp_path):
    slept, answers = [], [http.client.IncompleteRead(b""), ConnectionError("reset"), EOFError(), {"match": None}]

    def call(*_args, **_kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(lobby.time, "sleep", slept.append)
    ladder = lobby.Lobby("https://ladder", "key")
    monkeypatch.setattr(ladder, "call", call)
    assert ladder.patiently("/api/wait", {}) == {"match": None} and len(slept) == 3
    answers += [TimeoutError(), "cards.cdb"]
    monkeypatch.setattr(ladder, "_card_database", call)
    assert ladder.card_database(tmp_path) == "cards.cdb" and len(slept) == 4


def test_a_broken_connection_is_taken_up_again_and_said_so(monkeypatch):
    said, waits, plays = [], [], []
    monkeypatch.setattr(command, "log", said.append)
    monkeypatch.setattr("ladder_sdk.text.LANGUAGE", "en")
    assignment = {"id": 7, "deck": {"name": "d"}, "goes_first": True}
    answers = [{"match": assignment}] * 4 + [{"match": None, "season": "closed"}]

    class Match:
        def __init__(self, match, module, cards, name, finished, joined):
            self.joined = joined

        def play(self, waiting):
            plays.append(len(plays))
            if plays[-1] in (0, 1):
                raise TimeoutError("silent")  # twice in a row: the second try comes later than the first
            self.joined()
            if plays[-1] == 2:
                raise ConnectionError("reset")  # after it was in again, the tries begin anew

    monkeypatch.setattr(duel, "Match", Match)
    seats = command.Seats(["s"])
    seats.leaving = SimpleNamespace(is_set=lambda: False, wait=waits.append)
    command.play_slot(SimpleNamespace(wait=lambda *_: answers.pop(0)), SimpleNamespace(name="x", sparring="auto"), 1, lambda: ("deck", None), None, None, "s", seats)
    assert waits == [command.AGAIN[0], command.AGAIN[1], command.AGAIN[0]] and command.AGAIN[0] <= 2 and list(command.AGAIN) == sorted(command.AGAIN)
    assert ["again" in line for line in said] == [False, True, True, True, True, True, False]  # the match; broken twice; in again; broken; in again; the season
    assert "leave the program running" in said[1] and "connected again" in said[3] and "connected again" not in said[2]


def test_a_match_that_broke_off_is_played_on_when_another_slot_stops_the_program(monkeypatch):
    monkeypatch.setattr(command, "log", lambda text: None)
    seats, plays, asked = command.Seats(["s", "other"]), [], []
    answers = [{"match": {"id": 7, "deck": {"name": "d"}, "goes_first": True}}] * 2

    class Match:
        def __init__(self, match, module, cards, name, finished, joined):
            pass

        def play(self, waiting):
            plays.append(seats.stop.is_set())
            if len(plays) == 1:
                seats.stop.set()  # another slot's agent failed just then
                raise ConnectionError("reset")

    def wait(entry, slot, deck, done, sparring, back, turn):
        asked.append(back)
        return answers.pop(0) if answers else {"match": None}

    monkeypatch.setattr(duel, "Match", Match)
    monkeypatch.setattr(command, "AGAIN", (0,))
    play = lambda: command.play_slot(SimpleNamespace(wait=wait), SimpleNamespace(name="x"), 1, lambda: ("deck", None), None, None, "s", seats)
    play()
    assert plays == [False, True] and asked == [None, 7]  # it asks for that match alone, and for no new one after it
    seats.stop.clear()
    plays.clear()
    answers.append({"match": {"id": 8, "deck": {"name": "d"}, "goes_first": True}})  # this one is over when the slot comes back
    play()
    assert plays == [False] and asked[2:] == [None, 8]


@pytest.mark.parametrize("answer, told", [
    ({"pick_deck": lambda names: 2}, "must return a deck index"), ({"pick_deck": lambda names: "a"}, "must return a deck index"),
    ({"pick_deck": lambda names: True}, "must return a deck index"), ({"pick_deck": lambda names: 1 // 0}, "pick_deck failed"),
    ({"pick_deck": lambda names: sys.exit(3)}, "asked to exit (3)"), ({"pick_turn": lambda name: 2}, 'must return "first", "second" or None'),
    ({"pick_turn": lambda name: 1 // 0}, "pick_turn failed"), ({"pick_deck": lambda names: Whole()}, None)])
def test_a_deck_that_cannot_be_offered_ends_the_program_with_a_reason(monkeypatch, answer, told):
    said, waited = [], []
    monkeypatch.setattr(command, "log", said.append)
    monkeypatch.setattr("ladder_sdk.text.LANGUAGE", "en")
    picker = command.Picker(SimpleNamespace(**answer), [{"name": "a", "digest": "A"}, {"name": "b", "digest": "B"}])
    seats = command.Seats(["s"])

    def wait(entry, slot, wanted, *_):
        waited.append(wanted)
        return {"match": None, "season": "closed"}

    thread = threading.Thread(target=command.run_slot, args=(SimpleNamespace(wait=wait), SimpleNamespace(name="x"), 1, picker, None, None, "s", seats))
    thread.start()
    thread.join(10)
    assert seats.over.is_set() and seats.stop.is_set() == bool(told)  # the other slots leave too
    if told:
        assert len(said) == 1 and told in said[0] and waited == []
    else:
        assert waited == ["B"] and said == ["the season is over"]


def test_the_agent_chooses_the_turn_with_each_deck(monkeypatch):
    asked, sent = [], []
    module = SimpleNamespace(pick_turn=lambda name: asked.append(name) or {"a": "second", "b": None}[name])
    picker = command.Picker(module, [{"name": "a", "digest": "A"}, {"name": "b", "digest": "B"}])
    assert [picker() for _ in range(3)] == [("A", "second"), ("B", None), ("A", "second")] and asked == ["a", "b", "a"]
    picker = command.Picker(module, [{"name": "a", "digest": "A", "turn": "first"}, {"name": "b", "digest": "B", "turn": "second"}])
    assert [picker() for _ in range(2)] == [("A", "second"), ("B", "second")]  # without a word from the agent the deck's file counts
    picker = command.Picker(module, [{"name": "a", "digest": "A"}, {"name": "b", "digest": "B"}])  # a server before 1.8
    monkeypatch.setattr(lobby.Lobby, "patiently", lambda self, path, body: sent.append(body))
    for deck, turn in (picker(), picker()):
        lobby.Lobby("https://ladder", "key").wait(1, "s", deck, turn=turn)
    assert sent[0]["turn"] == "second" and "turn" not in sent[1]


class Whole:
    """A whole number that is no int, as NumPy has them."""

    def __index__(self):
        return 1


def test_the_room_tells_once_that_it_was_entered(monkeypatch):
    told, frames = [], [1, 2, 3]

    class Stream:
        sock = SimpleNamespace(setsockopt=lambda *option: None)

        def recv(self, timeout):
            if not frames:
                raise ConnectionError("over")
            return frames.pop(0), b""

        def close(self):
            pass

    match = duel.Match({"id": 1, "host": "", "port": 0, "code": "c", "games": 2, "played": 0, "goes_first": True,
                        "deck": {"name": "d", "main": [1], "extra": []}},
                       SimpleNamespace(choose=lambda state: 0), SimpleNamespace(cards={}), "x", joined=lambda: told.append(len(frames)))
    monkeypatch.setattr(match.client, "connect", lambda: setattr(match.client, "stream", Stream()))
    monkeypatch.setattr(match, "_receive", lambda op, payload: op == 2 and setattr(match.client, "host_info", object()))
    with pytest.raises(ConnectionError):
        match.play()
    assert told == [1]  # with the message that lets it in, not before and not again


def test_every_request_tells_the_version_of_the_sdk(monkeypatch):
    seen = []
    monkeypatch.setattr(lobby.urllib.request, "urlopen", lambda request, **_: seen.append(request.get_header("X-ladder-sdk")) or io.BytesIO(b"{}"))
    lobby.Lobby("https://ladder", "key").call("/api/wait", {})
    assert seen == [lobby.__version__]


def test_the_command_line(tmp_path):
    def run(*arguments):
        done = subprocess.run([sys.executable, "-m", "ladder_sdk", *arguments], capture_output=True, text=True, cwd=ROOT,
                              env={"LADDER_LANG": "en", "LADDER_CACHE": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1", "PATH": ""})
        return done.returncode, done.stdout + done.stderr

    assert run("--version") == (0, __version__ + "\n")
    status, output = run("check")
    assert status == 0 and "passed" in output and not list(tmp_path.iterdir())
    for arguments, words in ((("check", "--agent", "my_agent"), "there is no my_agent.py"),
                             (("check", "--deck", "x.ydk"), "--server and --ladder"),
                             (("check", "--server", "http://x", "--ladder", "md", "--deck", "x.ydk"), "cannot read the deck x.ydk"),
                             (("play", "--ladder", "md", "--name", "x", "--version", "1", "--deck", "x.ydk"), "--server")):
        status, text = run(*arguments)
        assert status and words in text and "Traceback" not in text


def test_the_queue_is_explained_when_the_reason_changes(monkeypatch):
    said, now = [], [1000.0]
    monkeypatch.setattr(command, "log", said.append)
    monkeypatch.setattr(command.time, "monotonic", lambda: now[0])
    tell = command.Queue()
    empty = {"waited": 25, "others": 0, "sparring": False, "busy": False, "playing": 0, "paused": False}
    for step, queue in ((25, empty), (25, empty), (25, empty | {"paused": True}), (25, empty), (299, empty), (2, empty)):
        tell(queue)
        now[0] += step
    assert len(said) == 4  # first, paused, no longer paused, and again after five minutes


def test_the_queue_says_what_the_choice_about_the_partner_means(monkeypatch):
    said = []
    monkeypatch.setattr(command, "log", said.append)
    monkeypatch.setattr("ladder_sdk.text.LANGUAGE", "en")
    empty = {"waited": 25, "others": 0, "sparring": False, "busy": True, "playing": 1, "paused": False}
    only = command.Queue("only")
    only(empty)  # the partner is playing somebody else, or is away: the participants who play do not matter to this slot
    only(empty | {"sparring": True})
    command.Queue()(empty | {"sparring": True})
    command.Queue("never")(empty)
    assert "sparring partner is playing others or is offline" in said[0] and "the sparring partner comes next (not rated)" in said[1]
    assert "no other participant is waiting" in said[2] and "(not rated)" in said[2] and "other participants are playing" in said[3]
    command.Queue()(empty | {"others": 1, "holding": 30})  # since server 1.7: somebody waits, and this slot does not take it yet
    assert "holding out up to 30 s" in said[4]


def test_check_tells_about_the_decks(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(command, "CACHE", tmp_path)
    monkeypatch.setattr(command, "load", lambda name: None)
    monkeypatch.setattr("ladder_sdk.checking.replay_recorded", lambda module, cards: (10, 0.1))
    monkeypatch.setattr(lobby.Lobby, "card_database", lambda self, folder: "cards")
    texts = {"zh": "不行", "en": "no good", "ja": "だめ"}
    monkeypatch.setattr(lobby.Lobby, "check", lambda self, ladder, decks: {"decks": [
        {"name": d["name"], "ok": d["name"] == "Blackwing", "kind": None, "turn": "second", "problems": [] if d["name"] == "Blackwing" else [texts]} for d in decks]})
    args = SimpleNamespace(server="http://x", ca_file=None, ladder="md", deck=[str(ROOT / "example.ydk")], agent="a", cards=None)
    command.check(args)
    (tmp_path / "bad.ydk").write_text("#main\n1\n")
    args.deck.append(str(tmp_path / "bad.ydk"))
    with pytest.raises(SystemExit):
        command.check(args)
    out = capsys.readouterr().out
    assert any(text in out for text in texts.values()) and out.count("10") >= 2
    assert out.count(command.second({"turn": "second"})) == 2 and command.second({"turn": "first"}) == command.second({}) == ""


def sum_prompt(values, target, must=(), mode=0, low=1, high=99):
    """MSG_SELECT_SUM as the engine sends it; a card may have two values, and two cards may share a place, as those under
    two monsters do. Returns its selector."""
    card = lambda number, row: struct.pack("<IBBBI", number, 0, duel.C.LOCATION_HAND, number // 2, sum(value << 16 * i for i, value in enumerate(row)))
    body = struct.pack("<BBIBBB", mode, 0, target, low, high, len(must)) + b"".join(card(100 + i, row) for i, row in enumerate(must))
    body += bytes([len(values)]) + b"".join(card(i, row) for i, row in enumerate(values))
    return actions.parse_select(duel.C.MSG_SELECT_SUM, body, actions.SelectContext()).selector


def fitting(values, target, must, mode, low, high):
    """Every set of cards that is an answer, found by trying all of them."""
    for count in range(len(values) + 1):
        for cards in itertools.combinations(range(len(values)), count):
            rows = [*must, *(values[i] for i in cards)]
            if not rows or not all(rows):
                continue
            least = [min(row) for row in rows]
            if (low <= count <= high and any(sum(one) == target for one in itertools.product(*rows)) if mode == 0
                    else sum(map(max, rows)) >= target > sum(least) - min(least)):
                yield cards


def test_a_sum_offers_the_cards_that_lead_to_an_answer():
    rng, answers = random.Random(7), 0
    for _ in range(1500):
        row = lambda: [rng.randint(1, 6) for _ in range(rng.choice((0, 1, 1, 1, 1, 2, 2)))]
        values, must = [row() for _ in range(rng.randint(0, 7))], [row() for _ in range(rng.choice((0, 0, 1, 2)))]
        prompt = values, rng.randint(0, 14), must, rng.choice((0, 0, 1)), rng.choice((0, 1, 1, 2)), rng.choice((1, 3, 99))
        good = set(fitting(*prompt))
        open_picks = [()]
        while open_picks:  # every way to pick
            picked = open_picks.pop()
            selector = sum_prompt(*prompt)
            for card in picked:
                response = selector.choose([action.code for action in selector.options()].index(card))
            if picked and picked in good:
                assert response == bytes([len(must) + len(picked)] + [0] * len(must) + list(picked))
                answers += 1
                continue
            assert not picked or response is None
            options = selector.options()
            wanted = sorted({one[len(picked)] for one in good if one[:len(picked)] == picked and one != picked})
            assert [action.code for action in options if not action.finish] == wanted
            assert [action.finish for action in options] == [False] * len(wanted) + [True] * (picked == () and () in good)
            open_picks += [(*picked, card) for card in wanted]
    assert answers > 1000


def test_a_sum_over_many_cards_is_found_at_once():
    """械刀婪魔皇断: a card of the hand gives 6, one of the extra deck 1. Trying every combination of these 25 cards took over a minute."""
    selector, picked, response = sum_prompt([[6]] * 10 + [[1]] * 15, 30), [], None
    while response is None:
        options = selector.options()
        picked.append(options[-1 if len(picked) % 2 else 0].code)
        response = selector.choose(len(options) - 1 if len(picked) % 2 == 0 else 0)
    assert response == bytes([len(picked), *picked]) and sum(6 if card < 10 else 1 for card in picked) == 30
    assert len(selector.ms.sums.known) < 5000
