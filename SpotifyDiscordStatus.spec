# pyinstaller SpotifyDiscordStatus.spec --clean --noconfirm
from PyInstaller.utils.hooks import copy_metadata

datas = copy_metadata("spotipy") + copy_metadata("syncedlyrics")
binaries = []
hiddenimports = ["spotipy.oauth2", "syncedlyrics"]

a = Analysis(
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
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="SpotifyDiscordStatus",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
)
