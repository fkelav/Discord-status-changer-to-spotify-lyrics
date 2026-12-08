import json
import os

import pytest

from spotify_lyrics_status.config import (
    ConfigError,
    atomic_write_config,
    default_config,
    mask_secret,
    migrate_config,
    redact_mapping,
    validate_config,
)


def credentials():
    data = default_config()
    data.update(
        SPOTIPY_CLIENT_ID="client",
        SPOTIPY_CLIENT_SECRET="spotify-secret",
        SPOTIPY_REDIRECT_URI="http://127.0.0.1:23435/callback",
        DISCORD_TOKEN="discord-secret",
    )
    return data


def test_migrates_unversioned_config_without_losing_credentials(tmp_path):
    path = tmp_path / "config.json"
    legacy = {key: value for key, value in credentials().items() if key.isupper()}
    path.write_text(json.dumps(legacy), encoding="utf-8")
    result = migrate_config(path)
    assert result["schema_version"] == 1
    for key, value in legacy.items():
        assert result[key] == value
    assert not path.with_suffix(".json.migration-backup").exists()
    assert json.loads(path.read_text(encoding="utf-8"))["DISCORD_TOKEN"] == "discord-secret"


def test_invalid_migration_preserves_original(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({key: "" for key in credentials() if key.isupper()}), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigError):
        migrate_config(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data.update(schema_version="1"),
        lambda data: data.update(DISCORD_TOKEN=7),
        lambda data: data.update(SPOTIPY_REDIRECT_URI="not a uri"),
        lambda data: data.update(extra="unknown"),
    ],
)
def test_schema_validation_rejects_invalid_values(mutation):
    data = credentials()
    mutation(data)
    with pytest.raises(ConfigError):
        validate_config(data)


@pytest.mark.parametrize("uri", ["http://example.com/callback", "http://localhost:23435/callback", "http://localhost:bad/callback", "http://user@localhost/callback", "https://example.com:99999/callback"])
def test_redirect_uri_rejects_unsafe_or_malformed(uri):
    data = credentials()
    data["SPOTIPY_REDIRECT_URI"] = uri
    with pytest.raises(ConfigError):
        validate_config(data)


@pytest.mark.parametrize("uri", ["http://127.0.0.1:23435/callback", "http://[::1]:23435/callback", "https://example.com/callback"])
def test_redirect_uri_accepts_loopback_http_and_https(uri):
    data = credentials()
    data["SPOTIPY_REDIRECT_URI"] = uri
    assert validate_config(data)["SPOTIPY_REDIRECT_URI"] == uri


def test_atomic_write_does_not_replace_destination_on_permission_failure(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("original", encoding="utf-8")

    def fail(_path):
        raise OSError("ACL failed")

    with pytest.raises(OSError):
        atomic_write_config(path, credentials(), permission_setter=fail)
    assert path.read_text(encoding="utf-8") == "original"
    assert not list(tmp_path.glob("*.tmp"))


def test_atomic_write_and_posix_mode(tmp_path):
    path = tmp_path / "config.json"
    atomic_write_config(path, credentials())
    assert validate_config(json.loads(path.read_text(encoding="utf-8")))
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_atomic_write_restores_original_when_destination_permission_step_fails(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("original", encoding="utf-8")
    calls = 0

    def fail_second(_path):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("destination ACL failed")

    with pytest.raises(OSError):
        atomic_write_config(path, credentials(), permission_setter=fail_second)
    assert path.read_text(encoding="utf-8") == "original"
    assert not list(tmp_path.glob(".*.bak"))


def test_full_mask_redaction_and_legacy_risk_state_is_removed():
    assert mask_secret("very-long-secret") == "********"
    assert "secret" not in str(redact_mapping(credentials()))
    legacy = credentials()
    legacy["risk_acknowledgement"] = {"accepted": True, "accepted_at": "old", "text_version": 1}
    assert "risk_acknowledgement" not in validate_config(legacy)
