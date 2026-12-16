"""Recall echoes: an extracted fact that only repeats a memory key the session was served."""

from __future__ import annotations

import re
from typing import Any

# A fact that names a memory key of the namespace is the
# assistant recalling that memory, not something the session learned. A recall
# turn's answer ("You live in Ujjain, saved in Loom as `where_i_live`") extracted
# as `user_home_location` would outrank the key it restated and keep answering
# the old value after the key was edited.
_KEY_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9]*(?:[_:][A-Za-z0-9]+)+)(?![A-Za-z0-9_])"
)


def key_tokens(text: str) -> list[str]:
    """Identifier-shaped tokens of `text` — a word with an underscore or colon
    joint, six or more characters — the shape a memory key has in prose."""
    out: list[str] = []
    for m in _KEY_TOKEN_RE.finditer(str(text or "")):
        tok = m.group(1)
        if len(tok) >= 6 and tok not in out:
            out.append(tok)
    return out[:32]


def recall_echoes(facts: list[dict[str, Any]], existing_keys: set[str]) -> list[int]:
    """Indices of `facts` that echo a recall: the value names a key in
    `existing_keys`. A fact that IS the key is a rewrite, not an echo, and is kept."""
    return [
        i
        for i, fact in enumerate(facts)
        if any(
            t in existing_keys and t != str(fact.get("key") or "")
            for t in key_tokens(str(fact.get("value") or ""))
        )
    ]
