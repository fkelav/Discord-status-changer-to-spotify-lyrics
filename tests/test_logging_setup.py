import logging

from spotify_lyrics_status.logging_setup import SecretSanitizingFilter


def test_mapping_style_logging_arguments_are_sanitized():
    record = logging.LogRecord(
        "test",
        logging.INFO,
        __file__,
        1,
        "payload=%(payload)s",
        ({"payload": "authorization: top-secret"},),
        None,
    )
    SecretSanitizingFilter().filter(record)
    rendered = record.getMessage()
    assert "top-secret" not in rendered
    assert "********" in rendered


def test_exception_objects_and_structured_secret_keys_are_not_rendered():
    class SecretError(Exception):
        def __str__(self):
            return "embedded-secret-value"

    record = logging.LogRecord(
        "test", logging.ERROR, __file__, 1, "error=%s payload=%s",
        (SecretError(), {"discord_token": "nested-token", "safe": "ok"}), None,
    )
    SecretSanitizingFilter().filter(record)
    rendered = record.getMessage()
    assert "embedded-secret-value" not in rendered
    assert "nested-token" not in rendered
    assert "SecretError" in rendered
    assert "********" in rendered
