import threading

import pytest
import requests

from spotify_lyrics_status.discord import AckState, DiscordDelivery


class Response:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class SequenceSession:
    def __init__(self, *values):
        self.values = list(values)
        self.calls = []

    def patch(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def finish(delivery, ack):
    assert ack.wait(2) is not AckState.QUEUED
    assert delivery.shutdown()


@pytest.mark.parametrize("status", [200, 204, 299])
def test_any_2xx_is_success(status):
    delivery = DiscordDelivery(session=SequenceSession(Response(status)))
    ack = delivery.submit("secret-token", "private lyric")
    finish(delivery, ack)
    assert ack.state is AckState.SENT
    assert ack.status_code == status


@pytest.mark.parametrize("status", [401, 403])
def test_auth_and_permission_fail_without_retry(status, caplog):
    session = SequenceSession(Response(status))
    delivery = DiscordDelivery(session=session)
    ack = delivery.submit("secret-token", "private lyric")
    finish(delivery, ack)
    assert ack.state is AckState.FAILED
    assert len(session.calls) == 1
    assert "secret-token" not in caplog.text
    assert "private lyric" not in caplog.text


def test_rate_limit_uses_valid_retry_after():
    sleeps = []
    session = SequenceSession(Response(429, {"retry_after": 1.25}), Response(204))
    delivery = DiscordDelivery(session=session, sleeper=sleeps.append)
    ack = delivery.submit("token", "line")
    finish(delivery, ack)
    assert ack.state is AckState.SENT
    assert ack.rate_limited
    assert sleeps == [1.25]


def test_zero_retry_after_retries_immediately():
    session = SequenceSession(Response(429, {"retry_after": 0}), Response(204))
    delivery = DiscordDelivery(session=session, sleeper=lambda delay: pytest.fail(f"unexpected sleep {delay}"))
    ack = delivery.submit("token", "line")
    finish(delivery, ack)
    assert ack.state is AckState.SENT
    assert len(session.calls) == 2


@pytest.mark.parametrize("value", ["oops", None, -1, float("inf")])
def test_malformed_rate_limit_falls_back_to_bounded_backoff(value):
    sleeps = []
    session = SequenceSession(Response(429, {"retry_after": value}), Response(200))
    delivery = DiscordDelivery(session=session, sleeper=sleeps.append, max_backoff=1)
    ack = delivery.submit("token", "line")
    finish(delivery, ack)
    assert ack.state is AckState.SENT
    assert sleeps == [0.5]


@pytest.mark.parametrize("error", [requests.Timeout(), requests.ConnectionError()])
def test_timeout_and_connection_failure_retry(error):
    session = SequenceSession(error, Response(200))
    delivery = DiscordDelivery(session=session, sleeper=lambda _delay: None)
    ack = delivery.submit("token", "line")
    finish(delivery, ack)
    assert ack.state is AckState.SENT
    assert len(session.calls) == 2


def test_unexpected_worker_exception_is_acknowledged_and_worker_survives():
    delivery = DiscordDelivery(session=SequenceSession(Response(200)))
    original = delivery._send
    calls = [0]

    def explode_once(request):
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("boom")
        return original(request)

    delivery._send = explode_once
    failed = delivery.submit("token", "one")
    assert failed.wait(2) is AckState.FAILED
    sent = delivery.submit("token", "two")
    finish(delivery, sent)
    assert sent.state is AckState.SENT


class BlockingSession:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.payloads = []

    def patch(self, _url, **kwargs):
        self.payloads.append(kwargs["json"])
        if len(self.payloads) == 1:
            self.started.set()
            assert self.release.wait(2)
        return Response(200)


def test_latest_pending_update_wins():
    session = BlockingSession()
    delivery = DiscordDelivery(session=session)
    first = delivery.submit("token", "one")
    assert session.started.wait(1)
    second = delivery.submit("token", "two")
    third = delivery.submit("token", "three")
    assert second.wait(1) is AckState.FAILED
    session.release.set()
    assert first.wait(2) is AckState.SENT
    assert third.wait(2) is AckState.SENT
    delivery.shutdown()
    assert [payload["custom_status"]["text"] for payload in session.payloads] == ["one", "three"]


def test_clear_is_serialized_and_acknowledged_after_inflight_update():
    session = BlockingSession()
    delivery = DiscordDelivery(session=session)
    update = delivery.submit("token", "one")
    assert session.started.wait(1)
    result = []
    thread = threading.Thread(target=lambda: result.append(delivery.clear("token", timeout=2)))
    thread.start()
    session.release.set()
    thread.join(2)
    assert update.state is AckState.SENT
    assert result[0].state is AckState.SENT
    assert session.payloads[-1] == {"custom_status": None}
    delivery.shutdown()


def test_conditional_clear_skips_status_not_managed_by_this_session():
    session = SequenceSession()
    delivery = DiscordDelivery(session=session)
    ack = delivery.submit_owned_clear("token")
    assert ack.wait(1) is AckState.SENT
    assert session.calls == []
    delivery.shutdown()


def test_conditional_clear_follows_successful_inflight_write():
    session = BlockingSession()
    delivery = DiscordDelivery(session=session)
    update = delivery.submit("token", "owned")
    assert session.started.wait(1)
    clear = delivery.submit_owned_clear("token")
    session.release.set()
    assert update.wait(2) is AckState.SENT
    assert clear.wait(2) is AckState.SENT
    assert session.payloads == [
        {"custom_status": {"text": "owned", "emoji_name": "🎵"}},
        {"custom_status": None},
    ]
    delivery.shutdown()


def test_conditional_clear_skips_failed_write():
    session = SequenceSession(Response(400))
    delivery = DiscordDelivery(session=session)
    update = delivery.submit("token", "not-owned")
    assert update.wait(1) is AckState.FAILED
    clear = delivery.submit_owned_clear("token")
    assert clear.wait(1) is AckState.SENT
    assert len(session.calls) == 1
    delivery.shutdown()


def test_terminal_auth_failure_suppresses_already_pending_request():
    session = BlockingSession()
    def reject(_url, **kwargs):
        session.payloads.append(kwargs["json"])
        return Response(401 if len(session.payloads) == 1 else 204)
    session.patch = reject
    delivery = DiscordDelivery(session=session)
    first = delivery.submit("token", "one")
    second = delivery.submit("token", "two")
    assert first.wait(1) is AckState.FAILED
    assert second.wait(1) is AckState.FAILED
    assert len(session.payloads) <= 1
    delivery.shutdown()


def test_internally_owned_session_is_closed(monkeypatch):
    session = SequenceSession()
    session.closed = False
    session.close = lambda: setattr(session, "closed", True)
    monkeypatch.setattr("spotify_lyrics_status.discord.requests.Session", lambda: session)
    delivery = DiscordDelivery()
    assert delivery.shutdown(timeout=1)
    assert session.closed


def test_status_retries_stop_at_total_deadline():
    now = [0.0]
    session = SequenceSession(*[requests.Timeout() for _ in range(4)])

    def advance(delay):
        now[0] += delay

    delivery = DiscordDelivery(
        session=session,
        clock=lambda: now[0],
        sleeper=advance,
        status_deadline=0.75,
        max_attempts=4,
    )
    ack = delivery.submit("token", "status")
    assert ack.wait(1) is AckState.FAILED
    assert len(session.calls) == 2
    assert ack.reason == "request deadline exceeded"
    delivery.shutdown()
