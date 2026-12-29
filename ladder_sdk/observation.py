"""The seat-visible YGOPro messages shared by training and play.

Input must already be routed to one seat. This filter cannot turn an
omniscient game recording into that seat's observation.
"""

import struct
from typing import NamedTuple

from ._client.netduel import constants as C
from ._client.netduel.disclosure import confirmation_records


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


def public_message(msg: int, body: bytes) -> tuple[int, bytes] | None:
    """Normalize a routed (message id, payload) pair for SDK 1.9.

    Used by both SDK interfaces. Offline readers should call this before
    tracking cards or building history. Missed-trigger and random-selection
    notices return None. Reapplying the filter to retained pairs is safe.
    """
    # Random selection can occur on either side of a shuffle. Some
    # clients publish only the actual moves. Keep all confirmed cards,
    # shuffles and moves in their own order, without a made-up slot.
    if msg in (C.MSG_MISSED_EFFECT, C.MSG_RANDOM_SELECTED):
        return None
    body = bytes(body)
    if msg == C.MSG_MOVE:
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


def public_messages(packets):
    """Yield model-visible messages for one seat. Index labels after this step."""
    for msg, body in packets:
        projected = public_message(msg, body)
        if projected is not None:
            yield projected
