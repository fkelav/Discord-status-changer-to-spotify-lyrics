"""Compatibility entry point for Spotify Discord Status."""

import sys

from spotify_lyrics_status.app import main

if __name__ == "__main__":
    if "--smoke-test" in sys.argv:
        print("SpotifyDiscordStatus executable smoke test passed")
        raise SystemExit(0)
    raise SystemExit(main())
