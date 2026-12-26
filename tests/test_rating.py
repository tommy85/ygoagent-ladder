from datetime import datetime, timedelta, timezone
import math
import random

import pytest

from ladder_server import rating


def play(rng, combinations, strength, count, edge=80):
    totals = {}
    for _ in range(count):
        chooser, other = rng.sample(range(len(combinations)), 2)
        p = 1 / (1 + 10 ** (-(strength(*combinations[chooser]) - strength(*combinations[other]) + edge) / 400))
        row = totals.setdefault((chooser, other), [0, 0])
        row[0] += rng.random() < p
        row[1] += 1
    return totals


def test_fit_separates_agents_from_decks_and_from_the_choice_of_the_turn():
    rng = random.Random(1)
    agents, decks = [150, 40, -60, -130], [120, 0, -120]
    combinations = [(a, d) for a in range(4) for d in range(3) if (a + d) % 4 != 3]
    totals = play(rng, combinations, lambda a, d: agents[a] + decks[d], 40000)
    fit = rating.fit(combinations, totals)
    by_games = lambda values: sum(w * (values[combinations[x][0]] + values[combinations[y][0]]) for (x, y), (_, w) in totals.items()) / 80000
    assert by_games([elo for elo, _ in fit.agents]) == pytest.approx(1500)
    assert sum(elo for elo, _ in fit.kinds) / 3 == pytest.approx(1500)
    middle = by_games(agents)
    for found, true in ((fit.agents, [value - middle for value in agents]), (fit.kinds, decks)):
        for (elo, error), value in zip(found, true):
            assert abs(elo - 1500 - value) < min(45, 3 * error)
    for (elo, error), (a, d) in zip(fit.combinations, combinations):
        assert abs(elo - 1500 + middle - agents[a] - decks[d]) < 25
    assert fit.choice == pytest.approx(80, abs=10)


def test_a_strong_deck_does_not_lift_its_pilot():
    rng = random.Random(2)
    combinations = [(0, 0), (1, 1), (2, 0), (2, 1), (3, 0), (3, 1)]  # equal agents; the first two know one deck each
    fit = rating.fit(combinations, play(rng, combinations, lambda a, d: 200 * (d == 0), 20000))
    agents = [elo for elo, _ in fit.agents]
    assert max(agents) - min(agents) < 45
    assert fit.kinds[0][0] - fit.kinds[1][0] > 150


def test_weights_and_idle_agents():
    pair = [(0, 0), (1, 0)]
    fresh = rating.fit(pair, {(0, 1): [50, 50], (1, 0): [0, 50]})
    old = rating.fit(pair, {(0, 1): [5, 5], (1, 0): [0, 5]})
    assert math.isfinite(fresh.agents[0][0]) and 1500 < old.agents[0][0] < fresh.agents[0][0] < 3000
    even = rating.fit(pair, {(0, 1): [5, 10], (1, 0): [5, 10]})
    assert rating.fit(pair, {(0, 1): [0.5, 1], (1, 0): [0.5, 1]}).agents[0][1] > even.agents[0][1]
    assert rating.fit([], {}).agents == []


def test_whoever_comes_moves_nobody_that_is_placed():
    rng = random.Random(3)
    agents = [120, 30, -90, -400, -400, 300]  # three that were there, then two weak ones and a strong one
    combinations = [(a, 0) for a in range(6)]
    strength = lambda a, d: agents[a]
    totals = play(rng, combinations[:3], strength, 6000)
    old = [elo for elo, _ in rating.fit(combinations[:3], totals).agents]
    for new, games in ((3, 3000), (4, 20), (5, 400)):  # the first of them plays more than each of the others did
        for _ in range(games):
            other = rng.randrange(3)
            row = totals.setdefault((new, other), [0, 0])
            row[0] += rng.random() < 1 / (1 + 10 ** (-(agents[new] - agents[other] + 80) / 400))
            row[1] += 1
    held = [elo for elo, _ in rating.fit(combinations, totals, dict(enumerate(old))).agents]
    assert all(abs(held[a] - old[a]) < 15 for a in range(3)) and all(abs(held[a] - old[0] - agents[a] + agents[0]) < 60 for a in (3, 5))
    loose = [elo for elo, _ in rating.fit(combinations, totals).agents]  # with the average of all by games at 1500 they rise
    assert all(loose[a] - old[a] > 40 for a in range(3))
    # the level is all that differs, and nothing moves in a fit that has nothing new
    assert all(held[a] - loose[a] == pytest.approx(held[0] - loose[0]) for a in range(6))
    again = rating.fit(combinations, totals, dict(enumerate(held))).agents
    assert [elo for elo, _ in again] == pytest.approx(held)
    # one that plays by far the most and changes does not drag the others: it counts with 300 games, as they do
    busy, sure = {(a, b): [0.0, 0.0] for a in range(3) for b in range(3) if a != b}, lambda gap, n: [n / (1 + 10 ** (-(gap + 80) / 400)), n]
    for one, first in ((0, 0), (200, 0)):
        for (a, b) in busy:
            busy[a, b] = sure((one if a == 0 else 0) - (one if b == 0 else 0), 3000 if 0 in (a, b) else 300)
        if not one:
            even = [elo for elo, _ in rating.fit(combinations[:3], busy).agents]
    after = [elo for elo, _ in rating.fit(combinations[:3], busy, dict(enumerate(even))).agents]
    assert after[0] - even[0] > 120 and all(-75 < after[a] - even[a] < -55 for a in (1, 2))
    # one that holds alone would never move: until there are two, the average is 1500
    assert rating.fit([(0, 0), (1, 0)], {(0, 1): [9, 10]}, {0: 1700}).agents == rating.fit([(0, 0), (1, 0)], {(0, 1): [9, 10]}).agents


def test_days_turn_at_midnight_in_shanghai():
    midnight = datetime(2026, 12, 31, tzinfo=timezone(timedelta(hours=8))).timestamp()
    assert rating.day(midnight) == rating.day(midnight - 1) + 1
