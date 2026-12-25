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
    fit = rating.fit(combinations, play(rng, combinations, lambda a, d: agents[a] + decks[d], 40000))
    assert sum(elo for elo, _ in fit.agents) / 4 == pytest.approx(1500)
    assert sum(elo for elo, _ in fit.kinds) / 3 == pytest.approx(1500)
    for found, true in ((fit.agents, agents), (fit.kinds, decks)):
        for (elo, error), value in zip(found, true):
            assert abs(elo - 1500 - value) < min(45, 3 * error)
    for (elo, error), (a, d) in zip(fit.combinations, combinations):
        assert abs(elo - 1500 - agents[a] - decks[d]) < 25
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


def test_days_turn_at_midnight_in_shanghai():
    midnight = datetime(2026, 12, 31, tzinfo=timezone(timedelta(hours=8))).timestamp()
    assert rating.day(midnight) == rating.day(midnight - 1) + 1
