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


def _hand_group(body: bytes) -> bytes:
    """One public display has no chronology. Keep its real hand slots,
    audience and every code including duplicate and alternate prints.
    """
    rows = confirmation_records(C.MSG_CONFIRM_CARDS,body)
    if (len(rows)<2 or not all(code and owner==rows[0][0] and location==C.LOCATION_HAND
                                for owner,location,_,code in rows)
            or len({i for _,_,i,_ in rows})!=len(rows)):
        return body
    return body[:3]+b"".join(sorted((body[i:i+7] for i in range(3,len(body),7)), key=lambda r:r[-1]))


def public_message(msg: int, body: bytes) -> tuple[int, bytes] | None:
    pair = _v4_message(msg,body)
    if pair is None:
        return None
    msg,body = pair
    if msg==C.MSG_CONFIRM_CARDS:
        body = _hand_group(body)
    elif (msg==C.MSG_SELECT_CHAIN and len(body)>=11 and body[0]<2
          and 0<body[1]<127 and body[2]<=body[1] and len(body)==11+14*body[1]):
        # Native 0x7f marks triggers. Other priority counts are display
        # hints. Never manufacture that marker for a large menu.
        body = body[:2] + body[1:2] + body[3:]
    return msg,body


def _v4_message(msg: int, body: bytes) -> tuple[int, bytes] | None:
    """Normalize a routed (message id, payload) pair for SDK 1.9.

    Use before updating the board. For a model's history, use
    public_messages on the ordered stream from the start of the duel.
    Text-only hints, missed triggers and random-selection notices return
    None. Main-deck position evidence spans messages, so use SeatHistory
    or public_messages for training and model input.
    """
    # Random selection can occur on either side of a shuffle. Some
    # clients publish only the actual moves. Keep all confirmed cards,
    # shuffles and moves in their own order, without a made-up slot.
    if msg in (C.MSG_MISSED_EFFECT, C.MSG_RANDOM_SELECTED):
        return None
    body = bytes(body)
    if msg == C.MSG_HINT and len(body) == 6 and body[0] == C.HINT_MESSAGE:
        return None
    if msg == C.MSG_CONFIRM_CARDS:
        body = _deck_group(body)
    elif msg == C.MSG_SELECT_IDLECMD:
        body = _idle_menu(body)
    elif msg == C.MSG_SELECT_CARD:
        body = _attack_target(body)
    elif msg == C.MSG_SELECT_CHAIN:
        # The two timing masks have no equivalent on the MD client.
        # The special count and every candidate byte, including flags,
        # descriptions and repeated rows, are part of the decision.
        if len(body) >= 11 and body[0] < 2 and len(body) == 11 + 14 * body[1]:
            body = body[:3] + bytes(8) + body[11:]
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

    projection = 5

    @staticmethod
    def for_trace(projection):
        """Reconstruct the SDK input of a recorded seat for diagnostics.

        New games and training must use SeatHistory() or public_messages.
        Projection 3 is an older 1.9.1 preview with different packet contents.
        """
        if type(projection) is int:
            if projection == SeatHistory.projection:
                return SeatHistory()
            if projection == 4:
                return _PublishedHistory()
            if projection == 3:
                return _PreviewHistory()
        raise ValueError("unknown SDK history projection")

    def __init__(self):
        self.pending = []
        # A mixed reveal protects the next shuffle without establishing
        # any physical position in the deck. Keep these facts separate.
        self.ordered = set()
        self._slots = [set(),set()]
        self._deck_size = [None,None]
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

    normalize = staticmethod(public_message)

    def _packet(self, msg, body):
        """Project one packet before either board or policy consumes it."""
        pair = self.normalize(msg,body)
        if pair is None:
            return None
        msg,body = pair
        if (msg == C.MSG_MOVE and body[4] < 2 and body[5] == C.LOCATION_DECK
                and body[9] != C.LOCATION_DECK and body[7] in (
                    C.POS_FACEDOWN_ATTACK, C.POS_FACEDOWN_DEFENSE, C.POS_FACEDOWN)
                and not self.reversed):
            slots = self._slots[body[4]]
            if body[6] not in slots:
                # Choose the first anonymous slot between the same two
                # known positions. This shifts precisely the same visible
                # cards and cannot borrow an identity at sequence zero.
                sequence = max((n+1 for n in slots if n<body[6]),default=0)
                return msg, body[:6] + bytes([sequence]) + body[7:]
        return pair

    def _positions(self, msg, body):
        """Track only addresses already visible to this participant."""
        if msg == C.MSG_START:
            self._slots = [set(),set()]
            self._deck_size = list(struct.unpack_from("<H2xH",body,10)) if len(body)==18 else [None,None]
        elif msg == C.MSG_REVERSE_DECK:
            self._slots = [set(),set()]
        elif msg in (C.MSG_SHUFFLE_DECK, C.MSG_SWAP_GRAVE_DECK):
            if body and body[0]<2:
                self._slots[body[0]].clear()
                if msg == C.MSG_SWAP_GRAVE_DECK:
                    self._deck_size[body[0]] = None
        elif msg == C.MSG_DRAW and len(body)>=2 and body[0]<2:
            p,count = body[:2]
            size = self._deck_size[p]
            if size is None or count>size or len(body)!=2+4*count:
                self._slots[p].clear()
                self._deck_size[p] = None
            else:
                self._deck_size[p] = size-count
                self._slots[p] = {i for i in self._slots[p] if i<size-count}
        elif msg == C.MSG_MOVE:
            owner,src,i = body[4:7]
            player,dst,j = body[8:11]
            if src==dst==C.LOCATION_DECK and owner==player and owner<2 and i==j and not any(body[:4]):
                # The client does not receive a private deck permutation.
                self._slots[owner].clear()
                return
            if src==C.LOCATION_DECK and owner<2:
                self._slots[owner] = {n-(n>i) for n in self._slots[owner] if n!=i}
                size = self._deck_size[owner]
                self._deck_size[owner] = size-1 if size and i<size else None
            if dst==C.LOCATION_DECK and player<2:
                self._slots[player] = {n+(n>=j) for n in self._slots[player] if n<255} | {j}
                size = self._deck_size[player]
                self._deck_size[player] = size+1 if size is not None and j<=size else None
        elif msg == C.MSG_CHAINING and len(body)>=16 and body[4]<2 and body[5]==C.LOCATION_DECK:
            if any(body[:4]):
                self._slots[body[4]].add(body[6])
        elif msg in (C.MSG_UPDATE_CARD,C.MSG_UPDATE_DATA) and body[0]<2 and body[1]==C.LOCATION_DECK:
            # Empty query segments and updates with no identity do not
            # expose positions. _query has checked the segment lengths.
            index,at = (body[2],3) if msg==C.MSG_UPDATE_CARD else (0,2)
            while at<len(body):
                size, = struct.unpack_from("<I",body,at)
                if size>=12 and body[at+4]&C.QUERY_CODE and any(body[at+8:at+12]):
                    self._slots[body[0]].add(index)
                at += size
                index += 1

    def feed(self, msg, body):
        """Receive one raw seat packet, yielding zero or more model packets."""
        pair = self._packet(msg,body)
        return () if pair is None else self._projected(*pair)

    def finish(self):
        """Drain the last packets at the end of a recording."""
        rest, self.pending = self.pending, []
        return rest

    def _projected(self, msg, body):
        """Receive one packet after _packet. Hold only a possible
        shuffle, its single transfer and the associated hand refreshes."""
        self._positions(msg,body)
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
            if msg == C.MSG_CONFIRM_DECKTOP and rows:
                # A top reveal carries absolute positions, highest
                # first. It also restores a size lost after a bulk swap.
                p,_,top,_ = rows[0]
                if all(side==p and z==C.LOCATION_DECK and i==top-j
                       for j,(side,z,i,_) in enumerate(rows)):
                    self._deck_size[p] = top+1
            if msg != C.MSG_CONFIRM_CARDS or not (
                    unordered_deck_group(rows) or all(z==C.LOCATION_DECK for _,z,_,_ in rows)):
                for p,z,i,code in rows:
                    if z == C.LOCATION_DECK and code:
                        self._slots[p].add(i)
            # Keep mixed-zone confirmations as shuffle boundaries, including
            # groups from locations without an unordered projection.
            if msg != C.MSG_CONFIRM_CARDS or any(z != C.LOCATION_DECK for _,z,_,_ in rows):
                self.ordered.update(p for p,z,_,_ in rows if z == C.LOCATION_DECK)
        elif msg == C.MSG_DECK_TOP and body:
            # This event gives a distance from the top, not a list index.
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


class _PublishedHistory(SeatHistory):
    projection = 4
    normalize = staticmethod(_v4_message)


class _PreviewHistory(SeatHistory):
    """Projection 3 had the same shuffle barriers, but kept deck addresses,
    text hints and the two chain timing words. Used for trace checks only.
    """
    projection = 3

    def _packet(self, msg, body):
        if msg in (C.MSG_HINT, C.MSG_SELECT_CHAIN):
            return msg, bytes(body)
        return _v4_message(msg,body)


def public_messages(packets):
    """Yield a single seat's history from the start of the game.

    Feed one ordered stream, including prompts. Every prompt is yielded
    before consuming the following packet. Index labels after this step.
    """
    history = SeatHistory()
    for msg, body in packets:
        yield from history.feed(msg,body)
    yield from history.finish()
