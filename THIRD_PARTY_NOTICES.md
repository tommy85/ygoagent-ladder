# Third-party notices

The code in this repository is MIT licensed (see `LICENSE`), except as listed below.

| Path | Origin | License |
|---|---|---|
| `ladder_sdk/_client/` | [MirrorForce](https://github.com/tommy85/MirrorForce), maintained here | MIT, Copyright (c) 2026 MirrorForce contributors |
| `patches/gateway-seat-decks.patch`, `patches/gateway-hold-seats.patch` | changes [ygo-model-duel-server](https://github.com/zwdmw/ygo-model-duel-server) | MIT, Copyright (c) 2026 zwdmw |
| `patches/engine-replay-per-game.patch` | changes the compiled [Evolution server](https://github.com/diangogav/EDOpro-server-ts) | ISC, as its package declares |
| `patches/windbot-mcs.patch`, `example.ydk` | change and come from [WindBot](https://github.com/IceYGO/windbot) | MIT, Copyright (c) 2015-2017 IceYGO |
| `web/static/saira-*.woff2` | the Saira font | SIL Open Font License 1.1 (`web/static/OFL.txt`) |

`environments/` and `kinds/series.json` hold card numbers, card limits and series names; each environment file lists
its sources. They are game data, not covered by the MIT license.

Not part of this repository: the rules engine, the card database, the Lua card scripts and card pictures.
The deployment downloads them; their own licenses apply. Replays are played by [Neos](https://github.com/DarkNeos/neos-ts)
(GPL-3.0), which the page shows in a frame from its own site. Yu-Gi-Oh! is a trademark of its owners. This project is
not affiliated with or endorsed by them.
