from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .models import PlaybackItem, PlaybackSnapshot, PlaybackState

log = logging.getLogger(__name__)


class SpotifyClient(Protocol):
    def current_playback(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None: ...

    def queue(self) -> dict[str, Any]: ...


def _artist_text(item: dict[str, Any], kind: str) -> str:
    if kind == "episode":
        show = item.get("show") or {}
        return str(show.get("name") or item.get("publisher") or "Unknown show")
    artists = item.get("artists") or []
    names = [str(artist.get("name")) for artist in artists if isinstance(artist, dict) and artist.get("name")]
    return ", ".join(names) or "Unknown artist"


def parse_item(item: Any) -> PlaybackItem | None:
    if not isinstance(item, dict):
        return None
    kind = str(item.get("type") or "track")
    title = str(item.get("name") or ("Local track" if item.get("is_local") else "Unknown item"))
    duration_ms = item.get("duration_ms")
    duration_s = max(0.0, float(duration_ms) / 1000.0) if isinstance(duration_ms, (int, float)) else 0.0
    identity = item.get("id") or item.get("uri") or item.get("href")
    if not identity:
        identity = f"{kind}:{_artist_text(item, kind)}:{title}:{int(duration_s * 1000)}"
    images = (item.get("album") or {}).get("images") if kind != "episode" else item.get("images")
    art_url = None
    if isinstance(images, list):
        for image in images:
            if isinstance(image, dict) and isinstance(image.get("url"), str):
                art_url = image["url"]
                break
    return PlaybackItem(
        identity=str(identity),
        title=title,
        artist=_artist_text(item, kind),
        duration_s=duration_s,
        kind=kind,
        album_art_url=art_url,
        is_local=bool(item.get("is_local")),
    )


def snapshot_from_payload(payload: Any, *, observed_at: float) -> PlaybackSnapshot:
    if payload is None:
        return PlaybackSnapshot(PlaybackState.IDLE, observed_at=observed_at)
    if not isinstance(payload, dict):
        raise ValueError("Spotify playback response must be an object or null")
    # Identity is deliberately parsed before pause state, so paused item changes are visible.
    item = parse_item(payload.get("item"))
    if item is None:
        return PlaybackSnapshot(PlaybackState.IDLE, observed_at=observed_at)
    progress_ms = payload.get("progress_ms")
    if isinstance(progress_ms, (int, float)):
        progress_valid = True
        progress_s = max(0.0, float(progress_ms) / 1000.0)
    else:
        progress_valid = False
        progress_s = 0.0
    state = PlaybackState.ACTIVE if payload.get("is_playing") is True else PlaybackState.PAUSED
    return PlaybackSnapshot(state, item=item, progress_s=progress_s, observed_at=observed_at,
                            progress_valid=progress_valid, position_usable=progress_valid)


def poll_playback(client: SpotifyClient, *, clock: Callable[[], float] = time.monotonic) -> PlaybackSnapshot:
    observed_at = clock()
    try:
        payload = client.current_playback(additional_types="track,episode")
        return snapshot_from_payload(payload, observed_at=observed_at)
    except Exception as exc:  # Spotify SDK has multiple transport/auth exception types.
        log.warning("Spotify poll failed: %s", type(exc).__name__)
        return PlaybackSnapshot(
            PlaybackState.ERROR,
            observed_at=observed_at,
            error=f"{type(exc).__name__}: Spotify polling failed",
        )


@dataclass(slots=True)
class Transition:
    previous: PlaybackState | None
    current: PlaybackState
    item_changed: bool
    should_clear: bool


class PlaybackStateMachine:
    def __init__(self) -> None:
        self.last: PlaybackSnapshot | None = None
        self._playback_was_present = False
        self._last_playable_identity: str | None = None

    def advance(self, snapshot: PlaybackSnapshot) -> Transition:
        previous = self.last
        item_changed = bool(snapshot.identity and snapshot.identity != self._last_playable_identity)
        should_clear = snapshot.state is PlaybackState.IDLE and self._playback_was_present
        if snapshot.state in {PlaybackState.ACTIVE, PlaybackState.PAUSED}:
            self._playback_was_present = True
            self._last_playable_identity = snapshot.identity
        elif snapshot.state is PlaybackState.IDLE:
            self._playback_was_present = False
            self._last_playable_identity = None
        self.last = snapshot
        return Transition(previous.state if previous else None, snapshot.state, item_changed, should_clear)


class PlaybackClock:
    """Maintains local lyric time through transient poll failures without inventing idle state."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._snapshot: PlaybackSnapshot | None = None

    def update(self, snapshot: PlaybackSnapshot) -> None:
        if snapshot.state is not PlaybackState.ERROR:
            self._snapshot = snapshot

    def progress(self) -> float:
        snapshot = self._snapshot
        if not snapshot:
            return 0.0
        progress = snapshot.progress_s
        if snapshot.state is PlaybackState.ACTIVE:
            progress += max(0.0, self.clock() - snapshot.observed_at)
        if snapshot.item and snapshot.item.duration_s:
            progress = min(progress, snapshot.item.duration_s)
        return progress


def next_loop_delay(
    *,
    now: float,
    next_poll_at: float,
    next_lyric_at: float | None,
    minimum: float = 0.1,
    no_lyrics_delay: float = 1.0,
) -> float:
    """Return a drift-safe delay; no-lyrics mode never falls into a 10 Hz busy loop."""
    poll_delay = max(0.0, next_poll_at - now)
    if next_lyric_at is None:
        return max(no_lyrics_delay, poll_delay) if poll_delay <= 0 else min(no_lyrics_delay, poll_delay)
    lyric_delay = max(0.0, next_lyric_at - now)
    return max(minimum, min(poll_delay if poll_delay > 0 else minimum, lyric_delay if lyric_delay > 0 else minimum))


def advance_deadline(deadline: float, interval: float, now: float) -> float:
    if interval <= 0:
        raise ValueError("interval must be positive")
    if deadline > now:
        return deadline
    missed = math.floor((now - deadline) / interval) + 1
    return deadline + missed * interval


def queue_identity(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    entries = payload.get("queue") or []
    if not entries:
        return None
    item = parse_item(entries[0])
    return item.identity if item else None
