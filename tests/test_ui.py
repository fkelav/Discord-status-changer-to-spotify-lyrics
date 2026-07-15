from spotify_lyrics_status.models import PlaybackItem, PlaybackSnapshot, PlaybackState
from spotify_lyrics_status.ui import (
    PIKES,
    clear_terminal,
    display_width,
    main_menu,
    pike_index,
    render_status,
    truncate_display,
)


def test_clear_terminal_uses_terminal_sequence(capsys):
    clear_terminal()
    assert capsys.readouterr().out == "\033[2J\033[H"


def test_grapheme_aware_truncation_does_not_split_combining_character_or_emoji():
    text = "Cafe\u0301 👩‍💻 music"
    result = truncate_display(text, 9)
    assert "e\u0301" in result
    assert not result.endswith("\u200d…")
    assert display_width(result) <= 9


def test_wide_characters_respect_terminal_columns():
    result = truncate_display("你好世界hello", 7)
    assert display_width(result) <= 7
    assert result.endswith("…")


def test_original_boxed_menu_and_cunning_pike_are_rendered(monkeypatch, capsys):
    monkeypatch.setattr("spotify_lyrics_status.ui.terminal_width", lambda: 120)
    assert main_menu(input_func=lambda _prompt: "3") == "3"
    output = capsys.readouterr().out
    assert "+======================================+" in output
    assert "Spotify -> Discord Status" in output
    assert "pick an option!" in output
    assert "O" in output


def test_git_style_pike_selection_is_deterministic_per_track():
    seed = "any song|any artist"
    assert pike_index(seed) == sum(map(ord, seed)) % len(PIKES)


def test_status_box_includes_artwork_progress_and_accurate_state(monkeypatch, capsys):
    monkeypatch.setattr("spotify_lyrics_status.ui.terminal_width", lambda: 120)
    item = PlaybackItem("id", "Song", "Artist", 120)
    snapshot = PlaybackSnapshot(PlaybackState.PAUSED, item=item, progress_s=30)
    render_status(
        snapshot,
        lyric="current lyric",
        delivery=None,
        progress_s=30,
        source="LrcLib",
        album_art_lines=["@@", "##"],
    )
    output = capsys.readouterr().out
    assert "Playback Paused" in output
    assert "Discord  Not queued" in output
    assert "Source   LrcLib" in output
    assert "current lyric" in output
    assert "@@" in output and "[########" in output
