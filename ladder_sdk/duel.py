"""Play one ladder match over the YGOPro protocol: one connection, one fresh client per game."""

import contextlib
import random
import socket
import time

from ._client.netduel import constants as C, protocol as P
from ._client.netduel.actions import SelectResult
from ._client.netduel.client import DuelError, NetDuelClient
from .observation import SeatHistory, revealed_cards
from .text import say


JOIN = 30  # seconds to get into the room; the server waits 90, so there is time to try again
CONNECT = 8  # and for the connection itself: where one way through the network is dead, the next try may take another


def keep_alive(sock):
    """Notice within about 40 seconds that the connection is dead, also while the opponent thinks and nothing is sent.
    Otherwise a computer that slept or changed its network would wait on and lose its match on time."""
    for level, name, value in ((socket.SOL_SOCKET, "SO_KEEPALIVE", 1), (socket.IPPROTO_TCP, "TCP_KEEPIDLE", 20),
                               (socket.IPPROTO_TCP, "TCP_KEEPALIVE", 20), (socket.IPPROTO_TCP, "TCP_KEEPINTVL", 5),
                               (socket.IPPROTO_TCP, "TCP_KEEPCNT", 4), (socket.IPPROTO_TCP, "TCP_USER_TIMEOUT", 40000)):
        if hasattr(socket, name):  # each system has some of them
            try:
                sock.setsockopt(level, getattr(socket, name), value)
            except OSError:
                pass


class Agent:
    """The participant's module. It has choose(state), which picks from a list, or open_seat(info), which reads the
    raw messages instead; new_game(info), game_over(result), pick_deck(names) and pick_turn(name) are optional."""

    name = "agent"

    def __init__(self, module, info):
        self.module, self.info, self.capture = module, info, []
        self.viewer, self.reveals = None, []
        self.open, self.seat, self.heard = getattr(module, "open_seat", None), None, []
        self.history = SeatHistory()
        start = getattr(module, "new_game", None)
        if start:
            start(dict(info))

    def choose(self, state):
        state.reveals = tuple(self.reveals)
        self.reveals.clear()
        choice = self.module.choose(state)
        if type(choice) is not int or not 0 <= choice < state.n:
            raise DuelError(say(f"choose(state) 要返回 0 到 {state.n - 1} 的整数，实际返回 {choice!r}",
                                f"choose(state) must return an integer from 0 to {state.n - 1}, not {choice!r}", 
                                f"choose(state) は 0～{state.n - 1} の整数を返してください（実際は {choice!r}）"))
        return choice

    def bind(self, client):
        """The game starts and the seat is known."""
        self.viewer = client.result.our_player
        self.reveals.clear()
        if self.open:
            self.seat = self.open(dict(self.info, player=client.result.our_player, main=list(client.main), extra=list(client.extra)))
            if not callable(getattr(self.seat, "answer", None)):
                raise DuelError(say("open_seat(info) 返回的对象要有 answer(messages) 方法", "the object open_seat(info) returns needs an answer(messages) method",
                                    "open_seat(info) が返すオブジェクトには answer(messages) メソッドが必要です"))

    def observe_game_message(self, msg, body):
        messages = self.history._projected(msg, bytes(body))
        if self.seat is not None:
            self.heard.extend(messages)
        elif self.viewer is not None:
            self.reveals.extend(revealed_cards(msg, body, self.viewer))

    def answer(self, msg, body, _context):
        """Give the seat everything heard since its last answer; the prompt is the last message."""
        heard, self.heard = self.heard, []
        response = self.seat.answer(heard)
        if not isinstance(response, bytes) or not response:
            raise DuelError(say(f"answer(messages) 要返回回复的 bytes，实际返回 {response!r}",
                                f"answer(messages) must return the response as bytes, not {response!r}",
                                f"answer(messages) は応答を bytes で返してください（実際は {response!r}）"))
        if msg == C.MSG_SELECT_CARD and len(body) >= 2 and body[1] == 0 and response.startswith(b"\xff"*4):
            raise DuelError(say("这次选卡不能取消", "This card selection cannot be cancelled",
                                "このカード選択はキャンセルできません"))
        if msg == C.MSG_SELECT_IDLECMD and int.from_bytes(response[:2], "little") == 8:
            raise DuelError(say("手动洗手牌不属于模型动作", "Manual hand shuffling is unavailable to the policy",
                                "手動での手札シャッフルは選択できません"))
        return SelectResult(msg, body[0], auto_response=response)

    def on_duel_end(self, result):
        end = getattr(self.module, "game_over", None)
        if end:
            end(result.as_dict())


def order(assignment):
    """Whether this side goes first, game by game. A server before 1.8 tells it of game 1 only; there the sides took turns."""
    return assignment.get("first") or [assignment["goes_first"], not assignment["goes_first"]]


class Match:
    """Two games on one connection. The server starts the second game by itself."""

    def __init__(self, assignment, module, cards, name, timeout=1800, finished=lambda result: None, joined=lambda: None):
        """finished(result) is called after each game, joined() once the room is entered."""
        self.assignment, self.module, self.cards, self.name = assignment, module, cards, name
        self.timeout, self.finished, self.joined = timeout, finished, joined
        self.played = assignment["played"]
        self.stream, self.left = None, False
        self.client = self._fresh()

    def _fresh(self):
        deck = self.assignment["deck"]
        info = {"match": self.assignment["id"], "game": self.played + 1, "deck": deck["name"], "goes_first": order(self.assignment)[self.played]}
        agent = Agent(self.module, info)
        name = "".join(c if ord(c) <= 0xFFFF else "?" for c in self.name)  # the protocol has 16 bits for a character
        client = NetDuelClient(
            self.assignment["host"], self.assignment["port"], name, deck["main"], deck["extra"],
            agent, seed=random.getrandbits(32), timeout=CONNECT, max_options=len(self.cards.cards) if self.cards is not None else 0,
            card_pool=self.cards, password=self.assignment["code"], allow_match_mode=True,
            track_board=not agent.open, selection_parser=agent.answer if agent.open else None)
        client.ctx.full_phase_menu = True
        client.ctx.full_card_sort_menu = True
        client.ctx.auto_end_phase_discard = False
        return client

    def _finish(self, payload):
        client = self.client
        client.result.lp = tuple(client._lp)
        if client.policy.open:  # the client counts the seat's answers as its own
            client.result.decisions, client.result.auto_responses = client.result.auto_responses, 0
        client.policy.on_duel_end(client.result)
        self.finished(client.result)
        self.played += 1
        self.last_win = bytes(payload)
        self.running = False
        if self.played < self.assignment["games"]:
            following = self._fresh()
            following.stream, following.host_info = self.stream, client.host_info
            following.lobby_pos, following.is_host, following._start_sent = client.lobby_pos, client.is_host, True
            self.client = following

    def _receive(self, op, payload):
        message = payload[0] if op == P.STOC.GAME_MSG and payload else None
        if message is not None:
            # Apply the training projection before either the board or
            # the participant's message reader observes this packet.
            pair = self.client.policy.history._packet(message, payload[1:])
            if pair is None:
                return
            message, body = pair
            payload = bytes([message]) + body
        if message == C.MSG_START:
            self.running = True
        elif message == C.MSG_WIN and not self.running:
            return  # the server may repeat the result
        if op == P.STOC.CHANGE_SIDE:
            deck = self.assignment["deck"]
            self.stream.send(P.CTOS.UPDATE_DECK, P.update_deck(deck["main"] + deck["extra"], []))
            return
        if op == P.STOC.ERROR_MSG and payload[0] == P.ERRMSG.JOINERROR:
            raise ConnectionError(say("服务器暂时进不去房间", "the room cannot be entered right now", "今はルームに入れません"))
        if op in (P.STOC.REPLAY, P.STOC.DUEL_END):
            self.over = self.played == self.assignment["games"]
            return
        if op in (P.STOC.WAITING_SIDE, P.STOC.CHAT):
            return
        self.client._handle(op, payload)
        if message == C.MSG_WIN:
            self._finish(payload)

    def leave(self):
        """From another thread: play() ends with an OSError at once, also while it waits for the server."""
        self.left = True
        if self.stream is not None:
            try:
                self.stream.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def play(self, waiting=contextlib.nullcontext):
        """Play until the match ends. Raises if the connection breaks before that. waiting() is entered around
        connecting, which leave() cannot end."""
        self.running, self.last_win, self.over = False, None, False
        try:
            with waiting():
                self.client.connect()
            self.stream = self.client.stream
            keep_alive(self.stream.sock)
            deadline = time.monotonic() + JOIN
            while self.played < self.assignment["games"]:
                if self.left:
                    raise ConnectionAbortedError
                joining = self.client.host_info is None
                left = deadline - time.monotonic() if joining else self.timeout
                try:
                    if left <= 0:
                        raise TimeoutError
                    op, payload = self.stream.recv(left)
                except TimeoutError:
                    raise TimeoutError(say("进房超时", "joining the room timed out", "入室がタイムアウトしました") if joining else
                                       say("服务器很久没有消息", "the server has been silent for too long", "サーバーから長時間応答がありません")) from None
                self._receive(op, payload)
                if joining and self.client.host_info is not None:
                    self.joined()
            deadline = time.monotonic() + 15
            while not self.over and time.monotonic() < deadline:  # the server records the replay from this connection
                try:
                    self._receive(*self.stream.recv(5))
                except (OSError, TimeoutError):
                    break
        finally:
            if self.stream is not None:
                self.stream.close()
