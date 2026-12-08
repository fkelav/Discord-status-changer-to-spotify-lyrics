# pyinstaller SpotifyDiscordStatus.spec --clean --noconfirm
import sys

from PyInstaller.utils.hooks import copy_metadata

datas = copy_metadata("spotipy") + copy_metadata("syncedlyrics")
binaries = []
hiddenimports = ["spotipy.oauth2", "syncedlyrics", "PIL.Image"]

a = Analysis(  # noqa: F821 - PyInstaller injects these names when evaluating the spec.
    ["spotify_discord_status.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "ruff", "bandit"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="SpotifyDiscordStatus",
    debug=False,
    bootloader_ignore_signals=sys.platform != "win32",
    strip=False,
    upx=True,
    console=True,
)
