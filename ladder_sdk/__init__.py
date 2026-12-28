"""Agent ladder SDK: write choose(state), register decks, stay online."""

from .observation import public_message, public_messages

__all__ = ["public_message", "public_messages", "__version__"]
__version__ = "1.9.1"  # sent with every request; raise it with every change participants should get
