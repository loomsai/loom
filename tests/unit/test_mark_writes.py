"""A claim wave's inserts: one per table that has rows, in four steps, under the claims
of the wave's documents; a document another writer holds is left for the next pass.

A defect these fail on: an open mark inserted before its episode (a reader finds an open
mark with no history), a parse record inserted before its anchors, two inserts of one
table in a wave, an insert after the wave's claims were released, and a busy document
written without its claim."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import mark_writes, source_claims
from server.knowledge.app.mark_writes import MarkWrites, WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_rows import version_ns
from server.knowledge.domain.marks import PartChange
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store.document_marks import DocIdentity
from tests.unit.source_claims_fake import FakeLeases

AT = datetime(2026, 11, 2, 9, 30)
ORG = "acme"
DOCS = [("docs", "doc://a.md"), ("docs", "doc://b.md"), ("notes", "doc://c.md")]


def _mark(uri: str) -> marks.Mark:
    change = PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c1",
        author="ada",
        place=None,
        was=None,
        repo_id="r1",
        code_namespace="acme-billing",
        row_version=5,
    )
    out = marks.raise_parts(
        None,
        [change],
        namespace="docs",
        source_uri=uri,
        cause="code",
        section_key="s1",
        section_path=("Billing",),
        section_sha256="h1",
        at=AT,
        mark_id=marks.episode_id(ORG, "docs", uri, "s1", "code", marks.opened_by(change)),
    )
    assert out is not None
    return out


class _Store:
    """Records each insert's start and end and the claims held while it ran."""

    def __init__(self, claims: FakeLeases) -> None:
        self.claims = claims
        self.log: list[tuple[str, str]] = []
        self.held_at_insert: list[set[str]] = []
        self.rows: dict[str, list[Any]] = {}
        # (namespace, source_uri, section_key, cause) -> the open key's newest version
        self.open_versions: dict[tuple[str, ...], int] = {}
        self.versions_asked: list[list[tuple[str, ...]]] = []

    async def _insert(self, table: str, rows: Any) -> None:
        if not rows:
            return
        self.rows.setdefault(table, []).extend(rows)
        self.log.append(("start", table))
        self.held_at_insert.append(set(self.claims.held))
        await asyncio.sleep(0)  # a concurrent step's other insert starts here
        self.log.append(("end", table))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def marks_insert(table: str, rows: Any, **_: Any) -> None:
            await self._insert(table, rows)

        async def anchors_insert(rows: Any, **_: Any) -> None:
            await self._insert("loom.document_anchors", rows)

        async def parses_insert(rows: Any, **_: Any) -> None:
            await self._insert("loom.document_parses", rows)

        async def stamp(stamps: Any) -> None:
            await self._insert("stamp", stamps)

        async def open_key_versions(org: str, keys: Any, **_: Any) -> dict[tuple[str, ...], int]:
            self.versions_asked.append(sorted(keys))
            return {k: v for k, v in self.open_versions.items() if k in keys}

        monkeypatch.setattr(document_marks, "insert", marks_insert)
        monkeypatch.setattr(document_marks, "open_key_versions", open_key_versions)
        monkeypatch.setattr(document_anchors, "insert", anchors_insert)
        monkeypatch.setattr(document_parses, "insert", parses_insert)
        monkeypatch.setattr(mark_writes, "_stamp", stamp)
        monkeypatch.setattr(mark_writes, "record_anchor_marks", lambda *a, **k: None)
        mark_writes._STAMPED.clear()

    def steps(self) -> list[set[str]]:
        """The tables each step inserted, a step being inserts that overlapped."""
        out: list[set[str]] = []
        running: set[str] = set()
        for what, table in self.log:
            if what == "start":
                if not running:
                    out.append(set())
                out[-1].add(table)
                running.add(table)
            else:
                running.discard(table)
        return out


def _plan(docs: list[tuple[str, str]]) -> WavePlan:
    written = MarkWrites()
    for _, uri in docs:
        written.add(
            ORG, DocIdentity("-", "ada", "-"), before=None, after=_mark(uri), actor="human:ada"
        )
    anchors = [{"org": ORG, "code_namespace": "acme-billing", "version": 9} for _ in docs]
    parses = [{"namespace": ns, "source_uri": uri} for ns, uri in docs]
    return WavePlan(
        marks=written,
        anchors=anchors,  # type: ignore[arg-type]
        parses=parses,  # type: ignore[arg-type]
        touched={(ORG, "acme-billing")},
    )


async def test_a_claimed_wave_inserts_once_per_table_in_four_steps_under_its_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = FakeLeases.install(monkeypatch, heads=False)
    store = _Store(claims)
    store.install(monkeypatch)

    async def plan(held: list[tuple[str, str]]) -> WavePlan:
        return _plan(held)

    busy = await mark_writes.for_each_claimed_wave(ORG, DOCS, plan)
    assert busy == []
    assert store.steps() == [
        {document_marks.EPISODES},
        {document_marks.OPEN},
        {"loom.document_anchors", "stamp"},
        {"loom.document_parses", document_marks.EVENTS},
    ]
    starts = [t for what, t in store.log if what == "start"]
    assert len(starts) == len(set(starts))  # one insert per table
    names = {source_claims.claim_name(ORG, *k) for k in DOCS}
    assert all(names <= held for held in store.held_at_insert)
    assert claims.held == set()  # released once the wave is written


async def test_a_document_another_writer_holds_is_left_out_of_the_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = FakeLeases.install(monkeypatch, heads=False)
    claims.busy.add(source_claims.claim_name(ORG, *DOCS[1]))
    store = _Store(claims)
    store.install(monkeypatch)
    planned: list[list[tuple[str, str]]] = []

    async def plan(held: list[tuple[str, str]]) -> WavePlan:
        planned.append(held)
        return _plan(held)

    busy = await mark_writes.for_each_claimed_wave(ORG, DOCS, plan)
    assert busy == [DOCS[1]]
    assert planned == [[DOCS[0], DOCS[2]]]


async def test_waves_are_at_most_wave_max_documents_across_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(FakeLeases.install(monkeypatch, heads=False))
    store.install(monkeypatch)
    planned: list[list[tuple[str, str]]] = []

    async def plan(held: list[tuple[str, str]]) -> WavePlan:
        planned.append(held)
        return WavePlan()

    await mark_writes.for_each_claimed_wave(ORG, DOCS, plan, wave_max=2)
    assert planned == [DOCS[:2], DOCS[2:]]
    assert store.log == []  # an empty plan inserts nothing


def test_a_wave_counts_what_it_raised_and_cleared() -> None:
    m = _mark("doc://a.md")
    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=AT)
    done = marks.close_parts(m, {"k1"}, close)
    assert done is not None
    written = MarkWrites()
    written.add(ORG, DocIdentity("-", "ada", "-"), before=None, after=m, actor="human:ada")
    written.add(ORG, DocIdentity("-", "ada", "-"), before=m, after=done, actor="human:ada")
    assert written.raised == 1 and dict(written.cleared) == {"text_changed": 1}


async def test_a_new_open_row_is_written_past_its_keys_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mark opened again on a (section, cause) whose closed row another replica wrote
    with its clock ahead lands above that tombstone, so the open mark is served; a mark
    whose open row was read is written past that row without another read."""
    store = _Store(FakeLeases.install(monkeypatch, heads=False))
    store.install(monkeypatch)
    ahead = version_ns(AT) + 5_000_000_000  # a tombstone written 5 s ahead of this clock
    store.open_versions[("docs", "doc://a.md", "s1", "code")] = ahead
    fresh = _mark("doc://a.md")
    await mark_writes.write_wave(_plan([("docs", "doc://a.md")]), at=AT)
    (open_row,) = store.rows[document_marks.OPEN]
    (episode,) = store.rows[document_marks.EPISODES]
    assert open_row["version"] == episode["version"] == ahead + 1
    assert open_row["tombstoned_at"] is None
    assert store.versions_asked == [[("docs", "doc://a.md", "s1", "code")]]

    store.rows.clear()
    read = replace(fresh, version=ahead + 1)
    later = replace(read, section_sha256="h2", changed_at=AT)
    written = MarkWrites()
    written.add(ORG, DocIdentity("-", "ada", "-"), before=read, after=later, actor="human:ada")
    await mark_writes.write_wave(WavePlan(marks=written), at=AT)
    assert [r["version"] for r in store.rows[document_marks.OPEN]] == [ahead + 2]
    assert len(store.versions_asked) == 1  # its open row was read: no floor read


async def test_a_close_and_a_new_episode_of_one_section_land_the_new_one_above(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that closes a section's mark and opens a new episode there writes two
    rows of one open key: the new episode's is above the close's, so it is served."""
    store = _Store(FakeLeases.install(monkeypatch, heads=False))
    store.install(monkeypatch)
    read = replace(_mark("doc://a.md"), version=version_ns(AT) - 1)
    store.open_versions[("docs", "doc://a.md", "s1", "code")] = read.version
    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=AT)
    closed = marks.close_parts(read, {"k1"}, close)
    assert closed is not None
    again = replace(_mark("doc://a.md"), mark_id="e2")
    written = MarkWrites()
    who = DocIdentity("-", "ada", "-")
    written.add(ORG, who, before=read, after=closed, actor="human:ada")
    written.add(ORG, who, before=None, after=again, actor="human:ada")
    await mark_writes.write_wave(WavePlan(marks=written), at=AT)
    shut, opened = store.rows[document_marks.OPEN]
    assert shut["tombstoned_at"] is not None and opened["tombstoned_at"] is None
    assert opened["version"] > shut["version"] > read.version


def test_a_carried_or_reopened_mark_raises_nothing() -> None:
    """Only parts opened by the version count as raised: a move's carried copy, a
    restore's reopened episode and a relocated mark keep their parts' opening times."""
    m = _mark("doc://a.md")
    later = AT + timedelta(minutes=5)
    close = marks.Close(how="document_deleted", by="human:ada", by_kind="person", channel="", at=AT)
    closed = marks.close_parts(m, {"k1"}, close)
    assert closed is not None
    carried = marks.carried_open(m, org=ORG, namespace="notes", source_uri="doc://b.md", at=later)
    reopened = marks.reopened(closed, at=later)
    relocated = replace(m, section_key="s2", changed_at=later)
    written = MarkWrites()
    who = DocIdentity("-", "ada", "-")
    written.add(ORG, who, before=None, after=carried, actor="human:ada")
    written.add(ORG, who, before=None, after=reopened, actor="human:ada")
    written.add(ORG, who, before=m, after=relocated, actor="human:ada")
    assert written.raised == 0
    written.add(ORG, who, before=None, after=_mark("doc://c.md"), actor="human:ada")
    assert written.raised == 1


def test_a_write_stamp_names_its_own_repositorys_newest_anchor() -> None:
    mark_writes._STAMPED.clear()
    anchors = [
        {"org": ORG, "code_namespace": "acme-billing", "version": 9},
        {"org": ORG, "code_namespace": "acme-billing", "version": 12},
        {"org": "other", "code_namespace": "acme-billing", "version": 30},
    ]
    plan = WavePlan(anchors=anchors, touched={(ORG, "acme-billing")})  # type: ignore[arg-type]
    assert mark_writes._stamps(plan) == {(ORG, "acme-billing"): ("12", "")}
