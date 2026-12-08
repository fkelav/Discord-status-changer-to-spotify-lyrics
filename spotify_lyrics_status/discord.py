from __future__ import annotations

import hashlib
import itertools
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

import requests

log = logging.getLogger(__name__)
DISCORD_SETTINGS_URL = "https://discord.com/api/v9/users/@me/settings"


class AckState(StrEnum):
    QUEUED = "QUEUED"
    SENT = "SENT"
    FAILED = "FAILED"


@dataclass(slots=True)
class Acknowledgement:
    request_id: int
    state: AckState = AckState.QUEUED
    status_code: int | None = None
    reason: str | None = None
    rate_limited: bool = False
    _event: threading.Event = field(default_factory=threading.Event, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def wait(self, timeout: float | None = None) -> AckState:
        self._event.wait(timeout)
        return self.state

    @property
    def done(self) -> bool:
        return self._event.is_set()

    def _finish(self, state: AckState, *, status_code: int | None = None, reason: str | None = None) -> None:
        with self._lock:
            if self._event.is_set():
                return
            self.state = state
            self.status_code = status_code
            self.reason = reason
            self._event.set()


@dataclass(slots=True)
class _Request:
    request_id: int
    token: str = field(repr=False)
    text: str | None = field(repr=False)
    emoji: str = "🎵"
    clear: bool = False
    conditional_clear: bool = False
    ack: Acknowledgement = field(default=None)  # type: ignore[assignment]
    deadline: float = 0.0


class DiscordDelivery:
    """Single-writer, latest-update-wins Discord custom-status delivery."""

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        max_attempts: int = 4,
        max_backoff: float = 8.0,
        request_timeout: tuple[float, float] = (3.05, 5.0),
        status_deadline: float = 8.0,
    ) -> None:
        self._owns_session = session is None
        self.session = session or requests.Session()
        self.clock = clock
        self.sleeper = sleeper
        self.max_attempts = max(1, max_attempts)
        self.max_backoff = max_backoff
        self.request_timeout = request_timeout
        self.status_deadline = status_deadline
        self._ids = itertools.count(1)
        self._pending: deque[_Request] = deque()
        self._condition = threading.Condition()
        self._stop = False
        self._wake = threading.Event()
        self._session_closed = False
        self._cooldown_until = 0.0
        self._owned_status_tokens: set[str] = set()
        self._terminal_tokens: set[str] = set()
        self._worker: threading.Thread | None = None
        self._monitor: threading.Thread | None = None
        self._start_threads()

    def _start_threads(self) -> None:
        with self._condition:
            self._ensure_worker_locked()
            if self._monitor is None or not self._monitor.is_alive():
                self._monitor = threading.Thread(target=self._monitor_loop, name="discord-monitor", daemon=True)
                self._monitor.start()

    def _ensure_worker_locked(self) -> None:
        if self._stop:
            return
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._worker_loop, name="discord-delivery", daemon=True)
            self._worker.start()

    def _monitor_loop(self) -> None:
        with self._condition:
            while not self._stop:
                self._ensure_worker_locked()
                self._condition.wait(timeout=0.5)

    def submit(self, token: str, text: str, emoji: str = "🎵") -> Acknowledgement:
        return self._enqueue(
            token=token,
            text=text,
            emoji=emoji,
            clear=False,
            deadline=self.clock() + self.status_deadline,
        )

    def clear(self, token: str, *, timeout: float = 15.0) -> Acknowledgement:
        deadline = self.clock() + timeout
        ack = self.submit_clear(token)
        ack.wait(max(0.0, deadline - self.clock()))
        if not ack.done:
            ack._finish(AckState.FAILED, reason="clear acknowledgement timed out")
        return ack

    def submit_clear(self, token: str) -> Acknowledgement:
        return self._enqueue(token=token, text=None, emoji="", clear=True,
                             deadline=self.clock() + self.status_deadline)

    def submit_owned_clear(self, token: str) -> Acknowledgement:
        return self._enqueue(token=token, text=None, emoji="", clear=True, conditional_clear=True,
                             deadline=self.clock() + self.status_deadline)

    def _enqueue(
        self, *, token: str, text: str | None, emoji: str, clear: bool,
        conditional_clear: bool = False, deadline: float
    ) -> Acknowledgement:
        with self._condition:
            if self._stop:
                raise RuntimeError("Discord delivery is shut down")
            self._ensure_worker_locked()
            request_id = next(self._ids)
            ack = Acknowledgement(request_id)
            request = _Request(request_id, token, text, emoji, clear, conditional_clear, ack, deadline)
            retained: deque[_Request] = deque()
            while self._pending:
                pending = self._pending.popleft()
                if clear or not pending.clear:
                    pending.ack._finish(AckState.FAILED, reason="superseded by a newer request")
                else:
                    retained.append(pending)
            self._pending = retained
            if clear:
                self._pending.appendleft(request)
            else:
                self._pending.append(request)
            self._condition.notify_all()
            return ack

    @staticmethod
    def _retry_after(response: requests.Response) -> float | None:
        value: object = None
        try:
            payload = response.json()
            if isinstance(payload, dict):
                value = payload.get("retry_after")
        except (ValueError, requests.RequestException):
            value = None
        if value is None:
            value = response.headers.get("Retry-After")
        try:
            parsed = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) and 0 <= parsed <= 60 else None

    def _send(self, request: _Request) -> None:
        token_key = hashlib.sha256(request.token.encode("utf-8")).hexdigest()
        if token_key in self._terminal_tokens:
            request.ack._finish(AckState.FAILED, status_code=401, reason="automatic updates suppressed after HTTP 401/403")
            return
        if request.clear and request.conditional_clear and token_key not in self._owned_status_tokens:
            request.ack._finish(AckState.SENT, reason="no app-managed status to clear")
            return
        payload: dict[str, object] = {"custom_status": None} if request.clear else {
            "custom_status": {"text": (request.text or "")[:128], "emoji_name": request.emoji}
        }
        headers = {"Authorization": request.token, "Content-Type": "application/json"}
        while self.clock() < self._cooldown_until:
            wait = self._cooldown_until - self.clock()
            wait = min(wait, max(0.0, request.deadline - self.clock()))
            if wait <= 0:
                request.ack._finish(AckState.FAILED, reason="request deadline exceeded")
                return
            if self.sleeper is time.sleep:
                self._wake.wait(wait)
            else:
                self.sleeper(wait)
            if self._stop:
                request.ack._finish(AckState.FAILED, reason="delivery shutting down")
                return
            if self.clock() >= request.deadline:
                request.ack._finish(AckState.FAILED, reason="request deadline exceeded")
                return
        for attempt in range(self.max_attempts):
            remaining = request.deadline - self.clock()
            if remaining <= 0:
                request.ack._finish(AckState.FAILED, reason="request deadline exceeded")
                return
            try:
                response = self.session.patch(
                    DISCORD_SETTINGS_URL,
                    json=payload,
                    headers=headers,
                    timeout=max(0.05, min(max(self.request_timeout), remaining)),
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt + 1 >= self.max_attempts:
                    request.ack._finish(AckState.FAILED, reason=type(exc).__name__)
                    return
                if not self._wait_before_retry(min(self.max_backoff, 0.5 * (2**attempt)), request.deadline):
                    request.ack._finish(AckState.FAILED, reason="request deadline exceeded")
                    return
                continue
            except requests.RequestException as exc:
                request.ack._finish(AckState.FAILED, reason=type(exc).__name__)
                return
            status = response.status_code
            if 200 <= status < 300:
                if request.clear:
                    self._owned_status_tokens.discard(token_key)
                else:
                    self._owned_status_tokens.add(token_key)
                request.ack._finish(AckState.SENT, status_code=status)
                return
            if status in {401, 403}:
                self._terminal_tokens.add(token_key)
                log.warning("Discord request %s rejected with HTTP %s", request.request_id, status)
                request.ack._finish(AckState.FAILED, status_code=status, reason=f"HTTP {status}")
                return
            if status == 429:
                request.ack.rate_limited = True
                delay = self._retry_after(response)
                if delay is None:
                    delay = min(self.max_backoff, 0.5 * (2**attempt))
                self._cooldown_until = max(self._cooldown_until, self.clock() + delay)
                if attempt + 1 >= self.max_attempts:
                    request.ack._finish(AckState.FAILED, status_code=status, reason="rate limit retry exhausted")
                    return
                if not self._wait_before_retry(delay, request.deadline):
                    request.ack._finish(AckState.FAILED, status_code=status, reason="request deadline exceeded")
                    return
                continue
            if 500 <= status < 600 and attempt + 1 < self.max_attempts:
                if not self._wait_before_retry(min(self.max_backoff, 0.5 * (2**attempt)), request.deadline):
                    request.ack._finish(AckState.FAILED, status_code=status, reason="request deadline exceeded")
                    return
                continue
            log.warning("Discord request %s failed with HTTP %s", request.request_id, status)
            request.ack._finish(AckState.FAILED, status_code=status, reason=f"HTTP {status}")
            return
        request.ack._finish(AckState.FAILED, reason="retry exhausted")

    def _wait_before_retry(self, delay: float, deadline: float) -> bool:
        if delay <= 0:
            return not self._stop and self.clock() < deadline
        remaining = max(0.0, min(delay, deadline - self.clock()))
        if remaining <= 0:
            return False
        if self.sleeper is time.sleep:
            self._wake.wait(remaining)
        else:
            self.sleeper(remaining)
        return not self._stop and self.clock() < deadline

    def _worker_loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending or self._stop)
                if self._stop and not self._pending:
                    return
                request = self._pending.popleft()
            try:
                self._send(request)
            except BaseException as exc:
                log.error("Discord worker recovered from %s", type(exc).__name__)
                request.ack._finish(AckState.FAILED, reason=f"worker {type(exc).__name__}")

    def shutdown(self, *, timeout: float = 5.0) -> bool:
        with self._condition:
            self._stop = True
            self._wake.set()
            while self._pending:
                self._pending.popleft().ack._finish(AckState.FAILED, reason="delivery shutting down")
            self._condition.notify_all()
        deadline = self.clock() + timeout
        current = threading.current_thread()
        for thread in (self._worker, self._monitor):
            if thread and thread is not current:
                thread.join(max(0.0, deadline - self.clock()))
        stopped = all(thread is None or not thread.is_alive() for thread in (self._worker, self._monitor))
        if self._owns_session and not self._session_closed:
            self.session.close()
            self._session_closed = True
        return stopped
