"""Training records and both live policies must receive the same seat observation."""

import gzip
import json
import struct
from types import SimpleNamespace

import pytest

from ladder_sdk import CheckError, SeatHistory, public_message, public_messages, revealed_cards, validate_response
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
    assert [s.reveals for s, _ in calls] == [(), revealed_cards(*public_message(C.MSG_CONFIRM_CARDS, show), me), ()]
    assert [card.code for card in calls[1][0].reveals] == ([123,123,456] if zone==2 else [456,123,123])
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


def main_menu(me, shuffle):
    card = struct.pack("<I3B", 125, me, C.LOCATION_HAND, 0)
    effects = b"".join(card + words(125 * 16 + i) for i in (1, 3))
    return bytes([me]) + bytes(5) + bytes([2]) + effects + bytes([0, 1, shuffle])


@pytest.mark.parametrize("me", [0, 1])
def test_manual_shuffle_is_not_a_policy_command_or_trainable_label(me):
    raw = main_menu(me, 1)
    public = main_menu(me, 0)
    events = [(C.MSG_SHUFFLE_HAND, bytes([me, 2]) + words(125, 125))]
    for i in range(6):
        before = bytes([me]) + b"".join(
            bytes([1]) + struct.pack("<I3B", 11+j, me, 2, j) if j == i and j < 5 else bytes(1)
            for j in range(5))
        body = before + raw[6:]
        assert public_message(C.MSG_SELECT_IDLECMD, body) == (C.MSG_SELECT_IDLECMD, body[:-1]+bytes(1))
    for body in (raw, public):
        packets = [*events, (C.MSG_SELECT_IDLECMD, body)]
        assert list(public_messages(packets)) == [*events, (C.MSG_SELECT_IDLECMD, public)]
    for body in (b"", raw[:-1], raw+bytes([1]), bytes([2])+raw[1:],
                 raw[:2]+bytes([255])+raw[3:], raw[:-3]+bytes([2,0,1]), raw[:-1]+bytes([2])):
        assert public_message(C.MSG_SELECT_IDLECMD, body) == (C.MSG_SELECT_IDLECMD, body)
    assert public_message(C.MSG_SELECT_BATTLECMD, raw) == (C.MSG_SELECT_BATTLECMD, raw)


@pytest.mark.parametrize("me", [0,1])
@pytest.mark.parametrize("use_raw", [True,False])
def test_idle_effect_rows_and_raw_answer_share_the_same_mask(me,use_raw):
    def play(can_shuffle):
        sent,received = [],[]
        def answer(messages):
            received.append(messages[-1])
            return words((1<<16)+5)
        def choose(state):
            received.append([x.desc for x in state.actions[:2]])
            return 1
        module = SimpleNamespace(open_seat=lambda info:SimpleNamespace(answer=answer)) if use_raw else SimpleNamespace(choose=choose)
        assignment = dict(id=1,host="",port=0,code="",games=1,played=0,goes_first=not me,
                          deck=dict(name="test",main=[125,125],extra=[]))
        match = Match(assignment,module,SimpleNamespace(cards={}),"test")
        match.stream = match.client.stream = SimpleNamespace(send=lambda op,data:sent.append(bytes(data)))
        match.running = False
        match._receive(P.STOC.GAME_MSG,bytes([C.MSG_START,me,5])+struct.pack("<2i4H",8000,8000,40,0,40,0))
        match._receive(P.STOC.GAME_MSG,bytes([C.MSG_SELECT_IDLECMD])+main_menu(me,can_shuffle))
        assert received == [(C.MSG_SELECT_IDLECMD,main_menu(me,0)) if use_raw else [2001,2003]]
        assert sent == [words((1<<16)+5)]
    play(0)
    play(1)


@pytest.mark.parametrize("reply", [words(8),words(8)+bytes(60),words((3<<16)|8),bytes([8])])
def test_raw_seat_cannot_issue_manual_shuffle(reply):
    from ladder_sdk.duel import Agent,DuelError
    agent = Agent(SimpleNamespace(),{})
    agent.seat = SimpleNamespace(answer=lambda messages:reply)
    with pytest.raises(DuelError):
        agent.answer(C.MSG_SELECT_IDLECMD,main_menu(0,0),None)
    assert agent.answer(C.MSG_SELECT_CHAIN,bytes([0]),None).auto_response == reply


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


@pytest.mark.parametrize("player",[0,1])
def test_only_the_text_hint_is_suppressed(player):
    hints = [(C.MSG_HINT,bytes([kind,player])+words(1234)) for kind in range(1,12)]
    kept = [pair for pair in hints if pair[1][0]!=C.HINT_MESSAGE]
    assert public_message(*hints[1]) is None
    assert list(public_messages(hints)) == kept
    assert list(public_messages(kept)) == kept
    # A textual UI notice cannot cause an extra shuffle boundary.
    shuffle,move,*_,end = search_packets(player)
    assert list(public_messages([shuffle,hints[1],move,end])) == [move,end]
    assert list(public_messages([shuffle,hints[2],move,end])) == [shuffle,hints[2],move,end]


@pytest.mark.parametrize("player",[0,1])
@pytest.mark.parametrize("forced",[0,1])
def test_chain_keeps_all_rows_and_reply_indices_but_zeroes_both_timing_masks(player,forced):
    option = struct.pack("<2BI4BI", 0,forced,123,player,16,7,5,123*16+2)
    header = bytes([player,2,0x7f])
    msg = C.MSG_SELECT_CHAIN
    correct = (msg,header+bytes(8)+option*2)
    for masks in ((0x8001,6154),(0xffffffff,0),(0,0)):
        pair = msg,header+words(*masks)+option*2
        assert public_message(*pair)==correct
        assert list(public_messages([pair]))==[correct]
        for n in (0,1):
            validate_response(*correct,words(n))
        with pytest.raises(CheckError):
            validate_response(*correct,words(2))
        if forced:
            with pytest.raises(CheckError):
                validate_response(*correct,words(0xffffffff))
        else:
            validate_response(*correct,words(0xffffffff))
    assert list(public_messages([correct]))==[correct]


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


def main_group(owner, cards, indices):
    return C.MSG_CONFIRM_CARDS, bytes([1-owner,0,len(cards)]) + b"".join(
        struct.pack("<I3B", code, owner, C.LOCATION_DECK, i) for code,i in zip(cards,indices))


def search_packets(player, *, known=False, sequence=0):
    hand = bytes([player, C.LOCATION_HAND])
    shuffle = C.MSG_SHUFFLE_DECK, bytes([player])
    move = C.MSG_MOVE, struct.pack("<I8BI", 77 if known else 0,
                                   player,1,sequence,8,player,2,2,10,0)
    return [shuffle,move,(C.MSG_UPDATE_CARD, hand + b"\x02" + words(4)),
            (C.MSG_SHUFFLE_HAND, bytes([player,3])+bytes(12)),
            (C.MSG_UPDATE_DATA, hand+words(4,4,4)),shuffle]


@pytest.mark.parametrize("owner",[0,1])
@pytest.mark.parametrize("known",[False,True])
def test_unordered_deck_exit_uses_no_physical_address(owner,known):
    shuffle,expected,*_ = search_packets(owner,known=known)
    for index in (0,14,36,37):
        _,move,*_ = search_packets(owner,known=known,sequence=index)
        assert list(public_messages([move])) == [expected]
        assert list(public_messages([shuffle,move,shuffle])) == [expected,shuffle]
        assert list(public_messages([expected,shuffle])) == [expected,shuffle]
    for loc in (2,4,8,16,32,64,0x84,0xc0):
        move = C.MSG_MOVE,struct.pack("<I8BI",123,owner,loc,9,8,owner,16,3,5,0)
        assert list(public_messages([move])) == [move]
    for source,dest in ((1,1),(5,16),(8,1),(10,1)):
        move = C.MSG_MOVE,struct.pack("<I8BI",123,owner,1,9,source,owner,dest,3,5,0)
        assert list(public_messages([move])) == [move]


@pytest.mark.parametrize("owner",[0,1])
def test_known_deck_position_is_preserved_until_a_real_invalidation(owner):
    shuffle,move,*_ = search_packets(owner,sequence=37)
    canonical = search_packets(owner)[1]
    ask = C.MSG_SELECT_YESNO,bytes([owner])+words(123)
    for boundary in ((C.MSG_CONFIRM_DECKTOP,bytes([owner,1])+struct.pack("<I3B",77,owner,1,37)),
                     (C.MSG_UPDATE_CARD,bytes([owner,1,37])+segment(C.QUERY_CODE,77)),
                     (C.MSG_MOVE,struct.pack("<I8BI",77,owner,2,1,8,owner,1,37,8,0))):
        assert list(public_messages([boundary,ask,move])) == [boundary,ask,move]
        history = SeatHistory()
        assert list(history.feed(*boundary))==[boundary]
        assert list(history.feed(*ask))==[ask]
        assert list(history.feed(*shuffle))==[shuffle]
        assert list(history.feed(*move))==[canonical]
    reverse = C.MSG_REVERSE_DECK,b""
    assert list(public_messages([reverse,move,reverse,move]))==[reverse,move,reverse,canonical]


@pytest.mark.parametrize("owner",[0,1])
def test_display_ordinals_and_empty_updates_do_not_expose_a_deck_slot(owner):
    _,move,*_ = search_packets(owner,sequence=37)
    public = search_packets(owner)[1]
    mixed = C.MSG_CONFIRM_CARDS, bytes([1-owner,0,2])+struct.pack(
        "<I3BI3B",33,owner,C.LOCATION_HAND,5,77,owner,C.LOCATION_DECK,14)
    two_decks = C.MSG_CONFIRM_CARDS, bytes([owner,0,2])+struct.pack(
        "<I3BI3B",33,1-owner,C.LOCATION_DECK,5,77,owner,C.LOCATION_DECK,37)
    for prior in (mixed,two_decks,main_group(owner,[77,81],[13,37]),
                  (C.MSG_UPDATE_CARD,bytes([owner,1,37])+words(4)),
                  (C.MSG_UPDATE_DATA,bytes([owner,1])+words(4)),
                  (C.MSG_DECK_TOP,bytes([owner,0])+words(77|0x80000000))):
        assert list(public_messages([prior,move]))==[public_message(*prior),public]
    top = C.MSG_CONFIRM_DECKTOP,bytes([owner,1])+struct.pack("<I3B",77,owner,1,37)
    assert list(public_messages([top,mixed,move]))[-1]==move


@pytest.mark.parametrize("owner",[0,1])
def test_draw_swap_and_secret_sort_expire_only_the_affected_positions(owner):
    _,move,*_ = search_packets(owner,sequence=37)
    public = search_packets(owner)[1]
    top = C.MSG_CONFIRM_DECKTOP,bytes([owner,1])+struct.pack("<I3B",77,owner,1,37)
    for p in (0,1):
        for event in ((C.MSG_DRAW,bytes([p,1])+words(0)),
                      (C.MSG_SWAP_GRAVE_DECK,bytes([p])),
                      (C.MSG_MOVE,struct.pack("<I8BI",0,p,1,37,8,p,1,37,8,0))):
            assert list(public_messages([top,event,move]))[-1]==(move if p!=owner else public)
    assert list(public_messages([top,move,move]))==[top,move,public]


@pytest.mark.parametrize("owner",[0,1])
def test_partial_draw_preserves_the_other_known_positions_across_questions(owner):
    start = C.MSG_START,bytes([owner,5])+struct.pack("<2i4H",8000,8000,38,2,38,4)
    top = C.MSG_CONFIRM_DECKTOP,bytes([owner,2])+struct.pack(
        "<I3BI3B",77,owner,1,37,91,owner,1,36)
    draw = C.MSG_DRAW,bytes([owner,1])+words(77)
    ask = C.MSG_SELECT_YESNO,bytes([owner])+words(5)
    keep = search_packets(owner,sequence=36)[1]
    query = C.MSG_UPDATE_CARD,bytes([owner,1,36])+segment(C.QUERY_CODE,91)
    for prefix in ([top],[start,top],[start,query]):
        stream = [*prefix,draw,ask,keep]
        assert list(public_messages(stream))==stream
        a = SeatHistory()
        for event in stream[:-1]:
            list(a.feed(*event))
        assert list(a.feed(*keep))==[keep]
        assert list(a.feed(*search_packets(owner,sequence=17)[1])) == [search_packets(owner)[1]]
    # A returned card at the bottom stays there when the top card leaves.
    bottom = C.MSG_MOVE,struct.pack("<I8BI",33,owner,16,0,5,owner,1,0,8,0)
    after = list(public_messages([start,bottom,draw,search_packets(owner,sequence=21)[1]]))
    assert after[-1]==search_packets(owner,sequence=1)[1]


@pytest.mark.parametrize("owner",[0,1])
def test_unidentified_move_cannot_take_the_plaintext_from_a_known_slot(owner):
    top = C.MSG_CONFIRM_DECKTOP,bytes([owner,2])+struct.pack("<I3BI3B",77,owner,1,0,91,owner,1,37)
    def move(i):
        return search_packets(owner,sequence=i)[1]
    # Sequence zero already identifies 77. Positions 12 and 20 are
    # interchangeable, and their departure shifts 37 to 36.
    for i in (12,20):
        stream = list(public_messages([top,move(i),move(36)]))
        assert stream==[top,move(1),move(36)]
        assert list(public_messages(stream))==stream
    board = ShadowBoard()
    board.start(1-owner,[11]*38,[])
    for packet in public_messages([top,move(20)]):
        board.apply(*packet)
    assert board.disclosure.known_slots(1-owner,owner,1)=={0:77,36:91}


@pytest.mark.parametrize("owner", [0, 1])
def test_unordered_main_group_and_redundant_deck_shuffle(owner):
    ygo = main_group(owner,[77,7,7],[21,13,1])
    md = main_group(owner,[7,77,7],[1,0,2])
    canonical = main_group(owner,[7,7,77],[0,1,2])
    assert public_message(*md) == public_message(*ygo) == canonical
    assert [c.code for c in revealed_cards(*canonical,1-owner)] == [7,7,77]
    assert not revealed_cards(*canonical,owner)
    mystery = C.MSG_RANDOM_SELECTED,bytes([1-owner,1,owner,1,21,8])
    for known in (False,True):
        first,*rest = search_packets(owner,known=known)
        end = C.MSG_CHAIN_SOLVED,b"\x01"
        expected = [canonical,*rest,end]
        for batch in ([ygo,mystery,first,*rest,end], [ygo,first,mystery,*rest,end], [md,*rest,end]):
            assert list(public_messages(batch)) == expected
        assert list(public_messages(expected)) == expected
        assert list(public_messages([first,rest[0],first])) == [rest[0],first]
    for zone in (C.LOCATION_GRAVE,C.LOCATION_REMOVED,C.LOCATION_EXTRA,C.LOCATION_MZONE):
        body = bytes([1-owner,0,2]) + struct.pack("<I3BI3B",77,owner,zone,3,7,owner,zone,0)
        assert public_message(C.MSG_CONFIRM_CARDS,body) == (C.MSG_CONFIRM_CARDS,body)
    for group in (main_group(owner,[77,7],[1,1]), main_group(owner,[0,7],[1,2])):
        assert public_message(*group) == group


@pytest.mark.parametrize("owner", [0, 1])
def test_never_coalesce_across_decisions_known_positions_or_other_operations(owner):
    first,move,refresh,hand,all_cards,last = search_packets(owner)
    other = C.MSG_SHUFFLE_DECK, bytes([1-owner])
    top = C.MSG_CONFIRM_DECKTOP, bytes([1-owner,2])+struct.pack("<I3BI3B",99,owner,1,2,5,owner,1,1)
    assert public_message(*top) == top
    for notice in (top,(C.MSG_DECK_TOP,bytes([owner,0])+words(123)),(C.MSG_REVERSE_DECK,b"")):
        packets = [notice,first,move,last]
        assert list(public_messages(packets)) == packets
    for boundary in ((C.MSG_SELECT_YESNO,bytes([owner])+words(0)), (C.MSG_DRAW,bytes([owner,1])+words(0)),
                     top, (C.MSG_CHAIN_SOLVED,b"\x01"),other,
                     (C.MSG_UPDATE_CARD,bytes([owner,1,0])+words(4)),(C.MSG_UPDATE_DATA,bytes([owner,16])+words(4)),
                     (C.MSG_SHUFFLE_HAND,bytes([1-owner,1])+words(0))):
        batch = [first,move,boundary,last]
        assert list(public_messages(batch)) == batch
    for batch in ([first,first], [first,move,move,last], [first,move,other],
                  [first,move,refresh,hand,all_cards], [first,search_packets(1-owner)[1],last],
                  [first,move,hand,hand,last]):
        assert list(public_messages(batch)) == batch
    # No access to future packets is allowed at a decision boundary.
    def source():
        yield first
        yield C.MSG_SELECT_YESNO, bytes([owner])+words(0)
        raise AssertionError("read past the decision")
    stream = public_messages(source())
    assert next(stream) == first
    assert next(stream)[0] == C.MSG_SELECT_YESNO


def test_board_invalidates_deck_immediately_and_raw_seat_matches_training():
    gamer = []
    class Seat:
        def answer(self, messages):
            gamer.extend(messages)
            return words(1)
    assignment = dict(id=1, host="", port=0, code="", games=1, played=0, goes_first=True,
                      deck=dict(name="sample", main=[1], extra=[]))
    start = C.MSG_START,bytes([0,5])+struct.pack("<2i4H",8000,8000,40,0,40,0)
    prompt = C.MSG_SELECT_YESNO,bytes([0])+words(42)
    group = main_group(1,[77,7,7],[23,7,3])
    packets = [start,group,*search_packets(1),prompt]
    for raw in (False,True):
        states = []
        module = SimpleNamespace(open_seat=lambda info: Seat()) if raw else SimpleNamespace(
            choose=lambda state: states.append(state.reveals) or 0)
        match = Match(assignment,module,SimpleNamespace(cards={}),"test")
        match.stream = match.client.stream = SimpleNamespace(send=lambda *_:None)
        match.running = False
        for i,(msg, body) in enumerate(packets):
            if not raw and i == 2:
                ledger = match.client.board.disclosure
                ledger.observe_confirm(bytes([1,1])+struct.pack("<I3B",33,1,1,5),C.MSG_CONFIRM_DECKTOP)
                assert ledger.known_slots(0,1,1) == {5:33}
            match._receive(P.STOC.GAME_MSG,bytes([msg])+body)
            if not raw and i == 2:
                assert not ledger.known_slots(0,1,1)
        if raw:
            assert gamer == list(public_messages(packets))
            assert [m for m,_ in gamer].count(C.MSG_SHUFFLE_DECK) == 1
        else:
            assert [[x.code for x in group] for group in states] == [[7,7,77]]


@pytest.mark.parametrize("owner",[0,1])
@pytest.mark.parametrize("first",[C.LOCATION_HAND,C.LOCATION_DECK])
def test_group_from_hand_and_deck_preserves_the_audience_and_only_hand_positions(owner,first):
    viewer = 1-owner
    def packet(rows):
        return C.MSG_CONFIRM_CARDS, bytes([viewer,1,len(rows)]) + b"".join(
            struct.pack("<I3B", code, owner, z, slot) for code,z,slot in rows)
    h = [(77,2,5),(99,2,0)]
    d = [(0x80000004,1,0),(23,1,8),(4,1,7)]
    raw = packet([h[0],*d,h[1]] if first==2 else [d[1],h[0],h[1],d[0],d[2]])
    deck = [(4,1,0),(0x80000004,1,1),(23,1,2)]
    group = packet(h[::-1]+deck if first==2 else deck+h[::-1])
    assert public_message(*raw) == group
    assert list(public_messages([raw])) == [group]
    assert list(public_messages([group])) == [group]
    assert [c.code for c in revealed_cards(*group,viewer)] == (
        [99,77,4,4,23] if first==2 else [4,4,23,99,77])
    assert bool(revealed_cards(*group,owner)) == (first==C.LOCATION_HAND)
    for seen in (raw,group):
        board = ShadowBoard()
        board.start(viewer,[],[])
        top = bytes([owner,1])+struct.pack("<I3B", 444,owner,1,0)
        board.apply(C.MSG_CONFIRM_DECKTOP,top)
        board.apply(*seen)
        board.apply(*seen)
        ledger = board.disclosure
        for p in (viewer,owner):
            public = p==viewer or first==C.LOCATION_HAND
            assert ledger.known_slots(p,owner,1) == {0:444}
            assert ledger.known_counts(p)[owner,1,4] == 2*int(public)
            assert ledger.known_slots(p,owner,2) == ({0:99,5:77} if public else {})
        board.apply(C.MSG_SHUFFLE_HAND,bytes([owner,6])+bytes(24))
        assert not ledger.known_slots(viewer,owner,2)
        assert ledger.known_slots(viewer,owner,1) == {0:444}
    for rows in ([*h,d[0],d[0]], [*h,(0,1,1)], [*d,(99,64,0)]):
        assert public_message(*packet(rows))==packet(rows)
    for rows in ([*h,d[0],d[0]], [d[0],*h,(0,1,1)], [*d,h[0],h[0]]):
        board = ShadowBoard()
        board.start(viewer,[],[])
        board.apply(C.MSG_CONFIRM_DECKTOP,top)
        board.apply(*packet(rows))
        assert board.disclosure.known_slots(viewer,owner,1) == {0:444}


def test_pre_projection_ledger_cannot_be_treated_as_the_current_calibration():
    from ladder_sdk._client.netduel.disclosure import ledger_stamp, require_current_ledger_schema
    stamp = ledger_stamp()
    assert require_current_ledger_schema(stamp,where="sample") == "mirrorforce_disclosure_ledger/v6"
    with pytest.raises(ValueError, match="calibration"):
        require_current_ledger_schema({"disclosure_ledger_schema":"mirrorforce_disclosure_ledger/v5"},where="sample")


def test_deck_group_preserves_flags_but_sorts_by_the_disclosed_identity():
    before = main_group(1,[77,7|0x80000000,7],[42,1,9])
    after = main_group(1,[7,7|0x80000000,77],[0,1,2])
    assert public_message(*before) == after
    assert [r.code for r in revealed_cards(*after,0)] == [7,7,77]


def test_chunked_observation_has_the_same_history_and_flushes_its_tail_once():
    first,move,refresh,hand,all_cards,last = search_packets(1)
    prompt = C.MSG_SELECT_YESNO, b"\x00"+words(8)
    raw = [first,move,refresh,hand,all_cards,last,prompt,first,move,refresh]
    expected = list(public_messages(raw))
    for cut in range(len(raw)+1):
        history = SeatHistory()
        delivered = []
        for part in (raw[:cut],raw[cut:]):
            for packet in part:
                delivered.extend(history.feed(*packet))
                if packet == prompt:
                    assert delivered[-1] == prompt
        delivered.extend(history.finish())
        assert delivered == expected and not history.finish()


def test_match_wait_advertises_the_observation_contract(monkeypatch):
    from ladder_sdk import lobby
    monkeypatch.setattr(lobby.urllib.request,"urlopen",lambda request, **kw:request)
    client = lobby.Lobby("http://localhost")
    headers = dict(client._open("/api/wait",{}).header_items())
    assert headers.get("X-ladder-observation") == str(SeatHistory.projection) == "5"
    assert "X-ladder-observation" not in dict(client._open("/api/check",{}).header_items())


def test_recorded_preview_is_exact_and_separate_from_live_history():
    text = C.MSG_HINT, bytes([C.HINT_MESSAGE,1])+words(7)
    prompt = C.MSG_SELECT_CHAIN, bytes([1,0,0])+words(87,5)
    rawmove = C.MSG_MOVE, words(0)+bytes([1,1,36,8,1,2,4,8])+words(91)
    move = C.MSG_MOVE, rawmove[1][:12]+words(0)
    hidden = C.MSG_MOVE, words(0)+bytes([1,1,0,8,1,2,4,8])+words(0)
    shuffle = C.MSG_SHUFFLE_DECK, b"\x01"
    packets = [text,shuffle,rawmove,shuffle,prompt]
    for version,expected in ((3,[text,move,shuffle,prompt]),(4,[hidden,shuffle,(16,bytes([1])+bytes(10))])):
        history = SeatHistory.for_trace(version)
        assert history.projection == version
        assert [pair for packet in packets for pair in history.feed(*packet)] == expected
        assert not history.finish()
    assert list(public_messages(packets)) == expected
    boundary = [shuffle,text,rawmove,shuffle,prompt]
    legacy = SeatHistory.for_trace(3)
    assert [item for packet in boundary for item in legacy.feed(*packet)] == [shuffle,text,move,shuffle,prompt]
    assert list(public_messages(boundary)) == [hidden,shuffle,(16,bytes([1])+bytes(10))]
    for bad in (None,True,3.0,"4",2,6):
        with pytest.raises(ValueError):
            SeatHistory.for_trace(bad)


@pytest.mark.parametrize("owner",[0,1])
def test_position_guards_survive_multiple_questions_and_reprojection(owner):
    s,m,r,h,a,_ = search_packets(owner)
    q = C.MSG_SELECT_YESNO,bytes([1-owner])+words(7)
    hand = (C.MSG_CONFIRM_CARDS,bytes([1-owner,0,1])+struct.pack("<I3B",77,owner,2,0))
    insert = C.MSG_MOVE,struct.pack("<I8BI",0,owner,2,0,10,owner,1,14,8,0)
    mixed = (C.MSG_CONFIRM_CARDS,bytes([1-owner,0,2])
             +struct.pack("<I3BI3B",33,owner,2,5,77,owner,1,14))
    # The hand address remains 5. The deck address is only a display
    # ordinal, but this mixed group remains a shuffle boundary.
    assert public_message(*mixed) == (mixed[0], mixed[1][:-1]+b"\0")
    for origin in ([hand,insert],[public_message(*mixed)]):
        packets = [*origin,q,s,m,r,h,a,s,q]
        assert list(public_messages(packets)) == packets
        assert list(public_messages([*packets,s,m,s,q])) == [*packets,m,s,q]
    for batch,expected in (([s,s,m,s,q],[s,s,m,s,q]),([s,m,s,m,s,q],[m,s,m,s,q]),
                           ([s,m,r,h,a,s,m,s,q],[m,r,h,a,s,m,s,q]),([s,m,s,s],[m,s,s])):
        assert list(public_messages(batch)) == expected
        assert list(public_messages(expected)) == expected
    for unrelated in ((C.MSG_UPDATE_DATA,bytes([1-owner,16])+words(4)),
                      (C.MSG_UPDATE_CARD,bytes([owner,4,1])+words(4)),
                      search_packets(1-owner)[0],search_packets(1-owner)[1]):
        expected = [unrelated,m,s,q]
        assert list(public_messages([unrelated,s,m,s,q])) == expected
        assert list(public_messages(expected)) == expected


@pytest.mark.parametrize("owner", [0,1])
def test_a_previous_return_keeps_its_first_shuffle_across_decisions(owner):
    """One continuous history per game, even if open_seat is fed in chunks."""
    back = C.MSG_MOVE, struct.pack("<I8BI",0,owner,C.LOCATION_REMOVED,0,5,owner,C.LOCATION_DECK,31,10,0)
    ask = C.MSG_SELECT_YESNO, bytes([1-owner])+words(0)
    show = main_group(owner,[9,2,2],[19,11,7])
    ordered = main_group(owner,[2,2,9],[0,1,2])
    omitted = C.MSG_RANDOM_SELECTED, bytes([1-owner,1,owner,C.LOCATION_DECK,19,8])
    shuffled, *transfer = search_packets(owner)
    chunks = [[back,ask], [ask], [show,omitted,shuffled,*transfer,ask], [shuffled,*transfer,ask]]
    expected = [[back,ask], [ask], [ordered,shuffled,*transfer,ask], [*transfer,ask]]
    history = SeatHistory()
    for chunk, want in zip(chunks,expected):
        assert [out for kind,body in chunk for out in history.feed(kind,body)] == want
    assert not history.finish()
    assert list(public_messages(sum(chunks,[]))) == sum(expected,[])
    # Starting at the last decision loses the preceding order evidence.
    assert list(public_messages(chunks[2])) == [ordered,*transfer,ask]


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
        (C.MSG_HINT,bytes([C.HINT_MESSAGE,0])+words(123)),
        (C.MSG_HINT,bytes([C.HINT_SELECTMSG,0])+words(456)),
        (C.MSG_MOVE, words(44, 0x08250100, 0x01000400, 0x801)),
        (C.MSG_UPDATE_CARD, bytes([0, 4, 0]) + segment(C.QUERY_CODE | C.QUERY_REASON, 44, 0x801)),
        (C.MSG_SELECT_YESNO, bytes([0]) + words(44 * 16 + 3)),
    ]
    for msg, body in messages:
        match._receive(P.STOC.GAME_MSG, bytes([msg]) + body)
    expected = list(public_messages(messages))
    assert all(msg not in (C.MSG_MISSED_EFFECT, C.MSG_RANDOM_SELECTED) for msg, _ in expected)
    assert (decisions[0] if raw else seen) == expected
    assert sent == [words(1)]


@pytest.mark.parametrize("me", [0,1])
@pytest.mark.parametrize("raw", [False,True])
def test_attack_target_order_and_reply_match_with_or_without_command_rollback(me, raw):
    other = 1-me
    rows = b"".join(struct.pack("<I4B",0,other,C.LOCATION_MZONE,z,4) for z in (2,6))
    ask = bytes([me,2,1,1,2])+rows
    committed = bytes([me,0,1,1,2])+rows
    control = [(C.MSG_START,bytes([me,5])+struct.pack("<2i4H",8000,8000,40,0,40,0)),
               (C.MSG_NEW_TURN,bytes([me])), (C.MSG_HINT,bytes([3,me])+words(549))]
    expected = control + [(C.MSG_SELECT_CARD,committed)]
    for body in (ask,committed):
        sent,received = [],[]
        class Seat:
            def answer(self, messages):
                received.append(messages)
                return bytes([1,1])
        def choose(state):
            received.append([a.spec for a in state.actions])
            return 1
        module = SimpleNamespace(open_seat=lambda info:Seat()) if raw else SimpleNamespace(choose=choose)
        assignment = dict(id=1,host="",port=0,code="",games=1,played=0,goes_first=not me,
                          deck=dict(name="test",main=[1],extra=[]))
        match = Match(assignment,module,SimpleNamespace(cards={}),"test")
        match.stream = match.client.stream = SimpleNamespace(send=lambda op,data:sent.append(bytes(data)))
        match.running = False
        inputs = control+[(C.MSG_SELECT_CARD,body)]
        assert list(public_messages(inputs)) == expected
        for msg,data in inputs:
            match._receive(P.STOC.GAME_MSG,bytes([msg])+data)
        assert received == [expected if raw else ["om3","om7"]]
        assert sent == [bytes([1,1])]


@pytest.mark.parametrize("response", [b"\xff"*4, b"\xff"*4 + bytes(60)])
def test_raw_response_cannot_roll_back_a_committed_attack(response):
    from ladder_sdk.duel import DuelError
    for flag in (0,1,2):
        sent = []
        module = SimpleNamespace(open_seat=lambda info:SimpleNamespace(answer=lambda messages:response))
        assignment = dict(id=1,host="",port=0,code="",games=1,played=0,goes_first=True,
                          deck=dict(name="test",main=[1],extra=[]))
        match = Match(assignment,module,SimpleNamespace(cards={}),"test")
        match.stream = match.client.stream = SimpleNamespace(send=lambda op,data:sent.append(bytes(data)))
        match.running = False
        match._receive(P.STOC.GAME_MSG,bytes([C.MSG_START,0,5])+struct.pack("<2i4H",8000,8000,40,0,40,0))
        ask = bytes([C.MSG_SELECT_CARD,0,flag,1,1,1])+struct.pack("<I4B",0,1,4,2,1)
        if flag == 1:
            match._receive(P.STOC.GAME_MSG,ask)
            assert sent == [response]
        else:
            with pytest.raises(DuelError):
                match._receive(P.STOC.GAME_MSG,ask)
            assert not sent


def test_command_rollback_is_specific_to_one_opposing_monster():
    row = struct.pack("<I4B",0,1,C.LOCATION_MZONE,6,8)
    ask = bytes([0,2,1,1,1])+row
    assert public_message(C.MSG_SELECT_CARD,ask)[1] == bytes([0,0,1,1,1])+row
    for pos,value in ((0,2),(1,1),(1,3),(2,0),(3,2),(4,0),(4,2),(9,0),(10,C.LOCATION_HAND),(11,7)):
        data = ask[:pos]+bytes([value])+ask[pos+1:]
        assert public_message(C.MSG_SELECT_CARD,data) == (C.MSG_SELECT_CARD,data)
    for msg in (C.MSG_SELECT_TRIBUTE,C.MSG_SELECT_UNSELECT_CARD):
        assert public_message(msg,ask) == (msg,ask)
    replay = (C.MSG_SELECT_YESNO,bytes([0])+words(30))
    assert public_message(*replay) == replay


@pytest.mark.parametrize("me", [0, 1])
@pytest.mark.parametrize("case", ["field", "before", "after", "later"])
def test_anonymous_deck_departures_use_the_right_proof(me, case):
    from ladder_sdk._client.netduel import constants as C
    from ladder_sdk._client.netduel.board import ShadowBoard

    board = ShadowBoard()
    board.start(me, [11, 11, 22, 33], [])
    board.apply(C.MSG_CHAIN_SOLVING, b"\1")

    def choose(*codes):
        offers = b"".join(struct.pack("<I4B", c, me, C.LOCATION_DECK, i, 8) for i, c in enumerate(codes))
        board.apply(C.MSG_SELECT_CARD, bytes([me, 0, 1, len(codes), len(codes)]) + offers)
        board.observe_response(bytes([len(codes), *range(len(codes))]))

    if case != "before":
        choose(11, 22)
    target = C.LOCATION_MZONE if case == "field" else C.LOCATION_HAND
    board.apply(C.MSG_MOVE, struct.pack("<I8BI", 0, me, C.LOCATION_DECK, 2, 8, 1-me, target, 3, 8, 0))
    if case == "before":
        choose(11, 22)
    if case == "later":
        choose(33)
    choose(11)
    if case == "after":
        assert not board.unresolved_own_deck_departures()
        assert not board.our_remaining_deck()[22]
        return
    assert board.unresolved_own_deck_departures() == 1
    if case == "field":
        board.apply(C.MSG_CONFIRM_CARDS, struct.pack("<3BI3B", me, 0, 1, 11, 1-me, target, 3))
        assert not board.unresolved_own_deck_departures()
        assert board.our_remaining_deck()[11] == board.our_remaining_deck()[22] == 1


@pytest.mark.parametrize("what", ["finish", "cancel", "remove", "intervene_before", "intervene_after", "refresh"])
def test_elimination_requires_an_active_selection_through_the_departure(what):
    from ladder_sdk._client.netduel import constants as C
    from ladder_sdk._client.netduel.board import ShadowBoard

    def deck(code, seq):
        return struct.pack("<I4B", code, 0, C.LOCATION_DECK, seq, 8)

    board = ShadowBoard()
    board.start(0, [11, 11, 22, 33], [])
    board.apply(C.MSG_CHAIN_SOLVING, b"\1")
    selection = (bytes([0, what != "cancel", what == "cancel", 1, 3, 1]) + deck(33, 3)
                 + b"\2" + deck(11, 0) + deck(22, 1))
    board.apply(C.MSG_SELECT_UNSELECT_CARD, selection)
    board.observe_response(b"\1\2" if what == "remove" else struct.pack("<i", -1))
    if what == "intervene_before":
        board.apply(C.MSG_SELECT_YESNO, bytes(5))
        board.observe_response(struct.pack("<i", 1))
    board.apply(C.MSG_MOVE, struct.pack("<I8BI", 0, 0, 1, 1, 8, 1, 2, 0, 8, 0))
    if what == "intervene_after":
        board.apply(C.MSG_SELECT_OPTION, b"\0\1"+bytes(4))
        board.observe_response(bytes(4))
    if what == "refresh":
        board.apply(C.MSG_UPDATE_DATA, b"\0\4"+struct.pack("<I", 4)*7)
    board.apply(C.MSG_SELECT_CARD, b"\0\0\1\1\1"+deck(11, 0))
    resolved = int(what in ("finish", "refresh"))
    assert board.resolved_departures == resolved
    assert board.our_remaining_deck()[22] == 1-resolved
    assert board.unresolved_own_deck_departures() == 1-resolved


def test_every_packaged_example_is_already_normalized():
    for game in json.loads(gzip.decompress(RECORDED.read_bytes())):
        raw = [bytes.fromhex(text) for text in game["messages"]]
        packets = [(data[0],data[1:]) for data in raw]
        assert list(public_messages(packets))==packets
        for text in game["messages"]:
            data = bytes.fromhex(text)
            assert public_message(data[0], data[1:]) == (data[0], data[1:])

@pytest.mark.parametrize("owner",[0,1])
def test_each_hand_disclosure_is_an_independent_set_of_real_slots(owner):
    from itertools import permutations
    parts=[struct.pack("<I3B",code,owner,2,i) for code,i in ((45,0),(99,3),(45,5))]
    msg=C.MSG_CONFIRM_CARDS
    head=bytes([1-owner,0,3])
    for order in permutations(parts):
        original=msg,head+b"".join(order)
        ordered=msg,head+b"".join(parts)
        assert public_message(*original)==ordered
        assert list(public_messages([original,original]))==[ordered,ordered]
        for version in (3,4):
            assert list(SeatHistory.for_trace(version).feed(*original))==[original]
    for row in (parts[1],struct.pack("<I3B",0,owner,2,1),struct.pack("<I3B",44,1-owner,2,1),
                struct.pack("<I3B",44,owner,16,1)):
        packet=msg,head+parts[2]+row+parts[1]
        assert public_message(*packet)==packet


@pytest.mark.parametrize("hint",[0,1,2,127,255])
def test_normal_chain_count_does_not_change_row_identity_or_trigger_windows(hint):
    rows=struct.pack("<2BI4BI",0,0,123,1,16,7,5,1970)*2
    raw=bytes([1,2,hint])+bytes(8)+rows
    clean=(16,bytes([1,2,2 if hint<=2 else hint])+bytes(8)+rows)
    assert public_message(16,raw)==clean
    assert list(SeatHistory.for_trace(4).feed(16,raw))==[(16,raw)]
    for index in (0,1):
        validate_response(*clean,words(index))
