"""
Helix Channel Base
Abstract adapter interface for channel implementations.
"""

from typing import Optional, Callable, Awaitable
from abc import ABC, abstractmethod


# Type alias for the message handler
MessageHandler = Callable[..., Awaitable[Optional[str]]]


class ChannelAdapter(ABC):
    """Abstract base for channel adapters."""

    def __init__(self, handler: MessageHandler):
        self.handler = handler

    @abstractmethod
    async def start(self) -> None:
        """Start the channel listener."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop the channel listener."""

    @abstractmethod
    async def send_message(self, recipient_id: str, text: str, **kwargs) -> None:
        """Send a message to a recipient."""

    def _split_message(self, text: str, limit: int = 1900) -> list[str]:
        """Split long messages at paragraph boundaries."""
        if len(text) <= limit:
            return [text]

        parts = []
        while len(text) > limit:
            # Find last paragraph break before limit. A break at index 0 would
            # produce an empty chunk, so treat it like no break at all.
            split_at = text.rfind("\n\n", 0, limit)
            if split_at <= 0:
                # Fall back to last newline
                split_at = text.rfind("\n", 0, limit)
            if split_at <= 0:
                # Hard split
                split_at = limit
            chunk = text[:split_at].strip()
            if chunk:
                parts.append(chunk)
            text = text[split_at:].strip()
        if text:
            parts.append(text)
        return parts
