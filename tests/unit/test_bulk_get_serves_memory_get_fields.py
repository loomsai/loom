"""memory.bulk_get answers a row the way memory.get does: its sensitivity, usage counters
and lock, and an audit row for each 'high' row it serves by key. memory.list serves the
usage counters too."""

from __future__ import annotations

from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import usage_counters
from server.core.ch_writes import batched_insert_settings
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import query
from server.memory.store.rows import MemoryRow, _hydrate
from server.observability import audit
from server.observability.budget_shape import current_budget_shape, note_budget_shape


def _row(key: str, **over: Any) -> MemoryRow:
    return _hydrate(
        {
            "memory_id": f"00000000-0000-0000-0000-00000000000{len(key)}",
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": '"v"',
            "confidence": 1.0,
            "version": 7,
            "created_at": "2026-09-19 00:00:00",
            "status": "active",
            "pinned": False,
            "updated_at": None,
            "expires_at": None,
            "run_id": "-",
            "source_trace": "",
            "tags": [],
            "entities": [],
            **over,
        }
    )


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"audits": [], "overlaid": 0}
    rows = [_row("plain"), _row("secret", sensitivity="high", entities=["vault"])]

    async def _rows(*_a: Any, **_k: Any) -> list[Any]:
        return rows

    async def _overlay(rs: list[Any], **_k: Any) -> list[Any]:
        seen["overlaid"] += 1
        return [r.model_copy(update={"recall_count": 4}) for r in rs]

    async def _none(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _version(*_a: Any, **_k: Any) -> int:
        return 1

    async def _count(*_a: Any, **_k: Any) -> int:
        return 2

    async def _emit_many(event: str, **kw: Any) -> None:
        seen["audits"].append((event, [s["memory_key"] for s in kw["subjects"]]))
        seen["actor"] = kw["actor"]

    monkeypatch.setattr(memory_repo, "get_many_by_keys", _rows)
    monkeypatch.setattr(memory_repo, "list_by_namespace", _rows)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", _overlay)
    monkeypatch.setattr(query, "_canonical_keys_for_rows", _none)
    monkeypatch.setattr(query, "shown_successors", _none)
    monkeypatch.setattr(audit, "emit_many", _emit_many)
    monkeypatch.setattr(memory_repo, "namespace_version", _version)
    monkeypatch.setattr(memory_repo, "count_by_namespace", _count)
    return seen


@pytest.mark.asyncio
async def test_bulk_get_serves_sensitivity_and_usage_and_audits_high_rows(served) -> None:
    out = await query.handle_memory_bulk_get(
        MemoryBulkGetInput(org="o", namespace="n", agent="a", memory_keys=["plain", "secret"])
    )
    assert out.results["secret"].sensitivity == "high"
    assert out.results["plain"].sensitivity == ""
    assert out.results["plain"].recall_count == 4
    assert served["audits"] == [("memory.sensitive_read", ["secret"])]  # one insert per call
    assert served["actor"] == "a"  # the token's principal; with no token, the request's agent


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "shape"), [("secret", "audited"), ("plain", "")])
async def test_bulk_get_is_held_to_the_audited_budget_only_when_it_audits(
    served, key: str, shape: str
) -> None:
    note_budget_shape("")
    await query.handle_memory_bulk_get(
        MemoryBulkGetInput(org="o", namespace="n", agent="a", memory_keys=[key])
    )
    assert current_budget_shape() == shape


@pytest.mark.asyncio
async def test_bulk_get_reads_usage_only_when_the_projection_serves_it(served) -> None:
    await query.handle_memory_bulk_get(
        MemoryBulkGetInput(
            org="o", namespace="n", agent="a", memory_keys=["plain"], fields=["sensitivity"]
        )
    )
    assert served["overlaid"] == 0


@pytest.mark.asyncio
async def test_list_serves_the_usage_counters(served) -> None:
    out = await query._handle_memory_list(
        MemoryListInput(org="o", namespace="n", agent="a", fields=["recall_count"])
    )
    assert [e.recall_count for e in out.entries] == [4, 4]


@pytest.mark.asyncio
async def test_list_reads_usage_only_when_the_projection_serves_it(served) -> None:
    out = await query._handle_memory_list(
        MemoryListInput(org="o", namespace="n", agent="a", fields=["sensitivity"])
    )
    assert served["overlaid"] == 0
    assert [e.sensitivity for e in out.entries] == ["", "high"]


@pytest.mark.asyncio
async def test_emit_many_writes_rows_that_verify_like_emit_rows(monkeypatch) -> None:
    inserts: list[list[dict[str, Any]]] = []
    settings_seen: list[dict[str, Any]] = []

    class _CH:
        async def insert(
            self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any]
        ) -> None:
            inserts.append(rows)
            settings_seen.append(settings)

    monkeypatch.setattr(audit, "get_client", lambda: _CH())
    subjects = [{"memory_key": "a", "memory_id": "1"}, {"memory_key": "b", "memory_id": "2"}]
    await audit.emit_many(
        "memory.sensitive_read", org="o", namespace="n", actor="x", subjects=subjects
    )
    await audit.emit(
        "memory.sensitive_read", org="o", namespace="n", actor="x", subject=subjects[0]
    )
    many, one = inserts
    assert len(many) == 2 and all(audit.row_matches_hash(r) for r in many + one)
    # Written on every request, so both share parts with concurrent writers.
    assert settings_seen == [batched_insert_settings(), batched_insert_settings()]


@pytest.mark.asyncio
async def test_list_withholds_a_high_rows_value(served) -> None:
    # Readable by key only: the entry says the value was cut, and a reader asks memory.get.
    out = await query._handle_memory_list(MemoryListInput(org="o", namespace="n", agent="a"))
    secret = next(e for e in out.entries if e.memory_key == "secret")
    assert secret.value is None and secret.value_truncated is True
    assert secret.entities == [] and secret.content_sha256 == ""
    plain = next(e for e in out.entries if e.memory_key == "plain")
    assert plain.value == "v"


@pytest.mark.asyncio
async def test_bulk_get_audits_the_reader_named_by_the_token(served) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.domain.trust import actor_for

    set_current_auth(
        AuthInfo(subject="ci-mirror", org="o", namespaces=("n",), roles=(), is_service_account=True)
    )
    try:
        await query.handle_memory_bulk_get(
            MemoryBulkGetInput(org="o", namespace="n", agent="*", memory_keys=["secret"])
        )
    finally:
        set_current_auth(None)
    assert served["actor"] == actor_for("ci-mirror", is_service_account=True)


@pytest.mark.asyncio
async def test_the_score_list_withholds_a_high_rows_value(monkeypatch) -> None:
    def row(key: str, sensitivity: str) -> dict[str, Any]:
        return {
            "memory_id": "00000000-0000-0000-0000-000000000001",
            "memory_key": key,
            "memory_type": "semantic",
            "confidence": 1.0,
            "version": 1,
            "created_at": "2026-09-19 00:00:00",
            "value": '"plain words"' if sensitivity == "" else '"the door code"',
            "value_truncated": 0,
            "sensitivity": sensitivity,
            "tags": [],
            "entities": ["vault"] if sensitivity == "high" else [],
        }

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if sql == usage_counters.TOTALS_BY_ID:
                return []  # the served rows' usage, read by id
            return [row("plain", ""), row("secret", "high")]

        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return {"n": 2}

    monkeypatch.setattr(query, "get_client", lambda: _CH())
    out = await query._handle_memory_list(
        MemoryListInput(org="o", namespace="n", agent="a", sort_by="score")
    )
    by_key = {e.memory_key: e for e in out.entries}
    assert by_key["secret"].value is None and by_key["secret"].value_truncated is True
    assert by_key["secret"].entities == []
    assert by_key["plain"].value == "plain words" and by_key["plain"].value_truncated is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served", "high_ids", "audited"),
    [
        # a sweep labelled v2 of m1: v1 holds the same value unlabelled
        ([("m1", 2, "high"), ("m1", 1, "")], set(), [2, 1]),
        # this page holds only plain versions of m1, a later one is labelled
        ([("m1", 2, ""), ("m1", 1, "")], {"m1"}, [2, 1]),
        # a wildcard history: m2 (another writer's row of the key) never was high
        ([("m1", 3, ""), ("m2", 2, ""), ("m1", 1, "")], {"m1"}, [3, 1]),
        ([("m1", 2, ""), ("m1", 1, "")], set(), []),
        # a redacted version served no value
        ([("m1", 2, "high"), ("m1", 1, "", "2026-09-20 00:00:00")], set(), [2]),
    ],
)
async def test_history_audits_every_served_version_of_a_row_with_a_high_version(
    monkeypatch, served: list[tuple[Any, ...]], high_ids: set[str], audited: list[int]
) -> None:
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app import curation
    from server.memory.app.past_time import HistoryGuard
    from server.memory.store.history import HistoryVersion

    def version(
        mid: str, n: int, sensitivity: str, redacted_at: str | None = None
    ) -> HistoryVersion:
        return HistoryVersion.from_row(
            {
                "memory_id": mid,
                "version": n,
                "value": '"v"',
                "confidence": 1.0,
                "created_at": "2026-09-19 00:00:00",
                "source_trace": "",
                "redaction_reason": "",
                "tags": [],
                "sensitivity": sensitivity,
                "redacted_at": redacted_at,
            }
        )

    async def _history(*_a: Any, **_k: Any) -> list[HistoryVersion]:
        return [version(*v) for v in served]

    async def _high_ids(_org: str, _ns: str, _key: str, ids: Any) -> set[str]:
        return high_ids & set(ids)

    audits: list[list[int]] = []

    async def _emit_many(event: str, **kw: Any) -> None:
        audits.append([s["version"] for s in kw["subjects"]])

    async def _guard(_org: str, _ns: str, key: str, *_a: Any) -> HistoryGuard:
        # Nothing of the key is withheld: the audit is what this test reads.
        return HistoryGuard(key, frozenset(), {}, frozenset())

    monkeypatch.setattr(memory_repo, "list_history", _history)
    monkeypatch.setattr(memory_repo, "high_memory_ids", _high_ids)
    monkeypatch.setattr(curation, "history_guard", _guard)
    monkeypatch.setattr(audit, "emit_many", _emit_many)
    note_budget_shape("")
    out = await curation.handle_memory_history(
        MemoryHistoryInput(org="o", namespace="n", agent="*", memory_key="k")
    )
    assert len(out.rows) == len(served) and audits == [audited]
    # only a history that writes audit rows is held to the budget with their wait
    assert current_budget_shape() == ("audited" if audited else "")
