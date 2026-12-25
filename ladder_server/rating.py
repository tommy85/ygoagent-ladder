"""Bayesian Elo for agents and deck types, with daily importance decay.

After every match the whole season is fitted again with a Bradley-Terry model. The strength of an agent
with a deck is agent + deck type + how well the two suit each other, each with a Gaussian prior. The side
that chooses who goes first has one shared advantage, what that choice is worth. It is not the side that
goes first: a deck that goes second by choice has no handicap, and would be paid for one in every game.
The table ranks the agent part, so a strong deck earns its pilot nothing
and a weak one costs nothing; docs/deck_rating_simulation.py compares this with
rating agents alone. A game counts decay ** (days since it was played). Games are summed per pairing
before the fit, so its cost does not grow with the number of games.
"""

from dataclasses import dataclass
import math

import numpy as np

SCALE = 400 / math.log(10)
CENTER = 1500.0
# standard deviations of the priors, in Elo
PRIOR = 400.0  # agents, and the advantage of choosing who goes first
KIND = 150.0  # deck types
SUIT = 60.0  # an agent with one deck type, beyond the sum of the two
DECAY = 0.90  # per day; docs/decay_simulation.py
DAY = 86400
DAY_OFFSET = 8 * 3600  # days turn at midnight in Shanghai


def day(timestamp):
    return int((timestamp + DAY_OFFSET) // DAY)


@dataclass
class Fit:
    """Lists of (Elo, standard error). Agents and kinds average to 1500; a combination is on the agents' scale."""

    agents: list
    kinds: list
    combinations: list
    choice: float  # Elo advantage of choosing who goes first


def fit(combinations, totals):
    """combinations: (agent, kind) indices from 0. totals: {(chooser, other) combination indices: [score of the chooser, weight]}."""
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

    def read(contrast):
        errors = np.sqrt(np.einsum("ij,ij->i", contrast @ covariance, contrast))
        return list(zip((CENTER + contrast @ x).tolist(), errors.tolist()))

    each, average = np.eye(size), np.zeros((2, size))
    average[0, :agents], average[1, agents:agents + kinds] = 1 / agents, 1 / kinds
    return Fit(read(each[:agents] - average[0]), read(each[agents:agents + kinds] - average[1]),
               read(member - average[0] - average[1]), float(x[-1]))
