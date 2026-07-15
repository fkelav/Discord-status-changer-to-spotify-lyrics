from __future__ import annotations

import io

import requests

MAX_ART_BYTES = 5 * 1024 * 1024
MAX_ART_PIXELS = 20_000_000


def fetch_artwork_ascii(
    url: str,
    *,
    session: requests.Session,
    width: int = 22,
    timeout: tuple[float, float] = (3.05, 7.0),
) -> list[str]:
    with session.get(url, stream=True, timeout=timeout) as response:
        response.raise_for_status()
        length = response.headers.get("Content-Length")
        if length and length.isdigit() and int(length) > MAX_ART_BYTES:
            raise ValueError("artwork response is too large")
        content = bytearray()
        for chunk in response.iter_content(64 * 1024):
            content.extend(chunk)
            if len(content) > MAX_ART_BYTES:
                raise ValueError("artwork response exceeded limit")
    from PIL import Image

    with Image.open(io.BytesIO(content)) as image:
        if image.width * image.height > MAX_ART_PIXELS:
            raise ValueError("artwork pixel count exceeded limit")
        # Match the original Git renderer: a square RGB image represented by
        # two colored pixels per terminal cell using a lower half block.
        height = width if width % 2 == 0 else width + 1
        image = image.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
        pixels = image.load()
        lines: list[str] = []
        for row in range(0, height, 2):
            parts: list[str] = []
            for column in range(width):
                red_top, green_top, blue_top = pixels[column, row]
                red_bottom, green_bottom, blue_bottom = pixels[column, row + 1]
                parts.append(
                    f"\033[48;2;{red_top};{green_top};{blue_top}m"
                    f"\033[38;2;{red_bottom};{green_bottom};{blue_bottom}m"
                    "▄"
                )
            lines.append("".join(parts) + "\033[0m")
    return lines
