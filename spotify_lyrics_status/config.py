from __future__ import annotations

import copy
import getpass
import hashlib
import ipaddress
import json
import os
import re
import stat

# Restricted below to a fixed System32 ACL utility and fixed options.
import subprocess  # nosec B404
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

APP_NAME = "SpotifyDiscordStatus"
SCHEMA_VERSION = 1
DEFAULT_REDIRECT_URI = "http://127.0.0.1:23435/callback"
SECRET_KEYS = frozenset({"SPOTIPY_CLIENT_SECRET", "DISCORD_TOKEN"})
REQUIRED_KEYS = (
    "SPOTIPY_CLIENT_ID",
    "SPOTIPY_CLIENT_SECRET",
    "SPOTIPY_REDIRECT_URI",
    "DISCORD_TOKEN",
)


class ConfigError(ValueError):
    pass


def app_data_dir(*, environ: dict[str, str] | None = None, platform: str | None = None) -> Path:
    env = os.environ if environ is None else environ
    current = sys.platform if platform is None else platform
    if current == "win32":
        base = Path(env.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif current == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / APP_NAME


def config_path(**kwargs: Any) -> Path:
    return app_data_dir(**kwargs) / "config.json"


def oauth_cache_path(config: dict[str, Any] | None = None, **kwargs: Any) -> Path:
    base = app_data_dir(**kwargs)
    if not config:
        return base / ".cache"
    material = "\0".join(str(config.get(key, "")) for key in REQUIRED_KEYS[:3])
    suffix = hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]
    return base / f".cache-{suffix}"


def default_config() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "SPOTIPY_CLIENT_ID": "",
        "SPOTIPY_CLIENT_SECRET": "",
        "SPOTIPY_REDIRECT_URI": DEFAULT_REDIRECT_URI,
        "DISCORD_TOKEN": "",
    }


def mask_secret(value: str) -> str:
    return "********" if value else "(not set)"


def _validate_redirect_uri(value: str) -> None:
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _port = parsed.port
    except ValueError as exc:
        raise ConfigError("SPOTIPY_REDIRECT_URI must be a valid http(s) URI") from exc
    if parsed.scheme not in {"http", "https"} or not hostname or any(c.isspace() for c in value):
        raise ConfigError("SPOTIPY_REDIRECT_URI must be a valid http(s) URI")
    if parsed.username or parsed.password or parsed.fragment:
        raise ConfigError("SPOTIPY_REDIRECT_URI must not contain credentials or a fragment")
    if parsed.scheme == "http":
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ConfigError("HTTP Spotify redirect URIs require an IPv4 or IPv6 loopback address")


def validate_config(data: Any, *, require_credentials: bool = True) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConfigError("configuration must be a JSON object")
    allowed = set(REQUIRED_KEYS) | {"schema_version", "risk_acknowledgement"}
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ConfigError(f"unsupported schema_version; expected {SCHEMA_VERSION}")
    result = copy.deepcopy(data)
    result.pop("risk_acknowledgement", None)
    for key in REQUIRED_KEYS:
        value = result.get(key, "")
        if not isinstance(value, str):
            raise ConfigError(f"{key} must be a string")
        value = value.strip()
        if require_credentials and not value:
            raise ConfigError(f"{key} is required")
        result[key] = value
    if result["SPOTIPY_REDIRECT_URI"]:
        _validate_redirect_uri(result["SPOTIPY_REDIRECT_URI"])
    return result


def _restrict_permissions(path: Path) -> None:
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    if os.name == "nt":
        user = getpass.getuser()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        icacls = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "icacls.exe"
        try:
            # The executable is an absolute System32 path and every option is controlled here.
            subprocess.run(  # nosec B603
                [str(icacls), str(path), "/inheritance:r", "/grant:r", f"{user}:(F)"],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=False,
                creationflags=flags,
            )
        except subprocess.SubprocessError as exc:
            raise OSError("could not apply user-only Windows ACL") from exc


def restrict_file_permissions(path: Path) -> None:
    """Apply the same user-only permissions used for the credential config."""
    _restrict_permissions(path)


def atomic_write_config(
    path: Path,
    data: dict[str, Any],
    *,
    permission_setter: Callable[[Path], None] = _restrict_permissions,
) -> None:
    validated = validate_config(data, require_credentials=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(temp_name)
    backup: Path | None = None
    try:
        permission_setter(temp)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(validated, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            backup_fd, backup_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".bak", dir=path.parent
            )
            os.close(backup_fd)
            backup = Path(backup_name)
            backup.unlink()
            os.link(path, backup)
        os.replace(temp, path)
        try:
            permission_setter(path)
        except Exception:
            if backup is not None:
                os.replace(backup, path)
            else:
                path.unlink(missing_ok=True)
            raise
        if backup is not None:
            backup.unlink(missing_ok=True)
        if os.name != "nt":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except Exception:
        temp.unlink(missing_ok=True)
        if backup is not None:
            backup.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _is_legacy(data: Any) -> bool:
    return isinstance(data, dict) and "schema_version" not in data and all(
        key in data for key in REQUIRED_KEYS
    )


def migrate_config(path: Path) -> dict[str, Any]:
    raw = _read_json(path)
    if not _is_legacy(raw):
        return validate_config(raw, require_credentials=False)
    migrated = default_config()
    for key in REQUIRED_KEYS:
        migrated[key] = raw[key]
    validate_config(migrated, require_credentials=True)
    backup = path.with_suffix(path.suffix + ".migration-backup")
    if backup.exists():
        backup.unlink()
    os.replace(path, backup)
    try:
        atomic_write_config(path, migrated)
        rewritten = validate_config(_read_json(path), require_credentials=True)
    except Exception:
        path.unlink(missing_ok=True)
        os.replace(backup, path)
        raise
    backup.unlink(missing_ok=True)
    return rewritten


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return default_config()
    if path.stat().st_size == 0:
        return default_config()
    restrict_file_permissions(path)
    return migrate_config(path)


def migrate_legacy_location(legacy_path: Path, destination: Path) -> dict[str, Any] | None:
    if destination.exists() or not legacy_path.exists() or legacy_path.stat().st_size == 0:
        return None
    raw = _read_json(legacy_path)
    if not _is_legacy(raw):
        raise ConfigError("legacy config is not a recognized unversioned configuration")
    migrated = default_config()
    migrated.update({key: raw[key] for key in REQUIRED_KEYS})
    validate_config(migrated, require_credentials=True)
    atomic_write_config(destination, migrated)
    validated = validate_config(_read_json(destination), require_credentials=True)
    legacy_path.unlink()
    return validated


def redact_mapping(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: ("********" if str(key).upper() in SECRET_KEYS and item else redact_mapping(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_mapping(item) for item in value]
    return value


TOKEN_PATTERN = re.compile(r"(?i)(authorization|discord[_ -]?token|client[_ -]?secret)\s*[:=]\s*\S+")


def sanitize_message(message: str) -> str:
    return TOKEN_PATTERN.sub(r"\1=********", message)
