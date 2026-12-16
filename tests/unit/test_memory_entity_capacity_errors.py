"""An entity filter above 64 raw names is refused before any read; a name's cluster
above 256 names is cut with a note."""

from __future__ import annotations

import asyncio

import pytest
from loom.errors import ValidationError as SDKValidationError
from loom.errors import from_response

from server.core.errors import VectorInputTooLargeError, classified
from server.memory.api.models_search import MemorySearchInput, MemorySearchTraceInput
from server.memory.app import identity as identity_app
from server.memory.app.search import scope, trace
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH, identity_has_time


def _ch() -> RecordingCH:
    return RecordingCH(strict=False)


@pytest.mark.parametrize("entry", ["scope", "trace"])
@pytest.mark.parametrize("repeated", [False, True], ids=["distinct", "repeated"])
async def test_internal_raw_filter_refuses_before_normalization_or_io(
    entry: str, repeated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    entities = ["same"] * 65 if repeated else [f"entity{i:03d}" for i in range(65)]
    request = MemorySearchInput(org="o", namespace="n", query="q").model_copy(
        update={"entity_filter": entities}
    )
    ch = _ch()

    def no_embedder():
        raise AssertionError("oversized input must not reach the embedder")

    monkeypatch.setattr(trace, "get_embedder", no_embedder)
    with pytest.raises(VectorInputTooLargeError):
        if entry == "scope":
            scope._entity_filter(request, [])
        else:
            traced = MemorySearchTraceInput(org="o", namespace="n", query="q").model_copy(
                update={"entity_filter": entities}
            )
            await trace.handle_memory_search_trace(traced)
    assert ch.calls == []


def test_parser_entities_obey_the_same_bound() -> None:
    request = MemorySearchInput(org="o", namespace="n", query="q")
    with pytest.raises(VectorInputTooLargeError):
        scope._entity_filter(request, ["same"] * 65)


@pytest.mark.parametrize("prelaunched", [False, True], ids=["serial", "prelaunched"])
async def test_a_cluster_above_256_names_is_cut_with_a_note_not_refused(
    prelaunched: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The asked name leads its namespace's names, cut at 256, and the answer says
    `identity_capped` where an alias expansion above 256 used to be a 422."""
    request = MemorySearchInput(org="o", namespace="n", query="q", entity_filter=["noah"])
    members = [f"alias {a}{b}" for a in "abcdefghijklmnopq" for b in "abcdefghijklmnopq"]
    ch = (
        _ch()
        .on(
            "SELECT mention_text, canonical_text, strategy",
            lambda _sql, params: [
                {
                    "mention_text": m,
                    "canonical_text": "noah",
                    "strategy": "",
                    "confidence": 1.0,
                    "created_at": None,
                }
                for m in params["names"]
                if m in members
            ],
        )
        .on(
            "member_rows",
            lambda _sql, params: [
                {"canonical_text": "noah", "mention_text": m, "inner_rows": 0}
                for m in members
                if "noah" in params["heads"]
            ],
        )
    )
    calibration = asyncio.create_task(asyncio.sleep(0))
    await calibration
    run = scope._SearchRun("", None, calibration, None)
    run.namespaces = ["n"]
    monkeypatch.setattr(identity_app, "get_client", lambda: ch)
    identity_has_time(monkeypatch)
    monkeypatch.setattr(scope, "_enrichment_parser_gate_active", lambda _input: prelaunched)

    async def settled(_input: object, _run: object, _work: object) -> None:
        return None

    monkeypatch.setattr(scope, "_settle_namespaces", settled)
    try:
        with degradations.scoped() as notes:
            await scope._prelaunch_canonical_lookup(request, run, [], {})
            await scope._resolve_entity_scope(request, run, [], {})
        assert run.effective_entity_filter == ["noah"]
        assert run.entity_filter_by_ns["n"][0] == "noah"
        assert len(run.entity_filter_by_ns["n"]) == 256
        assert "memory.search: identity_capped" in [str(n) for n in notes]
    finally:
        await run.close()


def test_input_refusal_keeps_its_code_and_nonretryable_sdk_class() -> None:
    refusal = VectorInputTooLargeError("entity_filter accepts at most 64 raw names")
    detail = classified(refusal.to_detail(), refusal.status_code)
    assert refusal.status_code == 422
    assert detail["code"] == "VECTOR_INPUT_TOO_LARGE"
    assert detail["category"] == "input" and detail["retryable"] is False
    error = from_response({"detail": detail}, refusal.status_code)
    assert isinstance(error, SDKValidationError)
    assert error.code == refusal.code and error.retryable is False
