"""Training records and both live policies must receive the same seat observation."""

import gzip
import json
import struct
from types import SimpleNamespace

import pytest

from ladder_sdk import public_message, public_messages, revealed_cards
from ladder_sdk._client.netduel import constants as C
from ladder_sdk._client.netduel.actions import LegalAction
from ladder_sdk._client.netduel.board import ShadowBoard, parse_query_segments
from ladder_sdk._client.netduel.policy import DecisionState
from ladder_sdk.checking import RECORDED
from ladder_sdk.duel import Match, P


def words(*values):
    return struct.pack(f"<{len(values)}I", *values)


def segment(flags, *values):
    return words(8 + len(values) * 4, flags, *values)


@pytest.mark.parametrize("me", [0, 1])
@pytest.mark.parametrize("zone,shuffle,prefix", [(2, C.MSG_SHUFFLE_HAND, "oh"), (64, C.MSG_SHUFFLE_EXTRA, "ox")])
def test_public_code_uses_the_disclosed_slot_not_the_prompt_index(me, zone, shuffle, prefix):
    sent, calls = [], []
    def choose(state):
        assert [a.code for a in state.actions] == [0, 0, 0]
        assert [a.spec for a in state.actions] == [prefix + s for s in ("3", "1", "2")]
        got = [state.public_code(a) for a in state.actions]
        assert [state.public_code(i) for i in range(state.n)] == got
        calls.append((state, got))
        return 1
    assignment = dict(id=1, host="", port=0, code="", games=1, played=0, goes_first=not me,
                      deck=dict(name="sample", main=[123], extra=[]))
    match = Match(assignment, SimpleNamespace(choose=choose), SimpleNamespace(cards={}), "test", finished=lambda _: None)
    match.stream = match.client.stream = SimpleNamespace(send=lambda op, data: sent.append(bytes(data)))
    match.running = False
    other = 1-me
    start = bytes([me, 5]) + struct.pack("<2i4H", 8000, 8000, 40, 3, 40, 3)
    show = bytes([me, 1, 3]) + b"".join(struct.pack("<I3B", code, other, zone, k)
                                        for k, code in ((2, 456), (1, 123), (0, 123)))
    ask = bytes([me, 0, 1, 1, 3]) + b"".join(struct.pack("<I4B", 0, other, zone, i, 8) for i in (2, 0, 1))
    for msg, data in ((C.MSG_START, start), (C.MSG_NEW_TURN, b"\0"), (C.MSG_SELECT_CARD, ask),
                      (C.MSG_CONFIRM_CARDS, show), (C.MSG_SELECT_CARD, ask), (shuffle, bytes([other, 3])+bytes(12)),
                      (C.MSG_SELECT_CARD, ask)):
        match._receive(P.STOC.GAME_MSG, bytes([msg])+data)
    assert sent == [bytes([1, 1])]*3
    assert [v for _, v in calls] == [[0, 0, 0], [456, 123, 123], [0, 0, 0]]
    # A later update to the shared board does not alter the earlier snapshot.
    assert [s.public_code(0) for s, _ in calls] == [0, 456, 0]
    assert [s.reveals for s, _ in calls] == [(), revealed_cards(C.MSG_CONFIRM_CARDS, show, me), ()]
    assert [card.code for card in calls[1][0].reveals] == [456, 123, 123]
    assert all(card.zone == ("hand" if zone == 2 else "extra") and card.controller == other
               for card in calls[1][0].reveals)
    assert not match.client.board_problems


def test_public_code_never_uses_foreign_actions_or_a_hidden_deck_or_unknown_addresses():
    board = ShadowBoard()
    board.start(0, [], [])
    for zone in (C.LOCATION_HAND, C.LOCATION_DECK, C.LOCATION_EXTRA):
        board.apply(C.MSG_CONFIRM_CARDS, bytes([0, 0, 1])+struct.pack("<I3B", 123, 1, zone, 0))
    actions = [LegalAction(spec=s) for s in ("ox1", "oh1", "o1", "ox1a", "ox2", "", "h1")]
    actions += [LegalAction(code=222), LegalAction(finish=True)]
    def state(msg, viewer=0):
        return DecisionState(msg, viewer, viewer, actions, board=board)
    current = state(C.MSG_SELECT_UNSELECT_CARD)
    assert [current.public_code(a) for a in actions] == [123, 123, 0, 0, 0, 0, 0, 222, 0]
    assert state(C.MSG_SELECT_CARD, 1).public_code(0) == 0
    assert state(C.MSG_SELECT_IDLECMD).public_code(0) == 0
    with pytest.raises(IndexError):
        current.public_code(-1)
    with pytest.raises(ValueError):
        current.public_code(LegalAction(spec="ox1"))


def test_ambiguous_spec_stays_hidden_after_one_copy_was_picked():
    board = ShadowBoard()
    board.start(0, [], [])
    board.apply(C.MSG_CONFIRM_CARDS, bytes([0, 1, 1])+struct.pack("<I3B", 123, 1, 64, 0))
    rows = [LegalAction(spec="ox1"), LegalAction(spec="ox1", code=456)]
    def state(actions, all_rows):
        selector = SimpleNamespace(selection=lambda: SimpleNamespace(cards=all_rows))
        return DecisionState(C.MSG_SELECT_CARD, 0, 0, actions, disclosure=board.disclosure,
                             extra=dict(selector=selector))
    a = state(rows, rows)
    assert [a.public_code(i) for i in range(2)] == [0, 456]
    assert state(rows[:1], rows).public_code(0) == 0
    offline = state(rows[:1], rows[:1])
    board.apply(C.MSG_SHUFFLE_EXTRA, bytes([1, 1])+bytes(4))
    assert offline.public_code(0) == 123 and not state(rows[:1], rows[:1]).public_code(0)


def test_reveals_are_delivered_before_a_yes_no_even_after_shuffling():
    seen = []
    def choose(state):
        seen.append((state.reveals, state.board.disclosure.known_slots(0, 1, 2)))
        return 0
    assignment = dict(id=1, host="", port=0, code="", games=1, played=0, goes_first=True,
                      deck=dict(name="sample", main=[77], extra=[]))
    match = Match(assignment, SimpleNamespace(choose=choose), SimpleNamespace(cards={}), "test",
                  finished=lambda _: None)
    match.stream = match.client.stream = SimpleNamespace(send=lambda *_: None)
    match.running = False
    show = bytes([0, 0, 2])+struct.pack("<I3BI3B", 123, 1, 2, 0, 456, 1, 2, 1)
    ask = (C.MSG_SELECT_YESNO, bytes([0])+words(77*16+1))
    for msg, body in ((C.MSG_START, bytes([0, 5])+struct.pack("<2i4H", 8000,8000,40,0,40,0)),
                      (C.MSG_CONFIRM_CARDS, show), (C.MSG_SHUFFLE_HAND, bytes([1, 2])+bytes(8)), ask, ask):
        match._receive(P.STOC.GAME_MSG, bytes([msg])+body)
    assert seen == [(((1, 2, 123), (1, 2, 456)), {}), ((), {})]


def test_confirmation_visibility_and_complete_message_bounds():
    own = bytes([1, 0, 1])+struct.pack("<I3B", 77, 1, C.LOCATION_DECK, 0)
    assert not revealed_cards(C.MSG_CONFIRM_CARDS, own, 0)
    assert revealed_cards(C.MSG_CONFIRM_CARDS, own, 1)[0].zone == "deck"
    for msg, zone in ((C.MSG_CONFIRM_DECKTOP, 1), (C.MSG_CONFIRM_EXTRATOP, 64)):
        top = bytes([1, 2])+struct.pack("<I3BI3B", 123, 1, zone, 3, 0, 1, zone, 4)
        assert revealed_cards(msg, top, 0) == ((1, zone, 123),)
        assert not revealed_cards(msg, top[:-1], 0)
        assert not revealed_cards(msg, top+b'X', 0)
    assert not revealed_cards(C.MSG_MOVE, own, 1)


def test_conflicting_disclosures_retain_names_without_guessing_their_slot():
    board = ShadowBoard()
    board.start(0, [], [])
    body = bytes([0, 0, 3])+struct.pack("<I3BI3BI3B", 123, 1, 2, 0, 456, 1, 2, 0, 789, 1, 2, 1)
    board.apply(C.MSG_CONFIRM_CARDS, bytes([0, 0, 1])+body[3:10])
    board.apply(C.MSG_CONFIRM_CARDS, body)
    state = DecisionState(C.MSG_SELECT_CARD, 0, 0, [LegalAction(spec="oh1"), LegalAction(spec="oh2")], board=board)
    assert [c.code for c in revealed_cards(C.MSG_CONFIRM_CARDS, body, 0)] == [123, 456, 789]
    assert [state.public_code(i) for i in range(state.n)] == [0, 789]
    assert board.disclosure.known_slots(0, 1, 2) == {1: 789}
    assert board.disclosure.known_counts(0)[1, 2, 123] == 1
    assert board.disclosure.known_counts(0)[1, 2, 456] == 1


def test_inspecting_the_main_deck_does_not_reorder_a_confirmed_top():
    board = ShadowBoard()
    board.start(0, [456, 123, 123], [])
    board.apply(C.MSG_CONFIRM_DECKTOP, bytes([0, 1])+struct.pack("<I3B", 456, 0, 1, 0))
    show = bytes([0, 0, 3])+struct.pack("<I3BI3BI3B", 123, 0, 1, 0, 123, 0, 1, 1, 456, 0, 1, 2)
    board.apply(C.MSG_CONFIRM_CARDS, show)
    board.apply(C.MSG_CONFIRM_CARDS, show)
    assert board.disclosure.known_slots(0, 0, 1) == {0: 456}
    assert board.disclosure.known_counts(0)[0, 1, 123] == 2
    assert board.disclosure.known_counts(1)[0, 1, 123] == 0
    assert len(revealed_cards(C.MSG_CONFIRM_CARDS, show, 0)) == 3
    assert not revealed_cards(C.MSG_CONFIRM_CARDS, show, 1)


def test_move_hides_only_the_reason():
    head = words(123, 0x01000400, 0x01001000)
    for why in (0, 0x1042, 0x10000008, 0xffffffff):
        assert public_message(C.MSG_MOVE, head + words(why)) == (C.MSG_MOVE, head + words(0))
    for msg in (C.MSG_WIN, C.MSG_HINT, C.MSG_CHAINING, C.MSG_SELECT_CHAIN,
                C.MSG_SELECT_EFFECTYN, C.MSG_SELECT_OPTION, C.MSG_SELECT_IDLECMD, C.MSG_SELECT_BATTLECMD):
        body = bytes(range(17))
        assert public_message(msg, body) == (msg, body)


@pytest.mark.parametrize("message, body", [
    (C.MSG_MISSED_EFFECT, bytes.fromhex("00100005748fc102")),
    (C.MSG_RANDOM_SELECTED, bytes.fromhex("010100012108")),
    (C.MSG_RANDOM_SELECTED, bytes.fromhex("00020140020801400308")),
])
def test_notices_are_not_actions_or_chain_outcomes(message, body):
    notice = message, body
    retained = [(C.MSG_CHAIN_NEGATED, b"\x01"), (C.MSG_CHAIN_DISABLED, b"\x02"),
                (C.MSG_CHAIN_SOLVED, b"\x01"), (C.MSG_CHAIN_END, b""),
                (C.MSG_HINT, bytes.fromhex("0800a3a95705")),
                (C.MSG_SELECT_YESNO, b"\x00" + words(42))]
    assert public_message(*notice) is None
    packets = [notice, *retained[:2], notice, *retained[2:], notice]
    assert list(public_messages(iter(packets))) == retained
    assert list(public_messages(public_messages(packets))) == retained


def test_random_positions_never_link_the_reveal_to_a_hidden_hand():
    # An unordered group can contain duplicates. The game can report
    # the draw on either side of the shuffle, or echo the event twice.
    group = (C.MSG_CONFIRM_CARDS, bytes([1,0,3]) + b"".join(
        struct.pack("<I3B",code,0,C.LOCATION_DECK,i) for i,code in enumerate((7,7,11))))
    choice = C.MSG_RANDOM_SELECTED, bytes([1,1,0,C.LOCATION_DECK,2,8])
    shuffle = C.MSG_SHUFFLE_DECK, b"\x00"
    move = C.MSG_MOVE, words(0,0x08000100,0x08000200,0)
    decision = C.MSG_SELECT_YESNO, b"\x01" + words(42)
    for prefix in ([choice,shuffle],[shuffle,choice],[choice,choice,shuffle],[shuffle]):
        current = list(public_messages([group,*prefix,move,decision]))
        assert current == [group,shuffle,move,decision]
        assert [r.code for r in revealed_cards(*current[0],1)] == [7,7,11]
        assert not revealed_cards(*current[0],0)


@pytest.mark.parametrize("mask", [0, C.QUERY_REASON, C.QUERY_REASON_CARD, C.QUERY_REASON | C.QUERY_REASON_CARD])
@pytest.mark.parametrize("msg,header", [(C.MSG_UPDATE_DATA, bytes([1, 2])), (C.MSG_UPDATE_CARD, bytes([0, 4, 3]))])
def test_variable_updates_keep_every_other_field(mask, msg, header):
    before = C.QUERY_CODE | C.QUERY_LEVEL | C.QUERY_BASE_DEFENSE
    after = (C.QUERY_EQUIP_CARD | C.QUERY_TARGET_CARD | C.QUERY_OVERLAY_CARD | C.QUERY_COUNTERS |
             C.QUERY_OWNER | C.QUERY_STATUS | C.QUERY_LSCALE | C.QUERY_RSCALE | C.QUERY_LINK)
    previous = [77, 5, 0xffffffff]
    following = [1234, 1, 222, 2, 66, 77, 1, 0x30001, 1, 8, 3, 4, 5, 6]
    reasons = [value for flag, value in ((C.QUERY_REASON, 42), (C.QUERY_REASON_CARD, 99)) if mask & flag]
    old = segment(before | mask | after, *previous, *reasons, *following)
    new = segment(before | after, *previous, *following)
    prefix = suffix = b""
    if msg == C.MSG_UPDATE_DATA:
        # Empty, cached and concealed slots must remain distinct. Also
        # cover a second visible slot whose cache contained only reasons.
        prefix = words(4) + segment(0) + segment(0, 0, 0, 0)
        old += segment(mask, *reasons)
        new += segment(0)
        suffix = segment(C.QUERY_CODE, 45)
    src, dst = header + prefix + old + suffix, header + prefix + new + suffix
    assert public_message(msg, src) == (msg, dst)
    assert public_message(msg, dst) == (msg, dst)
    fields = parse_query_segments(dst[len(header):])
    assert all(not (x or {}).keys() & {"reason", "reason_card"} for x in fields)
    assert next(x for x in fields if x and x.get("code") == 77)["targets"] == [222]


@pytest.mark.parametrize("msg,payload", [
    (C.MSG_MOVE, bytes(15)), (C.MSG_UPDATE_DATA, bytes(1)), (C.MSG_UPDATE_CARD, bytes(2)),
    (C.MSG_UPDATE_DATA, bytes(2) + words(6) + b"ab"),
    (C.MSG_UPDATE_DATA, bytes(2) + segment(C.QUERY_REASON)),
    (C.MSG_UPDATE_CARD, bytes(3) + segment(C.QUERY_CODE | C.QUERY_REASON, 7)),
    (C.MSG_UPDATE_CARD, bytes(3) + words(100, 0)),
])
def test_bad_segments_cannot_shift_into_the_next_card(msg, payload):
    with pytest.raises(ValueError):
        public_message(msg, payload)


@pytest.mark.parametrize("raw", [False, True])
def test_training_matches_the_board_path_and_raw_path(raw):
    seen, decisions, sent = [], [], []
    class Seat:
        def answer(self, messages):
            decisions.append(messages)
            return words(1)

    module = SimpleNamespace(open_seat=lambda info: Seat()) if raw else SimpleNamespace(choose=lambda state: 0)
    assignment = dict(id=1, host="", port=0, code="", games=1, played=0, goes_first=True,
                      deck=dict(name="sample", main=[1], extra=[]))
    match = Match(assignment, module, SimpleNamespace(cards={}), "test", finished=lambda result: None)
    match.stream = match.client.stream = SimpleNamespace(send=lambda op, data: sent.append(bytes(data)))
    match.running = False
    if not raw:
        match.client.board.apply = lambda msg, body: seen.append((msg, body))
    messages = [
        (C.MSG_START, bytes([0, 5]) + struct.pack("<2i4H", 8000, 8000, 40, 0, 40, 0)),
        (C.MSG_NEW_TURN, bytes([0])),
        (C.MSG_MISSED_EFFECT, bytes.fromhex("00100005748fc102")),
        (C.MSG_RANDOM_SELECTED, bytes.fromhex("000101011a08")),
        (C.MSG_RANDOM_SELECTED, bytes.fromhex("00020140020801400308")),
        (C.MSG_MOVE, words(44, 0x08000100, 0x01000400, 0x801)),
        (C.MSG_UPDATE_CARD, bytes([0, 4, 0]) + segment(C.QUERY_CODE | C.QUERY_REASON, 44, 0x801)),
        (C.MSG_SELECT_YESNO, bytes([0]) + words(44 * 16 + 3)),
    ]
    for msg, body in messages:
        match._receive(P.STOC.GAME_MSG, bytes([msg]) + body)
    expected = list(public_messages(messages))
    assert all(msg not in (C.MSG_MISSED_EFFECT, C.MSG_RANDOM_SELECTED) for msg, _ in expected)
    assert (decisions[0] if raw else seen) == expected
    assert sent == [words(1)]


def test_every_packaged_example_is_already_normalized():
    for game in json.loads(gzip.decompress(RECORDED.read_bytes())):
        for text in game["messages"]:
            data = bytes.fromhex(text)
            assert public_message(data[0], data[1:]) == (data[0], data[1:])
