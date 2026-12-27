"""Agent ladder SDK: write choose(state), register decks, stay online."""

from .observation import public_message

__all__ = ["public_message", "__version__"]
__version__ = "1.9"  # sent with every request; raise it with every change participants should get
