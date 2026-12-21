"""Fence stripping for JSON-shaped LLM completions, and what a cut one still holds."""

from __future__ import annotations

import json
import re

# A leading ``` / ```json fence and a trailing ``` fence, with the whitespace
# beside them, if the model decorates its JSON despite being told not to.
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")


def strip_code_fence(text: str) -> str:
    """The completion with surrounding whitespace and markdown code fences removed."""
    return _FENCE_RE.sub("", (text or "").strip()).strip()


def looks_truncated(text: str) -> bool:
    """Whether a JSON-object completion was cut mid-stream: it opens an object whose braces
    or brackets never re-balance. A retry with the same output cap would be cut at the same
    place."""
    candidate = (text or "").strip().strip("`")
    start = candidate.find("{")
    if start == -1:
        return False
    body = candidate[start:]
    return body.count("{") > body.count("}") or body.count("[") > body.count("]")


def salvage_objects(text: str, key: str) -> list[dict[str, object]] | None:
    """The complete objects of the `key` array of a cut completion, in order, stopping at
    the first incomplete one: a partial object is dropped, never completed by guesswork.
    None when there is no complete one."""
    candidate = strip_code_fence(text)
    at = candidate.find(f'"{key}"')
    if at == -1:
        return None
    arr = candidate.find("[", at)
    if arr == -1:
        return None
    decoder = json.JSONDecoder()
    objs: list[dict[str, object]] = []
    i, n = arr + 1, len(candidate)
    while i < n:
        while i < n and candidate[i] in " \t\r\n,":
            i += 1
        if i >= n or candidate[i] != "{":
            break
        try:
            obj, i = decoder.raw_decode(candidate, i)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            objs.append(obj)
    return objs or None
