"""Logging with one redaction point.

The SDK logs through the stdlib logger ``loom``: one line per completed call
at INFO (`memory.get 200 12 ms attempts=1 rid=…`), retries at WARNING, the
final failure at ERROR, request headers at DEBUG. The logger carries a
``NullHandler`` (the application decides where lines go) and a
``SensitiveHeadersFilter`` that rewrites any bearer token or credential
header value that reaches a record, so a header dict logged verbatim by
mistake still cannot leak the key. A header is a credential by the end of
its name, and one whose name is not an HTTP token is a credential too
(``is_credential_header``). ``LOOM_LOG_LEVEL`` (a stdlib level name,
or off) sets the logger's level when the application has not; unset leaves
it to the root configuration.
"""

from __future__ import annotations

import logging
import os
import re
import string
import warnings
from collections.abc import Mapping

logger = logging.getLogger("loom")

#: A credential header is one whose name, in lower case, ends in one of these words
#: (`X-Api-Key`, `Proxy-Authorization`, `X-Auth-Token`, `apikey`), or whose name is not an
#: HTTP token (`is_header_name`): at most the last four characters of the last word of its
#: value survive, and for a name that ends in `authorization` a scheme word of `SCHEMES`.
#: A name is read as given: its ends are not trimmed, so a name with a space at an end is
#: not a token.
CREDENTIAL_SUFFIXES: tuple[str, ...] = ("authorization", "cookie", "key", "secret", "token")

#: The one name that ends in such a word and is shown: a replay label, read to tell which
#: send a retry repeats.
NOT_A_CREDENTIAL = "idempotency-key"

#: The scheme words a line keeps, in lower case, in a header and in free text. Any other
#: first word of a header is part of the secret.
SCHEMES: tuple[str, ...] = ("bearer", "basic", "token")

_BEARER_RE = re.compile(rf"(?i)\b({'|'.join(SCHEMES)})\s+([A-Za-z0-9._~+/=-]{{8,}})")

# The characters of an HTTP token, which is what a header name is made of.
_TOKEN_CHARS = "!#$%&'*+-.^_`|~" + string.digits + string.ascii_letters


def redact_secret(secret: str) -> str:
    secret = secret.strip()
    return f"…{secret[-4:]}" if len(secret) > 8 else "…"


def _after_scheme(scheme: str, secret: str) -> str:
    """`secret` behind its scheme word. A Basic credential decodes to a user name and a
    password, so no character of it is shown."""
    return f"{scheme} …" if scheme.lower() == "basic" else f"{scheme} {redact_secret(secret)}"


def is_header_name(name: object) -> bool:
    """Whether `name` is a header name a request can carry: text of one or more HTTP token
    characters. A `bytes` name is read one character a byte."""
    if isinstance(name, bytes):
        name = name.decode("latin-1")
    return isinstance(name, str) and name != "" and not name.strip(_TOKEN_CHARS)


def is_credential_header(name: object) -> bool:
    """Whether a header of this name may hold a credential. A name that is not `str`
    (httpx sends a `bytes` name), or that is not an HTTP token, is one: what cannot be
    read as a header name is not shown."""
    if not isinstance(name, str) or not is_header_name(name):
        return True
    lower = name.lower()
    return lower != NOT_A_CREDENTIAL and lower.endswith(CREDENTIAL_SUFFIXES)


def redact_header_value(name: str, value: str) -> str:
    """The value of header `name` as it may appear in a log line. No name and no value
    makes it raise, whatever their types: a caller can pass a header httpx carries as
    `bytes`, or a value httpx refuses."""
    if not is_credential_header(name):
        return value
    # A credential that is not text is never converted: no character of it is shown.
    if not isinstance(name, str) or not isinstance(value, str):
        return "…"
    # The eight characters are counted on the last word, so a short one shows no character.
    words = value.split()
    if not words:
        return "…"
    keeps_scheme = name.lower().endswith("authorization") and words[0].lower() in SCHEMES
    # A Basic credential decodes to a user name and a password: it shows no character under
    # any credential header, and its scheme word only where a name keeps one.
    if len(words) > 1 and words[0].lower() == "basic" and not keeps_scheme:
        return "…"
    if len(words) > 1 and keeps_scheme:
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
