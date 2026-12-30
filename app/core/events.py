"""What a notification is about, for channels that render more than plain text.

``Notifier.notify`` takes one of these next to the plain title and body. Discord
turns it into an embed (``app.clients.discord``); every other service ignores it.
Each ``item`` is a ``PlexItem``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class LabelsChanged:
    changes: list[tuple[Any, str]]  # (item, label), one entry per label
    added: bool  # False = removed


@dataclass(frozen=True)
class Watched:
    item: Any
    who: str


@dataclass(frozen=True)
class Stale:
    item: Any
    who: str
    last_watched: datetime | None


@dataclass(frozen=True)
class ChannelTest:
    version: str


Event = LabelsChanged | Watched | Stale | ChannelTest
