from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class PlaybackState(StrEnum):
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    IDLE = "IDLE"
    ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class PlaybackItem:
    identity: str
    title: str
    artist: str
    duration_s: float
    kind: str = "track"
    album_art_url: str | None = None
    is_local: bool = False


@dataclass(frozen=True, slots=True)
class PlaybackSnapshot:
    state: PlaybackState
    item: PlaybackItem | None = None
    progress_s: float = 0.0
    observed_at: float = 0.0
    error: str | None = None
    progress_valid: bool = True
    position_usable: bool = True

    @property
    def identity(self) -> str | None:
        return self.item.identity if self.item else None
