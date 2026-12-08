from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, cast

from .config import sanitize_message


class SecretSanitizingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _sanitize_log_value(record.msg)
        if record.args:
            record.args = cast(Any, _sanitize_log_value(record.args))
        for key, value in tuple(record.__dict__.items()):
            if key not in {"msg", "args", "exc_info", "exc_text"}:
                record.__dict__[key] = _sanitize_log_value(value)
        # Exception strings and third-party traceback locals may contain credentials.
        record.exc_info = None
        record.exc_text = None
        return True


def _sanitize_log_value(value: object) -> object:
    if isinstance(value, str):
        return sanitize_message(value)
    if isinstance(value, BaseException):
        return f"<{type(value).__name__}>"
    if isinstance(value, dict):
        sanitized: dict[object, object] = {}
        for key, item in value.items():
            name = str(key).casefold().replace("-", "_").replace(" ", "_")
            sensitive = (
                name in {"authorization", "token", "discord_token", "client_secret", "spotipy_client_secret",
                         "access_token", "refresh_token"}
                or name.endswith("_token")
                or name.endswith("_secret")
            )
            sanitized[key] = "********" if sensitive and item else _sanitize_log_value(item)
        return sanitized
    if isinstance(value, tuple):
        return tuple(_sanitize_log_value(item) for item in value)
    if isinstance(value, list):
        return [_sanitize_log_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return f"<{type(value).__name__}>"


def initialize_logging(directory: Path, *, verbose_lyrics: bool = False) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "spotify_discord.log"
    handler = RotatingFileHandler(
        path,
        maxBytes=1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    handler.addFilter(SecretSanitizingFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose_lyrics else logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)
    return path
