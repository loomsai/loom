"""An undecided write disputes nothing, and a decision disputes no idea.

A row that reads undecided (`memory_stage`) is left out of what a write disputes: a
decided write's conflict verdict and its conflict resolver mark skip every undecided peer,
whoever wrote it, while merge, duplicate, a substitution's refinement and the pinned
fence read it as before. An undecided row owes no judgement for a key another session
holds, and retires no batch sibling. The peer statements compute the stage with the SQL
twin, and a Postgres admission reads it from the committed row."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.app import conflicts as cf
from server.memory.domain import memory_stage
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.store import conflict_candidates
from server.memory.store.conflict_resolver import OWED_MARK
from server.settings import settings
from tests.unit import clickhouse_local

CODING = "source:claude-code"
# An assistant-only rule of a coding session's capture reads undecided; one the user
# said reads decided.
IDEA_TAGS = [CODING, "source_role:assistant"]
RULE_TAGS = [CODING, "source_role:user"]


def _row(mid: str, value: str, dist: float, *, undecided: bool = False, **kw: Any) -> dict:
    """A peer row as the peer statement returns it."""
    return {
        "memory_id": mid,
        "memory_key": f"key_{mid}",
        "value": value,
        "pinned": 0,
        "agent": "ag",
        "user_id": "u",
        "session_id": "s",
        "run_id": "-",
        "valid_at": None,
        "undecided": int(undecided),
        "dist": dist,
        "scope_tags": [],
        **kw,
    }


class _RowsCH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return [] if "loom.conflict_allowlist" in sql else self.rows

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        return None


@pytest.fixture
def peers(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The peer rows the check reads; threshold 0.85, duplicate 0.97, resolver floor 0.60."""
    rows: list[dict[str, Any]] = []
    ch = _RowsCH(rows)
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)
    monkeypatch.setattr(settings, "memory_conflict_resolver_min_similarity", 0.60)

    async def threshold(*a: Any, **k: Any) -> float:
        return 0.85

    async def duplicate(*a: Any, **k: Any) -> float:
        return 0.97

    async def allow(*a: Any, **k: Any) -> dict[str, tuple[str, str]]:
        return {}

    async def policy(*a: Any, **k: Any) -> str:
        return "auto_reinforce"

    monkeypatch.setattr(cf, "_resolve_threshold", threshold)
    monkeypatch.setattr(cf, "_resolve_duplicate_threshold", duplicate)
    monkeypatch.setattr(cf, "_allowlisted_keys", allow)
    monkeypatch.setattr(cf, "namespace_conflict_policy", policy)
    return rows


async def _check(value: str, memory_type: str = "semantic", **kw: Any) -> ConflictResult:
    return await cf.check_on_commit(
        write_scope=EVERYWHERE_KEY,
        org="o",
        namespace="n",
        agent="ag",
        memory_type=memory_type,
        memory_key="new_key",
        new_value=value,
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
        **kw,
    )


def _verdict(result: ConflictResult) -> tuple[str, list[str], bool]:
    return result.verdict, [p.memory_id for p in result.peers], result.review


async def test_decided_write_skips_undecided_peers(peers: list[dict[str, Any]]) -> None:
    # The verifier missed an adoption: the decided fact lands beside its writer's own idea.
    peers[:] = [_row("idea", "Move CI caching to a Redis sidecar", 0.08, undecided=True)]
    assert _verdict(await _check("CI caching stays on the Actions cache")) == ("clear", [], False)


async def test_review_skips_undecided_peers(peers: list[dict[str, Any]]) -> None:
    # The only peer in the resolver band (0.60 up to the threshold) is an idea: no owed mark,
    # at the keyed return, the clear return and the step-3b return.
    peers[:] = [_row("idea", "Move CI caching to a Redis sidecar", 0.30, undecided=True)]
    assert _verdict(await _check("Use the Actions cache", "decision")) == ("clear", [], False)
    assert _verdict(await _check("Use the Actions cache")) == ("clear", [], False)
    peers.append(_row("near", "Cache CI in a Redis sidecar soon", 0.08, undecided=True))
    assert _verdict(await _check("Use the Actions cache")) == ("clear", [], False)
    # A decided peer in the band still owes a judgement beside an idea above the threshold.
    peers.append(_row("rule", "CI caches build outputs", 0.30))
    assert _verdict(await _check("Use the Actions cache")) == ("clear", [], True)


async def test_other_writers_idea_does_not_dispute(peers: list[dict[str, Any]]) -> None:
    # A teammate's idea is no rule either, and the check reads no actor to tell them apart.
    teammate = {"agent": "other", "user_id": "teammate", "session_id": "s9"}
    peers[:] = [
        _row("idea", "Move CI caching to a Redis sidecar", 0.08, undecided=True, **teammate)
    ]
    assert _verdict(await _check("CI caching stays on the Actions cache")) == ("clear", [], False)
    assert _verdict(await _check("Keep the Actions cache", "decision")) == ("clear", [], False)


async def test_no_undecided_peer_is_todays_result(peers: list[dict[str, Any]]) -> None:
    peers[:] = [_row("rule", "Move CI caching to a Redis sidecar", 0.08)]
    assert _verdict(await _check("CI caching stays on the Actions cache")) == (
        "conflict",
        ["rule"],
        True,
    )
    assert _verdict(await _check("Keep the Actions cache", "decision")) == (
        "conflict",
        ["rule"],
        True,
    )
    peers[:] = [_row("rule", "Move CI caching to a Redis sidecar", 0.30)]
    assert _verdict(await _check("CI caching stays on the Actions cache")) == ("clear", [], True)


async def test_merge_and_duplicate_against_an_undecided_peer_stand(
    peers: list[dict[str, Any]],
) -> None:
    peers[:] = [_row("idea", "Move CI caching to a Redis sidecar", 0.02, undecided=True)]
    merged = await _check("Move CI caching to a Redis sidecar.")
    assert (merged.verdict, merged.existing_memory_id) == ("merge", "idea")
    duplicate = await _check("Move the CI caching to a Redis sidecar")
    assert (duplicate.verdict, duplicate.duplicate_of_id) == ("duplicate", "idea")


async def test_a_later_dated_idea_is_no_substitution_conflict(
    peers: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under newest_wins a templated peer dated after the write keeps the pair a conflict;
    # an idea is no rule to keep, so the write lands clear and neither row is flagged.
    async def newest(*a: Any, **k: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(cf, "namespace_conflict_policy", newest)
    later, earlier = datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)
    stated = "The team runs its CI caching on the {} cache"
    peers[:] = [_row("idea", stated.format("Redis"), 0.03, undecided=True, valid_at=later)]
    assert _verdict(await _check(stated.format("Actions"), new_valid_at=earlier)) == (
        "clear",
        [],
        False,
    )
    peers[:] = [_row("rule", stated.format("Redis"), 0.03, valid_at=later)]
    assert _verdict(await _check(stated.format("Actions"), new_valid_at=earlier))[:2] == (
        "conflict",
        ["rule"],
    )


def test_peer_of_reads_undecided() -> None:
    assert cf._peer_of(_row("idea", "v", 0.1, undecided=True)).undecided is True
    assert cf._peer_of(_row("rule", "v", 0.1)).undecided is False
    # The pinned arm selects no stage column: a pinned row is never undecided.
    pinned = {k: v for k, v in _row("pin", "v", 0.1, pinned=1).items() if k != "undecided"}
    assert cf._peer_of(pinned).undecided is False


def test_a_peer_row_reads_the_committed_rows_stage() -> None:
    committed = {
        "memory_id": "m1",
        "memory_key": "ci_cache",
        "value": '"Move CI caching to a Redis sidecar"',
        "agent": "ag",
        "user_id": "u",
        "session_id": "s",
        "memory_type": "preference",
        "tags": IDEA_TAGS,
        "pinned": False,
        "verified_by": "",
        "verified_sha256": "",
        "content_sha256": "a" * 64,
    }
    assert cf.peer_row(committed)["undecided"] is True
    assert cf.peer_row({**committed, "pinned": True})["undecided"] is False
    assert cf.peer_row({**committed, "tags": RULE_TAGS})["undecided"] is False


async def test_same_key_mark_skips_a_row_that_disputes_nothing(monkeypatch) -> None:
    # Another session holds the key: a decided row owes a judgement, an undecided one or a
    # distilled event not.
    from server.memory.app import key_supersession

    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)

    async def held(*, memory_rows: list[dict[str, Any]], **_: Any) -> set[str]:
        return {str(r["memory_key"]) for r in memory_rows}

    monkeypatch.setattr(key_supersession, "keys_held_elsewhere", held)
    monkeypatch.setattr(cf, "get_client", lambda: None)
    clear = ConflictResult(verdict="clear", peers=[])
    row = {"memory_key": "ci_cache", "memory_type": "preference", "pinned": 0}

    async def mark(tags: list[str], trace: str = "") -> Any:
        memory_row = {**row, "tags": tags, "source_trace": trace}
        return await cf.same_key_mark(
            clear, org="o", namespace="n", memory_row=memory_row, policy="auto_reinforce"
        )

    assert await mark(RULE_TAGS) == OWED_MARK
    assert await mark(IDEA_TAGS) is None
    assert await mark(RULE_TAGS, "observe.extract:event:a>b") is None  # a distilled event


async def test_rows_that_dispute_nothing_are_owed_nothing_inside_a_bulk(monkeypatch) -> None:
    # A later close sibling owes a judgement, unless either row of the pair is undecided
    # or a distilled event; and neither owes one for a key another session holds.
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import bulk_set
    from server.memory.app.bulk_rows import _BulkWriteState

    class CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [{"memory_key": k} for k in params["keys"]]

    async def policy(*a: Any, **k: Any) -> str:
        return "auto_reinforce"

    monkeypatch.setattr(cf, "namespace_conflict_policy", policy)
    monkeypatch.setattr(cf, "_writer_scope", lambda user_id: WHOLE_NAMESPACE)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)
    ident = {"agent": "a", "user_id": "u", "session_id": "s1", "memory_type": "preference"}
    tags = {"rule": RULE_TAGS, "idea": IDEA_TAGS, "rule_again": RULE_TAGS, "event": RULE_TAGS}
    trace = {"event": "observe.extract:event:a>b"}
    state = _BulkWriteState()
    state.memory_rows = [
        {**ident, "memory_key": k, "tags": t, "version": 1, "source_trace": trace.get(k, "")}
        for k, t in tags.items()
    ]
    vectors = {"rule": [1.0, 0.0], "idea": [0.8, 0.6], "rule_again": [0.0, 1.0]}
    vectors["event"] = [0.8, 0.6]
    state.embedding_rows = [
        {**ident, "memory_key": k, "version": 1, "embedding": v, "conflict_checked_at": None}
        for k, v in vectors.items()
    ]
    await bulk_set._bulk_mark_same_key(CH(), NS(org="o", namespace="ns"), state)
    marks = {r["memory_key"]: r["conflict_checked_at"] for r in state.embedding_rows}
    # The idea and the distilled event are close to the rule before them and held
    # elsewhere: still owed nothing.
    assert marks == {"rule": OWED_MARK, "idea": None, "rule_again": OWED_MARK, "event": None}


async def test_a_row_that_disputes_nothing_retires_no_batch_sibling(monkeypatch) -> None:
    # Under newest_wins the later of two templated statements in one batch retires the
    # earlier, unless the later one is undecided or a distilled event.
    from server.memory.app import bulk_set
    from server.memory.app.bulk_rows import _BulkWriteState

    async def policy(*a: Any, **k: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(cf, "namespace_conflict_policy", policy)

    def batch(later_tags: list[str], later_trace: str = "") -> _BulkWriteState:
        state = _BulkWriteState()
        common = {"agent": "a", "user_id": "u", "session_id": "s1", "memory_type": "preference"}
        common |= {"status": "active", "version": 1, "source_class": "asserted"}
        state.memory_rows = [
            {**common, "memory_id": "old", "memory_key": "capital_old", "tags": RULE_TAGS}
            | {"value": "The capital of Soviet Union is Moscow."},
            {**common, "memory_id": "new", "memory_key": "capital_new", "tags": later_tags}
            | {"value": "The capital of Soviet Union is Russellville."}
            | {"source_trace": later_trace},
        ]
        return state

    write = NS(org="o", namespace="ns", agent="a")
    assert await bulk_set._bulk_intra_batch_pairs(None, write, batch(RULE_TAGS)) == [("old", "new")]
    for state in (batch(IDEA_TAGS), batch(RULE_TAGS, "observe.extract:event:a>b")):
        assert await bulk_set._bulk_intra_batch_pairs(None, write, state) == []
        assert [r["status"] for r in state.memory_rows] == ["active", "active"]


def test_a_row_that_disputes_nothing_retires_no_value_update_neighbour() -> None:
    from server.memory.app import bulk_set

    common = {"version": 1, "status": "active", "memory_type": "preference"}
    rows = [
        {**common, "memory_key": "rule", "tags": RULE_TAGS},
        {**common, "memory_key": "idea", "tags": IDEA_TAGS},
        {**common, "memory_key": "event", "tags": RULE_TAGS}
        | {"source_trace": "observe.extract:event:a>b"},
    ]
    assert [r["memory_key"] for r in bulk_set._value_update_rows(rows)] == ["rule"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_peer_statement_computes_the_stage() -> None:
    insert = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, tags, pinned, memory_id) VALUES"
        f" ('o', 'n', 'a', 'u', 's', 'idea', 'preference', 'v', {IDEA_TAGS}, 0,"
        " '11111111-1111-1111-1111-111111111111'),"
        f" ('o', 'n', 'a', 'u', 's', 'rule', 'preference', 'v', {RULE_TAGS}, 0,"
        " '22222222-2222-2222-2222-222222222222')"
    )
    rows = clickhouse_local.run(
        [clickhouse_local.ddl("memory"), insert],
        conflict_candidates._PEER_ROWS_SQL,
        {
            "org": "o",
            "ns": "n",
            "mt": "preference",
            "ids": [("a", "u", "s", "idea"), ("a", "u", "s", "rule")],
        },
    )
    assert {r["memory_key"]: bool(r["undecided"]) for r in rows} == {"idea": True, "rule": False}
    assert memory_stage.UNDECIDED_SQL in conflict_candidates._PEER_ROWS_SQL
