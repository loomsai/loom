"""JSON decoding that refuses duplicate keys and nonfinite numbers.

Cell administration decodes request bodies, router metadata and the other side's
replies with it, so two parsers can never read one document two ways."""

from __future__ import annotations

import json
import math
from typing import Any


class StrictJSONError(ValueError):
    """The text is not one unambiguous, finite JSON value."""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJSONError("Duplicate JSON field")
        result[key] = value
    return result


def _constant(value: str) -> Any:
    raise StrictJSONError("Nonfinite JSON value")


def _float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise StrictJSONError("Nonfinite JSON value")
    return result


def decode_json(text: str) -> Any:
    """Decode already byte-bounded JSON without duplicate keys or nonfinite numbers."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_object,
            parse_constant=_constant,
            parse_float=_float,
        )
    except StrictJSONError:
        raise
    except (UnicodeError, ValueError, RecursionError) as error:
        raise StrictJSONError("Malformed JSON value") from error
