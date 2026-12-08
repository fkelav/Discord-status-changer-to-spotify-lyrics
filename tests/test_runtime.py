import time

from spotify_lyrics_status.app import MonitorRuntime
from spotify_lyrics_status.discord import Acknowledgement, AckState
from spotify_lyrics_status.jobs import CacheEntry, CacheState
from spotify_lyrics_status.lyrics import LyricsProvider, LyricsResult


def track(item_id="one"):
    return {
        "id": item_id,
        "type": "track",
        "name": f"Song {item_id}",
        "artists": [{"name": "Artist"}],
        "duration_ms": 60_000,
        "album": {"images": []},
    }


class FakeSpotify:
    def __init__(self):
        self.polls = 0
        self.queue_calls = 0

    def current_playback(self, **_kwargs):
        self.polls += 1
        if self.polls == 1:
            return {"is_playing": True, "progress_ms": 0, "item": track()}
        return None

    def queue(self):
        self.queue_calls += 1
        return {"queue": [track("two")]}


class FakeSession:
    def close(self):
        pass


class FakeProvider:
    def __init__(self):
        self.session = FakeSession()
        self.items = []

    def fetch(self, item):
        self.items.append(item.identity)
        return LyricsResult(synced=((0.0, "line"),), plain_text="line", source="fake")


class FakeDiscord:
    def __init__(self):
        self.clears = 0
        self.shutdown_called = False
        self.updates = []

    @staticmethod
    def _sent(request_id):
        ack = Acknowledgement(request_id)
        ack._finish(AckState.SENT, status_code=200)
        return ack

    def submit(self, _token, text, _emoji):
        self.updates.append(text)
        return self._sent(1)

    def clear(self, _token, timeout=15):
        self.clears += 1
        return self._sent(100 + self.clears)

    def shutdown(self, timeout=5):
        self.shutdown_called = True
        return True


class RetryDiscord(FakeDiscord):
    def __init__(self):
        super().__init__()
        self.submissions = []

    def submit(self, _token, text, emoji):
        ack = Acknowledgement(len(self.submissions) + 1)
        self.submissions.append((text, emoji, ack))
        return ack


class FakeStop:
    def __init__(self, now):
        self.now = now

    def is_set(self):
        return self.now[0] >= 6

    def wait(self, delay):
        self.now[0] += delay
        return self.is_set()


class ReadyBetweenPollsCache:
    """Expose fetched lyrics only after the first poll's cache check."""

    def __init__(self):
        self.peeks = 0
        self.fetching = CacheEntry(CacheState.FETCHING)
        self.ready = CacheEntry(
            CacheState.READY,
            LyricsResult(synced=((0.0, "opening"), (10.0, "current")), source="fake"),
        )

    def get_or_submit(self, _key, _fetch):
        return self.fetching

    def peek(self, _key):
        self.peeks += 1
        return self.fetching if self.peeks == 1 else self.ready

    def clear(self):
        pass


class PositionSpotify(FakeSpotify):
    def current_playback(self, **_kwargs):
        self.polls += 1
        progress_ms = 0 if self.polls == 1 else 10_000
        return {"is_playing": True, "progress_ms": progress_ms, "item": track()}


class StopAfterFreshPosition:
    def __init__(self, spotify, discord):
        self.spotify = spotify
        self.discord = discord

    def is_set(self):
        return self.spotify.polls >= 2 and bool(self.discord.submissions)

    def wait(self, _delay):
        return self.is_set()


def test_runtime_clears_owned_status_on_idle_once(monkeypatch):
    now = [0.0]
    spotify = FakeSpotify()
    discord = FakeDiscord()
    monkeypatch.setattr("spotify_lyrics_status.app.render_status", lambda *_args, **_kwargs: None)
    runtime = MonitorRuntime(
        spotify,
        "token",
        clock=lambda: now[0],
        discord=discord,
        lyrics_provider=FakeProvider(),
    )
    class FetchingCache:
        entry = CacheEntry(CacheState.FETCHING)

        def get_or_submit(self, _key, _fetch):
            return self.entry

        def peek(self, _key):
            return self.entry

        def clear(self):
            pass

    runtime.cache = FetchingCache()
    runtime.run(stop_event=FakeStop(now))
    assert spotify.polls == 2
    assert discord.updates == ["♪ Song one — Artist"]
    assert discord.clears == 1
    assert discord.shutdown_called


def test_fetched_lyrics_get_fresh_position_before_first_display(monkeypatch):
    now = [0.0]
    spotify = PositionSpotify()
    discord = RetryDiscord()
    rendered = []
    monkeypatch.setattr(
        "spotify_lyrics_status.app.render_status",
        lambda *_args, **kwargs: rendered.append(kwargs.get("lyric")),
    )
    runtime = MonitorRuntime(
        spotify,
        "token",
        clock=lambda: now[0],
        discord=discord,
        lyrics_provider=FakeProvider(),
    )
    runtime.cache = ReadyBetweenPollsCache()

    runtime.run(stop_event=StopAfterFreshPosition(spotify, discord))

    assert spotify.polls == 2
    assert rendered == ["current"]
    assert discord.submissions[0][0] == "current"


def test_queue_prefetch_is_async_and_once_per_track():
    spotify = FakeSpotify()
    provider = FakeProvider()
    runtime = MonitorRuntime(spotify, "token", discord=FakeDiscord(), lyrics_provider=provider)
    current = type("Item", (), {"identity": "one"})()
    runtime._maybe_prefetch(current, 9.9)
    runtime._maybe_prefetch(current, 10.0)
    runtime._maybe_prefetch(current, 20.0)
    deadline = time.monotonic() + 2
    while spotify.queue_calls == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    runtime.close()
    assert spotify.queue_calls == 1


def test_identical_status_retries_after_failed_ack_but_is_bounded():
    now = [0.0]
    discord = RetryDiscord()
    runtime = MonitorRuntime(
        FakeSpotify(),
        "token",
        clock=lambda: now[0],
        discord=discord,
        lyrics_provider=FakeProvider(),
    )
    runtime._queue_status("same", "emoji")
    runtime._queue_status("same", "emoji")
    assert len(discord.submissions) == 1
    for retry_time in (1.0, 2.0):
        discord.submissions[-1][2]._finish(AckState.FAILED, reason="network")
        now[0] = retry_time
        runtime._queue_status("same", "emoji")
    discord.submissions[-1][2]._finish(AckState.FAILED, reason="network")
    now[0] = 3.0
    runtime._queue_status("same", "emoji")
    assert len(discord.submissions) == 3
    now[0] = 32.0
    runtime._queue_status("same", "emoji")
    assert len(discord.submissions) == 4
    runtime.close()


class ProviderResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class ProviderSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, params, timeout):
        self.calls.append((url, tuple(sorted(params.items()))))
        return ProviderResponse(self.responses.pop(0))


def test_lrclib_attempts_and_candidates_are_deduplicated():
    duplicate = {
        "id": 7,
        "trackName": "Song one",
        "artistName": "Artist",
        "duration": 60,
        "plainLyrics": "line",
    }
    session = ProviderSession([duplicate, [duplicate], [duplicate]])
    provider = LyricsProvider(session)
    item = type(
        "Item",
        (),
        {"title": "Song one", "artist": "Artist", "duration_s": 60, "kind": "track", "is_local": False},
    )()
    result = provider.fetch(item)
    assert result and result.plain_text == "line"
    assert len(session.calls) == len(set(session.calls)) == 3


def test_exact_synced_lrclib_match_skips_slower_broad_searches():
    exact = {
        "id": 8,
        "trackName": "Song one",
        "artistName": "Artist",
        "duration": 60,
        "syncedLyrics": "[00:00]line",
    }
    session = ProviderSession([exact])
    provider = LyricsProvider(session)
    item = type(
        "Item",
        (),
        {"title": "Song one", "artist": "Artist", "duration_s": 60, "kind": "track", "is_local": False},
    )()

    result = provider.fetch(item)

    assert result and result.synced == ((0.0, "line"),)
    assert len(session.calls) == 1
