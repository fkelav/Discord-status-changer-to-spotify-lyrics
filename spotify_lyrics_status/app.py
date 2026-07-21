from __future__ import annotations

import atexit
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import requests

from .artwork import fetch_artwork_ascii
from .config import (
    ConfigError,
    app_data_dir,
    atomic_write_config,
    config_path,
    load_config,
    migrate_legacy_location,
    oauth_cache_path,
    restrict_file_permissions,
    validate_config,
)
from .discord import Acknowledgement, AckState, DiscordDelivery
from .jobs import BoundedExecutor, CacheState, LyricsCache, OncePerKey
from .logging_setup import initialize_logging
from .lyrics import LyricsProvider, LyricsResult, line_index_at, mood_emoji, time_plain_lyrics
from .models import PlaybackItem, PlaybackSnapshot, PlaybackState
from .playback import (
    PlaybackClock,
    PlaybackStateMachine,
    advance_deadline,
    next_loop_delay,
    parse_item,
    poll_playback,
)
from .ui import main_menu, render_status, settings_menu, truncate_display

log = logging.getLogger(__name__)
# A successful poll re-anchors the local lyric clock, so this is also the
# maximum normal interval between playback-position synchronization checks.
SYNC_CHECK_INTERVAL = 5.0
PREFETCH_AFTER_SECONDS = 10.0
STATUS_RETRY_LIMIT = 3
STATUS_RETRY_DELAY = 1.0
STATUS_RETRY_COOLDOWN = 30.0


class MonitorRuntime:
    def __init__(
        self,
        spotify: Any,
        discord_token: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        discord: DiscordDelivery | None = None,
        lyrics_provider: LyricsProvider | None = None,
    ) -> None:
        self.spotify = spotify
        self.discord_token = discord_token
        self.clock = clock
        self.http = requests.Session()
        self.discord = discord or DiscordDelivery()
        self.lyrics_provider = lyrics_provider or LyricsProvider()
        self.lyric_executor = BoundedExecutor(2, 4, thread_name_prefix="lyrics")
        self.art_executor = BoundedExecutor(1, 1, thread_name_prefix="artwork")
        self.queue_executor = BoundedExecutor(1, 1, thread_name_prefix="spotify-queue")
        self.cache: LyricsCache[LyricsResult] = LyricsCache(self.lyric_executor, max_size=128)
        self.prefetched = OncePerKey()
        self.state_machine = PlaybackStateMachine()
        self.playback_clock = PlaybackClock(clock)
        self._current: PlaybackSnapshot | None = None
        self._art_future: Future[list[str]] | None = None
        self._art_identity: str | None = None
        self._art_lines: list[str] | None = None
        self._last_status_text: str | None = None
        self._last_status_emoji: str | None = None
        self._lyrics_verified_identity: str | None = None
        self._lyrics_verification_requested_identity: str | None = None
        self._last_ack: Acknowledgement | None = None
        self._status_attempts = 0
        self._status_retry_at = 0.0
        self._closed = False
        self._close_lock = threading.Lock()

    def _fetch_lyrics(self, item: PlaybackItem) -> LyricsResult | None:
        return self.lyrics_provider.fetch(item)

    def _ensure_item_jobs(self, item: PlaybackItem) -> None:
        self.cache.get_or_submit(item.identity, lambda: self._fetch_lyrics(item))
        if item.album_art_url and self._art_identity != item.identity:
            self._art_identity = item.identity
            self._art_lines = None
            try:
                self._art_future = self.art_executor.submit(
                    fetch_artwork_ascii,
                    item.album_art_url,
                    session=self.http,
                )
            except RuntimeError:
                self._art_future = None

    def _collect_art(self, identity: str) -> None:
        future = self._art_future
        if not future or not future.done():
            return
        self._art_future = None
        try:
            result = future.result()
        except Exception as exc:
            log.info("Artwork fetch unavailable: %s", type(exc).__name__)
            return
        if identity == self._art_identity and self._current and identity == self._current.identity:
            self._art_lines = result

    def _prefetch_queue(self, current_identity: str) -> None:
        try:
            payload = self.spotify.queue()
            values = payload.get("queue") if isinstance(payload, dict) else None
            next_item = parse_item(values[0]) if isinstance(values, list) and values else None
            if next_item and next_item.identity != current_identity:
                self.cache.get_or_submit(next_item.identity, lambda: self._fetch_lyrics(next_item))
        except Exception as exc:
            log.info("Spotify queue prefetch unavailable: %s", type(exc).__name__)

    def _maybe_prefetch(self, item: PlaybackItem, progress_s: float) -> None:
        if progress_s < PREFETCH_AFTER_SECONDS or not self.prefetched.claim(item.identity):
            return
        try:
            self.queue_executor.submit(self._prefetch_queue, item.identity)
        except RuntimeError:
            log.info("Queue prefetch skipped because its bounded worker is busy")

    @staticmethod
    def _lines(result: LyricsResult | None, item: PlaybackItem) -> tuple[tuple[float, str], ...]:
        if not result:
            return ()
        if result.synced:
            return result.synced
        if result.plain_text:
            return tuple(time_plain_lyrics(result.plain_text, item.duration_s))
        return ()

    def _status_for(self, snapshot: PlaybackSnapshot, progress_s: float) -> tuple[str, str | None, LyricsResult | None]:
        item = snapshot.item
        if not item:
            return "", None, None
        entry = self.cache.peek(item.identity)
        result = (
            entry.value
            if entry
            and entry.state is CacheState.READY
            and item.identity == self._lyrics_verified_identity
            else None
        )
        lines = self._lines(result, item)
        index = line_index_at(lines, progress_s) if lines else -1
        lyric = lines[index][1] if index >= 0 else None
        if snapshot.state is PlaybackState.PAUSED:
            text = f"⏸ {lyric}" if lyric else f"⏸ {item.title} — {item.artist}"
        elif lyric:
            text = lyric
        elif entry and entry.state is CacheState.FETCHING:
            text = f"♪ {item.title} — {item.artist}"
        else:
            text = f"🎵 {item.title} — {item.artist}"
        return truncate_display(text, 128), lyric, result

    def _queue_status(self, text: str, emoji: str) -> None:
        same_status = text == self._last_status_text and emoji == self._last_status_emoji
        if same_status and self._last_ack:
            if self._last_ack.state in {AckState.QUEUED, AckState.SENT}:
                return
            if self.clock() < self._status_retry_at:
                return
            if self._status_attempts >= STATUS_RETRY_LIMIT:
                self._status_attempts = 0
        else:
            self._status_attempts = 0
        self._last_status_text = text
        self._last_status_emoji = emoji
        self._status_attempts += 1
        delay = STATUS_RETRY_COOLDOWN if self._status_attempts >= STATUS_RETRY_LIMIT else STATUS_RETRY_DELAY
        self._status_retry_at = self.clock() + delay
        self._last_ack = self.discord.submit(self.discord_token, text, emoji)

    def run(self, *, stop_event: threading.Event | None = None) -> None:
        stop = stop_event or threading.Event()
        next_poll_at = self.clock()
        last_polled = PlaybackSnapshot(PlaybackState.IDLE, observed_at=self.clock())
        try:
            while not stop.is_set():
                now = self.clock()
                if now >= next_poll_at:
                    polled = poll_playback(self.spotify, clock=self.clock)
                    transition = self.state_machine.advance(polled)
                    next_poll_at = advance_deadline(next_poll_at, SYNC_CHECK_INTERVAL, now)
                    if polled.state is PlaybackState.ERROR:
                        if self._current and self._current.item:
                            last_polled = PlaybackSnapshot(
                                PlaybackState.ERROR,
                                item=self._current.item,
                                progress_s=self._current.progress_s,
                                observed_at=polled.observed_at,
                                error=polled.error,
                            )
                        else:
                            last_polled = polled
                    else:
                        last_polled = polled
                        self.playback_clock.update(polled)
                        self._current = polled if polled.item else None
                    if transition.should_clear:
                        self._last_ack = self.discord.clear(self.discord_token)
                        self._last_status_text = None
                        self._last_status_emoji = None
                        self._status_attempts = 0
                        self._lyrics_verified_identity = None
                        self._lyrics_verification_requested_identity = None
                    if polled.item and transition.item_changed:
                        self._last_status_text = None
                        self._last_status_emoji = None
                        self._status_attempts = 0
                        self._lyrics_verified_identity = None
                        self._lyrics_verification_requested_identity = None
                        self._ensure_item_jobs(polled.item)
                    elif polled.item:
                        self._ensure_item_jobs(polled.item)
                    if polled.item:
                        entry = self.cache.peek(polled.item.identity)
                        if entry and entry.state is CacheState.READY:
                            # This fresh poll proves the fetched lyrics and the newly
                            # anchored Spotify position belong to the same item.
                            self._lyrics_verified_identity = polled.item.identity
                            self._lyrics_verification_requested_identity = None
                active = self._current
                progress_s = self.playback_clock.progress()
                next_lyric_at = None
                lyric = None
                if active and active.item and last_polled.state is not PlaybackState.IDLE:
                    entry = self.cache.peek(active.item.identity)
                    if (
                        entry
                        and entry.state is CacheState.READY
                        and self._lyrics_verified_identity != active.item.identity
                        and self._lyrics_verification_requested_identity != active.item.identity
                    ):
                        # Lyrics completed between scheduled polls. Withhold them and
                        # force an immediate identity/position refresh from Spotify.
                        next_poll_at = min(next_poll_at, now)
                        self._lyrics_verification_requested_identity = active.item.identity
                        # Do not pass through next_loop_delay here: its no-lyrics
                        # throttle intentionally waits one second. This is a single
                        # verification poll, not an idle loop, and must happen before
                        # the first fetched lyric is displayed.
                        continue
                    display_snapshot = PlaybackSnapshot(
                        last_polled.state,
                        item=active.item,
                        progress_s=active.progress_s,
                        observed_at=last_polled.observed_at,
                        error=last_polled.error,
                    )
                    text, lyric, result = self._status_for(display_snapshot, progress_s)
                    if self._current and active.identity == self._current.identity:
                        self._queue_status(
                            text,
                            mood_emoji(result, text=lyric, previous=self._last_status_emoji),
                        )
                    self._maybe_prefetch(active.item, progress_s)
                    self._collect_art(active.item.identity)
                    lines = self._lines(result, active.item)
                    index = line_index_at(lines, progress_s) if lines else -1
                    if index + 1 < len(lines):
                        next_lyric_at = now + max(0.0, lines[index + 1][0] - progress_s)
                    render_status(
                        display_snapshot,
                        lyric=lyric,
                        delivery=self._last_ack,
                        progress_s=progress_s,
                        source=result.source if result else None,
                        album_art_lines=self._art_lines,
                    )
                else:
                    render_status(
                        last_polled,
                        lyric=None,
                        delivery=self._last_ack,
                        progress_s=0.0,
                    )
                delay = next_loop_delay(
                    now=now,
                    next_poll_at=next_poll_at,
                    next_lyric_at=next_lyric_at,
                )
                stop.wait(delay)
        finally:
            self.close()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        deadline = time.monotonic() + 15.0
        try:
            ack = self.discord.clear(self.discord_token, timeout=min(12.0, deadline - time.monotonic()))
            if ack.state is not AckState.SENT:
                log.warning("Discord status cleanup was not acknowledged: %s", ack.reason)
        except Exception as exc:
            log.warning("Discord status cleanup failed: %s", type(exc).__name__)
        if not self.discord.shutdown(timeout=max(0.0, deadline - time.monotonic())):
            log.warning("Discord worker did not acknowledge shutdown before deadline")
        self.cache.clear()
        self.queue_executor.shutdown(wait=False, cancel_futures=True)
        self.art_executor.shutdown(wait=False, cancel_futures=True)
        self.lyric_executor.shutdown(wait=False, cancel_futures=True)
        self.http.close()
        close_provider = getattr(self.lyrics_provider, "close", None)
        if close_provider:
            close_provider()


def _build_spotify(config: dict[str, Any]) -> Any:
    import spotipy
    from spotipy.cache_handler import CacheFileHandler
    from spotipy.oauth2 import SpotifyOAuth

    cache_path = oauth_cache_path()

    class SecureCacheFileHandler(CacheFileHandler):
        def save_token_to_cache(self, token_info: dict[str, Any]) -> None:
            super().save_token_to_cache(token_info)
            restrict_file_permissions(cache_path)

    if cache_path.exists():
        restrict_file_permissions(cache_path)

    auth = SpotifyOAuth(
        client_id=config["SPOTIPY_CLIENT_ID"],
        client_secret=config["SPOTIPY_CLIENT_SECRET"],
        redirect_uri=config["SPOTIPY_REDIRECT_URI"],
        scope="user-read-currently-playing user-read-playback-state",
        cache_handler=SecureCacheFileHandler(cache_path=str(cache_path)),
        open_browser=True,
    )
    return spotipy.Spotify(auth_manager=auth, requests_timeout=10, retries=2)


def _save(path: Path, config: dict[str, Any]) -> dict[str, Any]:
    validated = validate_config(config, require_credentials=False)
    atomic_write_config(path, validated)
    return validated


def main() -> int:
    data_dir = app_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    initialize_logging(data_dir)
    path = config_path()
    root = Path(__file__).resolve().parent.parent
    legacy_path = root / "config.json"
    try:
        migrate_legacy_location(legacy_path, path)
        config = load_config(path)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Configuration error: {exc}")
        return 2
    while True:
        choice = main_menu()
        if choice == "1":
            try:
                config = validate_config(config, require_credentials=True)
            except ConfigError as exc:
                print(f"Cannot start: {exc}")
                time.sleep(2)
                continue
            try:
                runtime = MonitorRuntime(_build_spotify(config), config["DISCORD_TOKEN"])
                atexit.register(runtime.close)
                try:
                    runtime.run()
                finally:
                    atexit.unregister(runtime.close)
            except KeyboardInterrupt:
                print("\nStopped.")
            except Exception as exc:
                log.exception("Monitor stopped after %s", type(exc).__name__)
                print(f"Monitor error: {type(exc).__name__}. See the application log.")
                time.sleep(2)
        elif choice == "2":
            edited = settings_menu(config)
            try:
                config = _save(path, edited)
                print(f"Saved to {path}")
            except (ConfigError, OSError) as exc:
                print(f"Could not save settings: {exc}")
                time.sleep(2)
        elif choice == "3":
            return 0
        else:
            print("Invalid choice.")
            time.sleep(1)
