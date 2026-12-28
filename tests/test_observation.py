"""Training records and both live policies must receive the same seat observation."""

import gzip
import json
import struct
from types import SimpleNamespace

import pytest

from ladder_sdk import public_message, public_messages
from ladder_sdk._client.netduel import constants as C
from ladder_sdk._client.netduel.board import parse_query_segments
from ladder_sdk.checking import RECORDED
from ladder_sdk.duel import Match, P


def words(*values):
    return struct.pack(f"<{len(values)}I", *values)


def segment(flags, *values):
    return words(8 + len(values) * 4, flags, *values)


def test_move_hides_only_the_reason():
    head = words(123, 0x01000400, 0x01001000)
    for why in (0, 0x1042, 0x10000008, 0xffffffff):
        assert public_message(C.MSG_MOVE, head + words(why)) == (C.MSG_MOVE, head + words(0))
    for msg in (C.MSG_WIN, C.MSG_HINT, C.MSG_CHAINING, C.MSG_SELECT_CHAIN,
                C.MSG_SELECT_EFFECTYN, C.MSG_SELECT_OPTION, C.MSG_SELECT_IDLECMD, C.MSG_SELECT_BATTLECMD):
        body = bytes(range(17))
        assert public_message(msg, body) == (msg, body)


def test_missed_notice_is_not_an_action_or_a_chain_outcome():
    missed = C.MSG_MISSED_EFFECT, bytes.fromhex("00100005748fc102")
    retained = [(C.MSG_CHAIN_NEGATED, b"\x01"), (C.MSG_CHAIN_DISABLED, b"\x02"),
                (C.MSG_CHAIN_SOLVED, b"\x01"), (C.MSG_CHAIN_END, b""),
                (C.MSG_HINT, bytes.fromhex("0800a3a95705")),
                (C.MSG_SELECT_YESNO, b"\x00" + words(42))]
    assert public_message(*missed) is None
    packets = [missed, *retained[:2], missed, *retained[2:], missed]
    assert list(public_messages(iter(packets))) == retained
    assert list(public_messages(public_messages(packets))) == retained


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
        (C.MSG_MOVE, words(44, 0x08000100, 0x01000400, 0x801)),
        (C.MSG_UPDATE_CARD, bytes([0, 4, 0]) + segment(C.QUERY_CODE | C.QUERY_REASON, 44, 0x801)),
        (C.MSG_SELECT_YESNO, bytes([0]) + words(44 * 16 + 3)),
    ]
    for msg, body in messages:
        match._receive(P.STOC.GAME_MSG, bytes([msg]) + body)
    expected = list(public_messages(messages))
    assert all(msg != C.MSG_MISSED_EFFECT for msg, _ in expected)
    assert (decisions[0] if raw else seen) == expected
    assert sent == [words(1)]


def test_every_packaged_example_is_already_normalized():
    for game in json.loads(gzip.decompress(RECORDED.read_bytes())):
        for text in game["messages"]:
            data = bytes.fromhex(text)
            assert public_message(data[0], data[1:]) == (data[0], data[1:])
