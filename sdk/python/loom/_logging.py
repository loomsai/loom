"""Logging with one redaction point.

The SDK logs through the stdlib logger ``loom``: one line per completed call
at INFO (`memory.get 200 12 ms attempts=1 rid=…`), retries at WARNING, the
final failure at ERROR, request headers at DEBUG. The logger carries a
``NullHandler`` (the application decides where lines go) and a
``SensitiveHeadersFilter`` that rewrites any bearer token or credential
header value that reaches a record, so a header dict logged verbatim by
mistake still cannot leak the key. ``LOOM_LOG_LEVEL`` (a stdlib level name,
or off) sets the logger's level when the application has not; unset leaves
it to the root configuration.
"""

from __future__ import annotations

import logging
import os
import re
import warnings
from collections.abc import Mapping

logger = logging.getLogger("loom")

#: Credential headers: at most the last four characters of the last word of the value
#: survive, and for the two authorization headers a scheme word of `SCHEMES`.
CREDENTIAL_HEADERS: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "cookie", "set-cookie"}
)

#: The credential headers whose value starts with a scheme word. A key or a cookie has none.
SCHEME_HEADERS: frozenset[str] = frozenset({"authorization", "proxy-authorization"})

#: The scheme words a line keeps, in lower case, in a header and in free text. Any other
#: first word of a header is part of the secret.
SCHEMES: tuple[str, ...] = ("bearer", "basic", "token")

_BEARER_RE = re.compile(rf"(?i)\b({'|'.join(SCHEMES)})\s+([A-Za-z0-9._~+/=-]{{8,}})")


def redact_secret(secret: str) -> str:
    secret = secret.strip()
    return f"…{secret[-4:]}" if len(secret) > 8 else "…"


def _after_scheme(scheme: str, secret: str) -> str:
    """`secret` behind its scheme word. A Basic credential decodes to a user name and a
    password, so no character of it is shown."""
    return f"{scheme} …" if scheme.lower() == "basic" else f"{scheme} {redact_secret(secret)}"


def redact_header_value(name: str, value: str) -> str:
    """The value of header `name` as it may appear in a log line."""
    lower = name.strip().lower()
    if lower not in CREDENTIAL_HEADERS:
        return value
    # The eight characters are counted on the last word, so a short one shows no character.
    words = value.split()
    if not words:
        return "…"
    if len(words) > 1 and lower in SCHEME_HEADERS and words[0].lower() in SCHEMES:
        return _after_scheme(words[0], words[-1])
    return redact_secret(words[-1])


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """A copy of `headers` safe for a log line. The one redaction point."""
    return {k: redact_header_value(k, v) for k, v in headers.items()}


def redact_text(text: str) -> str:
    """Rewrite bearer / basic / token credentials embedded in free text."""
    return _BEARER_RE.sub(lambda m: _after_scheme(m.group(1), m.group(2)), text)


class SensitiveHeadersFilter(logging.Filter):
    """Rewrites credentials in a record's message and string arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact_text(a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                k: (redact_text(v) if isinstance(v, str) else v) for k, v in record.args.items()
            }
        return True


# Every stdlib level name (the server reads the same `LOOM_LOG_LEVEL`), and `off`.
_LEVELS = {
    "notset": logging.NOTSET,
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "fatal": logging.CRITICAL,
    "off": logging.CRITICAL + 10,
}


def parse_log_level(value: str, source: str) -> int:
    """A logging level from `value`, naming `source` when it is not one."""
    key = value.strip().lower()
    if key not in _LEVELS:
        raise ValueError(
            f"{source}: invalid log level {value!r}; expected one of {', '.join(_LEVELS)}"
        )
    return _LEVELS[key]


def configure_from_env(env: Mapping[str, str] | None = None) -> None:
    """Apply ``LOOM_LOG_LEVEL`` to the ``loom`` logger when it is set. It runs
    at import, so a value it cannot read is a warning, not an import error."""
    raw = (env if env is not None else os.environ).get("LOOM_LOG_LEVEL", "").strip()
    if not raw:
        return
    try:
        logger.setLevel(parse_log_level(raw, "LOOM_LOG_LEVEL"))
    except ValueError as e:
        warnings.warn(f"{e}; the level is left unchanged", RuntimeWarning, stacklevel=2)


if not any(isinstance(f, SensitiveHeadersFilter) for f in logger.filters):
    logger.addFilter(SensitiveHeadersFilter())
if not logger.handlers:
    logger.addHandler(logging.NullHandler())
configure_from_env()
