"""An MCP tool result carries the answer, not the ranking."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import re
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.api.models_loom_search import SearchOutput
from server.memory.domain.use_guidance import guidance_for_row
from server.operations import read_projection
from server.transport import mcp_call, mcp_outcome, mcp_tools
from server.transport.lean_results import (
    DIAGNOSTIC_KEYS,
    lean,
    lean_pack,
    lean_result,
    lean_search_result,
)

# A representative loom_search payload, cut down: two fact hits, one episodic chunk, the reader paragraph, the
# retrieval accounting. The answer is one word.
PAYLOAD = {
    "memory": {
        "results": [
            {
                "memory_key": "fav_place",
                "memory_type": "semantic",
                "content_excerpt": '"mountain" (#fav_place)',
                "distance": 0.4227,
                "similarity": 0.577,
                "rank_score": 0.552,
                "temporal_anchor": "",
                "temporal_confidence": 0,
                "valid_at": "",
                "via_path": [],
                "entities": [],
                "user_id": "",
                "source": "fact",
                "status": "active",
                "version": 1789756953983417900,
                "created_at": "2026-09-18 18:42:33",
                "namespace": "alice",
                "body_truncated": False,
                "next": "",
                "source_resource_id": "",
                "source_class": "asserted",
                "verified": False,
                "explanation": "fact hit from namespace alice; similarity=0.58; rank_score=0.55; mode=semantic",
                "session_id": "-",
                "speaker": "",
                "about_other": False,
                "derived_from": [],
                "score_components": {
                    "semantic": 0.577,
                    "rank_score": 0.552,
                    "reinforcement": -0.0256,
                    "rank_score_raw": 0.552,
                    "entity_ann_boost": 0,
                    "foreign": 1,
                },
            },
            {
                "memory_key": "chunk:c955:0",
                "memory_type": "episodic",
                "content_excerpt": "[user @ 2026-09-18 18:42] [tool_use] tool=mcp__plugin_clickhouse-loom_loom__loom_search ...",
                "distance": 0.594,
                "similarity": 0.406,
                "rank_score": 0.446,
                "source": "chunk",
                "status": "",
                "version": 0,
                "created_at": "",
                "namespace": "alice",
                "explanation": "chunk hit",
                "score_components": {"semantic": 0.406, "token_density": 0.04},
            },
        ],
        "reader_block": '[2026-09-18 18:42] [fav_place] (semantic) "mountain" (#fav_place)',
        "reader_instructions": "You answer a question using ONLY the stored memories provided below. "
        * 40,
        "bodies_returned": 0,
        "bodies_elided": 0,
        "tokens_returned": 0,
        "namespaces_searched": ["alice"],
        "candidates_total": 38,
        "next_page": "page/e533e035bf78456a6d5d@0",
        "page_offset": 0,
        "chunk_share": 0.6,
        "embedding_model": "text-embedding-3-large",
        "next": "",
        "scratchpad": "",
        "scratchpad_blocks": 0,
        "reinforcement": "not_credited (measurement_label)",
        "graph_seeds": 0,
        "graph_neighbors_added": 0,
        "triples_extracted_from_query": 0,
        "triples_matched": 0,
        "set_expansion_phrases": 0,
        "top_k_ceiling": 0,
        "abstain": False,
        "abstain_reason": "",
        "abstain_code": "",
        "degraded": [],
        "recipe": "",
        "score_explanation": "mode=semantic; plan=...",
        "retrieval_confidence": 0.597,
        "retrieval_risk": "medium",
        "route_agreement": 1,
        "calibration_explanation": "top_similarity=0.58, margin=0.07",
        "fallback_rounds_used": 0,
        "fallback_budget_exhausted": False,
        "fallback_elapsed_ms": 2107,
        "retrieval_plan": "mode=semantic, planes=fact,chunk, hyde=off, budget=standard",
        "retrieval_cost_estimate": {
            "budget_class": "standard",
            "llm_calls": 1,
            "vector_queries": 24,
        },
        "retrieval_work": {
            "stage_ms": {"plan": 0.3, "embed": 0.2, "vector_legs": 536, "total": 990.3},
            "vector_queries": 23,
            "namespace_count": 24,
        },
        "pending_extraction": 0,
        "derived_aggregate": None,
    },
    "knowledge": {
        "results": [],
        "embedding_model": "text-embedding-3-large",
    },
    "profile": {"results": []},
    # as the fan-out serves conversation.search's answer
    "conversations": {
        "results": [
            {
                "ref": "session:4ab6#3",
                "thread_id": "4ab6",
                "msg_id": "8a46",
                "said": "user",
                "ts": datetime(2026, 7, 14, 11, 7, 12, tzinfo=UTC),
                "title": "",
                "by": "",
                "content_excerpt": "which location u r on?",
                "namespace": "",
                "source": "conversation",
                "match": "lexical",
            }
        ],
        "namespaces_skipped": [],
        "lexical_truncated": False,
        "empty_note": "",
    },
}


def _tokens(obj: object) -> int:
    return len(json.dumps(obj, default=str)) // 4


def test_lean_keeps_the_answer_and_drops_the_ranking() -> None:
    out = lean(PAYLOAD)
    hits = out["memory"]["results"]
    assert [h["memory_key"] for h in hits] == ["fav_place", "chunk:c955:0"]
    first = hits[0]
    assert first["content_excerpt"].startswith('"mountain"')
    assert first["similarity"] == 0.577 and first["created_at"] == "2026-09-18 18:42:33"
    assert first["source_class"] == "asserted" and first["namespace"] == "alice"
    assert first["version"] == 1789756953983417900, "a write receipt clients read back"
    # ranking, accounting and the reader paragraph are gone at every depth
    for k in DIAGNOSTIC_KEYS:
        assert k not in out["memory"], k
        assert k not in first, k
    # empties are gone; meaningful empties (result lists) stay
    for k in ("temporal_anchor", "valid_at", "via_path", "entities", "user_id", "next", "speaker"):
        assert k not in first, k
    assert out["knowledge"]["results"] == [] and out["profile"]["results"] == []
    # what a reader still needs to trust the answer
    assert out["memory"]["retrieval_confidence"] == 0.597
    assert out["memory"]["next_page"].startswith("page/")
    assert out["memory"]["abstain"] is False
    assert out["conversations"]["results"][0]["content_excerpt"] == "which location u r on?"


def test_lean_cuts_the_payload_by_more_than_half() -> None:
    before, after = _tokens(PAYLOAD), _tokens(lean(PAYLOAD))
    assert after < before / 2, (before, after)


def test_a_row_served_short_says_so() -> None:
    """`body_truncated` stays when it is true: a shared row served short under
    `bodies="unit"` has an empty `next`, so nothing else says it was cut."""
    rows = [
        {"memory_key": "release/checklist", "content_excerpt": "h", "body_truncated": True},
        {"memory_key": "whole", "content_excerpt": "w", "body_truncated": False, "next": ""},
    ]
    out = lean_result({"results": rows, "abstain": False}, {"query": "release checklist"})
    assert out["results"] == [
        {"memory_key": "release/checklist", "content_excerpt": "h", "body_truncated": True},
        {"memory_key": "whole", "content_excerpt": "w"},
    ]


def test_explain_keeps_everything() -> None:
    assert lean_result(PAYLOAD, {"query": "x", "explain": True}) is PAYLOAD
    assert lean_result(PAYLOAD, None) == lean(PAYLOAD)
    assert lean_result(["not", "a", "dict"], {}) == ["not", "a", "dict"]


def test_lean_never_changes_a_code_answer_the_hooks_read() -> None:
    # The plugin's capture hook reads results[].path / definitions[].path
    # (codeResponsePaths); a code answer keeps those and its bodies.
    code = {
        "definitions": [
            {
                "unit_id": "84ad",
                "path": "src/a.cpp",
                "start_line": 2635,
                "end_line": 2720,
                "symbol": "DB::X::f",
                "kind": "symbol",
                "signature": "",
                "body": "void f()",
                "elided": False,
                "body_hash": "661556b2",
                "description": "",
                "tier": "scip",
                "score": 0,
            }
        ],
        "ambiguous": False,
        "candidates": [],
        "tokens_returned": 126,
        "trace_run_id": "7d8d080d",
        "uses": [],
        "uses_truncated": False,
    }
    out = lean(code)
    d = out["definitions"][0]
    assert d["path"] == "src/a.cpp" and d["body"] == "void f()" and d["start_line"] == 2635
    assert "body_hash" not in d
    assert out["trace_run_id"] == "7d8d080d", "the capture hook stashes it with the paths"
    assert out["candidates"] == [] and out["ambiguous"] is False


def test_both_return_sites_go_through_the_trim() -> None:
    body = inspect.getsource(mcp_call).split("async def _call_tool(", 1)[1]
    body += inspect.getsource(mcp_outcome)
    assert "mcp_op_result(" in body, "success return (lean_result inside)"
    assert "lean_result(" in body, "idempotent replay"
    assert re.search(
        r"lean_search_result\(\s*payload,\s*arguments,\s*namespace,\s*why_note,?\s*\)",
        inspect.getsource(mcp_tools),
    )


def test_a_by_name_search_that_found_nothing_carries_no_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `memory.search` or `knowledge.search` result carries the call's request
    id. The assistant toolset, the one listing that serves `memory.search`, reads an op's
    output as HTTP returns it and files no report, so the id would reach no client that
    can name it. A `knowledge.search` called by name on another listing gets the lean
    shape of every by-name op, which carries none."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates, post_rows

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(post_rows, "post_handler_rows", no_rows)

    def served(op_name: str, result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        op = OPERATIONS_BY_NAME[op_name]
        arguments = {"org": "acme", "namespace": "team", "query": "freeze"}
        target = gates.authz_target(op, org="acme", namespace="team", auth=None)
        call = mcp_call._AdmittedCall(
            1, op, op.input_model(**arguments), arguments, None, "req-1", "", "team", "acme", target
        )
        reply = asyncio.run(mcp_outcome._success_response(call, result, 0, (None, None), None))
        answer = reply["result"]
        return json.loads(answer["content"][0]["text"]), answer["structuredContent"]

    hit = {"memory_key": "k", "content_excerpt": "text", "rank_score": 0.9}
    usable = {"results": [hit], "abstain": False, "retrieval_risk": "low", "embedding_model": "m"}
    for op_name, result in (
        ("memory.search", {**usable, "results": []}),
        ("memory.search", {**usable, "abstain": True, "retrieval_risk": "abstain"}),
        ("memory.search", {**usable, "retrieval_risk": "high"}),
        ("memory.search", {**usable, "degraded": ["rerank: input_order_kept (ReadTimeout)"]}),
        ("knowledge.search", {"results": [], "embedding_model": "m"}),
    ):
        text, structured = served(op_name, result)
        assert "request_id" not in text and "request_id" not in structured, (op_name, result)
        assert text == structured


def test_a_definition_never_carries_the_compiler_tiers_placeholder_signature() -> None:
    from server.code.domain.units import readable_signature, unit_from_symbol

    assert readable_signature("(scip:49f6e7a06ebc5aa8)") == ""
    assert readable_signature("()") == "()"
    assert readable_signature("(const String & query_id, size_t max_queries) const") == (
        "(const String & query_id, size_t max_queries) const"
    )
    assert readable_signature(None) == ""
    row = {
        "unit_id": "84ad",
        "path": "src/Storages/StorageSharedMergeTree.cpp",
        "start_line": 2635,
        "end_line": 2720,
        "qualified_name": "DB::StorageSharedMergeTree::mergeSelectingTask",
        "kind": "function",
        "signature": "(scip:49f6e7a06ebc5aa8)",
        "tier": "scip",
    }
    assert unit_from_symbol(row).signature == ""


def test_loom_search_hits_drop_the_metadata_the_model_never_acts_on() -> None:
    """On a three-row answer the key, excerpt, type, rank and dates stay; the
    scores' twin, the write receipt and the always-active status go; the home
    namespace is implied; zero counters vanish."""
    from server.transport.lean_results import lean_search_result

    out = lean_search_result(copy.deepcopy(PAYLOAD), {"query": "favorite place"}, "alice")
    hit = out["memory"]["results"][0]
    assert (
        hit["memory_key"] == "fav_place"
        and hit["content_excerpt"]
        and hit["memory_type"] == "semantic"
    )
    assert "rank_score" in hit and "created_at" in hit, (
        "no valid_at on this row: created_at is the only date"
    )
    for gone in ("similarity", "status", "source_class", "version", "namespace"):
        assert gone not in hit, gone
    for k in ("bodies_returned", "bodies_elided", "tokens_returned"):
        assert k not in out["memory"], k
    # A past-session turn keeps its ref, drops the ranking's fields and keeps its minute.
    (turn,) = out["conversations"]["results"]
    assert turn["ref"] == "session:4ab6#3" and turn["ts"] == "2026-07-14 11:07"
    assert not {"source", "match", "msg_id"} & set(turn)
    # A foreign row keeps its namespace; a dated row drops created_at.
    p = copy.deepcopy(PAYLOAD)
    p["memory"]["results"][0]["namespace"] = "core-tracker"
    p["memory"]["results"][0]["valid_at"] = "2026-09-18 18:43:00"
    h2 = lean_search_result(p, {}, "alice")["memory"]["results"][0]
    assert h2["namespace"] == "core-tracker" and "created_at" not in h2 and h2["valid_at"]
    assert lean_search_result(PAYLOAD, {"explain": True}, "alice") is PAYLOAD


def test_a_loom_search_hit_names_its_writer_only_when_it_has_one() -> None:
    """A row no user wrote carries the placeholder `-`, which names nobody: the lean hit
    leaves it out and keeps a named writer, and `explain=true`, the same shape with a
    `why` on each hit, leaves it out too."""
    from server.transport.lean_results import lean_search_result

    def hit(user_id: str) -> dict[str, object]:
        p = copy.deepcopy(PAYLOAD)
        p["memory"]["results"][0]["user_id"] = user_id
        return p

    assert "user_id" not in lean_search_result(hit("-"), {}, "alice")["memory"]["results"][0]
    named = lean_search_result(hit("ana"), {}, "alice")["memory"]["results"][0]
    assert named["user_id"] == "ana"
    explained = lean_search_result(hit("-"), {"explain": True}, "alice", lambda h: "the note")
    (first, *_rest) = explained["memory"]["results"]
    assert first["why"] == "the note" and "user_id" not in first


def test_lean_mcp_preserves_the_exact_guidance_of_each_served_item() -> None:
    memory = guidance_for_row({"status": "conflicted"}).model_dump()
    document = guidance_for_row(
        {"source_class": "external"}, code_state="not_applicable"
    ).model_dump()
    payload = {
        "memory": {"results": [{"memory_key": "one", "use_guidance": memory}]},
        "knowledge": {
            "results": [{"source_uri": "doc", "content": "claim", "use_guidance": document}]
        },
    }
    full = SearchOutput.model_validate(
        {**payload, "profile": {"error": "unavailable"}}
    ).model_dump()
    assert full["memory"] == payload["memory"]
    assert full["knowledge"] == payload["knowledge"]
    assert full["profile"] == {"error": "unavailable"}
    assert SearchOutput(memory={"error": "unavailable", "results": []}).model_dump()["memory"] == {
        "error": "unavailable",
        "results": [],
    }
    lean_search = lean_search_result(full, {"bodies": "none"})
    assert lean_search["memory"]["results"][0]["use_guidance"] == memory
    assert lean_search["knowledge"]["results"][0]["use_guidance"] == document
    context = lean_pack(
        {
            "rendered": "claim",
            "use_guidance": [
                {
                    "section": "knowledge",
                    "citation": "doc",
                    "item_index": 0,
                    "use_guidance": document,
                }
            ],
        }
    )
    assert context["use_guidance"][0]["use_guidance"] == document


def _past_answer() -> dict[str, object]:
    from datetime import UTC, datetime

    from server.core.past_time import Instants, KindCoverage, build_coverage
    from server.memory.api.models_crud import MemoryGetOutput

    coverage = build_coverage(
        Instants(clock="record", record_ns=1_900_000_000_000_000_000),
        namespace="ns",
        kinds=[KindCoverage(kind="memory", level="exact", retained_from=None)],
        gaps=[],
        todays=["access"],
        retention_days=None,
        valid_basis=None,
    )
    at = datetime(2030, 3, 1, tzinfo=UTC)
    out = MemoryGetOutput(
        found=True,
        value="the text of then",
        verdict="value",
        recorded_at=at,
        superseded_at=at,
        since="changed",
        coverage=coverage,
    )
    return out.model_dump(mode="json")


def test_lean_keeps_coverage_and_item_times() -> None:
    """The lean result keeps the coverage block whole (its empty `gaps` and null fields
    say what the answer covers) and the times of the version served."""
    from server.memory.api.models_crud import MemoryGetOutput
    from server.transport.lean_results import coverage_field, keep_coverage

    full = _past_answer()
    assert coverage_field(MemoryGetOutput) == "coverage"
    leaned = keep_coverage(MemoryGetOutput, full, lean_result(full, {}))
    assert leaned["coverage"] == full["coverage"]
    assert leaned["coverage"]["gaps"] == [] and "as_of" in leaned["coverage"]
    for name in ("verdict", "recorded_at", "superseded_at", "since", "value"):
        assert leaned[name] == full[name], name


def test_lean_adds_no_coverage_to_an_answer_without_one() -> None:
    from server.memory.api.models_crud import MemoryGetOutput
    from server.transport.lean_results import coverage_field, keep_coverage

    today = MemoryGetOutput(found=True, value="v").model_dump(mode="json")
    assert "coverage" not in keep_coverage(MemoryGetOutput, today, lean_result(today, {}))
    assert coverage_field(SearchOutput) == "coverage"
    present = SearchOutput().model_dump(mode="json")
    assert "coverage" not in lean_search_result(present, {})


def test_tool_text_starts_with_the_coverage_sentence() -> None:
    """A reader of the text block alone sees what the answer covers first; an answer
    with no coverage block is its JSON, as before."""
    from server.memory.api.models_crud import MemoryGetOutput
    from server.transport.lean_results import tool_text

    full = _past_answer()
    text = tool_text(MemoryGetOutput, full)
    summary, _, body = text.partition("\n")
    assert summary == full["coverage"]["summary"] and summary
    assert json.loads(body) == full
    today = {"found": True, "value": "v"}
    assert tool_text(MemoryGetOutput, today) == json.dumps(today)


def test_lean_keeps_item_times_on_list_entries() -> None:
    """The lean result of a list at another time keeps, on each entry, what says which
    version it is and what happened to the key since, and keeps the coverage whole."""
    from datetime import UTC, datetime

    from server.memory.api.models_crud import MemoryListOutput, _MemoryListEntry
    from server.transport.lean_results import coverage_field, keep_coverage, tool_text

    at = datetime(2030, 3, 1, tzinfo=UTC)
    entry = _MemoryListEntry(
        memory_key="k",
        memory_type="semantic",
        confidence=1.0,
        version=1_900_000_000_000_000_000,
        created_at=at,
        value="the text of then",
        verdict="value",
        recorded_at=at,
        superseded_at=at,
        since="deleted",
    )
    coverage = _past_answer()["coverage"]
    full = MemoryListOutput(
        entries=[entry], truncated=True, coverage=coverage, next_cursor="next"
    ).model_dump(mode="json")
    assert coverage_field(MemoryListOutput) == "coverage"
    leaned = keep_coverage(MemoryListOutput, full, lean_result(full, {}))
    assert leaned["coverage"] == full["coverage"] and leaned["next_cursor"] == "next"
    for name in ("verdict", "version", "recorded_at", "since", "superseded_at", "value"):
        assert leaned["entries"][0][name] == full["entries"][0][name], name
    assert tool_text(MemoryListOutput, full).startswith(full["coverage"]["summary"])
    today = MemoryListOutput(entries=[entry.model_copy(update={"verdict": None})], truncated=False)
    dumped = today.model_dump(mode="json")
    assert "coverage" not in dumped and "next_cursor" not in dumped
    assert not {"verdict", "since", "actor", "valid_to"} & set(dumped["entries"][0])


def _past_search() -> dict:
    """A `search.query` answer for another time: one hit matched by its words, one whose
    text a later deletion withholds, and the coverage block."""
    from server.core.past_time import Instants, build_coverage, kind_coverage
    from server.memory.api.models_search import _MemorySearchHit

    def hit(key: str, **fields: object) -> _MemorySearchHit:
        base: dict = {
            "memory_key": key,
            "memory_type": "semantic",
            "content_excerpt": "the text of then",
            "distance": 1.0,
            "similarity": 0.0,
            "status": "active",
            "source_class": "asserted",
            "version": 1_900_000_000_000_000_000,
            "matched_on": "words",
            "recorded_at": "2030-03-01T00:00:00Z",
            "since": "changed",
            "superseded_at": "2030-04-01T00:00:00+00:00",
        }
        return _MemorySearchHit(**{**base, **fields})

    coverage = build_coverage(
        Instants(clock="record", record_ns=1_900_000_000_000_000_000),
        namespace="team",
        kinds=[kind_coverage("memory"), kind_coverage("shared")],
        gaps=[],
        searched=True,
        todays=["ranking", "vectors", "access"],
        retention_days=None,
    )
    hits = [hit("plan"), hit("secret", content_excerpt="", withheld="refused")]
    return SearchOutput(
        memory={"results": [h.model_dump(mode="json") for h in hits]},
        coverage=coverage,
    ).model_dump(mode="json")


def test_lean_search_keeps_past_time_fields() -> None:
    """On an answer that has `coverage` a memory hit keeps the version served, when it
    was recorded, what happened to the key since, which leg matched it and why it has no
    text; the block passes through whole. A hit that lost `version` or `withheld` reads
    as today's row."""
    full = _past_search()
    out = lean_search_result(copy.deepcopy(full), {"query": "plan"}, "team")
    assert out["coverage"] == full["coverage"] and out["coverage"]["gaps"] == []
    plan, secret = out["memory"]["results"]
    assert plan["version"] == 1_900_000_000_000_000_000
    assert (plan["matched_on"], plan["since"]) == ("words", "changed")
    assert plan["recorded_at"] and plan["superseded_at"] and plan["withheld"] is None
    assert (secret["withheld"], secret.get("content_excerpt", "")) == ("refused", "")
    for gone in ("similarity", "status", "source_class"):
        assert gone not in plan, gone
    explained = lean_search_result(
        copy.deepcopy(full), {"query": "plan", "explain": True}, "team", lambda _h: "why"
    )
    assert explained["coverage"] == full["coverage"]
    assert explained["memory"]["results"][0]["version"] == 1_900_000_000_000_000_000


def test_search_text_starts_with_coverage_sentence() -> None:
    """The text of a `loom_search` result for another time starts with the coverage
    sentence, which names the namespace and that only it was searched; with no time
    field the text starts as before."""
    full = _past_search()
    answer = mcp_tools.search_answer(copy.deepcopy(full), {"query": "plan"}, "team", "")
    text = answer["content"][0]["text"]
    summary = full["coverage"]["summary"]
    assert text.startswith(summary) and "namespace team" in summary
    assert "Only this namespace was searched." in summary
    assert answer["structuredContent"]["coverage"] == full["coverage"]
    today = SearchOutput().model_dump(mode="json")
    assert "coverage" not in today
    text = mcp_tools.search_answer(today, {"query": "plan"}, "team", "")["content"][0]["text"]
    assert text.startswith("loom_search 'plan':")


def test_a_time_field_with_no_scope_named_searches_one_namespace_over_mcp() -> None:
    """Over MCP an unset scope is the fan-out; beside a time field it is the addressed
    namespace, and a scope the caller named is kept for the op to refuse."""
    from server.transport.mcp_defaults import coerce_search_arguments

    for fields, scope in (
        ({}, "all_mine"),
        ({"known_as_of": "2030-01-01T00:00:00Z"}, "this"),
        ({"as_of": "2030-01-01"}, "this"),
        ({"as_of": "2030-01-01", "namespace_scope": "all_mine"}, "all_mine"),
        ({"known_as_of": None}, "all_mine"),
    ):
        arguments = {"query": "q", **fields}
        coerce_search_arguments(arguments)
        assert arguments["namespace_scope"] == scope, fields


def test_stage_kept_only_when_undecided() -> None:
    decided = {"memory_key": "a", "said_by": "user", "stage": "decided", "value": "x"}
    undecided = {"memory_key": "b", "said_by": "assistant", "stage": "undecided", "value": "y"}
    assert lean(decided) == {"memory_key": "a", "value": "x"}
    assert lean(undecided) == undecided
    # a payload with `stage` and no `said_by` is some other object's stage
    other = {"name": "build", "stage": "decided"}
    assert lean(other) == other


def test_a_projected_list_entry_sends_no_stage_for_a_decided_row() -> None:
    """Fails when a memory.list entry projected by `fields` keeps the `stage` of a decided
    row on MCP: the entry carries `said_by` beside it, unnamed, so both are dropped."""
    from server.memory.api.models_crud import MemoryListOutput, _MemoryListEntry

    entry = _MemoryListEntry(
        memory_key="ci_cache",
        memory_type="preference",
        confidence=1.0,
        version=1,
        created_at=datetime(2026, 9, 1),
        tags=["source:claude-code", "source_role:user"],
        value="Pin exact versions",
    )
    entry._projection = read_projection.resolve(
        _MemoryListEntry, ["value"], always=read_projection.LIST_ENTRY_ALWAYS
    )
    payload = MemoryListOutput(entries=[entry], truncated=False).model_dump(mode="json")
    assert payload["entries"][0]["stage"] == "decided"
    assert lean(payload)["entries"] == [{"memory_key": "ci_cache", "value": "Pin exact versions"}]
