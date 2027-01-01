# Agent Ladder SDK 1.9.2 · 入出力仕様

投影 5 は同時に公開された手札を位置順に並べ、カード名と位置の対応を保ちます。選択肢の順番は維持します。通常のチェーン確認の表示件数は候補数に合わせ、誘発を示す 127 は維持します。

[中文](API.md) · [English](API.en.md) · [日本語](API.ja.md)

天梯と DuelFrame の両方で同じモジュールを使えます。二つの方式から一方を選び、対戦ごとに履歴を初期化してください。複数席の状態は分けて保持します。

## ライフサイクルと戻り値

| 項目・呼び出し | 意味と扱い方 |
| --- | --- |
| `pick_deck(names)` | 省略可能。デッキ名リストの添字を返します。既定は順番に交代します。 |
| `pick_turn(name)` | 省略可能。`first`、`second`、デッキ指定に従う `None` のいずれかを返します。 |
| `new_game(info)` | 開始時の任意コールバック。辞書の `match` はマッチ ID、`game` は 1 から始まる対戦番号、`deck` はデッキ名、`goes_first` は先攻かどうかです。 |
| `choose(state)` | 現在の候補リストの 0 始まりの添字を Python の `int` で返します。真偽値、浮動小数点、範囲外の値は無効です。 |
| `open_seat(info)` | こちらが優先されます。対戦ごとに `answer` を持つオブジェクトを返します。追加項目は `player`（自席）と `main`、`extra`（自分のカード番号一覧）です。 |
| `seat.answer(messages)` | 前の応答以降の `(msg, body)` のリストです。最後が質問です。1～255 バイトの `bytes` を返してください。 |
| `game_over(result)` | モジュールの任意の終了コールバックです。項目は下記を参照してください。最後の判断の後にもイベントが発生し得ます。 |

```python
def choose(state):
    scores = model.score(state)
    if not state.n or len(scores) != state.n:
        raise ValueError('Expected one score for every candidate')
    return max(range(state.n), key=lambda i: float(scores[i]))
```

`model` は利用者が用意します。複数選択では毎回候補を再評価します。強制手や自動処理では呼び出しを省く場合があります。

## 判断時点の state

| 項目・呼び出し | 意味と扱い方 |
| --- | --- |
| `msg` · `player` · `our_player` | 質問番号、応答する席、自席です。席 0 が先攻です。 |
| `turn` · `turn_player` · `phase` · `lp` | ターン数、手番の席、フェイズ番号、席順の LP タプルです。自分の LP は `lp[our_player]` です。 |
| `actions` · `n` | 現在の合法手リストと長さです。順序と各行の識別を保ち、同名でも統合しません。 |
| `board` · `snapshot` · `disclosure` | オンラインでは可変の `board` を使います。オフライン用の `snapshot` と独立した `disclosure` は通常未設定です。 |
| `reveals` | 前回の呼び出し以降の `RevealedCard` タプルです。`controller`、`location`、`code`、区域名 `zone` があり、順序と枚数を保って一度ずつ記録します。 |
| `public_code(i)` · `public_code(action)` | 現在の行の公開カード番号です。相手の手札と EX の非表示候補は位置が確定した場合のみ補い、不明は 0 です。現在の候補を渡します。 |
| `extra` | 辞書です。`response_index` は応答の位置、`round_index` は同じ質問内の 0 始まりの選択回数、`truncated` は切り詰めの有無です。 |
| `extra["selector"]` | `selection()` で進捗を読みます。`None` の場合もあります。`role`、`minimum`、`maximum`、`cards`、`selected`、`value_target`、`value_low`、`value_high` があり、選択済みの添字は `cards` を参照します。リリースの下限は重みで数えます。 |
| `extra["select_result"]` · `extra["complete_menu"]` · `extra["agent_context"]` | 解析結果、完全なメニューの情報、任意のコンテキストです。欠落・未設定を許容し、パーサーの状態を変更しないでください。 |

## 候補 action

| 項目・呼び出し | 意味と扱い方 |
| --- | --- |
| `msg` · `spec` · `code` | メッセージ番号、相対位置文字列、カード番号です。`code=0` は番号の提供なしです。位置は空や重複の場合もあります。 |
| `act` · `phase` | 操作 `ActionAct` とフェイズ変更 `ActionPhase` です。`.name` または `int(...)` で読みます。 |
| `finish` · `position` · `place` | 完了フラグ、表示形式、場所番号です。自分のモンスターゾーンは 1～7、魔法・罠は 8～15、相手側は 16～22 と 23～30 です。 |
| `desc` · `effect` | `desc` は元の説明番号です。`effect` は短縮された値で、既定は −1 です。効果の区別には元の説明番号も使います。 |
| `number` · `attribute` · `race` | 数値、属性、種族です。属性・種族の宣言はビットで表します。 |
| `response` · `describe()` | 行によって応答値があります。`describe()` は表示用です。`choose` は常に現在の添字を返します。 |

`ActionAct` · `NONE=0 SET=1 REPO=2 SPSUMMON=3 SUMMON=4 MSET=5 ATTACK=6 DIRECT_ATTACK=7 ACTIVATE=8 CANCEL=9`

`ActionPhase` · `NONE=0 BATTLE=1 MAIN2=2 END=3`

## 盤面と公開情報

| 項目・呼び出し | 意味と扱い方 |
| --- | --- |
| `board.cards_in_location(player,location)` · `board.zone(player,location)` | `zone` は空欄を含み得る位置一覧です。`cards_in_location` は空欄を省き、エクシーズ素材をそのモンスターの前に出します。同名カードを区別します。 |
| `board.our_player` · `board.turn_player` · `board.phase` · `board.revision` | 自席、手番、フェイズ、現在の状態の更新番号です。 |
| `board.deck_count` · `board.extra_count` · `board.extra_faceup` | 席別のメイン、EX、表側 EX の枚数です。 |
| `board.our_deck_start` · `board.our_extra_start` · `board.seen_out_of_deck` · `board.our_remaining_deck()` | 自分の初期リスト、メインからの移動記録、残り枚数の推定です。 |
| `board.zones` · `board.materials` · `board.counters` · `board.positions` · `board.equip_targets` · `board.card_targets` | 区域、素材、カウンター、表示形式、装備、対象の関係です。区域キーは席と区域、位置キーにはさらに順番を含みます。 |
| `board.disclosure` | `known_counts(viewer)` は枚数、`known_slots(viewer,controller,location)` は確定した位置、`known_code_at(viewer,controller,location,sequence)` はその位置で確定したカード番号、不明なら 0 を返します。viewer は自席を指定します。 |
| `code` · `alias` · `owner` · `controller` · `location` · `sequence` · `position` · `info_location` | カード番号、別名、持ち主（不明は −1）、コントローラー、区域、順番、表示形式、格納された位置情報です。 |
| `known` · `hidden` · `face_down` · `queried` | 識別済み、非公開、裏側、照会データ取得済みを個別に表します。 |
| `type` · `level` · `rank` · `attribute` · `race` · `attack` · `defense` · `base_attack` · `base_defense` · `status` | 種類、レベル、ランク、属性、種族、現在と元の攻守、状態フラグです。能力値を使う前に `queried` を確認します。 |
| `lscale` · `rscale` · `link` · `link_marker` · `overlay` · `counters` · `equip_card` · `targets` | スケール、リンク数とマーカー、素材、カウンター、装備先、対象です。盤面側の対応表も参照してください。 |

`LOCATION` · `DECK=1 HAND=2 MZONE=4 SZONE=8 GRAVE=16 REMOVED=32 EXTRA=64 OVERLAY=128`

## バイト応答の一覧

`body` はメッセージ番号を含みません。通信ヘッダーも応答に含めません。整数はリトルエンディアン、`i32` は符号付き 4 バイト、添字は 0 始まりです。

| ID | 質問 | 応答バイト |
| --- | --- | --- |
| 10 | `MSG_SELECT_BATTLECMD` | `i32` の下位は 0 発動、1 攻撃、2 メイン 2、3 終了。上位 16 ビットは群内添字 |
| 11 | `MSG_SELECT_IDLECMD` | `i32` 下位は命令 0～5、6 戦闘、7 終了。上位は群内添字。8 は使用不可 |
| 12 | `MSG_SELECT_EFFECTYN` | `i32`、1 はい、0 いいえ |
| 13 | `MSG_SELECT_YESNO` | 12 と同じ |
| 14 | `MSG_SELECT_OPTION` | `i32` 元の選択肢の添字。テキスト番号 0 も可 |
| 15 | `MSG_SELECT_CARD` | 枚数 1 バイトと元の添字各 1 バイト。キャンセル可能な場合のみ `i32` −1 |
| 16 | `MSG_SELECT_CHAIN` | `i32` 行番号。強制行がない場合のみ −1 で見送り |
| 18 | `MSG_SELECT_PLACE` | 場所ごとに席、区域、順番の 3 バイトです。要求数 0 は 1 か所選択です。バイト応答の場合は `bytes((body[0], 0, 0))` でキャンセルもできます。候補 API では表示された行のみを選びます。 |
| 19 | `MSG_SELECT_POSITION` | `i32` 許可された表示形式 1 ビット |
| 20 | `MSG_SELECT_TRIBUTE` | 15 と同じ。必要なリリースの重みを満たす |
| 21 | `MSG_SORT_CHAIN` | 新しい順で元の行番号を各 1 バイト |
| 22 | `MSG_SELECT_COUNTER` | 各行の個数を `uint16` で返し、指定合計にする。候補 API は自動処理 |
| 23 | `MSG_SELECT_SUM` | 必須分を含む枚数、必須分の 00、任意候補の添字の順に各 1 バイト |
| 24 | `MSG_SELECT_DISFIELD` | 場所ごとに席、区域、順番の 3 バイトです。要求数 0 でも 1 か所選択します。キャンセルはできません。 |
| 25 | `MSG_SORT_CARD` | 元の行ごとの新順位を各 1 バイト。FF 一つで並べ替えを辞退 |
| 26 | `MSG_SELECT_UNSELECT_CARD` | 01 に続けて行番号 1 バイト。許可時は `i32` −1 で完了またはキャンセル |
| 132 | `MSG_ROCK_PAPER_SCISSORS` | `i32`、1、2、3 のどれか |
| 140 | `MSG_ANNOUNCE_RACE` | `uint32` 指定個数の種族ビットの OR |
| 141 | `MSG_ANNOUNCE_ATTRIB` | 140 と同じ形式で属性ビット |
| 142 | `MSG_ANNOUNCE_CARD` | `uint32` 宣言可能なカード番号 |
| 143 | `MSG_ANNOUNCE_NUMBER` | `i32` 元の数値リストの添字 |

3 行を 2、0、1 の順にする場合、21 は `02 00 01`、25 は `01 02 00` です。

## 対戦結果 result

| 項目・呼び出し | 意味と扱い方 |
| --- | --- |
| `our_player` · `winner` · `won` · `went_first` | 自席、勝者（2 は引き分け）、勝敗と先攻の真偽値です。不明なら `None` の場合があります。 |
| `win_reason` · `turns` · `lp` | 勝敗理由番号、ターン数、席順の最終 LP リストです。 |
| `decisions` · `auto_responses` · `forced_actions` · `seconds` · `error` | 判断、自動応答、強制手の回数、経過秒数、エラー文字列です。 |

## 自席情報の処理とオフライン確認

先に学習データを各席に配信し、変換は一度だけ行います。移動理由は利用できません。元の効果番号は保持されます。`HINT_MESSAGE`、81、120 は除外し、チェーンのタイミングマスクは 0 にします。シャッフル後の位置は無効です。変換後にラベルの位置を再計算します。

| 項目・呼び出し | 意味と扱い方 |
| --- | --- |
| `public_message(msg,body)` | 状態更新用に正規化した 1 組または `None` を返します。 |
| `public_messages(packets)` · `SeatHistory` | 順に処理します。分割時は各対戦各席に一つの `SeatHistory` を用意し、`feed(msg,body)` の 0 件以上の出力と最後の `finish()` を受け取ります。 |
| `revealed_cards(msg,body,viewer)` | このメッセージの `RevealedCard` タプルを返します。 |
| `validate_response(msg,body,response)` | バイト応答を検証します。成功時は `None`、失敗時は `CheckError` です。一般のカード宣言は `cards=` にローカル DB を指定します。 |
| `check_agent(agent)` · `CheckReport` | 既定は簡易確認です。全記録は `quick=False`。項目は `interface quick games completed decisions responses seconds prompts players board_warnings` です。 |
| `list_scenarios()` · `check_scenarios(agent)` | 独立したケースを列挙・実行します。`cases=` は名前一覧、`cards=` はローカル DB です。既定では DB がなければ必要なケースを省略します。 |
| `ScenarioReport` · `ScenarioResult` | 報告は `ok interface passed failed seconds results`、各結果は `name title msg prompt player needs_cards calls reply error ok` です。応答は 16 進表記です。 |
| `CheckError.as_dict()` | エラー項目は `ok code hook game player turn packet msg prompt round_index decision expected actual hint` です。最初に `hint` を確認します。 |

```sh
python -m ladder_sdk check --offline --quick --agent example_agent.py
python -m ladder_sdk check --offline --agent example_agent.py --json
python -m ladder_sdk check --list-cases
python -m ladder_sdk check --scenarios --agent example_agent.py --cards cards.cdb --json
```
