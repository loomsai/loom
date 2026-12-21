"""The dashboard's words for the reason codes `knowledge.access.explain` answers
(frontend/src/lib/accessExplainWords.ts) cover the server's closed set, no more and no
fewer: a code the server adds without words fails here rather than reaching an admin as a
code with no sentence."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.domain.access_explain import ACCESS_CODES

WORDS = Path(__file__).resolve().parents[2] / "frontend/src/lib/accessExplainWords.ts"
# An entry's key at exactly two spaces, bare or quoted; Biome may wrap its value onto the
# lines below, which sit deeper.
_KEY = re.compile(r'^  "?([a-z_]+)"?: ', re.MULTILINE)


def _keys() -> list[str]:
    """The keys of ACCESS_CODE_WORDS, in their order."""
    text = WORDS.read_text(encoding="utf-8")
    start = text.index("export const ACCESS_CODE_WORDS")
    return _KEY.findall(text[start : text.index("\n}", start)])


def test_each_access_code_has_words_in_the_order_the_server_lists_them() -> None:
    keys = _keys()
    missing, extra = sorted(set(ACCESS_CODES) - set(keys)), sorted(set(keys) - set(ACCESS_CODES))
    assert not missing and not extra, (
        f"edit ACCESS_CODE_WORDS in {WORDS.name}: missing {missing}, extra {extra}"
    )
    assert keys == list(ACCESS_CODES), (
        f"order ACCESS_CODE_WORDS in {WORDS.name} as the server lists them"
    )
