"""The recorder (`user_corrections.record`): a session capture asked for user corrections
(`user_corrections.should_ask`) writes one row per user turn it examined and one per
correction that holds, through the refusal fence, and retires the correction an earlier
examination found in a turn it did not report; every gate that says no, and a
corrections call left unanswered, writes nothing, and no failure fails the capture.
CH-free, but for one case that reads its rows back on clickhouse-local."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.llm import customer
from server.llm.fake import FakeLLMClient
from server.memory.app import user_corrections as app
from server.memory.app import user_corrections_ops as ops
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import user_corrections as uc
from server.memory.domain.provenance import pipeline_session_owner_var
from server.memory.store import read_receipts, refusals
from server.memory.store import user_corrections as store
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

CODING = ["source:claude-code", "lineage:abc", "repo:r1"]
MSGS = [
    {"role": "assistant", "content": "I'll install it with npm.", "msg_id": "S-1-t0"},
    {
        "role": "user",
        "content": "no, use pnpm not npm",
        "msg_id": "S-1-t1",
        "timestamp": "2026-11-18T10:00:00Z",
    },
    {"role": "assistant", "content": "Switched to pnpm.", "msg_id": "S-1-t2"},
    {"role": "user", "content": "run the tests first", "msg_id": "S-1-t3"},
]
ITEM = {"turn": 1, "subject": "package_manager", "claim": "npm", "instruction": "Use pnpm."}
HEAD = {"memory_key": "package_manager", "value": "Use npm.", "content_sha256": "a" * 64}
# The table's read, before a case swaps in the fake.
ROWS_TO_REWRITE = store.rows_to_rewrite


class _Recorder:
    """What the recorder reads, answered, and what it writes and counts, kept."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.counting = True
        self.fleet = True
        self.recording = False
        self.blacklisted: object = None
        self.forgotten: set[str] = set()
        self.read: set[str] = set()
        self.insert_error: Exception | None = None
        self.live: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.drops: list[tuple[str, str, int]] = []
        self.partials: list[str] = []
        self.q2: list[tuple[Any, ...]] = []

        async def counting(org: str, namespace: str) -> bool:
            return self.counting

        async def recording(org: str, namespace: str) -> bool:
            return self.recording

        async def find_match(**kw: Any) -> object:
            return self.blacklisted

        async def without_forgotten(ch: Any, items: list[Any], rows: Any) -> tuple[list, list]:
            gone = [r for r in items if r["claim"] in self.forgotten]
            return [r for r in items if r not in gone], gone

        async def insert(rows: list[dict[str, Any]], **kw: Any) -> None:
            if self.insert_error:
                raise self.insert_error
            self.rows.extend(rows)

        async def rows_to_rewrite(org: str, ns: str, by: str, **kw: Any) -> list[dict[str, Any]]:
            self.reads.append({"by": by, **kw})
            return [r for r in self.live if r["event_id"] in kw["events"]]

        async def keys_read(*args: Any, **kw: Any) -> set[str]:
            self.q2.append((*args, kw))
            return set(self.read)

        def drop(*, stage: str, reason: str, n: int = 1) -> None:
            self.drops.append((stage, reason, n))

        from server.knowledge.app import conversations

        monkeypatch.setattr(app, "counting", counting)
        monkeypatch.setattr(app, "every_live_replica_at", lambda migration: self.fleet)
        monkeypatch.setattr(conversations, "namespace_recording_enabled", recording)
        monkeypatch.setattr(app, "find_match", find_match)
        monkeypatch.setattr(refusals, "without_forgotten", without_forgotten)
        monkeypatch.setattr(store, "insert", insert)
        monkeypatch.setattr(store, "rows_to_rewrite", rows_to_rewrite)
        monkeypatch.setattr(read_receipts, "keys_read_in_session", keys_read)
        monkeypatch.setattr(app, "record_memory_drop", drop)
        monkeypatch.setattr(
            app.degradations, "partial", lambda op, kind, e=None: self.partials.append(kind)
        )

    def kind(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["kind"] == kind]


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    return _Recorder(monkeypatch)


def _state(items: list[dict[str, Any]] | None = None, **over: Any) -> WorkflowState:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="a",
        session_id="S-1",
        run_id="run-1",
        messages=MSGS,
        extra_tags=list(CODING),
        count_user_corrections=True,
        user_corrections=[ITEM] if items is None else items,
        observation_date="2026-11-18",
    )
    return WorkflowState(**{**base, **over})


async def _record(
    state: WorkflowState | None = None,
    msgs: list[dict[str, Any]] = MSGS,
    evidence: list[str] | None = None,
) -> None:
    """The fetch step's decision, then the recorder, as a capture runs them."""
    state = state or _state()
    state.ask_user_corrections = await app.should_ask(state)
    await app.record(state, msgs, evidence or [])


async def test_capture_writes_turns_and_the_correction(rec: _Recorder) -> None:
    await _record(evidence=["ev-1", "ev-2", "ev-3", "ev-4"])
    turns = rec.kind("turn")
    assert [t["msg_id"] for t in turns] == ["S-1-t1", "S-1-t3"]
    (event,) = rec.kind("correction")
    assert event["subject"] == "package_manager" and event["instruction"] == "Use pnpm."
    assert event["msg_id"] == "S-1-t1" and event["evidence_id"] == "ev-2"
    assert event["observed_at"] == datetime(2026, 11, 18, 10)
    assert turns[1]["observed_at"] == datetime(2026, 11, 18)  # its capture's date
    assert event["event_id"] == uc.event_id("o", "n", "S-1", "S-1-t1", "correction")
    assert event["event_id"] != turns[0]["event_id"]
    assert event["group_key"] == uc.group_key("repo:r1", "", "", "package_manager")
    assert event["repo_tag"] == "repo:r1" and event["run_id"] == "run-1"
    assert event["source_class"] == "derived" and event["version"] == uc.CAPTURE_VERSION
    assert (event["agent"], event["user_id"], event["session_id"]) == ("a", "-", "S-1")
    assert event["excerpt"] == "" and event["served"] == 0 and event["memory_key"] == ""
    # Every column is set: the builder's defaults fill what a row does not name.
    assert set(event) == set(store.COLS)


async def _fake_items(msgs: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """What the corrections call, answered by the fake model, lists for `msgs`."""
    return (await app.find_corrections(_state(messages=msgs, ask_user_corrections=True))).items


@pytest.fixture
def no_customer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _named() -> None:
        return None

    monkeypatch.setattr(customer, "require", _named)
    monkeypatch.setattr(app, "_extractor_client", lambda **_: FakeLLMClient())


async def test_one_correction_one_event(rec: _Recorder, no_customer: None) -> None:
    items = await _fake_items(MSGS)
    await _record(_state(items))
    (event,) = rec.kind("correction")
    assert event["msg_id"] == "S-1-t1" and event["instruction"] == "use pnpm not npm"
    assert len(rec.kind("turn")) == 2


async def test_instruction_that_corrects_nothing_is_no_event(
    rec: _Recorder, no_customer: None
) -> None:
    msgs = [MSGS[2], MSGS[3]]
    items = await _fake_items(msgs)
    assert items == []
    await _record(_state(items, messages=msgs), msgs)
    assert rec.kind("correction") == [] and len(rec.kind("turn")) == 1


@pytest.mark.parametrize(
    "why", ["sdk", "setting_off", "conversation", "switch_off", "extraction_off"]
)
async def test_sdk_caller_writes_nothing(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    state = _state()
    state.user_corrections = None  # not asked: no corrections call either
    # Mid-rollout too: a capture a switch holds back notes no `user_corrections_unrecorded`.
    rec.fleet = False
    if why == "sdk":
        state.count_user_corrections = False
    elif why == "setting_off":
        monkeypatch.setattr(settings, "memory_user_corrections_enabled", False)
        rec.counting = False  # `counting` reads the setting
    elif why == "conversation":
        state.extra_tags = ["repo:r1"]
    elif why == "switch_off":
        rec.counting = False
    else:
        # No model reads a session capture: nobody was asked.
        monkeypatch.setattr(settings, "memory_extract_session_captures", False)
    await _record(state)
    assert state.ask_user_corrections is False
    assert rec.rows == [] and rec.drops == [] and rec.partials == []


async def test_unanswered_call_writes_nothing(rec: _Recorder) -> None:
    """A corrections call that failed or listed nothing parseable (`find_corrections` notes it) leaves
    the window unexamined: no turn row reads as a turn without a correction."""
    state = _state()
    state.user_corrections = None
    await _record(state)
    assert state.ask_user_corrections is True
    assert rec.rows == [] and rec.drops == [] and rec.partials == []


async def test_fleet_behind_records_degradation(rec: _Recorder) -> None:
    rec.fleet = False
    state = _state()
    await _record(state)
    assert state.ask_user_corrections is False
    assert rec.rows == [] and rec.partials == ["user_corrections_unrecorded"]


async def test_namespace_read_failure_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.app import user_corrections_switch as switch
    from server.identity.store import namespaces

    async def broken(org: str, namespace: str, column: str) -> bool | None:
        raise TimeoutError("namespaces unread")

    monkeypatch.setattr(namespaces, "switch", broken)
    assert await switch.counting("o", "n") is False
    # Not asked, so no served heads either.
    assert await app.should_ask(_state()) is False


async def test_namespace_off_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.app import user_corrections_switch as switch
    from server.identity.store import namespaces

    reads: list[str] = []

    async def stored(org: str, namespace: str, column: str) -> bool | None:
        assert column == "user_corrections"
        reads.append(namespace)
        return {"off": False, "on": True}.get(namespace)

    monkeypatch.setattr(namespaces, "switch", stored)
    assert await switch.counting("o", "off") is False
    assert await switch.counting("o", "on") is True
    assert await switch.counting("o", "unset") is True  # NULL: the deployment's default
    assert await switch.counting("o", "off") is False  # cached
    assert reads == ["off", "on", "unset"]


async def test_switch_line_never_examined(rec: _Recorder) -> None:
    msgs = [
        MSGS[0],
        {"role": "user", "content": "loom: off-record", "msg_id": "S-1-t1"},
        MSGS[2],
        {"role": "user", "content": "   ", "msg_id": "S-1-t3"},
    ]
    await _record(_state([ITEM], messages=msgs), msgs)
    assert rec.rows == []
    assert ("user_corrections", "switch_turn", 1) in rec.drops


async def test_one_item_per_turn(rec: _Recorder) -> None:
    await _record(_state([ITEM, {**ITEM, "subject": "npm_usage"}]))
    assert [e["subject"] for e in rec.kind("correction")] == ["package_manager"]
    assert ("user_corrections", "second_item", 1) in rec.drops


async def test_event_id_stable_across_replays(rec: _Recorder) -> None:
    await _record()
    await _record(_state([{**ITEM, "subject": "npm_vs_pnpm"}]))
    first, second = rec.kind("correction")
    assert first["event_id"] == second["event_id"] and first["subject"] != second["subject"]
    # A replay writes the capture's version, which any later rewrite (a dismiss) outranks.
    assert first["version"] == second["version"] == 1


def _correction_id(m: dict[str, Any]) -> str:
    return uc.event_id("o", "n", "S-1", uc.turn_key(m), "correction")


async def test_turn_no_longer_reported_retires_its_correction(rec: _Recorder) -> None:
    """A replayed or re-extracted window whose call examines a turn and does not report it
    writes the turn's earlier correction again as none: dismissed by the process, without
    its text, at the capture's version, so a capture that reports it again replaces it."""
    await _record()
    (first,) = rec.kind("correction")
    rec.rows.clear()
    rec.live = [first]
    await _record(_state([]))
    assert len(rec.kind("turn")) == 2
    (retired,) = rec.kind("correction")
    assert retired == {
        **first,
        "claim": "",
        "instruction": "",
        "excerpt": "",
        "dismissed": 1,
        "dismissed_by": uc.REEXAMINED_BY,
        "version": uc.CAPTURE_VERSION,
    }
    # Both examined turns are read, for the capture's author only.
    assert rec.reads[-1] == {
        "by": "event",
        "author": first["author"],
        "events": [_correction_id(MSGS[1]), _correction_id(MSGS[3])],
    }


async def test_reported_or_unexamined_turn_keeps_its_correction(rec: _Recorder) -> None:
    await _record()
    (first,) = rec.kind("correction")
    rec.live = [first]
    # Reported again: only the other examined turn is read, and the row is written afresh.
    rec.rows.clear()
    await _record()
    assert rec.reads[-1]["events"] == [_correction_id(MSGS[3])]
    assert rec.kind("correction") == [first]
    # A window whose call was not shown the turn (no assistant turn before it) leaves it.
    rec.rows.clear()
    reads = len(rec.reads)
    await _record(_state([], messages=[MSGS[1]]), [MSGS[1]])
    assert rec.kind("correction") == [] and len(rec.reads) == reads


async def test_listed_turn_keeps_its_correction_though_its_item_does_not_hold(
    rec: _Recorder,
) -> None:
    """A turn the call lists an item for was reported, even when the item does not hold
    (a subject `SUBJECT_RE` refuses, no instruction) or is past `MAX_ITEMS`: its earlier
    correction is neither read nor retired, and only a turn listed nowhere is."""
    await _record()
    (first,) = rec.kind("correction")
    rec.live = [first]
    for items in (
        [{**ITEM, "subject": "package-manager"}],
        [{**ITEM, "instruction": " "}],
        [{**ITEM, "turn": 3}] * uc.MAX_ITEMS + [ITEM],
    ):
        rec.rows.clear()
        reads = len(rec.reads)
        await _record(_state(items))
        assert all(r["event_id"] != first["event_id"] for r in rec.rows)
        assert all(_correction_id(MSGS[1]) not in r["events"] for r in rec.reads[reads:])
    assert ("user_corrections", "subject", 1) in rec.drops
    assert ("user_corrections", "instruction", 1) in rec.drops


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_latest_examination_stands_in_the_table(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On the real table: a re-extract that no longer reports a turn leaves no correction
    counted or listed, one that reports it again counts it again, and a person's dismissal
    outlives both."""
    kept = KeptCH(tmp_path, ddl("memory_user_corrections"))

    async def insert(rows: list[dict[str, Any]], **kw: Any) -> None:
        await kept.insert(store.TABLE, rows)

    monkeypatch.setattr(store, "_default_client", lambda: kept)
    monkeypatch.setattr(store, "rows_to_rewrite", ROWS_TO_REWRITE)
    monkeypatch.setattr(store, "insert", insert)
    since = datetime(2026, 11, 16)

    async def counted() -> tuple[int, int, list[bool]]:
        (week,) = await store.weekly_counts("o", "n", since)
        listed = await store.corrections(
            "o", "n", author=None, since=since, include_dismissed=True, limit=10
        )
        return int(week["corrections"]), int(week["turns"]), [r["dismissed"] for r in listed]

    await _record()
    assert await counted() == (1, 2, [0])
    await _record(_state([]))
    assert await counted() == (0, 2, [])
    await _record()
    assert await counted() == (1, 2, [0])
    # The dismiss op's rewrite, at a version above every capture's.
    live = await store.rows_to_rewrite(
        "o", "n", "event", author=None, events=[_correction_id(MSGS[1])]
    )
    await ops._rewrite(live, dismissed=1, dismissed_by="user:dana")
    await _record(_state([]))
    await _record()
    assert await counted() == (0, 2, [1])


async def test_turn_key_fallback(rec: _Recorder) -> None:
    bare = [{k: v for k, v in m.items() if k not in ("msg_id", "timestamp")} for m in MSGS]
    await _record(_state(messages=bare), bare)
    (event,) = rec.kind("correction")
    assert event["msg_id"] == "" and event["observed_at"] == datetime(2026, 11, 18)
    assert event["event_id"] == uc.event_id("o", "n", "S-1", uc.turn_key(bare[1]), "correction")


async def test_excerpt_only_when_recording(rec: _Recorder) -> None:
    long = [MSGS[0], {**MSGS[1], "content": "no, use pnpm. " + "y" * 600}]
    rec.recording = True
    await _record(_state(messages=long), long)
    (event,) = rec.kind("correction")
    assert event["excerpt"] == long[1]["content"][: uc.EXCERPT_CHARS]
    rec.rows.clear()
    rec.recording = False
    await _record(_state(messages=long), long)
    assert rec.kind("correction")[0]["excerpt"] == ""


async def test_blacklisted_text_blanked(rec: _Recorder) -> None:
    rec.blacklisted = object()
    await _record()
    (event,) = rec.kind("correction")
    assert (event["claim"], event["instruction"], event["excerpt"]) == ("", "", "")
    assert event["subject"] == "package_manager"  # the event still counts
    assert ("user_corrections", "blacklist", 1) in rec.drops


async def test_forgotten_text_blanked(rec: _Recorder) -> None:
    rec.forgotten = {"npm"}
    await _record()
    (event,) = rec.kind("correction")
    assert (event["claim"], event["instruction"]) == ("", "")
    assert len(rec.kind("turn")) == 2
    assert ("user_corrections", "forgotten", 1) in rec.drops


async def test_contradicted_key_served_or_read(rec: _Recorder) -> None:
    item = {**ITEM, "contradicts": 0}
    # Shown as a nearest row and never served: one receipt read decides.
    rec.read = {"package_manager"}
    await _record(_state([item], existing_memories=[HEAD]))
    (event,) = rec.kind("correction")
    assert event["memory_key"] == "package_manager" and event["served"] == 1
    assert event["memory_sha256"] == "a" * 64
    ((org, ns, keys, since, kw),) = rec.q2
    assert keys == ["package_manager"] and kw == {"session_id": "S-1", "run_id": "run-1"}
    assert since == datetime(2026, 11, 17, 10)
    rec.rows.clear()
    rec.read = set()
    await _record(_state([item], existing_memories=[HEAD]))
    assert rec.kind("correction")[0]["served"] == 0
    # A served head needs no read.
    rec.rows.clear()
    rec.q2.clear()
    await _record(_state([item], served_heads=[HEAD], served_keys=["package_manager"]))
    assert rec.kind("correction")[0]["served"] == 1 and rec.q2 == []


@pytest.mark.parametrize(
    ("sid", "run", "named"),
    [
        ("S-1", "run-1", {"session_id": "S-1", "run_id": "run-1"}),
        ("S-1", "-", {"session_id": "S-1"}),
    ]
    + [("-", "run-1", {"run_id": "run-1"}), ("-", "-", {})],
)
async def test_session_read_matches_named_ids_only(
    sid: str, run: str, named: dict[str, str]
) -> None:
    """A read that named no session or run is stored under '-', so matching '-' would mark
    served a key this session never read."""
    ch = RecordingCH().on("FROM loom.read_receipts", [{"item_key": "package_manager"}])
    got = await read_receipts.keys_read_in_session(
        "o", "n", ["package_manager"], datetime(2026, 11, 1), session_id=sid, run_id=run, ch=ch
    )
    stmts = ch.statements("FROM loom.read_receipts")
    if not named:
        assert got == set() and stmts == []
        return
    (stmt,) = stmts
    assert got == {"package_manager"}
    for col in ("session_id", "run_id"):
        assert (f"{col} = {{{col}:String}}" in stmt.sql) is (col in named)
    assert {c: stmt.params[c] for c in named} == named


async def test_author_is_session_owner_on_replay(rec: _Recorder) -> None:
    token = pipeline_session_owner_var.set("human:dana@example.com")
    try:
        await _record()
    finally:
        pipeline_session_owner_var.reset(token)
    assert {r["author"] for r in rec.rows} == {"human:dana@example.com"}


@pytest.mark.parametrize("fails", ["insert", "blacklist read"])
async def test_recorder_error_never_fails_capture(
    rec: _Recorder, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    if fails == "insert":
        rec.insert_error = RuntimeError("ClickHouse down")
    else:

        async def unread(**kw: Any) -> object:
            raise TimeoutError("blacklist unread")

        monkeypatch.setattr(app, "find_match", unread)
    await _record()  # raises nothing
    # A read the rows need loses them as a failed write does. Its own name: a lost record
    # is no rollout in progress (`user_corrections_unrecorded`).
    assert rec.rows == [] and rec.partials == ["user_corrections_record_failed"]


async def test_insert_goes_through_content_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    fenced: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert_content_rows(ch: Any, table: str, rows: list[dict[str, Any]]) -> None:
        fenced.append((table, list(rows)))

    monkeypatch.setattr(refusals, "insert_content_rows", insert_content_rows)
    row = store.event_row(org="o", namespace="n", kind="correction", claim="npm")
    await store.insert([row], ch=object())  # type: ignore[arg-type]
    await store.insert([], ch=object())  # type: ignore[arg-type]
    assert fenced == [("loom.memory_user_corrections", [row])]
    with pytest.raises(TypeError, match="no such user-correction column: nope"):
        store.event_row(nope=1)
    # The fence reads the event's text columns as content.
    assert refusals._raw_content_values({**row, "instruction": "pnpm", "excerpt": "x"}) == [
        "npm",
        "pnpm",
        "x",
    ]
    assert json.loads(refusals.content_policy_row(row, ["npm"])["value"]) == ["npm"]
