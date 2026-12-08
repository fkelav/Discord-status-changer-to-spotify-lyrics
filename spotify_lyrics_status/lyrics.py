from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any

import requests

from .models import PlaybackItem

log = logging.getLogger(__name__)
LRC_TIMESTAMP = re.compile(r"\[(\d+):(\d{1,2})(?:[.:](\d{1,3}))?\]")
LRC_OFFSET = re.compile(r"^\s*\[offset\s*:\s*([+-]?\d+)\s*\]\s*$", re.IGNORECASE)
LRC_METADATA = re.compile(r"^\s*\[(ar|al|ti|au|by|length|re|ve)\s*:.*\]\s*$", re.IGNORECASE)
WORD = re.compile(r"[^\w]+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class LyricsResult:
    synced: tuple[tuple[float, str], ...] = ()
    plain_text: str | None = None
    source: str = "none"

    @property
    def has_content(self) -> bool:
        return bool(self.synced or self.plain_text)


def parse_lrc(text: str) -> list[tuple[float, str]]:
    offset_ms = 0
    for raw in text.splitlines():
        match = LRC_OFFSET.match(raw)
        if match:
            offset_ms = int(match.group(1))
    output: list[tuple[float, int, str]] = []
    ordinal = 0
    for raw in text.splitlines():
        if LRC_OFFSET.match(raw) or LRC_METADATA.match(raw):
            continue
        matches = list(LRC_TIMESTAMP.finditer(raw))
        if not matches:
            continue
        lyric = LRC_TIMESTAMP.sub("", raw).strip()
        for match in matches:
            minutes, seconds = int(match.group(1)), int(match.group(2))
            fraction_text = match.group(3)
            fraction = int(fraction_text) / (10 ** len(fraction_text)) if fraction_text else 0.0
            timestamp = max(0.0, minutes * 60 + seconds + fraction + offset_ms / 1000.0)
            output.append((timestamp, ordinal, lyric))
            ordinal += 1
    output.sort(key=lambda entry: (entry[0], entry[1]))
    return [(timestamp, lyric) for timestamp, _ordinal, lyric in output]


def time_plain_lyrics(text: str, duration_s: float) -> list[tuple[float, str]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    usable_duration = max(float(duration_s), float(len(lines)))
    step = usable_duration / len(lines)
    return [(index * step, line) for index, line in enumerate(lines)]


def line_index_at(lines: list[tuple[float, str]] | tuple[tuple[float, str], ...], progress_s: float) -> int:
    low, high = 0, len(lines)
    while low < high:
        middle = (low + high) // 2
        if lines[middle][0] <= progress_s:
            low = middle + 1
        else:
            high = middle
    return low - 1


def normalize(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value).casefold()
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(WORD.sub(" ", folded).split())


def _similarity(expected: str, actual: str) -> float:
    left, right = set(normalize(expected).split()), set(normalize(actual).split())
    if not left and not right:
        return 1.0
    return len(left & right) / max(len(left | right), 1)


def _metadata_similarity(expected: str, actual: str, *, qualifiers: frozenset[str]) -> float:
    def cleaned(value: str) -> str:
        tokens = normalize(value).split()
        return " ".join(token for token in tokens if token not in qualifiers and not token.isdigit())

    return _similarity(cleaned(expected), cleaned(actual))


def score_lrclib_candidate(item: PlaybackItem, candidate: dict[str, Any]) -> float:
    title = str(candidate.get("trackName") or "")
    artist = str(candidate.get("artistName") or "")
    score = 0.48 * _similarity(item.title, title) + 0.42 * _similarity(item.artist, artist)
    duration = candidate.get("duration")
    if isinstance(duration, (int, float)) and item.duration_s > 0:
        delta = abs(float(duration) - item.duration_s)
        score += 0.10 * max(0.0, 1.0 - delta / max(15.0, item.duration_s * 0.1))
    return score


def is_lrclib_candidate_match(item: PlaybackItem, candidate: dict[str, Any]) -> bool:
    """Require title and artist to match independently; duration may only disqualify."""
    title_similarity = _metadata_similarity(
        item.title,
        str(candidate.get("trackName") or ""),
        qualifiers=frozenset({"remaster", "remastered", "version", "edit", "mix", "live"}),
    )
    artist_similarity = _metadata_similarity(
        item.artist,
        str(candidate.get("artistName") or ""),
        qualifiers=frozenset({"official", "audio"}),
    )
    if title_similarity < 0.5 or artist_similarity < 0.5:
        return False
    duration = candidate.get("duration")
    if isinstance(duration, (int, float)) and item.duration_s > 0:
        tolerance = max(15.0, item.duration_s * 0.1)
        if abs(float(duration) - item.duration_s) > tolerance:
            return False
    return True


class TransientLyricsProviderError(RuntimeError):
    """A provider failed temporarily, so the cache should retry instead of storing a miss."""


class LyricsProvider:
    def __init__(
        self,
        session: requests.Session | None = None,
        *,
        timeout: tuple[float, float] = (3.05, 8.0),
        fallback_timeout: float = 10.0,
    ) -> None:
        self._owns_session = session is None
        self.session = session or requests.Session()
        self.timeout = timeout
        self.fallback_timeout = fallback_timeout
        self._cancel = threading.Event()
        self._fallback_slot = threading.BoundedSemaphore(1)
        self.session.headers.setdefault("User-Agent", "SpotifyDiscordStatus/2.0")

    def _lrclib_candidates(self, item: PlaybackItem) -> tuple[list[dict[str, Any]], bool]:
        attempts: list[tuple[str, tuple[tuple[str, str], ...]]] = [
            (
                "https://lrclib.net/api/get",
                tuple(sorted({
                    "artist_name": item.artist,
                    "track_name": item.title,
                    "duration": str(round(item.duration_s)),
                }.items())),
            ),
            (
                "https://lrclib.net/api/search",
                tuple(sorted({"artist_name": item.artist, "track_name": item.title}.items())),
            ),
            (
                "https://lrclib.net/api/search",
                tuple(sorted({"q": f"{item.artist} {item.title}"}.items())),
            ),
        ]
        seen_attempts: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
        seen_candidates: set[str] = set()
        candidates: list[dict[str, Any]] = []
        definitive_response = False
        transient_failure = False
        for url, frozen_params in attempts:
            attempt = (url, frozen_params)
            if attempt in seen_attempts:
                continue
            seen_attempts.add(attempt)
            try:
                response = self.session.get(url, params=dict(frozen_params), timeout=self.timeout)
                if response.status_code == 429 or response.status_code >= 500:
                    transient_failure = True
                    log.warning("LrcLib request failed transiently with HTTP %s", response.status_code)
                    continue
                definitive_response = True
                if response.status_code != 200:
                    continue
                payload = response.json()
            except requests.RequestException as exc:
                transient_failure = True
                log.warning("LrcLib request failed transiently: %s", type(exc).__name__)
                continue
            except ValueError:
                definitive_response = True
                log.info("LrcLib returned an unreadable response")
                continue
            values = payload if isinstance(payload, list) else [payload]
            for candidate in values:
                if not isinstance(candidate, dict):
                    continue
                signature = str(candidate.get("id") or (
                    normalize(str(candidate.get("artistName") or "")),
                    normalize(str(candidate.get("trackName") or "")),
                    candidate.get("duration"),
                ))
                if signature in seen_candidates:
                    continue
                seen_candidates.add(signature)
                if candidate.get("syncedLyrics") or candidate.get("plainLyrics"):
                    candidates.append(candidate)
            if any(
                candidate.get("syncedLyrics") and is_lrclib_candidate_match(item, candidate)
                for candidate in candidates
            ):
                # The exact lookup is first, so a verified synchronized match is
                # already sufficient. Avoid delaying uncached songs behind two
                # broader network searches that cannot improve startup timing.
                return candidates, False
        return candidates, transient_failure and not definitive_response

    def _syncedlyrics_search(self, item: PlaybackItem) -> str | None:
        if self._cancel.is_set() or not self._fallback_slot.acquire(blocking=False):
            raise TransientLyricsProviderError("syncedlyrics fallback unavailable")
        def search() -> str | None:
            import syncedlyrics
            raw = syncedlyrics.search(f"{item.title} {item.artist}")
            return raw if isinstance(raw, str) else None
        future: Future[str | None] = Future()
        def run_fallback() -> None:
            try:
                future.set_result(search())
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                self._fallback_slot.release()
        threading.Thread(target=run_fallback, name="syncedlyrics-fallback", daemon=True).start()
        try:
            deadline = time.monotonic() + self.fallback_timeout
            while not future.done():
                if self._cancel.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
                    raise TransientLyricsProviderError("lyrics provider is closing")
                if time.monotonic() >= deadline:
                    raise FutureTimeout
            raw = future.result()
        except FutureTimeout:
            log.warning("syncedlyrics fallback exceeded its deadline")
            raise TransientLyricsProviderError("syncedlyrics deadline exceeded") from None
        except ImportError:
            log.info("syncedlyrics fallback is unavailable")
            return None
        except Exception as error:
            log.warning("syncedlyrics fallback failed transiently: %s", type(error).__name__)
            raise TransientLyricsProviderError(type(error).__name__) from None
        return raw

    def fetch(self, item: PlaybackItem) -> LyricsResult | None:
        if item.kind != "track" or item.is_local:
            return None
        candidates, lrclib_transient = self._lrclib_candidates(item)
        matches = [candidate for candidate in candidates if is_lrclib_candidate_match(item, candidate)]
        synced_matches = [
            (candidate, tuple(parse_lrc(candidate["syncedLyrics"])))
            for candidate in matches
            if isinstance(candidate.get("syncedLyrics"), str)
            and parse_lrc(candidate["syncedLyrics"])
        ]
        if synced_matches:
            best, synced = max(
                synced_matches,
                key=lambda pair: score_lrclib_candidate(item, pair[0]),
            )
            return LyricsResult(synced=synced, source="LrcLib")
        plain_matches = [candidate for candidate in matches if isinstance(candidate.get("plainLyrics"), str)
                         and candidate["plainLyrics"].strip()]
        if plain_matches:
            best = max(plain_matches, key=lambda candidate: score_lrclib_candidate(item, candidate))
            return LyricsResult(plain_text=best["plainLyrics"].strip(), source="LrcLib")
        raw = self._syncedlyrics_search(item)
        if isinstance(raw, str) and raw.strip():
            synced = tuple(parse_lrc(raw))
            if synced:
                return LyricsResult(synced=synced, source="syncedlyrics")
            return LyricsResult(plain_text=raw.strip(), source="syncedlyrics")
        if lrclib_transient:
            raise TransientLyricsProviderError("LrcLib temporarily unavailable")
        log.info("No lyrics provider had a matching result")
        return None

    def close(self) -> None:
        self._cancel.set()
        if self._owns_session:
            self.session.close()


MOOD_WORDS: dict[str, tuple[str, ...]] = {
    "happy": ("happy", "smile", "sunshine", "celebrate", "joy"),
    "sad": ("sad", "cry", "lonely", "tears", "goodbye"),
    "angry": ("angry", "hate", "rage", "fight", "burn"),
    "romantic": ("love", "heart", "kiss", "darling", "forever"),
    "chill": ("dream", "breeze", "calm", "drift", "slow"),
    "hype": ("run", "jump", "loud", "power", "wild"),
}
MOOD_EMOJI = {
    "happy": ("✨", "😄", "☀️", "🥳"),
    "sad": ("💙", "😢", "🌧️", "🥀"),
    "angry": ("🔥", "😤", "💥", "⚔️"),
    "romantic": ("❤️", "💕", "💘", "🌹"),
    "chill": ("🌙", "😌", "🌊", "☁️"),
    "hype": ("⚡", "🚀", "🎉", "🙌"),
    "neutral": ("🎵", "🎶", "🎤", "🎧", "💫"),
}


def detect_mood(text: str | None) -> str | None:
    if not text:
        return None
    normalized = normalize(text)
    scores = {
        mood: sum(len(re.findall(rf"(?<!\w){re.escape(normalize(word))}(?!\w)", normalized)) for word in words)
        for mood, words in MOOD_WORDS.items()
    }
    best = max(scores, key=lambda mood: scores[mood])
    return best if scores[best] else None


def mood_emoji(
    result: LyricsResult | None,
    *,
    text: str | None = None,
    previous: str | None = None,
) -> str:
    if text is not None:
        mood = detect_mood(text)
        source = text
    elif result:
        source = result.plain_text or "\n".join(line for _, line in result.synced)
        mood = detect_mood(source)
    else:
        source = ""
        mood = None
    choices = MOOD_EMOJI[mood or "neutral"]
    offset = hashlib.blake2b(normalize(source).encode("utf-8"), digest_size=1).digest()[0]
    candidate = choices[offset % len(choices)]
    if candidate == previous:
        candidate = choices[(offset + 1) % len(choices)]
    return candidate
