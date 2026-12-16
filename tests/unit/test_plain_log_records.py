"""Plain-text logs keep one physical line per record."""

import logging

from server.core.logging_config import _TextFormatter


def test_text_formatter_escapes_line_breaks_and_console_controls() -> None:
    record = logging.LogRecord(
        "loom",
        logging.WARNING,
        __file__,
        1,
        "Message: %s",
        ("first line\r\nsecond line\u2028third line\b",),
        None,
    )

    assert (
        _TextFormatter("%(message)s").format(record)
        == r"Message: first line\r\nsecond line\u2028third line\x08"
    )
