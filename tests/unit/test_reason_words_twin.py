"""The dashboard's label twins: the copies in `frontend/src/lib/kinds.ts` of the reason words
(`record_kinds.REASON_WORDS`), the writer's `kind-status-by:` value and the label cut lengths
(`served_label`), and the suggestion relations' words in `frontend/src/api/suggestions.ts`
(`chain_text.RELATION_WORDS`), equal the server's, so a change to one cannot leave the
dashboard behind."""

from __future__ import annotations

import re
from pathlib import Path

from server.memory.domain import chain_text, link_suggestions, record_kinds, served_label

SRC = Path(__file__).resolve().parents[2] / "frontend" / "src"
TS = SRC / "lib" / "kinds.ts"


def _ts_record(name: str, ts: Path = TS) -> dict[str, str]:
    """A `export const NAME: Record<string, string> = {...};` literal of a TS file."""
    body = re.search(
        rf"export const {name}: Record<string, string> = \{{(.*?)\}};", ts.read_text(), re.S
    )
    assert body, name
    return dict(re.findall(r'^\s*(\w+): "([^"]*)",$', body.group(1), re.M))


def test_the_dashboard_reason_words_are_the_servers() -> None:
    assert _ts_record("REASON_WORDS") == dict(record_kinds.REASON_WORDS)


def test_the_dashboard_suggestion_relation_words_are_the_servers() -> None:
    words = _ts_record("RELATION_WORDS", SRC / "api" / "suggestions.ts")
    assert words == {r: chain_text.RELATION_WORDS[r] for r in link_suggestions.LINK_RELATIONS}


def test_the_dashboard_label_constants_are_the_servers() -> None:
    found = re.findall(
        r'^const (WRITER|KEY_CHARS|NOTE_WORDS_CHARS) = (\d+|"[^"]*");$', TS.read_text(), re.M
    )
    consts = {name: int(value) if value.isdigit() else value[1:-1] for name, value in found}
    assert consts == {
        "WRITER": record_kinds.WRITER,
        "KEY_CHARS": served_label.UPSTREAM_KEY_CHARS,
        "NOTE_WORDS_CHARS": served_label.NOTE_WORDS_CHARS,
    }
