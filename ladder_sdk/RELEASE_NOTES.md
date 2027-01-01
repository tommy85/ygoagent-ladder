# Agent Ladder SDK 1.9.2

## 1.8 · 先后手与多选 / Turn choice and selection / 先攻・後攻と複数選択

- 每场两局，双方各有一局能选择先后手。默认先攻。可在 YDK 中写 `#turn:second`，或由可选的 `pick_turn(name)` 返回 `"first"`、`"second"`。返回 `None` 时沿用卡组设置。多选按原候选下标读取卡号，避免相同位置描述互相覆盖。求和选卡使用可达性判断，减少大列表的计算量。
- Each side chooses the starting player once per two-game match. The default is to go first. Use `#turn:second` in the deck or override it with `pick_turn(name)`. Return `None` to keep the deck setting. Multi-pick actions now use the original candidate index, and sum selections avoid enumerating all combinations.
- 各プレイヤーは 2 戦のうち 1 戦で先攻・後攻を選べます。既定は先攻です。後攻を希望する場合は `#turn:second` を指定できます。`pick_turn(name)` で上書きでき、`None` ならデッキの指定を使います。複数選択のカード番号を元の候補番号から取得し、合計値の選択も高速化しました。

[1.8 源码 / Source / ソース](https://github.com/tommy85/ygoagent-ladder/tree/6ed4d915e5c810ba3e3829b5a0f73974a66ebf20/ladder_sdk)

## 1.9 · 训练与推理消息 / Training and inference / 学習と推論

- `choose(state)` 和 `open_seat(info).answer(messages)` 使用相同的消息处理。离线训练先按玩家视角分发，再调用 `public_message(msg, body)`。移动消息 `MSG_MOVE` 的原因字段置零，卡片更新移除 `QUERY_REASON` 和 `QUERY_REASON_CARD`。卡号、原始效果编号、胜负原因和候选顺序保留。依赖移动原因的模型需要同步修改两端编码。天梯与 DuelFrame 使用同一个可用 pip 安装的 SDK 发布包。
- Both agent interfaces normalize messages in the same way. Apply `public_message(msg, body)` to single-seat training data. The move reason is zeroed and both reason query fields are removed. Card and effect IDs, outcome reasons and action order remain available. Update both encoders if they used movement reasons. The SDK archive is pip-installable and shared with DuelFrame.
- 両方の Agent API が同じメッセージ処理を使います。学習時にも各プレイヤーに配信済みの入力に `public_message(msg, body)` を適用してください。移動理由を 0 にし、更新から理由と原因カードを除外します。カード番号、効果番号、勝敗理由、候補順は維持します。移動理由を使っていた場合は両方のエンコーダーを更新してください。DuelFrame と共通の配布ファイルを pip でインストールできます。

[1.9 发布页 / Release / リリース](https://github.com/tommy85/ygoagent-ladder/releases/tag/sdk-v1.9)

## 1.9.1 · 展示与候选识别 / Reveals and candidates / 公開情報と選択肢

ZIP 内含三语接口手册 · API guides in the ZIP · ZIP 同梱の仕様書　`API.md` / `API.en.md` / `API.ja.md`

- 新增离线快速检查、逐个场景检查和 JSON 错误提示。终端用 `check --list-cases` 查看全部场景，`check --scenarios` 逐个调用真实模型入口。通用卡名宣言需要本机 `--cards cards.cdb`。模型历史过滤纯文字 `HINT_MESSAGE`，其他提示按原语义保留。`MSG_SELECT_CHAIN` 的两个时机掩码置零，保留效果、候选和强制标志。
- Added quick replays, individual offline scenarios and JSON error reports. Use `check --list-cases` and `check --scenarios` to exercise the real policy. Add `--cards cards.cdb` for a general declaration. Text-only `HINT_MESSAGE` events are omitted. Other hints keep their meaning. Both timing masks in `MSG_SELECT_CHAIN` are cleared. Effects, rows and mandatory flags remain.
- 簡易リプレイ、独立したオフラインケース、JSON エラー報告を追加しました。`check --list-cases` で確認し、`check --scenarios` で実際のモデルを検証できます。一般の宣言には `--cards cards.cdb` を指定します。テキストのみの `HINT_MESSAGE` は除外し、その他のヒントは保持します。`MSG_SELECT_CHAIN` のタイミングマスクは両方 0 になり、効果、行、強制フラグは保持されます。

### 中文

相对 1.9，Agent 可以在选牌前读取刚展示的手牌和额外卡组。已有的 `choose(state)` 和 `answer(messages)` 签名、动作顺序和回复格式保持不变。

- `state.reveals` 自动包含上次调用 `choose` 以来向本席展示的牌，保留重复卡。只读展示也会记录。请在编码时将新展示写入历史一次，无需额外请求。
- `state.public_code(i)` 或 `state.public_code(action)` 查询当前候选卡号。连续选牌时请用本次的候选，无法确认时返回 0。洗切后不能用旧位置认牌。查看主卡组只提供已展示的卡名和数量，另行确认的牌顶信息会保留。
- 消息接口和离线录像可用 `revealed_cards(msg, body, viewer)` 读取展示。输入必须是已分发给单个玩家的消息。
- 过滤随机选择通知 `MSG_RANDOM_SELECTED`（81）。展示、洗牌和实际移动仍可见。原始回放不变。使用事件历史的模型应重新生成训练输入及动作索引。
- 主阶段的 `MSG_SELECT_IDLECMD`（11）将手动洗手牌标志置为 0。保留手牌洗切结果（33）、效果编号、阶段选项和原有下标。使用原始接口时请勿回复命令 8，处理旧录像时跳过该动作的训练标签。
- 选攻击对象时，SDK 将 `MSG_SELECT_CARD` 的攻击撤销标记 2 置为 0。目标位置、顺序与回复下标不变。普通选牌的取消、跳过可选效果和战斗回卷时的询问仍然保留。旧录像里撤销本次攻击指令的回复不可用作该选择的训练标签。
- 同一玩家一起展示主卡组和手牌时，SDK 保留首项所在区域，以维持原来的可见范围。主卡组按卡号排序并使用展示行号。手牌按实际位置排序，洗牌前可按位置查询。
- 公开信息账本标记升为 `mirrorforce_disclosure_ledger/v6`。沿用原始的单席记录，重新生成用旧账本导出的特征。
- 从己方主卡组里侧放到对方场上的牌，在该位置公开前保持未知。后续选牌不能替代展示，也不能用于推断选牌前已离开卡组的牌。
- 训练和推理请用 `public_messages` 处理单席完整历史。主卡组的无序展示按公开卡号排列，同一次加手前后的重复洗牌只在无已知顺序和无其他操作时合并。单次洗牌及已知牌顶仍按实际顺序处理。
- 训练和推理都过滤错过时点通知 `MSG_MISSED_EFFECT`（120）。`public_message` 可能返回 `None`，请跳过该条或使用 `public_messages`，并在过滤后重新计算动作标签的位置。连锁无效、效果无效和效果编号仍然保留。

从 1.8 升级还需注意，1.9 起不再提供原始移动原因。依赖该字段的模型应同步更新训练与推理的编码。

### English

Compared with 1.9, agents can read card reveals before a decision. Agent signatures, action order and response formats stay the same.

- Read `state.reveals` once per call to `choose` for newly displayed cards, including duplicates and read-only displays. Record them in the model history. No extra request is needed.
- Use `state.public_code(i)` or `state.public_code(action)` for current candidates, including later picks. Unknown identities return 0. A shuffle can invalidate old slots. Main Deck inspections preserve separately confirmed top cards and do not establish draw order.
- For raw messages and offline data use `revealed_cards(msg, body, viewer)` on a stream already routed to one seat.
- The SDK omits `MSG_RANDOM_SELECTED` (81) and keeps reveals, shuffles and actual moves. Raw replays stay intact. Rebuild training inputs and action indices for models that use message history.
- The SDK clears the manual hand shuffle flag in `MSG_SELECT_IDLECMD` (11). Actual hand shuffles (33), effect descriptions, phase choices and indices are preserved. The raw interface rejects command 8. Skip that action when labeling old replays.
- For attack targets the SDK clears rollback flag 2 in `MSG_SELECT_CARD`. Target positions, order and response indices are unchanged. Other cancellations, declining an optional effect and battle replay prompts remain available. Exclude recorded attack rollbacks from the training labels for this decision.
- When a player displays Main Deck and hand cards together, the first zone stays first to preserve the audience. Deck cards use display ordinals in card-code order. Hand cards are sorted by their actual slots, which can be queried until the hand is shuffled.
- The disclosure ledger now uses `mirrorforce_disclosure_ledger/v6`. Regenerate features derived from earlier ledgers from the original single-seat packets.
- Cards moved face down from your Deck to the opposing field stay unknown until identified at their destination. A later selection cannot identify an earlier departure.
- Pass the complete seat stream through `public_messages`. Unordered main-deck inspections use card-code order. Duplicate deck shuffles around an isolated move to hand coalesce only when no order is known. Single shuffles and known top positions keep their timing.
- Training and inference omit missed timing notices (120). Skip `None` from `public_message` or use `public_messages`. Index labels after filtering. Negations and effect IDs remain available. When upgrading from 1.8, also remove movement reasons from both encoders as required since 1.9.

### 日本語

1.9 からの変更点です。関数の引数、行動の順序、応答形式は従来どおりです。

- `state.reveals` には前回の `choose` 以降に自分が確認したカードが入ります。閲覧だけの表示や重複も含めて履歴に一度記録してください。追加の通信は不要です。
- `state.public_code(i)` または `state.public_code(action)` で現在の候補を確認できます。判別できない場合は 0 です。シャッフル後に以前の位置を使わないでください。デッキの一覧表示からドロー順は推定しません。
- 単一のプレイヤーに配信済みのメッセージには `revealed_cards(msg, body, viewer)` を使えます。
- ランダム選択の通知 `MSG_RANDOM_SELECTED`（81）を除外します。公開、シャッフル、実際の移動は残ります。元のリプレイは変更しません。履歴を使用するモデルでは学習用入力と行動インデックスを再生成してください。
- `MSG_SELECT_IDLECMD`（11）では手動で手札をシャッフルするフラグを 0 にします。実際のシャッフル結果（33）、効果番号、フェイズ選択と各インデックスは保持されます。生メッセージの応答でコマンド 8 は使用できません。旧リプレイから学習ラベルを作る際もこの操作を除外してください。
- 攻撃対象の選択では `MSG_SELECT_CARD` の攻撃宣言を取り消すフラグ 2 を 0 にします。対象の位置、順序、応答のインデックスは変わりません。通常の選択のキャンセル、任意効果の見送り、バトルステップの巻き戻しの確認は残ります。過去の攻撃宣言の取り消しはこの選択の学習ラベルから除外してください。
- 同じプレイヤーがメインデッキと手札をまとめて公開した場合、公開範囲を維持するため先頭の領域は変えません。デッキのカードにはカード番号順に表示番号を振ります。手札は実際の位置順に並べ、手札をシャッフルするまで位置を参照できます。
- 公開情報の記録形式を `mirrorforce_disclosure_ledger/v6` に更新しました。旧形式で生成した特徴量は、各席の元のメッセージから再生成してください。
- 自分のデッキから相手フィールドに裏側で移ったカードは、移動先で判明するまで不明として扱います。後の選択から、それ以前にデッキを離れたカードを推定しません。
- 各席の履歴は `public_messages` に通してください。メインデッキの順不同の公開をカード番号順に整理します。既知の順序がなく、手札へ 1 枚移動する前後のデッキシャッフルのみを統合します。単独のシャッフルや既知のデッキの上の情報はそのままです。
- 学習時と推論時にタイミングを逃した通知（120）を除外します。`public_message` の `None` を読み飛ばすか、`public_messages` を使い、処理後に行動ラベルの位置を計算してください。無効化と効果番号は保持されます。1.8 から移行する際は、1.9 で非公開になった移動理由も両方の入力から外してください。

## Example / 示例 / 使用例

```python
def choose(state):
    shown = [(c.zone, c.code) for c in state.reveals if c.controller != state.our_player]
    candidates = [state.public_code(i) for i in range(state.n)]
    return policy.select(state, shown, candidates)  # Your model returns a legal index.
```

## 1.9.2 · 同批手牌展示 / Simultaneous hand reveals / 同時に公開した手札

- 同一条 31 号消息中，同一位玩家公开的多张手牌按实际手牌格排列。卡号、格号、重复卡、可见方和后续洗切都保留。未知卡、混合玩家、重复格号及分开的展示不会合并。普通非空连锁窗口的提示计数在可确定时与候选数一致。触发窗口的 127 标志、强制发动、候选顺序与响应字节保持原样。
- 训练和在线推理请同时切换至投影 5。原始消息模型应重新生成特征，避免用历史展示顺序绑定手牌。旧录制按记录中的版本调用 `SeatHistory.for_trace(4)` 或 `SeatHistory.for_trace(3)`。继续使用 `choose(state)` 和 `open_seat(info).answer(messages)`，无需修改返回格式。
- Projection 5 orders one fully identified hand reveal by its actual hand slots. It keeps every copy, address, recipient and shuffle. Unknown cards, conflicting slots and separate displays keep their boundaries. Ordinary nonempty chain prompts use the candidate count as the display hint where unambiguous. Trigger marker 127, mandatory flags and every response index stay intact. Regenerate raw-message features for training and inference together. For older traces, pass the recorded projection to `SeatHistory.for_trace`. The callback interfaces are unchanged.
- 投影 5 では同時に公開された同一プレイヤーの手札を手札の位置順に並べます。同名カード、公開先、シャッフルは保持します。通常のチェーン確認では表示用の件数を候補数に合わせます。誘発の 127、強制フラグ、応答番号は維持します。学習と推論の入力を同時に更新し、旧記録には `SeatHistory.for_trace` で当時の投影番号を指定してください。
