"""A meeting or chat decision no person confirmed reads as a lead wherever an agent reads
it, and one a person kept after its document was removed says `source_gone=true`: the
`loom_search` hit lines, the server CLI's search, the `memory.ask` reader block, the
`memory.for_file` block, and the `context.pack` memory stack, startup recall, other
namespaces' pins and recalled hits. Every reader decides `use_guidance` with the
decision's trust fields: the stack's and the startup listing's guidance read, the file
listing a code answer's lessons and review briefs read, and a single-row read when its
`fields` name the guidance or none."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.api.models_lifecycle import MemoryStackOutput, _StackEntry
from server.memory.app import context_pack, decision_trust, path_lessons, stack
from server.memory.app import for_file as mff
from server.memory.app.decision_trust import TrustFields, row_trust
from server.memory.domain import served_label
from server.memory.domain.evidence_pack import pack_evidence
from server.memory.domain.review_state import Confirmation
from server.memory.domain.use_guidance import DiscussionFacts, UseGuidance, guidance_for_row
from server.memory.store import MemoryRow
from tests.unit.checked_pack_fakes import install_pack_target
from tests.unit.test_context_pack_other_namespaces import HOME, _row, _stored, _World

UNCONFIRMED = {"origin": "meeting", "confirmation": {"state": "unconfirmed"}}
CONFIRMED = {"origin": "meeting", "confirmation": {"state": "confirmed"}}
GONE = served_label.SOURCE_GONE_LABEL


def _lead_guidance(*, gone: bool = False) -> UseGuidance:
    """The guidance of a meeting decision no person confirmed, decided with its facts."""
    head = {"status": "active", "source_class": "extracted", "requires_review": 0}
    facts = DiscussionFacts(unconfirmed=True, flags_open=False, source_gone=gone)
    return guidance_for_row(
        head | {"verified_by": ""},
        code_state="not_applicable",
        source_state="missing" if gone else "unknown",
        discussion=facts,
    )


# ------------------------------------------------------------------ hit lines


def _hit(**over: Any) -> dict[str, Any]:
    return {
        "memory_key": "store",
        "namespace": "eng",
        "memory_type": "decision",
        "content_excerpt": "pick a store => ClickHouse",
        "created_at": "2026-11-03",
        "stage": "decided",
        "use_guidance": {"next_step": "validate_lead"},
        **over,
    }


def test_a_loom_search_hit_line_reads_an_unconfirmed_decision_as_a_lead() -> None:
    from server.transport.mcp_tools import _memory_section_lines

    lines = _memory_section_lines({}, [_hit(**UNCONFIRMED)], 10)
    assert lines[1] == served_label.legend(["(unconfirmed meeting)"])
    assert served_label.UNCONFIRMED_PART in lines[1]
    assert lines[2] == "  - [store] (ns=eng) (unconfirmed meeting) pick a store => ClickHouse"
    # a confirmed one is followed as it reads, with no label and no legend
    confirmed = _memory_section_lines({}, [_hit(**CONFIRMED)], 10)
    assert not any("unconfirmed" in line for line in confirmed)


_FLAGS = [
    {
        "category": "number",
        "text": "18%",
        "suggestion": "",
        "reviewed": False,
        "offset_text": "12:34 into the recording",
    },
    {
        "category": "name",
        "text": "Russia",
        "suggestion": "",
        "reviewed": False,
        "offset_text": "12:34 into the recording",
    },
    {
        "category": "term_near",
        "text": "Russia",
        "suggestion": "Rusk",
        "reviewed": False,
        "offset_text": "12:34 into the recording",
    },
]
_CHECKS = [
    "Check the number 18% at 12:34 into the recording",
    "Check the name Russia at 12:34 into the recording, it may be Rusk",
]


def test_a_loom_search_hit_line_prints_its_open_check_flags_under_it() -> None:
    from server.transport.mcp_tools import _memory_section_lines

    lines = _memory_section_lines({}, [_hit(**UNCONFIRMED, check_flags=_FLAGS)], 10)
    at = next(i for i, line in enumerate(lines) if line.startswith("  - [store]"))
    assert lines[at + 1 : at + 3] == [f"    {c}" for c in _CHECKS]
    reviewed = [{**f, "reviewed": True} for f in _FLAGS]
    checked = _memory_section_lines({}, [_hit(**CONFIRMED, check_flags=reviewed)], 10)
    assert not any("Check the " in line for line in checked)


def test_the_reader_block_prints_a_decisions_open_check_flags_under_its_paragraph() -> None:
    from server.memory.app.ask.reader_render import render_reader_block
    from server.transport.mcp_tools import _memory_section_lines

    hit = _hit(**UNCONFIRMED, check_flags=_FLAGS)
    block = render_reader_block([hit])
    head, *checks = block.split("\n\n")[-1].splitlines()
    assert (
        head == "[2026-11-03] [store] (decision) (unconfirmed meeting) pick a store => ClickHouse"
    )
    assert checks == [f"  {c}" for c in _CHECKS]
    # loom_search's first page prints the block, check lines and all.
    lines = _memory_section_lines({"reader_block": block}, [hit], 10)
    assert lines[-1] == block
    reviewed = [{**f, "reviewed": True} for f in _FLAGS]
    assert "Check the " not in render_reader_block([_hit(**CONFIRMED, check_flags=reviewed)])


def test_the_reader_block_and_the_cli_label_an_unconfirmed_chat_decision() -> None:
    from server.cli.shell import _hit_label
    from server.memory.app.ask.reader_render import render_reader_block

    chat = _hit(origin="chat", confirmation={"state": "unconfirmed"})
    assert render_reader_block([chat]) == (
        f"{served_label.legend(['(unconfirmed chat)'])}\n\n"
        "[2026-11-03] [store] (decision) (unconfirmed chat) pick a store => ClickHouse"
    )
    assert _hit_label(chat) == "(unconfirmed chat)"
    assert _hit_label(_hit(origin="chat", confirmation={"state": "corrected"})) == ""
    assert _hit_label(_hit(origin="recorded", confirmation={"state": "unconfirmed"})) == ""


# ------------------------------------------------------------------ memory.for_file


class _FileCH:
    """The file listing's one statement, answering `rows`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return [dict(r) for r in self.rows]


def _file_row(key: str, memory_type: str = "decision", **over: Any) -> dict[str, Any]:
    return {
        "memory_key": key,
        "memory_type": memory_type,
        "value": json.dumps(f"{key} => ClickHouse"),
        "tags": [],
        "confidence": 0.9,
        "pinned": 0,
        "status_text": "active",
        "agent": "loom-decisions",
        "user_id": "-",
        "session_id": "-",
        "namespace": "eng",
        "source_class": "extracted",
        "requires_review": 0,
        "verified_by": "",
        "matched_files": ["src/a.py"],
        "actor": "worker:knowledge-source-sync",
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        "conflict_with": [],
        **over,
    }


def _meeting_trust(monkeypatch: pytest.MonkeyPatch, module: Any, **fields: Any) -> list[Any]:
    """`module.trust_fields` answers each decision as a meeting decision no person
    confirmed (with `fields` over it); the wanted fields of each call are recorded."""
    wanted: list[Any] = []

    async def trust(org: str, rows: list[Any], **kw: Any) -> dict[str, TrustFields]:
        wanted.append(kw.get("want"))
        return {
            str(r["memory_id"]): TrustFields(**({"origin": "meeting"} | fields))
            for r in rows
            if r.get("memory_type") == "decision"
        }

    monkeypatch.setattr(module, "trust_fields", trust)
    return wanted


async def test_a_file_block_labels_and_guides_an_unconfirmed_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pre-edit block prints a meeting decision no person confirmed with no
    label (its trust fields applied after the block was laid out), or its guidance is
    decided without them."""
    monkeypatch.setattr(mff, "get_client", lambda: _FileCH([_file_row("store")]))
    wanted = _meeting_trust(monkeypatch, mff)
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(org="o", namespace="eng", path="src/a.py")
    )
    (hit,) = out.hits
    assert hit.origin == "meeting" and hit.use_guidance is not None
    assert "discussion_unconfirmed" in hit.use_guidance.reasons
    assert "(unconfirmed meeting)" in out.rendered
    assert served_label.UNCONFIRMED_PART in out.rendered
    # one trust read, for what the hit serves and what its guidance is decided with
    (want,) = wanted
    assert decision_trust.GUIDANCE_WIRE <= want


async def test_a_file_block_prints_a_decisions_open_check_flags_under_its_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_trust import CheckFlagOut

    flags = [
        CheckFlagOut(
            field="outcome",
            quote_index=None,
            char_start=0,
            char_end=1,
            offset_ms=None,
            said_at=None,
            **f,
        )
        for f in _FLAGS
    ]
    monkeypatch.setattr(mff, "get_client", lambda: _FileCH([_file_row("store")]))
    _meeting_trust(monkeypatch, mff, check_flags=flags)
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(org="o", namespace="eng", path="src/a.py")
    )
    lines = out.rendered.splitlines()
    at = lines.index("- store [decision]: (unconfirmed meeting) store => ClickHouse")
    assert lines[at + 1 : at + 3] == [f"  {c}" for c in _CHECKS], out.rendered


async def test_a_listed_lesson_is_guided_with_its_decisions_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing a code answer's lessons and review briefs read (`listing_rows`, through
    `guided_file_rows`): fails when a kept decision whose transcript was removed reads
    `source_recheck_needed`, or an unconfirmed one reads no lead reason."""
    rows = [_file_row("kept"), _file_row("note", "semantic")]
    _meeting_trust(monkeypatch, mff, source_gone=True)
    await mff.guided_file_rows("o", rows)
    kept, note = (r["use_guidance"] for r in rows)
    assert {"discussion_unconfirmed", "source_removed"} <= set(kept.reasons)
    assert "source_recheck_needed" not in kept.reasons
    assert not {"discussion_unconfirmed", "source_removed"} & set(note.reasons)


def test_a_lesson_held_back_from_a_branch_keeps_its_decision_reasons() -> None:
    """`_held_back` rebuilds the guidance from its dump: the decision's facts survive."""
    guidance = _lead_guidance(gone=True).model_copy(
        update={"freshness": _lead_guidance().freshness.model_copy(update={"code": "fresh"})}
    )
    out = path_lessons._held_back({"code_state": "fresh", "use_guidance": guidance.model_dump()})
    reasons = out["use_guidance"]["reasons"]
    assert out["use_guidance"]["freshness"]["code"] != "fresh"
    assert "discussion_unconfirmed" in reasons and "source_removed" in reasons


# ------------------------------------------------------------------ the stack's guidance read


async def test_the_stack_guides_each_row_with_its_trust_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pinned or recent decision's guidance is decided without its trust
    fields, or the trust read is not handed back aligned with the rows."""

    async def states(org: str, rows: list[Any], **_: Any) -> list[Any]:
        return ["not_applicable"] * len(rows)

    async def notes(org: str, rows: list[Any], **_: Any) -> list[Any]:
        return [None] * len(rows)

    for name in ("guidance_code_states", "guidance_source_states", "guidance_event_flags"):
        monkeypatch.setattr(stack, name, states if "states" in name else notes)
    monkeypatch.setattr(stack, "row_flags", notes)
    _meeting_trust(monkeypatch, stack)
    rows = [_file_row("store"), _file_row("note", "semantic")]
    read = await stack.recall_guidance_with_events("o", rows)
    decision, note = read.guidance
    assert "discussion_unconfirmed" in decision.reasons
    assert "discussion_unconfirmed" not in note.reasons
    assert read.trust[0] is not None and read.trust[0].origin == "meeting"
    assert read.trust[1] is None


# ------------------------------------------------------------------ context.pack


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _stack_entries(monkeypatch: pytest.MonkeyPatch, *entries: _StackEntry) -> None:
    async def handler(_input: Any) -> MemoryStackOutput:
        return MemoryStackOutput(
            entries=list(entries),
            tokens_used=sum(e.tokens for e in entries),
            tokens_budget=900,
            truncated=False,
            section_counts={"pinned": len(entries)},
        )

    install_pack_target(monkeypatch, "server.memory.app.stack.handle_memory_stack", handler)


def _decision_entry(key: str, state: str, guidance: UseGuidance | None) -> _StackEntry:
    entry = _StackEntry(
        section="pinned",
        memory_key=key,
        memory_type="decision",
        value=f"{key} on ClickHouse",
        tokens=8,
        pinned=True,
        actor="worker:knowledge-source-sync",
        use_guidance=guidance,
    )
    entry.origin = "meeting"
    entry.confirmation = Confirmation(state=state)
    return entry


def test_the_memory_stack_labels_an_unconfirmed_and_a_source_gone_decision(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead = _decision_entry("store", "unconfirmed", _lead_guidance(gone=True))
    confirmed = _decision_entry("queue", "confirmed", None)
    _stack_entries(monkeypatch, lead, confirmed)
    section = world.pack().sections["memory_stack"].splitlines()
    legend = section[0]
    assert served_label.UNCONFIRMED_PART in legend and served_label.SOURCE_GONE_PART in legend
    assert section[1] == (
        f"- [pinned/store by=worker:knowledge-source-sync{GONE}] (unconfirmed meeting)"
        " store on ClickHouse"
    )
    assert section[2] == "- [pinned/queue by=worker:knowledge-source-sync] queue on ClickHouse"


def _listed_decision(namespace: str, key: str) -> Any:
    """A mined meeting decision as the listing reads it, with a stored row's dump."""
    mid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{key}"))
    return _stored(
        _row(
            namespace,
            key,
            f"{key} => ClickHouse",
            memory_type="decision",
            agent="loom-decisions",
            memory_id=mid,
            source_class="extracted",
            requires_review=False,
            verified_by="",
            verified_sha256="",
            files=[],
        )
    )


def test_startup_recall_and_other_namespaces_pins_label_an_unconfirmed_decision(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query-less session start meets recent mined decisions in these two sections
    alone: fails when one prints with no label or no `source_gone=true`."""
    _meeting_trust(monkeypatch, stack, source_gone=True)
    world.rows[HOME] = [_listed_decision(HOME, "store")]
    world.take_up("team", rows=[_listed_decision("team", "queue")])
    out = world.pack()
    for name, key in (("memories", "home/store"), ("other_namespaces", "team/queue")):
        lines = out.sections[name].splitlines()
        assert served_label.UNCONFIRMED_PART in lines[0], name
        assert served_label.SOURCE_GONE_PART in lines[0], name
        (line,) = [x for x in lines if f"memory:{key}" in x]
        assert f"{GONE}] (unconfirmed meeting) " in line, line
    guided = [g for g in out.use_guidance if g.citation == "memory:home/store"]
    assert guided and "discussion_unconfirmed" in guided[0].use_guidance.reasons


def test_a_recalled_hit_says_source_gone_in_its_bracket() -> None:
    """`_hit_evidence`: a decision hit whose guidance names `source_removed` prints the
    bracket label, and its legend part, before its text."""
    hit = type(
        "Hit",
        (),
        {
            "namespace": "eng",
            "memory_key": "store",
            "memory_type": "decision",
            "content_excerpt": "pick a store => ClickHouse",
            "source": "fact",
            "_row_tags": (),
            "origin": "meeting",
            "confirmation": Confirmation(),
            "use_guidance": _lead_guidance(gone=True),
        },
    )()
    item = context_pack._hit_evidence(hit, "eng", group="fact:eng", score=0.9, author="")
    assert item.discussion_labels == GONE
    assert item.served_label == "(unconfirmed meeting)"
    rendered = pack_evidence([item], char_budget=2000).rendered
    assert f"{GONE}] (unconfirmed meeting) " in rendered
    assert served_label.SOURCE_GONE_PART in rendered


# ------------------------------------------------------------------ memory.get fields


class _RowReads:
    """The trust and guidance reads of a single-row read, counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []

        async def read(name: str, n: int) -> list[Any]:
            self.calls.append(name)
            return ["not_applicable"] * n

        async def code(org: str, heads: list[Any]) -> list[str]:
            return await read("code", len(heads))

        async def source(org: str, heads: list[Any]) -> list[str]:
            return await read("source", len(heads))

        async def events(org: str, heads: list[Any], **_: Any) -> list[Any]:
            self.calls.append("events")
            return [None] * len(heads)

        async def trust(org: str, rows: list[Any], **kw: Any) -> dict[str, TrustFields]:
            self.calls.append("trust")
            return {str(r.memory_id): TrustFields(origin="meeting") for r in rows}

        monkeypatch.setattr(decision_trust, "guidance_code_states", code)
        monkeypatch.setattr(decision_trust, "guidance_source_states", source)
        monkeypatch.setattr(decision_trust, "guidance_event_flags", events)
        monkeypatch.setattr(decision_trust, "trust_fields", trust)


def _decision_row() -> MemoryRow:
    return MemoryRow(
        memory_id=str(uuid.UUID(int=9)),
        org="o",
        namespace="eng",
        agent="loom-decisions",
        user_id="-",
        session_id="-",
        memory_key="store",
        memory_type="decision",
        value="pick a store => ClickHouse",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 11, 3, tzinfo=UTC),
        expires_at=None,
        source_class="extracted",
        status="active",
    )


@pytest.mark.parametrize(
    ("fields", "guided", "reads"),
    [
        (None, True, True),
        (["value"], False, False),
        (["use_guidance"], True, True),
        (["origin"], False, True),
    ],
)
def test_memory_get_reads_the_guidance_only_when_its_fields_want_it(
    monkeypatch: pytest.MonkeyPatch, fields: list[str] | None, guided: bool, reads: bool
) -> None:
    """`fields=['value']` reads nothing, `fields=['use_guidance']` reads the trust fields
    its guidance is decided with, and `fields=['origin']` reads them with no guidance."""
    seen = _RowReads(monkeypatch)
    out = asyncio.run(row_trust("o", _decision_row(), fields, guidance_op="memory.get"))
    guidance = out.guidance()
    assert (guidance is not None) == guided
    assert ("trust" in seen.calls) == reads
    assert ("code" in seen.calls) == guided
    if guided:
        assert guidance is not None and "discussion_unconfirmed" in guidance.reasons
