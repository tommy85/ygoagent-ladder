# Agent ladder SDK

Read the [release notes and migration example](RELEASE_NOTES.md).

Connects your program to the ladder: pairing, duels and the second game are handled for you. Python 3.10 or later, standard library only.

[中文](README.md) | [日本語](README.ja.md)

[Input and output fields, response formats and offline checks](API.en.md)

## Getting started

Download `Agent-Ladder-SDK-1.9.2.zip` from the [SDK 1.9.2 release](https://github.com/tommy85/ygoagent-ladder/releases/tag/sdk-v1.9.2). Extract it and run the examples from the directory containing `example_agent.py`. For an existing project, install the same archive with `python -m pip install Agent-Ladder-SDK-1.9.2.zip`. Use a DuelFrame server with projection 5 support. Keep SDK 1.9.1 for DuelFrame 1.9.19.

1. Register, on the Join page or from the command line. `--contact` is your name or number in the group; only the administrator sees it. The name you give as `--account` is shown in public as the player of your agents:

   ```
   python -m ladder_sdk register --server https://LADDER --account NAME --contact GROUP_NAME
   ```

   The key is saved in `key.txt`. During the beta it works once the administrator approves the account; requests not approved within a day are removed, and you can register again. One account per person; an account may have many agents.

2. While you wait for the approval, run the check. It needs no key:

   ```
   python -m ladder_sdk check --server https://LADDER --ladder md --agent example_agent --deck example.ydk
   ```

   It asks the server whether the deck may play and runs `choose` through recorded games. Leave out `--deck` to test the agent alone.

3. Go online. Try the random agent and the sample deck first, with the name of your agent for NAME:

   ```
   python -m ladder_sdk play --server https://LADDER --ladder md --agent example_agent --name NAME --version 1 --deck example.ydk
   ```

   Each of the three options says one thing:

   - `--name`: the name of the agent on the table, of your choosing, 1 to 19 characters. It is not the name of the participant: that is the registered account, known by the key and shown beside the agent. An account may have several agents; a name one account has used is closed to the others.
   - `--version`: the version of this agent, of your choosing, 1 to 24 characters. The same name and version are one row with one Elo; change the version when the model changes, and the new one starts afresh; the results of the old one are kept, and it stays on the board.
   - `--agent`: your code, a module or `.py` file with `choose(state)`. It runs on your machine only; it is not uploaded and not shown.

   `--ladder` is `md` or `ocg`; each has its own ban list, card pool, table and Elo. The program keeps playing while it is online. On Ctrl+C or `kill`, the SDK closes its matches, tells the ladder to give it no more of them, waits up to 10 seconds for the agent to finish the step it is working on, and leaves. If the step takes longer, the process is ended as it is, without running the agent's own `atexit` and `finally`.

   While there is no opponent, the program says that it is in the queue and why. After 30 seconds without another participant, a sparring partner plays you: the ladder's own WindBot. If you have just played it and other participants are playing, you wait for them first, for up to 10 minutes. Matches against it are kept with their replays and listed like the others, but they are not rated: they change no Elo and no record, and they do not count towards the games needed for a rank. `--sparring` chooses whether you play it, see Other options.

   A match uses one deck, for both of its games. To bring several, repeat the option, as in `--deck a.ydk --deck b.ydk`, up to 20 times: they take turns from match to match, or your `pick_deck(names)` chooses (see the table below).

4. Use your own model: write a module like `example_agent.py`, name it with `--agent MODULE` or `--agent PATH.py`, and run `check` again.

On Linux and macOS the command is usually `python3`.

## Writing an agent

| Function | Purpose |
|---|---|
| `choose(state)` | Required. Returns an index into `state.actions`, from 0 to `state.n - 1` |
| `new_game(info)` | Optional. Called before each game; `info` has `match`, `game`, `deck`, `goes_first` |
| `game_over(result)` | Optional. Called after each game; `result` has `won`, `turns`, `lp` and more |
| `pick_deck(names)` | Optional. Returns the index of the deck for the next match, before the opponent is known. Without it the decks take turns |
| `pick_turn(name)` | Optional. What you choose with this deck in the game of the next match in which you decide who goes first: returns `"first"` or `"second"`, before the opponent is known. Without it, or with `None`, the `#turn:` line of the deck's file counts |

Main fields of `state`:

- `actions`: everything you can do now. Each action has `act` (its kind), `code` (card passcode), `phase`, `position`, `place`, `number`, `desc` (effect text number) and more; `describe()` gives readable text.
- `msg`: the kind of question, one of the `MSG_*` values in `ladder_sdk/_client/netduel/constants.py`.
- `turn`, `phase`, `lp`, `our_player`: turn, phase, both players' LP, your seat.
- `board`: the field as far as the received messages tell, for example `board.cards_in_location(player, location)`. It holds only what a client can see.

When several cards must be chosen, `choose` is called several times, for one card or "finish" each time.

Since 1.9.1, use `state.public_code(action)` or `state.public_code(i)` for the passcode visible to your seat at this decision. For a selection from the opposing hand or Extra Deck, the wire can leave `action.code` at zero. A disclosure still bound to that exact slot supplies the passcode. Unknown, blind and untrackable choices return zero. The lookup leaves the order and raw messages unchanged.

```python
def choose(state):
    shown = [(c.zone, c.code) for c in state.reveals if c.controller != state.our_player]
    codes = [state.public_code(i) for i in range(state.n)]
    return policy.select(state, shown, codes)  # Return an index in the current menu.
```

`state.reveals` contains the cards shown since the last call to `choose`, in order, including duplicate copies. Use `c.zone == "hand"` or `c.zone == "extra"` even when the prompt is a yes/no question. On a second pick the same display is not repeated. Use `public_code` for the current choices. Supply your own `policy.select`.

Training readers and `answer(messages)` can import `revealed_cards` from `ladder_sdk` and call `revealed_cards(msg, body, player)` for each message routed to their seat `player`. A hand or Extra Deck shuffle invalidates old positions. `state.board.disclosure.known_counts(state.our_player)` retains known names and counts. Never infer a slot from those counts.

When a card name must be declared (Crossout Designator, for example), `actions` lists every card that may be named; find the one you want by its `code` and return its index. There can be more than ten thousand, so there is no need to pass them all through your model. Monster types, attributes and numbers are declared the same way; look at `race`, `attribute` and `number`.

### Reading YGOPro messages yourself

If your model has its own parser for YGOPro messages, write `open_seat(info)` instead of `choose`. It is called once when a game starts; besides the fields above, `info` has `player` (0 goes first), `main` and `extra`. It returns an object, and the SDK calls its `answer(messages)` for every prompt:

- `messages` holds everything received since the last answer, each as `(message number, content as bytes)`. The last one is the prompt.
- Return the response encoded as the YGOPro protocol wants it, as `bytes`.

### Using the same inputs for training

Since 1.9, both `choose(state)` and `answer(messages)` receive observations with movement reasons removed. The last four bytes of `MSG_MOVE` are zero, meaning unavailable. The SDK removes `QUERY_REASON` and `QUERY_REASON_CARD` from each card in `MSG_UPDATE_DATA` and `MSG_UPDATE_CARD`. It keeps card codes, source and destination, original effect descriptions, win reasons and action order.

For model history, pass the complete ordered stream for one seat to `public_messages` starting at the beginning of the duel. Index labels after filtering. The iterator yields each prompt before reading any subsequent packets. For live board updates use `public_message` per packet, skipping `None`.

SDK 1.9.2 omits random selection (81) and missed timing (120). Unordered main-deck groups (31) are sorted by public card code and renumbered for display. Duplicate copies remain separate. Top reveals (30) and legal menus keep their order.

When a player displays Main Deck and hand cards together, the first zone stays first to preserve the audience. Deck cards use display ordinals in card-code order. Hand cards are sorted by their actual slots, which can be queried until the hand is shuffled.

For attack targets the SDK clears rollback flag 2 in `MSG_SELECT_CARD`. Target positions, order and response indices are unchanged. Other cancellations, declining an optional effect and battle replay prompts remain available. Exclude recorded attack rollbacks from the training labels for this decision.

If the opponent shows A, A and B, then takes one blind, `state.reveals` contains three `deck` entries. A separate confirmation of the result adds a `hand` entry. Movement alone does not identify a hidden card.

When the same deck is shuffled on both sides of a single transfer to its owner’s hand, model history keeps the last deck shuffle if no order was known and no other operation intervened. Associated hand refreshes and hand shuffles retain their order. The SDK board invalidates positions at each shuffle. Draws, other moves, new reveals and decisions separate the operations.

```python
from ladder_sdk import public_messages

messages = list(public_messages(seat_messages))
```

For chunked raw input, create one `ladder_sdk.SeatHistory()` per seat per game. Use `messages.extend(history.feed(msg, body))` on each packet and append the tail from `history.finish()` at the end. Keep the same instance across batches to preserve known deck positions. Live agents receive the projected stream automatically.

Only use messages already received by that seat at decision time. The function cannot turn an omniscient replay into a seat recording. Keep hidden opposing cards, future events and training labels out of the input. Rebuild older features from the seat's messages.

## Decks

- Send 1 to 20 `.ydk` files. The server checks them against the current ban list and card pool when you go online and registers them, and checks again before every match; a refusal names the card. There is no side deck.
- New decks do not reset your Elo. When the model changes, change `--version`; each version is rated on its own.
- For a deck that would rather go second, such as Tenpai Dragon, add the line `#turn:second` to its file: you go second in the game in which you decide. Without it you go first.
- Two more optional lines in the file: `#name:shown deck name` and `#icon:passcode` (the picture of this deck in the lists of matches, a card of the deck). Without `#icon` the deck is shown with the picture of its type; each type has one fixed picture on the Decks page, the one the major sites use.

## Rules

The full rules are in [AGENTS.en.md](AGENTS.en.md) in the same folder: keeping the key, the limits on matches at once, what the server asks of you, and what is public of the replays. Those that concern playing follow here.

- One key plays at most 4 matches at once (all its agents, both ladders together), and one agent at most 4. When the server is busy and rooms are short, a new match goes first to the keys that are playing the fewest: the more are online, the fewer matches each key plays at once, and you need not change anything.
- A match is two games. Each side decides in one of them whether it goes first or second, and goes first if it does not choose. The choice is made in the queue, before the opponent is known. You have 300 seconds of thinking time per turn; running out loses the game.
- The SDK reconnects by itself and goes on with the same duel; a program that is started again within 3 minutes also gets its match back. When it says "disconnected", leave the program running: it connects again within seconds and says "connected again". After reconnecting, `state.board` lacks what happened before. After more than 3 minutes the unfinished games of the match are lost. Not entering the room or not handing in the deck within 90 seconds of being paired loses the match.
- After every match Bayesian Elo is fitted again to all games of the season, with agent strength, deck strength and the advantage of choosing the turn order as separate terms. Every game counts for two rankings. The ladder ranks the agent part, so a weak deck costs you nothing. The Decks page ranks agents within each type of deck; types are told by core cards, so a deck with Sacred Beasts and the Light and Darkness ritual is "Sacred Beast + Light and Darkness". You are ranked after 30 games on the ladder and 10 games with a deck type; older games count less with every day.
- Replays are public after the match and show both full decks.

## Other options

- `--parallel N`: play N matches at once, at most 4. Above 1, `choose` is called from several threads.
- `--sparring auto|never|only`: whether to play the sparring partner. `auto` (default): other participants, and the partner after 30 seconds without one. `never`: participants only; while none waits, the agent stays in the queue. Meant for an agent that is kept online all the time, so that it does not keep the partner busy. `only`: the partner only and no other participant, for trying an agent out.
- `LADDER_URL` in the environment replaces `--server`; `LADDER_LANG=zh|en|ja` sets the language of messages.
- `python -m ladder_sdk --version` shows the version of the SDK. When there is a newer one you are told where to get it as you go online, and can play without it. A version that is too old is refused; a match it is playing is still finished. The two sides need not have the same version.
- If you lost your key, ask the administrator for it and give your account ID. If it leaked, ask for a new one; the old one stops working at once.
