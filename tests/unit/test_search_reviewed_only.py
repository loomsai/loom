"""`memory.search` with `reviewed_only`, through the real handler: the vector leg, the
head read and the page store are faked. The search serves only memory rows a person other
than their writer attested at their current content, checked before the page is cut and
again on every later page, and it fails closed."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.memory import store as memory_repo
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchTraceInput,
    _MemorySearchHit,
)
from server.memory.app.search import handler, plan, term_leg
from server.memory.app.search.review_filter import enforce_reviewed_only
from server.memory.app.search.trace import handle_memory_search_trace
from server.memory.domain.lineage import EXTRACTOR_ACTORS, EXTRACTOR_AGENT
from server.memory.domain.promotion_source import promotion_source
from server.memory.domain.search_types import SearchHit
from server.memory.store import MemoryRow
from server.memory.store.decision_reviews import Correction
from server.memory.store.rows import IdentityKey
from server.observability import degradations
from server.settings import settings
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit.memory_search_fakes import _FakeCH, install_search_fakes

HOME = "ns"
ADA = "human:ada@example.com"
BOT = "process:bot"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _id(ns: str, key: str, agent: str = "a") -> IdentityKey:
    return ("o", ns, agent, "-", "-", key)


class _PageStore(_FakeCH):
    """The page blob a search parks, read back by its later pages."""

    def __init__(self) -> None:
        self.blob: str | None = None

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        if table == "loom.context_blobs":
            self.blob = rows[0]["content"]

    async def query_one(self, sql: str, params: dict | None = None) -> Any:
        if "loom.context_blobs" in sql and self.blob is not None:
            return {"content": self.blob}
        return None


class _World:
    """A namespace's rows: what each row's search copy says (`flagged`), what its head
    says, and the reads made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import server.core.ch as ch_mod
        import server.memory.app.retrieval as retrieval

        self.env = install_search_fakes(monkeypatch)
        self.pages = _PageStore()
        patch_handler_name(monkeypatch, "get_client", lambda: self.pages)
        monkeypatch.setattr(ch_mod, "get_client", lambda: self.pages)
        self.heads: dict[IdentityKey, dict[str, Any]] = {}
        self.flagged: set[tuple[str, str]] = set()
        self.head_reads: list[list[IdentityKey]] = []
        self.fail = False

        async def _heads(keys: Any) -> dict[IdentityKey, dict[str, Any]]:
            self.head_reads.append(list(keys))
            if self.fail:
                raise RuntimeError("the authority did not answer")
            return {k: self.heads[k] for k in keys if k in self.heads}

        async def _leg(q: Any, *, ch: Any = None) -> list[SearchHit]:
            self.env.search_queries.append(q)
            hits = list(self.env.hits_by_ns.get(q.namespace, []))
            if q.reviewed_only:
                # The leg's narrowing: the rows whose search copy carries the flag.
                hits = [h for h in hits if (q.namespace, h.memory_key) in self.flagged]
            return hits

        patch_handler_name(monkeypatch, "guidance_heads", _heads)
        monkeypatch.setattr(retrieval, "vector_search", _leg)

    def row(
        self,
        key: str,
        sim: float,
        *,
        ns: str = HOME,
        writer: str = BOT,
        verified_by: str = ADA,
        attested_text: str | None = None,
        flagged: bool | None = None,
        memory_type: str = "semantic",
        agent: str = "a",
        **head: Any,
    ) -> None:
        """A row the leg ranks at `sim`. By default a person other than its writer
        attested its current text and its search copy carries the flag."""
        text = f"{ns}/{key}"
        self.env.hits_by_ns.setdefault(ns, []).append(
            SearchHit(
                memory_key=key,
                memory_type=memory_type,
                content_excerpt=f"fact about {key}",
                distance=1.0 - sim,
                rank_score=sim,
                version=1,
                identity=(agent, "-", "-"),
                content_sha256=_sha(text),
            )
        )
        if flagged if flagged is not None else bool(verified_by):
            self.flagged.add((ns, key))
        self.heads[_id(ns, key, agent)] = {
            "version": 1,
            "status": "active",
            "actor": writer,
            "sensitivity": "",
            "content_sha256": _sha(text),
            "verified_by": verified_by,
            "verified_sha256": _sha(attested_text or text) if verified_by else "",
            "tombstoned_at": None,
            "redacted_at": None,
            "expires_at": None,
            "valid_to": None,
            **head,
        }

    def revoke(self, key: str, ns: str = HOME) -> None:
        """The review is withdrawn at the head; the search copy still carries the flag."""
        self.heads[_id(ns, key)] |= {"verified_by": "", "verified_sha256": ""}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def _search(**more: Any) -> Any:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": HOME,
        "agent": "a",
        "query": "what is my favorite color",
        "top_k": 5,
        "auto_touch": False,
        "reviewed_only": True,
    }
    degradations.begin()
    return await handler.handle_memory_search(MemorySearchInput(**{**base, **more}))


def _keys(out: Any) -> list[str]:
    return [h.memory_key for h in out.results]


async def test_only_rows_another_person_attested_at_current_content_are_served(
    world: _World,
) -> None:
    world.row("reviewed", 0.9)
    world.row("unattested", 0.8, verified_by="")
    out = await _search()
    assert _keys(out) == ["reviewed"]
    # The stamp is private: no hit carries it on the wire.
    assert "_reviewed" not in out.results[0].model_dump() and out.results[0].verified is False
    # Without the field both rows are served.
    assert _keys(await _search(reviewed_only=False)) == ["reviewed", "unattested"]


async def test_a_process_attestation_does_not_pass(world: _World) -> None:
    # The search copy's flag is set by a process's attestation too: it must not decide.
    world.row("by-a-pipeline", 0.9, verified_by="process:ci")
    world.row("by-a-person", 0.8)
    out = await _search()
    assert _keys(out) == ["by-a-person"]
    assert out.retrieval_work["review_filter_dropped"] == 1


async def test_a_row_attested_by_its_own_writer_does_not_pass(world: _World) -> None:
    world.row("own", 0.9, writer=ADA, verified_by=ADA)
    world.row("unrecorded-writer", 0.8, writer="")
    # A row with no recorded writer passes when a person attested it, as the copy rules decide.
    assert _keys(await _search()) == ["unrecorded-writer"]


async def test_an_edited_reviewed_row_does_not_pass(world: _World) -> None:
    world.row("edited", 0.9, attested_text="the text before the edit")
    assert _keys(await _search()) == []


async def test_a_row_whose_mirror_says_verified_and_whose_review_was_revoked_is_dropped(
    world: _World,
) -> None:
    world.row("revoked", 0.9)
    world.revoke("revoked")
    out = await _search()
    assert _keys(out) == [] and out.retrieval_work["review_filter_dropped"] == 1


async def test_a_row_attested_before_its_mirror_lands_is_absent(world: _World) -> None:
    world.row("just-attested", 0.9, flagged=False)
    out = await _search()
    assert _keys(out) == []
    # The leg never returned it, so the check dropped nothing.
    assert out.retrieval_work["review_filter_dropped"] == 0


async def test_a_row_with_no_stored_content_hash_does_not_pass(world: _World) -> None:
    world.row("no-hash", 0.9, content_sha256="")
    world.row("unset-hash", 0.8, content_sha256="0")
    assert _keys(await _search()) == []


async def test_a_row_the_review_read_did_not_return_is_dropped(world: _World) -> None:
    world.row("gone", 0.9)
    del world.heads[_id(HOME, "gone")]
    world.row("tombstoned", 0.8, tombstoned_at=datetime(2026, 1, 1, tzinfo=UTC))
    assert _keys(await _search()) == []


async def test_the_filter_runs_before_the_cut(world: _World) -> None:
    # Ten unreviewed rows outrank each reviewed one.
    for i in range(10):
        world.row(f"unreviewed-{i}", 0.99 - i / 100, verified_by="process:ci")
    for i in range(5):
        world.row(f"reviewed-{i}", 0.6 - i / 100)
    out = await _search(top_k=5)
    assert _keys(out) == [f"reviewed-{i}" for i in range(5)]
    assert out.retrieval_work["review_filter_dropped"] == 10
    # One read of the heads for the whole pool.
    assert len([r for r in world.head_reads if len(r) == 15]) == 1


async def test_process_attested_rows_outranking_a_reviewed_one_do_not_fill_the_page_with_unreviewed_rows(
    world: _World,
) -> None:
    for i in range(12):
        world.row(f"by-a-pipeline-{i}", 0.99 - i / 100, verified_by="process:ci")
    world.row("by-a-person", 0.5)
    # The page is short: no unreviewed row fills it.
    assert _keys(await _search(top_k=5)) == ["by-a-person"]


async def test_chunk_and_record_hits_take_no_pool_slot_of_a_reviewed_row(world: _World) -> None:
    """Fails when a namespace's read is cut with chunk hits in it: twelve chunks outrank
    the one attested row, the pool holds ten, and the row never reaches the check."""
    from dataclasses import replace

    from server.memory.app.retrieval import pool

    world.row("reviewed", 0.5)
    # A shape whose plan reads records, and a caller that lets chunks take every slot.
    shape: dict[str, Any] = {"search_mode": "temporal", "chunk_max_share": 1.0}
    assert _keys(await _search(reviewed_only=False, **shape)) == ["reviewed"]
    plain = world.env.search_queries[-1]
    out = await _search(**shape)
    assert _keys(out) == ["reviewed"]
    filtered = world.env.search_queries[-1]
    assert "record" in plain.execution_planes and "record" not in filtered.execution_planes
    # The plan the answer reports names what ran.
    assert "record" not in out.retrieval_plan
    # The chunk leg still runs: a long row's own chunks fold onto it before the cut.
    assert "chunk" in filtered.execution_planes

    fact = world.env.hits_by_ns[HOME][0]
    chunks = [
        SearchHit(
            memory_key=f"chunk:s1:{i}",
            memory_type="episodic",
            content_excerpt=f"turn {i}",
            distance=0.01 + i / 100,
            rank_score=0.99 - i / 100,
            source="chunk",
        )
        for i in range(12)
    ]
    cut = await pool._finish_pool(_FakeCH(), [*chunks, fact], replace(filtered, top_k=10))
    assert cut == [fact]
    unfiltered = await pool._finish_pool(_FakeCH(), [*chunks, fact], replace(plain, top_k=10))
    assert fact not in unfiltered and len(unfiltered) == 10


def _definition(key: str, term: str) -> dict[str, Any]:
    return {
        "memory_key": key,
        "value": json.dumps({"term": term, "aliases": [], "body": f"{term} is ..."}),
        "promoted_from": [promotion_source("o", HOME, "-", "-", "-", key)],
        "promoted_at": datetime(2026, 9, 30),
        "promotion_event": f"e-{key}",
        "total": 0,
        "version": 3,
    }


def _source(row: dict[str, Any], *, verified_by: str, writer: str = BOT) -> MemoryRow:
    """The namespace-wide head a shared definition was promoted from."""
    value = json.loads(row["value"])
    sha = _sha(row["memory_key"])
    return MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace=HOME,
        agent="-",
        user_id="-",
        session_id="-",
        memory_key=row["memory_key"],
        memory_type="definition",
        value=value,
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 9, 12, tzinfo=UTC),
        expires_at=None,
        actor=writer,
        content_sha256=sha,
        verified_by=verified_by,
        verified_sha256=sha if verified_by else "",
    )


@pytest.fixture
def definitions(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Two governed definitions and their sources, and the source reads made."""
    arr, mrr = _definition("definition/arr", "ARR"), _definition("definition/mrr", "MRR")
    state: dict[str, Any] = {
        "rows": [arr, mrr],
        "sources": {
            "definition/arr": _source(arr, verified_by=ADA),
            "definition/mrr": _source(mrr, verified_by="process:ci"),
        },
        "source_reads": 0,
    }

    async def shared_definitions(org: str, ns: str, limit: int, *, strong: bool) -> list[dict]:
        return [
            {**r, **{k: json.loads(r["value"])[k] for k in ("term", "aliases")}}
            for r in state["rows"]
        ]

    async def shared_values(org: str, ns: str, keys: list[str]) -> dict[str, tuple[str, int]]:
        return {r["memory_key"]: (r["value"], 3) for r in state["rows"] if r["memory_key"] in keys}

    async def heads(identity: Any, keys: list[str], **kw: Any) -> list[MemoryRow]:
        state["source_reads"] += 1
        return [state["sources"][k] for k in keys if k in state["sources"]]

    monkeypatch.setattr(term_leg.shared_repo, "shared_definitions", shared_definitions)
    monkeypatch.setattr(term_leg.shared_repo, "shared_values", shared_values)
    monkeypatch.setattr(memory_repo, "get_many_by_keys", heads)
    return state


async def test_a_governed_definition_passes_only_through_its_reviewed_source_row_and_adds_no_read(
    definitions: dict[str, Any],
) -> None:
    plain = await term_leg._read("o", HOME, "ARR and MRR", set(), None, "m")
    assert [h.memory_key for h in plain.hits] == ["definition/arr", "definition/mrr"]
    assert not any(h._reviewed for h in plain.hits)
    reads = definitions["source_reads"]

    leg = await term_leg._read("o", HOME, "ARR and MRR", set(), None, "m", reviewed_only=True)
    # Only the definition whose source a person other than its writer attested, stamped.
    assert [(h.memory_key, h._reviewed) for h in leg.hits] == [("definition/arr", True)]
    # The rule is judged on the source head the leg already reads.
    assert definitions["source_reads"] == 2 * reads

    # A later page serves the parked hit only while its source still passes.
    [parked] = leg.hits
    definitions["sources"]["definition/arr"] = _source(definitions["rows"][0], verified_by="")
    assert await term_leg.refresh_parked(
        "o", HOME, "ARR and MRR", [parked], whole=False, reviewed_only=True
    ) == [None]


async def test_a_governed_definition_is_served_first_by_a_filtered_search(
    world: _World, definitions: dict[str, Any]
) -> None:
    world.row("reviewed", 0.9)
    out = await _search(query="what is ARR and MRR")
    assert _keys(out) == ["definition/arr", "reviewed"]


async def test_a_row_added_after_the_cut_is_not_served(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.row("reviewed", 0.9)
    world.row("in-the-tail", 0.8)
    real = handler._floor_and_computed_evidence

    def _late(key: str, **fields: Any) -> _MemorySearchHit:
        return _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt="computed from rows nobody reviewed",
            distance=0.0,
            similarity=1.0,
            **fields,
        )

    async def _with_late_rows(ctx: Any, run: Any, hits: list[Any]) -> Any:
        hits, _aggregate, support = await real(ctx, run, hits)
        late = [_late("derived_aggregate", source="computed"), _late("definition/x", governed=True)]
        ctx.page_tail.append(_late("late-in-the-tail"))
        return late + hits, {"value": 3}, support

    monkeypatch.setattr(handler, "_floor_and_computed_evidence", _with_late_rows)
    out = await _search(top_k=1, paging=True)
    assert _keys(out) == ["reviewed"] and out.derived_aggregate is None
    assert out.retrieval_work["review_filter_dropped"] == 2
    # Nor is one parked for a later page.
    parked = json.loads(world.pages.blob or "{}")
    assert [h["memory_key"] for h in parked["hits"]] == ["in-the-tail"]


async def test_a_computed_row_takes_no_slot_of_a_filtered_page(
    world: _World, definitions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a computed row holds a place of the window beside a governed definition
    until the last guard drops it: the page is then one row short while a reviewed row
    waits in the tail."""
    from server.memory.app.search import computed

    computed_for: list[str] = []

    async def _aggregate(ctx: Any) -> dict[str, Any]:
        computed_for.append(ctx.input.query)
        return {"op": "count", "count": 3, "value": 3, "items": []}

    monkeypatch.setattr(computed, "_maybe_derived_aggregate", _aggregate)
    for i in range(4):
        world.row(f"row-{i}", 0.9 - i / 100)
    out = await _search(query="what is ARR and MRR", top_k=3)
    assert _keys(out) == ["definition/arr", "row-0", "row-1"]
    # No computed row is served under the field, so none is computed.
    assert out.derived_aggregate is None and computed_for == []
    plain = await _search(query="what is ARR and MRR", top_k=3, reviewed_only=False)
    assert _keys(plain)[0] == "derived_aggregate" and computed_for


async def test_a_failed_review_read_drops_the_rows_and_names_the_degraded_part(
    world: _World,
) -> None:
    world.row("reviewed", 0.9)
    world.fail = True
    out = await _search()
    assert _keys(out) == []
    assert any("review_check" in note for note in out.degraded)


def _wire(key: str, source: str = "fact", agent: str | None = "a") -> _MemorySearchHit:
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.1,
        similarity=0.9,
        source=source,
        version=1,
    )
    hit._row_identity = (agent, "-", "-") if agent else None
    return hit


async def test_chunks_digests_summaries_and_shared_rows_are_not_served(world: _World) -> None:
    world.row("reviewed", 0.9)
    hits = [
        _wire("chunk:s1:0", source="chunk"),
        _wire("chunk:s1:1"),
        _wire("digest", source="summary"),
        _wire("entity", source="entity_summary"),
        _wire("observed", source="observation"),
        _wire("derived_aggregate", source="computed"),
        _wire("reviewed", agent="_shared"),
        _wire("reviewed", agent=None),
        _wire("reviewed"),
    ]
    work: dict[str, Any] = {}
    input = MemorySearchInput(org="o", namespace=HOME, agent="a", query="q", reviewed_only=True)
    kept = await enforce_reviewed_only(hits, input, work)
    assert kept == [hits[-1]] and kept[0]._reviewed
    assert work["review_filter_dropped"] == 8
    # Only the row of loom.memory was read.
    assert world.head_reads == [[_id(HOME, "reviewed")]]


async def test_under_the_postgres_authority_a_review_withdrawn_at_the_head_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check reads ClickHouse under the Postgres memory authority: a
    review withdrawn at the head and not yet projected would be served from the copy
    that still carries it."""
    from server.core import pg
    from server.memory.store import pg_memory, reads

    attested = {
        "status": "active",
        "actor": BOT,
        "tombstoned_at": None,
        "content_sha256": _sha("text"),
        "verified_by": ADA,
        "verified_sha256": _sha("text"),
    }
    heads = {
        _id(HOME, "reviewed"): attested,
        _id(HOME, "withdrawn"): attested | {"verified_by": "", "verified_sha256": ""},
    }
    asked: list[tuple[str, ...]] = []

    async def authority_heads(keys: Any, columns: tuple[str, ...]) -> dict[IdentityKey, Any]:
        asked.append(columns)
        return {k: heads[k] for k in keys}

    def projection() -> Any:
        raise AssertionError("the heads are read from the authority, not from ClickHouse")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "guidance_heads", authority_heads)
    monkeypatch.setattr(reads, "_default_client", projection)
    work: dict[str, Any] = {}
    input = MemorySearchInput(org="o", namespace=HOME, agent="a", query="q", reviewed_only=True)
    kept = await enforce_reviewed_only([_wire("withdrawn"), _wire("reviewed")], input, work)
    assert [h.memory_key for h in kept] == ["reviewed"] and work["review_filter_dropped"] == 1
    # Every fact the rule reads is asked of the authority.
    rule = {"status", "tombstoned_at", "actor", "verified_by", "verified_sha256", "content_sha256"}
    assert len(asked) == 1 and rule <= set(asked[0])


async def test_the_side_legs_that_serve_no_memory_row_are_not_launched(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.memory.app.retrieval as retrieval

    launched: list[str] = []

    async def _summaries(*a: Any, **kw: Any) -> list[Any]:
        launched.append("sessions")
        return []

    async def _present(*a: Any, **kw: Any) -> list[str]:
        launched.append("entity_summary")
        return []

    monkeypatch.setattr(retrieval, "fetch_session_summaries", _summaries)
    monkeypatch.setattr(retrieval, "summary_entities_present", _present)
    world.row("reviewed", 0.9)
    await _search(reviewed_only=False)
    assert sorted(launched) == ["entity_summary", "sessions"]
    launched.clear()
    assert _keys(await _search()) == ["reviewed"] and launched == []


async def test_a_proposed_row_is_not_served(world: _World) -> None:
    world.row("on-trial", 0.9, status="proposed")
    world.row("superseded", 0.8, status="superseded")
    world.row("accepted", 0.7)
    out = await _search(include_proposed=True, include_superseded=True)
    assert _keys(out) == ["accepted"]


def test_the_pool_is_widened_once_with_the_quality_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "memory_search_quality_pool_multiplier", 3)
    monkeypatch.setattr(settings, "memory_search_max_pool_top_k", 10_000)

    def pool(**fields: Any) -> int:
        input = MemorySearchInput(org="o", namespace=HOME, query="q", top_k=5, **fields)
        return plan._quality_pool(input, 100, settings)

    assert pool() == 100
    assert pool(reviewed_only=True) == pool(quality_filter=True) == 300
    assert pool(reviewed_only=True, quality_filter=True) == 300


async def _refused(world: _World, field: str, **fields: Any) -> str:
    """The message of the 422 a search with `fields` is refused with."""
    world.row("reviewed", 0.9)
    with pytest.raises(ValidationError) as refused:
        await _search(**fields)
    message = str(refused.value)
    assert "reviewed_only" in message and field in message
    # Refused before any read.
    assert world.env.search_queries == [] and world.head_reads == []
    return message


async def test_as_of_is_refused(world: _World) -> None:
    await _refused(world, "as_of", as_of=datetime(2026, 1, 1, tzinfo=UTC))


async def test_known_as_of_is_refused(world: _World) -> None:
    await _refused(world, "known_as_of", known_as_of=datetime(2026, 1, 1, tzinfo=UTC))


async def test_recent_first_is_refused(world: _World) -> None:
    await _refused(world, "recent_first", recent_first=2)


async def test_anchor_first_is_refused(world: _World) -> None:
    await _refused(world, "anchor_first", anchor_first=2)


async def test_bodies_unit_is_refused(world: _World) -> None:
    await _refused(world, 'bodies "unit"', bodies="unit")


async def test_bodies_source_is_refused(world: _World) -> None:
    message = await _refused(world, 'bodies "source"', bodies="source")
    # The caller sent the value: no namespace default is named.
    assert "retrieval default" not in message


async def test_legs_without_memory_are_refused(world: _World) -> None:
    await _refused(world, "legs", legs=["sessions"])


@pytest.mark.parametrize("bodies", ["source", "unit"])
async def test_a_namespace_default_of_source_bodies_is_refused(
    world: _World, monkeypatch: pytest.MonkeyPatch, bodies: str
) -> None:
    from server.memory.app import namespace_retrieval_defaults

    async def defaults(org: str, namespace: str) -> dict[str, Any]:
        return {"bodies": bodies}

    monkeypatch.setattr(namespace_retrieval_defaults, "resolve", defaults)
    # The request names no `bodies`: the namespace's default settles it.
    message = await _refused(world, f'bodies "{bodies}"')
    # The caller sent no `bodies`: the message says where the value came from.
    assert "retrieval default" in message
    # A caller that pins a body tier of memory rows is served.
    assert _keys(await _search(bodies="full")) == ["reviewed"]


async def test_the_trace_refuses_the_field(world: _World) -> None:
    with pytest.raises(ValidationError, match="reviewed_only is not served by memory.search_trace"):
        await handle_memory_search_trace(
            MemorySearchTraceInput(org="o", namespace=HOME, query="q", reviewed_only=True)
        )
    assert world.env.search_queries == []


async def _first_page(world: _World, **more: Any) -> Any:
    for i in range(6):
        world.row(f"row-{i}", 0.9 - i / 100)
    out = await _search(top_k=2, paging=True, **more)
    assert _keys(out) == ["row-0", "row-1"] and out.next_page
    return out


async def test_a_review_revoked_between_pages_is_not_served_on_the_next_page(
    world: _World,
) -> None:
    first = await _first_page(world)
    assert json.loads(world.pages.blob or "{}")["reviewed_only"] is True
    world.revoke("row-2")
    second = await _search(top_k=2, page=first.next_page)
    # The page fills from the rows after the one it dropped.
    assert _keys(second) == ["row-3", "row-4"] and second.stale_dropped == 1
    world.fail = True
    third = await _search(top_k=2, page=second.next_page)
    # A review read that fails serves no row of the page, and says so.
    assert _keys(third) == [] and any("review_check" in note for note in third.degraded)


async def test_a_page_call_claiming_the_filter_for_an_unfiltered_page_is_refused(
    world: _World,
) -> None:
    first = await _first_page(world, reviewed_only=False)
    assert "reviewed_only" not in json.loads(world.pages.blob or "{}")
    with pytest.raises(ValidationError, match="reviewed_only cannot be combined with page"):
        await _search(top_k=2, page=first.next_page)
    # Without the claim the page is served as it was searched.
    plain = await _search(top_k=2, page=first.next_page, reviewed_only=False)
    assert _keys(plain) == ["row-2", "row-3"]


async def test_a_filtered_page_stays_filtered_when_the_page_call_omits_the_field(
    world: _World,
) -> None:
    first = await _first_page(world)
    world.revoke("row-3")
    second = await _search(top_k=2, page=first.next_page, reviewed_only=False)
    assert _keys(second) == ["row-2", "row-4"]


async def test_every_namespace_of_an_all_mine_search_is_filtered(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.fanout import Fanout

    async def _mine(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, "other"), cap=32)

    patch_handler_name(monkeypatch, "resolve_fanout", _mine)
    world.row("home-reviewed", 0.9)
    world.row("home-unreviewed", 0.8, verified_by="process:ci")
    world.row("other-reviewed", 0.7, ns="other")
    world.row("other-unreviewed", 0.6, ns="other", verified_by="process:ci")
    out = await _search(namespace_scope="all_mine")
    assert sorted(_keys(out)) == ["home-reviewed", "other-reviewed"]
    # Each row was read under its own namespace.
    read = {key[1:2] + key[5:] for keys in world.head_reads for key in keys}
    assert ("other", "other-unreviewed") in read and ("ns", "home-unreviewed") in read


async def test_the_taken_up_list_holds_reviewed_rows_only(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _taken_up(org: str, home: str) -> list[str]:
        return ["team"]

    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", _taken_up
    )
    world.row("home", 0.9)
    world.row("team-reviewed", 0.8, ns="team")
    world.row("team-by-a-pipeline", 0.85, ns="team", verified_by="process:ci")
    out = await _search(namespace_scope="taken_up")
    assert _keys(out) == ["home"]
    assert [h.memory_key for h in out.taken_up_results] == ["team-reviewed"]


# ------------------------------------------------------------------ a reviewer's correction

BEN = "human:ben@example.com"
DECISION_ID = "00000000-0000-0000-0000-00000000000d"
# A mined decision: the extractor's identity, whose first writer is never a person.
MINED = {"memory_type": "decision", "agent": EXTRACTOR_AGENT, "memory_id": DECISION_ID}


class _Corrections:
    """S-R5's answer: the candidates the check names, and which it finds corrected (a
    `correct` record on a row whose first version the extractor wrote)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, found: set[str], fail: bool = False):
        from server.memory.app.search import review_filter

        self.calls: list[list[Correction]] = []

        async def corrected(org: str, candidates: Any, **_: Any) -> set[str]:
            self.calls.append(list(candidates))
            if fail:
                raise RuntimeError("the review records did not answer")
            return {c.memory_id for c in candidates if c.memory_id in found}

        monkeypatch.setattr(review_filter.decision_reviews, "corrected_in_review", corrected)


async def test_a_decision_whose_head_is_its_reviewers_confirmed_correction_is_served(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision a reviewer corrected and confirmed in one review is dropped
    for being attested by its writer: the correction made them its writer."""
    s5 = _Corrections(monkeypatch, {DECISION_ID})
    world.row("fixed", 0.9, writer=BEN, verified_by=BEN, **MINED)
    assert _keys(await _search()) == ["fixed"]
    ((cand,),) = s5.calls
    assert cand == Correction(HOME, "fixed", DECISION_ID, BEN, _sha(f"{HOME}/fixed"))


async def test_a_mined_decision_confirmed_only_by_its_writer_is_not_served(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    s5 = _Corrections(monkeypatch, set())
    world.row("own", 0.9, writer=BEN, verified_by=BEN, **MINED)
    assert _keys(await _search()) == []
    # read on each pass (a short page widens the pool once), matching none
    assert s5.calls and all(c == s5.calls[0] for c in s5.calls)


async def test_a_recorded_decision_its_writer_corrected_is_not_served(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the writer of a recorded decision passes `reviewed_only` alone: they
    correct it in a review, and their `correct` record holds the current content. Only
    rows under the extractor's identity are read against the records."""
    s5 = _Corrections(monkeypatch, {DECISION_ID})
    world.row(
        "own", 0.9, writer=BEN, verified_by=BEN, memory_type="decision", memory_id=DECISION_ID
    )
    assert _keys(await _search()) == []
    assert s5.calls == []


async def test_a_self_verified_row_that_is_no_decision_reads_no_corrections(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    s5 = _Corrections(monkeypatch, {DECISION_ID})
    world.row("own", 0.9, writer=BEN, verified_by=BEN, memory_id=DECISION_ID)
    assert _keys(await _search()) == []
    assert s5.calls == []


async def test_a_decision_another_person_confirmed_passes_with_no_statement(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writer first: A wrote it, B confirmed it."""
    s5 = _Corrections(monkeypatch, set())
    world.row(
        "by-b", 0.9, writer=ADA, verified_by=BEN, memory_type="decision", memory_id=DECISION_ID
    )
    assert _keys(await _search()) == ["by-b"]
    assert s5.calls == []


async def test_a_failed_correction_read_drops_the_decision_and_says_so(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Corrections(monkeypatch, {DECISION_ID}, fail=True)
    world.row("fixed", 0.9, writer=BEN, verified_by=BEN, **MINED)
    world.row("reviewed", 0.8)
    out = await _search()
    assert _keys(out) == ["reviewed"]
    assert any("review_check_rows_dropped" in d for d in out.degraded or [])


def test_the_correction_statement_reads_the_raw_memory_id() -> None:
    """S-R5's golden shape: the answer names the id `mid`, never `memory_id` (an alias
    that shadows the UUID column the IN tuples read), every tuple starts with the raw
    column, and a row counts only when an extractor actor wrote its first version: the
    subquery that refuses a decision its writer recorded as `agent=loom-decisions` and
    corrected, since the identity is a request field and the actor is the server's."""
    from server.memory.store.decision_reviews import _CORRECTED_SQL

    sql = " ".join(_CORRECTED_SQL.split())
    assert "AS memory_id" not in sql
    assert "SELECT DISTINCT toString(memory_id) AS mid" in sql
    assert sql.count("(namespace, memory_id") == 3
    assert "action = 'correct'" in sql
    assert (
        "AND (namespace, memory_id) IN ( SELECT namespace, memory_id FROM loom.memory_versions"
        " WHERE org = {org:String} AND agent = {agent:String} AND user_id = '-'"
        " AND session_id = '-' AND (namespace, memory_key) IN"
        " {keys:Array(Tuple(String, String))} GROUP BY namespace, memory_id"
        " HAVING argMin(actor, version) IN {extractors:Array(String)})"
    ) in sql
    assert sql.endswith("LIMIT {n:UInt32}")


def test_the_correction_read_binds_uuid_pairs_and_answers_ids_as_named() -> None:
    import asyncio

    from server.memory.store import decision_reviews

    seen: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            seen.update(params)
            return [{"mid": DECISION_ID}]

    upper = DECISION_ID.upper()
    candidates = [
        Correction(HOME, "fixed", upper, BEN, "a" * 64),
        Correction(HOME, "odd", "not-a-uuid", BEN, "b" * 64),
    ]
    found = asyncio.run(decision_reviews.corrected_in_review("o", candidates, ch=_CH()))
    assert found == {upper}
    assert seen["pairs"] == [(HOME, DECISION_ID)]
    assert seen["quads"] == [(HOME, DECISION_ID, BEN, "a" * 64)]
    assert (seen["keys"], seen["agent"]) == ([(HOME, "fixed")], EXTRACTOR_AGENT)
    assert seen["extractors"] == sorted(EXTRACTOR_ACTORS)
    assert seen["n"] == 1
    assert asyncio.run(decision_reviews.corrected_in_review("o", [], ch=_CH())) == set()
