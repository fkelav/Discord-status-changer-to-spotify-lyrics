from __future__ import annotations

import atexit
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from pathlib import Path
from typing import Any

import requests

from .artwork import fetch_artwork_ascii
from .config import (
    ConfigError,
    app_data_dir,
    atomic_write_config,
    config_path,
    default_config,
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
        self._terminal_discord_failure = False
        self._managed_status = False
        self._status_acks: list[tuple[Acknowledgement, bool]] = []
        self._idle_clear_pending = False
        self._closed = False
        self._close_lock = threading.Lock()

    def _fetch_lyrics(self, item: PlaybackItem) -> LyricsResult | None:
        return self.lyrics_provider.fetch(item)

    def _ensure_item_jobs(self, item: PlaybackItem) -> None:
        if self._closed:
            return
        try:
            self.cache.get_or_submit(item.identity, lambda: self._fetch_lyrics(item))
        except RuntimeError:
            log.info("Lyrics fetch skipped because its bounded worker is busy")
        if self._art_identity != item.identity:
            self._art_identity = item.identity
            self._art_lines = None
            self._art_future = None
        if item.album_art_url and self._art_future is None and self._art_lines is None:
            with suppress(RuntimeError):
                self._art_future = self.art_executor.submit(
                    fetch_artwork_ascii, item.album_art_url, session=self.http
                )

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
        if self._closed:
            self.prefetched.release(current_identity)
            return
        claim_key = current_identity
        try:
            payload = self.spotify.queue()
            if self._closed:
                self.prefetched.release(claim_key)
                return
            values = payload.get("queue") if isinstance(payload, dict) else None
            next_item = parse_item(values[0]) if isinstance(values, list) and values else None
            if next_item and next_item.kind == "track" and not next_item.is_local and next_item.identity != current_identity:
                self.cache.get_or_submit(next_item.identity, lambda: self._fetch_lyrics(next_item))
        except Exception as exc:
            log.info("Spotify queue prefetch unavailable: %s", type(exc).__name__)
            self.prefetched.release(claim_key)

    def _maybe_prefetch(self, item: PlaybackItem, progress_s: float) -> None:
        if (getattr(item, "kind", "track") != "track" or getattr(item, "is_local", False)
                or progress_s < PREFETCH_AFTER_SECONDS or not self.prefetched.claim(item.identity)):
            return
        try:
            self.queue_executor.submit(self._prefetch_queue, item.identity)
        except RuntimeError:
            log.info("Queue prefetch skipped because its bounded worker is busy")
            self.prefetched.release(item.identity)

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
        if self._terminal_discord_failure:
            return
        same_status = text == self._last_status_text and emoji == self._last_status_emoji
        if same_status and self._last_ack:
            if self._last_ack.done and self._last_ack.status_code in {401, 403}:
                self._terminal_discord_failure = True
                return
            if self._last_ack.state in {AckState.QUEUED, AckState.SENT}:
                if self._last_ack.state is AckState.SENT:
                    self._managed_status = True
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
        self._status_acks.append((self._last_ack, False))
        self._status_acks = self._status_acks[-32:]
        if self._last_ack.done and self._last_ack.state is AckState.SENT:
            self._managed_status = True

    def _submit_clear(self) -> Acknowledgement:
        submit_clear = getattr(self.discord, "submit_owned_clear", None) or getattr(self.discord, "submit_clear", None)
        ack = submit_clear(self.discord_token) if submit_clear else self.discord.clear(self.discord_token)
        self._status_acks.append((ack, True))
        self._status_acks = self._status_acks[-32:]
        return ack

    def _record_acknowledgements(self) -> None:
        pending: list[tuple[Acknowledgement, bool]] = []
        for ack, is_clear in self._status_acks:
            if not ack.done:
                pending.append((ack, is_clear))
            elif ack.status_code in {401, 403}:
                self._terminal_discord_failure = True
            elif ack.state is AckState.SENT:
                self._managed_status = not is_clear
        self._status_acks = pending

    def _has_pending_update(self) -> bool:
        return any(not is_clear and not ack.done for ack, is_clear in self._status_acks)

    def run(self, *, stop_event: threading.Event | None = None) -> None:
        stop = stop_event or threading.Event()
        next_poll_at = self.clock()
        last_polled = PlaybackSnapshot(PlaybackState.IDLE, observed_at=self.clock())
        try:
            while not stop.is_set():
                now = self.clock()
                self._record_acknowledgements()
                if now >= next_poll_at:
                    polled = poll_playback(self.spotify, clock=self.clock)
                    lyrics_ready_before_poll = False
                    if polled.item:
                        cached_before_poll = self.cache.peek(polled.item.identity)
                        lyrics_ready_before_poll = bool(
                            cached_before_poll
                            and cached_before_poll.state is CacheState.READY
                            and (
                                cached_before_poll.completed_at is None
                                or cached_before_poll.completed_at < polled.observed_at
                            )
                        )
                    if (
                        polled.item and not polled.progress_valid and self._current
                        and self._current.identity == polled.identity
                    ):
                        polled = PlaybackSnapshot(
                            polled.state, item=polled.item, progress_s=self.playback_clock.progress(),
                            observed_at=polled.observed_at, progress_valid=False, position_usable=True,
                        )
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
                    if polled.state is PlaybackState.IDLE and (self._managed_status or self._has_pending_update()) and not self._idle_clear_pending:
                        self._last_ack = self._submit_clear()
                        self._idle_clear_pending = True
                    if polled.state is PlaybackState.IDLE and self._idle_clear_pending:
                        if self._last_ack and self._last_ack.done:
                            if self._last_ack.state is AckState.SENT:
                                self._managed_status = False
                                self._idle_clear_pending = False
                            elif not self._terminal_discord_failure:
                                self._last_ack = self._submit_clear()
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
                        if (
                            lyrics_ready_before_poll
                            and entry and entry.state is CacheState.READY
                            and polled.progress_valid
                        ):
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
                    if (entry and entry.state is CacheState.READY
                            and self._lyrics_verified_identity != active.item.identity
                            and not active.position_usable):
                        self._lyrics_verification_requested_identity = active.item.identity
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
                        mood_emoji(result, text=lyric),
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
        deadline = time.monotonic() + 5.0
        self._record_acknowledgements()
        if self._managed_status or self._has_pending_update():
            try:
                ack = self._submit_clear()
                ack.wait(max(0.0, deadline - time.monotonic()))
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

    cache_path = oauth_cache_path(config)

    class SecureCacheFileHandler(CacheFileHandler):
        def save_token_to_cache(self, token_info: dict[str, Any]) -> None:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=".oauth-", dir=cache_path.parent)
            temp = Path(name)
            try:
                restrict_file_permissions(temp)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(token_info, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, cache_path)
                restrict_file_permissions(cache_path)
            except Exception:
                temp.unlink(missing_ok=True)
                raise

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
    root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
    legacy_path = root / "config.json"
    try:
        migrate_legacy_location(legacy_path, path)
        config = load_config(path)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Configuration error: {exc}")
        print("Open Settings to repair the configuration; your next save will replace the invalid file.")
        config = default_config()
    while True:
        try:
            choice = main_menu()
        except (KeyboardInterrupt, EOFError):
            print("\nStopped.")
            return 0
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
                log.error("Monitor stopped after %s", type(exc).__name__)
                print(f"Monitor error: {type(exc).__name__}. See the application log.")
                time.sleep(2)
        elif choice == "2":
            try:
                edited = settings_menu(config)
            except (KeyboardInterrupt, EOFError):
                print("\nSettings edit cancelled.")
                continue
            except RuntimeError as exc:
                print(f"Settings input unavailable: {exc}")
                continue
            try:
                config = _save(path, edited)
                print(f"Saved to {path}")
            except (ConfigError, OSError) as exc:
                config = edited
                print(f"Could not save settings: {exc}")
                time.sleep(2)
        elif choice == "3":
            return 0
        else:
            print("Invalid choice.")
            time.sleep(1)
