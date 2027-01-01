"""Card environments (pool and limits), deck parsing and the legality check."""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3

SCHEMA = "agent_ladder_environment/2"
SECTIONS = {"#main": "main", "#extra": "extra", "!side": "side"}
EXTRA_TYPES = 0x40 | 0x2000 | 0x800000 | 0x4000000  # fusion, synchro, xyz, link
MONSTER, TOKEN = 0x1, 0x4000
ARTWORKS = 20  # an alias this near is another artwork of the same card, as ygopro-core has it (CARD_ARTWORK_VERSIONS_OFFSET)
OWN_CARDS = {5405695}  # near its alias and yet a card of its own: 混沌战士, the Normal Monster (core's CARD_BLACK_LUSTER_SOLDIER2)


class Refused(ValueError):
    """Refused; the message goes to the caller in Chinese, English and Japanese."""

    def __init__(self, zh, en, ja):
        super().__init__(en)
        self.text = {"zh": zh, "en": en, "ja": ja}


@dataclass(frozen=True)
class Card:
    code: int
    own: int  # the card itself, whichever artwork: the pool, the list and the scripts are about this one
    base: int  # the card whose name it has, by itself or by rule (鹰身女郎1 is a 鹰身女郎): three of one name in a deck
    type: int
    sets: tuple
    attack: int
    name: str
    series: tuple = ()  # full series numbers, and the wider series each belongs to


def load_cards(path):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        rows = db.execute("SELECT d.id, d.alias, d.type, d.setcode, d.atk, t.name FROM datas d "
                          "LEFT JOIN texts t ON t.id = d.id").fetchall()
    alias = {row[0]: row[1] or 0 for row in rows}

    def own(code):
        other = alias.get(code, 0)
        return other if other in alias and code not in OWN_CARDS and abs(other - code) < ARTWORKS else code

    def named(code):  # the card itself, then one step to the card whose name it has, as the client does
        code = own(code)
        return alias.get(code) or code

    cards = {}
    for code, _, kind, setcode, attack, name in rows:
        setcode = (setcode or 0) & 0xFFFFFFFFFFFFFFFF
        sets = tuple(dict.fromkeys(s & 0xFFF for i in range(4) if (s := setcode >> 16 * i & 0xFFFF)))
        full = [s for i in range(4) if (s := setcode >> 16 * i & 0xFFFF)]
        cards[code] = Card(code, own(code), named(code), kind or 0, sets, attack or 0, name or str(code), tuple(dict.fromkeys((*full, *sets))))
    return cards


@dataclass(frozen=True)
class Environment:
    id: str
    ladder: str
    label: str
    list_name: str
    effective: str
    pool: frozenset  # cards by themselves: one that has another's name by rule is in only when it is listed itself
    limits: dict  # each card by itself; cards of one name do not share a limit
    no_script: frozenset  # in the pool, but the engine has no script for them yet
    sha256: str


def load_environment(path):
    raw = Path(path).read_bytes()
    return decode_environment(raw, path)


def decode_environment(raw, path="environment"):
    value = json.loads(raw)
    if value.get("schema") != SCHEMA:  # /1 gave one limit and one place in the pool to all cards of a name
        raise ValueError(f"{path}: unknown environment schema, build it again with tools/build_environment.py")
    limits = {int(code): count for code, count in value["limits"].items()}
    if any(count not in (0, 1, 2) for count in limits.values()):
        raise ValueError(f"{path}: a limit must be 0, 1 or 2")
    return Environment(value["id"], value["ladder"], value["label"], value["list_name"], value["effective"],
                       frozenset(value["pool"]), limits, frozenset(value.get("no_script", ())), hashlib.sha256(raw).hexdigest())


def parse_ydk(text):
    deck = {"main": [], "extra": [], "side": []}
    section = None
    for number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        line = line.strip()
        if line.lower() in SECTIONS:
            section = SECTIONS[line.lower()]
        elif line and not line.startswith("#"):
            if section is None or not (line.isascii() and line.isdecimal()) or not 0 < int(line) < 2 ** 32:
                raise Refused(f"卡组文件第 {number} 行无法识别", f"line {number} of the deck file is not valid", f"デッキファイルの {number} 行目を読み取れません")
            deck[section].append(int(line))
    return deck


TURNS = "first", "second"  # what a participant may choose for the game in which it decides who goes first
TURN_ONLY = ("#turn: 后面要写 first（先攻）或 second（后攻）", "#turn: takes first or second", "#turn: には first（先攻）か second（後攻）を書いてください")


def turn_of(text):
    """The choice that goes with a deck: what the #turn: line of its file says, else to go first."""
    lines = (line.partition(":") for line in text.lower().replace("：", ":").splitlines())
    return next((value.strip() for name, _, value in lines if name.strip(" \t\ufeff") == "#turn"), "first")


def check(deck, environment, cards):
    """Every problem that keeps the deck out of the environment, as (Chinese, English, Japanese) texts."""
    problems = []
    if not 40 <= len(deck["main"]) <= 60:
        problems.append((f"主卡组要 40 到 60 张，现在是 {len(deck['main'])} 张",
                         f"the main deck needs 40 to 60 cards, this one has {len(deck['main'])}", f"メインデッキは 40～60 枚です（現在 {len(deck['main'])} 枚）"))
    if len(deck["extra"]) > 15:
        problems.append((f"额外卡组最多 15 张，现在是 {len(deck['extra'])} 张",
                         f"the extra deck holds at most 15 cards, this one has {len(deck['extra'])}", f"エクストラデッキは 15 枚までです（現在 {len(deck['extra'])} 枚）"))
    if deck["side"]:
        problems.append(("天梯不换副卡组，请去掉副卡组", "there is no side decking here, remove the side deck", "サイドデッキは使いません。外してください"))
    copies, named = Counter(), {}
    for section in ("main", "extra"):
        for code in deck[section]:
            card = cards.get(code)
            if card is None or card.type & TOKEN:
                problems.append((f"服务器卡库里没有 {code}", f"the server does not know card {code}", f"サーバーのカードデータに {code} がありません"))
                continue
            if card.own not in environment.pool:
                problems.append((f"{card.name}（{code}）不在{environment.label}的卡池里", f"card {code} is not in the {environment.ladder.upper()} card pool", f"カード {code} は {environment.ladder.upper()} のカードプールにありません"))
            elif environment.no_script & {code, card.own}:
                problems.append((f"服务器引擎还没有{card.name}（{code}）的脚本，暂时不能用",
                                 f"the engine has no script for card {code} yet, so it cannot be used", f"カード {code} はエンジンのスクリプトが未対応のため、まだ使えません"))
            if bool(card.type & EXTRA_TYPES) != (section == "extra"):
                problems.append((f"{card.name}（{code}）放错了主卡组或额外卡组", f"card {code} is in the wrong section", f"カード {code} の入れる場所（メイン／エクストラ）が違います"))
            copies[card.own] += 1
            named.setdefault(card.base, Counter())[card.own] += 1
    title = lambda code: cards[code].name if code in cards else code
    for own, count in copies.items():  # the list is about each card by itself
        allowed = environment.limits.get(own, 3)
        if count > allowed:
            problems.append((f"{title(own)}（{own}）放了 {count} 张，最多 {allowed} 张", f"{count} copies of card {own}, the limit is {allowed}", f"カード {own} が {count} 枚あります（{allowed} 枚まで）"))
    for base, held in named.items():  # and cards of one name are three together
        count = sum(held.values())
        if len(held) > 1 and count > 3:
            zh = "、".join(f"{title(own)}（{own}）{n} 张" for own, n in held.items())
            en = ", ".join(f"{n} of {own}" for own, n in held.items())
            ja = "、".join(f"{own} が {n} 枚" for own, n in held.items())
            problems.append((f"和{title(base)}同名的卡一共放了 {count} 张（{zh}），同名卡合计最多 3 张",
                             f"{count} cards with the name of card {base} ({en}), at most 3 of one name together",
                             f"カード {base} と同名のカードが合計 {count} 枚あります（{ja}）。同名カードは合計 3 枚までです"))
    return list(dict.fromkeys(problems))


def digest(deck):
    return hashlib.sha256(json.dumps([sorted(deck["main"]), sorted(deck["extra"])]).encode()).hexdigest()


def representative(deck, cards, series=None):
    """The card shown as an icon: the strongest monster of a series, by default the deck's most common one."""
    known = [cards[code] for code in deck["main"] + deck["extra"] if code in cards]
    if not known:  # the database changed since the deck was registered
        return (deck["main"] + deck["extra"])[0]
    monsters = [card for card in known if card.type & MONSTER] or known
    if series:
        monsters = [card for card in monsters if series in card.series] or monsters
    else:
        common = Counter(s for card in known for s in card.sets)
        if common:
            top = common.most_common(1)[0][0]
            monsters = [card for card in monsters if top in card.sets] or monsters
    return max(monsters, key=lambda card: (card.attack, -card.code)).code
