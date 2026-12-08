# Spotify to Discord Lyrics Status

This command-line app follows the item playing in Spotify and publishes locally timed lyrics to your Discord **custom status**. It keeps the original Start / Settings / Exit workflow and the existing source entry command:

```powershell
python spotify_discord_status.py
```

Windows source and executable use are the primary workflows. The source is also kept portable to Linux and macOS.

## Important Discord account risk

This project intentionally uses a Discord **user token** and the custom-status settings endpoint. It is a self-bot-like automation workflow, not Rich Presence. Discord may treat it as a Terms-of-Service violation and may restrict or terminate the account.

The app starts without an acknowledgement prompt. Read and understand this warning before using it; removing a prompt does not make the workflow safe or approved by Discord.

## Install and run from source

Python 3.11 or newer is required.

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.lock
python -m pip install -e . --no-deps
python spotify_discord_status.py
```

On Linux/macOS, activate with `source .venv/bin/activate` and use `python3` where needed. For example, install with `python3 -m pip install -r requirements.lock`, then run `python3 spotify_discord_status.py`. Linux builds also produce a console executable; launch it from a terminal with `./dist/SpotifyDiscordStatus`.

In **Settings**, enter:

1. Spotify Client ID
2. Spotify Client Secret
3. Spotify Redirect URI (default: `http://127.0.0.1:23435/callback`)
4. Discord user token

Secret fields use hidden terminal input when stdin is a TTY and are always displayed as `********`; secret entry refuses non-TTY input rather than risk echoing it. Add the exact redirect URI to the Spotify developer application's redirect allowlist. HTTPS is required except for explicit loopback IP literals such as the default `http://127.0.0.1:23435/callback`; `localhost` is not accepted. See Spotify's [redirect URI guide](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri).

For a Spotify **Development Mode** app, the app owner must keep an active Premium subscription, and each Spotify account using the app must be on its user allowlist (up to five users). See Spotify's [quota mode requirements](https://developer.spotify.com/documentation/web-api/concepts/quota-modes). Spotify authorization is opened by Spotipy on first start.

## Behavior

- Playback is modeled explicitly as `ACTIVE`, `PAUSED`, `IDLE`, or `ERROR`.
- Tracks, podcast episodes, and local items are identified where Spotify supplies enough metadata. Lyrics lookup is limited to suitable non-local tracks; other items receive a title/artist fallback.
- A paused item change is recognized immediately. Paused status text uses the new item.
- A valid Spotify “nothing playing” response becomes `IDLE` and clears a custom status this run successfully set. A polling/network failure becomes `ERROR`; it does not pretend playback ended, and already-loaded lyrics continue using the local monotonic clock. The app does not clear an unknown status seen before startup or on exit; Discord provides no safe way to identify its owner from this client.
- Newly fetched lyrics are withheld until a fresh Spotify position check succeeds. While playing, the position is then rechecked every 5 seconds to correct seeks, device switches, and clock drift.
- Discord updates go through one managed worker. Pending status changes coalesce so the latest update wins. Clear operations stay serialized behind any in-flight request and must be acknowledged before cleanup is reported.
- Any HTTP 2xx response counts as success. HTTP 401/403 is shown with its code and suppresses further automatic status updates for the rest of that run. Rate limits, malformed rate-limit data, timeouts, connection errors, and unexpected worker errors are handled without logging tokens, headers, response bodies, or status text.
- Retry uses bounded exponential backoff. A valid Discord `retry_after` (maximum 60 seconds) takes precedence. The worker is monitored and restarted if it exits unexpectedly.
- Lyrics and artwork use bounded worker pools. Duplicate work is suppressed, and results are used only for the item that requested them.
- The Spotify queue lookup is asynchronous. It runs once per suitable track after playback reaches 10 seconds, then prefetches lyrics for the next queued item. Busy workers and transient failures release the prefetch claim so a later opportunity can retry.
- The lyrics cache is a bounded 128-entry LRU with `FETCHING`, `READY`, and `MISS` states. A miss is retried once after 2 seconds and expires after 5 minutes.
- LRC parsing supports whole or fractional seconds, multiple timestamps on one line, standard metadata, and global offsets. LrcLib results are deduplicated and scored by normalized artist/title/duration. Plain lyrics remain separate and are safely timed only for display; they are also used for word-boundary mood detection.

## Credential storage and migration

The versioned JSON config retains the original keys:

```json
{
  "schema_version": 1,
  "SPOTIPY_CLIENT_ID": "...",
  "SPOTIPY_CLIENT_SECRET": "...",
  "SPOTIPY_REDIRECT_URI": "http://127.0.0.1:23435/callback",
  "DISCORD_TOKEN": "..."
}
```

Storage locations:

| Platform | Directory |
|---|---|
| Windows | `%APPDATA%\SpotifyDiscordStatus` |
| macOS | `~/Library/Application Support/SpotifyDiscordStatus` |
| Linux | `$XDG_CONFIG_HOME/SpotifyDiscordStatus` or `~/.config/SpotifyDiscordStatus` |

`config.json`, the client-scoped Spotipy `.cache-<fingerprint>`, and rotating logs live in that directory. Cache fingerprints include the Spotify client credentials and redirect URI, preventing reuse after those settings change. An old valid unversioned config is automatically migrated without changing credential values. The rewrite uses a temporary backup, writes and `fsync`s a temp file, atomically replaces the destination, applies permissions, and restores the original if that final step fails. A valid legacy root config is moved only after the destination validates. Older `risk_acknowledgement` state is removed during validation; startup remains noninteractive and the account-risk warning above remains authoritative.

The config is hardened to user-only access (`0600` on POSIX; inheritance removed and the current Windows user granted full control through `icacls`). **This is still plaintext, not encryption.** Any process running as the same OS user may be able to read the Spotify secret and Discord token. Rotate credentials immediately if the file, logs, machine, or account may be compromised.

## Logs

Logs are UTF-8 and rotate at 1 MB with two backups (three files total). Full lyric text, tokens, authorization headers, private Discord responses, and request payloads are not logged by default. Filesystem and logging setup happens only when the application starts, so importing components in tests or other programs has no runtime side effects.

## Quality checks

Install the pinned development tools and run:

```powershell
python -m pip install -r requirements-dev.lock
python -m pip install -e . --no-deps
python -m pytest
python -m ruff check .
python -m bandit -c pyproject.toml -r spotify_lyrics_status spotify_discord_status.py
python -m pip_audit
```

All automated tests mock Spotify, Discord, LrcLib, artwork, and other network access. CI runs the checks on Windows and Ubuntu with Python 3.11 and 3.13.

## Build the Windows executable

```powershell
python -m pip install -r requirements-dev.lock
python -m pip install -e . --no-deps
pyinstaller SpotifyDiscordStatus.spec --clean --noconfirm
```

The console executable is created at `dist\SpotifyDiscordStatus.exe`. The CI workflow also builds and uploads this artifact on Windows. Linux CI builds and smoke-checks a Linux executable in a temporary config directory; the smoke check does not contact Spotify, Discord, or lyric providers.

On Linux, build and run with:

```sh
sudo apt install binutils
python3 -m pip install -r requirements-dev.lock
python3 -m pip install -e . --no-deps
pyinstaller SpotifyDiscordStatus.spec --clean --noconfirm
./dist/SpotifyDiscordStatus
```

The POSIX one-file bootloader leaves SIGINT handling to the console process so terminal Ctrl+C is handled once, including when a process group receives the signal.

## Troubleshooting

- **Start says a setting is required:** open Settings and fill all four values. The app rejects invalid JSON types and malformed redirect URIs.
- **Spotify authorization fails:** confirm the client ID/secret and ensure the redirect URI matches the Spotify developer dashboard exactly. Remove the matching app-data `.cache-*` file to repeat OAuth authorization.
- **Discord shows failed (401):** the token is invalid or expired. Replace it; never paste it into an issue or log.
- **Discord shows failed (403):** Discord refused the operation for this account. Stop using the tool rather than attempting to bypass the restriction.
- **Discord shows rate-limited:** the worker waits for a valid server delay or bounded backoff. Pending lyric updates coalesce while it waits.
- **Status says offline:** Spotify polling failed. The app keeps locally timing already-loaded lyrics and retries the next scheduled poll.
- **No lyrics:** provider misses retry once after 2 seconds, then remain negatively cached for 5 minutes. Episodes/local tracks may have no supported lyrics lookup.
- **Cleanup warning in the log:** Discord did not acknowledge the final clear before the deadline. Manually clear the custom status and verify connectivity/token validity.

## Remaining risks

- The Discord workflow can still put the account at risk even when every request succeeds.
- Plaintext credentials remain readable to same-user processes despite restrictive file permissions.
- Local lyric timing can drift after a long Spotify outage, seek, device switch, or unavailable progress update; the next successful poll resynchronizes it.
- Provider catalog/metadata differences mean some songs will have missing or imperfect timing.

## License

[MIT](LICENSE).
