"""公开身份账本：谁看过哪一张，双方都知道。

「披露即输入」是本项目的一条硬规则：一张卡被发动、被展示、被确认之后，它的
身份对双方就是公开的，此后**不得再被重新匿名化**。这个模块是这条规则在整个
仓库里的唯一实现——语料生成侧（``worldmodel/engine.py``）与在线 bridge 侧
（``netduel/board.py``）都用它，因为它喂的是同一个可见性谓词
（``worldmodel/state.identity_visible``），两边各写一份就会悄悄漂移。

放在 ``netduel`` 而不是 ``worldmodel``：``worldmodel.state`` 已经依赖
``netduel.board``，反向导入会成环。这个模块只依赖 ``netduel.constants``。

v2 的三条改动
-------------

1. **身份不明的牌离开某区不再整区遗忘。**旧账本的 ``_forget_zone_for_viewer``
   把该区所有已证明的身份一起清掉。旁观者一定推得出的下界比这紧得多：一张牌
   离开，最多让每个卡号的保证张数各减一张。见 :meth:`_depart_unidentified`。
2. **向量区补上槽位跟踪。**``MSG_MOVE`` 的 ``previous`` / ``current`` 位置字
   在服务器分发时**不被抹除**（``gframe/single_duel.cpp:1011-1035`` 只把
   ``code`` 写零），而 ``field::remove_card`` / ``field::add_card`` 的重排规则
   是确定的（``ygopro-core/field.cpp:204-249`` 与 ``:161-171``，配合
   ``reset_sequence``，``field.cpp:1010``）。所以观察者能跟住槽位，钉在别的
   槽位上的身份不必因为一次无关的离场而失效。
3. **类别约束。**由某个效果从卡组检索进手牌 / 从卡组盖放的牌，身份未公开，但
   发动卡的身份是公开的（``MSG_CHAINING``），它的卡文限定了可采集合。账本把
   这条限制记成对该槽位的约束，交给采样器。

三条都只吃观察者合法收到的报文，没有一条用到真值。
"""

from __future__ import annotations

import struct
from collections import Counter
from dataclasses import dataclass
from typing import Mapping

from . import constants as C


def confirmation_records(msg: int, body: bytes) -> tuple[tuple[int, int, int, int], ...]:
    """Decode a complete confirmation as controller, location, slot, code."""
    if msg not in (C.MSG_CONFIRM_CARDS, C.MSG_CONFIRM_DECKTOP, C.MSG_CONFIRM_EXTRATOP):
        return ()
    head = 3 if msg == C.MSG_CONFIRM_CARDS else 2
    if len(body) < head or body[0] not in (0, 1) or len(body) != head + 7 * body[head-1]:
        return ()
    result = []
    for code, player, zone, slot in struct.iter_unpack("<I3B", body[head:]):
        if player not in (0, 1):
            return ()
        result.append((player, zone, slot, code & 0x7fffffff))
    return tuple(result)


def unordered_deck_group(rows) -> bool:
    """An ordinary display from one deck, possibly with cards from its hand.
    A missing name or a repeated line cannot establish the order of a deck.
    """
    return (any(z == C.LOCATION_DECK for _,z,_,_ in rows)
            and all(p == rows[0][0] and z in (C.LOCATION_DECK,C.LOCATION_HAND) for p,z,_,_ in rows))


__all__ = [
    "DISCLOSURE_LEDGER_SCHEMA",
    "DISCLOSURE_LEDGER_SCHEMA_KEY",
    "LEGACY_DISCLOSURE_LEDGER_SCHEMA",
    "ledger_schema_of",
    "ledger_stamp",
    "require_current_ledger_schema",
    "CategoryConstraint",
    "SLOT_HISTORY_DERIVABLE_STATUS_MASK",
    "SlotHistory",
    "CategoryRestrictions",
    "DisclosureLedger",
    "resolve_disclosure",
]

#: 账本的口径版本。改动会改变 ``mask_for`` 的输出，从而改变张量化输入与历史，
#: 所以每一份带 provenance 的产物都要把它盖进去，混版数据不得静默拼接。
#:
#: v4（2026-09-03）接上了 ``MSG_SWAP``。凡是出现过场上对调的对局，v3 之后每一条
#: 经过那两格的 ``MSG_MOVE`` 都记在错的卡号上，账本因此与 v4 逐张不同——这不是新
#: 增一列可以向后兼容的改动，而是同一段公开报文流解出**不同的已公开集合**，所以
#: 必须换号，让 v3 导出的产物在 :func:`require_current_ledger_schema` 处失败关闭。
#:
#: v5（2026-09-26）：一张身份不明的牌离场时才露出卡号，而这一区已知的同名牌都
#: 锚定在别的格子上时，不再把已知张数减一（原来锚点还在、张数却归零，解析时锚点
#: 被跳过，那一格的身份就丢了）。同一段公开报文流解出的已公开集合与 v4 不同。
#: v6，普通展示中主卡组行号只标识展示项目。手牌混合展示也不改变已知牌顶。
#: 基于旧版账本的张量请从原始单席记录重新生成。
DISCLOSURE_LEDGER_SCHEMA = "mirrorforce_disclosure_ledger/v6"

#: v1 是「身份不明的牌离场就整区遗忘」那一版。产物里**没有**这个字段就是 v1
#: 导出的：字段是随 v2 一起加的，所以读到缺失时按 v1 处理，不得当成未知。
LEGACY_DISCLOSURE_LEDGER_SCHEMA = "mirrorforce_disclosure_ledger/v1"

#: provenance 里盖章用的字段名。写入方用 :func:`ledger_stamp`，读取方用
#: :func:`ledger_schema_of` 或 :func:`require_current_ledger_schema`，
#: 三者共用这一个名字——每个产物各写一份字面量与各自的默认值，正是混版能
#: 悄悄拼接的来源。
DISCLOSURE_LEDGER_SCHEMA_KEY = "disclosure_ledger_schema"


def ledger_stamp() -> dict[str, str]:
    """盖章：把本次构建的账本口径版本写进 provenance。

    写入方统一 ``**ledger_stamp()`` 展开进自己的 provenance 字典，这样字段名与
    取值只有这一处定义。
    """

    return {DISCLOSURE_LEDGER_SCHEMA_KEY: DISCLOSURE_LEDGER_SCHEMA}


def ledger_schema_of(
    provenance,
    *,
    default: str = LEGACY_DISCLOSURE_LEDGER_SCHEMA,
) -> str:
    """读出一份 provenance 是用哪个版本的账本导出的。

    缺字段就是 ``default``（默认 v1）：这个字段是随 v2 一起加的，所以「没有」
    是一个确定的答案，不是未知。
    """

    if not isinstance(provenance, Mapping):
        return default
    return str(provenance.get(DISCLOSURE_LEDGER_SCHEMA_KEY, default))


def require_current_ledger_schema(
    provenance,
    *,
    where: str,
    error: type[Exception] = ValueError,
) -> str:
    """确认这份 provenance 与当前构建同口径，不同就抛 ``error``。

    给消费 ``mask_for`` 派生内容的读取方用：账本口径决定对方哪几张牌算已公开，
    两个口径的数据拼在一起，标签与特征的含义就不一样了。
    """

    found = ledger_schema_of(provenance)
    if found != DISCLOSURE_LEDGER_SCHEMA:
        raise error(
            f"{where}: disclosure-ledger calibration differs from this build: "
            f"{found!r} != {DISCLOSURE_LEDGER_SCHEMA!r}"
        )
    return found

#: 「向量区」：``field`` 用 ``std::vector`` 存，删一张会 ``reset_sequence``
#: 把后面的区序整体前移，插一张会把插入点起的区序整体后移
#: （``ygopro-core/field.cpp:161-249``、``field.cpp:1010``）。位移是确定的，
#: 而 ``MSG_MOVE`` 带着离场/进场的区序，所以观察者跟得住。
_LIST_LOCATIONS = frozenset({
    C.LOCATION_DECK,
    C.LOCATION_HAND,
    C.LOCATION_GRAVE,
    C.LOCATION_REMOVED,
    C.LOCATION_EXTRA,
})

#: 定长区：``list_mzone`` / ``list_szone`` 是定长数组，删一张只把该格置零，
#: 区序不动（``field.cpp:207-212``）。这两区的张数记账**只有钉在槽位上才有
#: 意义**：一条「这区里有一张 X」而不知道是哪一格，
#: :func:`resolve_disclosure` 会按区序升序随便挑一格填回去，那是凭空多出来的
#: 位置信息。所以定长区一旦失去槽位锚点，对应的张数一并作废。
_FIXED_LOCATIONS = frozenset({C.LOCATION_MZONE, C.LOCATION_SZONE})


@dataclass(frozen=True)
class CategoryConstraint:
    """一条对某张隐藏牌身份的公开限制。

    ``sequence is None`` 表示锚点已经丢了（例如洗过手牌），但「这一区里还有一张
    落在 ``codes`` 里的牌」这句话仍然成立。
    """

    #: 该牌所在的区（``LOCATION_HAND`` / ``LOCATION_SZONE`` / ...）
    location: int
    #: 区序；``None`` 表示只知道在这一区，不知道在哪个槽位
    sequence: int | None
    #: 可采集合：身份必须落在这些卡号里
    codes: frozenset[int]
    #: 推出这条限制的发动卡卡号（``MSG_CHAINING`` 给的，公开）
    source_code: int

    def as_dict(self) -> dict:
        return {
            "location": int(self.location),
            "sequence": None if self.sequence is None else int(self.sequence),
            "codes": sorted(int(code) for code in self.codes),
            "source_code": int(self.source_code),
        }


#: 盖卡槽位历史里**能从公开报文推出来**的 status 位。
#:
#: 只有 ``STATUS_SET_TURN``（``ygopro-core/common.h:200``）：它在盖放时置位
#: （``operations.cpp:2472`` 与 ``:2600``），在回合结束的重置循环里清掉
#: （``processor.cpp:3705``），离场时也清掉（``operations.cpp:4656``）。三处都
#: 对应公开报文，所以「这张是不是本回合盖的」是公开事实。
#:
#: 其余 status 位一概推不出来：它们记的是这张**具体的卡**经历过什么
#: （``STATUS_EFFECT_ENABLED``、``STATUS_SUMMON_TURN``、
#: ``STATUS_ATTACK_CANCELED`` 等），而里侧卡的身份与经历对观察者不可见。
#: 消费方（``v2/public_particles.py``）必须把掩码外的位当成零，不得当成
#: 「已知为零」——见 :class:`SlotHistory` 的说明。
SLOT_HISTORY_DERIVABLE_STATUS_MASK = 0x0010  # STATUS_SET_TURN


@dataclass(frozen=True)
class SlotHistory:
    """一个盖卡槽位的公开历史。**一个槽位一条记录**，为 C++ 侧留的形状。

    字段与 ``Debug.SetCardState`` 的入参一一对应，也与
    ``v2/public_particles.py`` 的 ``PublicSlotHistoryRow`` 同形：
    ``(location, sequence, status, turnid, turn_counter)``。

    三个字段的可靠性不一样，消费方要分开看：

    ``turnid``
        **精确。**这一格现在这张牌是哪个回合进来的。``field::add_card`` 把
        ``infos.turn_id`` 写进 ``pcard->turnid``，而 ``infos.turn_id`` 正好在
        ``MSG_NEW_TURN`` 之前自增（``processor.cpp:3756-3759``），所以数
        ``MSG_NEW_TURN`` 就能对齐。
    ``status``
        **只有 :data:`SLOT_HISTORY_DERIVABLE_STATUS_MASK` 里的位有意义。**
        其余位一律为零，含义是「推不出来」，不是「已知为零」。
        实测残差：多卡组语料上 4,922 个槽位里有 5 个（0.10%）本位偏低——
        ``operations.cpp:4936`` 那条路径把一张卡重新变回里侧时也置这个位，而它对
        外只表现为一条 ``MSG_POS_CHANGE``，与普通的翻回里侧在公开报文上无法区分。
        账本在这里**偏保守**（记 0），realizer 贴回去的卡因此少一个位，后果是
        引擎对陷阱/速攻魔法的发动条件更宽松，而不是更严。pilot100 上该残差为 0。

    ``turn_counter``
        **推不出来，一律给 0。**引擎里它只由脚本的 ``Card.SetTurnCounter``
        改（``libcard.cpp:1408``），新卡默认 0（``card.h:178``）。哪张卡会改
        它取决于卡的身份，而里侧卡的身份不可见。0 是新放置槽位的真值，
        对被脚本改过计数器的槽位则是低估。
    """

    location: int
    sequence: int
    status: int
    turnid: int
    turn_counter: int

    def as_row(self) -> tuple[int, int, int, int, int]:
        """``PublicSlotHistoryRow`` 形状，直接喂给 ``public_particles``。"""

        return (int(self.location), int(self.sequence), int(self.status),
                int(self.turnid), int(self.turn_counter))


class CategoryRestrictions:
    """发动卡卡号 → 该效果能取到的卡号集合。

    这是一张**外挂的、显式的**表，账本默认不带任何条目。理由是可靠性方向：
    一条错的限制会让采样器把合法的假想局面判成不可实现，比不记这条限制更糟。
    所以这里不做「按 setcode 猜同系列」这类推断，只认调用方给进来的、逐条对过
    卡文的表；:meth:`from_setcodes` 提供的也是「给定规则 + 卡库 → 展开成卡号
    集合」的机械展开，规则本身仍由调用方负责。

    表本身是公开信息（双方都有同一份卡库），所以用它不违反部署观测契约。
    """

    __slots__ = ("_table",)

    def __init__(self, table: Mapping[int, frozenset[int]] | None = None) -> None:
        self._table: dict[int, frozenset[int]] = {}
        for code, allowed in (table or {}).items():
            codes = frozenset(int(value) & 0x7FFFFFFF for value in allowed)
            codes = frozenset(code for code in codes if code)
            if codes:
                self._table[int(code) & 0x7FFFFFFF] = codes

    def __bool__(self) -> bool:
        return bool(self._table)

    def __len__(self) -> int:
        return len(self._table)

    def get(self, source_code: int) -> frozenset[int] | None:
        return self._table.get(int(source_code) & 0x7FFFFFFF)

    def as_dict(self) -> dict[int, list[int]]:
        return {code: sorted(allowed) for code, allowed in sorted(self._table.items())}

    @classmethod
    def from_setcodes(
        cls,
        rules: Mapping[int, Mapping],
        pool: Mapping[int, object],
    ) -> "CategoryRestrictions":
        """按「系列 + 卡种」规则在卡库上展开成卡号集合。

        ``rules`` 形如 ``{发动卡卡号: {"setcodes": [0x??], "type_mask": ...,
        "type_value": ...}}``；``pool`` 是 ``code -> 带 setcodes/type 属性的
        对象``，:class:`mirrorforce.netduel.cards.CardPool` 的 ``cards`` 直接
        能用。``setcodes`` 按 ygopro 的 16 位分段比对（``write_setcode``），
        高 4 位是子系列，比对时先按掩码规则对齐。
        """

        table: dict[int, frozenset[int]] = {}
        for source, rule in rules.items():
            wanted = tuple(int(value) & 0xFFFF for value in rule.get("setcodes", ()))
            type_mask = int(rule.get("type_mask", 0))
            type_value = int(rule.get("type_value", 0))
            explicit = frozenset(int(value) for value in rule.get("codes", ()))
            allowed = set(explicit)
            selective = bool(wanted or type_mask)
            for code, data in pool.items():
                card_type = int(getattr(data, "type", 0) or 0)
                if type_mask and (card_type & type_mask) != type_value:
                    continue
                if wanted:
                    have = tuple(
                        int(value) & 0xFFFF
                        for value in (getattr(data, "setcodes", ()) or ())
                    )
                    if not any(_setcode_matches(one, other)
                               for one in have for other in wanted):
                        continue
                elif not selective:
                    continue
                allowed.add(int(code))
            if allowed:
                table[int(source)] = frozenset(allowed)
        return cls(table)


def _setcode_matches(have: int, wanted: int) -> bool:
    """``check_setcode`` 的 16 位比对（``ygopro-core/card_data.h:25-29``）：
    低 12 位（系列）必须相等，高 4 位（子系列）按掩码包含，空条目不匹配。"""

    return bool(have) and (have & 0x0FFF) == (wanted & 0x0FFF) and (
        have & wanted & 0xF000) == (wanted & 0xF000)


class DisclosureLedger:
    """公开身份的记账。**语料侧与在线 bridge 共用这一份实现。**

    「披露即输入」要求：一张卡被发动、被展示、被确认之后，它的身份对双方就是
    公开的，此后不得再被重新匿名化。这个账本只吃公开报文，标准客户端与 MD
    adapter 都能跑同一套，所以由它派生的输入列不违反部署观测契约。

    两层记账
    --------

    * **多重集**：``(控者, 区, 卡号) -> 张数``，是「这一区里至少有这么多张这个
      卡号」的下界。这一层不受区序位移与洗牌影响。
    * **槽位锚点**：``(控者, 区) -> {区序: 卡号}``，是「这一格就是这张」的证明。
      锚点按 ``field`` 的确定重排规则跟随移动；跟不住的时候（洗手牌、洗卡组）
      只清锚点，多重集那一层照留。

    两层的分工决定了离场规则（:meth:`_depart_unidentified`）：一张身份不明的牌
    离开某区时，**钉在别的槽位上的那些身份不会因此失效**，只有「不知道在哪一格」
    的那部分下界各减一张。旧版在这里整区清零，把已经证明过的手牌身份一起丢掉
    （见 ``docs/a3-particle-feasibility-2026-09-02.md`` §3.2）。
    """

    #: 见 :data:`DISCLOSURE_LEDGER_SCHEMA`
    SCHEMA = DISCLOSURE_LEDGER_SCHEMA

    __slots__ = (
        "_viewer_counts", "_slots", "_fresh", "_faceup_extra", "_claims",
        "_restrictions", "_last_chaining", "_slot_turns", "_turn",
        "_chain_stack",
    )

    def __init__(self, restrictions: CategoryRestrictions | Mapping | None = None
                 ) -> None:
        self._viewer_counts = (Counter(), Counter())
        self._slots: tuple[dict, dict] = ({}, {})
        self._fresh: tuple[dict, dict] = ({}, {})
        self._faceup_extra = (Counter(), Counter())
        self._claims: tuple[dict, dict] = ({}, {})
        if restrictions is None:
            self._restrictions = CategoryRestrictions()
        elif isinstance(restrictions, CategoryRestrictions):
            self._restrictions = restrictions
        else:
            self._restrictions = CategoryRestrictions(restrictions)
        self._last_chaining = 0
        #: 当前连锁上每一节的发动卡卡号，下标 0 是连锁 1。连锁**倒着结算**，
        #: 所以「现在正在结算哪一节」必须由 ``MSG_CHAIN_SOLVING`` 指定，
        #: 不能拿最后一次 ``MSG_CHAINING`` 顶替。
        self._chain_stack: list[int] = []
        #: ``(控者, 区) -> {区序: [进场回合, 是不是盖放进来的, 现在是不是里侧]}``。
        #: 盖卡槽位历史是**双方都看得见**的事实（位置字与表示形式不被抹除），
        #: 所以不按观察者分开记，一个槽位就一条。表侧的场上槽位也留着记录：
        #: ``pcard->turnid`` 记的是**进场**那个回合，翻面不会改它，所以翻到表侧
        #: 就丢掉记录会让之后翻回里侧时把 turnid 记成翻面的回合。
        self._slot_turns: dict[tuple[int, int], dict[int, list[int]]] = {}
        #: 已经数到第几个回合。``MSG_NEW_TURN`` 之前引擎刚把 ``infos.turn_id``
        #: 自增过，所以这个计数与 ``pcard->turnid`` 对齐。
        self._turn = 0

    # -- 只读视图 ----------------------------------------------------------

    @property
    def counts(self) -> Counter:
        """Omniscient lower bound retained for diagnostics and old reports."""

        result: Counter = Counter()
        for viewer_counts in self._viewer_counts:
            for key, count in viewer_counts.items():
                result[key] = max(result.get(key, 0), int(count))
        return result

    def known_counts(self, viewer: int) -> Counter:
        if viewer not in (0, 1):
            raise ValueError("disclosure viewer must be seat zero or one")
        return Counter(self._viewer_counts[int(viewer)])

    def known_code_at(
        self, viewer: int, controller: int, location: int, sequence: int
    ) -> int:
        """Return the exact code proved at this slot, or zero.

        Overlay slots use ``host_sequence << 8 | material_index`` internally;
        a host's location alone does not identify one of its materials.
        """

        if viewer not in (0, 1):
            raise ValueError("disclosure viewer must be seat zero or one")
        slots = self._slots[int(viewer)].get((int(controller), int(location)))
        if not slots:
            return 0
        return int(slots.get(int(sequence), 0))

    def known_slots(self, viewer: int, controller: int, location: int
                    ) -> dict[int, int]:
        """``区序 -> 卡号``：这一区上已证明的槽位身份（诊断与测试用）。"""

        if viewer not in (0, 1):
            raise ValueError("disclosure viewer must be seat zero or one")
        slots = self._slots[int(viewer)].get((int(controller), int(location)))
        return dict(slots or {})

    def faceup_extra_counts(self, viewer: int) -> Counter:
        if viewer not in (0, 1):
            raise ValueError("disclosure viewer must be seat zero or one")
        return Counter(self._faceup_extra[int(viewer)])

    def category_constraints(
        self, viewer: int, controller: int | None = None
    ) -> tuple[CategoryConstraint, ...]:
        """这位观察者对某个控者的隐藏牌还成立的那些类别约束。"""

        if viewer not in (0, 1):
            raise ValueError("disclosure viewer must be seat zero or one")
        out: list[CategoryConstraint] = []
        for (zone_controller, location), claims in self._claims[int(viewer)].items():
            if controller is not None and zone_controller != int(controller):
                continue
            for sequence, codes, source in claims:
                out.append(CategoryConstraint(
                    location=int(location),
                    sequence=None if sequence is None else int(sequence),
                    codes=codes,
                    source_code=int(source),
                ))
        out.sort(key=lambda item: (item.location,
                                   -1 if item.sequence is None else item.sequence,
                                   item.source_code, sorted(item.codes)))
        return tuple(out)

    def fresh_slots(self, viewer: int, controller: int) -> tuple[tuple[int, int], ...]:
        """``controller`` 场上那些「新到格」的 ``(区, 区序)``：身份不明的牌落进来之后，这一格
        的身份再没公开过（见 :meth:`_slot_arrive`）。

        账本认定这一格装的牌与此前证明过的每一张实例都不是同一张：此后这一格亮出身份，
        :meth:`disclose` 记作**多一张**。所以 :meth:`unanchored_identities` 里那几张已知
        身份、位置未知的牌，只能在这一区**不是**新到格的暗槽里——采样器必须守这一条，
        否则假想局面在这一格亮出其中一张，账本就会多记一张。
        """

        if viewer not in (0, 1) or controller not in (0, 1):
            raise ValueError("disclosure viewer and controller must be seat zero or one")
        return tuple(sorted((int(location), int(sequence))
                            for (zone_controller, location), sequences in self._fresh[int(viewer)].items()
                            if zone_controller == int(controller) and location in _FIXED_LOCATIONS
                            for sequence in sequences))

    def unanchored_identities(self, viewer: int, resolved=None) -> Counter:
        """这位观察者知道**是哪几张**、但不知道**在哪一格**的牌。

        返回 ``(控者, 区) -> 卡号 -> 张数``展平成的 ``Counter``，键是
        ``(控者, 区, 卡号)``，值是张数——多重集下界减去还钉在槽位上的那部分。

        两种来源，对应模型要分开看的两件事：

        * **手牌**：手牌洗过之后位置就没意义了（``field::shuffle``），但「他手上
          有这张」仍然成立。以前 :func:`resolve_disclosure` 把这些张数按区序升序
          钉到最小的几个槽位上，那是**编出来的位置**。
        * **场上盖卡**：盖卡洗切（``MSG_SHUFFLE_SET_CARD``）之后，观察者知道这
          几格装的是哪几张，但不知道谁在哪一格。

        两种情况下「是什么」都是公开的，「在哪儿」都不是。调用方（``mask_for``）
        把它们放进 ``StateSnapshot.revealed_unpositioned``，位置留空。
        """

        if viewer not in (0, 1):
            raise ValueError("disclosure viewer must be seat zero or one")
        placed: Counter = Counter()
        if resolved is not None:
            # 真正被 :func:`resolve_disclosure` 安上位置的那几张。用它而不是
            # 「账本里钉住的槽位数」：绑定可能与这份快照对不上（区被重建成
            # 只报张数时就会这样），那时这张牌一个位置也没拿到，仍然属于
            # 「知道是什么、不知道在哪儿」，不能凭空丢掉。
            for controller, location, _sequence, code in resolved:
                placed[(int(controller), int(location), int(code))] += 1
        else:
            for (controller, location), slots in self._slots[int(viewer)].items():
                for code in (slots or {}).values():
                    placed[(int(controller), int(location), int(code))] += 1
        out: Counter = Counter()
        for key, count in self._viewer_counts[int(viewer)].items():
            spare = int(count) - int(placed.get(key, 0))
            if spare > 0:
                out[key] = spare
        return out

    def slot_history(self, controller: int | None = None
                     ) -> tuple[SlotHistory, ...]:
        """盖卡槽位的公开历史，按 ``(区, 区序)`` 排序。

        与 :meth:`category_constraints` 并排，走同一条公开证据路径喂给采样器。
        每个还盖着的槽位一条记录；``controller`` 给定时只返回那一方的。
        """

        out: list[SlotHistory] = []
        for (zone_controller, location), slots in self._slot_turns.items():
            if controller is not None and zone_controller != int(controller):
                continue
            for sequence, record in slots.items():
                turnid, placed_by_set, facedown = record
                if not facedown:
                    continue  # 表侧的场上槽位不是盖卡，只是留着 turnid
                status = 0
                # STATUS_SET_TURN 只在「盖放进来的那个回合之内」成立：回合结束
                # 的重置循环会清掉它（``processor.cpp:3705``）。
                if placed_by_set and turnid == self._turn:
                    status |= SLOT_HISTORY_DERIVABLE_STATUS_MASK
                out.append(SlotHistory(
                    location=int(location),
                    sequence=int(sequence),
                    status=status,
                    turnid=int(turnid),
                    turn_counter=0,
                ))
        out.sort(key=lambda row: (row.location, row.sequence))
        return tuple(out)

    def slot_history_rows(self, controller: int | None = None
                          ) -> tuple[tuple[int, int, int, int, int], ...]:
        """:meth:`slot_history` 的 ``PublicSlotHistoryRow`` 形式。"""

        return tuple(row.as_row() for row in self.slot_history(controller))

    # -- 盖卡槽位历史的维护 ------------------------------------------------

    def observe_new_turn(self, body: bytes | None = None) -> None:
        """``MSG_NEW_TURN``：回合计数加一，与 ``infos.turn_id`` 对齐。"""

        del body  # 只需要「又过了一个回合」，谁的回合不影响槽位历史
        self._turn += 1

    def _slot_history_depart(self, zone: tuple[int, int], sequence: int) -> None:
        slots = self._slot_turns.get(zone)
        if slots is None:
            return
        slots.pop(int(sequence), None)
        if zone[1] in _LIST_LOCATIONS:
            self._slot_turns[zone] = {
                (slot - 1 if slot > int(sequence) else slot): record
                for slot, record in slots.items()}
        if not self._slot_turns.get(zone):
            self._slot_turns.pop(zone, None)

    def _slot_history_arrive(self, zone: tuple[int, int], sequence: int,
                             position: int) -> None:
        """一张牌进这一格。里侧就建/换记录，表侧就把记录删掉。"""

        slots = self._slot_turns.get(zone, {})
        if zone[1] in _LIST_LOCATIONS:
            slots = {(slot + 1 if slot >= int(sequence) else slot): record
                     for slot, record in slots.items()}
        else:
            slots.pop(int(sequence), None)
        facedown = bool(position & C.POS_FACEDOWN) and not bool(
            position & C.POS_REVEAL)
        # ``placed_by_set`` 一律先记 0：里侧进场不等于盖放（效果可以把怪以里侧
        # 守备直接特殊召唤出来，那不置 ``STATUS_SET_TURN``）。只有 ``MSG_SET``
        # 才是盖放的公开凭据，见 :meth:`observe_set`。
        if facedown or int(zone[1]) in _FIXED_LOCATIONS:
            slots[int(sequence)] = [self._turn, 0, 1 if facedown else 0]
        if slots:
            self._slot_turns[zone] = slots
        else:
            self._slot_turns.pop(zone, None)

    def observe_set(self, body: bytes) -> None:
        """``MSG_SET``：``code(4) 位置字(4)``（``operations.cpp:2406-2408``）。

        这是「盖放」唯一的公开凭据，也是 ``STATUS_SET_TURN`` 唯一的来源：核心在
        置位那两处紧接着就写这条报文（``operations.cpp:2472`` 配 ``:2484``、
        ``:2600`` 配 ``:2612``），服务器对双方广播、只把 ``code`` 写零
        （``single_duel.cpp:1051-1058``）。从里侧进场本身不算盖放——效果可以把怪
        以里侧守备特殊召唤出来，那不置位。
        """

        if len(body) < 8:
            return
        (_code, at) = struct.unpack_from("<II", body, 0)
        controller = int(at) & 0xFF
        location = (int(at) >> 8) & 0xFF
        sequence = (int(at) >> 16) & 0xFF
        slots = self._slot_turns.get((controller, location))
        if slots is None:
            return
        record = slots.get(sequence)
        if record is not None:
            record[0] = self._turn
            # 只有魔陷区的盖放会置 ``STATUS_SET_TURN``（``operations.cpp:2472``
            # 与 ``:2600``，两处都 ``move_to_field(..., LOCATION_SZONE, ...)``）。
            # 怪兽的里侧召唤同样发 ``MSG_SET``（``:2406``），但那一段置的是
            # ``STATUS_SUMMON_TURN`` 与 ``STATUS_CANNOT_CHANGE_FORM``，
            # 不置 ``STATUS_SET_TURN``——这个位只被陷阱与速攻魔法的发动条件读
            # （``effect.cpp:200-202``）。
            record[1] = 1 if location == C.LOCATION_SZONE else 0
            record[2] = 1

    def observe_pos_change(self, body: bytes) -> None:
        """``MSG_POS_CHANGE``：翻面是唯一会公开播报表示形式变化的报文。

        载荷 ``code(4) player(1) location(1) sequence(1) prev(1) new(1)``，
        与 ``netduel/board.py`` 的解析同一份口径。翻到表侧就把记录删掉（这一格
        不再是盖卡）；翻回里侧就重新建一条，但**不置** ``STATUS_SET_TURN``——
        效果翻回里侧不是盖放。
        """

        if len(body) < 9 or body[4] not in (0, 1):
            return
        controller = int(body[4])
        location = int(body[5]) & 0x7F
        sequence = int(body[6])
        new_position = int(body[8]) & 0x0F
        if location not in _FIXED_LOCATIONS:
            return
        zone = (controller, location)
        slots = self._slot_turns.get(zone, {})
        record = slots.get(sequence)
        facedown = 1 if (new_position & C.POS_FACEDOWN) else 0
        if record is None:
            # 没见过这一格进场（例如账本是半局接上的），只能把翻面这一刻当作
            # 进场回合——这是低估，标记为非盖放。
            slots[sequence] = [self._turn, 0, facedown]
        else:
            # ``pcard->turnid`` 记的是进场回合，翻面不改它；翻面也不是盖放，
            # 所以 ``STATUS_SET_TURN`` 跟着清掉。
            record[1] = 0
            record[2] = facedown
        self._slot_turns[zone] = slots

    # -- 写入 --------------------------------------------------------------

    def disclose_faceup_extra(
        self,
        controller: int,
        code: int,
        *,
        copies: int = 1,
        audience: int = 0b11,
    ) -> None:
        """Seed a checked public face-up Extra Deck multiplicity lower bound."""

        controller = int(controller)
        code = int(code) & 0x7FFFFFFF
        copies = max(0, int(copies))
        audience = int(audience) & 0b11
        if not code or not copies or not audience:
            return
        for viewer in (0, 1):
            if not (audience & (1 << viewer)):
                continue
            key = (controller, code)
            self._faceup_extra[viewer][key] = max(
                int(self._faceup_extra[viewer].get(key, 0)), copies
            )
            known_key = (controller, C.LOCATION_EXTRA, code)
            self._viewer_counts[viewer][known_key] = max(
                int(self._viewer_counts[viewer].get(known_key, 0)), copies
            )

    def clear(self) -> None:
        for viewer in (0, 1):
            self._viewer_counts[viewer].clear()
            self._slots[viewer].clear()
            self._fresh[viewer].clear()
            self._faceup_extra[viewer].clear()
            self._claims[viewer].clear()
        self._last_chaining = 0
        self._chain_stack.clear()
        self._slot_turns.clear()
        self._turn = 0

    def disclose(
        self,
        controller: int,
        location: int,
        code: int,
        *,
        sequence: int | None = None,
        audience: int = 0b11,
    ) -> None:
        """Raise each entitled viewer's known multiplicity idempotently.

        A coordinate-free disclosure proves at least one copy.  A disclosure
        carrying a sequence anchors one distinct instance to that slot; seeing
        the same slot twice cannot reveal a second copy.  Losing the anchors
        (a shuffle we cannot follow) keeps the multiset lower bound.
        """

        controller = int(controller)
        location = int(location)
        code = int(code) & 0x7FFFFFFF
        audience = int(audience) & 0b11
        if location & C.LOCATION_OVERLAY:
            # Confirm/chaining coordinates do not carry a material index.
            # Only MOVE's fourth location byte can anchor an overlay card.
            sequence = None
        if not code or not audience:
            return
        key = (controller, location, code)
        zone = (controller, location)
        for viewer in (0, 1):
            if not (audience & (1 << viewer)):
                continue
            counts = self._viewer_counts[viewer]
            if sequence is None:
                counts[key] = max(int(counts.get(key, 0)), 1)
                continue
            slots = self._slots[viewer].setdefault(zone, {})
            fresh = self._fresh[viewer].get(zone)
            arrived = bool(fresh) and int(sequence) in fresh
            slots[int(sequence)] = code
            if arrived:
                fresh.discard(int(sequence))
            distinct = sum(1 for value in slots.values() if value == code)
            if arrived:
                # 这一格装的是**新到的**那张牌（见 :meth:`_slot_arrive`），与此前
                # 证明过的每一张实例都不是同一张，所以下界实打实多一张。洗过手牌
                # 之后锚点没了，``distinct`` 只数得出这一格，光靠它会把第二次检索
                # 到的同名卡算成同一张——A3 报告里两张 Hornet Drones 掉成一张就是
                # 这么来的。
                counts[key] = max(int(counts.get(key, 0)) + 1, distinct)
            else:
                counts[key] = max(int(counts.get(key, 0)), distinct)
            # 精确身份让同槽位上的类别约束变成多余的。
            self._drop_claims_at(viewer, zone, int(sequence))

    # -- 槽位锚点的维护 ----------------------------------------------------

    def _untrack_zone(self, viewer: int, controller: int, location: int) -> None:
        """洗牌：位置全乱了，锚点作废；多重集那一层不动。

        定长区的张数只有钉住槽位才有意义（见 :data:`_FIXED_LOCATIONS`），所以
        那两区连张数一起作废。
        """

        zone = (int(controller), int(location))
        self._slots[viewer].pop(zone, None)
        # 洗过之后区序不再指向原来那张牌，「哪一格是新到的」也就无从说起。
        self._fresh[viewer].pop(zone, None)
        if int(location) in _FIXED_LOCATIONS:
            self._drop_zone_counts(viewer, zone)
            self._claims[viewer].pop(zone, None)
            return
        claims = self._claims[viewer].get(zone)
        if claims:
            self._claims[viewer][zone] = [
                (None, codes, source) for _sequence, codes, source in claims]

    def _drop_zone_counts(self, viewer: int, zone: tuple[int, int]) -> None:
        counts = self._viewer_counts[viewer]
        for key in [key for key in counts
                    if key[0] == zone[0] and key[1] == zone[1]]:
            del counts[key]
        if zone[1] == C.LOCATION_EXTRA:
            for key in [key for key in self._faceup_extra[viewer]
                        if key[0] == zone[0]]:
                del self._faceup_extra[viewer][key]

    def _forget_zone_for_viewer(
        self, viewer: int, controller: int, location: int
    ) -> None:
        """整区遗忘。只在**成员真的变了而账本跟不住**时用（墓地卡组互换、
        场上盖卡洗切）。身份不明的牌离场**不**走这条路，走
        :meth:`_depart_unidentified`。"""

        zone = (int(controller), int(location))
        self._drop_zone_counts(viewer, zone)
        self._slots[viewer].pop(zone, None)
        self._fresh[viewer].pop(zone, None)
        self._claims[viewer].pop(zone, None)

    def forget_zone(self, controller: int, location: int) -> None:
        controller, location = int(controller), int(location)
        for viewer in (0, 1):
            self._forget_zone_for_viewer(viewer, controller, location)

    def _anchored(self, viewer: int, zone: tuple[int, int]) -> Counter:
        slots = self._slots[viewer].get(zone)
        return Counter(slots.values()) if slots else Counter()

    def _slot_depart(self, viewer: int, zone: tuple[int, int], sequence: int
                     ) -> int:
        """一张牌离开 ``zone`` 的 ``sequence`` 格；返回该格上已证明的卡号。

        向量区按 ``field::remove_card`` + ``reset_sequence`` 的规则把后面的锚点
        整体前移一格；定长区只把这一格删掉。
        """

        slots = self._slots[viewer].get(zone)
        fresh = self._fresh[viewer].get(zone)
        if slots is None and fresh is None:
            return 0
        code = int(slots.pop(int(sequence), 0)) if slots is not None else 0
        if fresh is not None:
            fresh.discard(int(sequence))
        if zone[1] in _LIST_LOCATIONS or zone[1] & C.LOCATION_OVERLAY:
            def later(slot):
                return slot > int(sequence) and (not zone[1] & C.LOCATION_OVERLAY
                                                 or slot >> 8 == int(sequence) >> 8)
            if slots is not None:
                shifted = {}
                for slot, value in slots.items():
                    shifted[slot - 1 if later(slot) else slot] = value
                self._slots[viewer][zone] = shifted
            if fresh is not None:
                self._fresh[viewer][zone] = {
                    slot - 1 if later(slot) else slot for slot in fresh}
        self._shift_claims(viewer, zone, int(sequence), departed=True)
        return code

    def _slot_arrive(self, viewer: int, zone: tuple[int, int], sequence: int,
                     code: int) -> None:
        """一张牌进 ``zone`` 的 ``sequence`` 格；``code`` 为 0 表示身份不明。"""

        slots = self._slots[viewer].get(zone)
        if slots is None:
            slots = {}
        fresh = set(self._fresh[viewer].get(zone) or ())
        if zone[1] in _LIST_LOCATIONS or zone[1] & C.LOCATION_OVERLAY:
            def later(slot):
                return slot >= int(sequence) and (not zone[1] & C.LOCATION_OVERLAY
                                                  or slot >> 8 == int(sequence) >> 8)
            shifted = {}
            for slot, value in slots.items():
                shifted[slot + 1 if later(slot) else slot] = value
            slots = shifted
            fresh = {slot + 1 if later(slot) else slot for slot in fresh}
        else:
            slots.pop(int(sequence), None)
            fresh.discard(int(sequence))
        self._shift_claims(viewer, zone, int(sequence), departed=False)
        if code:
            slots[int(sequence)] = int(code)
            fresh.discard(int(sequence))
            self._drop_claims_at(viewer, zone, int(sequence))
        else:
            # 身份不明的牌落进这一格。它与此前证明过的每一张实例都不是同一张，
            # 所以后面若有报文把这一格的身份亮出来，那是**多**一张的证据，
            # 不是重复记账（见 :meth:`disclose`）。
            fresh.add(int(sequence))
        self._slots[viewer][zone] = slots
        self._fresh[viewer][zone] = fresh

    def _lower_counts_after_a_blind_departure(
            self, viewer: int, zone: tuple[int, int]) -> None:
        """一张身份不明的牌离开 ``zone`` 之后，多重集那一层还剩什么。

        旁观者一定推得出的下界：走掉的那一张最多吃掉**一个**卡号的一份保证，
        所以每个卡号的下界各减一张；钉在别的槽位上的那些走不掉，构成下限。
        定长区没有「不知道在哪一格」的合法记账（见 :data:`_FIXED_LOCATIONS`），
        所以那两区直接落回锚点数。

        调用方有两个——身份不明的离场（:meth:`_depart_unidentified`）与跨区对调
        里认不出的那一边（:meth:`_swap_for_viewer`）。两处是同一条规则，写两遍
        就会分家。调用前锚点必须已经更新到离场之后的状态。
        """

        anchored = self._anchored(viewer, zone)
        counts = self._viewer_counts[viewer]
        fixed = zone[1] in _FIXED_LOCATIONS
        for key in [key for key in counts if (key[0], key[1]) == zone]:
            floor = int(anchored.get(key[2], 0))
            new = floor if fixed else max(floor, int(counts[key]) - 1)
            if new <= 0:
                del counts[key]
            else:
                counts[key] = new

    def _depart_unidentified(self, viewer: int, zone: tuple[int, int],
                             sequence: int) -> None:
        """一张身份不明的牌离开 ``zone``：这是本次修复的核心规则。

        旁观者一定推得出的下界：走掉的那一张最多吃掉**一个**卡号的一份保证，
        所以每个卡号的下界各减一张。钉在别的槽位上的那些身份走不掉，保持不变
        （``anchored``）。旧账本在这里整区清零，把已经证明过的身份一并抹掉。

        定长区没有「不知道在哪一格」的合法记账（见 :data:`_FIXED_LOCATIONS`），
        所以那两区直接落回锚点数。
        """

        fresh_hand = zone[1] == C.LOCATION_HAND and sequence in self._fresh[viewer].get(zone, ())
        pinned = self._slot_depart(viewer, zone, sequence)
        counts = self._viewer_counts[viewer]
        if pinned:
            # 走的是哪一张其实证明过了：只减这一个卡号。
            key = (zone[0], zone[1], pinned)
            if counts.get(key, 0) > 0:
                counts[key] -= 1
                if counts[key] <= 0:
                    del counts[key]
            self._drop_unanchored_claims(viewer, zone, departed_code=pinned)
            return
        if fresh_hand:
            # This publicly tracked arrival cannot be any member of the old
            # shuffled group. Neither its identities nor its old unpositioned
            # category facts are weakened when the fresh card leaves hidden.
            return
        self._lower_counts_after_a_blind_departure(viewer, zone)
        if zone[1] == C.LOCATION_EXTRA:
            for key in list(self._faceup_extra[viewer]):
                if key[0] != zone[0]:
                    continue
                new = max(0, int(self._faceup_extra[viewer][key]) - 1)
                capped = int(counts.get((zone[0], C.LOCATION_EXTRA, key[1]), 0))
                new = min(new, capped)
                if new <= 0:
                    del self._faceup_extra[viewer][key]
                else:
                    self._faceup_extra[viewer][key] = new
        self._drop_unanchored_claims(viewer, zone, departed_code=None)

    # -- 类别约束 ----------------------------------------------------------

    def _add_claim(self, viewer: int, zone: tuple[int, int], sequence: int | None,
                   codes: frozenset[int], source: int) -> None:
        if not codes:
            return
        self._claims[viewer].setdefault(zone, []).append(
            (sequence, codes, int(source)))

    def _drop_claims_at(self, viewer: int, zone: tuple[int, int], sequence: int
                        ) -> None:
        claims = self._claims[viewer].get(zone)
        if not claims:
            return
        kept = [item for item in claims if item[0] != sequence]
        if kept:
            self._claims[viewer][zone] = kept
        else:
            self._claims[viewer].pop(zone, None)

    def _shift_claims(self, viewer: int, zone: tuple[int, int], sequence: int,
                      *, departed: bool) -> None:
        claims = self._claims[viewer].get(zone)
        if not claims:
            return
        out = []
        for slot, codes, source in claims:
            if slot is None:
                out.append((None, codes, source))
                continue
            if departed:
                if slot == sequence:
                    continue  # 这一格走了，约束随之作废
                if zone[1] in _LIST_LOCATIONS and slot > sequence:
                    slot -= 1
            elif zone[1] in _LIST_LOCATIONS and slot >= sequence:
                slot += 1
            out.append((slot, codes, source))
        if out:
            self._claims[viewer][zone] = out
        else:
            self._claims[viewer].pop(zone, None)

    def _drop_unanchored_claims(self, viewer: int, zone: tuple[int, int], *,
                                departed_code: int | None) -> None:
        """离场之后，锚点丢了的那些约束还成不成立。

        锚点还在的约束不受影响：走的是别的格。锚点丢了的（洗过手牌），走掉的那
        一张有可能正是它，所以一律作废——除非我们知道走的是哪个卡号，而那个卡号
        不在这条约束的可采集合里。
        """

        claims = self._claims[viewer].get(zone)
        if not claims:
            return
        out = []
        for slot, codes, source in claims:
            if slot is not None:
                out.append((slot, codes, source))
                continue
            if departed_code and departed_code not in codes:
                out.append((slot, codes, source))
        if out:
            self._claims[viewer][zone] = out
        else:
            self._claims[viewer].pop(zone, None)

    def _record_restriction(self, viewer: int, controller: int, location: int,
                            sequence: int) -> None:
        allowed = self._restrictions.get(self._last_chaining)
        if not allowed:
            return
        self._add_claim(viewer, (int(controller), int(location)), int(sequence),
                        allowed, self._last_chaining)

    # -- 可见性谓词 --------------------------------------------------------

    @staticmethod
    def _source_exact_at(value: int, viewer: int) -> bool:
        controller = int(value) & 0xFF
        location = (int(value) >> 8) & 0xFF
        position = (int(value) >> 24) & 0xFF
        if location & C.LOCATION_OVERLAY:
            return True
        if controller == viewer:
            # A player knows their deck multiset, never the shuffled raw slot.
            return location != C.LOCATION_DECK
        if location in (
            C.LOCATION_DECK,
            C.LOCATION_HAND,
            C.LOCATION_EXTRA,
        ):
            return False
        return not bool(position & C.POS_FACEDOWN)

    @staticmethod
    def _destination_visible_at(value: int, viewer: int) -> bool:
        controller = int(value) & 0xFF
        location = (int(value) >> 8) & 0xFF
        position = (int(value) >> 24) & 0xFF
        if controller == viewer:
            # single_duel sends players[current_controller] the full code first.
            return True
        hidden_facedown = bool(position & C.POS_FACEDOWN) and not bool(
            position & C.POS_REVEAL
        )
        if not (location & (C.LOCATION_GRAVE | C.LOCATION_OVERLAY)) and (
            location & (C.LOCATION_DECK | C.LOCATION_HAND) or hidden_facedown
        ):
            return False
        return True

    # -- 移动 --------------------------------------------------------------

    def observe_move(
        self,
        previous: int,
        current: int,
        code: int,
        *,
        viewer: int | None = None,
    ) -> None:
        """一张牌换区。

        ``previous`` / ``current`` 是位置字，服务器**不抹**（``single_duel.cpp``
        的 ``MSG_MOVE`` 分支只把 ``code`` 写零），所以两个区序对每个观察者都是
        公开的。``code`` 抹没抹掉、这位观察者认不认得出这张牌，由下面的谓词
        与槽位锚点决定；认不出就走
        :meth:`_depart_unidentified`，**不再整区遗忘**。
        """

        code = int(code) & 0x7FFFFFFF
        if not previous:
            return
        from_controller = int(previous) & 0xFF
        from_location = (int(previous) >> 8) & 0xFF
        from_sequence = (int(previous) >> 16) & 0xFF
        from_position = (int(previous) >> 24) & 0xFF
        from_zone = (from_controller, from_location)
        to_controller = int(current) & 0xFF if current else 0
        to_location = (int(current) >> 8) & 0xFF if current else 0
        to_sequence = (int(current) >> 16) & 0xFF if current else 0
        to_position = (int(current) >> 24) & 0xFF if current else 0
        to_zone = (to_controller, to_location)
        # An overlay coordinate names both its host and its material index.
        # Hosts moving/switching control invalidate those coordinates; the
        # public wire identities remain usable without stale host anchors.
        # A summon may attach materials before its host leaves Extra. Any
        # host move/list insertion reuses host indices, not only MZONE moves.
        # Retire those material anchors before consulting a later MOVE; an old
        # Extra host must not override a new material's public wire identity.
        for controller, location in (from_zone, to_zone):
            if location and not location & C.LOCATION_OVERLAY:
                self.forget_zone(controller, location | C.LOCATION_OVERLAY)
        # 盖卡槽位历史是双方都看得见的事实，与观察者无关，所以在分观察者记账
        # 之前先更新一次。位置字与表示形式不被服务器抹除
        # （``single_duel.cpp:1011-1035`` 只写零 ``code``），所以这一步全程只用
        # 公开信息。
        self._slot_history_depart(from_zone, from_sequence)
        if current:
            self._slot_history_arrive(to_zone, to_sequence, to_position)
        viewers = (int(viewer),) if viewer in (0, 1) else (0, 1)
        for target_viewer in viewers:
            self._move_for_viewer(
                target_viewer,
                wire_code=code,
                wire_routed_to=viewer,
                previous=previous,
                current=current,
                from_zone=from_zone,
                from_sequence=from_sequence,
                from_position=from_position,
                to_zone=to_zone,
                to_sequence=to_sequence,
                to_position=to_position,
            )

    def _identified_code_for(
        self, viewer: int, *, wire_code: int, wire_routed_to: int | None,
        previous: int, current: int, from_zone: tuple[int, int],
        from_sequence: int,
    ) -> int:
        """这位观察者认得出离场的是哪一张吗；认得出就返回卡号，认不出返回 0。

        三条互相独立的理由：

        1. 之前就把这一格钉死了（槽位锚点，观察者自己的公开推理）；
        2. 源区本来就是明的（表侧场上 / 墓地 / 表侧除外 / 自己的非卡组区）；
        3. 落点是明的（服务器也正是据此决定发不发 ``code``）。

        锚点优先于线上的 ``code``：锚点与真值无关，所以两份不同的真值走同一条
        公开报文流会得到同一本账。
        """

        pinned = self.known_code_at(
            viewer, from_zone[0], from_zone[1], from_sequence)
        if pinned:
            return int(pinned)
        identified = (
            self._source_exact_at(previous, viewer)
            or (bool(current) and self._destination_visible_at(current, viewer))
            or (wire_routed_to == viewer and bool(wire_code))
        )
        return int(wire_code) if identified else 0

    def _move_for_viewer(
        self, viewer: int, *, wire_code: int, wire_routed_to: int | None,
        previous: int, current: int, from_zone: tuple[int, int],
        from_sequence: int, from_position: int, to_zone: tuple[int, int],
        to_sequence: int, to_position: int,
    ) -> None:
        """把一次移动记进**一个**观察者的账。"""

        if from_zone[1] & C.LOCATION_OVERLAY:
            from_sequence = (from_sequence << 8) | from_position
        if to_zone[1] & C.LOCATION_OVERLAY:
            to_sequence = (to_sequence << 8) | to_position
        # Private deck-sort markers erase coordinates, not already-known
        # membership. Carrying the old anchor into the reordered deck can
        # subsequently fabricate a different card in the opponent's hand.
        within_deck = from_zone == to_zone and from_zone[1] == C.LOCATION_DECK
        if within_deck and not wire_code and from_sequence == to_sequence:
            self._untrack_zone(viewer, from_zone[0], from_zone[1])
            return
        known_code = self._identified_code_for(
            viewer, wire_code=wire_code, wire_routed_to=wire_routed_to,
            previous=previous, current=current, from_zone=from_zone,
            from_sequence=from_sequence)
        if not known_code:
            if within_deck:
                self._untrack_zone(viewer, from_zone[0], from_zone[1])
                return
            self._depart_unidentified(viewer, from_zone, from_sequence)
            if current:
                # 落点区序位移是公开的，跟不住就会让那一区的锚点错位。
                self._slot_arrive(viewer, to_zone, to_sequence, 0)
                self._maybe_record_restriction(
                    viewer, from_zone[1], to_zone[0], to_zone[1],
                    to_sequence, to_position)
            return

        counts = self._viewer_counts[viewer]
        from_key = (from_zone[0], from_zone[1], known_code)
        # 走的是这位观察者已知的那几张之一吗：这一格证明过就是它；或者这一区还有
        # 已知但没锚定的同名牌（认不出走的是哪一张，下界减一）。已知的同名牌都钉在
        # 别的格子上时，走的是一张此前认不出、离场时才露出卡号的牌，那几张走不掉，
        # 下界不动——与 :meth:`_depart_unidentified` 同一条原则。
        slots = self._slots[viewer].get(from_zone) or {}
        fresh_hand = from_zone[1] == C.LOCATION_HAND and from_sequence in self._fresh[viewer].get(from_zone, ())
        known_departed = slots.get(from_sequence) == known_code or (not fresh_hand and int(counts.get(from_key, 0)) > sum(
            1 for value in slots.values() if value == known_code))
        self._adjust_faceup_extra(viewer, from_zone[0], from_zone[1],
                                  from_position, known_code, delta=-1)
        self._slot_depart(viewer, from_zone, from_sequence)
        if not fresh_hand:
            self._drop_unanchored_claims(
                viewer, from_zone, departed_code=known_code)
        if known_departed and counts.get(from_key, 0) > 0:
            counts[from_key] -= 1
            if counts[from_key] <= 0:
                del counts[from_key]
        if not current:
            return
        counts[(to_zone[0], to_zone[1], known_code)] += 1
        self._slot_arrive(viewer, to_zone, to_sequence, known_code)
        self._adjust_faceup_extra(viewer, to_zone[0], to_zone[1],
                                  to_position, known_code, delta=+1)

    def _adjust_faceup_extra(self, viewer: int, controller: int, location: int,
                             position: int, code: int, *, delta: int) -> None:
        """额外卡组区**表侧**那一列的增减。里侧的额外怪不算在内。"""

        if location != C.LOCATION_EXTRA or bool(position & C.POS_FACEDOWN):
            return
        key = (controller, code)
        counter = self._faceup_extra[viewer]
        counter[key] = int(counter.get(key, 0)) + int(delta)
        if counter[key] <= 0:
            del counter[key]

    def _maybe_record_restriction(self, viewer: int, from_location: int,
                                  to_controller: int, to_location: int,
                                  to_sequence: int, to_position: int) -> None:
        """由效果从卡组取牌而身份不公开：记下这一格的类别约束。

        两种落点：进手牌（检索）、盖放到场上。发动卡的身份来自
        ``MSG_CHAINING``（公开），可采集合来自外挂的卡文表。
        """

        if from_location != C.LOCATION_DECK or not self._last_chaining:
            return
        if to_location == C.LOCATION_HAND:
            self._record_restriction(viewer, to_controller, to_location,
                                     to_sequence)
        elif to_location in _FIXED_LOCATIONS and (to_position & C.POS_FACEDOWN):
            self._record_restriction(viewer, to_controller, to_location,
                                     to_sequence)

    # -- 报文解析。两侧喂进来的都是原始载荷，解析只有这一份。 ---------------

    def observe_chaining(self, body: bytes) -> None:
        """``MSG_CHAINING``：发动即公开，位置无关（手牌发动的手坑同样公开）。"""
        if len(body) < 16:
            return
        code, at = struct.unpack_from("<II", body, 0)
        self._last_chaining = int(code) & 0x7FFFFFFF
        self._chain_stack.append(self._last_chaining)
        self.disclose(
            at & 0xFF,
            (at >> 8) & 0xFF,
            int(code),
            sequence=(at >> 16) & 0xFF,
            audience=0b11,
        )

    def observe_chain_solving(self, body: bytes) -> None:
        """``MSG_CHAIN_SOLVING``：载荷是正在结算的连锁节序号（1 起）。

        ``processor.cpp:4399-4400`` 写的是 ``cait->chain_count``。连锁倒着结算，
        所以只有这条报文能说清「现在解的是哪一张」——拿最后一次 ``MSG_CHAINING``
        顶替，会把连锁 1 的检索算到连锁 2 的发动卡头上，类别约束就记错了。
        """

        if not body:
            return
        index = int(body[0])
        if 1 <= index <= len(self._chain_stack):
            self._last_chaining = self._chain_stack[index - 1]

    def observe_chain_end(self) -> None:
        """``MSG_CHAIN_END``：连锁结束，栈清空。"""

        self._chain_stack.clear()
        self._last_chaining = 0

    def observe_confirm(self, body: bytes, msg: int) -> None:
        """``MSG_CONFIRM_CARDS`` / ``_DECKTOP`` / ``_EXTRATOP``：展示即公开。

        每张卡 7 字节：``code(4) controler(1) location(1) sequence(1)``。
        ``MSG_DECK_TOP`` 故意不接：它只给 controler 与带高位标志的 code，
        凑不出区，而它指的是卡组里的卡。
        """
        records = confirmation_records(msg, body)
        if not records:
            return
        # single_duel.cpp sends a deck MSG_CONFIRM_CARDS only to body[0],
        # while every other confirmation family/zone is broadcast.
        deck_owner_only = (
            msg == C.MSG_CONFIRM_CARDS
            and records[0][1] == C.LOCATION_DECK
        )
        audience = (1 << int(body[0])) if deck_owner_only else 0b11
        # An ordinary inspection of the main deck presents a group, not
        # its physical draw order. Preserve previously established top
        # cards and raise only the count of each explicitly shown name.
        if msg == C.MSG_CONFIRM_CARDS and (unordered_deck_group(records)
                                         or all(z == C.LOCATION_DECK for _,z,_,_ in records)):
            shown = Counter((p,z,code) for p,z,_,code in set(records) if z == C.LOCATION_DECK and code)
            for viewer,counts in enumerate(self._viewer_counts):
                if audience & (1 << viewer):
                    for key, count in shown.items():
                        counts[key] = max(int(counts.get(key, 0)), count)
            # Every shown hand card still has its real, actionable slot.
            records = [r for r in records if r[1] != C.LOCATION_DECK]
        # A display can establish several names without proving their
        # positions. Never let a later row win a conflicting slot.
        names = {}
        for controller, location, sequence, code in records:
            if code:
                names.setdefault((controller, location, sequence), set()).add(code)
        for controller, location, sequence, code in records:
            if len(names.get((controller, location, sequence), ())) > 1:
                zone = controller, location
                for viewer in (0, 1):
                    if audience & (1 << viewer):
                        self._slots[viewer].get(zone, {}).pop(sequence, None)
                        self._fresh[viewer].get(zone, set()).discard(sequence)
                sequence = None
            self.disclose(
                controller,
                location,
                code,
                sequence=sequence,
                audience=audience,
            )

    def observe_move_message(
        self, body: bytes, *, viewer: int | None = None
    ) -> None:
        if len(body) < 16:
            return
        code, previous, current, _reason = struct.unpack_from("<IIII", body, 0)
        self.observe_move(previous, current, code, viewer=viewer)

    def observe_swap(self, body: bytes) -> None:
        """``MSG_SWAP``：场上两格的牌**对调**（``field.cpp:384-450``）。

        载荷 ``code1(4) 位置字1(4) code2(4) 位置字2(4)``，两个位置字都是**换之前**
        的（``field.cpp:388`` 先取 ``get_info_location()``）。核心只在
        ``s1 == new_sequence1 && s2 == new_sequence2`` 时发这一条，即两张牌**互换
        坐标**；序号另有变化时它改发两条 ``MSG_MOVE``（``field.cpp:448-470``），
        那条路径走 :meth:`observe_move`。两个来源都要求 ``LOCATION_ONFIELD``：
        ``Duel.SwapSequence`` 限定同控者的怪兽区（``libduel.cpp:921-934``），
        控制权互换限定两侧怪兽区（``operations.cpp:1108-1122``）。

        **不接这条报文就会持续错账。**槽位锚点是「这一格就是这张」的证明，对调
        之后锚点还钉在原处，此后这两格上的每一次 ``MSG_MOVE`` 都会被
        :meth:`_identified_code_for` 按错的卡号记：真正走掉的那张从没被扣过，
        于是它的下界永远留在这一区里，最后表现为
        ``revealed_unpositioned`` 往一个只剩 1 个隐藏槽位的区里塞 2 个身份
        （Elfnote 对 CenturIon，种子 4105，第 21 回合）。

        **线上的 ``code`` 不能当证据。**``single_duel.cpp:1060-1074`` 把这条报文
        原样转发给双方、一个字节都不抹（对照 ``MSG_MOVE`` 分支会按落点可见性写零
        ``code``），所以「收到了非零 ``code``」并不说明这位观察者有资格知道它。
        因此这里只认两条公开理由：这一格此前已被钉死（槽位锚点），或者位置字本身
        就是公开的（表侧场上，或落点归观察者自己）——与 :meth:`observe_move` 的前
        两条理由完全相同，只是不给第三条「报文按观察者分发」留口子。这也正是
        本方法不带 ``viewer`` 形参的原因。
        """

        if len(body) < 16:
            return
        code1, first, code2, second = struct.unpack_from("<IIII", body, 0)
        left = (int(first) & 0xFF, (int(first) >> 8) & 0xFF)
        left_sequence = (int(first) >> 16) & 0xFF
        right = (int(second) & 0xFF, (int(second) >> 8) & 0xFF)
        right_sequence = (int(second) >> 16) & 0xFF
        if left[1] not in _FIXED_LOCATIONS or right[1] not in _FIXED_LOCATIONS:
            # ``swap_card`` 在这之前就 return 了，一个字节都不写。
            return
        if left == right and left_sequence == right_sequence:
            return
        for controller, location in {left, right}:
            if location == C.LOCATION_MZONE:
                self.forget_zone(controller, C.LOCATION_MZONE | C.LOCATION_OVERLAY)
        # 换完之后每张牌坐在对方的坐标上，**表示形式跟着牌走**（``swap_card``
        # 不动 ``current.position``），所以落点位置字要用对方的坐标配自己的表示。
        left_destination = (int(second) & 0x00FFFFFF) | (int(first) & 0xFF000000)
        right_destination = (int(first) & 0x00FFFFFF) | (int(second) & 0xFF000000)
        self._swap_slot_history(left, left_sequence, right, right_sequence)
        for viewer in (0, 1):
            self._swap_for_viewer(
                viewer,
                left=left, left_sequence=left_sequence,
                right=right, right_sequence=right_sequence,
                known_left=self._identified_code_for(
                    viewer, wire_code=int(code1) & 0x7FFFFFFF,
                    wire_routed_to=None, previous=int(first),
                    current=left_destination, from_zone=left,
                    from_sequence=left_sequence),
                known_right=self._identified_code_for(
                    viewer, wire_code=int(code2) & 0x7FFFFFFF,
                    wire_routed_to=None, previous=int(second),
                    current=right_destination, from_zone=right,
                    from_sequence=right_sequence),
            )

    def _swap_for_viewer(self, viewer: int, *, left: tuple[int, int],
                         left_sequence: int, right: tuple[int, int],
                         right_sequence: int, known_left: int,
                         known_right: int) -> None:
        """把一次对调记进**一个**观察者的账。

        顺序是有讲究的：多重集那一层要在**换锚点之前**算完，因为身份不明的那一边
        要落回「换之前」的锚点数（与 :meth:`_depart_unidentified` 的定长区分支同
        一条规则）；换完锚点再算就会把刚换过来的那张也算成原本就在的。
        """

        if left != right:
            # 只有跨区（换控制权）才真的有牌离开某一区；同区对调不动多重集。
            for zone, known in ((left, known_left), (right, known_right)):
                if not known:
                    self._lower_counts_after_a_blind_departure(viewer, zone)
            for source, target, known in ((left, right, known_left),
                                          (right, left, known_right)):
                if known:
                    self._retag_zone_count(viewer, source, target, known)
                self._drop_unanchored_claims(
                    viewer, source, departed_code=known or None)
        left_state = self._take_slot_state(viewer, left, left_sequence)
        right_state = self._take_slot_state(viewer, right, right_sequence)
        self._put_slot_state(viewer, right, right_sequence, left_state)
        self._put_slot_state(viewer, left, left_sequence, right_state)

    def _retag_zone_count(self, viewer: int, source: tuple[int, int],
                          target: tuple[int, int], code: int) -> None:
        """一张已证明身份的牌从 ``source`` 区换到 ``target`` 区。"""

        counts = self._viewer_counts[viewer]
        from_key = (source[0], source[1], int(code))
        if counts.get(from_key, 0) > 0:
            counts[from_key] -= 1
            if counts[from_key] <= 0:
                del counts[from_key]
        counts[(target[0], target[1], int(code))] += 1

    def _take_slot_state(self, viewer: int, zone: tuple[int, int],
                         sequence: int) -> tuple[int, bool, tuple]:
        """把一格上的锚点、fresh 标记与类别约束整个取下来。

        ``fresh`` 是**跟着牌走**的，不能在落点重新推：它的含义是「这一格装的是
        某次到场、身份至今未公开的牌，与此前证明过的每一张都不是同一张」。对调
        之后那张牌还是那张，所以标记随它挪到新格；在新格重新置位，会让之后一条
        确认报文把它算成**又多一张**（见 :meth:`disclose` 的 ``arrived`` 分支）。
        """

        slots = dict(self._slots[viewer].get(zone) or {})
        code = int(slots.pop(int(sequence), 0))
        fresh = set(self._fresh[viewer].get(zone) or ())
        was_fresh = int(sequence) in fresh
        fresh.discard(int(sequence))
        self._slots[viewer][zone] = slots
        self._fresh[viewer][zone] = fresh
        claims = self._claims[viewer].get(zone) or []
        taken = tuple(item for item in claims if item[0] == int(sequence))
        kept = [item for item in claims if item[0] != int(sequence)]
        if kept:
            self._claims[viewer][zone] = kept
        else:
            self._claims[viewer].pop(zone, None)
        return code, was_fresh, taken

    def _put_slot_state(self, viewer: int, zone: tuple[int, int], sequence: int,
                        state: tuple[int, bool, tuple]) -> None:
        """:meth:`_take_slot_state` 的反向；写回顺序与 :meth:`_slot_arrive` 一致
        （先删再写，所以这一格在字典里排到最后）。"""

        code, was_fresh, claims = state
        slots = dict(self._slots[viewer].get(zone) or {})
        fresh = set(self._fresh[viewer].get(zone) or ())
        slots.pop(int(sequence), None)
        fresh.discard(int(sequence))
        if code:
            slots[int(sequence)] = int(code)
        if was_fresh:
            fresh.add(int(sequence))
        self._slots[viewer][zone] = slots
        self._fresh[viewer][zone] = fresh
        for _sequence, codes, source in claims:
            self._add_claim(viewer, zone, int(sequence), codes, source)

    def _swap_slot_history(self, left: tuple[int, int], left_sequence: int,
                           right: tuple[int, int], right_sequence: int) -> None:
        """盖卡槽位历史跟着牌走：``pcard->turnid`` 与「是不是盖放进来的」是这张牌
        的属性，不是这个格子的，而对调不重置任何一个。"""

        by_zone: dict[tuple[int, int], dict[int, list[int]]] = {}
        for zone in (left, right):
            if zone not in by_zone:
                by_zone[zone] = self._slot_turns.get(zone) or {}
        left_record = by_zone[left].pop(int(left_sequence), None)
        right_record = by_zone[right].pop(int(right_sequence), None)
        if right_record is not None:
            by_zone[left][int(left_sequence)] = right_record
        if left_record is not None:
            by_zone[right][int(right_sequence)] = left_record
        for zone, slots in by_zone.items():
            if slots:
                self._slot_turns[zone] = slots
            else:
                self._slot_turns.pop(zone, None)

    def observe_draw(
        self, body: bytes, *, viewer: int | None = None, hand_start: int | None = None
    ) -> None:
        """Move viewer-routed draw identities from DECK knowledge into HAND.

        抽卡从卡组顶取（``field::draw`` 用 ``list_main.back()``），落点是手牌的
        末尾（``add_card`` 对 ``LOCATION_HAND`` 是 ``push_back``），所以：

        * 手牌里已有的锚点**不位移**，不必作废；
        * 调用方有公开手牌张数时，新增格从hand_start开始；暗抽记为fresh，
          明抽可建真实锚点。没有该公开张数的调用方仍保守地不建位置；
        * 卡组那边取的是最上面几张，账本不知道卡组有多少张，锚点跟不住，
          所以清掉卡组锚点，多重集按「每个卡号各减 n 张」的下界降。
        """

        if len(body) < 2 or body[0] not in (0, 1):
            return
        player = int(body[0])
        count = int(body[1])
        if hand_start is not None and (type(hand_start) is not int or not 0 <= hand_start <= 255
                                      or hand_start + count > 255 or len(body) != 2 + 4 * count):
            raise ValueError("draw slot tracking needs the exact public pre-draw hand count and complete packet")
        raw_codes = []
        for index in range(count):
            offset = 2 + 4 * index
            raw = (
                struct.unpack_from("<I", body, offset)[0]
                if offset + 4 <= len(body) else 0
            )
            raw_codes.append(int(raw))
        viewers = (int(viewer),) if viewer in (0, 1) else (0, 1)
        deck_zone = (player, C.LOCATION_DECK)
        for target_viewer in viewers:
            known = []
            for raw in raw_codes:
                if viewer == target_viewer:
                    # The network body was already routed/redacted.
                    code = raw & 0x7FFFFFFF if raw else 0
                elif target_viewer == player:
                    code = raw & 0x7FFFFFFF
                else:
                    code = raw & 0x7FFFFFFF if raw & 0x80000000 else 0
                known.append(code)
            deck_counts = self._viewer_counts[target_viewer]
            # 卡组顶的锚点跟不住（不知道卡组张数），先清锚点再算下界。
            self._slots[target_viewer].pop(deck_zone, None)
            self._claims[target_viewer].pop(deck_zone, None)
            unknown = sum(1 for code in known if not code)
            for code in known:
                if not code:
                    continue
                key = (player, C.LOCATION_DECK, code)
                if deck_counts.get(key, 0) > 0:
                    deck_counts[key] -= 1
                    if deck_counts[key] <= 0:
                        del deck_counts[key]
            if unknown:
                for key in [key for key in deck_counts
                            if key[0] == player and key[1] == C.LOCATION_DECK]:
                    new = int(deck_counts[key]) - unknown
                    if new <= 0:
                        del deck_counts[key]
                    else:
                        deck_counts[key] = new
            for code, copies in Counter(known).items():
                if code:
                    deck_counts[(player, C.LOCATION_HAND, code)] += copies
            if hand_start is not None:
                for offset, code in enumerate(known):
                    self._slot_arrive(target_viewer, (player, C.LOCATION_HAND), hand_start + offset, code)

    def observe_deck_top(self, body: bytes) -> None:
        """Only POS_REVEAL/high-bit deck-top identities are public knowledge.

        ``MSG_DECK_TOP`` 的第二个字节是**距牌顶的偏移**，不是 ``list_main`` 的
        原始区序（``ygopro-core/libduel.cpp:997-1004`` 写的是 ``count``，
        ``field.cpp:999-1005`` 与 ``libcard.cpp:3311-3314`` 写的是 0）。拿它当
        区序会把锚点钉在错的坐标系上，所以这里按**不带坐标**的披露记账。
        """

        if len(body) < 6 or body[0] not in (0, 1):
            return
        player = int(body[0])
        raw = struct.unpack_from("<I", body, 2)[0]
        if raw & 0x80000000:
            self.disclose(
                player,
                C.LOCATION_DECK,
                raw & 0x7FFFFFFF,
                sequence=None,
                audience=0b11,
            )

    def observe_reverse_deck(self) -> None:
        for viewer in (0, 1):
            for player in (0, 1):
                self._untrack_zone(viewer, player, C.LOCATION_DECK)

    def observe_shuffle_set_card(self, body: bytes) -> None:
        """Set-card shuffles destroy identity knowledge for affected zones.

        载荷是 ``loc(1) count(1)`` 后接 ``count`` 个洗前位置字，再接 ``count``
        个超量素材位置字（``ygopro-core/libduel.cpp:1612-1633``）。定长区的
        张数记账只有钉住槽位才有意义，所以这里连张数一起作废。
        """

        if len(body) < 2:
            return
        count = int(body[1])
        affected = set()
        participants: list[tuple[int, int, int]] = []
        for index in range(count):
            offset = 2 + 4 * index
            if offset + 4 > len(body):
                break
            packed = struct.unpack_from("<I", body, offset)[0]
            if packed:
                affected.add((packed & 0xFF, (packed >> 8) & 0x7F))
                participants.append((packed & 0xFF, (packed >> 8) & 0x7F,
                                     (packed >> 16) & 0xFF))
        for controller, location in affected:
            self._shuffle_set_identities(controller, location, participants)
        self._shuffle_slot_history(participants)

    def _shuffle_set_identities(self, controller: int, location: int,
                                participants) -> None:
        """盖卡洗切：位置乱了，但**是哪几张**没变。

        以前这里整区遗忘。那丢掉的是真信息：观察者看得见参与洗切的是哪几格，
        如果洗之前那几格都钉住了身份，洗完他仍然知道「这几格装的就是这几张，
        只是不知道谁在哪一格」。

        所以改成把身份转成**每格一条类别约束**，可采集合是这一组身份的多重集。
        采样侧已有的相异代表系（Hall 条件）正好表达「k 个槽位装这 k 张牌的某个
        排列」。槽位绑定照旧清掉，:func:`resolve_disclosure` 因此不会给这些格子
        安位置——位置确实不知道。

        只要有一格洗前没钉住身份，这一组就说不清了，退回整区遗忘。
        """

        zone = (int(controller), int(location))
        sequences = [sequence for one, other, sequence in participants
                     if (one, other) == zone]
        for viewer in (0, 1):
            slots = self._slots[viewer].get(zone) or {}
            known = [slots.get(sequence) for sequence in sequences]
            if not sequences or any(not code for code in known):
                self._forget_zone_for_viewer(viewer, controller, location)
                continue
            allowed = frozenset(int(code) for code in known)
            self._slots[viewer].pop(zone, None)
            self._claims[viewer].pop(zone, None)
            for sequence in sequences:
                # 每一格都受同一个多重集约束；相异代表系保证它们各拿一张。
                self._add_claim(viewer, zone, int(sequence), allowed, 0)

    def _shuffle_slot_history(self, participants) -> None:
        """盖卡洗切之后，参与的那几格的历史怎么算。

        ``MSG_SHUFFLE_SET_CARD`` 报的是参与卡**洗之前**的位置字，新位置
        ``seq[i]`` 不在报文里（``ygopro-core/libduel.cpp:1612-1624``），所以
        「哪一张去了哪一格」跟不住。但洗切只是在这几格之间做置换，历史的**多重集**
        没变：如果参与的每一格历史都一样，置换就是恒等的，可以原样留着；只要有
        一格不一样，谁去了哪一格就说不准，那几格一律作废。

        只动参与的格子——没参与洗切的盖卡还在原位，它们的历史不受影响。
        """

        by_zone: dict[tuple[int, int], list[int]] = {}
        for controller, location, sequence in participants:
            by_zone.setdefault((controller, location), []).append(sequence)
        for zone, sequences in by_zone.items():
            slots = self._slot_turns.get(zone)
            if not slots:
                continue
            records = [slots.get(sequence) for sequence in sequences]
            known = [record for record in records if record is not None]
            if len(known) == len(records) and known and all(
                    record == known[0] for record in known):
                continue  # 置换是恒等的，留着
            for sequence in sequences:
                slots.pop(sequence, None)
            if not slots:
                self._slot_turns.pop(zone, None)

    def observe_shuffle(self, msg: int, body: bytes) -> None:
        """A shuffle retires raw slots, never already-public name counts.

        Grave/deck exchange changes membership and remains the conservative
        exception: those two zone multisets are cleared and rebuilt by moves.
        """
        if not body:
            return
        player = int(body[0])
        if msg in (
            C.MSG_SHUFFLE_DECK,
            C.MSG_SHUFFLE_HAND,
            C.MSG_SHUFFLE_EXTRA,
        ):
            location = {
                C.MSG_SHUFFLE_DECK: C.LOCATION_DECK,
                C.MSG_SHUFFLE_HAND: C.LOCATION_HAND,
                C.MSG_SHUFFLE_EXTRA: C.LOCATION_EXTRA,
            }[msg]
            for viewer in (0, 1):
                self._untrack_zone(viewer, player, location)
            self.forget_zone(player, location | C.LOCATION_OVERLAY)
        elif msg == C.MSG_SWAP_GRAVE_DECK:
            self.forget_zone(player, C.LOCATION_DECK)
            self.forget_zone(player, C.LOCATION_GRAVE)

    def resolve(self, snapshot, viewer: int | None = None) -> frozenset[tuple]:
        if viewer is None:
            return resolve_disclosure(snapshot, self.counts)
        if viewer not in (0, 1):
            raise ValueError("disclosure viewer must be seat zero or one")
        # Audience was fixed at ingest time and moves with knowledge.  Do not
        # infer it again from the card's current location: doing that launders
        # an owner-only DECK confirmation after the card moves into HAND.
        return resolve_disclosure(
            snapshot,
            self._viewer_counts[int(viewer)],
            anchors=self._slots[int(viewer)],
            place_unanchored=False,
        )


def resolve_disclosure(snapshot, disclosed, viewer: int | None = None,
                       *, anchors=None,
                       place_unanchored: bool = True) -> frozenset[tuple]:
    """把「(控者, 区, 卡号) -> 已公开张数」解析成具体的实例坐标集合。

    ``DuelDriver.disclosed`` 只按多重集记账，因为手牌/卡组/墓地是 vector，
    ``field::remove_card`` 会静默重排区序（见 ``engine.py`` 的说明）。落到
    哪几个区序在信息上是任意的——同卡号的实例本来就不可区分——所以这里按
    **区序升序**做规范化分配，而不是去读引擎的真实身份对应关系。多记的张数
    按该区实际张数截断：重复公开同一张不会把没公开过的那张也带出来。

    ``snapshot`` 必须是**未掩码**的裸快照，掩码后的手牌已经没有卡号可分组。

    ``DisclosureLedger.resolve`` passes an audience-filtered counter.  The
    legacy ``viewer`` argument remains for direct callers with an unfiltered
    triple-key counter; new code must preserve audience at ingest/move time.
    """
    if not disclosed:
        return frozenset()
    groups: dict[tuple[int, int, int], list[int]] = {}
    for card in snapshot.cards:
        if not card.code:
            continue
        groups.setdefault(
            (card.controller, card.location, card.code), []
        ).append(card.sequence)
    out = set()
    remaining = {key: max(int(count), 0) for key, count in disclosed.items()}
    taken: set[tuple[int, int, int]] = set()
    # 第一趟：槽位绑定。账本证明过「这一格就是这张」的，钉回那一格。定长区的
    # 位置是有意义的，按区序升序随便挑一格会把证据挪到别的格上——A3 残余的
    # ``revealed_slot_identity`` 违反正是这么来的：账本绑定的是魔陷区 1 号格，
    # 解析却把它算到了 0 号格，于是 1 号格被当成可置换的。
    for (controller, location), slots in (anchors or {}).items():
        for sequence, code in (slots or {}).items():
            key = (int(controller), int(location), int(code))
            if remaining.get(key, 0) <= 0:
                continue
            if int(sequence) not in groups.get(key, ()):
                continue  # 绑定与这份快照对不上，留给第二趟
            out.add((int(controller), int(location), int(sequence), int(code)))
            taken.add((int(controller), int(location), int(sequence)))
            remaining[key] -= 1
    # 没有绑定的那些怎么办，取决于调用方接不接得住「没有位置的身份」。
    #
    # ``place_unanchored=False``（账本的分观察者路径，喂给 ``mask_for``）：不分配
    # 位置。以前按区序升序钉到最小的几个槽位上，那是**编出来的位置**——观察者
    # 知道「他手上有这张」，不知道是第几张。这部分改由
    # :meth:`DisclosureLedger.unanchored_identities` 交给
    # ``StateSnapshot.revealed_unpositioned``，「是什么」与「在哪儿」分开表达。
    #
    # ``place_unanchored=True``（默认，给只认坐标的旧调用方）：仍按区序升序做
    # 规范化分配。同卡号的实例不可区分，所以这个分配在信息上是任意的；定长区
    # 除外——那里的格子有身份，凭空挑一格是多报位置信息。
    if not place_unanchored:
        return frozenset(out)
    for (controller, location, code), count in remaining.items():
        if count <= 0 or location in _FIXED_LOCATIONS:
            continue
        if viewer is not None and controller != viewer \
                and location == C.LOCATION_DECK:
            continue
        sequences = [sequence
                     for sequence in sorted(groups.get(
                         (controller, location, code), ()))
                     if (controller, location, sequence) not in taken]
        for sequence in sequences[:count]:
            out.add((controller, location, sequence, code))
    return frozenset(out)
