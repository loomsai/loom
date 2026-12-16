from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.memory.api.models_search import MemorySearchInput, MemorySearchTraceInput
from tests.unit.ch_fake import RecordingCH, identity_has_time


def _ch() -> RecordingCH:
    """A client that answers the read of the rows with none unless a case routes it."""
    return RecordingCH(strict=False)


@pytest.mark.parametrize(
    "model", [MemorySearchInput, MemorySearchTraceInput], ids=["search", "trace"]
)
@pytest.mark.parametrize("count", [0, 1, 64], ids=["empty", "one", "raw64"])
def test_supported_entity_filter_keeps_input_order(
    model: type[MemorySearchInput], count: int
) -> None:
    entities = [f"entity{i:03d}" for i in reversed(range(count))]

    request = model(org="o", namespace="n", query="q", entity_filter=entities)

    assert request.entity_filter == entities
    assert request.model_dump()["entity_filter"] == entities


@pytest.mark.parametrize(
    "model", [MemorySearchInput, MemorySearchTraceInput], ids=["search", "trace"]
)
@pytest.mark.parametrize("repeated", [False, True], ids=["distinct", "repeated"])
def test_entity_filter_refuses_raw65_before_deduplication(
    model: type[MemorySearchInput], repeated: bool
) -> None:
    entities = ["same"] * 65 if repeated else [f"entity{i:03d}" for i in range(65)]

    with pytest.raises(PydanticValidationError) as raised:
        model(org="o", namespace="n", query="q", entity_filter=entities)

    errors = raised.value.errors(include_url=False)
    assert len(errors) == 1
    assert errors[0]["loc"] == ("entity_filter",)
    assert errors[0]["type"] == "too_long"
    assert errors[0]["ctx"]["max_length"] == 64
    assert errors[0]["ctx"]["actual_length"] == 65


async def test_the_aggregate_term_takes_its_cluster_in_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The derived aggregate's term binds the names the search legs bind: its canonical
    form first, then its cluster (`bike gear` joined to `bike`), and a spelling only a
    row holds (`repo` for `repos`)."""
    from types import SimpleNamespace

    from server.memory.app import identity as identity_app
    from server.memory.app.search import computed

    joins = {"bike gear": "bike"}
    ch = (
        _ch()
        .on(
            "SELECT mention_text, canonical_text, strategy",
            lambda sql, params: [
                {
                    "mention_text": m,
                    "canonical_text": joins[m],
                    "strategy": "",
                    "confidence": 1.0,
                    "created_at": None,
                }
                for m in params["names"]
                if m in joins
            ],
        )
        .on(
            "member_rows",
            lambda sql, params: [
                {"canonical_text": c, "mention_text": m, "inner_rows": 0}
                for m, c in joins.items()
                if c in params["heads"]
            ],
        )
        .on(
            "FROM loom.memory_embeddings",
            lambda sql, params: [{"entity": s} for s in params["spellings"] if s == "repo"],
        )
    )
    monkeypatch.setattr(identity_app, "get_client", lambda: ch)
    identity_has_time(monkeypatch)
    scope = SimpleNamespace(org="o", namespace="n")
    repos, bike, none = await computed._canonical_terms(scope, ["repos", "bike", None])
    assert repos == ["repos", "repo"]
    assert bike == ["bike", "bike gear"]
    assert none is None
    first = ch.statements("SELECT mention_text, canonical_text")[0]
    assert {"repos", "bike"} <= set(first.params["names"]), "one gather for the terms"
