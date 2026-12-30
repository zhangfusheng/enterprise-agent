"""Deterministic token estimates for conversation context budgeting.

These estimates intentionally do not mimic a vendor tokenizer. They provide a
conservative, dependency-free upper-bound approximation until a model-specific
counter is selected by the composition layer.
"""

from math import ceil
from typing import Protocol


class TokenCounter(Protocol):
    """Estimate token usage without invoking a model or external service."""

    def count_text(self, text: str) -> int:
        """Return the estimated tokens occupied by raw text."""

    def count_message(self, content: str) -> int:
        """Return the estimated tokens occupied by one wrapped chat message."""


class ConservativeTokenCounter:
    """Estimate tokens from UTF-8 size with explicit message overhead.

    Three bytes per estimated token treats common CJK characters as roughly
    one token each and ASCII text as roughly three characters per token. This
    is deliberately more cautious than the common four-characters-per-token
    shortcut, while remaining deterministic across supported model providers.
    """

    def __init__(self, *, message_overhead: int = 4) -> None:
        if message_overhead < 0:
            raise ValueError("message_overhead must not be negative")
        self.message_overhead = message_overhead

    def count_text(self, text: str) -> int:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if not text:
            return 0
        return max(1, ceil(len(text.encode("utf-8")) / 3))

    def count_message(self, content: str) -> int:
        return self.message_overhead + self.count_text(content)
