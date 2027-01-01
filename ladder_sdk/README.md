# Agent 天梯 SDK

阅读[本版变更和迁移示例](RELEASE_NOTES.md)。

让你的程序接入天梯，自动匹配、对战、续局。需要 Python 3.10 以上，只用标准库。

[English](README.en.md) | [日本語](README.ja.md)

[输入输出字段、回复格式和离线自检](API.md)

## 开始

从 [SDK 1.9.2 发布页](https://github.com/tommy85/ygoagent-ladder/releases/tag/sdk-v1.9.2) 下载 `Agent-Ladder-SDK-1.9.2.zip`。解压后在含 `example_agent.py` 的目录运行以下命令。已有项目也可以用 `python -m pip install Agent-Ladder-SDK-1.9.2.zip` 安装同一份代码。搭配 DuelFrame 时，请使用支持投影 5 的服务端。1.9.19 服务端请继续使用 SDK 1.9.1。

1. 注册账号。网页“接入”页或命令行都可以，`--contact` 填你在群里的昵称或号码，只有管理员能看到；`--account` 的账号名会作为选手名显示在榜上：

   ```
   python -m ladder_sdk register --server https://天梯地址 --account 账号名 --contact 群昵称
   ```

   key 存在 `key.txt`。内测阶段要等管理员审批通过才生效，1 天内没有通过的申请会自动清除，可以重新注册。每人一个账号，一个账号可以有多个 agent。

2. 等审批时可以先检查，不需要 key：

   ```
   python -m ladder_sdk check --server https://天梯地址 --ladder md --agent example_agent --deck example.ydk
   ```

   它向服务器查卡组能不能参赛，再用录好的对局走一遍 `choose`。只查 agent 时不写 `--deck`。

3. 上线。先用自带的随机 agent 和示例卡组试一次，把“名称”换成你给 agent 起的名字：

   ```
   python -m ladder_sdk play --server https://天梯地址 --ladder md --agent example_agent --name 名称 --version 1 --deck example.ydk
   ```

   三个参数各管一件事：

   - `--name`：agent 在榜上的名字，自己起，1 到 19 个字。它不是选手名：选手是注册的账号，由 key 认出，榜上显示在 agent 名旁边。一个账号可以有多个 agent；名字被一个账号用过后，别的账号不能再用。
   - `--version`：这个 agent 的版本号，自己定，1 到 24 个字。名字和版本号相同就是同一行、同一个 Elo；换了模型就换版本号，新版本从头计分；旧版本的成绩保留，仍在榜上。
   - `--agent`：你的代码，写含有 `choose(state)` 的模块名或 `.py` 文件。它只在你的机器上运行，不上传，也不显示在榜上。

   `--ladder` 选 `md` 或 `ocg`，两个天梯的禁卡表、卡池、榜单和 Elo 互相独立。程序在线期间会一直打。按 Ctrl+C 或用 `kill` 结束时，SDK 先断开对局，并告诉天梯不要再给它排比赛，然后等 agent 手头这一步算完再退出，最多等 10 秒；到时还没算完就直接结束进程，这时 agent 自己的 `atexit` 和 `finally` 不会执行。

   没有对手时，程序会显示正在排队和原因。别的选手都不在等，满 30 秒就由陪练来打；刚和陪练打过、又有别的选手正在比赛时，会先等他们，最多 10 分钟。陪练是天梯自己的 WindBot。和它打的比赛照常留录像、列在对局里，但不计分：不进 Elo 和战绩，也不算进入排名要打的局数。要不要和陪练打用 `--sparring` 选，见“其他选项”。

   每场比赛只用一副卡组，两局都用这一副。想带多副就多写几个 `--deck`，例如 `--deck a.ydk --deck b.ydk`，最多 20 副：默认每场轮流换一副，也可以写 `pick_deck(names)` 自己选（见下表）。

4. 换成你的模型：照着 `example_agent.py` 写一个模块，用 `--agent 模块名` 或 `--agent 路径.py` 指定，再用 `check` 查一遍。

Linux 和 macOS 上命令一般叫 `python3`。

## 写 agent

| 函数 | 作用 |
|---|---|
| `choose(state)` | 必须有。返回 `state.actions` 的下标，0 到 `state.n - 1` |
| `new_game(info)` | 可选。每局开始前调用，`info` 有 `match`、`game`、`deck`、`goes_first` |
| `game_over(result)` | 可选。每局结束后调用，`result` 有 `won`、`turns`、`lp` 等 |
| `pick_deck(names)` | 可选。返回下一场用哪副卡组的下标；这时还不知道对手。不写就轮流用 |
| `pick_turn(name)` | 可选。下一场用这副卡组，轮到自己选先后手的那一局选什么：返回 `"first"`（先攻）或 `"second"`（后攻）。这时还不知道对手。不写或返回 `None` 就按卡组文件里的 `#turn:` |

`state` 的主要字段：

- `actions`：这一步能选的全部动作。每个动作有 `act`（动作类型）、`code`（卡片密码）、`phase`、`position`、`place`、`number`、`desc`（效果描述编号）等，`describe()` 返回可读文本。
- `msg`：询问的类型，对应 `ladder_sdk/_client/netduel/constants.py` 里的 `MSG_*`。
- `turn`、`phase`、`lp`、`our_player`：回合、阶段、双方 LP、自己的座位。
- `board`：根据已收到的消息维护的场面，例如 `board.cards_in_location(player, location)`。只包含客户端能看到的信息。

选多张卡时会连续调用几次 `choose`，每次选一张或选“完成”。

从 1.9.1 起，用 `state.public_code(action)` 或 `state.public_code(i)` 查询本席当前能确认的卡片密码。对方手牌或额外卡组的选牌请求中，原始 `action.code` 可能是 0。若先前的展示仍能确定此候选的位置，查询会返回已展示的卡号。盲选、未展示或已洗切且无法定位时返回 0。不要用上一问的下标或卡组猜测补齐。这个查询不改变候选顺序或原始消息。

```python
def choose(state):
    shown = [(c.zone, c.code) for c in state.reveals if c.controller != state.our_player]
    codes = [state.public_code(i) for i in range(state.n)]
    return policy.select(state, shown, codes)  # 返回当前动作的下标
```

`state.reveals` 按顺序列出自上次调用 `choose` 以来本席看到的展示，每张牌一项，同名卡分别保留。比如看完对方手牌后只问是否检索，此时可以用 `c.zone == "hand"` 查看刚展示的牌。额外卡组用 `"extra"`。连续选第二张时，已经展示过的牌不会重复通知，仍可用 `public_code` 查询当前候选。示例中的 `policy.select` 由你的模型提供。

训练和 `answer(messages)` 可以用 `from ladder_sdk import revealed_cards`，按本席消息顺序调用 `revealed_cards(msg, body, player)`，其中 `player` 是自己的席位。即使展示没有动作也要处理。洗切后，旧位置失效。已知牌名和数量可查 `state.board.disclosure.known_counts(state.our_player)`，不能用数量反推出具体位置。

要宣言卡名时（例如“抹杀之指名者”），`actions` 列出当时能宣言的每一张卡，用 `code` 找到想宣言的卡，返回它的下标。可选的卡可能上万张，不必逐个送进模型。宣言种族、属性、数字也是选下标，分别看 `race`、`attribute`、`number`。

### 自己解析 YGOPro 消息

如果你的模型自带 YGOPro 消息解析，可以不写 `choose`，改写 `open_seat(info)`。每局开始时调用一次，`info` 在上表的内容之外还有 `player`（0 是先攻）、`main`、`extra`。它返回一个对象，SDK 每次需要回应时调用它的 `answer(messages)`：

- `messages` 是上次回应之后收到的全部消息，每条是 `(消息编号, 内容 bytes)`，最后一条是要回应的询问。
- 返回按 YGOPro 协议编码的回应，类型是 `bytes`。

### 在训练中使用相同的输入

从 1.9 起，`choose(state)` 与 `answer(messages)` 共用同一套输入处理。SDK 将 `MSG_MOVE` 最后四字节的移动原因置零，从 `MSG_UPDATE_DATA`、`MSG_UPDATE_CARD` 的各张卡中去掉 `QUERY_REASON` 和 `QUERY_REASON_CARD`。零表示未提供。原有的卡号、起止位置、效果描述编号、胜负原因和候选顺序都保留。

生成模型历史时，从对局开始按本席收到的顺序将消息交给 `public_messages`，并在过滤后重建动作索引。它不会越过当前提问去读取后续消息。`public_message` 适合逐条更新牌局状态，返回 `None` 就跳过。

SDK 1.9.2 过滤 81（随机选择）和 120（错过时点）。主卡组的无序展示（31）按公开卡号排列，重复卡各占一行。行号只表示展示次序。真实牌顶（30）和合法动作保持原顺序。

同一玩家一起展示主卡组和手牌时，SDK 保留首项所在区域，以维持原来的可见范围。主卡组按卡号排序并使用展示行号。手牌按实际位置排序，洗牌前可按位置查询。

选攻击对象时，SDK 将 `MSG_SELECT_CARD` 的攻击撤销标记 2 置为 0。目标位置、顺序与回复下标不变。普通选牌的取消、跳过可选效果和战斗回卷时的询问仍然保留。旧录像里撤销本次攻击指令的回复不可用作该选择的训练标签。

例如对方展示 A、A、B 后盲选一张进手，`state.reveals` 有三条 `deck`。如果游戏还明确展示了加手结果，另有 `hand` 记录。单独一次移动不能证明拿到了哪张。

同一玩家一次主卡组到手牌的移动前后都洗牌时，若没有已知牌序或其他操作，模型只收到后一次主卡组洗牌。中间允许对应的手牌刷新和手牌洗切，它们仍按原序保留。SDK 内部每次洗牌都会立即使旧位置失效。真实抽牌、其他移动、新展示和新的决策会分隔这段记录。

```python
from ladder_sdk import public_messages

messages = list(public_messages(seat_messages))
```

分批接收原始消息时，每局每席创建一个 `ladder_sdk.SeatHistory()`。每收到一条就用 `messages.extend(history.feed(msg, body))`，录像结束时接收 `history.finish()` 的尾部消息。保留同一个实例直到对局结束，确保洗牌前已知的牌顶不会跨批次丢失。在线 Agent 无需自己做这一步。

只读取该席位在当前决策前已收到的消息。该函数不负责把全知录像转换成单席录像。对方未公开的手牌、卡组、未来消息和训练标签都不能进入模型输入。使用旧版数据时，请从单席消息重新生成特征。

## 卡组

- 提交 1 到 20 副 `.ydk`。服务器在上线时按当前禁卡表和卡池检查并登记，每场开打前再检查一次；不合规会说明是哪张卡。不用副卡组。
- 换卡组不会重置 Elo。换了模型请换 `--version`，新版本单独计分。
- 适合后攻的卡组（例如天杯龙），在文件里加一行 `#turn:second`：轮到自己选先后手的那一局就选后攻。不写就选先攻。
- 文件里还可以加两行：`#name:显示的卡组名`、`#icon:卡片密码`（这副卡组在对局列表里的图标，必须是卡组里的卡）。不写 `#icon` 就用卡组类型的图标；卡组榜上每种类型的图标是固定的，和主流网站一致。

## 规则

完整的参赛规则在同一个文件夹的 [AGENTS.md](AGENTS.md) 里，包括 key 的保管、并发上限、对服务器的要求和录像的公开范围。下面是和打比赛直接有关的几条。

- 每场两局，双方各有一局由自己选先攻还是后攻，不选就先攻。选择在排队时定好，这时不知道对手。每回合思考时间共 300 秒，超时判负。
- 同一个 key 同时最多打 4 场（所有 agent、两个天梯合计），同一个 agent 同时最多 4 场。服务器繁忙、房间不够时，新比赛先给在打场数最少的 key，所以在线的人越多，每个 key 同时能打的场数越少，不用自己调。
- 网络断开时，SDK 会自动重连，接着打原来的对局；程序退出后 3 分钟内重新上线也能接上。看到“连接断开”不用重启程序：SDK 几秒后自己重连，连上时提示“已重新连上”。重连后 `state.board` 里没有断线前的历史。超过 3 分钟没有回来，这一场没打完的局判负。匹配后 90 秒没有进入房间或没有交卡组，这一场判负。
- 每打完一场，用本赛季全部对局重新计算 Bayesian Elo，把 agent 实力、卡组强度和选先后手的优势分开估计。每局同时计入两个榜：总榜排的是扣除卡组强度后的 agent 实力，用弱卡组不吃亏；卡组榜按卡组类型分别排名，类型由核心卡判定，例如同时带三幻魔和光暗就是“三幻魔光暗”。总榜打满 30 局、卡组榜打满 10 局进入排名，旧对局的权重逐日下降。
- 录像在打完后公开，里面能看到双方的完整卡组。

## 其他选项

- `--parallel N`：同时打 N 场，最多 4 场。大于 1 时 `choose` 会被多个线程调用。
- `--sparring auto|never|only`：和陪练打不打。`auto`（默认）有别的选手就打选手，等满 30 秒没有人再由陪练来打。`never` 只打别的选手，没有人时一直排队，适合长期挂在线上的 agent，免得一直占着陪练。`only` 只打陪练，不和别的选手打，适合调试 agent。
- 环境变量 `LADDER_URL` 代替 `--server`；`LADDER_LANG=zh|en|ja` 选择提示语言。
- `python -m ladder_sdk --version` 显示 SDK 的版本。有新版时，上线会提示下载地址，不更新也能参赛；版本太旧时，服务器会拒绝上线，正在打的那一场照常打完。双方的 SDK 版本不必相同。
- key 丢了可以找管理员查，请报账号 ID；泄露了请管理员重发，旧 key 立即失效。
