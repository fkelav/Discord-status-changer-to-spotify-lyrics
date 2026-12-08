import pytest

from spotify_lyrics_status.models import PlaybackSnapshot, PlaybackState
from spotify_lyrics_status.playback import (
    PlaybackClock,
    PlaybackStateMachine,
    parse_item,
    poll_playback,
    snapshot_from_payload,
)


def item(item_id="track-1", name="Song"):
    return {
        "id": item_id,
        "type": "track",
        "name": name,
        "duration_ms": 120_000,
        "artists": [{"name": "Artist"}],
        "album": {"images": []},
    }


def payload(*, playing=True, item_id="track-1", progress=10_000):
    return {"is_playing": playing, "item": item(item_id), "progress_ms": progress}


def test_active_paused_idle_and_error_are_distinct():
    assert snapshot_from_payload(payload(), observed_at=1).state is PlaybackState.ACTIVE
    assert snapshot_from_payload(payload(playing=False), observed_at=1).state is PlaybackState.PAUSED
    assert snapshot_from_payload(None, observed_at=1).state is PlaybackState.IDLE

    class Broken:
        def current_playback(self, **_kwargs):
            raise TimeoutError

    assert poll_playback(Broken(), clock=lambda: 2).state is PlaybackState.ERROR


def test_paused_track_change_is_detected_from_identity():
    machine = PlaybackStateMachine()
    machine.advance(snapshot_from_payload(payload(playing=False, item_id="one"), observed_at=0))
    transition = machine.advance(snapshot_from_payload(payload(playing=False, item_id="two"), observed_at=1))
    assert transition.item_changed
    assert transition.current is PlaybackState.PAUSED


def test_idle_after_playback_requests_cleanup_but_error_does_not():
    machine = PlaybackStateMachine()
    machine.advance(snapshot_from_payload(payload(), observed_at=0))
    error = poll_playback(type("Broken", (), {"current_playback": lambda *_a, **_k: 1 / 0})(), clock=lambda: 1)
    assert not machine.advance(error).should_clear
    assert machine.advance(snapshot_from_payload(None, observed_at=2)).should_clear


def test_error_does_not_erase_last_playable_identity():
    machine = PlaybackStateMachine()
    active = snapshot_from_payload(payload(item_id="one"), observed_at=0)
    assert machine.advance(active).item_changed
    assert not machine.advance(PlaybackSnapshot(PlaybackState.ERROR, observed_at=1)).item_changed
    resumed = snapshot_from_payload(payload(item_id="one"), observed_at=2)
    assert not machine.advance(resumed).item_changed


def test_local_timing_continues_without_error_updates():
    now = [10.0]
    clock = PlaybackClock(lambda: now[0])
    clock.update(snapshot_from_payload(payload(progress=20_000), observed_at=10))
    now[0] = 13.5
    assert clock.progress() == pytest.approx(23.5)


def test_missing_progress_is_not_mislabeled_as_a_spotify_position():
    snapshot = snapshot_from_payload({"is_playing": True, "item": item("one")}, observed_at=4)
    assert snapshot.progress_s == 0
    assert not snapshot.progress_valid
    assert not snapshot.position_usable


def test_episode_and_local_identity_fallback():
    episode = parse_item({"type": "episode", "name": "Ep", "duration_ms": 1000, "show": {"name": "Show"}})
    local = parse_item({"type": "track", "name": "Local", "is_local": True, "duration_ms": 1000})
    assert episode and episode.artist == "Show" and episode.identity
    assert local and local.is_local and local.identity
