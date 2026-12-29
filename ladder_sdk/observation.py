"""The seat-visible YGOPro messages shared by training and play.

Input must already be routed to one seat. This filter cannot turn an
omniscient game recording into that seat's observation.
"""

import struct
from typing import NamedTuple

from ._client.netduel import constants as C
from ._client.netduel.disclosure import confirmation_records, unordered_deck_group


class RevealedCard(NamedTuple):
    """A card at the moment of disclosure. Its old slot can expire."""
    controller: int
    location: int
    code: int

    @property
    def zone(self) -> str:
        return {C.LOCATION_DECK: "deck", C.LOCATION_HAND: "hand", C.LOCATION_EXTRA: "extra",
                C.LOCATION_MZONE: "monster", C.LOCATION_SZONE: "spell_trap", C.LOCATION_GRAVE: "grave",
                C.LOCATION_REMOVED: "banished"}.get(self.location, "other")


def revealed_cards(msg: int, body: bytes, viewer: int) -> tuple[RevealedCard, ...]:
    """Reveals in a message already routed to one seat, in display order."""
    if viewer not in (0, 1):
        raise ValueError("expected a seat number")
    rows = confirmation_records(msg, body)
    if msg == C.MSG_CONFIRM_CARDS and rows and rows[0][1] == C.LOCATION_DECK and body[0] != viewer:
        return ()
    return tuple(RevealedCard(p, z, code) for p, z, _, code in rows if code)

_REASONS = C.QUERY_REASON | C.QUERY_REASON_CARD
_BEFORE = C.QUERY_REASON - 1  # one uint32 per lower bit, in bit order


def _query(body, header):
    # Each occupied slot is an independently cached query. Removing a
    # field must change both its mask and the length of that slot. Keep
    # the following variable-sized counters, targets and overlays intact.
    if len(body) < header:
        raise ValueError("incomplete card update")
    pos = start = header
    result = None
    while pos < len(body):
        if len(body) - pos < 4:
            raise ValueError("incomplete query size")
        size, = struct.unpack_from("<I", body, pos)
        end = pos + size
        if end > len(body) or (size != C.LEN_EMPTY and size < C.LEN_HEADER):
            raise ValueError("invalid card query length")
        if size != C.LEN_EMPTY:
            flags, = struct.unpack_from("<I", body, pos + 4)
            if flags & _REASONS:
                left = pos + 8 + 4 * (flags & _BEFORE).bit_count()
                removed = 4 * (flags & _REASONS).bit_count()
                if left + removed > end:
                    raise ValueError("incomplete reason field")
                if result is None:
                    result = bytearray(body[:header])
                result.extend(body[start:pos])
                result.extend(struct.pack("<II", size - removed, flags & ~_REASONS))
                result.extend(body[pos + 8:left])
                start = left + removed
        pos = end
    if result is None:
        return body
    result.extend(body[start:])
    return bytes(result)


def _deck_group(body: bytes) -> bytes:
    """A main-deck inspection is a multiset. Physical deck indices
    cannot be associated with a later blind result. A top reveal has a
    different message id and retains its order and actual addresses.
    """
    rows = confirmation_records(C.MSG_CONFIRM_CARDS, body)
    if (not unordered_deck_group(rows) or any(not code for _,_,_,code in rows)
            or len({(z,i) for _,z,i,_ in rows}) != len(rows)):
        return body
    owner = rows[0][0]
    raw = list(struct.iter_unpack("<I3B", body[3:]))
    codes = sorted((code for code,_,z,_ in raw if z == C.LOCATION_DECK),
                   key=lambda code: (code & 0x7fffffff, code))
    deck = [(code,owner,C.LOCATION_DECK,i) for i,code in enumerate(codes)]
    hand = sorted((r for r in raw if r[2] == C.LOCATION_HAND), key=lambda r:r[3])
    # single_duel decides the audience from the FIRST zone. Preserve it
    # even if the two zones were interleaved in the original group.
    ordered = deck + hand if rows[0][1] == C.LOCATION_DECK else hand + deck
    return body[:3] + b"".join(struct.pack("<I3B", *row) for row in ordered)


def _attack_target(body: bytes) -> bytes:
    """Commit a declared attack. The core reserves flag 2 for its rollback."""
    if (len(body) < 5 or body[0] > 1 or body[1:4] != b"\x02\x01\x01"
            or not body[4] or len(body) != 5 + 8 * body[4]):
        return body
    for i in range(5, len(body), 8):
        if body[i+4] != 1-body[0] or body[i+5] != C.LOCATION_MZONE or body[i+6] >= 7:
            return body
    # Ordinary selection cancellation uses flag 1. A battle replay is
    # its own yes/no question. Neither is an attack command rollback.
    return body[:1] + b"\0" + body[2:]


def _idle_menu(body: bytes) -> bytes:
    """Both clients expose the same commands to the policy. A manual
    hand shuffle belongs to the local UI. Keep the two phase flags,
    command indices and effect descriptions in their original places.
    """
    if len(body) < 10 or body[0] > 1 or body[-1] != 1:
        return body
    pos = 1
    # Summon, special summon, change position, set monster, set spell
    # or trap, and activate. Only the last list has a description word.
    for width in (7, 7, 7, 7, 7, 11):
        if pos >= len(body) - 3:
            return body
        pos += 1 + width * body[pos]
    if pos + 3 != len(body) or body[pos] > 1 or body[pos+1] > 1:
        return body
    return body[:-1] + bytes(1)


def public_message(msg: int, body: bytes) -> tuple[int, bytes] | None:
    """Normalize a routed (message id, payload) pair for SDK 1.9.

    Use before updating the board. For a model's history, use
    public_messages on the ordered stream from the start of the duel.
    Missed-trigger and random-selection notices return None.
    """
    # Random selection can occur on either side of a shuffle. Some
    # clients publish only the actual moves. Keep all confirmed cards,
    # shuffles and moves in their own order, without a made-up slot.
    if msg in (C.MSG_MISSED_EFFECT, C.MSG_RANDOM_SELECTED):
        return None
    body = bytes(body)
    if msg == C.MSG_CONFIRM_CARDS:
        body = _deck_group(body)
    elif msg == C.MSG_SELECT_IDLECMD:
        body = _idle_menu(body)
    elif msg == C.MSG_SELECT_CARD:
        body = _attack_target(body)
    elif msg == C.MSG_MOVE:
        if len(body) != 16:
            raise ValueError("expected a 16-byte MOVE payload")
        # The move's reason occupies a mandatory word. Zero means
        # unavailable. The card, source and destination remain unchanged.
        body = body[:12] + bytes(4)
    elif msg == C.MSG_UPDATE_DATA:
        body = _query(body, 2)
    elif msg == C.MSG_UPDATE_CARD:
        body = _query(body, 3)
    return msg, body


class SeatHistory:
    """Project only undelivered messages. The board applies every real
    shuffle immediately, before it sees the move. A decision, draw,
    reveal or other operation always flushes pending messages in order.
    """

    def __init__(self):
        self.pending = []
        self.ordered = set()
        self.reversed = False
        self.transfer = self.shuffle = None

    @staticmethod
    def _transfer(previous, msg, body):
        """A contiguous hand transfer and its own refreshes. Track
        the owner and destination even if an earlier shuffle is absent.
        """
        if msg == C.MSG_MOVE:
            if (len(body) == 16 and body[4] == body[8] and body[4] in (0,1)
                    and body[5] == C.LOCATION_DECK and body[9] == C.LOCATION_HAND
                    and body[7] in (C.POS_FACEDOWN_DEFENSE, C.POS_FACEDOWN)
                    and body[11] in (C.POS_FACEDOWN_DEFENSE, C.POS_FACEDOWN)):
                return body[4], body[10], msg
            return None
        if previous is None or not body or body[0] != previous[0]:
            return None
        owner, index, last = previous
        if msg == C.MSG_UPDATE_CARD and last == C.MSG_MOVE:
            if body[1:3] == bytes([C.LOCATION_HAND, index]):
                return owner, index, msg
        elif msg == C.MSG_SHUFFLE_HAND and last in (C.MSG_MOVE, C.MSG_UPDATE_CARD):
            if len(body) >= 2 and len(body) == 2 + 4*body[1]:
                return owner, index, msg
        elif msg == C.MSG_UPDATE_DATA and last in (C.MSG_MOVE, C.MSG_UPDATE_CARD, C.MSG_SHUFFLE_HAND):
            if len(body) >= 2 and body[1] == C.LOCATION_HAND:
                return owner, index, msg
        return None

    def feed(self, msg, body):
        """Receive one raw seat packet, yielding zero or more model packets."""
        pair = public_message(msg,body)
        return () if pair is None else self._projected(*pair)

    def finish(self):
        """Drain the last packets at the end of a recording."""
        rest, self.pending = self.pending, []
        return rest

    def _projected(self, msg, body):
        """Receive one packet after public_message. Hold only a possible
        shuffle, its single transfer and the associated hand refreshes."""
        pair = msg, body
        last, self.transfer = self.transfer, self._transfer(self.transfer, msg, body)
        shuffle, self.shuffle = self.shuffle, None
        if (self.pending and self.transfer and self.pending[0][1][0] == self.transfer[0]
                and (len(self.pending) == 1) == (msg == C.MSG_MOVE)):
            self.pending.append(pair)
            return ()
        previous, self.pending = self.pending, []
        if msg == C.MSG_START:
            self.ordered.clear()
            self.reversed = False
        elif msg == C.MSG_REVERSE_DECK:
            self.reversed = not self.reversed
        elif msg in (C.MSG_CONFIRM_DECKTOP, C.MSG_CONFIRM_CARDS, C.MSG_CONFIRM_EXTRATOP):
            rows = confirmation_records(msg, body)
            # Keep mixed-zone confirmations as shuffle boundaries, including
            # groups from locations without an unordered projection.
            if msg != C.MSG_CONFIRM_CARDS or any(z != C.LOCATION_DECK for _,z,_,_ in rows):
                self.ordered.update(p for p,z,_,_ in rows if z == C.LOCATION_DECK)
        elif msg == C.MSG_DECK_TOP and body:
            self.ordered.add(body[0])
        elif msg == C.MSG_MOVE and body[9] == C.LOCATION_DECK:
            # An anonymous return can still have a publicly identified
            # source. Preserve the next invalidation in either case.
            self.ordered.add(body[8])
        elif msg == C.MSG_CHAINING and len(body) >= 8 and body[5] == C.LOCATION_DECK:
            self.ordered.add(body[4])
        elif msg in (C.MSG_UPDATE_CARD, C.MSG_UPDATE_DATA) and len(body) >= 2 and body[1] == C.LOCATION_DECK:
            self.ordered.add(body[0])
        elif msg == C.MSG_SHUFFLE_DECK and body in (b"\x00", b"\x01"):
            # Keep the first invalidation if a position was known. An
            # observer must never infer a card from a stale top slot.
            protected = body[0] in self.ordered or self.reversed
            self.ordered.discard(body[0])
            self.shuffle = body[0]
            if not protected and len(previous) >= 2 and previous[0] == pair:
                return [*previous[1:], pair]
            # Do not reinterpret the end of one transfer as the start
            # of another, even on an already normalized replay.
            if not protected and shuffle != body[0] and (not last or last[0] != body[0]):
                self.pending = [pair]
                return previous
        return [*previous, pair]


def public_messages(packets):
    """Yield a single seat's history from the start of the game.

    Feed one ordered stream, including prompts. Every prompt is yielded
    before consuming the following packet. Index labels after this step.
    """
    history = SeatHistory()
    for msg, body in packets:
        yield from history.feed(msg,body)
    yield from history.finish()
