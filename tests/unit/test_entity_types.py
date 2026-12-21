"""Entity types: the extraction prompt offers a namespace's accepted types, a fact keeps
the types of its own entities, the write stores each accepted one as a row of
`loom.entity_type_rows`, a 'high' row gets no type, and the facts reads return the type
the most rows gave an entity."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_bulk import (
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_facts import FactsListInput, FactsRelatedInput
from server.memory.app import bulk_set, facts, pipeline
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.app.extract import handler
from server.memory.app.extract.extract import _extraction_system_prompt
from server.memory.app.extract.parse import _parse_fact_list
from server.memory.app.extract.prompts import ENTITY_TYPES_HEADER, entity_types_block
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.app.identity import EntityIdentity
from server.memory.app.pipeline_state import WorkflowState
from server.memory.app.projections import value_sha256, write_entity_types
from server.memory.store import entity_type_rows
from tests.unit.ch_fake import RecordingCH
from tests.unit.llm_fake import ScriptedLLM

ROW = "00000000-0000-0000-0000-000000000001"
SCOPE = SimpleNamespace(org="o", namespace="n")


def _prompt(types: Sequence[tuple[str, str]] = (), verbs: Sequence[str] = (), **kw: Any) -> str:
    return _extraction_system_prompt(
        False,
        existing_memories=None,
        namespace_categories=kw.pop("categories", None),
        custom_instructions=kw.pop("instructions", ""),
        types_block=entity_types_block(list(types), list(verbs)),
        **kw,
    )


def _accepts(monkeypatch: pytest.MonkeyPatch, *types: str, verbs: tuple[str, ...] = ()) -> None:
    from server.identity.app import namespace_ontology

    entries = tuple(namespace_ontology.OntologyEntry("entity_type", t, "", "") for t in types)
    entries += tuple(namespace_ontology.OntologyEntry("relation_verb", v, "", "") for v in verbs)

    async def load(org: str, namespace: str) -> tuple[Any, ...]:
        return entries

    monkeypatch.setattr(namespace_ontology, "load_ontology", load)


@pytest.mark.asyncio
async def test_a_failed_ontology_read_extracts_without_types_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.app import namespace_ontology

    async def down(org: str, namespace: str) -> tuple[Any, ...]:
        raise RuntimeError("TIMEOUT")

    monkeypatch.setattr(namespace_ontology, "load_ontology", down)
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        pipeline.degradations, "partial", lambda op, reason, *_a: noted.append((op, reason))
    )
    state = WorkflowState(org="o", namespace="n", agent="a", user_id="u")
    await pipeline._read_ontology(state)
    assert (state.namespace_entity_types, state.namespace_verbs) == ([], [])
    assert noted == [("memory.set_from_messages", "entity_types_unread")]


@pytest.mark.parametrize(("tags", "reads"), [([], 1), (["source:claude-code"], 0)])
@pytest.mark.asyncio
async def test_a_session_capture_reads_no_ontology(
    monkeypatch: pytest.MonkeyPatch, tags: list[str], reads: int
) -> None:
    import server.memory.app.extract as mx
    from server.identity.app import namespace_ontology
    from server.llm.client import LLMResult

    asked: list[str] = []

    async def load(org: str, namespace: str) -> tuple[Any, ...]:
        asked.append(namespace)
        return ()

    async def extract(*_a: Any, **_k: Any) -> Any:
        return mx.ExtractionResult(
            facts=[],
            llm_result=LLMResult(text="", tokens_in=1, tokens_out=1, provider="p", model="m"),
        )

    monkeypatch.setattr(namespace_ontology, "load_ontology", load)
    monkeypatch.setattr(mx, "extract_from_messages", extract)
    state = WorkflowState(
        org="o", namespace="n", agent="a", messages=[{"role": "user", "content": "x"}]
    )
    state.extra_tags = tags
    await pipeline._step_llm_extract(state, {})
    assert asked == ["n"] * reads


def test_a_namespace_without_types_keeps_its_prompt() -> None:
    assert _prompt(verbs=["owns"]) == _prompt()


def test_the_types_block_follows_the_categories_and_precedes_the_caller() -> None:
    prompt = _prompt(
        categories=[{"name": "billing", "description": "money"}],
        instructions="be brief",
        types=[("service", "A deployed\nservice"), ("team", "")],
        verbs=["owns"],
    )
    categories = prompt.index("NAMESPACE CATEGORIES")
    types = prompt.index(ENTITY_TYPES_HEADER)
    assert categories < types < prompt.index("ADDITIONAL CALLER INSTRUCTIONS")
    block = prompt[types:]
    assert "  - service: A deployed service\n  - team\n" in block
    assert '"entity_types": {"<an entity of the fact>": "service"}' in block
    # A denied relation, an undated end and a reversed wording keep the text's own words;
    # a dated end keeps the listed word and its `valid_to`.
    assert (
        "\nPrefer these relation words when one names the relation the text states: owns\n"
        'Each reads subject first, as written ("a written_by b": b wrote a), so a wording '
        "that runs the other way swaps subject and object. A relation the text denies keeps "
        'words of its own ("does_not_use", not "uses"), and so does one it says has ended '
        "without saying when; one that ended on a date keeps the listed word, with that "
        "date as the fact's `valid_to`.\n"
    ) in block


def test_the_block_offers_the_first_twenty_types_and_verbs() -> None:
    types = [(f"type_{n:02d}", "") for n in range(25)]
    verbs = [f"verb_{n:02d}" for n in range(25)]
    block = entity_types_block(types, verbs)
    assert [f"type_{n:02d}" in block for n in (0, 19, 20)] == [True, True, False]
    offered = "Prefer these relation words when one names the relation the text states: "
    assert block.split(offered)[1].split("\n")[0] == ", ".join(verbs[:20])


def test_the_sweep_prompt_carries_the_types_block() -> None:
    types = [("service", "A deployed service")]
    block = entity_types_block(types, [])
    # The block last in the prompt, with no caller instructions after it.
    assert slim_sweep_system_prompt(_prompt(types, instructions="be brief"), block).endswith(block)
    # Caller instructions that quote the header stay out of the sweep's prompt.
    quoting = _prompt(instructions=f"{ENTITY_TYPES_HEADER}: service, team")
    assert ENTITY_TYPES_HEADER not in slim_sweep_system_prompt(quoting, "")


def test_a_fact_keeps_the_types_of_its_own_entities() -> None:
    reply = {
        "facts": [
            {
                "key": "billing_owner",
                "value": "The Billing API belongs to Maria.",
                "entities": ["Billing API", "Maria"],
                "entity_types": {"billing api": " Service ", "Maria": "Person", "x": "team"},
            },
            {"key": "k2", "value": "v", "entities": ["maria"], "entity_types": ["person"]},
        ]
    }
    first, second = _parse_fact_list(json.dumps(reply))
    assert first.entity_types == {"billing api": "service", "maria": "person"}
    assert second.entity_types == {}


@pytest.mark.asyncio
async def test_the_write_step_passes_the_accepted_types_by_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingCH(strict=False).install(monkeypatch)
    passed: dict[str, Any] = {}

    async def write(bulk_input: Any, **kw: Any) -> MemoryBulkSetOutput:
        passed.update(kw)
        return MemoryBulkSetOutput(
            written=[_BulkSetResult(memory_key=e.memory_key, version=1) for e in bulk_input.entries]
        )

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", write)
    state = WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        namespace_entity_types=[("Service", "a deployed service")],
        extracted_facts=[
            {
                "key": "billing_owner",
                "value": "The billing API is owned by payments.",
                "entities": ["billing api", "payments"],
                "entity_types": {"billing api": "service", "payments": "team"},
            },
            {"key": "user_tea", "value": "User drinks green tea."},
        ],
    )
    await pipeline._step_bulk_write(state, {})
    assert passed == {"entity_types": {"billing_owner": {"billing api": "Service"}}}


@pytest.mark.asyncio
async def test_an_ingest_offers_the_accepted_types_and_writes_the_ones_the_model_gave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingCH(strict=False).install(monkeypatch)
    _accepts(monkeypatch, "Service")
    fact = {
        "key": "billing_owner",
        "value": "The billing API is owned by payments.",
        "entities": ["billing api", "payments"],
        "entity_types": {"billing api": "service", "payments": "team"},
    }
    llm = ScriptedLLM([json.dumps({"facts": [fact]}), '{"facts": []}'], repeat_last=True)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    passed: dict[str, Any] = {}

    async def write(bulk_input: Any, **kw: Any) -> MemoryBulkSetOutput:
        passed.update(kw)
        return MemoryBulkSetOutput(
            written=[_BulkSetResult(memory_key=e.memory_key, version=1) for e in bulk_input.entries]
        )

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", write)
    state = WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        messages=[{"role": "user", "content": "The billing API is owned by payments."}],
        coverage_sweep=False,
        llm_cache=False,
    )
    await pipeline._step_llm_extract(state, {})
    assert ENTITY_TYPES_HEADER in llm.calls[0].system
    assert "  - Service\n" in llm.calls[0].system
    await pipeline._step_bulk_write(state, {})
    assert passed == {"entity_types": {"billing_owner": {"billing api": "Service"}}}


@pytest.mark.asyncio
async def test_a_type_outside_the_accepted_set_warns_once() -> None:
    state = SimpleNamespace(
        extracted_facts=[
            {"entity_types": {"a": "service", "b": "gizmo"}},
            {"entity_types": {"c": "gizmo"}, "relations": [["a", "owns", "c"]]},
        ]
    )

    async def ontology(org: str, namespace: str) -> dict[str, list[str]]:
        return {"entity_type": ["Service"], "relation_verb": ["owns"]}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("server.identity.app.namespace_ontology.load_namespace_ontology", ontology)
        warnings = await handler._ontology_warnings(SCOPE, state)  # type: ignore[arg-type]
    assert warnings == ["entity_type:gizmo not in accepted ontology"]


@pytest.mark.asyncio
async def test_a_failed_ontology_read_drops_the_warnings_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.app import namespace_ontology
    from server.identity.store import ontology as ontology_store

    class Down:
        async def query_all(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("ontology read")

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(namespace_ontology._ontology_cache, "get", lambda _k: None)
    monkeypatch.setattr(ontology_store, "_default_client", lambda: Down())
    monkeypatch.setattr(
        handler._degradations, "partial", lambda op, reason, *_a: noted.append((op, reason))
    )
    state = SimpleNamespace(extracted_facts=[{"relations": [["a", "owns", "b"]]}])
    assert await handler._ontology_warnings(SCOPE, state) == []  # type: ignore[arg-type]
    assert noted == [("memory.set_from_messages", "ontology_warnings_dropped")]


@pytest.mark.asyncio
async def test_the_write_stores_each_typed_entity_its_row_names() -> None:
    ch = RecordingCH()
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        entries=[
            _BulkSetEntry(memory_key="k", value="v", entities=["Billing API", "maria"]),
            _BulkSetEntry(memory_key="k2", value="w", entities=["payments"]),
        ],
    )
    results = [
        _BulkSetResult(memory_key="k", version=1, memory_id=ROW),
        _BulkSetResult(memory_key="k2", version=0, memory_id=""),
    ]
    types = {
        "k": {"billing api": "service", "maria": "person", "gone": "team"},
        "k2": {"payments": "team"},
    }
    await write_entity_types(bulk, results, types, ch=ch)
    sha = value_sha256(bulk.entries[0])
    row = {
        "org": "o",
        "namespace": "n",
        "memory_id": ROW,
        "user_id": "u",
        "content_sha256": sha,
        "agent": "a",
        "session_id": "-",
        "memory_key": "k",
    }
    assert ch.inserted("loom.entity_type_rows") == [
        {**row, "entity": "billing api", "entity_type": "service"},
        {**row, "entity": "maria", "entity_type": "person"},
    ]


@pytest.mark.asyncio
async def test_a_failed_type_write_leaves_the_batch_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[tuple[str, str]] = []

    async def fails(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(bulk_set, "write_entity_types", fails)
    monkeypatch.setattr(
        bulk_set.degradations, "partial", lambda op, reason, *_a: noted.append((op, reason))
    )
    state = _BulkWriteState(entity_types={"k": {"billing api": "service"}})
    await bulk_set._write_types(RecordingCH(), SCOPE, [], state)  # type: ignore[arg-type]
    assert noted == [("memory.bulk_set", "entity_types_dropped")]


@pytest.mark.parametrize(
    "types", [{}, {"plain": {"billing api": "service"}, "secret": {"maria": "person"}}]
)
@pytest.mark.asyncio
async def test_a_typed_batch_types_its_plain_rows_and_never_a_high_one(
    monkeypatch: pytest.MonkeyPatch, types: dict[str, dict[str, str]]
) -> None:
    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    for name in (
        "_drop_undeclared_of_rows_made_high",
        "_bulk_settle_then_audit",
        "write_entity_vectors",
        "write_entity_edges",
        "write_entity_triples",
        "write_derived_facts",
    ):
        monkeypatch.setattr(bulk_set, name, nothing)
    typed: list[list[str]] = []

    async def write(input: Any, results: Any, types: Any, **_k: Any) -> None:
        typed.append([e.memory_key for e in input.entries])

    monkeypatch.setattr(bulk_set, "write_entity_types", write)
    secret = "00000000-0000-0000-0000-000000000002"
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        entries=[
            _BulkSetEntry(memory_key="plain", value="v", entities=["Billing API"]),
            _BulkSetEntry(memory_key="secret", value="v", entities=["maria"]),
        ],
    )
    state = _BulkWriteState(entity_types=types)
    state.results = [
        _BulkSetResult(memory_key="plain", version=1, memory_id=ROW),
        _BulkSetResult(memory_key="secret", version=1, memory_id=secret),
    ]
    state.memory_rows = [
        {"memory_id": secret, "memory_key": "secret", "version": 1, "sensitivity": "high"}
    ]
    await bulk_set._bulk_run_projections(RecordingCH(), bulk, state, None, None, {})  # type: ignore[arg-type]
    assert typed == ([["plain"]] if types else [])


@pytest.mark.asyncio
async def test_an_entitys_type_is_the_one_the_most_rows_gave_it() -> None:
    ch = RecordingCH().on(
        "FROM loom.entity_type_rows",
        [
            {"entity": "billing api", "entity_type": "team", "rows": 2},
            {"entity": "billing api", "entity_type": "service", "rows": 2},
            {"entity": "maria", "entity_type": "person", "rows": 1},
            {"entity": "maria", "entity_type": "team", "rows": 3},
        ],
    )
    got = await entity_type_rows.entity_types(
        ch, org="o", namespace="n", entities=["maria", "billing api"]
    )
    assert got == {"billing api": "service", "maria": "team"}
    (read,) = ch.statements("FROM loom.entity_type_rows")
    assert read.params == {"org": "o", "ns": "n", "entities": ["billing api", "maria"]}


@pytest.mark.asyncio
async def test_a_clusters_names_vote_together() -> None:
    """`billing api` and `billing service` are one entity: the type is the one the rows of
    both gave most, each name read once. A hidden name (an empty cluster) has no type.
    Fails when an entity's type counts its own stored name's rows only."""
    ch = RecordingCH().on(
        "FROM loom.entity_type_rows",
        [
            {"entity": "billing api", "entity_type": "team", "rows": 2},
            {"entity": "billing service", "entity_type": "service", "rows": 3},
            {"entity": "billing api", "entity_type": "service", "rows": 1},
        ],
    )
    clusters = {
        "billing api": ("billing api", "billing service"),
        "billing service": ("billing service", "billing api"),
        "todo": (),
    }
    got = await entity_type_rows.entity_types(
        ch, org="o", namespace="n", entities=list(clusters), clusters=clusters
    )
    assert got == {"billing api": "service", "billing service": "service"}
    (read,) = ch.statements("FROM loom.entity_type_rows")
    assert read.params["entities"] == ["billing api", "billing service"]


_TRIPLE = {
    "subject": "billing api",
    "relation": "owned_by",
    "object": "payments team",
    "co_occur": 2,
    "last_seen": datetime(2026, 1, 2, 3, 4, 5),
    "provenance_tier": "extracted",
}


@pytest.mark.asyncio
async def test_facts_list_returns_each_end_types(monkeypatch: pytest.MonkeyPatch) -> None:
    _accepts(monkeypatch, "service")
    ch = RecordingCH().on("FROM loom.entity_triples", [_TRIPLE])
    ch.on(
        "FROM loom.entity_type_rows",
        [{"entity": "billing api", "entity_type": "service", "rows": 3}],
    )
    monkeypatch.setattr(facts, "get_client", lambda: ch)
    out = await facts.handle_facts_list(FactsListInput(org="o", namespace="n"))
    assert [(r.subject_type, r.object_type) for r in out.rows] == [("service", "")]
    (read,) = ch.statements("FROM loom.entity_type_rows")
    assert read.params["entities"] == ["billing api", "payments team"]


@pytest.mark.asyncio
async def test_a_failed_type_read_leaves_the_facts_read_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _accepts(monkeypatch, "service")
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        facts.degradations, "partial", lambda op, reason, *_a: noted.append((op, reason))
    )

    class Refusing(RecordingCH):
        async def query_all(self, sql: str, *a: Any, **kw: Any) -> Any:
            if "FROM loom.entity_type_rows" in sql:
                raise RuntimeError("SCHEMA_PENDING")
            return await super().query_all(sql, *a, **kw)

    types = await facts.cluster_types(
        Refusing(), SCOPE, ["billing api"], EntityIdentity("o", "n"), op="facts.list"
    )
    assert (types, noted) == ({}, [("facts.list", "entity_types_unread")])


@pytest.mark.asyncio
async def test_a_failed_ontology_read_is_said_and_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A facts read cannot tell an unread ontology from one with no type, so it says so;
    and the failure is not cached, so the next read asks again."""
    from server.identity.app import namespace_ontology
    from server.identity.store import ontology as ontology_store

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        facts.degradations, "partial", lambda op, reason, *_a: noted.append((op, reason))
    )
    reads: list[str] = []

    class Down:
        async def query_all(self, sql: str, *a: Any, **kw: Any) -> Any:
            reads.append(sql)
            raise RuntimeError("TIMEOUT")

    monkeypatch.setattr(ontology_store, "_default_client", lambda: Down())
    namespace_ontology._ontology_cache.pop(("o", "n"), None)
    types = await facts.cluster_types(
        RecordingCH(), SCOPE, ["billing api"], EntityIdentity("o", "n"), op="facts.related"
    )
    assert (types, noted) == ({}, [("facts.related", "entity_types_unread")])
    with pytest.raises(RuntimeError):
        await namespace_ontology.load_ontology("o", "n")
    assert len(reads) == 2


@pytest.mark.asyncio
async def test_no_type_is_read_while_the_namespace_accepts_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _accepts(monkeypatch, verbs=("own_by",))  # verbs only
    ch = RecordingCH().on("FROM loom.entity_triples", [_TRIPLE])
    monkeypatch.setattr(facts, "get_client", lambda: ch)
    out = await facts.handle_facts_list(FactsListInput(org="o", namespace="n"))
    assert [(r.subject_type, r.object_type) for r in out.rows] == [("", "")]
    assert ch.statements("entity_type_rows") == []


@pytest.mark.asyncio
async def test_facts_related_returns_the_seeds_type(monkeypatch: pytest.MonkeyPatch) -> None:
    _accepts(monkeypatch, "service")
    ch = RecordingCH().on(
        "FROM loom.entity_triples", [{"neighbor": "payments team", "role": "object", "co_occur": 2}]
    )
    ch.on(
        "FROM loom.entity_type_rows",
        [{"entity": "billing api", "entity_type": "service", "rows": 1}],
    )
    monkeypatch.setattr(facts, "get_client", lambda: ch)
    out = await facts.handle_facts_related(
        FactsRelatedInput(org="o", namespace="n", entity="Billing API")
    )
    assert (out.entity, out.entity_type) == ("billing api", "service")


@pytest.mark.asyncio
async def test_facts_related_takes_no_type_from_another_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ "Mars" also reads the edges of a stored "mar", but "mar" can be another entity:
    its type is not the type of "mars"."""

    async def types_of(
        ch: Any, input: Any, entities: Any, identity: Any, *, op: str
    ) -> dict[str, str]:
        return {"mar": "defect"}

    monkeypatch.setattr(facts, "cluster_types", types_of)
    monkeypatch.setattr(facts, "get_client", lambda: RecordingCH(strict=False))
    out = await facts.handle_facts_related(FactsRelatedInput(org="o", namespace="n", entity="Mars"))
    assert (out.entity, out.entity_type) == ("mars", "")
