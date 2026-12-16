"""What both entry points of the package read at start: strict settings and the files
an operator mounts. No refusal names a value or a path."""

from __future__ import annotations

import os
import re
import ssl
import stat
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from ._syntax import MAX_TOKEN_CHARS, visible_ascii

_CERTIFICATE = rb"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----"


class StartupError(Exception):
    """A startup refusal whose message contains no configuration values."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)


def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object's pairs as a dict; a name written twice is refused."""
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate configuration field")
        result[name] = value
    return result


def _open_nonblocking(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK | os.O_CLOEXEC)


def read_file(path: Path, maximum: int, *, secret: bool = False) -> bytes:
    """The bytes of a regular file of 1 to `maximum` bytes. A `secret` file is owned by
    root or the process's user and has mode 0400 or 0440."""
    with open(path, "rb", opener=_open_nonblocking) as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > maximum
            or (
                secret
                and (
                    info.st_uid not in {0, os.geteuid()}
                    or stat.S_IMODE(info.st_mode) not in {0o400, 0o440}
                )
            )
        ):
            raise OSError("invalid worker file")
        value = source.read(maximum + 1)
    if not 0 < len(value) <= maximum:
        raise OSError("invalid worker file size")
    return value


def read_token(path: Path) -> str:
    """The bearer token a secret file holds, without its last newline; `OSError` for a
    file that is not a secret file or holds no token."""
    try:
        token = (
            read_file(path, MAX_TOKEN_CHARS + 1, secret=True).removesuffix(b"\n").decode("ascii")
        )
        if not visible_ascii(token, MAX_TOKEN_CHARS):
            raise ValueError("invalid token format")
        return token
    except (OSError, ValueError):
        raise OSError("invalid token file") from None


def tls_roots(path: Path) -> ssl.SSLContext:
    """A client TLS context that trusts only the PEM certificates of `path`; `OSError`
    or `ValueError` for a file that is not such a bundle."""
    pem = read_file(path, 65_536)
    if not re.fullmatch(rb"\s*(?:" + _CERTIFICATE + rb"\s*)+", pem):
        raise ValueError("invalid CA encoding")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pem.decode("ascii"))
    return context
