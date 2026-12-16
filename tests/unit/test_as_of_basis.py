"""The WHERE of the fact leg with and without a time field, and the clock `as_of_basis`
names.

A search with no time field filters today's rows and carries no time filter. A search
at another time is today's vectors joined to the as-of set: its WHERE holds the
identity, the vector tests and the semi-join, and no test of a row's present state.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery

AS_OF_SET = "SELECT agent, user_id, session_id, memory_key, sha FROM held"


def _q(**kw: Any) -> SearchQuery:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.0],
        top_k=5,
    )
    base.update(kw)
    return SearchQuery(**base)


def test_present_where_has_no_time_filter() -> None:
    where, params = _build_where(_q())
    joined = " ".join(where)
    assert "as_of" not in joined and "record_ns" not in joined
    assert not [name for name in params if "as_of" in name]
    # Today's rows: not deleted, not expired, inside their validity, in a served status.
    assert "e.tombstoned_at IS NULL" in where
    assert "(e.expires_at IS NULL OR e.expires_at > now())" in where
    assert "(e.valid_to IS NULL OR e.valid_to > now())" in where
    assert "e.status IN ('active', 'conflicted')" in where
    assert AS_OF_SET not in joined


def test_past_time_where_is_semi_join_without_live_state() -> None:
    where, params = _build_where(_q(as_of_set=(AS_OF_SET, {"record_ns": 7}), tags=["t"]))
    joined = " ".join(where)
    assert (
        "(e.agent, e.user_id, e.session_id, e.memory_key, e.content_sha256) IN "
        f"({AS_OF_SET})" in joined
    )
    assert "e.content_sha256 != ''" in joined
    assert params["record_ns"] == 7 and params["org"] == "o" and params["model"] == "m"
    # No test of the row's present state: the as-of set chose the versions, and a
    # vector whose text is unchanged since stands for the version held then.
    for live in ("tombstoned_at", "expires_at", "valid_to", "e.status", "now()", "hasAny("):
        assert live not in joined, live
    assert "e.org = {org:String}" in where and "e.namespace = {ns:String}" in where


@pytest.mark.parametrize("model", ["memory.search", "memory.ask"])
def test_basis_knowledge_time_resolves_to_record_clock(model: str) -> None:
    """`as_of` with `as_of_basis: knowledge_time` names the record clock, as
    `known_as_of` does: the two requests resolve to the same instants."""
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import past_time

    make = MemorySearchInput if model == "memory.search" else MemoryAskInput
    at = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)
    base: dict[str, Any] = {"org": "o", "namespace": "n", "query": "q", "namespace_scope": "this"}
    record = past_time.asked(model, make(**base, known_as_of=at))
    basis = past_time.asked(model, make(**base, as_of=at, as_of_basis="knowledge_time"))
    assert record is not None and record == basis
    assert record.clock == "record" and record.world is None
    assert record.record_defaulted is False
    assert past_time.asked(model, make(**base)) is None
    world = past_time.asked(model, make(**base, as_of=at))
    assert world is not None and world.world is not None and world.record_defaulted is True
