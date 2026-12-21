"""The coverage block of every search answer, against ClickHouse and the server: each of
`search.query`, `knowledge.search`, `memory.search` and `context.pack` ends with one
finished block within the summary view's bound, a hundred sources over two hundred
namespaces included; the documents leg names each source of the namespaces it read with
its sync state; a copy left out for its state is counted withheld; and a caller is told
of no source in a namespace it cannot read.

The server keeps a namespace's sources and states for
`LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS`, so a case that changes a state waits for the
answer that shows it (`wait_until`), never for a fixed time. A copy's stamp is kept for
`STAMP_CACHE_SECONDS` by each process, and an answer does not name the process that gave
it, so the withheld case waits out that life after it left the source unverified
(`stamps_adopted`), then reads its answers.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.read_envelope import ABSENCE_SENTENCE, SUMMARY_VIEW_MAX_CHARS
from tests.integration._eventually import stamps_adopted, wait_until
from tests.integration._resources import unique_org
from tests.integration._source_states import rewrite_detail
from tests.integration._sources import seed_source
from tests.integration.test_knowledge_source_expiry import _imported, _left
from tests.integration.test_source_worker_turn_ch import HOME, _assigned, _post
from tests.integration.test_worker_copy_withhold import QUERY, TWO_DAYS, _reader

NS = "coverage-team"


def _token(mint_test_token: Any, org: str, *namespaces: str) -> str:
    return str(
        mint_test_token(
            org=org, namespaces=list(namespaces) or [NS], roles=["writer"], subject="cora"
        )
    )


def _synced(
    ch_client: Any, org: str, name: str, status: str, ago: timedelta, namespace: str = NS
) -> None:
    """The sync state of the source `name` of `namespace` as a pass left it that ended
    `status` and last synced `ago` ago."""
    at = (datetime.now(UTC) - ago).replace(microsecond=0).isoformat()
    rewrite_detail(
        ch_client, org, namespace, name, lambda d: {**d, "status": status, "last_synced_at": at}
    )


def _coverage(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    answer = _post(base, token, op, body)
    assert answer.status_code == 200, f"{op}: {answer.text[:300]}"
    return dict(answer.json()["coverage"])


def _states(coverage: dict[str, Any]) -> list[tuple[str, str]]:
    return [(s["name"], s["state"]) for s in coverage.get("sources") or []]


def test_every_search_answer_ends_with_one_finished_block(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when one of the four answers has no coverage block, a block not finished
    (no summary, no completeness), or one past the summary view's bound."""
    org = unique_org("coverage-every")
    token = _token(mint_test_token, org)
    at = {"org": org, "namespace": NS}
    for op, body in (
        ("search.query", {"query": "kiln firing"}),
        ("knowledge.search", {"query": "kiln firing"}),
        ("memory.search", {"query": "kiln firing"}),
        ("context.pack", {"query": "kiln firing", "agent": "a"}),
    ):
        coverage = _coverage(control_plane_url, token, op, {**at, **body})
        assert isinstance(coverage["complete"], bool), op
        assert coverage["legs"] and coverage["summary"], op
        assert len(json.dumps(coverage)) <= SUMMARY_VIEW_MAX_CHARS, op
        if op != "context.pack":  # a pack may render a section from nothing searched
            assert coverage["summary"].endswith(ABSENCE_SENTENCE), op
    legs = _coverage(control_plane_url, token, "memory.search", {**at, "query": "kiln"})["legs"]
    assert [(leg["leg"], leg["state"]) for leg in legs] == [("memory", "searched")]


def test_the_documents_leg_names_each_source_with_its_sync_state(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a source is left out, judged by another rule, listed in another order
    (not current first, then by name), or listed in the summary view though current;
    or when a state the store changed is not shown within the cache's life."""
    org = unique_org("coverage-sources")
    token = _token(mint_test_token, org)
    for name in ("wiki", "archive", "broken", "fresh"):
        seed_source(ch_client, org, NS, name)
    _synced(ch_client, org, "wiki", "ok", timedelta(minutes=1))
    _synced(ch_client, org, "archive", "ok", timedelta(days=30))
    _synced(ch_client, org, "broken", "failed", timedelta(minutes=1))
    body = {"org": org, "namespace": NS, "query": "kiln firing"}
    expected = [
        ("archive", "behind"),
        ("broken", "not_syncing"),
        ("fresh", "unknown"),
        ("wiki", "current"),
    ]
    full = _coverage(control_plane_url, token, "knowledge.search", {**body, "coverage": "full"})
    assert _states(full) == expected and full["complete"] is False
    assert {s["kind"] for s in full["sources"]} == {"gdrive"}
    summary = _coverage(control_plane_url, token, "knowledge.search", body)
    assert _states(summary) == expected[:3] and summary["sources_current"] == 1
    query = _coverage(control_plane_url, token, "search.query", {**body, "coverage": "full"})
    assert _states(query) == expected
    pack = _coverage(
        control_plane_url, token, "context.pack", {**body, "agent": "a", "include_knowledge": True}
    )
    # The pack's many legs leave the summary view room for fewer names: the rest counted.
    shown = _states(pack)
    assert shown == expected[: len(shown)] and len(shown) + (pack.get("sources_more") or 0) == 3

    _synced(ch_client, org, "archive", "ok", timedelta(minutes=1))
    wait_until(
        lambda: (
            ("archive", "current")
            in _states(
                _coverage(
                    control_plane_url, token, "knowledge.search", {**body, "coverage": "full"}
                )
            )
        ),
        max_wait=30,
        description="the synced source reads current",
    )


def test_a_hundred_sources_over_two_hundred_namespaces_fit_the_summary_view(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """One search over 200 namespaces, every other one holding a source: 97 current and
    3 behind. Fails when the summary view passes its bound, does not count the 97
    current sources, names a source that is current or leaves one behind uncounted, or
    when the full view does not list all 100."""
    org = unique_org("coverage-bound")
    namespaces = [f"cb-{n:03d}" for n in range(200)]
    behind = {"src-007", "src-042", "src-093"}
    for n in range(100):
        name, namespace = f"src-{n:03d}", namespaces[2 * n]
        seed_source(ch_client, org, namespace, name)
        ago = timedelta(days=30) if name in behind else timedelta(minutes=1)
        _synced(ch_client, org, name, "ok", ago, namespace)
    token = _token(mint_test_token, org, *namespaces)
    body = {
        "org": org,
        "namespace": namespaces[0],
        "query": "kiln firing",
        "namespace_scope": "all_mine",
    }
    for op in ("knowledge.search", "search.query"):
        summary = _coverage(control_plane_url, token, op, body)
        assert len(json.dumps(summary)) <= SUMMARY_VIEW_MAX_CHARS, op
        assert summary["sources_current"] == 97, op
        named = {name for name, state in _states(summary) if state == "behind"}
        assert named <= behind and len(named) + (summary.get("sources_more") or 0) == 3, op
        full = _coverage(control_plane_url, token, op, {**body, "coverage": "full"})
        states = dict(_states(full))
        assert len(states) == 100, op
        assert {name for name, state in states.items() if state != "current"} == behind, op


def test_a_source_in_a_namespace_the_caller_cannot_read_is_named_nowhere(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when an all_mine search lists a source of a namespace its token does not
    name, or a search of the caller's own namespace lists another namespace's."""
    org = unique_org("coverage-scope")
    other = f"{NS}-{uuid.uuid4().hex[:6]}"
    hidden = f"hidden-{uuid.uuid4().hex[:6]}"
    seed_source(ch_client, org, other, hidden)
    seed_source(ch_client, org, NS, "wiki")
    token = _token(mint_test_token, org, NS)
    at = {"org": org, "namespace": NS, "query": "kiln"}
    refused = _post(control_plane_url, token, "knowledge.search", {**at, "namespace": other})
    assert refused.status_code in (403, 404) and hidden not in refused.text, refused.text[:300]
    for op, body in (
        ("knowledge.search", {"namespace_scope": "this", "coverage": "full"}),
        ("knowledge.search", {"namespace_scope": "all_mine", "coverage": "full"}),
        ("search.query", {"namespace_scope": "this", "coverage": "full"}),
        ("search.query", {"namespace_scope": "all_mine", "coverage": "full"}),
        ("context.pack", {"agent": "a", "include_knowledge": True}),
    ):
        answer = _post(control_plane_url, token, op, {**at, **body})
        assert answer.status_code == 200, f"{op}: {answer.text[:300]}"
        assert hidden not in answer.text, (op, body)
        assert _states(answer.json()["coverage"]) == [("wiki", "unknown")], (op, body)


@pytest.mark.asyncio
async def test_a_copy_left_out_for_its_state_is_counted_withheld(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy of a source nobody verified within the bound is served, is not
    counted withheld once, leaves the answer complete, or when its source does not read
    `not_syncing` after a day without a verified turn."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "coverage-withheld"
    )
    reader = _reader(mint_test_token, org)
    _imported(control_plane_url, worker, org, {"notes"})
    body = {"org": org, "namespace": HOME, "query": QUERY, "top_k": 20, "coverage": "full"}

    fresh = _post(control_plane_url, reader, "knowledge.search", body).json()
    assert fresh["results"] and fresh["coverage"]["withheld"] == {}
    assert _states(fresh["coverage"]) == [("notes", "current")]
    assert fresh["coverage"]["complete"] is True

    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    await stamps_adopted()
    answer = _post(control_plane_url, reader, "knowledge.search", body).json()
    coverage = answer["coverage"]
    assert answer["results"] == []
    assert coverage["withheld"] == {"unverified_copy": 1}
    assert _states(coverage) == [("notes", "not_syncing")]
    assert coverage["complete"] is False and coverage["summary"].endswith(ABSENCE_SENTENCE)
    searched = _post(control_plane_url, reader, "search.query", body).json()
    assert searched["coverage"]["withheld"] == {"unverified_copy": 1}
    assert searched["knowledge"]["results"] == []
