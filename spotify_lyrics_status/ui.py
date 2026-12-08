from __future__ import annotations

import re
import shutil
import sys
import textwrap
import time
from collections.abc import Callable
from typing import Any

import regex
from wcwidth import wcswidth

from .config import (
    DEFAULT_REDIRECT_URI,
    REQUIRED_KEYS,
    SECRET_KEYS,
    mask_secret,
)
from .discord import Acknowledgement, AckState
from .models import PlaybackSnapshot, PlaybackState

FIELD_LABELS = {
    "SPOTIPY_CLIENT_ID": "Spotify Client ID",
    "SPOTIPY_CLIENT_SECRET": "Spotify Client Secret",
    "SPOTIPY_REDIRECT_URI": "Spotify Redirect URI",
    "DISCORD_TOKEN": "Discord User Token",
}

ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def graphemes(text: str) -> list[str]:
    return regex.findall(r"\X", text)


def display_width(text: str) -> int:
    width = wcswidth(ANSI_ESCAPE.sub("", text))
    return max(0, width)


def truncate_display(text: str, width: int, *, suffix: str = "…") -> str:
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    suffix_width = display_width(suffix)
    if suffix_width > width:
        return ""
    current = 0
    output: list[str] = []
    for cluster in graphemes(text):
        cluster_width = max(0, wcswidth(cluster))
        if current + cluster_width + suffix_width > width:
            break
        output.append(cluster)
        current += cluster_width
    return "".join(output) + suffix


def terminal_width(default: int = 110) -> int:
    return max(40, shutil.get_terminal_size((default, 24)).columns)


def clear_terminal() -> None:
    """Clear the visible terminal using the standard terminal control sequence."""
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def masked_input(prompt: str) -> str:
    """Read a secret while showing one asterisk for every entered character."""
    if not sys.stdin.isatty():
        raise RuntimeError("secret entry requires a TTY so the value cannot be echoed")
    sys.stdout.write(prompt)
    sys.stdout.flush()
    characters: list[str] = []

    if sys.platform == "win32":
        import msvcrt

        while True:
            character = msvcrt.getwch()
            if character in {"\r", "\n"}:
                break
            if character == "\x03":
                raise KeyboardInterrupt
            if character in {"\x00", "\xe0"}:
                msvcrt.getwch()
                continue
            if character == "\b":
                if characters:
                    characters.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if character.isprintable():
                characters.append(character)
                sys.stdout.write("*")
                sys.stdout.flush()
    else:
        import termios
        import tty

        descriptor = sys.stdin.fileno()
        previous = termios.tcgetattr(descriptor)
        try:
            tty.setraw(descriptor)
            while True:
                character = sys.stdin.read(1)
                if character == "":
                    raise EOFError
                if character in {"\r", "\n"}:
                    break
                if character == "\x03":
                    raise KeyboardInterrupt
                if character in {"\x7f", "\b"}:
                    if characters:
                        characters.pop()
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                    continue
                if character.isprintable():
                    characters.append(character)
                    sys.stdout.write("*")
                    sys.stdout.flush()
        finally:
            termios.tcsetattr(descriptor, termios.TCSADRAIN, previous)

    sys.stdout.write("\n")
    sys.stdout.flush()
    return "".join(characters)


def format_time(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def pad(text: str, width: int) -> str:
    trimmed = truncate_display(text or "", width)
    return trimmed + " " * max(0, width - display_width(trimmed))


def row(content: str, width: int) -> str:
    return "| " + pad(content, width - 2) + " |"


def border(width: int, char: str = "-") -> str:
    return "+" + char * width + "+"


def art_row(art_line: str, width: int) -> str:
    inner = width - 2
    art_width = display_width(art_line)
    total_pad = max(0, inner - art_width)
    left_pad = total_pad // 2
    right_pad = total_pad - left_pad
    return "| " + " " * left_pad + art_line + " " * right_pad + " |"


# Restored from the original project UI. The selected pike is deterministic per track.
PIKES = [
    ("Cunning Pike", "  |\n-O_O-"),
    ("King Cunning Pike", "  W\n-O_O-"),
    ("Queen Cunning Pike", "  +\n-O_O-"),
    ("Cunning Pike Winking", "  |\n-O_--"),
    ("Cunning Pike Sleeping", "   |\n- -_- -"),
    ("Cow Trying To Be A Cunning Pike", " (  )\n--OO--"),
    ("Cunning Pike Hiding Behind Weeds", "} { }\n{{ }_O-\n }{\n {"),
    ("Shocked Cunning Pike", "  |\n-O O-\n  o"),
    ("Cunning Pike With Necklace", "  |\n-O_O-\n \\o/"),
    ("Cunning Cyclops Pike", "   |\n--(O)--"),
    ("Cunning Pike Having Seen Nuclear Sub", "  |\n-@_@-"),
    ("Cunning Pike Having Taken Something Illegal", "  |\n-X X-\n  ~"),
    ("Vibrating Cunning Pike", "  |  |   |   |  |\n-( -(  -O_O-  )- )-"),
    ("Synchronised Swimming Pikes", "      |\n    -O_O-\n  |       |\n-O_O-   -O_O-\n      |\n    -O_O-"),
    ("Cunning Pike With Monocle", "  |\n-O_q-"),
    ("Cunning Pike On Skateboard", " --      |\n  --   -O_O-\n--   ==========\n      O      O"),
    ("Limbo Dancing Cunning Pike", "____|____\n| -O_O- |"),
    ("Acrobatic Cunning Pikes", "__________________\n|     |    |     |\n|  |  |    |     |\n|-O_O-|    |     |\n           |  |  |\n           |-O_O-|"),
    ("Cunning Pike On Stilts", "  |\n-O_O-\n | |\n | |\n | |\n | |\n ^ ^"),
    ("Cunning Pike Doing The High Dive", "       --------------|\n    |   |            |\n                     |\n      |              |\n    -O_O-            |\n~~~~~~~~~~~~~~~~~~~~~"),
    ("A School Of Cunning Pikes", "     ____     ___________\n      |  *   |  Pikes R  |\n    -O_O---  | Cunning ! |\n             |___________|\n   |     |     |\n -(|)- -(|)- -(|)-"),
    ("Cunning Pike Wallpaper", "  _   _   _   _\n-O_O-O_O-O_O-O_O-\n-O_O-O_O-O_O-O_O-\n-O_O-O_O-O_O-O_O-"),
    ("James Pond", "  |\n-0_0-7"),
    ("Cunning Pike Pole Vaulting", "         /|\n  |     | |\n-O_O-|  | |\n     |  | |\n     |  | |_______________\n     |  |_/_____________/ |\n     |  |_______________|/"),
    ("Cunning Pike Disguised As Spider", "  |\n  |\n\\ | /\n-O_O-\n/ | \\"),
]


def pike_index(seed: str) -> int:
    return sum(ord(character) for character in (seed or "idle")) % len(PIKES)


def pike_panel(seed: str, speech: str, listening: bool) -> list[str]:
    _name, art = PIKES[pike_index(seed)]
    bubble_width = 34
    if not listening:
        speech = "hi" if int(time.time() / 4) % 2 else "hey"
    words = textwrap.wrap(
        speech or "hi",
        width=bubble_width,
        break_long_words=False,
        break_on_hyphens=False,
    )[:3] or ["hi"]
    lines = ["." + "-" * (bubble_width + 2) + "."]
    lines.extend("| " + pad(line, bubble_width) + " |" for line in words)
    lines.extend(["'" + "-" * (bubble_width + 2) + "'", "        /"])
    lines.extend("  " + line for line in art.splitlines())
    return lines


def _draw_panels(left_lines: list[str], right_lines: list[str]) -> None:
    clear_terminal()
    left_width = max(map(display_width, left_lines), default=0)
    right_width = max(map(display_width, right_lines), default=0)
    side_by_side = terminal_width() >= left_width + right_width + 3
    if side_by_side:
        for index in range(max(len(left_lines), len(right_lines))):
            left = left_lines[index] if index < len(left_lines) else " " * left_width
            right = right_lines[index] if index < len(right_lines) else ""
            sys.stdout.write(f"{pad(left, left_width)}   {right}\033[K\n")
    else:
        for line in left_lines:
            sys.stdout.write(f"{line}\033[K\n")
        sys.stdout.write("\033[K\n")
        for line in right_lines:
            sys.stdout.write(f"{line}\033[K\n")
    sys.stdout.write("\033[J")
    sys.stdout.flush()


def main_menu(*, input_func: Callable[[str], str] = input) -> str:
    width = min(38, terminal_width() - 2)
    gui_lines = [
        border(width, "="),
        row("Spotify -> Discord Status", width),
        border(width),
        row("[1] Start", width),
        row("[2] Settings", width),
        row("[3] Exit", width),
        border(width, "="),
    ]
    _draw_panels(gui_lines, pike_panel("menu", "pick an option!", True))
    return input_func("\n  > ").strip()


def settings_menu(
    config: dict[str, Any],
    *,
    input_func: Callable[[str], str] = input,
    secret_input: Callable[[str], str] = masked_input,
) -> dict[str, Any]:
    result = dict(config)
    while True:
        width = min(58, terminal_width() - 2)
        gui_lines = [border(width, "="), row("Settings", width), border(width)]
        for index, key in enumerate(REQUIRED_KEYS, 1):
            value = result.get(key, "")
            shown = mask_secret(value) if key in SECRET_KEYS else (value or "(not set)")
            gui_lines.append(row(f"[{index}] {FIELD_LABELS[key]}: {shown}", width))
        gui_lines.extend(
            [border(width), row("[A] Edit all", width), row("[B] Back", width), border(width, "=")]
        )
        _draw_panels(gui_lines, pike_panel("settings", "change a setting!", True))
        choice = input_func("\n  > ").strip().upper()
        if choice == "B":
            return result
        if choice == "A":
            keys: tuple[str, ...] = REQUIRED_KEYS
        elif choice.isdigit() and 1 <= int(choice) <= len(REQUIRED_KEYS):
            keys = (REQUIRED_KEYS[int(choice) - 1],)
        else:
            continue
        for key in keys:
            current = result.get(key, "")
            prompt = f"\n  {FIELD_LABELS[key]} (Enter keeps current)\n  > "
            value = secret_input(prompt) if key in SECRET_KEYS else input_func(prompt)
            value = value.strip()
            if value:
                result[key] = value
            elif not current and key == "SPOTIPY_REDIRECT_URI":
                result[key] = DEFAULT_REDIRECT_URI


def delivery_label(ack: Acknowledgement | None) -> str:
    if ack is None:
        return "Not queued"
    if not ack.done:
        return "Rate-limited" if ack.rate_limited else "Queued"
    if ack.state is AckState.SENT:
        return "Updated"
    if ack.status_code in {401, 403}:
        return f"HTTP {ack.status_code}"
    return "Failed"


def playback_label(state: PlaybackState) -> str:
    return {
        PlaybackState.ACTIVE: "Active",
        PlaybackState.PAUSED: "Paused",
        PlaybackState.IDLE: "Idle",
        PlaybackState.ERROR: "Offline (local timing)",
    }[state]


def render_status(
    snapshot: PlaybackSnapshot,
    *,
    lyric: str | None,
    delivery: Acknowledgement | None,
    progress_s: float,
    source: str | None = None,
    album_art_lines: list[str] | None = None,
) -> None:
    width = min(58, terminal_width() - 2)
    item = snapshot.item
    title = item.title if item else "Nothing playing"
    artist = item.artist if item else ""
    duration_s = item.duration_s if item else 0.0
    bar_width = max(10, width - 10)
    ratio = min(max(progress_s / max(duration_s, 1.0), 0.0), 1.0)
    filled = int(ratio * bar_width)
    progress_bar = "#" * filled + "." * (bar_width - filled)
    gui_lines = [
        border(width, "="),
        row("Spotify -> Discord Status", width),
        border(width),
    ]
    if album_art_lines:
        gui_lines.extend(art_row(line, width) for line in album_art_lines)
        gui_lines.append(row("", width))
    gui_lines.extend(
        [
            row(f"Song     {title}", width),
            row(f"Artist   {artist}", width),
            row(f"Playback {playback_label(snapshot.state)}", width),
            row("", width),
            row(f"[{progress_bar}]", width),
            row(f"{format_time(progress_s)} / {format_time(duration_s)}", width),
            border(width),
            row(lyric or "-", width),
            border(width),
            row(f"Source   {source or '-'}", width),
            row(f"Discord  {delivery_label(delivery)}", width),
            border(width),
            row("Ctrl+C to stop", width),
            border(width, "="),
        ]
    )
    listening = bool(item)
    speech = lyric or playback_label(snapshot.state)
    seed = f"{title}|{artist}"
    right_lines = pike_panel(seed, speech, listening)
    _draw_panels(gui_lines, right_lines)
