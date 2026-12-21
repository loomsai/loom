"""Removal requests: filing one as a viewer (the target read as the caller reads it, the id
a link and its address share, a declined one asked again), resolving one with
`resolution_action` through `knowledge.reports.update`, and a speaker erasure that takes
one and resolves it when it finishes.

These tests fail when a removal request is filed before every replica stores its columns,
when an item the caller cannot read is told apart from an absent one, when the note is
hashed into the id, when a request resolves while what was done has not finished, when a
speaker erasure the caller may not name is told apart from an unknown one, and when a
failed erasure registration leaves a request taken by it."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch, pg
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import handlers as erasure_handlers
from server.erasure.app import hold_waits, speaker_saga
from server.erasure.store import hold_waits as hold_waits_store
from server.knowledge.api.models_reports import (
    KnowledgeReportsEvidenceInput,
    KnowledgeReportsRequestRemovalInput,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.app import document_removals, document_state, record_writes
from server.knowledge.app import removal_requests as app
from server.knowledge.app import reports as reports_app
from server.knowledge.domain import reports as rules
from server.knowledge.domain.removals import Removal
from server.knowledge.store import pg_reports
from server.knowledge.store import reports as reports_store

ORG, NS = "acme", "team"
ADDRESS = "zoom://acme/weekly-2026-11-03"
LINK = "https://acme.slack.com/archives/C0123ABCD/p1700000000123456"
THREAD = "slack://T1/C0123ABCD/1700000000.123456"
ERASURE = "3f1c2f0e-7b0a-4c59-9d0e-2a4c8f1e5b77"
OTHER_ERASURE = "9a9a2f0e-7b0a-4c59-9d0e-2a4c8f1e5b77"
ANA, OLGA, BOB = "ana@acme.com", "olga@acme.com", "bob@acme.com"
# The failure reason of a saga the recovery worker abandoned (`recovery._abandon`).
ABANDONED = "max_attempts (5) exceeded; last: purge: TimeoutError"
# The reads the `world` fixture answers, as the server makes them (read at import, before
# the unit conftest stubs the report store's).
STATUS_AS_CALLER = erasure_handlers.speaker_status_as_caller
ERASURES_WAITING = hold_waits.erasures_waiting
TAKEN_READS = (
    reports_store.taken_by_erasure,
    reports_store.completed_taking,
    reports_store.taken_by_document,
)


class _World:
    """The report store as its latest versions, and what the request reads: documents by
    address, links to addresses, memory rows by id, speaker erasures, removal records, and
    document heads."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.inserts: list[dict[str, Any]] = []
        self.reads = 0
        self.person = ANA
        self.held = True
        self.addresses: dict[str, str] = {ADDRESS: ADDRESS, THREAD: THREAD, LINK: THREAD}
        self.documents: dict[str, dict[str, Any]] = {
            ADDRESS: {"ingested_format": "transcript"},
            THREAD: {"source_kind": "slack"},
            "docs/handbook.md": {},
        }
        self.memories: dict[str, SimpleNamespace] = {}
        self.erasures: dict[str, SimpleNamespace] = {}
        self.waiting: set[str] = set()
        self.records: dict[str, Removal] = {}
        self.heads: dict[str, bool] = {}
        self.cited: dict[str, str] = {}
        self.copies_asked: list[Any] = []
        # The people each fenced write waited for, and the time it waited from, in the
        # order written.
        self.fenced: list[set[str]] = []
        self.since: list[int] = []
        # Under the Postgres authority: the reports the first boot copied, the frozen notes
        # rewritten, changes another writer makes to a head before a write lands, and the
        # writes in order.
        self.copied: set[str] = set()
        self.rewritten: list[str] = []
        self.moves: list[dict[str, Any]] = []
        self.writes: list[str] = []

    # reports_store
    async def latest(self, org: str, namespace: str, report_id: str, **_: Any) -> Any:
        self.reads += 1
        row = self.rows.get(report_id)
        return dict(row) if row and row["namespace"] == namespace else None

    async def latest_in(self, org: str, namespaces: list[str], report_id: str) -> Any:
        row = self.rows.get(report_id)
        return dict(row) if row and row["namespace"] in namespaces else None

    async def insert_version(self, row: dict[str, Any], **_: Any) -> None:
        self.inserts.append(dict(row))
        self.rows[row["report_id"]] = dict(row)

    def _taken(self, kinds: Collection[str]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """(row, action) of each taken removal request whose action is one of `kinds`."""
        out = []
        for r in self.rows.values():
            action = json.loads(r["resolution_action"] or "{}")
            if r["kind"] == "remove" and r["state"] == "taken" and action.get("kind") in kinds:
                out.append((r, action))
        return out

    async def taken_by_erasure(
        self,
        org: str,
        erasure_id: str,
        *,
        after: tuple[str, str] = ("", ""),
        limit: int = reports_store.TAKEN_PAGE,
    ) -> list[tuple[str, str]]:
        self.reads += 1
        keys = sorted(
            (r["namespace"], r["report_id"])
            for r, action in self._taken(("speaker_erasure",))
            if action["ref"] == erasure_id
        )
        return [k for k in keys if k > after][:limit]

    async def completed_taking(self, org: str, erasure_ids: list[str]) -> set[str]:
        self.reads += 1
        return {
            action["ref"]
            for _, action in self._taken(("speaker_erasure",))
            if action["ref"] in erasure_ids and action.get("saga") == rules.SAGA_COMPLETED
        }

    async def taken_by_document(
        self, org: str, namespace: str, addresses: list[str], *, after: str = ""
    ) -> list[str]:
        self.reads += 1
        ids = sorted(
            r["report_id"]
            for r, action in self._taken(("rule_added", "deleted_for_good"))
            if r["namespace"] == namespace and action.get("address") in addresses
        )
        return [i for i in ids if i > after][: reports_store.TAKEN_PAGE]

    def report(self, report_id: str = "rep-1", **over: Any) -> dict[str, Any]:
        """A removal request about the transcript, filed by Ana, stored."""
        row = {
            **reports_app.blank_version(ORG, NS, ANA),
            "report_id": report_id,
            "version": 3,
            "kind": "remove",
            "remove_what": "item",
            "target_kind": "document",
            "target_key": ADDRESS,
            **over,
        }
        self.rows[report_id] = row
        return row

    def erasure(
        self,
        erasure_id: str,
        status: str,
        namespaces: list[str],
        org: str = ORG,
        failure_reason: str | None = None,
    ) -> None:
        scope = json.dumps({"namespaces": namespaces, "emails": 1})
        self.erasures[erasure_id] = SimpleNamespace(
            org=org, scope_value=scope, status=status, failure_reason=failure_reason
        )


def _record(state: str, kind: str = "privacy", uri: str = ADDRESS) -> Removal:
    return Removal(
        removal_id="rm-1",
        kind=kind,
        cause="rule",
        state=state,
        source_name="board-calls",
        item_type="meeting_transcript",
        item_time=None,
        hold_ids=(),
        pass_id="",
        source_uri=uri,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    for name in (
        "latest",
        "latest_in",
        "insert_version",
        "taken_by_erasure",
        "completed_taking",
        "taken_by_document",
    ):
        monkeypatch.setattr(reports_store, name, getattr(w, name))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))

    async def person(org: str) -> str:
        return w.person

    monkeypatch.setattr(record_writes, "person", person)

    @asynccontextmanager
    async def claim(name: str) -> AsyncIterator[bool]:
        yield w.held

    monkeypatch.setattr(record_writes, "claim", claim)

    async def fenced(row: dict[str, Any], started_s: int, people: set[str], **kw: Any) -> None:
        w.fenced.append(set(people))
        w.since.append(started_s)
        await kw["insert"](row)

    monkeypatch.setattr(record_writes, "fenced_insert", fenced)

    from server.knowledge.app import document_reads, sources

    async def address_of(org: str, namespace: str, value: str) -> str | None:
        return w.addresses.get(value)

    monkeypatch.setattr(sources, "document_address", address_of)

    async def copy(org: str, namespace: str, address: str, owner: Any, **_: Any) -> Any:
        w.copies_asked.append(owner)
        meta = w.documents.get(address)
        if meta is None:
            return None
        doc = SimpleNamespace(metadata=json.dumps(meta), revision=2, content_sha256="c" * 64)
        return doc, "copy-1"

    monkeypatch.setattr(document_reads, "document_copy", copy)

    from server.memory.app import handlers as memory_handlers

    async def by_id(input: Any) -> Any:
        return w.memories.get(input.memory_id, SimpleNamespace(found=False, namespace=None))

    monkeypatch.setattr(memory_handlers, "handle_memory_get_by_id", by_id)

    async def status(erasure_id: str) -> Any:
        return w.erasures.get(erasure_id)

    monkeypatch.setattr(erasure_handlers, "speaker_status_as_caller", status)

    async def waiting(org: str, ids: list[str]) -> set[str]:
        return w.waiting & set(ids)

    monkeypatch.setattr(app.hold_waits, "erasures_waiting", waiting)

    async def removal_of(org: str, namespace: str, address: str) -> Removal | None:
        record = w.records.get(address)  # a privacy record alone, as the store reads
        return record if record is not None and record.kind == "privacy" else None

    monkeypatch.setattr(document_removals, "removal_of", removal_of)

    async def heads(org: str, namespace: str, keys: Any) -> dict[str, Any]:
        return {k: SimpleNamespace(deleted=w.heads[k]) for k in keys if k in w.heads}

    monkeypatch.setattr(document_state, "head_facts", heads)

    from server.memory.app import speaker_decisions

    async def cited(org: str, keys: list[Any]) -> dict[Any, str]:
        return {k: w.cited[k[-1]] for k in keys if k[-1] in w.cited}

    monkeypatch.setattr(speaker_decisions, "cited_documents", cited)
    return w


@pytest.fixture
def pg_world(world: _World, monkeypatch: pytest.MonkeyPatch) -> _World:
    """`world` under the Postgres authority: a report is a head, its first version an
    insert a filing of the same request meets, a later one written while the head is at
    the version read; no claim and no fence."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    async def committed(
        org: str, namespace: str, started_s: int, people: set[str], **kw: Any
    ) -> Any:
        assert (kw["lock_key"], kw["busy"]) == (pg.REPORTS_LOCK_KEY, pg_reports.ReportsBusy)
        world.fenced.append(set(people))
        world.since.append(started_s)
        return await kw["write"](None)

    async def insert_new(conn: Any, row: dict[str, Any]) -> int | None:
        if row["report_id"] in world.rows:
            return None
        world.writes.append(row["report_id"])
        await world.insert_version(row)
        return 1

    async def update_at_version(conn: Any, row: dict[str, Any], read_version: int) -> bool:
        head = world.rows[row["report_id"]]
        if world.moves:
            head.update(world.moves.pop(0), version=head["version"] + 1)
        if head["version"] != read_version:
            return False
        world.writes.append(row["report_id"])
        await world.insert_version(row)
        return True

    async def copied(org: str, namespace: str, report_id: str) -> bool:
        return report_id in world.copied

    async def rewrite(org: str, namespace: str, report_id: str) -> None:
        world.writes.append(f"frozen:{report_id}")
        world.rewritten.append(report_id)

    def no_claim(name: str) -> Any:
        raise AssertionError(f"a claim under the Postgres authority: {name}")

    async def no_fence(*args: Any, **kw: Any) -> None:
        raise AssertionError("a write fence under the Postgres authority")

    monkeypatch.setattr(record_writes, "committed", committed)
    monkeypatch.setattr(pg_reports, "insert_new", insert_new)
    monkeypatch.setattr(pg_reports, "update_at_version", update_at_version)
    monkeypatch.setattr(pg_reports, "copied", copied)
    monkeypatch.setattr(reports_store, "rewrite_frozen_note", rewrite)
    monkeypatch.setattr(record_writes, "claim", no_claim)
    monkeypatch.setattr(record_writes, "fenced_insert", no_fence)
    return world


def _ask(**over: Any) -> Any:
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "target": {"source_uri": ADDRESS},
        "remove_what": "my_words",
        **over,
    }
    return app.handle_knowledge_reports_request_removal(KnowledgeReportsRequestRemovalInput(**body))


def _update(report_id: str = "rep-1", **over: Any) -> Any:
    body = {"org": ORG, "namespace": NS, "report_id": report_id, **over}
    return reports_app.handle_knowledge_reports_update(KnowledgeReportsUpdateInput(**body))


def _refused(e: pytest.ExceptionInfo[Any]) -> str:
    return str(e.value.extra.get("reason"))


# ---- filing --------------------------------------------------------------------------


async def test_a_request_waits_for_every_replica_to_store_its_columns(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = AsyncMock(side_effect=OverloadedError("not yet", retry_after_s=30))
    monkeypatch.setattr(reports_app, "require_fleet", gate)
    with pytest.raises(OverloadedError):
        await _ask()
    gate.assert_awaited_once_with(rules.REMOVAL_REQUEST_MIGRATION)
    assert world.inserts == []


async def test_a_viewer_files_a_request_about_a_readable_transcript(world: _World) -> None:
    out = await _ask()
    assert out.state == "open"
    [row] = world.inserts
    assert row["report_id"] == out.report_id
    assert (row["kind"], row["state"], row["remove_what"]) == ("remove", "open", "my_words")
    assert (row["target_kind"], row["target_key"], row["target_copy"]) == (
        "document",
        ADDRESS,
        "copy-1",
    )
    assert (row["reporter"], row["problem"], row["resolution_action"]) == (ANA, "", "")


async def test_an_unreadable_or_unknown_item_is_one_not_found(world: _World) -> None:
    # A link the server resolves to nothing, an address with no copy the caller reads.
    for target in ("https://acme.slack.com/archives/C9/p1", "zoom://acme/someone-elses"):
        with pytest.raises(NotFoundError, match="was not found"):
            await _ask(target={"source_uri": target})
    world.addresses["zoom://acme/hidden"] = "zoom://acme/hidden"
    with pytest.raises(NotFoundError, match="was not found"):
        await _ask(target={"source_uri": "zoom://acme/hidden"})
    assert world.inserts == []


async def test_a_document_is_read_in_the_namespaces_own_copy(world: _World) -> None:
    """Fails when a request reads a mirrored copy: no admin of the namespace removes one,
    and every document action on the request reads the namespace's own copy."""
    await _ask()
    assert world.copies_asked == [""]


async def test_a_document_that_is_no_discussion_is_refused(world: _World) -> None:
    world.addresses["docs/handbook.md"] = "docs/handbook.md"
    with pytest.raises(ValidationError) as refused:
        await _ask(target={"source_uri": "docs/handbook.md"})
    assert _refused(refused) == "not_discussion"


async def test_a_thread_asked_by_its_link_and_by_its_address_is_one_request(
    world: _World,
) -> None:
    by_link = await _ask(target={"source_uri": LINK})
    assert world.inserts[0]["target_key"] == THREAD
    by_address = await _ask(target={"source_uri": THREAD})
    assert by_address.report_id == by_link.report_id
    assert len(world.inserts) == 1


async def test_a_decision_is_asked_by_its_id_in_its_own_namespace(world: _World) -> None:
    def decision(**over: Any) -> SimpleNamespace:
        fields = {
            "found": True,
            "namespace": NS,
            "memory_type": "decision",
            "origin": "meeting",
            "agent": "support",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "decisions/pricing",
            "version": 7,
            "content_sha256": "d" * 64,
        }
        return SimpleNamespace(**{**fields, **over})

    world.memories = {
        "m-1": decision(),
        "m-elsewhere": decision(namespace="other"),
        "m-note": decision(memory_type="fact"),
        "m-doc": decision(origin="document"),
    }
    out = await _ask(target={"memory_id": "m-1"}, remove_what="item")
    row = world.rows[out.report_id]
    assert (row["target_kind"], row["target_key"], row["agent"]) == (
        "memory",
        "decisions/pricing",
        "support",
    )
    with pytest.raises(NotFoundError):
        await _ask(target={"memory_id": "m-elsewhere"})
    for memory_id in ("m-note", "m-doc"):
        with pytest.raises(ValidationError) as refused:
            await _ask(target={"memory_id": memory_id})
        assert _refused(refused) == "not_discussion"


async def test_asking_again_with_another_note_answers_the_same_request(world: _World) -> None:
    first = await _ask(note="Please.")
    again = await _ask(note="Please, the merger part.")
    assert again.report_id == first.report_id and len(world.inserts) == 1
    assert world.rows[first.report_id]["problem"] == "Please."
    # Asking for something else is another request.
    other = await _ask(remove_what="item")
    assert other.report_id != first.report_id


async def test_a_declined_request_asked_again_opens_with_the_new_note(world: _World) -> None:
    first = await _ask(note="Please.")
    declined = rules.resolution_action_text("declined", "", "kept for the audit")
    world.rows[first.report_id] |= {
        "state": "dismissed",
        "resolution_action": declined,
        "reason": "kept for the audit",
        "reason_by": OLGA,
        "assignee": OLGA,
    }
    again = await _ask(note="It names my health.")
    assert (again.report_id, again.state) == (first.report_id, "open")
    row = world.rows[first.report_id]
    assert (row["version"], row["state"], row["assignee"]) == (2, "open", "")
    assert (row["resolution_action"], row["reason"], row["problem"]) == (
        "",
        "",
        "It names my health.",
    )


async def test_a_resolved_request_asked_again_is_answered_as_it_is(world: _World) -> None:
    first = await _ask()
    world.rows[first.report_id]["state"] = "resolved"
    count = len(world.inserts)
    again = await _ask()
    assert (again.report_id, again.state) == (first.report_id, "resolved")
    assert len(world.inserts) == count


# ---- resolving with knowledge.reports.update -----------------------------------------


async def test_resolve_without_an_action_or_with_a_revision_is_refused(world: _World) -> None:
    world.report()
    with pytest.raises(ValidationError) as refused:
        await _update(action="resolve")
    assert _refused(refused) == "resolution_action_missing"
    with pytest.raises(ValidationError) as refused:
        await _update(action="dismiss", reason="no")
    assert _refused(refused) == "resolution_action_missing"
    with pytest.raises(ValidationError) as refused:
        await _update(
            action="resolve",
            resolution_revision="3",
            resolution_action={"kind": "excluded"},
        )
    assert _refused(refused) == "reference_misplaced"
    assert world.inserts == []


async def test_an_action_without_an_action_is_refused_before_the_report_is_read(
    world: _World,
) -> None:
    world.report()
    with pytest.raises(ValidationError) as refused:
        await _update(resolution_action={"kind": "excluded"}, related=["rep-2"])
    assert _refused(refused) == "resolution_action_needs_action"
    assert (world.reads, world.inserts) == (0, [])


async def test_an_action_on_another_kind_of_report_is_refused(world: _World) -> None:
    world.report(kind="incorrect")
    with pytest.raises(ValidationError) as refused:
        await _update(action="resolve", resolution_action={"kind": "excluded"})
    assert _refused(refused) == "not_a_removal_request"


async def test_decline_dismisses_with_the_reason_the_requester_reads(world: _World) -> None:
    world.report()
    out = await _update(
        action="dismiss",
        expected_version=3,
        resolution_action={"kind": "declined", "reason": "kept for the audit"},
    )
    assert out.state == "dismissed"
    row = world.rows["rep-1"]
    assert (row["reason"], row["reason_by"]) == ("kept for the audit", ANA)
    assert json.loads(row["resolution_action"]) == {
        "kind": "declined",
        "ref": "",
        "reason": "kept for the audit",
    }


async def test_excluded_resolves_once_the_head_is_gone_and_keeps_the_address(
    world: _World,
) -> None:
    world.report()
    world.heads[ADDRESS] = False
    with pytest.raises(ValidationError) as refused:
        await _update(action="resolve", resolution_action={"kind": "excluded"})
    assert _refused(refused) == "removal_not_recorded" and world.inserts == []
    world.heads[ADDRESS] = True
    out = await _update(action="resolve", resolution_action={"kind": "excluded"})
    assert out.state == "resolved"
    stored = json.loads(world.rows["rep-1"]["resolution_action"])
    assert stored == {"kind": "excluded", "ref": "", "reason": "", "address": ADDRESS}
    # Reads serve no address.
    served = reports_app.served_action(world.rows["rep-1"]["resolution_action"])
    assert served is not None and "address" not in served.model_dump()


async def test_a_removal_request_takes_no_evidence(world: _World) -> None:
    """Fails when a removal request is moved to wait for evidence, or takes its reporter's:
    it keeps its action while no finisher reads it, and added evidence brings it back
    taken with nothing left to resolve it."""
    action = rules.resolution_action_text("speaker_erasure", ERASURE, "")
    world.report(state="taken", assignee=OLGA, resolution_action=action)
    with pytest.raises(ValidationError) as refused:
        await _update(action="request_evidence", reason="which part of the call?")
    assert _refused(refused) == "evidence_misplaced"
    body = KnowledgeReportsEvidenceInput(
        org=ORG, namespace=NS, report_id="rep-1", evidence=["run:r-1"]
    )
    with pytest.raises(ValidationError) as refused:
        await reports_app.handle_knowledge_reports_evidence(body)
    assert _refused(refused) == "evidence_misplaced"
    assert world.inserts == []


async def test_reopen_clears_the_action(world: _World) -> None:
    action = rules.resolution_action_text("excluded", "", "", ADDRESS)
    world.report(state="resolved", resolution_action=action, assignee=OLGA)
    out = await _update(action="reopen", reason="The copy came back.")
    assert out.state == "open"
    assert (world.rows["rep-1"]["resolution_action"], world.rows["rep-1"]["assignee"]) == ("", "")


async def test_a_completed_speaker_erasure_resolves_and_replaces_the_note(world: _World) -> None:
    world.report(remove_what="my_words", problem="I said my salary.")
    world.erasure(ERASURE, "completed", [NS])
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "resolved"
    assert world.rows["rep-1"]["problem"] == rules.NOTE_REMOVED


async def test_a_running_erasure_takes_the_request_until_after_saga(
    world: _World,
) -> None:
    world.report(remove_what="my_words", problem="I said my salary.")
    world.erasure(ERASURE, "in_progress", [NS])
    world.person = OLGA
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "taken"
    assert (world.rows["rep-1"]["assignee"], world.rows["rep-1"]["problem"]) == (
        OLGA,
        "I said my salary.",
    )
    world.erasures[ERASURE].status = "completed"
    assert await app.finish_by_erasure(ORG, ERASURE) == 1
    row = world.rows["rep-1"]
    assert (row["state"], row["problem"], row["reporter"]) == (
        "resolved",
        rules.NOTE_REMOVED,
        ANA,
    )


async def test_a_completed_erasure_with_waits_stays_taken_until_they_are_done(
    world: _World,
) -> None:
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "completed", [NS])
    world.waiting = {ERASURE}
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "taken"
    world.waiting = set()
    await app.after_waits_done(ORG, [ERASURE])
    assert world.rows["rep-1"]["state"] == "resolved"


def _taken_by_erasure(world: _World, report_id: str = "rep-1") -> None:
    action = rules.resolution_action_text("speaker_erasure", ERASURE, "")
    world.report(
        report_id, remove_what="my_words", state="taken", assignee=OLGA, resolution_action=action
    )


async def test_a_hold_released_after_the_ledger_row_is_gone_resolves_the_request(
    world: _World,
) -> None:
    """Fails when the release of a saga's last wait reads the saga's completion from its
    ledger row: the row's TTL drops it after 90 days, a hold outlives that, and the request
    would stay taken for good with nothing an admin could record on it."""
    _taken_by_erasure(world)
    world.erasure(ERASURE, "completed", [NS])
    world.waiting = {ERASURE}
    await speaker_saga.after_saga(ORG, ERASURE)
    row = world.rows["rep-1"]
    assert row["state"] == "taken"
    assert json.loads(row["resolution_action"])["saga"] == rules.SAGA_COMPLETED
    # The ledger row is gone; served reads still name no completion.
    del world.erasures[ERASURE]
    served = reports_app.served_action(row["resolution_action"])
    assert served is not None and "saga" not in served.model_dump()
    world.waiting = set()
    await app.after_waits_done(ORG, [ERASURE])
    row = world.rows["rep-1"]
    assert (row["state"], row["problem"]) == ("resolved", rules.NOTE_REMOVED)


async def test_a_release_between_the_sagas_reads_is_seen_by_the_saga(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the saga stops after marking its requests without reading the waits
    again: a release that marked the last wait done between the saga's first read and
    its marks found no mark, and nothing would finish the request."""
    _taken_by_erasure(world)
    answers = [{ERASURE}, set()]

    async def waiting(org: str, ids: list[str]) -> set[str]:
        return answers.pop(0)

    monkeypatch.setattr(app.hold_waits, "erasures_waiting", waiting)
    await app.after_saga(ORG, ERASURE)
    assert world.rows["rep-1"]["state"] == "resolved" and answers == []


async def test_a_completed_erasure_resolves_every_page_of_its_requests(world: _World) -> None:
    """Fails when a finisher reads one page of the requests it settles: past the page, an
    erasure answering more requests leaves the rest taken for good."""
    for i in range(reports_store.TAKEN_PAGE + 1):
        _taken_by_erasure(world, f"rep-{i:03d}")
    await app.after_saga(ORG, ERASURE)
    assert {r["state"] for r in world.rows.values()} == {"resolved"}


async def test_a_request_the_finisher_cannot_claim_is_read_once(
    world: _World,
) -> None:
    """Fails when a finisher pages by reading the taken requests again until none is left:
    a request another change holds stays taken, and the loop would never end."""
    for i in range(reports_store.TAKEN_PAGE + 1):
        _taken_by_erasure(world, f"rep-{i:03d}")
    world.held = False
    assert await app.finish_by_erasure(ORG, ERASURE) == 0
    assert world.reads == 2


async def test_a_request_whose_write_fails_leaves_the_erasures_others_to_settle(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a finisher stops at the first request whose write raises (a write fence
    not taken in time, a user erasure running): the erasure's hooks do not run again, and
    every request after it would read that the words are being removed for good."""
    _taken_by_erasure(world, "rep-1")
    _taken_by_erasure(world, "rep-2")
    insert = world.insert_version

    async def first_fails(row: dict[str, Any], **kw: Any) -> None:
        if row["report_id"] == "rep-1":
            raise RuntimeError("the report fence was not taken in time")
        await insert(row, **kw)

    monkeypatch.setattr(reports_store, "insert_version", first_fails)
    assert await app.finish_by_erasure(ORG, ERASURE) == 1
    assert (world.rows["rep-1"]["state"], world.rows["rep-2"]["state"]) == ("taken", "resolved")


async def test_an_abandoned_saga_hands_its_requests_back(world: _World) -> None:
    """Fails when a speaker saga abandoned for good leaves its requests taken by it: the
    requester would read that their words are being removed, and no finisher runs."""
    _taken_by_erasure(world)
    other = rules.resolution_action_text("speaker_erasure", OTHER_ERASURE, "")
    world.report("rep-2", state="taken", assignee=BOB, resolution_action=other)
    assert await app.after_abandoned(ORG, ERASURE) == 1
    row = world.rows["rep-1"]
    assert (row["state"], row["assignee"], row["resolution_action"]) == ("taken", OLGA, "")
    assert world.rows["rep-2"]["resolution_action"] == other


async def test_the_recovery_worker_hands_back_an_abandoned_speaker_sagas_requests(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.app import saga
    from server.erasure.workers import recovery

    _taken_by_erasure(world)

    async def noop(**_: Any) -> None:
        return None

    monkeypatch.setattr(saga, "checkpoint", noop)
    monkeypatch.setattr(saga, "input_from_ledger_row", lambda row: None)
    monkeypatch.setattr(saga, "request_row_template", lambda **_: {})
    monkeypatch.setattr(recovery.audit, "emit", noop)
    row: Any = {
        "id": ERASURE,
        "org": ORG,
        "scope_type": "speaker",
        "scope_value": json.dumps({"namespaces": [NS]}),
        "actor": "",
        "requested_at": None,
    }
    await recovery._abandon(
        row=row,
        cfg=recovery.RecoveryConfig(max_attempts=5),
        result=recovery.RecoveryResult(),
        attempts=5,
        last_error="",
        completed=set(),
        verify={},
    )
    assert world.rows["rep-1"]["resolution_action"] == ""


async def test_a_release_during_a_running_saga_leaves_the_request_to_the_saga(
    world: _World,
) -> None:
    """Fails when a release that frees the last wait of a saga still running its later
    steps finishes the request: the requester would read that their words were removed
    before the saga finished, and keep reading it if the saga then failed."""
    _taken_by_erasure(world)
    world.erasure(ERASURE, "in_progress", [NS])
    await app.after_waits_done(ORG, [ERASURE])
    assert world.rows["rep-1"]["state"] == "taken" and world.inserts == []
    world.erasures[ERASURE].status = "completed"
    await speaker_saga.after_saga(ORG, ERASURE)
    assert world.rows["rep-1"]["state"] == "resolved"


async def test_the_reads_that_finish_a_speaker_request_are_sequential(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a finisher decides on the erasure's status or its waits read without
    sequential consistency: a replica that has not seen the saga complete, or its last
    wait done, leaves the request taken for good."""
    monkeypatch.setattr(erasure_handlers, "speaker_status_as_caller", STATUS_AS_CALLER)
    monkeypatch.setattr(hold_waits, "erasures_waiting", ERASURES_WAITING)
    reads: list[tuple[str, bool]] = []

    async def status(input: Any) -> Any:
        reads.append(("status", ch.sequential_reads_active()))
        scope = json.dumps({"namespaces": [NS]})
        return SimpleNamespace(
            found=True, scope_type="speaker", org=ORG, scope_value=scope, status="completed"
        )

    async def hold_counts(org: str, ids: Any, **_: Any) -> list[dict[str, Any]]:
        reads.append(("waits", ch.sequential_reads_active()))
        return []

    monkeypatch.setattr(erasure_handlers, "handle_erasure_status", status)
    monkeypatch.setattr(hold_waits_store, "hold_counts", hold_counts)
    action = rules.resolution_action_text("speaker_erasure", ERASURE, "")
    world.report(state="taken", assignee=OLGA, resolution_action=action)
    assert await app.settle_taken(ORG, NS, "rep-1", "speaker_erasure", ERASURE) is not None
    marked = rules.resolution_action_text("speaker_erasure", ERASURE, "", saga_completed=True)
    for finisher, stored in ((app.after_saga, action), (app.after_waits_done, marked)):
        world.report(state="taken", assignee=OLGA, resolution_action=stored)
        await finisher(ORG, ERASURE if finisher is app.after_saga else [ERASURE])
        assert world.rows["rep-1"]["state"] == "resolved"
    assert [name for name, _ in reads] == ["status", "waits", "waits", "waits"]
    assert all(sequential for _, sequential in reads), reads


class _SQL:
    """A client that records each statement and answers no row."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, **_: Any) -> list[Any]:
        self.sql.append(sql)
        return []


async def test_the_taken_reads_are_sequential_and_paged() -> None:
    """Fails when a finisher reads the requests it settles, or the completions a release
    decides on, without sequential consistency (a request taken or marked on another
    replica is missed for good), or when a page has no order to go on from."""
    taken_by_erasure, completed_taking, taken_by_document = TAKEN_READS
    client = _SQL()
    await taken_by_erasure(ORG, ERASURE, after=(NS, "rep-1"), ch=client)
    await completed_taking(ORG, [ERASURE], ch=client)
    await taken_by_document(ORG, NS, [ADDRESS], after="rep-1", ch=client)
    assert len(client.sql) == 3
    assert all(q.endswith("select_sequential_consistency = 1") for q in client.sql)
    assert "ORDER BY namespace, report_id" in client.sql[0]
    assert "ORDER BY report_id" in client.sql[2]


async def test_a_settle_that_fails_answers_the_taken_version(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an error of the read after the write fails an update whose taken version
    is stored: a client that retries would meet a conflict for a write that landed."""
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "in_progress", [NS])
    monkeypatch.setattr(app, "settle_taken", AsyncMock(side_effect=RuntimeError("replica down")))
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert (out.state, out.version) == ("taken", 4)
    assert world.rows["rep-1"]["state"] == "taken"


def _ends_after_the_read(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    status: str = "completed",
    failure_reason: str | None = None,
) -> list[str]:
    """The saga ends in `status` after the update's read of the erasure and before its
    settle's."""
    real = app.erasure_progress
    calls: list[str] = []

    async def first_running(org: str, namespace: str, erasure_id: str) -> Any:
        calls.append(erasure_id)
        if len(calls) == 2:
            world.erasure(ERASURE, status, [NS], failure_reason=failure_reason)
        return await real(org, namespace, erasure_id)

    monkeypatch.setattr(app, "erasure_progress", first_running)
    return calls


async def test_an_erasure_that_completes_between_the_read_and_the_write_is_settled(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "in_progress", [NS])
    calls = _ends_after_the_read(world, monkeypatch)
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "resolved" and len(calls) == 2


async def test_an_erasure_that_completes_held_between_the_read_and_the_write_is_marked(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the settle of an update that read the saga running leaves the request
    without the completion once the saga completed with documents held: its `after_saga`
    read the requests before the update's write, and the release finds no mark."""
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "in_progress", [NS])
    world.waiting = {ERASURE}
    _ends_after_the_read(world, monkeypatch)
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert (out.state, out.version) == ("taken", 5)  # the taken version, then the mark
    assert json.loads(world.rows["rep-1"]["resolution_action"])["saga"] == rules.SAGA_COMPLETED
    world.waiting = set()
    await app.after_waits_done(ORG, [ERASURE])
    assert world.rows["rep-1"]["state"] == "resolved"


@pytest.mark.parametrize(
    ("failure_reason", "handed_back"), [(ABANDONED, True), ("purge: TimeoutError", False)]
)
async def test_an_erasure_abandoned_between_the_read_and_the_write_hands_the_request_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, failure_reason: str, handed_back: bool
) -> None:
    """Fails when the settle of an update that read the saga running leaves the request
    taken by it once the recovery worker abandoned the saga: `after_abandoned` read the
    requests before the update's write, no hook of the erasure runs again, and the
    requester would read that their words are being removed for good. A run that failed
    and is resumed keeps the request: its completion or abandonment settles it."""
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "in_progress", [NS])
    _ends_after_the_read(world, monkeypatch, "failed", failure_reason)
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    stored = world.rows["rep-1"]
    assert (out.state, stored["state"]) == ("taken", "taken")
    assert (stored["resolution_action"] == "") is handed_back
    assert out.version == stored["version"] == (5 if handed_back else 4)


@pytest.mark.parametrize(
    "case", ["unknown", "other org", "user scope", "other namespace", "not readable"]
)
async def test_an_erasure_the_caller_may_not_name_is_one_refusal(world: _World, case: str) -> None:
    world.report(remove_what="my_words")
    if case == "other org":
        world.erasure(ERASURE, "completed", [NS], org="other")
    elif case == "other namespace":
        world.erasure(ERASURE, "completed", ["elsewhere"])
    # "unknown", "user scope" and "not readable" all read as None as the caller: the
    # status read answers no speaker saga it may read.
    with pytest.raises(ValidationError) as refused:
        await _update(
            action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
        )
    assert _refused(refused) == "speaker_erasure_unknown"
    assert "no speaker erasure with this id covers this namespace" in str(refused.value)
    assert world.inserts == []


@pytest.mark.parametrize("failure_reason", ["purge: TimeoutError", ABANDONED])
async def test_a_failed_erasure_is_refused(world: _World, failure_reason: str) -> None:
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "failed", [NS], failure_reason=failure_reason)
    with pytest.raises(ValidationError) as refused:
        await _update(
            action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
        )
    assert _refused(refused) == "speaker_erasure_failed"


# ---- a speaker erasure that takes the request ----------------------------------------


@pytest.mark.parametrize("state", ["resolved", "dismissed"])
async def test_an_erasure_takes_no_closed_request(world: _World, state: str) -> None:
    world.report(state=state)
    with pytest.raises(ValidationError, match="reopen") as refused:
        await app.report_for_erasure(ORG, [NS], "rep-1")
    assert _refused(refused) == "report_not_open"
    for absent in (("other",), (NS,)):
        with pytest.raises(ValidationError):
            await app.report_for_erasure(ORG, list(absent), "rep-9")


@pytest.mark.parametrize(
    ("state", "assignee"), [("open", ""), ("needs_evidence", ""), ("taken", BOB)]
)
async def test_an_erasure_takes_an_open_request_and_hands_it_back_on_failure(
    world: _World, state: str, assignee: str
) -> None:
    world.report(state=state, assignee=assignee)
    world.person = OLGA
    started_s = int(time.time())
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    await app.take_for_erasure(report, ERASURE)
    row = world.rows["rep-1"]
    assert (row["state"], row["assignee"]) == ("taken", OLGA)
    assert json.loads(row["resolution_action"])["ref"] == ERASURE
    # Registration failed: the request is back as it was read.
    await app.release_for_erasure(report, ERASURE, started_s)
    row = world.rows["rep-1"]
    assert (row["state"], row["assignee"], row["resolution_action"]) == (state, assignee, "")


async def test_a_hand_back_waits_for_the_erasure_of_the_admin_it_names_again(
    world: _World,
) -> None:
    """Fails when the write that hands a request back to the admin who held it waits only
    for the people the taken version names: that admin's erasure run since the take would
    not hold it, and their name would be stored again after the scrub."""
    world.report(state="taken", assignee=BOB)
    world.person = OLGA
    started_s = int(time.time())
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    await app.take_for_erasure(report, ERASURE)
    await app.release_for_erasure(report, ERASURE, started_s)
    assert world.rows["rep-1"]["assignee"] == BOB
    assert BOB in world.fenced[-1]


@pytest.mark.parametrize("mode", ["world", "pg_world"])
async def test_a_failed_registration_hands_back_under_the_erasures_since_the_read(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Fails when the hand back of a failed registration waits only for the erasures run
    since it started: a user erasure of the admin who held the request, run while the saga
    was prepared, would not hold it, and the name read before would be stored again."""
    world: _World = request.getfixturevalue(mode)
    world.report(state="taken", assignee=BOB)
    world.person = OLGA
    clock = [1_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    async def prepare(input: ErasureRequestInput, **_: Any) -> ErasureRequestInput:
        clock[0] += 60
        return input

    monkeypatch.setattr(speaker_saga, "authorize", AsyncMock(return_value="scope"))
    monkeypatch.setattr(speaker_saga, "prepare", prepare)
    monkeypatch.setattr(erasure_handlers, "require_speaker_rollout", AsyncMock())
    refused = AsyncMock(side_effect=RuntimeError("not registered"))
    monkeypatch.setattr(erasure_handlers, "run_erasure_detached", refused)
    body = ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps({"namespaces": [NS], "identifiers": {"emails": [ANA]}}),
        requester="ops@acme.com",
        preview_sha256="a" * 64,
        report_id="rep-1",
    )
    with pytest.raises(RuntimeError, match="not registered"):
        await erasure_handlers.handle_erasure_request(body)
    assert world.rows["rep-1"]["assignee"] == BOB
    # The take waits from its own read, the hand back from the request's.
    assert world.since == [1_060, 1_000]


async def test_a_newer_erasure_takes_over_a_request_and_resolves_it(world: _World) -> None:
    older = rules.resolution_action_text("speaker_erasure", OTHER_ERASURE, "")
    world.report(state="taken", assignee=BOB, resolution_action=older)
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    await app.take_for_erasure(report, ERASURE)
    # The older erasure finds nothing; the newer resolves it.
    assert await app.finish_by_erasure(ORG, OTHER_ERASURE) == 0
    assert await app.finish_by_erasure(ORG, ERASURE) == 1
    assert world.rows["rep-1"]["state"] == "resolved"


async def test_a_take_after_another_change_is_refused_busy(world: _World) -> None:
    world.report()
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    world.rows["rep-1"]["version"] = 4
    with pytest.raises(OverloadedError):
        await app.take_for_erasure(report, ERASURE)


async def test_an_erasure_with_no_request_reads_no_waits(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a saga's completion or a release reads the erasure's hold counts before
    finding a request it answers: almost every erasure answers none."""
    unread = AsyncMock(side_effect=AssertionError("the waits were read"))
    monkeypatch.setattr(app.hold_waits, "erasures_waiting", unread)
    await app.after_saga(ORG, ERASURE)
    await app.after_waits_done(ORG, [ERASURE])
    assert world.reads == 2 and world.inserts == []


async def test_the_audit_row_names_the_request_and_not_the_target() -> None:
    body = KnowledgeReportsRequestRemovalInput(
        org=ORG, namespace=NS, target={"source_uri": ADDRESS}, remove_what="item", note="secret"
    )
    subject = app.request_audit_subject(body, {"report_id": "rep-1", "state": "open"})
    assert subject == {"report_id": "rep-1", "remove_what": "item", "target_kind": "document"}


def test_the_removal_id_hashes_no_note() -> None:
    row = {
        **reports_app.blank_version(ORG, NS, ANA),
        "kind": "remove",
        "remove_what": "item",
        "target_kind": "document",
        "target_key": ADDRESS,
    }
    assert app._removal_report_id({**row, "problem": "a"}) == app._removal_report_id(
        {**row, "problem": "b"}
    )
    assert app._removal_report_id(row) != app._removal_report_id({**row, "reporter": BOB})


# ---- under the Postgres authority ------------------------------------------------------


async def test_a_postgres_request_inserts_its_head_with_no_claim(pg_world: _World) -> None:
    out = await _ask(note="Please.")
    assert out.state == "open" and pg_world.writes == [out.report_id]
    row = pg_world.rows[out.report_id]
    assert (row["version"], row["reporter"], row["problem"]) == (1, ANA, "Please.")
    assert pg_world.fenced == [{ANA, "-"}]


async def test_a_postgres_request_that_meets_another_filing_answers_its_state(
    pg_world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request whose insert met the head another filing left answers 'open':
    that filing may have been taken since."""
    first = await _ask()
    pg_world.rows[first.report_id] |= {"state": "taken", "version": 2}
    stored = pg_world.latest
    reads = iter([None, None])

    async def late(org: str, namespace: str, report_id: str, **kw: Any) -> Any:
        # Both reads miss the other filing, which lands before the insert.
        return next(reads, None) or await stored(org, namespace, report_id, **kw)

    monkeypatch.setattr(reports_store, "latest", late)
    again = await _ask()
    assert (again.report_id, again.state) == (first.report_id, "taken")
    assert pg_world.writes == [first.report_id]


async def test_a_declined_postgres_request_asked_again_reopens_at_the_version_read(
    pg_world: _World,
) -> None:
    first = await _ask(note="Please.")
    declined = rules.resolution_action_text("declined", "", "kept for the audit")
    pg_world.rows[first.report_id] |= {
        "state": "dismissed",
        "resolution_action": declined,
        "reason": "kept for the audit",
        "reason_by": OLGA,
        "assignee": OLGA,
        "version": 2,
    }
    again = await _ask(note="It names my health.")
    assert again.state == "open"
    row = pg_world.rows[first.report_id]
    assert (row["version"], row["state"], row["problem"]) == (3, "open", "It names my health.")
    # Asked again while another writer reopened it: the request answers the head it read.
    pg_world.rows[first.report_id] |= {"state": "dismissed"}
    pg_world.moves.append({"state": "open"})
    count = len(pg_world.writes)
    assert (await _ask(note="Again.")).state == "open"
    assert len(pg_world.writes) == count


async def test_finishing_a_copied_request_rewrites_its_frozen_note_before_its_head(
    pg_world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a speaker erasure's finish replaces the note of a request the first boot
    copied in its Postgres head alone: the frozen ClickHouse versions would keep the words.
    The rewrite runs first, so a failed one leaves the request taken, to retry from."""
    _taken_by_erasure(pg_world, "rep-1")
    _taken_by_erasure(pg_world, "rep-2")
    pg_world.copied = {"rep-1"}
    assert await app.finish_by_erasure(ORG, ERASURE) == 2
    assert pg_world.writes == ["frozen:rep-1", "rep-1", "rep-2"]
    assert pg_world.rows["rep-1"]["problem"] == rules.NOTE_REMOVED

    _taken_by_erasure(pg_world, "rep-3")
    pg_world.copied = {"rep-3"}
    monkeypatch.setattr(
        reports_store, "rewrite_frozen_note", AsyncMock(side_effect=RuntimeError("down"))
    )
    assert await app.finish_by_erasure(ORG, ERASURE) == 0
    assert pg_world.rows["rep-3"]["state"] == "taken"


async def test_a_postgres_take_carries_a_clear_made_since_the_request_was_read(
    pg_world: _World,
) -> None:
    """Fails when the take writes over the head `report_for_erasure` read: a user erasure
    that cleared the request's reason in place since then, keeping its version, would see
    the reason and its author come back."""
    pg_world.report(state="needs_evidence", reason="Which meeting?", reason_by=BOB)
    pg_world.person = OLGA
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    pg_world.rows["rep-1"] |= {"reason": "", "reason_by": ""}
    await app.take_for_erasure(report, ERASURE)
    row = pg_world.rows["rep-1"]
    assert (row["state"], row["version"], row["reason"], row["reason_by"]) == ("taken", 4, "", "")
    assert pg_world.fenced[-1] == {ANA, "-", OLGA, ""}


async def test_a_postgres_take_of_a_moved_head_is_busy(pg_world: _World) -> None:
    pg_world.person = OLGA
    pg_world.report(report_id="rep-2")
    report = await app.report_for_erasure(ORG, [NS], "rep-2")
    pg_world.moves.append({"state": "needs_evidence"})
    with pytest.raises(OverloadedError):
        await app.take_for_erasure(report, ERASURE)
    assert pg_world.rows["rep-2"]["state"] == "needs_evidence"


async def test_a_postgres_finish_whose_head_keeps_moving_writes_nothing(
    pg_world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finisher, like a settle, answers None for a request whose head another writer kept
    moving past the wait, as for a claim another change held."""
    _taken_by_erasure(pg_world, "rep-1")
    pg_world.moves.extend({"related": []} for _ in range(2))
    monkeypatch.setattr(record_writes, "CLAIM_WAIT_S", 0.0)
    assert await app.finish_by_erasure(ORG, ERASURE) == 0
    assert pg_world.writes == [] and pg_world.rows["rep-1"]["state"] == "taken"
