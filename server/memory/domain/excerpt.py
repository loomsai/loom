"""The memory excerpt: the clipped "value (#key)" string a memory row is
embedded and lexically searched by, and the clip it is held to. The write
handlers build it; the mentor and the served-duplicate check read the same
limit and shape.
"""

from __future__ import annotations

import json

from server.memory.domain.import_keys import is_import_key
from server.settings import settings

EXCERPT_LIMIT = 1200


def build_excerpt(
    serialized_value: str,
    *,
    memory_key: str = "",
    is_answer: bool = False,
) -> str:
    """The string we embed and lexically search against.

    Value-first format `"value (#key)"`: the key gives the embedder the
    relationship framing the value alone often lacks, while the value
    stays in front so short keys don't dominate short queries. Empty
    memory_key falls back to value-only, and so does an import key
    (`is_import_key`): its hex frames nothing.

    `is_answer` (extractor set `question_topic`) raises the excerpt
    ceiling to `memory_structured_answer_excerpt_limit` under
    `memory_capture_structured_answers`, so a long/enumerated answer
    survives whole in the excerpt the reader surfaces. Never touches the
    full verbatim value column.
    """
    limit = EXCERPT_LIMIT
    if (
        is_answer
        and settings.memory_capture_structured_answers
        and settings.memory_structured_answer_excerpt_limit > limit
    ):
        limit = settings.memory_structured_answer_excerpt_limit
    if memory_key and not is_import_key(memory_key):
        suffix = f" (#{memory_key})"
        budget = max(0, limit - len(suffix))
        return serialized_value[:budget] + suffix
    return serialized_value[:limit]


def _readable_json(raw: str) -> str:
    """Render a complete JSON preview without asking the model to decode escapes."""
    if "\\u" not in raw or not raw.startswith(('"', "{", "[")):
        return raw
    try:
        value = json.loads(raw)
        if not isinstance(value, (str, dict, list)):
            return raw
        readable = json.dumps(value, ensure_ascii=False)
        # A lone surrogate is valid escaped JSON, but not valid UTF-8.
        readable.encode("utf-8")
    except (ValueError, RecursionError):
        return raw
    return readable


def readable_excerpt(excerpt: str, *, memory_key: str = "") -> str:
    """Render a model-facing excerpt while preserving its retrieval key."""
    suffix = f" (#{memory_key})" if memory_key else ""
    if suffix and excerpt.endswith(suffix):
        return _readable_json(excerpt.removesuffix(suffix)) + suffix
    return _readable_json(excerpt)
