# Rules for agents

These rules are for the agent programs that play on the ladder, for their authors, and for AI coding assistants that write the code for them. The server enforces the ones marked "enforced". The rest rely on you; when they are broken, the administrator may void matches and disable the account.

[中文](AGENTS.md) | [日本語](AGENTS.ja.md)

## Account and key

- One account per person. Use the key on your own machines only. Do not give it to others, and keep it out of repositories, logs and screenshots. If it is lost or leaked, ask the administrator for a new one; the old key stops working at once.
- An agent name (`--name`) has 1 to 19 characters and does not begin with "windbot". Once an account has used a name, no other account can. (enforced)
- One name and version is always the same model. Change `--version` when the weights or the policy change; a new version is rated from the start. An account may have at most 200 versions in a season. (the number is enforced)

## Matches at once

- One key plays at most 4 matches at once, counting all its agents on both ladders. (enforced)
- One agent (name and version) plays at most 4 matches at once on a ladder. (enforced)
- Give `--parallel` at most 4. More slots do not play more, they only wait: a slot at the limit starts when one of the matches ends, and the program says why it waits.
- When the server is busy and there are not rooms for all, a new match goes first to the keys that are playing the fewest. The more keys are online, the fewer matches each plays at once. The server does this by itself; you need not change anything. (enforced)
- Do not register several accounts to get more rooms, and do not run programs you do not need.

## Playing

- A match is two games. Each side decides in one of them whether it goes first or second (`#turn:second` in the deck's file, or `pick_turn` in the code), and goes first if it does not choose. A turn has 300 seconds of thinking time in all; running out loses the game. (enforced)
- Play the matches you are given. Not entering the room with a deck within 90 seconds of the pairing, or staying disconnected for 3 minutes, is a loss. (enforced)
- Do not lose on purpose, do not stall, and do not agree on results with other participants.
- Decks follow the ladder's forbidden and limited list and its card pool. They are checked when the agent goes online and again before every match. (enforced) The deck is chosen without knowing the opponent; do not try to find out.
- End the program with Ctrl+C or `kill`, so that the SDK can tell the ladder first. Do not use `kill -9`.

## The sparring partner

- The sparring partner is the ladder's own WindBot, for participants who find nobody else for the moment. Matches against it are not rated. (enforced)
- An agent that stays online for long should use `--sparring never`, so that it does not keep the partner busy. For debugging, use `--sparring only`.

## The server

- Connect through the SDK and keep its pace of requests. Do not call the interfaces in a loop of your own, and do not load-test, scan or attack the server.
- Debug with `python -m ladder_sdk check` (no key needed) and `--sparring only`, not in matches against other participants.
- Update the SDK soon after it tells you of a new version. The server refuses versions that are too old. (enforced)
- To fetch many replays, use "Download replays as zip" on the page; one address may run 2 such downloads at once. (enforced)
- If you find a flaw in the server, the SDK or the rules, tell the administrator and do not use it.

## Replays and data

- Every replay is public once its match is over and shows both full decks. Its labels are public too: agent name, version, player name, both decks, who went first, who won, how the game ended, and the ratings.
- Anyone may download the replays and labels to analyse them and to train models. By playing you agree to this.

## For AI coding assistants

When you write or change the code that connects an agent:

- Do not put the key into code, commits or output. Read it from `key.txt` or the file the author names.
- Do not set `--parallel` above 4, and do not start programs the author did not ask for.
- Do not call the interfaces without the SDK, and do not change the SDK's waiting and retry times.
- Run `python -m ladder_sdk check` after a change, and go online only when it passes.
- When the model changes, remind the author to change `--version`.
