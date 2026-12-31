"""Independent single-seat protocol fixtures. No recordings or duel engine.

The example deck supplies real passcodes for encoders with a vocabulary.
The packets exercise the interface, not the card scripts or a strategy.
"""
from __future__ import annotations

from dataclasses import dataclass
import struct

from ._client.netduel import constants as C
from ._client.netduel.actions import OPCODE_ISCODE, OPCODE_ISTYPE, OPCODE_OR
from .text import say

# This fixture is fully specified without a server, filesystem or RNG.
_MONSTERS = (75498415,81105204,58820853,49003716,85215458,2009101,22835145,46710683)
_BACKROW = (5318639,91351370,44095762,59839761,70342110)
_EXTRA = (33236860,9012916,69031175,76913983,17377751)
_MAIN = tuple(code for code in _MONSTERS + _BACKROW for _ in range(3)) + (53129443,)
_HAND = _MONSTERS[:3] + (_MONSTERS[0],_BACKROW[0])


def deck():
    return dict(main=list(_MAIN),extra=[code for code in _EXTRA for _ in range(3)],side=[])


@dataclass(frozen=True)
class Case:
    name: str
    title: str
    msg: int
    body: bytes
    before: tuple[tuple[int,bytes], ...] = ()
    player: int = 0
    battle: bool = False
    needs_cards: bool = False

    def packets(self):
        yield C.MSG_START, struct.pack("<BBIIHHHH", self.player,5,8000,8000,40,15,40,15)
        for seat in (0,1):
            codes = _HAND if seat == self.player else (0,)*5
            yield C.MSG_DRAW, struct.pack("<2B5I",seat,5,*codes)
        yield C.MSG_NEW_TURN, b"\0"
        yield C.MSG_NEW_PHASE, struct.pack("<H", C.PHASE_MAIN1)
        if self.battle:
            yield C.MSG_NEW_PHASE, struct.pack("<H", C.PHASE_END)
            yield C.MSG_NEW_TURN, b"\1"
            yield C.MSG_NEW_PHASE, struct.pack("<H", C.PHASE_MAIN1)
        yield from self.before
        if self.battle:
            yield C.MSG_NEW_PHASE, struct.pack("<H", C.PHASE_BATTLE_STEP)
        yield self.msg, self.body


def _u(*values):
    return struct.pack(f"<{len(values)}I",*values)


def _row(code,seat,zone,slot):
    return struct.pack("<I3B",code,seat,zone,slot)


def _rows(*rows):
    return bytes([len(rows)]) + b"".join(rows)


def _move(code,source,target):
    return C.MSG_MOVE, struct.pack("<I8BI",code,*source,*target,0)


def _chain(forced):
    return bytes([1,2,0])+_u(1,2)+b"".join(
        bytes([0,forced])+_row(code,1,C.LOCATION_HAND,i)+bytes([8])+_u(code<<4)
        for i,code in enumerate(_HAND[:2]))


def fixtures():
    """Each case ends at a single question. A multi-pick can call choose several times."""
    h = [_row(code,0,2,i) for i,code in enumerate(_HAND)]
    cards = [row+bytes([8]) for row in h]
    desc = _HAND[0] << 4
    field = tuple(_move(_HAND[i],(0,2,0,8),(0,4,i,1)) for i in range(3))
    monsters = [_row(_HAND[i],0,4,i) for i in range(3)]
    to_grave = tuple(_move(_HAND[i],(0,2,slot,8),(0,16,j,1)) for j,(i,slot) in enumerate(((0,0),(3,2))))
    grave = [_row(_HAND[0],0,16,i)+bytes([1]) for i in range(2)]
    hidden = _rows(*(_row(0,1,2,i)+bytes([8]) for i in range(5)))
    show_hand = (C.MSG_CONFIRM_CARDS,bytes([0,0])+_rows(*(_row(v,1,2,i) for i,v in enumerate(_HAND))))
    show_extra = (C.MSG_CONFIRM_CARDS,bytes([0,0])+_rows(*(_row(v,1,64,i) for i,v in enumerate(_EXTRA))))
    shuffle = (C.MSG_SHUFFLE_HAND,bytes([1,5])+bytes(20))
    search = [ _row(v,1,1,i) for i,v in enumerate(_MONSTERS[:3]) ]
    visible = (C.MSG_CONFIRM_CARDS,bytes([0,0])+_rows(*search))
    blind = (visible,(C.MSG_SHUFFLE_DECK,bytes([1])),
             _move(0,(1,1,0,8),(1,2,5,8)),(C.MSG_SHUFFLE_DECK,bytes([1])))
    attack = _move(_HAND[0],(1,2,0,8),(1,4,0,1))
    yield Case("main",say("主要阶段的指令和阶段切换","Main-phase commands and phase change","メインフェイズの行動と移行"),
               C.MSG_SELECT_IDLECMD,bytes([0])+_rows(*h[:3])+bytes(2)+_rows(*h[:3])+_rows(h[4])
               +_rows(h[4]+_u(0))+bytes([0,1,1]))
    yield Case("battle",say("后攻直接攻击与阶段切换","Direct attack and phase change as second player","後攻の直接攻撃とフェイズ移行"),
               C.MSG_SELECT_BATTLECMD,bytes([1,0])+_rows(_row(_HAND[0],1,4,0)+bytes([1]))+bytes([1,1]),
               (attack,),player=1,battle=True)
    yield Case("effect",say("是否使用指定效果","Optional effect","効果を発動するか"),
               C.MSG_SELECT_EFFECTYN,bytes([0])+cards[0]+_u(desc+1))
    yield Case("yes-no",say("一般是非题","Yes or no","はい・いいえ"),C.MSG_SELECT_YESNO,bytes([0])+_u(30))
    yield Case("options",say("多项效果和无标签选项","Effect options including an unlabelled row","複数の効果と説明のない選択肢"),
               C.MSG_SELECT_OPTION,bytes([0,3])+_u(desc,desc+1,0))
    yield Case("pick-two",say("逐张选两张","Pick exactly two cards","2 枚を順に選ぶ"),
               C.MSG_SELECT_CARD,bytes([0,0,2,2])+_rows(*cards[:4]))
    yield Case("optional",say("可选零到两张","Select zero to two cards","0～2 枚を選ぶ"),
               C.MSG_SELECT_CARD,bytes([0,0,0,2])+_rows(*cards[:3]))
    yield Case("grave-copies",say("墓地同名卡各有自己的位置","Separate copies in the Graveyard","墓地の同名カードを位置で区別"),
               C.MSG_SELECT_CARD,bytes([0,0,1,1])+_rows(*grave),to_grave)
    yield Case("blind-hand",say("对方未公开的手牌","Hidden opposing hand","非公開の相手手札"),
               C.MSG_SELECT_CARD,bytes([0,0,1,1])+hidden)
    yield Case("shown-hand",say("从对方展示的手牌中选一张","Select from the revealed hand","公開された相手手札から選ぶ"),
               C.MSG_SELECT_CARD,bytes([0,0,1,1])+hidden,(show_hand,))
    yield Case("shuffled-hand",say("手牌展示后洗切，原位置失效","Hand shuffle invalidates revealed slots","公開後のシャッフルで手札の位置が失効"),
               C.MSG_SELECT_CARD,bytes([0,0,1,1])+hidden,(show_hand,shuffle))
    yield Case("shown-extra",say("从展示的对方额外卡组选择","Select from revealed opposing Extra Deck cards","公開された相手 EX デッキから選ぶ"),
               C.MSG_SELECT_CARD,bytes([0,0,1,1])+_rows(*(_row(0,1,64,i)+bytes([8]) for i in range(len(_EXTRA)))),(show_extra,))
    yield Case("blind-search",say("展示三张后匿名加手","Three shown cards and an anonymous addition","3 枚を公開して非公開のまま手札に加える"),
               C.MSG_SELECT_YESNO,bytes([0])+_u(30),blind)
    banned = (_move(_HAND[0],(0,2,0,8),(0,32,0,8)),_move(0,(1,2,0,8),(1,32,0,8)))
    yield Case("banished",say("双方里侧除外的可见性","Face-down banished cards on both sides","両者の裏側除外の公開範囲"),
               C.MSG_SELECT_CARD,bytes([0,0,1,1])+_rows(_row(_HAND[0],0,32,0)+bytes([8]),_row(0,1,32,0)+bytes([8])),banned)
    yield Case("chain",say("对方回合可选连锁","Optional chain on the opponent's turn","相手ターンの任意チェーン"),
               C.MSG_SELECT_CHAIN,_chain(0),player=1)
    yield Case("forced-chain",say("两项必发连锁中选一项","Choose between mandatory chain links","強制チェーンの順序"),
               C.MSG_SELECT_CHAIN,_chain(1),player=1)
    yield Case("empty-chain",say("无连锁可选，自动放行","Empty chain window","応答できないチェーン"),
               C.MSG_SELECT_CHAIN,bytes(11))
    yield Case("place",say("可取消的选格","Cancellable zone selection","キャンセル可能なゾーン選択"),
               C.MSG_SELECT_PLACE,bytes([0,0])+_u(0xfffffffc))
    yield Case("places",say("在双方的区域中选两格","Select two zones across the field","両フィールドから 2 か所選択"),
               C.MSG_SELECT_PLACE,bytes([0,2])+_u(0xfffcfffc))
    yield Case("position",say("选择表示形式","Battle position","表示形式"),
               C.MSG_SELECT_POSITION,bytes([0])+_u(_HAND[0])+bytes([5]))
    yield Case("tribute",say("有不同解放值的候选","Weighted tributes","リリースの重み"),
               C.MSG_SELECT_TRIBUTE,bytes([0,0,2,2])+_rows(*(v+bytes([w]) for v,w in zip(monsters,[1,1,2]))),field)
    yield Case("chain-order",say("三项连锁排序","Order three chain links","3 件のチェーン順を選ぶ"),
               C.MSG_SORT_CHAIN,bytes([0])+_rows(*monsters),field)
    counters = tuple((C.MSG_ADD_COUNTER,struct.pack("<H3BH",1,0,4,i,n)) for i,n in enumerate([1,2]))
    yield Case("counters",say("分配取除指示物的数量","Allocate counter removal","取り除くカウンターの配分"),
               C.MSG_SELECT_COUNTER,struct.pack("<BHH",0,1,2)+_rows(monsters[0]+b"\x01\0",monsters[1]+b"\x02\0"),field+counters)
    yield Case("sum-exact",say("含必选项的精确求和","Exact sum with mandatory material","必須素材を含む合計一致"),
               C.MSG_SELECT_SUM,bytes([0,0])+_u(5)+bytes([1,1])+_rows(monsters[0]+_u(2))+
               _rows(monsters[1]+_u(3),monsters[2]+_u((3<<16)|1)),field)
    yield Case("sum-minimum",say("至少达到目标值","Sum reaching a minimum","合計値が下限以上"),
               C.MSG_SELECT_SUM,bytes([1,0])+_u(5)+bytes([0,0,0])+_rows(*(v+_u(w) for v,w in zip(monsters,[2,3,4]))),field)
    yield Case("disable-field",say("指定不可使用的区域","Disable zones","使用不可のゾーンを指定"),
               C.MSG_SELECT_DISFIELD,bytes([0,2])+_u(0xfff8ffff))
    yield Case("card-order",say("将三张牌排序或保留原顺序","Order three cards or keep their order","3 枚を並べ替えるか順序を保つ"),
               C.MSG_SORT_CARD,bytes([0])+_rows(*(_row(code,0,1,34-i) for i,code in enumerate(_MONSTERS[3:6]))))
    yield Case("continue",say("已选一张，可继续或结束","One selected, continue or finish","1 枚選択済みで続行または完了"),
               C.MSG_SELECT_UNSELECT_CARD,bytes([0,1,0,1,3])+_rows(*cards[1:3])+_rows(cards[0]))
    yield Case("rock-paper-scissors",say("石头剪刀布","Rock, paper, scissors","じゃんけん"),
               C.MSG_ROCK_PAPER_SCISSORS,bytes([0]))
    yield Case("race",say("宣言两个种族","Announce two types","種族を 2 つ宣言"),C.MSG_ANNOUNCE_RACE,bytes([0,2])+_u(7))
    yield Case("attribute",say("宣言属性","Announce an attribute","属性を宣言"),C.MSG_ANNOUNCE_ATTRIB,bytes([0,1])+_u(7))
    yield Case("announce-card",say("在给定卡名中宣言","Declare one of the given names","指定リストからカード名を宣言"),
               C.MSG_ANNOUNCE_CARD,bytes([0,5])+_u(_HAND[0],OPCODE_ISCODE,_HAND[1],OPCODE_ISCODE,OPCODE_OR))
    yield Case("announce-number",say("宣言数字，回复原下标","Announce a number by its original index","数字を元の添字で宣言"),
               C.MSG_ANNOUNCE_NUMBER,bytes([0,3])+_u(10,55,90))
    yield Case("catalogue",say("从本地全卡表筛选怪兽宣言","Declare a monster from a local catalogue","ローカル全カード情報からモンスター名を宣言"),
               C.MSG_ANNOUNCE_CARD,bytes([0,2])+_u(1,OPCODE_ISTYPE),needs_cards=True)
