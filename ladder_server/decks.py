"""Card environments (pool and limits), deck parsing and the legality check."""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3

SECTIONS = {"#main": "main", "#extra": "extra", "!side": "side"}
EXTRA_TYPES = 0x40 | 0x2000 | 0x800000 | 0x4000000  # fusion, synchro, xyz, link
MONSTER, TOKEN = 0x1, 0x4000


class Refused(ValueError):
    """Refused; the message goes to the caller in Chinese, English and Japanese."""

    def __init__(self, zh, en, ja):
        super().__init__(en)
        self.text = {"zh": zh, "en": en, "ja": ja}


@dataclass(frozen=True)
class Card:
    code: int
    base: int  # same-name cards and alternate artworks count as this card
    type: int
    sets: tuple
    attack: int
    name: str
    series: tuple = ()  # full series numbers, and the wider series each belongs to


def limit_code(code, base):
    """Only alternate artwork shares a banlist entry. Other aliases share the three-copy rule."""
    # Same artwork test as ladder_sdk/_client/netduel/cards.py, including Black Luster Soldier.
    return base if code != 5405695 and abs(code - base) < 20 else code


def load_cards(path):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        rows = db.execute("SELECT d.id, d.alias, d.type, d.setcode, d.atk, t.name FROM datas d "
                          "LEFT JOIN texts t ON t.id = d.id").fetchall()
    cards = {}
    for code, alias, kind, setcode, attack, name in rows:
        setcode = (setcode or 0) & 0xFFFFFFFFFFFFFFFF
        sets = tuple(dict.fromkeys(s & 0xFFF for i in range(4) if (s := setcode >> 16 * i & 0xFFFF)))
        full = [s for i in range(4) if (s := setcode >> 16 * i & 0xFFFF)]
        cards[code] = Card(code, alias or code, kind or 0, sets, attack or 0, name or str(code), tuple(dict.fromkeys((*full, *sets))))
    return cards


@dataclass(frozen=True)
class Environment:
    id: str
    ladder: str
    label: str
    list_name: str
    effective: str
    pool: frozenset
    limits: dict
    no_script: frozenset  # in the pool, but the engine has no script for them yet
    sha256: str


def load_environment(path):
    raw = Path(path).read_bytes()
    value = json.loads(raw)
    if value.get("schema") != "agent_ladder_environment/1":
        raise ValueError(f"{path}: unknown environment schema")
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
    copies = Counter()
    for section in ("main", "extra"):
        for code in deck[section]:
            card = cards.get(code)
            if card is None or card.type & TOKEN:
                problems.append((f"服务器卡库里没有 {code}", f"the server does not know card {code}", f"サーバーのカードデータに {code} がありません"))
                continue
            if card.base not in environment.pool:
                problems.append((f"{card.name}（{code}）不在{environment.label}的卡池里", f"card {code} is not in the {environment.ladder.upper()} card pool", f"カード {code} は {environment.ladder.upper()} のカードプールにありません"))
            elif environment.no_script & {code, card.base}:
                problems.append((f"服务器引擎还没有{card.name}（{code}）的脚本，暂时不能用",
                                 f"the engine has no script for card {code} yet, so it cannot be used", f"カード {code} はエンジンのスクリプトが未対応のため、まだ使えません"))
            if bool(card.type & EXTRA_TYPES) != (section == "extra"):
                problems.append((f"{card.name}（{code}）放错了主卡组或额外卡组", f"card {code} is in the wrong section", f"カード {code} の入れる場所（メイン／エクストラ）が違います"))
            copies[limit_code(code, card.base)] += 1

    def check_limit(base, count, allowed):
        if count > allowed:
            name = cards[base].name if base in cards else base
            problems.append((f"{name}（{base}）放了 {count} 张，最多 {allowed} 张", f"{count} copies of card {base}, the limit is {allowed}", f"カード {base} が {count} 枚あります（{allowed} 枚まで）"))

    names = Counter()
    for code, count in copies.items():
        # Resolve the name after merging artworks, including artwork of a rule-name alias.
        names[cards[code].base if code in cards else code] += count
        if code in environment.limits:
            check_limit(code, count, environment.limits[code])
    for base, count in names.items():
        check_limit(base, count, 3)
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
