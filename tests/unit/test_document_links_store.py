"""The statements of `loom.document_links`: every value bound, every read bounded but the
decision-link planner's (which must reach every edge of its keys), reverse reads keyed by
the reverse table and decided on the edges, paging column by column, and a new version
that carries every column of the one it replaces.

A defect these fail on: a caller's address spliced into SQL; a reverse read that trusts
the reverse table's rows (an ended or re-targeted edge read as live) or a key collision;
a tuple comparison the primary index cannot prune; a reverse read whose key list outgrows
a form field, or that reads more than its limit across statements; a document's edge read
that takes fewer edges than the document can hold, whose next write links an unread
target again; a version that drops a column, which reads back as its default; an insert
whose retry never reaches the reverse view; a UUID cursor that cannot be compared as
text."""

from __future__ import annotations

import re
import uuid
from itertools import count
from typing import Any

import pytest

from server.core import ch_params, ch_writes
from server.knowledge.domain import document_links as rules
from server.knowledge.domain.decision_links import DECISIONS_MAX
from server.knowledge.store import document_links as store
from server.settings.catalog import DERIVED_FROM_CEILING, REPLACES_CEILING
from tests.unit.ch_fake import RecordingCH

ORG, NS, URI = "acme-org", "docs-ns", "kb/page.md"
SOURCE = "kb/source.md"
EDGE = "0f4e6b0a-5d7e-4c1a-9a51-3c0d6c9b2e11"


def _row(**over: Any) -> store.LinkRow:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": URI,
        "kind": "derived_from",
        "edge_id": EDGE,
        "target_namespace": NS,
        "target_uri": SOURCE,
        "target_key": rules.target_key(ORG, NS, SOURCE),
        "target_revision": 3,
        "target_sha256": "h3",
        "target_revision_now": 3,
    }
    return store.link_row(**(fields | over))


async def _every_read(ch: RecordingCH) -> None:
    key = (NS, URI, "derived_from", EDGE)
    await store.of_documents(ORG, [(NS, URI)], ch=ch)
    await store.of_documents(ORG, [(NS, URI)], include_ended=True, ch=ch)
    await store.naming(ORG, [(NS, SOURCE)], kind="derived_from", limit=10, ch=ch)
    await store.indexed_keys(ORG, [_row()], ch=ch)
    await store.next_org(ORG, ch=ch)
    await store.slice_end(ORG, key, 100, ch=ch)
    await store.page(ORG, key, key, n=100, ch=ch)


@pytest.mark.asyncio
async def test_every_read_binds_its_values_and_carries_a_limit() -> None:
    ch = RecordingCH(strict=False)
    await _every_read(ch)
    assert len(ch.calls) == 7
    for s in ch.calls:
        for value in (ORG, NS, URI, SOURCE, EDGE):
            assert value not in s.sql, (value, s.sql)
        assert "LIMIT" in s.sql, s.sql


@pytest.mark.asyncio
async def test_a_reverse_read_takes_keys_from_the_view_and_decides_on_the_edges() -> None:
    ch = RecordingCH(strict=False)
    await store.naming(ORG, [(NS, SOURCE)], kind="derived_from", limit=10, ch=ch)
    (s,) = ch.calls
    assert f"FROM {store.TABLE} FINAL" in s.sql
    assert f"FROM {store.TARGETS_TABLE}" in s.sql
    assert "(target_namespace, target_uri) IN {targets:" in s.sql
    assert s.params["keys"] == [(NS, rules.target_key(ORG, NS, SOURCE))]
    assert s.params["targets"] == [(NS, SOURCE)]


@pytest.mark.asyncio
async def test_a_documents_edge_read_takes_every_edge_it_can_hold() -> None:
    """Every kind at its ceiling, whatever the settings are now: replaces counts twice, as
    the field and the frontmatter each name up to the setting and `plan_replaces` links
    both, by address."""

    def named(i: int) -> rules.ResolvedFacts:
        uri = f"kb/{i}.md"
        return rules.ResolvedFacts(NS, uri, rules.target_key(ORG, NS, uri), "-")

    ids = count(1)
    replaces = rules.plan_replaces(
        [],
        field=[named(i) for i in range(REPLACES_CEILING)],
        frontmatter=[named(i) for i in range(REPLACES_CEILING, 2 * REPLACES_CEILING)],
        new_id=lambda: str(next(ids)),
    )
    held = DERIVED_FROM_CEILING + len(replaces.newly_replaced()) + DECISIONS_MAX
    ch = RecordingCH(strict=False)
    kinds = ("derived_from", "replaces", "rests_on")
    await store.of_documents(ORG, [(NS, URI)], kinds=kinds, ch=ch)
    (s,) = ch.calls
    assert s.params["n"] == held == store.EDGES_PER_DOCUMENT


@pytest.mark.asyncio
async def test_a_per_target_read_caps_each_target_alone() -> None:
    ch = RecordingCH(strict=False)
    await store.naming(ORG, [(NS, SOURCE)], kind="derived_from", limit=202, per_target=101, ch=ch)
    (s,) = ch.calls
    assert "LIMIT {each:UInt32} BY target_namespace, target_uri" in s.sql
    assert (s.params["each"], s.params["limit"]) == (101, 202)


@pytest.mark.asyncio
async def test_a_long_reverse_read_fits_both_fields_and_stops_at_its_limit() -> None:
    """A short address renders a key wider than itself: every statement's keys and
    addresses fit a form field, and `limit` bounds the edges of all of them."""
    targets = [("n", str(i)) for i in range(8_000)]
    ch = RecordingCH(strict=False)
    await store.naming(ORG, targets, kind="derived_from", limit=10, ch=ch)
    assert len(ch.calls) > 2
    assert all(ch_params.fits(s.params[p]) for s in ch.calls for p in ("keys", "targets"))
    assert [t for s in ch.calls for t in s.params["targets"]] == sorted(targets)

    def three(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(_row(edge_id=str(uuid.uuid4()))) for _ in range(min(3, params["limit"]))]

    ch = RecordingCH().on(f"FROM {store.TABLE} FINAL", three)
    assert len(await store.naming(ORG, targets, kind="derived_from", limit=5, ch=ch)) == 5
    assert [s.params["limit"] for s in ch.calls] == [5, 2]


@pytest.mark.asyncio
async def test_a_reverse_read_with_no_limit_takes_every_statements_edges() -> None:
    """The decision-link planner's read: no statement carries a limit and none is left
    unread, so no document resting on a key it plans is left out."""
    targets = [("n", f"decision:{i:016x}") for i in range(8_000)]

    def three(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(_row(edge_id=str(uuid.uuid4()))) for _ in range(3)]

    ch = RecordingCH().on(f"FROM {store.TABLE} FINAL", three)
    got = await store.naming(ORG, targets, kind="rests_on", limit=None, ch=ch)
    assert len(ch.calls) > 2 and len(got) == 3 * len(ch.calls)
    assert all("LIMIT" not in s.sql and "limit" not in s.params for s in ch.calls)
    assert [t for s in ch.calls for t in s.params["targets"]] == targets


@pytest.mark.asyncio
async def test_paging_compares_the_key_column_by_column() -> None:
    ch = RecordingCH(strict=False)
    key = (NS, URI, "derived_from", EDGE)
    await store.slice_end(ORG, key, 100, ch=ch)
    await store.page(ORG, key, key, n=100, ch=ch)
    end, page = ch.calls
    for s in (end, page):
        assert not re.search(r"\(namespace, source_uri, kind, edge_id\)\s*[<>]", s.sql)
        assert "namespace > {slice_after_0:String}" in s.sql
    assert "FINAL" not in end.sql and "FINAL" in page.sql
    assert "upto" not in " ".join(end.params) and page.params["slice_upto_3"] == EDGE


@pytest.mark.asyncio
async def test_keys_read_back_as_text() -> None:
    edge = uuid.UUID(EDGE)
    raw = {"namespace": NS, "source_uri": URI, "kind": "derived_from", "edge_id": edge}
    ch = RecordingCH().on("SELECT DISTINCT", [raw]).on("OFFSET", [raw])
    assert await store.indexed_keys(ORG, [_row()], ch=ch) == {(NS, URI, "derived_from", EDGE)}
    assert await store.slice_end(ORG, None, 10, ch=ch) == (NS, URI, "derived_from", EDGE)
    (lookup, _) = ch.calls
    assert lookup.params["n"] == 1


@pytest.mark.asyncio
async def test_a_scrubbed_edge_is_not_looked_up_in_the_reverse_table() -> None:
    ch = RecordingCH(strict=False)
    assert await store.indexed_keys(ORG, [_row(target_key=0)], ch=ch) == set()
    assert ch.calls == []


def test_a_new_version_carries_every_column_and_is_versioned_past_its_prior() -> None:
    prior = _row(actor="human:ada", user_id="ada", agent="writer", session_id="s1")
    later = store.link_row(prior, state="revised", target_revision_now=4)
    assert tuple(later) == store.COLUMNS
    assert later["version"] > prior["version"]
    assert (later["state"], later["target_revision_now"]) == ("revised", 4)
    kept = set(store.COLUMNS) - {"state", "target_revision_now", "checked_at", "version"}
    assert {c: later[c] for c in kept} == {c: prior[c] for c in kept}  # type: ignore[literal-required]


class _InsertCH:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, rows, settings))


@pytest.mark.asyncio
async def test_an_insert_reaches_the_reverse_view_on_a_retry() -> None:
    ch = _InsertCH()
    row = _row()
    await store.insert([row], ch=ch)  # type: ignore[arg-type]
    await store.insert([], ch=ch)  # type: ignore[arg-type]
    ((table, rows, settings),) = ch.inserts
    assert (table, rows) == (store.TABLE, [dict(row)])
    assert settings == ch_writes.mirrored_insert_settings()
