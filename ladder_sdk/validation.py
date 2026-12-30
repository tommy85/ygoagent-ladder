"""Validate a single seat's wire reply without a network or a duel engine."""
from __future__ import annotations

import struct

from ._client.netduel import constants as C
from ._client.netduel.actions import (
    BitmaskSelector, MultiSelector, PlaceSelector, SelectContext, UnsupportedMessage,
    parse_codes_from_opcodes, parse_select, place_to_ls,
)
from ._client.netduel.board import SELECT_MESSAGES
from ._client.netduel.cards import CardPool
from .observation import public_message
from .text import say

_NAMES = {n: key for key, n in vars(C).items() if key.startswith("MSG_")}
_CANCEL = b"\xff"*4

# Fixed body size, or (bytes before the first count, row widths, trailer).
# Each variable block starts with a single count byte. A chain's two
# timing words precede its entries, so only its size is handled here.
_LAYOUT = {
    10:(1,(11,8),2), 11:(1,(7,7,7,7,7,11),3), 12:13, 13:5,
    14:(1,(4,),0), 15:(4,(8,),0), 16:(1,(14,),9), 18:6, 19:6,
    20:(4,(8,),0), 21:(1,(7,),0), 22:(5,(9,),0), 23:(8,(11,11),0),
    24:6, 25:(1,(7,),0), 26:(5,(8,8),0), 132:1, 140:6, 141:6,
    142:(1,(4,),0), 143:(1,(4,),0),
}


def _layout(msg, body):
    if body[int(msg == C.MSG_SELECT_SUM)] not in (0,1):
        raise ValueError("seat")
    shape = _LAYOUT[msg]
    counts = []
    if isinstance(shape,int):
        size = shape
    else:
        size,widths,tail = shape
        for width in widths:
            counts.append(body[size])
            size += 1 + width * counts[-1]
        size += tail
    if size != len(body):
        raise ValueError("packet length")
    return counts


def _scalar_replies(msg, body, counts):
    """The legality of a command is independent of its display text.
    A raw client may handle labels that a particular encoder cannot."""
    if msg in (C.MSG_SELECT_BATTLECMD,C.MSG_SELECT_IDLECMD):
        tail = body[-2:] if msg == C.MSG_SELECT_BATTLECMD else body[-3:]
        if any(v not in (0,1) for v in tail):
            raise ValueError("phase flags")
        commands = [i<<16 | group for group,n in enumerate(counts) for i in range(n)]
        return commands + [len(counts)+i for i in (0,1) if tail[i]]
    if msg in (C.MSG_SELECT_YESNO,C.MSG_SELECT_EFFECTYN):
        return [0,1]
    if msg == C.MSG_SELECT_OPTION:
        return list(range(counts[0]))
    if msg == C.MSG_SELECT_CHAIN:
        forced = body[12::14]
        if any(v not in (0,1) for v in forced):
            raise ValueError("chain flags")
        return list(range(counts[0])) + ([] if any(forced) else [-1])
    return None


class CheckError(ValueError):
    """Stable failure code and localised instructions. No deck, key or traceback in as_dict()."""

    def __init__(self, code, hint, *, hook="", expected="", actual="", msg=None):
        self.code, self.hint = code, hint
        self.hook, self.expected, self.actual = hook, expected, actual
        self.game = self.player = self.turn = self.packet = self.round_index = self.decision = None
        self.msg = msg
        super().__init__(hint)

    def as_dict(self):
        return dict(ok=False, code=self.code, hook=self.hook, game=self.game, player=self.player, turn=self.turn,
                    packet=self.packet, msg=self.msg, prompt=_NAMES.get(self.msg), round_index=self.round_index,
                    decision=self.decision, expected=self.expected, actual=self.actual, hint=self.hint)

    def __str__(self):
        values = self.as_dict()
        where = " ".join(f"{k}={values[k]}" for k in
                         ("game","player","turn","packet","msg","round_index","decision") if values[k] is not None)
        before = " ".join(str(t) for t in (f"[{self.code}]",self.hook,where,values["prompt"]) if t)
        parts = [before]
        if self.expected:
            parts.append(say("预期", "Expected", "期待値") + " " + self.expected)
        if self.actual:
            parts.append(say("实际", "Received", "実際の値") + " " + self.actual)
        parts.append(self.hint)
        return "\n".join(parts)


def _pool(cards):
    if cards is None or isinstance(cards, CardPool):
        return cards
    try:
        return CardPool(cards)
    except Exception as error:
        raise CheckError("cards", say("请指定有效的 cards.cdb。内置回放可以省略 --cards。",
                                      "Supply a readable cards.cdb or omit --cards for the built-in replays.",
                                      "有効な cards.cdb を指定してください。付属の記録なら --cards は省略できます。"),
                         hook="cards", actual=type(error).__name__) from error


def _received(value):
    if type(value) in (int, float, bool) or value is None:
        return f"{type(value).__name__} {value}" if type(value) is not int or value.bit_length() < 64 else "int"
    if isinstance(value, bytes):
        return f"bytes[{len(value)}] " + value[:16].hex() + ("…" if len(value)>16 else "")
    return type(value).__name__


def validate_response(msg, body, response, *, cards=None):
    """Check one public YGOPro question and its response. Return None or raise CheckError.

    body excludes the message ID. A general ANNOUNCE_CARD filter needs a
    matching local cards.cdb. The checker never downloads a catalogue.
    """
    if type(msg) is not int or msg not in SELECT_MESSAGES or not isinstance(body,bytes):
        raise CheckError("question",say("请传入最后一个询问的消息编号和去掉编号的 bytes 正文。",
                                        "Pass the final prompt ID and its bytes body without the ID.",
                                        "最後の質問の番号と、その番号を除いた bytes 本文を渡してください。"),
                         hook="validate_response", expected="(msg: int, body: bytes)")
    try:
        counts = _layout(msg,body)
        _,body = public_message(msg,body)
        scalars = _scalar_replies(msg,body,counts)
        pool = _pool(cards) if msg == C.MSG_ANNOUNCE_CARD else None
        if msg == C.MSG_ANNOUNCE_CARD and pool is None:
            program = struct.unpack_from(f"<{body[1]}I",body,2)
            if parse_codes_from_opcodes(list(program)) is None:
                raise CheckError("catalogue",say("通用宣言需要本地卡表，请传入 cards='cards.cdb'。",
                                                 "Supply cards='cards.cdb' for a general declaration filter.",
                                                 "宣言の判定にはローカルの cards='cards.cdb' を指定してください。"),
                                 hook="validate_response",msg=msg)
        ctx = SelectContext(our_player=body[int(msg == C.MSG_SELECT_SUM)], card_pool=pool,
                            max_options=len(pool.cards) if pool is not None else 0,
                            full_phase_menu=True, full_card_sort_menu=True, auto_end_phase_discard=False)
        parsed = parse_select(msg,body,ctx) if scalars is None else None
    except CheckError:
        raise
    except (IndexError, ValueError, TypeError, struct.error, UnsupportedMessage) as error:
        raise CheckError("question",say("请核对消息编号、正文长度和卡表，保留服务器发出的完整单席询问。",
                                        "Check the prompt ID, payload length and catalogue against the original single-seat packet.",
                                        "質問番号、本文の長さ、カードデータを元の自席パケットと照合してください。"),
                         hook="validate_response",msg=msg,actual=type(error).__name__) from error

    def fail(expected, zh, en, ja):
        raise CheckError("response",say(zh,en,ja), hook="answer",msg=msg,expected=expected,actual=_received(response))

    if not isinstance(response,bytes) or not 1 <= len(response) <= 255:
        fail("bytes[1..255]", "answer(messages) 要返回协议编码的非空 bytes。动作下标只用于 choose。",
             "Return nonempty wire bytes from answer(messages). Only choose returns a menu index.",
             "answer(messages) から空でない応答 bytes を返してください。添字を返すのは choose です。")
    if msg == C.MSG_SELECT_COUNTER:
        total,n = struct.unpack_from("<HB",body,3)
        if len(response) == 2*n:
            picks = struct.unpack(f"<{n}H",response)
            if sum(picks)==total and all(k<=struct.unpack_from("<H",body,13+9*i)[0] for i,k in enumerate(picks)):
                return
        fail(f"{n} × uint16 LE, sum={total}", "每行写一个小端 uint16，不能超过该卡现有指示物。",
             "Write one little-endian uint16 per row, within each available counter count.",
             "各行の上限を守り、行ごとにリトルエンディアンの uint16 を書いてください。")
    if msg in (C.MSG_SORT_CARD,C.MSG_SORT_CHAIN):
        n = body[1]
        if msg == C.MSG_SORT_CARD and response == b"\xff":
            return
        if sorted(response)==list(range(n)):
            return
        fail(f"permutation 0..{n-1}", "每个原始下标只用一次。25 号按原行写目标次序，21 号按次序写原行。",
             "Use each index once. For ID 25 write the rank per original row. For ID 21 write the rows in order.",
             "各添字を一度ずつ使います。25 は元の行ごとの順位、21 は順位順に元の行を返します。")
    if msg == C.MSG_SELECT_UNSELECT_CARD:
        count = body[5]+body[6+body[5]*8]
        if response == _CANCEL and (body[1] or body[2]):
            return
        if len(response)==2 and response[0]==1 and response[1] < count:
            return
        fail(f"01 + uint8[0..{count-1}]", "每次只选一行。仅允许完成或取消时可发 ffffffff。",
             "Choose a single row. Send ffffffff only if finish or cancel is allowed.",
             "1 行だけ選びます。完了またはキャンセルが可能な場合のみ ffffffff を返せます。")
    selector = parsed.selector if parsed is not None else None
    if isinstance(selector, MultiSelector):
        if response == _CANCEL and selector.cancelable:
            return
        ms = selector.ms
        mandatory = len(selector.must)
        indices = list(response[1+mandatory:])
        if (response[0] == len(response)-1 and response[0] >= mandatory and not any(response[1:1+mandatory])
                and len(indices)==len(set(indices)) and all(i<len(ms.specs) for i in indices)):
            if msg == C.MSG_SELECT_SUM:
                if ms.sums.complete(indices):
                    return
            elif len(indices)<=ms.max and sum(ms.weights[i] for i in indices)>=ms.min:
                return
        if msg == C.MSG_SELECT_SUM:
            fail(f"count + {mandatory} × 00 + indices, target={selector.value_target}",
                 "计数含必选项。为每张必选牌填一个 00，其他下标不可重复，数值必须满足求和条件。",
                 "Count required rows, put a zero byte per required row, then distinct indices meeting the sum.",
                 "必須枚数を含め、必須分の 00 と合計条件を満たす重複しない添字を返してください。")
        fail(f"count + indices[0..{len(ms.specs)-1}], min={ms.min}, max={ms.max}",
             "用原询问的下标，检查数量、重复、解放权重和取消许可。",
             "Use original row indices. Check count, duplicates, tribute weight and cancellation.",
             "元の添字、枚数、重複、リリースの重み、キャンセルの可否を確認してください。")
    if msg in (C.MSG_SELECT_PLACE,C.MSG_SELECT_DISFIELD):
        count = body[1] or 1
        if msg == C.MSG_SELECT_PLACE and body[1]==0 and response == bytes((body[0],0,0)):
            return
        if len(response)==3*count:
            place = selector if isinstance(selector,PlaceSelector) else PlaceSelector(
                msg,body[0],[a.place for a in selector.options()],1)
            for i in range(count):
                requested = tuple(response[i*3:i*3+3])
                index = next((j for j,a in enumerate(place.options())
                              if place_to_ls(a.place,body[0]) == requested),None)
                if index is None:
                    break
                place.choose(index)
            else:
                return
        fail(f"{count} × (player, location, sequence)", "每个格子用三个字节，核对禁用位、双方视角和共享额外怪兽区。",
             "Use three bytes per zone. Respect disabled zones, seat orientation and shared Extra Monster Zones.",
             "1 ゾーンを 3 バイトで表し、禁止位置、自席、共有の EX モンスターゾーンを確認してください。")
    if isinstance(selector,BitmaskSelector):
        value = int.from_bytes(response,"little")
        if len(response)==4 and value.bit_count()==selector.count and not value & ~sum(selector.bits):
            return
        fail(f"uint32 LE, {selector.count} bits", "按位或合并允许的种族或属性。", "OR together the permitted race or attribute bits.",
             "許可された種族・属性ビットを OR でまとめてください。")
    if scalars is not None:
        legal = [struct.pack("<i",i) for i in scalars]
    elif parsed.auto_response is not None:
        legal = [parsed.auto_response]
    else:
        # Single-row encoders are pure, so this also covers noncontiguous command indices.
        legal = [selector.choose(i) for i in range(len(selector.options()))]
    if response in legal:
        return
    if msg == C.MSG_ANNOUNCE_CARD:
        fail(f"uint32 LE, {len(legal)} names", "返回通过筛选的卡片密码。请检查卡表和异画映射。",
             "Return a permitted card passcode. Check the catalogue and artwork mapping.",
             "条件に合うカード番号を返します。データとイラスト違いの対応を確認してください。")
    preview = " ".join(v.hex() for v in legal[:6]) + (" …" if len(legal)>6 else "")
    fail(preview or "no legal reply", "请按当前询问编码。整数回复用 4 字节小端，主阶段指令低 16 位是类型，高 16 位是组内下标。",
         "Encode this prompt. Integers use four little-endian bytes. The idle command type is low 16 bits, group index high 16 bits.",
         "整数はリトルエンディアン 4 バイトです。メインフェイズのコマンドは下位 16 ビットが種類、上位 16 ビットが群内添字です。")
