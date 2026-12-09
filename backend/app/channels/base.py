from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class ChannelMessage:
    """A normalized private-channel message; transport identifiers stay out of logs."""

    chat_id: str
    sender_id: str
    text: str
    update_id: int | None = None


class ChannelAdapter(Protocol):
    """Transport boundary used by channel update handlers."""

    @property
    def approval_link(self) -> str | None:
        """Return the configured web-app URL for approval handoff, if available."""
        ...

    def parse_update(self, update: dict[str, Any]) -> ChannelMessage | None:
        """Convert a provider update into a private text message or ignore it."""
        ...

    def send_message(self, chat_id: str, text: str) -> None:
        """Send plain text to one linked private chat."""
        ...
