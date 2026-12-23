"""Deck types, told by core cards with fixed rules.

A theme is one line of themes.json: a deck has it if it holds "need" different cards of "cards", or if its
main deck holds "copies" cards of "series"; not together with an earlier theme named in "without", and only in
a deck without any other theme if it is "last". Card series that fill a large part of the main deck are themes
by themselves, so the lines are only needed for what they miss or misname. Of these series, the ones in
"ignore" (hand traps, staples) never name a deck, and "engines", which go into many decks, only one without any
other theme. A deck with several themes is of the combined type: Sacred Beast with Light and Darkness is a type
of its own, whichever of the two has more cards.

A type is shown with one card, the same whichever deck of it comes: see Kinds.icon.
"""

from collections import Counter
import hashlib
import itertools
import json
import logging
from pathlib import Path
import re
import unicodedata

from .decks import MONSTER, TOKEN, Refused, representative

LOG = logging.getLogger("ladder")
LANGUAGES = ("zh", "en", "ja")
JOIN = {"zh": "", "en": " + ", "ja": "・"}
MAIN, ALSO = 5, 8  # cards of a series that make it the deck's theme, or a further one
MOST = 3  # themes in a type
OWN = "sparring:"  # the key of a type that is one deck of a sparring partner
OTHER = 55144522  # the card shown for the decks without a type: Pot of Greed


class Kinds:
    def __init__(self, default, changed, series, cards):
        """default: the themes shipped with the code; changed: where the administrator's version is kept."""
        self.default, self.changed, self.cards = Path(default), Path(changed), cards
        self.series = {int(code, 16): dict(zip(LANGUAGES, (unicodedata.normalize("NFKC", name) for name in names)))
                       for code, names in json.loads(Path(series).read_text(encoding="utf-8")).items()}
        self.pictures = self.default.with_name("icons.json")  # made by tools/build_icons.py
        try:
            shown = json.loads(self.pictures.read_text(encoding="utf-8")) if self.pictures.exists() else {}
            self.shown = {part: {key: int(code) for key, code in shown.get(part, {}).items() if int(code) in cards} for part in ("themes", "series", "names")}
        except (ValueError, TypeError, AttributeError):  # the types then go by the rules alone
            LOG.exception("icons.json cannot be read")
            self.shown = {"themes": {}, "series": {}, "names": {}}
        self.strongest = {}
        try:
            self.use(self.text(), strict=False)
        except Refused:
            LOG.exception("the administrator's deck types cannot be read; using the ones shipped")
            self.use(self.default.read_text(encoding="utf-8"), strict=False)

    def fingerprint(self):
        """Changes with everything that decides the type of a deck, other than the deck."""
        return hashlib.sha256(json.dumps([self.text(), sorted((code, card.series) for code, card in self.cards.items()), sorted(self.series.items()),
                                          self.shown], ensure_ascii=False, sort_keys=True).encode() + Path(__file__).read_bytes()).hexdigest()

    def text(self):
        """The rules in use, as text. Bytes of a file written by hand that are no UTF-8 are read as U+FFFD, so that such a
        file cannot keep the service from starting: it is refused or used like any other text."""
        written = (self.changed if self.changed.exists() else self.default).read_bytes()
        try:
            return written.decode("utf-8")
        except UnicodeDecodeError as problem:
            if getattr(self, "garbled", None) != written:  # said once for a file, not with every reading
                LOG.error("the file of the deck types is no UTF-8 (%s at byte %d); what cannot be read is taken as U+FFFD", problem.reason, problem.start)
                self.garbled = written
            return written.decode("utf-8", errors="replace")

    def change(self, text):
        """Use other themes from now on; an empty text brings the default back."""
        if text.strip():
            try:
                written = text.encode("utf-8")  # before the rules are taken: a half of a character pair cannot be written
            except UnicodeEncodeError as problem:
                raise Refused(f"核心卡表里有写不出来的字符：{problem.reason}", f"the themes hold a character that cannot be written: {problem.reason}",
                              f"テーマに書き込めない文字があります：{problem.reason}")
            self.use(text)
            self.changed.write_bytes(written)
        else:
            self.use(self.default.read_text(encoding="utf-8"), strict=False)
            self.changed.unlink(missing_ok=True)

    def use(self, text, strict=True):
        """strict: refuse a rule with a card that is not in the database. At the start such a card is left out
        instead, so that a new database without it does not keep the service down."""
        def bases(codes):
            for code in map(int, codes):
                if code in self.cards or strict:
                    yield self.cards[code].base
                else:
                    LOG.error("the deck types name card %s, which the database does not have", code)

        try:
            rules = json.loads(text)
            ignore, engines = ({int(code, 16) for code in rules.get(part, ())} for part in ("ignore", "engines"))
            names = {int(code, 16): dict(zip(LANGUAGES, map(str, name), strict=True)) for code, name in rules.get("names", {}).items()}
            themes = [{
                "id": str(theme["id"]), "name": {language: str(theme["name"][language])[:24] for language in LANGUAGES},
                "cards": list(dict.fromkeys(bases(theme.get("cards", ())))), "need": int(theme.get("need", 0)),
                "series": [int(code, 16) for code in theme.get("series", ())], "copies": int(theme.get("copies", 0)),
                "without": set(theme.get("without", ())), "last": bool(theme.get("last")),
            } for theme in rules["themes"]]
            for written in [theme["id"] for theme in themes] + [name for one in (*themes, *({"name": name} for name in names.values())) for name in one["name"].values()]:
                written.encode("utf-8")  # half of a character pair, written as an escape, would pass here and fail where the types are stored
            if len({theme["id"] for theme in themes}) < len(themes) or any("+" in theme["id"] or theme["id"] == "other" for theme in themes):
                raise ValueError('ids must differ, hold no + and not be "other"')
            if any(not (theme["need"] > 0 and raw.get("cards")) and not (theme["copies"] > 0 and theme["series"]) for theme, raw in zip(themes, rules["themes"])):
                raise ValueError("a theme needs cards with need, or series with copies")
            if any(theme["need"] < 0 or theme["copies"] < 0 for theme in themes):  # such a number would let every deck in
                raise ValueError("need and copies cannot be below 0")
            ranks, known = {theme["id"]: rank for rank, theme in enumerate(themes)}, self.series | names

            def number(value, base=10):  # None for what is no whole number
                try:
                    return int(value, base) if isinstance(value, str) else value if type(value) is int else None
                except ValueError:
                    return None

            def part(text):  # of a key of "icons": a theme, or a series by its number as a type's key writes it
                if text in ranks or text == "other":
                    return ranks.get(text, -1), text
                series = number(text, 16)
                if series not in known:
                    raise ValueError(f'icons: "{text}" is neither the id of a theme nor the number of a series')
                return len(themes) + series, f"{series:x}"

            icons, given = {}, rules.get("icons", {})
            if not isinstance(given, dict):
                if strict:
                    raise ValueError('"icons" is a table: the key of a type, and the card shown for it')
                LOG.error('the deck types\' "icons" is no table and is left out')
                given = {}
            for key, code in given.items():
                try:
                    parts = sorted(part(text.strip()) for text in str(key).split("+"))  # in the order of a type's key
                    if len({text for _, text in parts}) < len(parts) or len(parts) > 1 and parts[0][1] == "other":
                        raise ValueError(f'icons: "{key}" is the key of no type: a theme or series twice, or "other" with another')
                    if number(code) not in self.cards:
                        raise ValueError(f"icons: the database has no card {code!r}, named for {key}")
                    icons["+".join(text for _, text in parts)] = number(code)
                except ValueError as problem:
                    if strict:
                        raise
                    LOG.error("the deck types' icons: %s is left out: %s", key, problem)
            self.themes, self.ignore, self.engines, self.names, self.icons = themes, ignore, engines, known, icons
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as problem:
            text = f"{type(problem).__name__}: {problem}"
            raise Refused("核心卡表格式不对：" + text, "the themes are not valid: " + text, "テーマの形式が正しくありません：" + text)

    def icon(self, found):
        """The card that stands for a type, the same for every deck of it. found: its themes, in the order of its key.
        It is the card the administrator names in "icons" for the type's key, else the one Master Duel Meta shows for
        the deck type of this name (icons.json; a type of several themes under their names together, in any order),
        else that of its last theme, which tells it from the other types of the first: the card "icons" names for the
        theme, the one of icons.json, the first of its core cards, or see by_series."""
        keys = [key for _, key, _ in found]
        if "+".join(keys) in self.icons:
            return self.icons["+".join(keys)]
        if len(found) > 1:
            for names in itertools.permutations(name["en"] for _, _, name in found):
                together = re.sub(r"[^a-z0-9]", "", "".join(names).casefold())
                if code := self.shown["names"].get(together) or self.shown["names"].get(together + "s"):
                    return code
        rank, key, _ = found[-1]
        if key in self.icons:
            return self.icons[key]
        if rank >= len(self.themes):
            return self.by_series(int(key, 16))
        theme = self.themes[rank]
        return self.shown["themes"].get(key) or (theme["cards"][0] if theme["cards"] else self.by_series(theme["series"][0]) if theme["series"] else OTHER)

    def by_series(self, series):
        """The card of a series: its own at Master Duel Meta, or that of the series it is a part of, else its strongest monster."""
        for one in (series, series & 0xFFF):
            if code := self.shown["series"].get(f"{one:x}"):
                return code
        if series not in self.strongest:
            members = [card for card in self.cards.values() if series in card.series and not card.type & TOKEN]
            monsters = [card for card in members if card.type & MONSTER] or members
            self.strongest[series] = max(monsters, key=lambda card: (card.attack, -card.code)).base if monsters else OTHER
        return self.strongest[series]

    def classify(self, deck):
        """(key, {language: name}, icon)"""
        left = Counter(code for code in deck["main"] if code in self.cards)
        held = {self.cards[code].base: code for section in ("main", "extra") for code in deck[section] if code in self.cards}
        count = lambda *series: sum(copies for code, copies in left.items() if not set(series).isdisjoint(self.cards[code].series))
        found = []

        def take(rank, key, name, cards, series):
            found.append((rank, key, name))
            for code in list(left):
                if self.cards[code].base in cards or not series.isdisjoint(self.cards[code].series):
                    del left[code]

        def by_theme(last):
            for rank, theme in enumerate(self.themes):
                if theme["last"] == last and len(found) < MOST and theme["without"].isdisjoint(key for _, key, _ in found) and (
                        theme["need"] and len(held.keys() & theme["cards"]) >= theme["need"]
                        or theme["copies"] and count(*theme["series"]) >= theme["copies"]):
                    take(rank, theme["id"], theme["name"], theme["cards"], set(theme["series"]))

        def by_series(most, unwanted):
            while len(found) < most:
                known = {series for code in left for series in self.cards[code].series if series in self.names} - unwanted
                # a part of a wider series (more than three digits) is the better name if it is nearly as frequent
                series = max(known, key=lambda series: (count(series) * (1.2 if series > 0xFFF else 1), series), default=0)
                if not series or count(series) < (ALSO if found else MAIN):
                    break
                take(len(self.themes) + series, f"{series:x}", self.names[series], (), {series})

        by_theme(last=False)
        by_series(MOST, self.ignore | self.engines)
        if not found:
            by_theme(last=True)
        if not found:
            by_series(1, self.ignore)
        if not found:
            return "other", {"zh": "其他", "en": "Other", "ja": "その他"}, self.icons.get("other", OTHER)
        found.sort(key=lambda theme: theme[0])
        return "+".join(key for _, key, _ in found), {
            language: JOIN[language].join(name[language] for _, _, name in found) for language in LANGUAGES}, self.icon(found)

    def of(self, deck, title="", partner=None, now=""):
        """The type of a deck that is entered, or sorted again when it has the type with the key now; without a name to
        keep the type, and its name. partner: the agent name of a sparring partner, for a deck of one. Such a deck is a
        type of its own, called as the partner called it when it first brought it: its lists are fixed, so each is ranked
        by itself, and none of them counts into a type that participants build. A list that is renamed later stays where
        its games are. It is shown with the card of the type it would have, or with one of its own."""
        if not partner:
            return self.classify(deck)
        key, _, icon = self.classify(deck)
        if key == "other":
            icon = representative(deck, self.cards)
        if now.startswith(OWN):
            return now, None, icon
        name = f"{partner} {title}"
        return OWN + name.casefold(), dict.fromkeys(LANGUAGES, name), icon
