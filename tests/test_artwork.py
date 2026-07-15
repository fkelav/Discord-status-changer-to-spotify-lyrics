import io

from PIL import Image

from spotify_lyrics_status.artwork import fetch_artwork_ascii


class ArtworkResponse:
    def __init__(self, content):
        self.content = content
        self.headers = {}
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True

    def raise_for_status(self):
        pass

    def iter_content(self, _size):
        yield self.content


class ArtworkSession:
    def __init__(self, content):
        self.content = content

    def get(self, *_args, **_kwargs):
        self.response = ArtworkResponse(self.content)
        return self.response


def test_git_style_colored_half_block_artwork():
    data = io.BytesIO()
    Image.new("RGB", (2, 2), (12, 34, 56)).save(data, format="PNG")
    session = ArtworkSession(data.getvalue())
    lines = fetch_artwork_ascii("https://example.test/art.png", session=session)
    assert len(lines) == 11
    assert lines[0].count("▄") == 22
    assert "\033[48;2;12;34;56m\033[38;2;12;34;56m▄" in lines[0]
    assert lines[0].endswith("\033[0m")
    assert session.response.closed
