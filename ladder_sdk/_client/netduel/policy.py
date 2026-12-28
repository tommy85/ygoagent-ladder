"""Policies for the network client.

A policy is anything with ``choose(state) -> int``.  The index it returns is an
index into ``state.actions``, which is built by :mod:`.actions` and ordered
exactly like ``ygoenv``'s ``legal_actions_`` -- the same convention the offline
re-simulator recovers from recorded responses.

``RandomPolicy`` and ``FirstPolicy`` exist to validate the channel end to end
without a model in the loop; ``FirstPolicy`` is the same "always take option 0"
rule as ygoenv's ``GreedyAI``.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field

from . import constants as C

__all__ = [
    "DecisionState",
    "Policy",
    "RandomPolicy",
    "FirstPolicy",
    "ScriptedPolicy",
    "make_policy",
    "POLICIES",
]


@dataclass
class DecisionState:
    """Everything the client can tell a policy about one decision."""

    msg: int
    player: int  # who the engine is asking (always us)
    our_player: int  # our duel-side index
    actions: list
    board: object = None
    turn: int = 0
    phase: int = 0
    lp: tuple = (0, 0)
    extra: dict = field(default_factory=dict)
    #: 直接给一份**未掩码**的 ``StateSnapshot``。给了它，打分路径就不再经
    #: ``ShadowBoard`` 反推盘面——离线粒子（`mirrorforce/search`）手上是
    #: ``DuelDriver``，``state.capture`` 出来的就是这个类型，与语料侧同型。
    #:
    #: **掩码规则不受影响**：两条路都只经 ``worldmodel.state.mask_for`` 一处。
    #: ``ShadowBoard`` 从来不是过滤器，它是线上路径的状态容器；报文的分发过滤
    #: 在 ygopro 服务端（``single_duel.cpp``），不在这条路径上。
    snapshot: object = None
    #: 披露账本（``board`` 为空时由这里给）
    disclosure: object = None
    #: 回合方（``board`` 为空时由这里给）
    turn_player: int = 0
    # Cards displayed since the previous actual call to choose, including
    # read-only panels. A second pick is a new call, with its own snapshot.
    reveals: tuple = ()

    def __post_init__(self) -> None:
        # Snapshot exact, seat-visible bindings at the decision boundary.
        # The live board is mutable. A later reveal must not name a card
        # retrospectively on a previously recorded decision.
        self._shown: dict[str, int] = {}
        if (self.msg not in (C.MSG_SELECT_CARD, C.MSG_SELECT_UNSELECT_CARD)
                or self.our_player not in (0, 1) or self.player != self.our_player):
            return
        book = self.disclosure
        if self.board is not None:
            if getattr(self.board, "our_player", None) != self.our_player:
                return
            book = getattr(self.board, "disclosure", None)
        if book is None:
            return
        selector = self.extra.get("selector")
        selection = selector.selection() if selector is not None else None
        # Later rounds omit the earlier picks. Duplicate addresses must
        # remain ambiguous for the entire selection, even after one pick.
        offered = Counter(a.spec for a in selection.cards if a.spec) if selection else None
        current = Counter(a.spec for a in self.actions if a.spec)
        for prefix, zone in (("oh", C.LOCATION_HAND), ("ox", C.LOCATION_EXTRA)):
            slots = book.known_slots(self.our_player, 1 - self.our_player, zone)
            for slot, code in slots.items():
                spec = prefix + str(slot + 1)
                if (0 <= slot <= 255 and code > 0 and current[spec] == 1
                        and (offered is None or offered[spec] == 1)):
                    self._shown[spec] = int(code)

    def public_code(self, action) -> int:
        """Visible card passcode for a current action or its zero-based index.

        For a masked opposing hand or Extra Deck selection, use only a
        disclosure still bound to that exact slot. Unknown returns zero.
        This never changes the legal action, its index, or the wire bytes.
        """
        if type(action) is int:
            if not 0 <= action < self.n:
                raise IndexError("action index outside the current menu")
            action = self.actions[action]
        elif not any(row is action for row in self.actions):
            raise ValueError("expected an action from this decision")
        if action.finish or action.msg not in (0, self.msg):
            return 0
        if action.code:
            return int(action.code) & 0x7fffffff
        return self._shown.get(action.spec, 0)

    @property
    def n(self) -> int:
        return len(self.actions)


class Policy:
    name = "policy"

    def choose(self, state: DecisionState) -> int:  # pragma: no cover - interface
        raise NotImplementedError

    def on_duel_end(self, result) -> None:
        pass


class RandomPolicy(Policy):
    """Uniform over the legal actions."""

    name = "random"

    def __init__(self, seed: int = 0):
        self.rng = random.Random(seed)

    def choose(self, state: DecisionState) -> int:
        return self.rng.randrange(state.n)


class FirstPolicy(Policy):
    """Always the first option -- ygoenv's ``GreedyAI`` rule."""

    name = "first"

    def choose(self, state: DecisionState) -> int:
        return 0


class ScriptedPolicy(Policy):
    """Replays a fixed list of indices; used by the tests."""

    name = "scripted"

    def __init__(self, picks: list[int], fallback: int = 0):
        self.picks = list(picks)
        self.fallback = fallback
        self.pos = 0

    def choose(self, state: DecisionState) -> int:
        if self.pos < len(self.picks):
            idx = self.picks[self.pos]
            self.pos += 1
            return min(idx, state.n - 1)
        return min(self.fallback, state.n - 1)


POLICIES = {
    "random": RandomPolicy,
    "first": FirstPolicy,
}


def make_policy(name: str, seed: int = 0) -> Policy:
    if name not in POLICIES:
        raise ValueError(f"unknown policy {name!r}; have {sorted(POLICIES)}")
    cls = POLICIES[name]
    try:
        return cls(seed=seed)
    except TypeError:
        return cls()
