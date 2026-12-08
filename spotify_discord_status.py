"""Compatibility entry point for Spotify Discord Status."""

import logging
import sys
import tempfile
from pathlib import Path

from spotify_lyrics_status.app import main

if __name__ == "__main__":
    if "--smoke-test" in sys.argv:
        from spotify_lyrics_status.config import load_config
        from spotify_lyrics_status.logging_setup import initialize_logging

        with tempfile.TemporaryDirectory(prefix="spotify-status-smoke-") as temp_dir:
            smoke_dir = Path(temp_dir)
            initialize_logging(smoke_dir)
            try:
                load_config(smoke_dir / "config.json")
                lazy_modules = {"spotipy", "syncedlyrics", "PIL"}
                if any(name.split(".", maxsplit=1)[0] in lazy_modules for name in sys.modules):
                    raise SystemExit("smoke test failed: provider/image dependency was imported eagerly")
                import spotipy
                import syncedlyrics
                from PIL import Image

                if not callable(spotipy.Spotify) or not callable(syncedlyrics.search):
                    raise SystemExit("smoke test failed: packaged provider imports are unavailable")
                if Image.new("RGB", (1, 1)).getpixel((0, 0)) != (0, 0, 0):
                    raise SystemExit("smoke test failed: packaged Pillow image operation failed")
            finally:
                root = logging.getLogger()
                for handler in tuple(root.handlers):
                    handler.flush()
                    handler.close()
                root.handlers.clear()
        print("SpotifyDiscordStatus executable smoke test passed")
        raise SystemExit(0)
    raise SystemExit(main())
