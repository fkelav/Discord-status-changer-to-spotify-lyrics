from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum
from typing import Generic, TypeVar

T = TypeVar("T")


class BoundedExecutor:
    def __init__(self, max_workers: int, max_pending: int, *, thread_name_prefix: str) -> None:
        if max_workers < 1 or max_pending < 0:
            raise ValueError("invalid executor bounds")
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        self._slots = threading.BoundedSemaphore(max_workers + max_pending)
        self._closed = False
        self._lock = threading.Lock()

    def submit(self, fn: Callable[..., T], /, *args: object, **kwargs: object) -> Future[T]:
        with self._lock:
            if self._closed:
                raise RuntimeError("executor is shut down")
        if not self._slots.acquire(blocking=False):
            raise RuntimeError("executor queue is full")
        try:
            future = self._executor.submit(fn, *args, **kwargs)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _future: self._slots.release())
        return future

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = True) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)


class CacheState(StrEnum):
    FETCHING = "FETCHING"
    READY = "READY"
    MISS = "MISS"


class TransientJobError(RuntimeError):
    pass


@dataclass(slots=True)
class CacheEntry(Generic[T]):
    state: CacheState
    value: T | None = None
    expires_at: float | None = None
    future: Future[T | None] | None = None
    completed_at: float | None = None


class LyricsCache(Generic[T]):
    def __init__(
        self,
        executor: BoundedExecutor,
        *,
        max_size: int = 128,
        negative_ttl: float = 300.0,
        retry_delay: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.executor = executor
        self.max_size = max_size
        self.negative_ttl = negative_ttl
        self.retry_delay = retry_delay
        self.clock = clock
        self.sleeper = sleeper
        self._entries: OrderedDict[str, CacheEntry[T]] = OrderedDict()
        self._lock = threading.RLock()

    def _trim(self) -> None:
        while len(self._entries) > self.max_size:
            key, entry = next(iter(self._entries.items()))
            if entry.state is CacheState.FETCHING:
                self._entries.move_to_end(key)
                if all(item.state is CacheState.FETCHING for item in self._entries.values()):
                    break
                continue
            self._entries.popitem(last=False)

    def peek(self, key: str) -> CacheEntry[T] | None:
        with self._lock:
            entry = self._entries.get(key)
            if (
                entry
                and entry.state is CacheState.MISS
                and entry.expires_at is not None
                and self.clock() >= entry.expires_at
            ):
                del self._entries[key]
                return None
            if entry:
                self._entries.move_to_end(key)
            return entry

    def get_or_submit(self, key: str, fetch: Callable[[], T | None]) -> CacheEntry[T]:
        existing = self.peek(key)
        if existing:
            return existing
        with self._lock:
            existing = self._entries.get(key)
            if existing:
                return existing

            def retrieve() -> T | None:
                try:
                    first = fetch()
                    if first is not None:
                        return first
                except Exception:
                    first = None
                self.sleeper(self.retry_delay)
                try:
                    return fetch()
                except Exception as exc:
                    raise TransientJobError() from exc

            future = self.executor.submit(retrieve)
            entry = CacheEntry[T](CacheState.FETCHING, future=future)
            self._entries[key] = entry
            self._trim()

            def finish(done: Future[T | None]) -> None:
                try:
                    value = done.result()
                except BaseException as exc:
                    value = None
                    transient = isinstance(exc, TransientJobError)
                else:
                    transient = False
                with self._lock:
                    current = self._entries.get(key)
                    if current is not entry:
                        return
                    if value is None:
                        entry.state = CacheState.MISS
                        entry.expires_at = self.clock() + (self.retry_delay if transient else self.negative_ttl)
                    else:
                        entry.state = CacheState.READY
                        entry.value = value
                    entry.completed_at = self.clock()
                    entry.future = None
                    self._entries.move_to_end(key)
                    self._trim()

            future.add_done_callback(finish)
            return entry

    def clear(self) -> None:
        with self._lock:
            for entry in tuple(self._entries.values()):
                if entry.future:
                    entry.future.cancel()
            self._entries.clear()


class OncePerKey:
    def __init__(self, max_size: int = 256) -> None:
        self._keys: OrderedDict[str, None] = OrderedDict()
        self.max_size = max_size
        self._lock = threading.Lock()

    def claim(self, key: str) -> bool:
        with self._lock:
            if key in self._keys:
                self._keys.move_to_end(key)
                return False
            self._keys[key] = None
            while len(self._keys) > self.max_size:
                self._keys.popitem(last=False)
            return True

    def release(self, key: str) -> None:
        with self._lock:
            self._keys.pop(key, None)
