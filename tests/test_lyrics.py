import sys
import threading
import types

import pytest

from spotify_lyrics_status.lyrics import (
    LyricsProvider,
    LyricsResult,
    TransientLyricsProviderError,
    detect_mood,
    is_lrclib_candidate_match,
    line_index_at,
    mood_emoji,
    parse_lrc,
    score_lrclib_candidate,
    time_plain_lyrics,
)
from spotify_lyrics_status.models import PlaybackItem


def test_lrc_whole_fractional_multiple_metadata_offset_and_duplicates():
    text = """[ar:Artist]
[offset:+250]
[00:01]whole
[00:02.5][00:03.050]multi
[00:03.05]duplicate time
[01:02:345]colon fraction
[bad:value]
"""
    assert parse_lrc(text) == [
        (1.25, "whole"),
        (2.75, "multi"),
        (3.3, "multi"),
        (3.3, "duplicate time"),
        (62.595, "colon fraction"),
    ]


def test_lrc_negative_offset_clamps_and_sorts_stably():
    assert parse_lrc("[offset:-2000]\n[00:01.0]a\n[00:00.5]b") == [(0.0, "a"), (0.0, "b")]


def test_plain_lyrics_are_separate_and_timed_safely():
    result = LyricsResult(plain_text="one\n\ntwo", source="test")
    assert not result.synced
    assert time_plain_lyrics(result.plain_text, 10) == [(0.0, "one"), (5.0, "two")]
    assert line_index_at([(0.0, "one"), (5.0, "two")], 4.9) == 0


def test_word_boundary_mood_matching():
    assert detect_mood("I love you") == "romantic"
    assert detect_mood("a glove compartment") is None


def test_every_new_lyric_gets_a_different_emoji_even_without_mood_words():
    first = mood_emoji(None, text="ordinary lyric")
    second = mood_emoji(None, text="another ordinary lyric", previous=first)
    assert first != second


def test_lrclib_scoring_prefers_matching_metadata():
    item = PlaybackItem("1", "Song (Remastered)", "The Artist", 180)
    close = {"trackName": "Song Remastered", "artistName": "The Artist", "duration": 181}
    wrong = {"trackName": "Other Song", "artistName": "Someone Else", "duration": 300}
    assert score_lrclib_candidate(item, close) > score_lrclib_candidate(item, wrong)


def test_common_title_with_wrong_artist_is_rejected():
    item = PlaybackItem("id", "Hello", "Adele", 295)
    candidate = {"trackName": "Hello", "artistName": "Lionel Richie", "duration": 295}
    assert not is_lrclib_candidate_match(item, candidate)


def test_title_artist_variants_and_reasonable_duration_are_accepted():
    item = PlaybackItem("id", "Dreams", "Fleetwood Mac", 257)
    candidate = {
        "trackName": "Dreams - 2004 Remaster",
        "artistName": "Fleetwood Mac Official",
        "duration": 260,
    }
    assert is_lrclib_candidate_match(item, candidate)


def test_matching_metadata_with_wildly_wrong_duration_is_rejected():
    item = PlaybackItem("id", "Dreams", "Fleetwood Mac", 257)
    candidate = {"trackName": "Dreams", "artistName": "Fleetwood Mac", "duration": 30}
    assert not is_lrclib_candidate_match(item, candidate)


def test_valid_synced_candidate_wins_over_higher_scoring_plain_candidate(monkeypatch):
    item = PlaybackItem("id", "Dreams", "Fleetwood Mac", 257)
    plain = {"trackName": "Dreams", "artistName": "Fleetwood Mac", "duration": 257,
             "plainLyrics": "plain result"}
    synced = {"trackName": "Dreams", "artistName": "Fleetwood Mac", "duration": 260,
              "syncedLyrics": "[00:01.00]timed result"}
    provider = LyricsProvider(session=types.SimpleNamespace(headers={}))
    monkeypatch.setattr(provider, "_lrclib_candidates", lambda _item: ([plain, synced], False))
    monkeypatch.setattr(provider, "_syncedlyrics_search", lambda _item: pytest.fail("fallback not needed"))
    result = provider.fetch(item)
    assert result and result.synced == ((1.0, "timed result"),)
    assert result.plain_text is None


def test_syncedlyrics_fallback_has_an_application_deadline(monkeypatch):
    gate = threading.Event()
    monkeypatch.setitem(sys.modules, "syncedlyrics", types.SimpleNamespace(search=lambda _query: gate.wait(1)))
    session = types.SimpleNamespace(headers={})
    provider = LyricsProvider(session=session, fallback_timeout=0.01)
    with pytest.raises(TransientLyricsProviderError, match="deadline"):
        provider._syncedlyrics_search(PlaybackItem("id", "Song", "Artist", 100))
