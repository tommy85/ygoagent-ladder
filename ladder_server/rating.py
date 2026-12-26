"""Bayesian Elo for agents and deck types, with daily importance decay.

After every match the whole season is fitted again with a Bradley-Terry model. The strength of an agent
with a deck is agent + deck type + how well the two suit each other, each with a Gaussian prior. The side
that chooses who goes first has one shared advantage, what that choice is worth. It is not the side that
goes first: a deck that goes second by choice has no handicap, and would be paid for one in every game.
The table ranks the agent part, so a strong deck earns its pilot nothing
and a weak one costs nothing; docs/deck_rating_simulation.py compares this with
rating agents alone. A game counts decay ** (days since it was played). Games are summed per pairing
before the fit, so its cost does not grow with the number of games.

Games only tell differences. The level is held by the agents that have a rank: from one fit to the next their
average stays, each counting with its games as the fit counts them, up to 300, so that no single one drags the
others when it changes. A newcomer has no part in that until it is placed, and then only what changes after it:
however strong or weak it is, it moves nobody. Until two have a rank, the average of all by games is 1500.
docs/level_simulation.py compares this with holding an average of all.
"""

from dataclasses import dataclass
import math
import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # before numpy loads: with matrices this small, more threads take the processor from the duels and save hardly any time

import numpy as np

SCALE = 400 / math.log(10)
CENTER = 1500.0
# standard deviations of the priors, in Elo
PRIOR = 400.0  # agents, and the advantage of choosing who goes first
KIND = 150.0  # deck types
SUIT = 60.0  # an agent with one deck type, beyond the sum of the two
DECAY = 0.90  # per day; docs/decay_simulation.py
PLACED = 30  # games before an agent has a rank and a part in holding the level
MOST = 300  # games one agent counts with in that
DAY = 86400
DAY_OFFSET = 8 * 3600  # days turn at midnight in Shanghai


def day(timestamp):
    return int((timestamp + DAY_OFFSET) // DAY)


@dataclass
class Fit:
    """Lists of (Elo, standard error). Kinds average to 1500; a combination is on the agents' scale."""

    agents: list
    kinds: list
    combinations: list
    choice: float  # Elo advantage of choosing who goes first


def fit(combinations, totals, before=None):
    """combinations: (agent, kind) indices from 0. totals: {(chooser, other) combination indices: [score of the chooser, weight]}.
    before: {agent index: Elo of the last fit}, for those that hold the level; one alone would never move, and does not."""
    if not combinations:
        return Fit([], [], [], 0.0)
    owner, kind = np.array(combinations).T
    agents, kinds, count = owner.max() + 1, kind.max() + 1, len(combinations)
    size = agents + kinds + count + 1
    rows = np.arange(count)
    member = np.zeros((count, size))
    member[rows, owner] = member[rows, agents + kind] = member[rows, agents + kinds + rows] = 1
    pairs = sorted(totals)
    chooser, other = np.array(pairs, dtype=int).reshape(-1, 2).T
    score, weight = np.array([totals[p] for p in pairs], dtype=float).reshape(-1, 2).T
    prior = 1 / np.repeat([PRIOR, KIND, SUIT, PRIOR], [agents, kinds, count, 1]) ** 2
    each_chooser, each_other = (lambda values: np.bincount(chooser, values, count)), (lambda values: np.bincount(other, values, count))
    x = np.zeros(size)
    for _ in range(200):
        strength = member @ x
        p = 1 / (1 + np.exp(-(strength[chooser] - strength[other] + x[-1]) / SCALE))
        missed, bend = (score - weight * p) / SCALE, weight * p * (1 - p) / SCALE ** 2
        gradient = member.T @ (each_chooser(missed) - each_other(missed)) - prior * x
        gradient[-1] += missed.sum()
        # summed per combination before the parameters come in, which keeps this small however many pairings there are
        curve = np.bincount(chooser * count + other, bend, count * count).reshape(count, count)
        hessian = member.T @ (np.diag(each_chooser(bend) + each_other(bend)) - curve - curve.T) @ member + np.diag(prior)
        edge = member.T @ (each_chooser(bend) - each_other(bend))
        hessian[-1] += edge
        hessian[:, -1] += edge
        hessian[-1, -1] += bend.sum()
        step = np.linalg.solve(hessian, gradient)
        largest = float(np.abs(step).max())
        x += step * min(1.0, 200 / largest) if largest else 0.0
        if largest < 1e-7:
            break
    covariance = np.linalg.inv(hessian)

    def read(contrast, level=CENTER):
        errors = np.sqrt(np.einsum("ij,ij->i", contrast @ covariance, contrast))
        return list(zip((level + contrast @ x).tolist(), errors.tolist()))

    each, average = np.eye(size), np.zeros((2, size))
    games = np.bincount(owner, each_chooser(weight) + each_other(weight), agents)
    average[0, :agents], average[1, agents:agents + kinds] = games / games.sum(), 1 / kinds
    level = CENTER  # of the average of all agents by games; an error is that of the distance to it
    if before and len(before) > 1:
        holding = list(before)
        level = average[0] @ x + np.average(np.array(list(before.values())) - x[holding], weights=np.minimum(games[holding], MOST))
    return Fit(read(each[:agents] - average[0], level), read(each[agents:agents + kinds] - average[1]),
               read(member - average[0] - average[1], level), float(x[-1]))
