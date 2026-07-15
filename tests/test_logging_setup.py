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
