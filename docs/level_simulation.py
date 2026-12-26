"""What holds the level of the ratings? Simulated ladder, 2026-12-26: six agents of fixed strength, 28 days, new versions come and go.

Games only tell differences, so one number has to be held. Compares three ways, fitting with ladder_server.rating after every
20 games: the average of all agents at 1500 (the ladder until 2026-12-26), that average weighted by games, and what the
ladder does now: the placed agents keep their average. Prints how far the six have moved after day 3, though none of them
changed: from there on it is only the others that move them.
"""

from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ladder_server import rating

OLD, PER_DAY, DAYS, START, BATCH = 6, 200, 28, 3, 20
WAYS = ("average of all agents", "average by games", "held by the placed")
#            what comes: (strength, games in one day) of the newcomer of each day after START
SCENES = {"a weak version a day, 40 games each": lambda day: (-250, 40), "a strong version a day, 40 games each": lambda day: (250, 40),
          "one weak version, 3,000 games in three days": lambda day: (-400, 1000) if day <= START + 3 else None}


def season(rng, scene, alone):
    true, played, old, out, base = list(rng.normal(0, 150, OLD)), {}, {}, [], None
    for day in range(1, DAYS + 1):
        came = scene(day) if day > START else None
        if came and not (alone and len(true) > OLD):
            true.append(came[0])
        pairs = [tuple(rng.choice(OLD, 2, replace=False)) for _ in range(OLD * PER_DAY // 2)] + [
            (len(true) - 1, rng.integers(OLD)) if i % 2 else (rng.integers(OLD), len(true) - 1) for i in range(came[1] if came else 0)]
        rng.shuffle(pairs)
        for at in range(0, len(pairs), BATCH):
            for a, b in pairs[at:at + BATCH]:
                cell = played.setdefault((day, int(a), int(b)), [0, 0])
                cell[0] += rng.random() < 1 / (1 + 10 ** (-(true[a] - true[b] + 80) / 400))
                cell[1] += 1
            totals, games, seen = {}, np.zeros(len(true)), np.zeros(len(true))
            for (when, a, b), (score, count) in played.items():
                total, aged = totals.setdefault((a, b), [0, 0]), rating.DECAY ** (day - when)
                total[0] += aged * score
                total[1] += aged * count
                games[[a, b]] += aged * count
                seen[[a, b]] += count
            who = np.flatnonzero(seen)
            place = {int(a): i for i, a in enumerate(who)}
            fitted = rating.fit([(i, 0) for i in range(len(who))], {(place[a], place[b]): total for (a, b), total in totals.items()},
                                {place[a]: elo for a, elo in old.items() if seen[a] >= rating.PLACED})
            elo = np.array([value for value, _ in fitted.agents])
            old = dict(zip(place, elo))
        ways = [elo[:OLD].mean() + shift for shift in (rating.CENTER - elo.mean(), rating.CENTER - np.average(elo, weights=games[who]), 0)]
        base = ways if day == START else base
        out.append(np.subtract(ways, base) if base else np.zeros(3))
    return out


if __name__ == "__main__":
    shown = (6, 14, 28)
    for name, scene in SCENES.items():
        runs = np.array([season(np.random.default_rng(seed), scene, name.startswith("one")) for seed in range(int(sys.argv[1]) if len(sys.argv) > 1 else 10)])
        print(name)
        for way, title in enumerate(WAYS):
            print(f"  {title:22s}" + "".join(f"  day {day:2d}: {runs[:, day - 1, way].mean():+6.0f} (largest {np.abs(runs[:, day - 1, way]).max():3.0f})" for day in shown))
