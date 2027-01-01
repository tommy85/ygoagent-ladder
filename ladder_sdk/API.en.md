# Agent Ladder SDK 1.9.2 · Inputs and outputs

Projection 5 sorts each fully identified hand reveal by slot while keeping each name and address together. It never sorts a selection menu. Ordinary nonempty chain windows use the candidate count as the display priority count. Trigger marker 127 is preserved.

[中文](API.md) · [English](API.en.md) · [日本語](API.ja.md)

Use one module for Agent Ladder and DuelFrame. Pick one of the two interfaces. Reset history for each game and isolate concurrent seats.

## Lifecycle and return values

| Field or call | Meaning and usage |
| --- | --- |
| `pick_deck(names)` | Optional. Return an index in the deck names. Default rotation is round-robin. |
| `pick_turn(name)` | Optional. Return `first`, `second` or `None` to retain the deck preference. |
| `new_game(info)` | Optional game start hook. The dictionary contains `match` (match ID), `game` (one-based), `deck` (name) and `goes_first` (bool). |
| `choose(state)` | Return a zero-based Python `int` in the current list. Booleans, floats and out-of-bounds values are invalid. |
| `open_seat(info)` | Takes precedence. Return a per-game object with `answer`. Additional fields are `player` (seat), `main` and `extra` (own passcode lists). |
| `seat.answer(messages)` | Ordered `(msg, body)` pairs since the last answer. The final pair is the prompt. Return `bytes` of length 1 to 255. |
| `game_over(result)` | Optional module-level end hook. See result fields below. Events can occur after the last decision. |

```python
def choose(state):
    scores = model.score(state)
    if not state.n or len(scores) != state.n:
        raise ValueError('Expected one score for every candidate')
    return max(range(state.n), key=lambda i: float(scores[i]))
```

Supply your own `model`. Score the current rows again for each pick. Automatic or forced steps can skip a policy call.

## Decision state

| Field or call | Meaning and usage |
| --- | --- |
| `msg` · `player` · `our_player` | Prompt ID, requested seat and your seat. Seat 0 plays first. |
| `turn` · `turn_player` · `phase` · `lp` | Turn count, active seat, phase ID and seat-ordered LP tuple. Your LP is `lp[our_player]`. |
| `actions` · `n` | Current ordered legal list and its length. Keep duplicate names and row identities. |
| `board` · `snapshot` · `disclosure` | Online decisions carry a mutable `board`. The optional offline `snapshot` and separate `disclosure` are normally absent online. |
| `reveals` | Tuple of `RevealedCard` since the last policy call. Read `controller`, `location`, `code` and the `zone` name. Preserve order and multiplicity. Append each event once. |
| `public_code(i)` · `public_code(action)` | Return the visible passcode. For masked opposing hand or Extra Deck choices, use a proven current slot or return 0. Pass only rows of this decision. |
| `extra` | Dictionary. `response_index` identifies the response position, `round_index` is the zero-based pick round within a prompt. `truncated` indicates truncation. |
| `extra["selector"]` | Read `selection()` for progress, possibly `None`. It exposes `role`, `minimum`, `maximum`, `cards`, `selected`, `value_target`, `value_low`, `value_high`. Selected indices address `cards`. Tribute minima use weights. |
| `extra["select_result"]` · `extra["complete_menu"]` · `extra["agent_context"]` | Parsed selection, complete-menu metadata and optional context. Handle absent or null values. Leave the parser state untouched. |

## Candidate action

| Field or call | Meaning and usage |
| --- | --- |
| `msg` · `spec` · `code` | Message ID, relative location string and card passcode. `code=0` means the row provides no code. Locations can be blank or repeated. |
| `act` · `phase` | Operation (`ActionAct`) and phase transition (`ActionPhase`). Read `.name` or `int(...)`. |
| `finish` · `position` · `place` | Finish flag, battle position and place ID. Own monster zones use 1–7, spell/trap zones 8–15. Opposing zones use 16–22 and 23–30. |
| `desc` · `effect` | `desc` is the original description identifier. `effect` is a reduced marker, default −1. Keep the full description to distinguish effects. |
| `number` · `attribute` · `race` | Numeric option, attribute and race. Declaration options use individual bits for attributes and races. |
| `response` · `describe()` | Some rows carry a protocol value. `describe()` is for diagnostics. Always return the current index from `choose`. |

`ActionAct` · `NONE=0 SET=1 REPO=2 SPSUMMON=3 SUMMON=4 MSET=5 ATTACK=6 DIRECT_ATTACK=7 ACTIVATE=8 CANCEL=9`

`ActionPhase` · `NONE=0 BATTLE=1 MAIN2=2 END=3`

## Board and disclosures

| Field or call | Meaning and usage |
| --- | --- |
| `board.cards_in_location(player,location)` · `board.zone(player,location)` | `zone` returns slots and can include gaps. `cards_in_location` skips gaps and lists Xyz materials before their host. Keep separate copies. |
| `board.our_player` · `board.turn_player` · `board.phase` · `board.revision` | Seat, active seat, phase and a revision counter for the current state. |
| `board.deck_count` · `board.extra_count` · `board.extra_faceup` | Per-seat main, Extra Deck and face-up Extra Deck counts. |
| `board.our_deck_start` · `board.our_extra_start` · `board.seen_out_of_deck` · `board.our_remaining_deck()` | Own opening lists, observed departures and estimated remaining counts. |
| `board.zones` · `board.materials` · `board.counters` · `board.positions` · `board.equip_targets` · `board.card_targets` | Zones, materials, counters, positions, equip and target relations. Zone keys use player and location. Slot keys add sequence. |
| `board.disclosure` | Use `known_counts(viewer)` for multiplicities, `known_slots(viewer,controller,location)` for proven bindings and `known_code_at(viewer,controller,location,sequence)` for a slot. Use your own seat as viewer. |
| `code` · `alias` · `owner` · `controller` · `location` · `sequence` · `position` · `info_location` | Passcode, alias, owner (−1 if unknown), controller, location, sequence, position and packed address. |
| `known` · `hidden` · `face_down` · `queried` | Known identity, redaction, face-down status and availability of query stats are separate signals. |
| `type` · `level` · `rank` · `attribute` · `race` · `attack` · `defense` · `base_attack` · `base_defense` · `status` | Type, level, rank, attribute, race, current and base ATK/DEF and status flags. Check `queried` before relying on stats. |
| `lscale` · `rscale` · `link` · `link_marker` · `overlay` · `counters` · `equip_card` · `targets` | Scales, link rating and markers, materials, counters, equipped card and targets. Consult board-level relations too. |

`LOCATION` · `DECK=1 HAND=2 MZONE=4 SZONE=8 GRAVE=16 REMOVED=32 EXTRA=64 OVERLAY=128`

## Raw response reference

The body excludes the ID. Omit transport headers. Integers below are little-endian. An `i32` is a signed four-byte integer. Indices start at zero.

| ID | Prompt | Response bytes |
| --- | --- | --- |
| 10 | `MSG_SELECT_BATTLECMD` | `i32` with group 0 activate, 1 attack, 2 Main 2, 3 end. Group index in the high 16 bits |
| 11 | `MSG_SELECT_IDLECMD` | `i32` with command 0–5, 6 battle or 7 end. Group index in high 16 bits. Omit 8 |
| 12 | `MSG_SELECT_EFFECTYN` | `i32`, 1 yes, 0 no |
| 13 | `MSG_SELECT_YESNO` | As 12 |
| 14 | `MSG_SELECT_OPTION` | `i32` option index, including options with zero text ID |
| 15 | `MSG_SELECT_CARD` | One byte for count, then one byte per original index. `i32` −1 only if cancellable |
| 16 | `MSG_SELECT_CHAIN` | `i32` row index, −1 passes only without a forced row |
| 18 | `MSG_SELECT_PLACE` | Three bytes per place, player, location, sequence. With count 0 choose one place. The raw API also accepts `bytes((body[0], 0, 0))` to cancel. On the menu API use only listed rows. |
| 19 | `MSG_SELECT_POSITION` | `i32` one allowed position bit |
| 20 | `MSG_SELECT_TRIBUTE` | As 15, meeting the weighted tribute minimum |
| 21 | `MSG_SORT_CHAIN` | Original row indices in desired order, one byte each |
| 22 | `MSG_SELECT_COUNTER` | One `uint16` count per row with the requested total. Automatic on the menu API |
| 23 | `MSG_SELECT_SUM` | Count includes mandatory rows. Write one 00 per mandatory row, then optional indices. One byte per field |
| 24 | `MSG_SELECT_DISFIELD` | Three bytes per place, player, location, sequence. A zero count still requires one place. Cancellation is unavailable. |
| 25 | `MSG_SORT_CARD` | Destination rank for each original row, one byte each. A single FF declines sorting |
| 26 | `MSG_SELECT_UNSELECT_CARD` | 01 then a one-byte index. `i32` −1 for allowed finish or cancel |
| 132 | `MSG_ROCK_PAPER_SCISSORS` | `i32`, one of 1, 2, 3 |
| 140 | `MSG_ANNOUNCE_RACE` | `uint32` OR of the required number of race bits |
| 141 | `MSG_ANNOUNCE_ATTRIB` | As 140, with attribute bits |
| 142 | `MSG_ANNOUNCE_CARD` | `uint32` permitted card passcode |
| 143 | `MSG_ANNOUNCE_NUMBER` | `i32` original number-list index |

For three rows in order 2, 0, 1, prompt 21 takes `02 00 01` and prompt 25 takes `01 02 00`.

## Game result

| Field or call | Meaning and usage |
| --- | --- |
| `our_player` · `winner` · `won` · `went_first` | Your seat, winner (2 for draw), whether you won and whether you played first. Unset flags may be `None`. |
| `win_reason` · `turns` · `lp` | Outcome reason ID, turn count and final LP list in seat order. |
| `decisions` · `auto_responses` · `forced_actions` · `seconds` · `error` | Decision, automatic-response and forced-action counts, elapsed seconds and error text. |

## Single-seat processing and offline checks

Route training data to a single seat first. Apply the projection once. Move reasons are unavailable, original effect identifiers remain. Text-only `HINT_MESSAGE`, 81 and 120 are omitted and chain timing masks are cleared. Shuffles invalidate old positions. Reindex labels after projection.

| Field or call | Meaning and usage |
| --- | --- |
| `public_message(msg,body)` | One normalized pair or `None` for updating state. |
| `public_messages(packets)` · `SeatHistory` | Iterate in order. For batches keep one `SeatHistory` per seat per game. Consume zero or more pairs from `feed(msg,body)` and drain `finish()` at the end. |
| `revealed_cards(msg,body,viewer)` | Return the tuple of `RevealedCard` items in this message. |
| `validate_response(msg,body,response)` | Validate one binary response. Returns `None` or raises `CheckError`. Supply a local database with `cards=` for general declarations. |
| `check_agent(agent)` · `CheckReport` | Quick by default. Use `quick=False` for complete recordings. Fields are `interface quick games completed decisions responses seconds prompts players board_warnings`. |
| `list_scenarios()` · `check_scenarios(agent)` | List or run independent cases. Pass names in `cases=` and a local database in `cards=`. Without a database the default selection omits cases that require one. |
| `ScenarioReport` · `ScenarioResult` | Report fields are `ok interface passed failed seconds results`. Each entry has `name title msg prompt player needs_cards calls reply error ok`. Replies use hexadecimal. |
| `CheckError.as_dict()` | Error fields are `ok code hook game player turn packet msg prompt round_index decision expected actual hint`. Start with `hint`. |

```sh
python -m ladder_sdk check --offline --quick --agent example_agent.py
python -m ladder_sdk check --offline --agent example_agent.py --json
python -m ladder_sdk check --list-cases
python -m ladder_sdk check --scenarios --agent example_agent.py --cards cards.cdb --json
```
