"""Choose which two waiting agents play next."""

from dataclasses import dataclass
import math

PATIENCE = 30  # seconds an agent waits for another participant before it plays the ladder's own sparring partner
SECOND = 600  # and before it plays one again while others are playing: else the two would always miss each other
BACK = 30  # who has just finished may take this long to ask for the next match, and counts as playing until then
PER_KEY = 4  # matches that the agents of one account may play at once, on both ladders together
PER_AGENT = 4  # and one agent version of it
FAIR = 30  # seconds an agent holds out for an opponent it has met less of late than those who wait, while that one is online
LATELY = 10  # its last matches that count for this
MORE = 3  # and how many more of them it must have played against the one than against the other
COOL = 120  # seconds from one such wait of an agent to its next, so that what it gives up for this stays small


@dataclass(frozen=True)
class Waiting:
    slot: str
    entry: int
    account: int
    internal: bool  # this account's agents may play each other
    rating: float
    games: int
    load: int = 0  # matches this entry is playing now
    sparring: bool = False  # one of the ladder's own agents: it plays those who find nobody else, and never another of its kind
    waited: float = 0
    patience: float = PATIENCE
    wish: str = "auto"  # "never": it asked to meet participants only, and waits for one however long that takes; "only": the partner only
    held: int = 0  # matches this account is playing now
    left: int = PER_KEY  # matches it may still begin
    shuns: frozenset = frozenset()  # entries it does not take yet, see shuns()


def shuns(lately, around, waited, meeting=()):
    """The opponents an agent does not take yet: those it met in MORE more of its last matches than another one that
    is around. Without this, an agent that finishes a match is paired within a second with whoever waits then, which
    is the one with the most slots, and two agents that are seldom free at the same moment never meet.
    lately: the opponents of its last matches, those it is playing among them. around: the entries it may meet that
    are online. meeting: those of them it is playing now, for which it need not hold out. After FAIR seconds of
    waiting it takes whoever is there."""
    met = {entry: lately.count(entry) for entry in around}
    missed = [times for entry, times in met.items() if entry not in meeting]
    if waited >= FAIR or not missed:
        return frozenset()
    return frozenset(entry for entry, times in met.items() if times >= min(missed) + MORE)


def choose(waiting, pair_games, rng, tight=False):
    """(slot, slot) or None. The agent with the fewest games goes first; its opponent is likely to be close
    in rating, with a floor so that distant agents still meet and the season stays connected. Who asked for the
    partner only comes after all others: the partner is first for those who found nobody. Nobody is given an opponent
    that it shuns, or that shuns it; who waits for that reason is not given the partner instead.
    tight: there are not rooms for all who wait. Then the accounts that play the fewest matches come first, on both
    sides of a match: the more accounts are online, the fewer matches each of them plays at once."""
    order = sorted((w for w in waiting if not w.sparring), key=lambda w: (w.wish == "only", w.held if tight else 0, w.games + 2 * w.load, rng.random()))
    for one in order:
        fit = [w for w in order if w.entry != one.entry and "only" not in (one.wish, w.wish)
               and (w.account != one.account or (one.internal and w.internal and min(one.left, w.left) >= 2))]
        others = [w for w in fit if w.entry not in one.shuns and one.entry not in w.shuns]
        if tight and others:
            least = min(w.held for w in others)
            others = [w for w in others if w.held == least]
        if not fit and one.wish != "never" and (one.wish == "only" or one.waited >= one.patience):
            others = [w for w in waiting if w.sparring]
        if not others:
            continue
        weights = [(math.exp(-((one.rating - w.rating) / 200) ** 2) + 0.1)
                   / (1 + pair_games.get(frozenset((one.entry, w.entry)), 0) / 20) for w in others]
        return one.slot, rng.choices(others, weights)[0].slot
    return None
