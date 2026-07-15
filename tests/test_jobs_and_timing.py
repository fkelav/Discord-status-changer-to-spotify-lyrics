import threading
import time

import pytest

from spotify_lyrics_status.jobs import BoundedExecutor, CacheState, LyricsCache
from spotify_lyrics_status.playback import advance_deadline, next_loop_delay


def test_no_lyrics_loop_is_not_ten_hz_and_overdue_deadline_advances():
    assert next_loop_delay(now=10, next_poll_at=15, next_lyric_at=None) == 1.0
    assert next_loop_delay(now=15, next_poll_at=15, next_lyric_at=None) == 1.0
    assert advance_deadline(5, 5, 16) == 20


def test_bounded_executor_rejects_overflow_and_cancels_pending():
    gate = threading.Event()
    executor = BoundedExecutor(1, 1, thread_name_prefix="test")
    first = executor.submit(gate.wait, 2)
    second = executor.submit(lambda: 2)
    with pytest.raises(RuntimeError, match="full"):
        executor.submit(lambda: 3)
    executor.shutdown(wait=False, cancel_futures=True)
    gate.set()
    assert second.cancelled()
    first.result(2)


def test_cache_deduplicates_retries_once_and_expires_negative_result():
    now = [0.0]
    sleeps = []
    calls = []
    executor = BoundedExecutor(1, 2, thread_name_prefix="cache")
    cache = LyricsCache(
        executor,
        max_size=2,
        negative_ttl=300,
        retry_delay=2,
        clock=lambda: now[0],
        sleeper=sleeps.append,
    )

    def miss():
        calls.append(1)
        return None

    first = cache.get_or_submit("song", miss)
    duplicate = cache.get_or_submit("song", miss)
    assert first is duplicate
    deadline = time.monotonic() + 1
    while first.state is CacheState.FETCHING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert first.state is CacheState.MISS
    assert len(calls) == 2 and sleeps == [2]
    assert cache.peek("song") is first
    now[0] = 301
    assert cache.peek("song") is None
    executor.shutdown()


def test_cache_retries_after_exception_then_becomes_ready():
    executor = BoundedExecutor(1, 1, thread_name_prefix="cache")
    values = [RuntimeError("first"), "lyrics"]

    def fetch():
        value = values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    cache = LyricsCache(executor, retry_delay=0, sleeper=lambda _delay: None)
    entry = cache.get_or_submit("song", fetch)
    deadline = time.monotonic() + 1
    while entry.state is CacheState.FETCHING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert entry.state is CacheState.READY and entry.value == "lyrics"
    executor.shutdown()
