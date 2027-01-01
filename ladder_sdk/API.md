# Agent Ladder SDK 1.9.2 · 输入与输出

1.9.2 使用投影 5。同一次展示的已知手牌按手牌格排序。卡名仍与原格号配对，绝不排序选牌菜单。连锁中普通的非空候选窗口将界面优先提示数统一到候选数，保留触发标记 127。

[中文](API.md) · [English](API.en.md) · [日本語](API.ja.md)

使用一个模块接入天梯和 DuelFrame。选择候选接口或消息接口。每局开始时清空历史，同时开多席时独立保存各席状态。

## 生命周期与返回值

| 字段或调用 | 含义和使用方法 |
| --- | --- |
| `pick_deck(names)` | 可选。返回卡组名列表下标，默认轮换。 |
| `pick_turn(name)` | 可选。返回 `first`、`second` 或 `None`。最后一种沿用牌表偏好。 |
| `new_game(info)` | 可选的开局回调。字典含 `match` 场号、`game` 从 1 起算的局号、`deck` 卡组名称和 `goes_first` 布尔值。 |
| `choose(state)` | 返回当前列表中从 0 起的 Python `int` 下标。布尔值、浮点数和越界下标无效。 |
| `open_seat(info)` | 消息入口优先。返回有 `answer` 方法的逐局对象。另有 `player` 本席、`main` 和 `extra` 本方卡片密码列表。 |
| `seat.answer(messages)` | 自上次回答后按序收到的 `(msg, body)` 列表。最后一项是问题。返回 1 至 255 字节的 `bytes`。 |
| `game_over(result)` | 可选的模块级结算回调。字段见下表。最后一问之后仍可能有公开事件。 |

```python
def choose(state):
    scores = model.score(state)
    if not state.n or len(scores) != state.n:
        raise ValueError('Expected one score for every candidate')
    return max(range(state.n), key=lambda i: float(scores[i]))
```

`model` 由接入方提供。多选时每次重新打分，单一选项或自动处理的步骤可能不调用模型。

## 决策状态 state

| 字段或调用 | 含义和使用方法 |
| --- | --- |
| `msg` · `player` · `our_player` | 询问编号、被询问的席位和本席。0 先攻，1 后攻。 |
| `turn` · `turn_player` · `phase` · `lp` | 回合数、回合方、阶段编号和按席位排列的 LP 元组。本方 LP 是 `lp[our_player]`。 |
| `actions` · `n` | 当前候选列表及长度。次序和身份均有意义，同名行也要保留。 |
| `board` · `snapshot` · `disclosure` | 在线使用可变的 `board`。`snapshot` 和独立的 `disclosure` 是离线可选输入，在线通常为空。 |
| `reveals` | 自上次实际调用以来按顺序展示的 `RevealedCard` 元组。元素含 `controller`、`location`、`code`，以及 `zone` 区域名。每张只记一次，保留重复张数。 |
| `public_code(i)` · `public_code(action)` | 返回候选公开卡号。对被遮蔽的对方手牌和额外选择，只在本席仍能确定该位置时补卡号，未知为 0。只接收当前决策的动作。 |
| `extra` | 字典。`response_index` 标识回复位置，`round_index` 是同一询问内从 0 起算的选择轮次。`truncated` 指示截断。 |
| `extra["selector"]` | 只读使用 `selection()` 查看进度，可为 `None`。`role`、`minimum`、`maximum`、`cards`、`selected`、`value_target`、`value_low`、`value_high`。已选下标指向 `cards`。解放下限按权重。 |
| `extra["select_result"]` · `extra["complete_menu"]` · `extra["agent_context"]` | 解析结果、原始完整菜单信息、可选上下文。可为空或未提供。不要修改解析器的内部状态。 |

## 候选 action

| 字段或调用 | 含义和使用方法 |
| --- | --- |
| `msg` · `spec` · `code` | 消息编号、相对位置描述和卡片密码。`code=0` 表示该行没有提供卡号。位置可能为空或重复。 |
| `act` · `phase` | `ActionAct` 操作和 `ActionPhase` 阶段切换。枚举用 `.name` 或 `int(...)` 读取。 |
| `finish` · `position` · `place` | 完成标志、表示形式、可选格编号。1–7 本方怪兽区，8–15 本方魔陷区，16–22 与 23–30 对应对方。 |
| `desc` · `effect` | `desc` 为原始描述编号。`effect` 为解析出的简短标记，默认 −1。不要只用该标记区分效果。 |
| `number` · `attribute` · `race` | 数字、属性和种族。宣言属性及种族时按位表示。 |
| `response` · `describe()` | 部分候选附带底层响应值。`describe()` 仅供人读。`choose` 始终返回当前下标。 |

`ActionAct` · `NONE=0 SET=1 REPO=2 SPSUMMON=3 SUMMON=4 MSET=5 ATTACK=6 DIRECT_ATTACK=7 ACTIVATE=8 CANCEL=9`

`ActionPhase` · `NONE=0 BATTLE=1 MAIN2=2 END=3`

## 场面和公开信息

| 字段或调用 | 含义和使用方法 |
| --- | --- |
| `board.cards_in_location(player,location)` · `board.zone(player,location)` | `zone` 返回区域原始槽位，可能含空位。`cards_in_location` 跳过空位，先列出超量素材，再列出所属怪兽。同名卡分别保留。 |
| `board.our_player` · `board.turn_player` · `board.phase` · `board.revision` | 席位、回合方、阶段和本局可见状态修订号。 |
| `board.deck_count` · `board.extra_count` · `board.extra_faceup` | 按席位排列的主卡组、额外卡组和表侧额外张数。 |
| `board.our_deck_start` · `board.our_extra_start` · `board.seen_out_of_deck` · `board.our_remaining_deck()` | 本方初始牌表、已离开主卡组的记录和当前可推得的余量。 |
| `board.zones` · `board.materials` · `board.counters` · `board.positions` · `board.equip_targets` · `board.card_targets` | 区域、超量素材、指示物、表示形式、装备及对象关系。区域按玩家与区域索引，关系按玩家、区域、位置索引。 |
| `board.disclosure` | `known_counts(viewer)` 查多重集，`known_slots(viewer,controller,location)` 查仍可定位的槽，`known_code_at(viewer,controller,location,sequence)` 查单个槽。仅以本席为 viewer。 |
| `code` · `alias` · `owner` · `controller` · `location` · `sequence` · `position` · `info_location` | 卡片密码、别名、原主、控制者、区域、区域内序号、表示形式及打包位置。原主未知为 −1。 |
| `known` · `hidden` · `face_down` · `queried` | 身份已知、被屏蔽、里侧、是否已有查询属性。里侧与身份未知是独立条件。 |
| `type` · `level` · `rank` · `attribute` · `race` · `attack` · `defense` · `base_attack` · `base_defense` · `status` | 卡片类型、等级、阶级、属性、种族、当前与基础攻守、状态位。属性不全时先看 `queried`。 |
| `lscale` · `rscale` · `link` · `link_marker` · `overlay` · `counters` · `equip_card` · `targets` | 左右刻度、连接值与箭头、素材、指示物、装备对象及目标。涉及关系时同时检查场面的索引。 |

`LOCATION` · `DECK=1 HAND=2 MZONE=4 SZONE=8 GRAVE=16 REMOVED=32 EXTRA=64 OVERLAY=128`

## 原始响应速查

`body` 不含消息编号。回复不带网络包头。下表整数均为小端，`i32` 为 4 字节有符号整数。所有下标从 0 开始。

| ID | 询问 | 返回字节 |
| --- | --- | --- |
| 10 | `MSG_SELECT_BATTLECMD` | `i32`，低 16 位依次表示发动、攻击、主二、结束，高位为组内下标 |
| 11 | `MSG_SELECT_IDLECMD` | `i32`，低 16 位为指令 0–5，6 战斗，7 结束。高位为组内下标。不发 8 |
| 12 | `MSG_SELECT_EFFECTYN` | `i32`，1 是，0 否 |
| 13 | `MSG_SELECT_YESNO` | 同 12 |
| 14 | `MSG_SELECT_OPTION` | `i32` 原始选项下标，文字编号可以为 0 |
| 15 | `MSG_SELECT_CARD` | 张数 1 字节，随后每个原始下标 1 字节。仅允许取消时可发 4 字节 `i32` −1 |
| 16 | `MSG_SELECT_CHAIN` | `i32` 行号，没有强制项才可用 −1 跳过 |
| 18 | `MSG_SELECT_PLACE` | 每格 3 字节，依次为玩家、区域、区域内序号。请求数为 0 时选 1 格，原始接口也可用 `bytes((body[0], 0, 0))` 取消。候选接口只选实际列出的行。 |
| 19 | `MSG_SELECT_POSITION` | `i32` 一个合法表示形式位 |
| 20 | `MSG_SELECT_TRIBUTE` | 同 15，按解放权重满足下限 |
| 21 | `MSG_SORT_CHAIN` | 按新顺序输出每行的原下标，每项 1 字节 |
| 22 | `MSG_SELECT_COUNTER` | 每行一个 `uint16` 数量，总数匹配。候选接口自动分配 |
| 23 | `MSG_SELECT_SUM` | 计数含必选项，每个必选项填一个 00，再写可选行号，每项 1 字节 |
| 24 | `MSG_SELECT_DISFIELD` | 每格 3 字节，依次为玩家、区域、区域内序号。请求数为 0 时仍选 1 格，不允许取消。 |
| 25 | `MSG_SORT_CARD` | 按原行顺序写各行的新名次，每项 1 字节。单个 FF 表示放弃排序 |
| 26 | `MSG_SELECT_UNSELECT_CARD` | 01 和行号各 1 字节。可完成或取消时可发 `i32` −1 |
| 132 | `MSG_ROCK_PAPER_SCISSORS` | `i32`，1、2 或 3 |
| 140 | `MSG_ANNOUNCE_RACE` | `uint32`，按位或合并要求数量的种族 |
| 141 | `MSG_ANNOUNCE_ATTRIB` | 同 140，使用属性位 |
| 142 | `MSG_ANNOUNCE_CARD` | `uint32` 允许宣言的卡片密码 |
| 143 | `MSG_ANNOUNCE_NUMBER` | `i32` 原始数字列表下标 |

例如三行按 2、0、1 排列。21 号返回 `02 00 01`，25 号返回 `01 02 00`。

## 结算 result

| 字段或调用 | 含义和使用方法 |
| --- | --- |
| `our_player` · `winner` · `won` · `went_first` | 本席、胜方（2 平局）、本方是否赢和是否先攻。未确定的布尔值可为 `None`。 |
| `win_reason` · `turns` · `lp` | 胜负原因编号、回合数、按席位排序的最终 LP 列表。 |
| `decisions` · `auto_responses` · `forced_actions` · `seconds` · `error` | 决策、自动回答、强制动作的计数，总秒数及错误文本。 |

## 单席处理与离线检查

训练数据先按单席分发。游戏中已由 SDK 处理过的输入不要再次过滤。移动原因不可用，效果编号保留。过滤纯文字提示 `HINT_MESSAGE`、81 和 120，连锁时机掩码置零。洗牌会使旧位置失效。按输出重新计算问题和标签索引。

| 字段或调用 | 含义和使用方法 |
| --- | --- |
| `public_message(msg,body)` | 返回规范化单条消息或 `None`。可用于更新局面。 |
| `public_messages(packets)` · `SeatHistory` | 完整模型流按序使用生成器。分批时每局每席一个 `SeatHistory`，逐条 `feed(msg,body)` 取得零条或多条，最后取 `finish()`。 |
| `revealed_cards(msg,body,viewer)` | 返回该次展示的 `RevealedCard` 元组。 |
| `validate_response(msg,body,response)` | 校验一次字节回复。成功为 `None`，失败抛 `CheckError`。通用卡名宣言加 `cards=` 本地卡库路径。 |
| `check_agent(agent)` · `CheckReport` | 默认快速检查，`quick=False` 检查完整录像。结果含 `interface quick games completed decisions responses seconds prompts players board_warnings`。 |
| `list_scenarios()` · `check_scenarios(agent)` | 列举或运行独立案例，`cases=` 选名称列表，`cards=` 传本地卡库。默认跳过需要额外卡库的场景。 |
| `ScenarioReport` · `ScenarioResult` | 报告含 `ok interface passed failed seconds results`。逐项读取 `name title msg prompt player needs_cards calls reply error ok`，回复为十六进制。 |
| `CheckError.as_dict()` | 错误含 `ok code hook game player turn packet msg prompt round_index decision expected actual hint`，先按 `hint` 定位。 |

```sh
python -m ladder_sdk check --offline --quick --agent example_agent.py
python -m ladder_sdk check --offline --agent example_agent.py --json
python -m ladder_sdk check --list-cases
python -m ladder_sdk check --scenarios --agent example_agent.py --cards cards.cdb --json
```
