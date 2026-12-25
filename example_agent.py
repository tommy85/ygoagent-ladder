"""Plays random legal actions. Replace choose(state) with your own model."""

import random


def choose(state):
    """Return an index into state.actions."""
    return random.randrange(state.n)


# Optional:
# def new_game(info): ...        called before each game; info has match, game, deck, goes_first
# def game_over(result): ...     called after each game
# def pick_deck(names): ...      index of the deck to offer for the next match; the default takes turns
# def pick_turn(name): ...       "first" or "second" with that deck, for the game in which you decide who goes first
