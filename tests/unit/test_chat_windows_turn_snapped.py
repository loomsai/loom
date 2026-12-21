"""A chat's or a transcript's windows start and end at turn boundaries and carry their
speakers: each holds whole turns, from a turn's start (or its section's) to the next turn's
start (or its section's end), or is a part of one turn too long for a window, and its
context ends with a line naming the speakers it holds. Planned through the write path's
`chunk_text`, every window still fits the embedder's limit, its speakers line included."""

from __future__ import annotations

import json
import re
from itertools import groupby
from pathlib import Path

import pytest

from server.knowledge.app import writes
from server.knowledge.domain.chunking import Chunk, TextShape, TurnSpan, embedding_text
from server.knowledge.domain.discussion import speakers_of
from tests.unit.embedder_tokens import TokenEmbedder, set_windows

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "windows"
LABEL = re.compile(r"(?:\[[\d:]+\] )?(\w+)")


def _turns(name: str) -> tuple[TurnSpan, ...]:
    spans = json.loads((FIXTURES / f"{name}.turns.json").read_text(encoding="utf-8"))
    return tuple(TurnSpan(**t) for t in spans)


def _speakers_line(chunk: Chunk) -> str:
    return chunk.context.rsplit("\n", 1)[-1]


@pytest.mark.parametrize(("name", "kind"), [("thread", "chat"), ("meeting", "meeting")])
@pytest.mark.parametrize("budget", [48, 64])
def test_chat_windows_turn_snapped(
    name: str, kind: str, budget: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = (FIXTURES / f"{name}.md").read_text(encoding="utf-8")
    turns = _turns(name)
    # Each turn's paragraph opens with its label, after its time on a transcript.
    assert all(LABEL.match(text, t.char_start)[1] == t.speaker for t in turns)  # type: ignore[index]
    set_windows(monkeypatch, budget, 0.82)
    counter = TokenEmbedder(64)  # a 64-token limit bounds a window at 57
    shape = TextShape(title="Operations", kind=kind, turns=turns)
    chunks = writes.chunk_text(text, shape=shape, counter=counter)
    starts = [t.char_start for t in turns]
    # A unit is a turn with the text up to the next turn's start.
    units = list(zip(turns, [*starts[1:], len(text)], strict=True))
    whole = 0
    for _, group in groupby(chunks, key=lambda c: c.section_idx):
        section = list(group)
        first = section[0].char_start
        last = max(c.char_start + len(c.text) for c in section)
        for c in section:
            a, b = c.char_start, c.char_start + len(c.text)
            tokens = counter.count_tokens(embedding_text(c.context, c.text))
            assert tokens == c.tokens <= min(budget, 57), (a, tokens)
            if a in {*starts, first} and b in {*starts, *(t.char_end for t in turns), last}:
                said = [t.speaker for t in turns if a <= t.char_start < b]
                assert c.speakers == speakers_of(said), (a, b)
                whole += 1
            else:  # a part of one turn too long for a window
                (turn,) = [t for t, end in units if t.char_start <= a and b <= end]
                assert c.speakers == (turn.speaker,), (a, b)
            assert _speakers_line(c) == "Speakers: " + ", ".join(c.speakers)
            assert c.meta["speakers"] == list(c.speakers)
    assert whole > len(chunks) // 2
    if budget == 64:  # a window of 57 tokens holds several of these turns
        assert any(len(c.speakers) > 1 for c in chunks)
