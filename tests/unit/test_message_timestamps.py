"""Per-message timestamps on memory.set_from_messages.

MemBench Emotion asks how the user felt "around 08:10" inside a session
whose turns are a minute apart; with only the session date the reader
cannot tell which cue is current. A message may say when it was said: the evidence row's observed_at is that moment, the extractor sees
`[role @ YYYY-MM-DD HH:MM]`, and a cited fact left unanchored (or anchored
to the day) takes the turn's time. CH-free.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_bulk import MemorySetFromMessagesInput, _Message
from server.memory.app.ask.rendering import _memory_line, _recorded_date
from server.memory.app.extract import ExtractedFact
from server.memory.app.extract.dates import apply_message_timestamps
from server.memory.app.extract.handler import _message_dict
from server.memory.app.extract.turns import _format_messages


def test_message_timestamp_parses_and_rides_as_minutes() -> None:
    m = _Message(role="user", content="hi", timestamp="2024-10-01T08:10:00")
    assert m.timestamp == datetime(2024, 10, 1, 8, 10)
    assert _message_dict(m) == {"role": "user", "content": "hi", "timestamp": "2024-10-01T08:10"}
    assert _message_dict(_Message(role="user", content="hi")) == {"role": "user", "content": "hi"}
    inp = MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="a",
        messages=[{"role": "user", "content": "x", "timestamp": "2024-10-01 08:10"}],
    )
    assert inp.messages[0].timestamp == datetime(2024, 10, 1, 8, 10)


def test_format_messages_shows_the_turn_time() -> None:
    msgs = [
        {"role": "user", "content": "I felt belittled.", "timestamp": "2024-10-01T08:10"},
        {"role": "assistant", "content": "That sounds hard."},
    ]
    out = _format_messages(msgs)
    assert out.splitlines()[0] == "[user @ 2024-10-01 08:10] I felt belittled."
    assert out.splitlines()[1] == "[assistant] That sounds hard."
    assert (
        _format_messages(msgs, include_indices=True)
        .splitlines()[0]
        .startswith("[0:user @ 2024-10-01 08:10]")
    )
    # a malformed stamp is ignored, never rendered
    assert (
        _format_messages([{"role": "user", "content": "x", "timestamp": "yesterday"}]) == "[user] x"
    )


def test_cited_facts_take_the_turn_time_when_only_the_day_is_known() -> None:
    msgs = [
        {"role": "user", "content": "a", "timestamp": "2024-10-01T08:00"},
        {"role": "user", "content": "b", "timestamp": "2024-10-01T08:10"},
        {"role": "user", "content": "c"},
    ]
    facts = [
        ExtractedFact(memory_key="f1", value="felt belittled", source_message_indices=[1]),
        ExtractedFact(
            memory_key="f2",
            value="day anchor",
            temporal_anchor="2024-10-01T00:00:00",
            valid_at="2024-10-01T00:00:00",
            source_message_indices=[0, 1],
        ),
        ExtractedFact(
            memory_key="f3",
            value="own time",
            temporal_anchor="2024-10-01T17:30:00",
            source_message_indices=[1],
        ),
        ExtractedFact(
            memory_key="f4",
            value="other date",
            temporal_anchor="2024-09-20T00:00:00",
            source_message_indices=[1],
        ),
        ExtractedFact(memory_key="f5", value="uncited"),
        ExtractedFact(memory_key="f6", value="cites unstamped", source_message_indices=[2]),
    ]
    out = {f.memory_key: f for f in apply_message_timestamps(facts, msgs)}
    assert (
        out["f1"].temporal_anchor == "2024-10-01T08:10:00"
        and out["f1"].valid_at == "2024-10-01T08:10:00"
    )
    assert out["f2"].temporal_anchor == "2024-10-01T08:10:00"  # latest cited turn
    assert out["f3"].temporal_anchor == "2024-10-01T17:30:00"  # model's own time wins
    assert out["f4"].temporal_anchor == "2024-09-20T00:00:00"  # different date wins
    assert out["f5"].temporal_anchor is None and out["f6"].temporal_anchor is None
    # no stamps anywhere → identity
    assert apply_message_timestamps(facts, [{"role": "user", "content": "a"}]) == facts


def test_a_fact_that_ended_before_its_turn_takes_no_start_from_it() -> None:
    """A turn on or after a fact's end is not when the fact started: the fact keeps the
    start the extractor stated, or none, and still anchors to the turn. Fails when the
    turn's time becomes the start of a fact said to have ended before it."""
    msgs = [{"role": "user", "content": "a", "timestamp": "2026-03-10T09:00"}]
    ended = ExtractedFact(
        memory_key="e1", value="ended", valid_to="2026-03-01T00:00:00", source_message_indices=[0]
    )
    one_day = ExtractedFact(
        memory_key="e2",
        value="closed that day",
        valid_at="2026-03-10T00:00:00",
        valid_to="2026-03-10T00:00:00",
        source_message_indices=[0],
    )
    out = {f.memory_key: f for f in apply_message_timestamps([ended, one_day], msgs)}
    assert (out["e1"].valid_at, out["e1"].temporal_anchor) == (None, "2026-03-10T09:00:00")
    assert out["e2"].valid_at == "2026-03-10T00:00:00"
    # A fact that ends after the turn still takes its time.
    later = replace(ended, memory_key="e3", valid_to="2026-04-01T00:00:00")
    assert apply_message_timestamps([later], msgs)[0].valid_at == "2026-03-10T09:00:00"


def test_recorded_date_keeps_a_turn_time_and_drops_midnight() -> None:
    class _M:
        def __init__(self, v: Any) -> None:
            self.valid_at = v
            self.created_at = None

    assert _recorded_date(_M("2024-10-01T08:10:00")) == "2024-10-01 08:10"
    assert _recorded_date(_M("2024-10-01T00:00:00")) == "2024-10-01"
    assert _recorded_date(_M("2024-10-01")) == "2024-10-01"


def test_a_past_time_hit_is_labelled_by_its_start_and_never_after_the_time_asked() -> None:
    """A past-time read serves a hit at a time before its end, with the start it gave it
    (`valid_from`). The label takes that start, and a hit that held from an unknown time
    until its end is undated: its end and its write both fall after the time asked,
    which the synthesis prompt tells the model to ignore. Fails when either hit is
    labelled by its write."""
    written = datetime(2026, 12, 12)
    no_start = SimpleNamespace(
        memory_key="user/job",
        content_excerpt="User worked at Acme.",
        valid_at=None,
        valid_from=None,
        valid_to=datetime(2026, 3, 1),
        created_at=written,
    )
    assert _memory_line(no_start, nonce="n").startswith("[undated] [user/job]")
    anchored = SimpleNamespace(
        valid_at=None,
        valid_from=datetime(2025, 1, 5),
        valid_to=datetime(2026, 3, 1),
        created_at=written,
    )
    assert _recorded_date(anchored) == "2025-01-05"
    current = SimpleNamespace(valid_at=None, valid_from=None, valid_to=None, created_at=written)
    assert _recorded_date(current) == "2026-12-12"


def test_evidence_rows_observe_the_message_time(monkeypatch) -> None:
    import server.memory.app.extract.evidence as ev

    captured: list[Any] = []

    async def _write(items):
        captured.extend(items)

        class _Row:
            evidence_id = "e"

        return [_Row() for _ in items]

    monkeypatch.setattr("server.memory.app.evidence.write_evidence_rows", _write)
    inp = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", messages=[{"role": "user", "content": "x"}]
    )
    asyncio.run(
        ev._write_source_evidence(
            inp,
            [
                {"role": "user", "content": "x", "timestamp": "2024-10-01T08:10"},
                {"role": "assistant", "content": "y"},
            ],
        )
    )
    assert captured[0].observed_at == datetime(2024, 10, 1, 8, 10)
    assert captured[1].observed_at is None  # → write time


def test_msg_id_reaches_the_evidence_metadata_and_not_the_prompt(monkeypatch) -> None:
    """A turn's msg_id names it in the session's recorded conversation: the evidence row
    keeps it beside the operation and index, and the extractor's prompt is unchanged."""
    import server.memory.app.extract.evidence as ev
    from server.memory.app.extract.prompts import _build_extraction_user_prompt

    m = _Message(role="user", content="hi", timestamp="2024-10-01T08:10:00", msg_id="u-1")
    with_id = _message_dict(m)
    assert with_id == {
        "role": "user",
        "content": "hi",
        "timestamp": "2024-10-01T08:10",
        "msg_id": "u-1",
    }
    plain = [{k: v for k, v in with_id.items() if k != "msg_id"}]
    reply = [{"role": "assistant", "content": "Noted.", "msg_id": "a-2"}]
    assert _build_extraction_user_prompt(
        [with_id, *reply], "2024-10-01", None, last_messages=reply
    ) == _build_extraction_user_prompt(
        [*plain, {"role": "assistant", "content": "Noted."}],
        "2024-10-01",
        None,
        last_messages=[{"role": "assistant", "content": "Noted."}],
    )

    captured: list[Any] = []

    async def _write(items):
        captured.extend(items)
        return [SimpleNamespace(evidence_id="e") for _ in items]

    monkeypatch.setattr("server.memory.app.evidence.write_evidence_rows", _write)
    inp = MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="a",
        session_id="s1",
        messages=[{"role": "user", "content": "x"}],
    )
    asyncio.run(ev._write_source_evidence(inp, [with_id, *plain]))
    assert [c.metadata for c in captured] == [
        {"operation": "memory.set_from_messages", "index": 0, "msg_id": "u-1"},
        {"operation": "memory.set_from_messages", "index": 1},
    ]
    assert captured[0].session_id == "s1"


def test_chunk_lines_carry_the_turn_clock(monkeypatch) -> None:
    """Verbatim chunks have no valid_at column; a timestamped turn keeps its
    clock inside the text so a chunk-only answer can still say the minute."""
    from server.memory.app import chunk_projection as chunk_projection

    captured: dict[str, Any] = {}

    def _split(text: str):
        captured["text"] = text
        return [], [], 0

    monkeypatch.setattr(chunk_projection, "chunk_text_with_ranges", _split)
    inp = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", messages=[{"role": "user", "content": "x"}]
    )
    asyncio.run(
        chunk_projection.write_memory_chunks(
            inp,
            [
                {
                    "role": "user",
                    "content": "The clock ticked loudly.",
                    "timestamp": "2024-10-01T08:10",
                },
                {"role": "assistant", "content": "Go on."},
            ],
            parent_memory_keys=[],
            evidence_ids=[],
        )
    )
    assert captured["text"].splitlines() == [
        "[user @ 2024-10-01 08:10] The clock ticked loudly.",
        "[assistant] Go on.",
    ]


def _compared(
    monkeypatch: pytest.MonkeyPatch, messages: list[dict[str, Any]], extracted: list[ExtractedFact]
) -> list[list[str]]:
    """What `_stored_neighbours` finds for each fact, in a store that holds every text it
    asks about: [] for a fact it does not compare."""
    import server.embedding as embedding
    import server.memory.app.handlers as handlers
    from server.memory.app import pipeline
    from server.memory.app.pipeline_state import WorkflowState

    facts = [
        {
            "key": f.memory_key,
            "value": f.value,
            "source_message_indices": f.source_message_indices,
            "valid_at": f.valid_at,
            "valid_to": f.valid_to,
            "foresight": f.foresight,
        }
        for f in extracted
    ]
    no_end = {"expires_at": None, "valid_to": None}

    class _Embedder:
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            return [[0.0] for _ in texts]

    async def _nearest(identity: Any, text: str, k: int, **kw: Any) -> list[Any]:
        return [
            SimpleNamespace(
                value=text, tombstoned_at=None, status="active", tags=[], session_id="-", **no_end
            )
        ]

    async def _policy(state: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(embedding, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(handlers, "nearest_existing_rows", _nearest)
    monkeypatch.setattr(pipeline, "_conflict_policy", _policy)
    state = WorkflowState(org="o", namespace="n", agent="a", messages=messages)
    near = asyncio.run(pipeline._stored_neighbours(state, facts))
    return [[r.value for r in rows] for rows in near]


def test_a_fact_dated_only_by_its_turn_is_compared_with_stored_memories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plugin's capture sends each turn's time, so every fact that cites a turn takes
    a `valid_at`. A start equal to that turn's time says when the fact was said: the
    fact is still compared with what is stored. A fact with another start, an end or a
    foresight window is not."""
    messages = [
        {"role": "user", "content": "why is the cache stale?", "timestamp": "2024-10-01T08:10"},
        {"role": "assistant", "content": "`Binder.version` keys it."},
    ]
    extracted = apply_message_timestamps(
        [
            ExtractedFact(
                "said_in_turn", "The cache is keyed by version.", source_message_indices=[0]
            ),
            ExtractedFact(
                "own_start",
                "The freeze began on the first.",
                source_message_indices=[0],
                temporal_anchor="2024-09-01T00:00:00",
                valid_at="2024-09-01T00:00:00",
            ),
            ExtractedFact(
                "ends", "Deploys are frozen.", source_message_indices=[0], valid_to="2024-10-04"
            ),
            ExtractedFact(
                "window",
                "The beta closes soon.",
                source_message_indices=[1],
                foresight={"until": "2024-11-01", "duration_days": None},
            ),
            ExtractedFact("unstamped", "The parser is recursive.", source_message_indices=[1]),
        ],
        messages,
    )
    assert extracted[0].valid_at == "2024-10-01T08:10:00"
    assert _compared(monkeypatch, messages, extracted) == [
        ["The cache is keyed by version."],
        [],
        [],
        [],
        ["The parser is recursive."],
    ]


def test_a_later_segment_fact_still_cites_the_turn_that_dated_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long capture is extracted one segment at a time: a fact is dated from its
    segment's messages, then its indices are shifted to the whole conversation. The
    shifted indices name the same turn, so the fact is still compared with what is stored."""
    from server.llm.client import LLMResult
    from server.memory.app.extract import ExtractionResult
    from server.memory.domain.extracted_facts import _merge_extractions

    messages = [
        {"role": "user", "content": "first", "timestamp": "2024-10-01T08:10"},
        {"role": "assistant", "content": "second", "timestamp": "2024-10-01T08:12"},
        {"role": "user", "content": "third", "timestamp": "2024-10-01T09:30"},
    ]

    def _segment(start: int, end: int) -> tuple[int, ExtractionResult]:
        fact = ExtractedFact(f"k{start}", f"Fact {start}.", source_message_indices=[0])
        llm = LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m")
        return start, ExtractionResult(apply_message_timestamps([fact], messages[start:end]), llm)

    merged = _merge_extractions([_segment(0, 2), _segment(2, 3)])
    assert [f.source_message_indices for f in merged.facts] == [[0], [2]]
    assert [f.valid_at for f in merged.facts] == ["2024-10-01T08:10:00", "2024-10-01T09:30:00"]
    assert _compared(monkeypatch, messages, merged.facts) == [["Fact 0."], ["Fact 2."]]
