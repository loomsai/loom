"""memory.apply — the scope grammar, with the repo stubbed.

Validation: exactly one target, limit required for filter/search, the
action block must be present, agent='*' refused. Execution: dry run lists
would_apply rows and writes nothing; a locked row is a refused row; label
and demote write version rows and mirror; filter SQL pins the identity and
detects truncation.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_apply import MemoryApplyInput
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.apply_ops import handle_memory_apply
from server.memory.domain.resolved_head import (
    NO_LIVE_HEAD_DETAIL,
    ROW_CHANGED_DETAIL,
    ROW_CHANGED_SINCE_PREVIEW_DETAIL,
)
from server.memory.store import MemoryRow, key_write_lock
from server.settings import settings

_NOW = datetime(2026, 9, 12, 12, 0, 0)
_ID = {"org": "test", "namespace": "personal", "agent": "cursor"}


def _row(key: str, **overrides: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": f"33333333-3333-3333-3333-{abs(hash(key)) % 10**12:012d}",
        "org": "test",
        "namespace": "personal",
        "agent": "cursor",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"v:{key}",
        "confidence": 0.8,
        "version": 100,
        "pinned": False,
        "created_at": _NOW - timedelta(days=3),
        "expires_at": None,
        "tags": ["q3", "infra"],
    }
    base.update(overrides)
    return MemoryRow(**base)


def _rows(*keys: str, version: int | str = 100) -> dict[str, Any]:
    """A `target.rows` naming `keys` at `version` (100: the version `_row` stubs)."""
    return {"rows": [{"memory_key": key, "version": version} for key in keys]}


# ---------------------------------------------------------------- validation


def test_target_must_name_exactly_one() -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        MemoryApplyInput(**_ID, target={}, action="delete", reason="r")
    with pytest.raises(ValidationError, match="exactly one"):
        MemoryApplyInput(
            **_ID,
            target={"keys": ["a"], "filter": {"tags_any": ["x"]}},
            action="delete",
            reason="r",
            limit=5,
        )
    with pytest.raises(ValidationError, match="at least one predicate"):
        MemoryApplyInput(**_ID, target={"filter": {}}, action="delete", reason="r", limit=5)


def test_filter_and_search_need_a_limit_and_keys_do_not() -> None:
    with pytest.raises(ValidationError, match="needs `limit`"):
        MemoryApplyInput(
            **_ID, target={"filter": {"tags_any": ["q3"]}}, action="delete", reason="r"
        )
    with pytest.raises(ValidationError, match="needs `limit`"):
        MemoryApplyInput(
            **_ID, target={"search": {"query": "migration"}}, action="delete", reason="r"
        )
    inp = MemoryApplyInput(**_ID, target={"keys": ["a", "b"]}, action="delete", reason="r")
    assert inp.dry_run is True and inp.target.kind == "keys"


def test_action_block_reason_and_wildcard_agent() -> None:
    with pytest.raises(ValidationError, match="needs its `lock` block"):
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="lock", reason="r")
    with pytest.raises(ValidationError, match="exactly one of ttl_seconds"):
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="expire", reason="r", expire={})
    with pytest.raises(ValidationError, match="exactly one of confidence_delta"):
        MemoryApplyInput(
            **_ID,
            target={"keys": ["a"]},
            action="demote",
            reason="r",
            demote={"confidence_delta": -0.1, "confidence_factor": 0.5},
        )
    with pytest.raises(ValidationError):
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="delete", reason="")
    with pytest.raises(ValidationError, match="memory.clear"):
        MemoryApplyInput(
            org="test",
            namespace="personal",
            agent="*",
            target={"keys": ["a"]},
            action="delete",
            reason="r",
        )


@pytest.mark.parametrize(
    ("body", "loc"),
    [
        (
            {
                "target": {"filter": {"key_prefix": "notes/", "protected": False}},
                "action": "expire",
                "expire": {"ttl_seconds": 60},
                "limit": 10,
            },
            ("target", "filter", "protected"),
        ),
        (
            {"target": {"filter": {"protected": False}}, "action": "delete", "limit": 10},
            ("target", "filter", "protected"),
        ),
        (
            {
                "target": {"filter": {"key_prefix": "notes/", "tag_any": ["stale"]}},
                "action": "delete",
                "limit": 10,
            },
            ("target", "filter", "tag_any"),
        ),
        (
            {
                "target": {"search": {"query": "notes", "min_similarity": 0.9}},
                "action": "delete",
                "limit": 10,
            },
            ("target", "search", "min_similarity"),
        ),
        ({"target": {"keys": ["a"], "extra": True}, "action": "delete"}, ("target", "extra")),
        (
            {
                "target": {"keys": ["a"]},
                "action": "expire",
                "expire": {"ttl_seconds": 60, "extra": True},
            },
            ("expire", "extra"),
        ),
        (
            {
                "target": {"keys": ["a"]},
                "action": "lock",
                "lock": {"mode": "read_only", "extra": True},
            },
            ("lock", "extra"),
        ),
        (
            {
                "target": {"keys": ["a"]},
                "action": "label",
                "label": {"tags": ["keep"], "op": "remove"},
            },
            ("label", "op"),
        ),
        (
            {
                "target": {"keys": ["a"]},
                "action": "demote",
                "demote": {"confidence_factor": 0.5, "extra": True},
            },
            ("demote", "extra"),
        ),
        (
            {
                "target": {"rows": [{"memory_key": "a", "version": "100", "memory_id": "x"}]},
                "action": "delete",
            },
            ("target", "rows", 0, "memory_id"),
        ),
    ],
)
def test_nested_objects_refuse_unknown_keys(body: dict[str, Any], loc: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError) as ei:
        MemoryApplyInput(**_ID, reason="r", **body)
    assert any(e["type"] == "extra_forbidden" and e["loc"] == loc for e in ei.value.errors())


_NARROWING = ("pinned", "verified", "has_files")


@pytest.mark.parametrize(
    "predicates",
    [
        *({name: value} for name in _NARROWING for value in (True, False)),
        dict.fromkeys(_NARROWING, False),
    ],
    ids=str,
)
def test_a_protected_predicate_alone_is_not_a_filter(predicates: dict[str, Any]) -> None:
    """`pinned`, `verified` and `has_files` only narrow: a filter of them alone would
    select every row of the identity that carries, or lacks, a mark."""
    with pytest.raises(ValidationError, match="at least one predicate that selects"):
        MemoryApplyInput(**_ID, target={"filter": predicates}, action="delete", reason="r", limit=5)
    # Beside a selecting predicate each is accepted, and left out it is not tested.
    given = MemoryApplyInput(
        **_ID,
        target={"filter": {"tags_any": ["q3"], **predicates}},
        action="delete",
        reason="r",
        limit=5,
    ).target.filter
    assert given is not None
    assert {name: getattr(given, name) for name in _NARROWING} == {
        name: predicates.get(name) for name in _NARROWING
    }


def test_an_unknown_predicate_is_refused() -> None:
    """A filter key this build does not know is refused, never ignored: a build without
    the narrowing predicates must not write to the rows `pinned: false` leaves out."""
    with pytest.raises(ValidationError) as ei:
        MemoryApplyInput(
            **_ID,
            target={"filter": {"tags_any": ["q3"], "protected": False}},
            action="delete",
            reason="r",
            limit=5,
        )
    assert [(e["type"], e["loc"]) for e in ei.value.errors()] == [
        ("extra_forbidden", ("target", "filter", "protected"))
    ]


@pytest.mark.parametrize("dry_run", [True, False])
def test_unknown_nested_key_is_refused_over_http_and_mcp_before_handler(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    import asyncio
    import dataclasses

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.transport.mcp_call as mcp_call
    from server.memory.api.models_apply import MemoryApplyOutput
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)

    http_calls: list[Any] = []
    mcp_calls: list[Any] = []

    async def _stub_out(calls: list[Any], inp: Any) -> MemoryApplyOutput:
        calls.append(inp)
        return MemoryApplyOutput(action=inp.action, dry_run=inp.dry_run, target=inp.target.kind)

    op = dataclasses.replace(
        OPERATIONS_BY_NAME["memory.apply"],
        handler=lambda inp: _stub_out(http_calls, inp),
    )
    app = FastAPI()
    app.add_api_route("/v1/memory.apply", http_mod._make_endpoint(op), methods=["POST"])
    client = TestClient(app)

    tool = "loom_memory_apply"
    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME,
        tool,
        dataclasses.replace(
            mcp_call.TOOLS_BY_NAME[tool],
            handler=lambda inp: _stub_out(mcp_calls, inp),
        ),
    )

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return dict(_ID)

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)

    body = {
        **_ID,
        "action": "expire",
        "reason": "expire stale notes",
        "limit": 100,
        "dry_run": dry_run,
        "expire": {"ttl_seconds": 86400},
        "target": {"filter": {"key_prefix": "notes/", "protected": False}},
    }

    resp = client.post("/v1/memory.apply", json=body)
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and http_calls == []
    assert any(
        e["type"] == "extra_forbidden" and e["loc"] == ["target", "filter", "protected"]
        for e in detail["errors"]
    )

    result = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": dict(body)}, auth=None)
    )["result"]
    assert result["isError"] is True and mcp_calls == []
    assert result["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert "target.filter.protected" in result["content"][0]["text"]
    assert "example" not in result["structuredContent"]
    assert any(
        e["type"] == "extra_forbidden" and e["loc"] == ["target", "filter", "protected"]
        for e in result["structuredContent"]["errors"]
    )

    top_unknown = {
        **_ID,
        "action": "expire",
        "reason": "expire stale notes",
        "dry_run": dry_run,
        "expire": {"ttl_seconds": 86400},
        "target": {"keys": ["notes/a"]} if dry_run else _rows("notes/a"),
        "pinned": False,
    }
    served = client.post("/v1/memory.apply", json=top_unknown)
    assert served.status_code == 200 and served.json()["ignored_args"] == ["pinned"]
    assert len(http_calls) == 1

    top_typo = {k: v for k, v in top_unknown.items() if k != "pinned"} | {"dryrun": True}
    refused = client.post("/v1/memory.apply", json=top_typo)
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "UNKNOWN_ARGUMENT"
    assert len(http_calls) == 1


# ---------------------------------------------------------------- execution


class _CH:
    def __init__(self, filter_rows: list[dict[str, Any]] | None = None) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.executes: list[tuple[str, dict[str, Any]]] = []
        self.query_alls: list[tuple[str, dict[str, Any]]] = []
        self.filter_rows = filter_rows or []
        self.heads = {}
        # each bulk read of a `rows` target: the identity and the keys it named
        self.bulk_reads: list[tuple[Any, list[str], dict[str, Any]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        self.executes.append((sql, params or {}))

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.query_alls.append((sql, params or {}))
        if "FROM loom.memory_refusals" in sql:
            return []
        if "FROM loom.memory FINAL" in sql and "keys" in (params or {}):
            return [self.heads[key] for key in params["keys"] if key in self.heads]
        return self.filter_rows

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return None


def _stub(monkeypatch: pytest.MonkeyPatch, rows_by_key: dict[str, MemoryRow], ch: _CH) -> None:
    from server.memory.store.rows import build_memory_version_row, identity_key

    ch.heads = {identity_key(row): build_memory_version_row(row) for row in rows_by_key.values()}
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.stack.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.restore.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.write.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.update.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.lock.get_client", lambda: ch)

    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return rows_by_key.get(key)

    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)

    async def _get_many_by_keys(identity: Any, keys: list[str], **kw: Any) -> list[MemoryRow]:
        ch.bulk_reads.append((identity, list(keys), kw))
        return [rows_by_key[key] for key in keys if key in rows_by_key]

    monkeypatch.setattr("server.memory.store.get_many_by_keys", _get_many_by_keys)

    @asynccontextmanager
    async def _no_lease(*_key: str) -> AsyncIterator[None]:
        yield

    # The versioned delete holds the key's write lock, a lease no test here contends.
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", _no_lease)


@pytest.mark.asyncio
async def test_dry_run_lists_rows_and_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    _stub(
        monkeypatch, {"a": _row("a"), "b": _row("b", lock_mode="read_only", lock_reason="hold")}, ch
    )
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"keys": ["a", "b", "missing", "a"]}, action="delete", reason="stale"
        )
    )
    assert out.matched == 2 and out.would_apply == 1 and out.refused == 1 and out.applied == 0
    by = {r.memory_key: r for r in out.rows}
    assert by["a"].status == "would_apply"
    assert by["b"].status == "refused" and "locked read_only" in by["b"].detail
    assert ch.inserts == []


_SHA, _EARLIER = "a" * 64, "b" * 64


@pytest.mark.parametrize(
    ("columns", "verified"),
    [
        ({"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": _SHA}, True),
        ({"verified_by": "process:ci", "verified_sha256": _SHA, "content_sha256": _SHA}, True),
        # attested for an earlier content
        ({"verified_by": "human:bob", "verified_sha256": _EARLIER, "content_sha256": _SHA}, False),
        # an actor and no attested hash
        ({"verified_by": "human:bob", "verified_sha256": "", "content_sha256": _SHA}, False),
        # the stored hash is unset
        ({"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": ""}, False),
        ({"verified_by": "human:bob", "verified_sha256": "0", "content_sha256": "0"}, False),
        ({"content_sha256": _SHA}, False),
    ],
)
def test_verified_is_an_attestation_of_the_current_content(
    columns: dict[str, str], verified: bool
) -> None:
    from server.memory.app import apply

    assert apply._marks(_row("k", **columns)) == {
        "pinned": False,
        "verified": verified,
        "has_files": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_every_row_carries_its_marks_and_protected_totals_them(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Each row says whether it is pinned, verified or carries file rules, whatever its
    status, and `protected` counts each mark over the rows of the answer."""
    attested = {"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": _SHA}
    rows = {
        "plain": _row("plain"),
        "pinned": _row("pinned", pinned=True),
        "both": _row("both", pinned=True, **attested),
        "files": _row("files", files=["src/*.py"]),
        # refused by its lock, and marked all the same
        "locked": _row("locked", lock_mode="read_only", lock_reason="hold", **attested),
    }
    ch = _CH()
    _stub(monkeypatch, rows, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"keys": list(rows)} if dry_run else _rows(*rows),
            action="label",
            label={"tags": ["q3"]},  # every row has the tag already: a noop when enforced
            reason="r",
            dry_run=dry_run,
        )
    )
    marks = {r.memory_key: (r.pinned, r.verified, r.has_files) for r in out.rows}
    assert marks == {
        "plain": (False, False, False),
        "pinned": (True, False, False),
        "both": (True, True, False),
        "files": (False, False, True),
        "locked": (False, True, False),
    }
    assert {r.status for r in out.rows} == {"would_apply" if dry_run else "noop"}
    assert out.protected.model_dump() == {"pinned": 2, "verified": 2, "has_files": 1}
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_refused_row_carries_its_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    _stub(
        monkeypatch,
        {"a": _row("a", pinned=True, lock_mode="read_only", lock_reason="hold")},
        ch,
    )
    out = await handle_memory_apply(
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="delete", reason="stale")
    )
    [row] = out.rows
    assert (row.status, row.pinned, row.verified, row.has_files) == ("refused", True, False, False)
    assert out.protected.model_dump() == {"pinned": 1, "verified": 0, "has_files": 0}


@pytest.mark.asyncio
async def test_enforcing_delete_goes_through_the_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(**_ID, target=_rows("a"), action="delete", reason="stale", dry_run=False)
    )
    assert out.applied == 1 and out.rows[0].status == "applied" and out.rows[0].version
    # The versioned delete of the resolved head (version 100): its check is recorded,
    # the value refused, the tombstone written over that version, the check closed.
    assert [table for table, _ in ch.inserts] == [
        "loom.delete_version_checks",
        "loom.memory_refusals",
        "loom.memory",
        "loom.delete_version_checks",
    ]
    (tombstone,) = _memory_rows(ch)
    assert tombstone["tombstoned_at"] is not None
    assert tombstone["source_trace"] == "memory.delete_version:100"
    assert tombstone["version"] == out.rows[0].version
    checks = [rows[0] for table, rows in ch.inserts if table == "loom.delete_version_checks"]
    assert [(c["checked"], c["tombstone"], c["done"]) for c in checks] == [
        (100, tombstone["version"], 0),
        (100, tombstone["version"], 1),
    ]


@pytest.mark.asyncio
async def test_a_delete_that_could_not_finish_is_failed_with_its_deferred_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A versioned delete whose tombstone could not be written answers its deferred 503:
    the row is `failed` with that code and message, and its check stays recorded."""

    class _TombstoneFails(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
            if table == "loom.memory":
                raise RuntimeError("Code: 62. SELECT value FROM loom.memory WHERE org = 'other'")
            await super().insert(table, rows, **kw)

    ch = _TombstoneFails()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    out = await handle_memory_apply(_enforce("delete"))
    (row,) = out.rows
    assert row.status == "failed" and row.detail.startswith("BACKEND_UNAVAILABLE: the delete did")
    assert "loom.memory" not in row.detail
    assert [rows[0]["done"] for t, rows in ch.inserts if t == "loom.delete_version_checks"] == [0]


def _under_postgres(monkeypatch: pytest.MonkeyPatch, heads: dict[str, MemoryRow]) -> Any:
    """Postgres mode with its commit faked: the admission's recheck of each key runs
    against `heads`, the key's head when the commit locks it, and no other row of a key
    is served. Returns the rows each commit wrote (`committed`) and the steps of the
    versioned delete that ran (`steps`): its key lease, delete checks, publication wait
    and history reads, each of which raises."""
    import server.memory.store as memory_repo
    from server.core import pg
    from server.memory.app import pg_admission
    from server.memory.store import pg_publish

    seen = SimpleNamespace(committed=[], steps=[])

    async def _commit(rows: Any, *, admission: Any, **_: Any) -> Any:
        for key in admission.head_keys:
            admission.recheck(key, heads.get(key[-1]))
        seen.committed.extend(rows)
        return SimpleNamespace()

    async def _publish(*_: Any, **__: Any) -> None:
        return None

    async def _served_key_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    def _step(name: str) -> Any:
        def run(*_: Any, **__: Any) -> Any:
            seen.steps.append(name)
            raise AssertionError(f"the versioned delete's {name}")

        return run

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _publish)
    monkeypatch.setattr(memory_repo, "served_key_rows", _served_key_rows)
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", _step("key lease"))
    monkeypatch.setattr(pg_admission, "wait_key_published", _step("publication wait"))
    monkeypatch.setattr(memory_repo, "record_delete_check", _step("delete check"))
    monkeypatch.setattr(memory_repo, "fetch_version_rows", _step("history read"))
    monkeypatch.setattr(memory_repo, "versions_above", _step("history read"))
    return seen


@pytest.mark.asyncio
async def test_under_postgres_deletes_take_no_key_lease_and_no_clickhouse_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres each row is deleted by the plain delete held to the resolved head,
    which its commit checks: no key lease, delete check, publication wait or history read
    per row, and ClickHouse takes no insert. As the versioned delete does, it retires only
    the removed value's own chunks."""
    from server.memory.app import set_chunks

    ch = _CH()
    rows = {key: _row(key) for key in ("a", "b", "c")}
    _stub(monkeypatch, rows, ch)
    pg_mode = _under_postgres(monkeypatch, rows)
    chunks_of: list[tuple[str, bool]] = []

    async def _tombstone_chunks(row: Any, *, only_its_own: bool = False, **_: Any) -> int:
        chunks_of.append((row.memory_key, only_its_own))
        return 0

    monkeypatch.setattr(set_chunks, "tombstone_row_chunks_fail_open", _tombstone_chunks)

    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target=_rows("a", "b", "c"), action="delete", reason="stale", dry_run=False
        )
    )
    assert [(r.memory_key, r.status, r.detail) for r in out.rows] == [
        (key, "applied", "") for key in ("a", "b", "c")
    ]
    tombstones = pg_mode.committed
    assert [(r["memory_key"], r["tombstoned_at"] is not None) for r in tombstones] == [
        (key, True) for key in ("a", "b", "c")
    ]
    assert [r.version for r in out.rows] == [r["version"] for r in tombstones]
    assert all(r["version"] > 100 for r in tombstones)
    assert chunks_of == [(key, True) for key in ("a", "b", "c")]
    assert pg_mode.steps == [] and ch.inserts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", ["before_the_read", "before_the_commit"])
async def test_under_postgres_a_delete_of_a_head_that_moved_is_refused(
    monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    """A write since `resolve` is not deleted: whether the delete's own read finds it (the
    409 of `expected_version`) or only its commit does (the head recheck), the row is
    refused with the one detail and nothing is committed."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    later = _row("a", version=200, value="edited since")
    pg_mode = _under_postgres(monkeypatch, {"a": later})
    _later_head(monkeypatch, ch, later, seen_by_the_handler=moved == "before_the_read")

    out = await handle_memory_apply(_enforce("delete"))
    assert [(r.status, r.detail) for r in out.rows] == [("refused", ROW_CHANGED_DETAIL)]
    assert pg_mode.committed == pg_mode.steps == [] and ch.inserts == []


@pytest.mark.asyncio
async def test_under_postgres_a_key_another_agent_holds_is_a_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolved row was deleted since and another agent of the same user holds the
    key: the delete reads the call's exact identity only, so it answers `noop` and leaves
    the other agent's row."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    other = _row("a", agent="other", version=300)
    pg_mode = _under_postgres(monkeypatch, {"a": other})

    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return other if identity.agent == "*" else None

    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)

    out = await handle_memory_apply(_enforce("delete"))
    assert [(r.status, r.detail) for r in out.rows] == [("noop", "")]
    assert pg_mode.committed == pg_mode.steps == [] and ch.inserts == []


# ------------------------------------------------- the head the call resolved

_ACTIONS: dict[str, dict[str, Any]] = {
    "delete": {},
    "expire": {"expire": {"ttl_seconds": 3600}},
    "lock": {"lock": {"mode": "no_delete"}},
    "label": {"label": {"tags": ["done"]}},
    "demote": {"demote": {"confidence_factor": 0.5}},
}
_EVERY_ACTION = pytest.mark.parametrize("action", list(_ACTIONS))


def _enforce(action: str, *, version: int = 100) -> MemoryApplyInput:
    """An enforcing call of `action` on the key `a`, named at the stubbed head's version."""
    return MemoryApplyInput(
        **_ID,
        target=_rows("a", version=version),
        action=action,
        reason="r",
        dry_run=False,
        **_ACTIONS[action],
    )


def _later_head(
    monkeypatch: pytest.MonkeyPatch, ch: _CH, later: MemoryRow, *, seen_by_the_handler: bool = True
) -> None:
    """`resolve` reads the row `_stub` holds in its bulk read; the key's head is `later`
    after that. The fenced read of an exact insert finds `later`; a handler's own head
    read finds it too (None for a tombstone), or with `seen_by_the_handler` False still
    the resolved row."""
    import server.memory.store as memory_repo
    from server.memory.store.rows import build_memory_version_row, identity_key

    resolved = memory_repo.get_by_key
    ch.heads = {identity_key(later): build_memory_version_row(later)}

    async def _get_by_key(identity: Any, key: str, **kw: Any) -> MemoryRow | None:
        if not seen_by_the_handler:
            return await resolved(identity, key, **kw)
        return None if later.tombstoned_at is not None else later

    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)


def _memory_rows(ch: _CH) -> list[dict[str, Any]]:
    """Every version row and tombstone a call wrote."""
    return [row for table, rows in ch.inserts if table == "loom.memory" for row in rows]


@pytest.mark.asyncio
@_EVERY_ACTION
async def test_each_action_writes_over_the_head_the_call_resolved(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Each action names the version `resolve` returned to the write that makes it: the
    versioned delete (on ClickHouse; under Postgres, the `test_under_postgres_*` cases), the
    touch and the lock by `expected_version`, a label and a demote by an exact insert over
    the resolved row."""
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryDeleteVersionOutput, MemoryTouchOutput
    from server.memory.api.models_lock import MemoryLockOutput

    row = _row("a", version=4242)
    ch = _CH()
    _stub(monkeypatch, {"a": row}, ch)
    seen: dict[str, Any] = {}

    async def _delete_version(inp: Any) -> MemoryDeleteVersionOutput:
        seen["delete"] = (inp.memory_key, inp.version)
        return MemoryDeleteVersionOutput(tombstoned=True, version=4243)

    async def _plain_delete(_: Any) -> None:
        raise AssertionError("on ClickHouse memory.apply deletes through the versioned delete")

    async def _touch(inp: Any, **kw: Any) -> MemoryTouchOutput:
        seen["expire"] = (inp.memory_key, kw.get("expected_version"))
        return MemoryTouchOutput(touched=True, version=4243)

    async def _lock(inp: Any, **kw: Any) -> MemoryLockOutput:
        seen["lock"] = (inp.memory_key, kw.get("expected_version"))
        return MemoryLockOutput(locked=True, version=4243)

    insert = memory_repo.insert_versions_over_heads

    async def _insert(rows: Any, read: Any, **kw: Any) -> int:
        seen[action] = (rows[0]["memory_key"], kw.get("exact") and read[0].version)
        return await insert(rows, read, **kw)

    monkeypatch.setattr("server.memory.app.handlers.handle_memory_delete_version", _delete_version)
    monkeypatch.setattr("server.memory.app.handlers.handle_memory_delete", _plain_delete)
    monkeypatch.setattr("server.memory.app.handlers.handle_memory_touch", _touch)
    monkeypatch.setattr("server.memory.app.lock.handle_memory_lock", _lock)
    monkeypatch.setattr("server.memory.store.insert_versions_over_heads", _insert)

    out = await handle_memory_apply(_enforce(action, version=4242))
    assert [(r.status, r.detail) for r in out.rows] == [("applied", "")]
    assert seen == {action: ("a", 4242)}


@pytest.mark.asyncio
@_EVERY_ACTION
async def test_a_head_that_moved_between_resolve_and_write_is_refused_not_failed(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A write that landed on the key after `resolve` is not written over: the row answers
    `refused`, a status no client retries, with the one detail, and nothing is inserted."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    _later_head(monkeypatch, ch, _row("a", version=200, value="edited since"))

    out = await handle_memory_apply(_enforce(action))
    assert [(r.status, r.detail) for r in out.rows] == [("refused", ROW_CHANGED_DETAIL)]
    assert (out.refused, out.applied, out.failed) == (1, 0, 0)
    assert ROW_CHANGED_DETAIL == "PRECONDITION_FAILED: the row changed during the call"
    assert ch.inserts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["expire", "lock", "label", "demote"])
async def test_a_contended_exact_write_answers_refused(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The head moves after the write's own read of it: the exact insert finds another
    head under the key's fence and raises `ADMISSION_CONTENDED`. The row is `refused` with
    the one detail, not a `failed` row whose 503 invites a retry of the same write."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    later = _row("a", version=200, value="edited since")
    _later_head(monkeypatch, ch, later, seen_by_the_handler=False)

    out = await handle_memory_apply(_enforce(action))
    assert [(r.status, r.detail) for r in out.rows] == [("refused", ROW_CHANGED_DETAIL)]
    assert "ADMISSION_CONTENDED" not in out.rows[0].detail
    assert _memory_rows(ch) == []


@pytest.mark.asyncio
@_EVERY_ACTION
async def test_a_row_deleted_between_resolve_and_write_is_a_noop_for_delete_and_refused_for_the_rest(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A key that holds no live row at write time is the state a delete asked for; for
    every other action the row it was to change is gone, so the row is refused."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    _later_head(monkeypatch, ch, _row("a", version=200, tombstoned_at=_NOW))

    out = await handle_memory_apply(_enforce(action))
    expected = ("noop", "") if action == "delete" else ("refused", ROW_CHANGED_DETAIL)
    assert [(r.status, r.detail) for r in out.rows] == [expected]
    assert out.failed == 0 and _memory_rows(ch) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "resolved"),
    [("label", {"tags": ["done"]}), ("demote", {"confidence": 0.05})],  # 0.05: the floor
)
async def test_a_change_the_resolved_head_already_holds_is_a_noop_that_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, action: str, resolved: dict[str, Any]
) -> None:
    """A label or a demotion that would leave the resolved head as it is writes nothing,
    so nothing lands over a write made since: the row answers `noop` for the head the
    call resolved, as if the call came before that write."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a", **resolved)}, ch)
    _later_head(monkeypatch, ch, _row("a", version=200, tags=["other"], confidence=0.9))

    out = await handle_memory_apply(_enforce(action))
    assert [(r.status, r.detail) for r in out.rows] == [("noop", "")]
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_the_single_row_ops_without_an_expected_version_behave_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.touch` and `memory.lock` call their handlers without the keyword: a missing
    key is an answer, not a 409, and the touch insert is not held to the head it read."""
    import server.memory.store as memory_repo
    from server.core.errors import PreconditionFailedError
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.api.models_lock import MemoryLockInput
    from server.memory.app.handlers import handle_memory_touch
    from server.memory.app.lock import handle_memory_lock

    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    exact: list[bool] = []
    insert = memory_repo.insert_versions_over_heads

    async def _insert(rows: Any, read: Any, **kw: Any) -> int:
        exact.append(bool(kw.get("exact")))
        return await insert(rows, read, **kw)

    monkeypatch.setattr("server.memory.store.insert_versions_over_heads", _insert)

    missing = await handle_memory_touch(MemoryTouchInput(**_ID, memory_key="nope", ttl_seconds=60))
    assert (missing.touched, missing.version) == (False, None)
    unlocked = await handle_memory_lock(MemoryLockInput(**_ID, memory_key="nope", reason="r"))
    assert (unlocked.locked, unlocked.reason) == (False, "not_found")

    touched = await handle_memory_touch(MemoryTouchInput(**_ID, memory_key="a", ttl_seconds=60))
    assert touched.touched and exact == [False]
    # With the keyword the same touch is exact, and a missing key is the 409.
    held = await handle_memory_touch(
        MemoryTouchInput(**_ID, memory_key="a", ttl_seconds=60), expected_version=100
    )
    assert held.touched and exact == [False, True]
    for call in (
        handle_memory_touch(
            MemoryTouchInput(**_ID, memory_key="nope", ttl_seconds=60), expected_version=100
        ),
        handle_memory_lock(
            MemoryLockInput(**_ID, memory_key="nope", reason="r"), expected_version=100
        ),
    ):
        with pytest.raises(PreconditionFailedError, match="the row changed during the call"):
            await call
    # The keyword names one key's head: a call with `memory_keys` has none to name.
    with pytest.raises(ValueError, match="one `memory_key`"):
        await handle_memory_touch(
            MemoryTouchInput(**_ID, memory_keys=["a"], ttl_seconds=60), expected_version=100
        )


@pytest.mark.asyncio
async def test_a_failed_row_reports_the_error_kind_not_its_text(
    monkeypatch: pytest.MonkeyPatch,
    memory_insert_keeper: Any,
) -> None:
    """An unexpected failure's text (a statement, another row's values) stays in the
    server log; the row names the kind of error only."""

    class _Failing(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise RuntimeError("Code: 62. SELECT value FROM loom.memory WHERE org = 'other'")

    ch = _Failing()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    # A label: its insert's failure reaches the row as raised (a delete defers with a 503).
    out = await handle_memory_apply(_enforce("label"))
    (row,) = out.rows
    assert row.status == "failed"
    assert row.detail == "RuntimeError: see the server log, request_id=-"
    assert "loom.memory" not in row.detail
    # An unanswered insert keeps its fence until admitted sends expire.
    memory_insert_keeper.advance(1000)
    # the id an operator looks the traceback up by
    from server.core.logging_config import request_id_var

    bound = request_id_var.set("req-42")
    try:
        out = await handle_memory_apply(_enforce("label"))
    finally:
        request_id_var.reset(bound)
    assert out.rows[0].detail == "RuntimeError: see the server log, request_id=req-42"


@pytest.mark.asyncio
async def test_a_typed_refusal_is_a_refused_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.errors import AuthInsufficientError

    class _Refusing(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise AuthInsufficientError("this token may not write here")

    _stub(monkeypatch, {"a": _row("a")}, _Refusing())
    out = await handle_memory_apply(_enforce("label"))
    (row,) = out.rows
    assert (row.status, row.detail) == (
        "refused",
        "AUTH_INSUFFICIENT: this token may not write here",
    )


@pytest.mark.asyncio
async def test_a_typed_error_keeps_its_code_and_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Loom error's message is written for the caller (a retry hint, say)."""
    from server.core.errors import OverloadedError

    class _Busy(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise OverloadedError("every connection is busy; retry shortly")

    _stub(monkeypatch, {"a": _row("a")}, _Busy())
    out = await handle_memory_apply(_enforce("label"))
    (row,) = out.rows
    assert row.status == "failed"
    assert row.detail == "OVERLOADED: every connection is busy; retry shortly"


@pytest.mark.asyncio
async def test_label_and_demote_write_version_rows_and_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reemits: list[tuple[str, dict[str, Any]]] = []

    async def _reemit(items, *, of_content):
        from server.core.hashing import served_content_sha256

        # `_row` carries no content hash: the value's scopes the copy
        assert of_content == {k: served_content_sha256(f"v:{k[-1]}") for k, _ in items}
        reemits.extend((key[-1], overrides) for key, overrides in items)
        return 1

    monkeypatch.setattr("server.memory.store.reemit_embedding_rows_for_keys", _reemit)
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a"), "b": _row("b", tags=["q3", "done"])}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target=_rows("a", "b"),
            action="label",
            reason="close q3",
            dry_run=False,
            label={"tags": ["done"], "mode": "add"},
        )
    )
    assert out.applied == 1 and out.noop == 1  # b already carried "done"
    written = ch.inserts[0][1][0]
    assert written["memory_key"] == "a" and written["tags"] == ["q3", "infra", "done"]
    assert ch.executes == []  # No UPDATE on the vector table
    # at the version row's version: a later write's search row is left as it is
    assert reemits == [("a", {"tags": ["q3", "infra", "done"], "version": written["version"]})]

    ch2 = _CH()
    _stub(
        monkeypatch,
        {"a": _row("a", confidence=0.8), "c": _row("c", lock_mode="read_only", lock_reason="x")},
        ch2,
    )
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target=_rows("a", "c"),
            action="demote",
            reason="aging",
            dry_run=False,
            demote={"confidence_factor": 0.5},
        )
    )
    assert out.applied == 1 and out.refused == 1  # read_only refuses a value write
    assert ch2.inserts[0][1][0]["confidence"] == 0.4
    assert ch2.executes == []
    assert reemits[-1] == ("a", {"confidence": 0.4, "version": ch2.inserts[0][1][0]["version"]})


class _Searched(_CH):
    """A `_CH` whose memory_embeddings read answers the search row of the head that is
    live by then: `later`, a set that lands right after the label's version row."""

    def __init__(self, search_row: dict[str, Any], later: MemoryRow | None) -> None:
        super().__init__()
        self.search_row = search_row
        self.later = later

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        await super().insert(table, rows, **kw)
        if table == "loom.memory" and self.later is not None:
            from server.memory.store.rows import build_memory_version_row, identity_key

            # drawn right after the label's row, whatever the clock reads
            later = self.later.model_copy(update={"version": rows[0]["version"] + 1})
            self.heads[identity_key(later)] = build_memory_version_row(later)
            self.search_row |= {
                "content_excerpt": later.value,
                "content_sha256": later.content_sha256,
                "tags": later.tags,
                "version": later.version,
            }

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        if "FROM loom.memory_embeddings FINAL" in sql:
            return [dict(self.search_row)]
        return await super().query_all(sql, params, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "later_value",
    [None, "a later value", "v:a"],
    ids=["alone", "a_set_of_other_content_lands", "a_set_of_the_same_value_lands"],
)
async def test_a_label_mirrors_only_its_own_search_row(
    monkeypatch: pytest.MonkeyPatch, later_value: str | None
) -> None:
    """A set that lands between the label's read and its mirror keeps its own tags on
    its search row, whatever its value: the label applies to the row the call read."""
    from server.core.hashing import sha256_value

    head = _row("a", content_sha256=sha256_value("v:a"))
    later = _row(
        "a",
        value=later_value,
        content_sha256=sha256_value(later_value),
        tags=["fresh"],
    )
    search_row = {
        **{k: getattr(head, k) for k in ("org", "namespace", "agent", "user_id", "session_id")},
        "memory_key": "a",
        "scope": "private",
        "embedding_model": "m",
        "created_at": _NOW,
        "embedding_dim": 3,
        "embedding": [0.1, 0.2, 0.3],
        "content_excerpt": "v:a",
        "content_sha256": head.content_sha256,
        "tags": head.tags,
        "confidence": 0.8,
        "version": 200,
        "status": "active",
    }
    ch = _Searched(search_row, later if later_value is not None else None)
    _stub(monkeypatch, {"a": head}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target=_rows("a"),
            action="label",
            reason="close q3",
            dry_run=False,
            label={"tags": ["done"], "mode": "add"},
        )
    )
    assert out.applied == 1
    copies = [r for table, rows in ch.inserts if table == "loom.memory_embeddings" for r in rows]
    if later_value is not None:
        assert copies == []
    else:
        (labelled,) = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
        assert [(r["tags"], r["version"]) for r in copies] == [
            (["q3", "infra", "done"], labelled["version"])
        ]


# ------------------------------------------------- a demote row's confidence


def _demotion(
    target: dict[str, Any], demote: dict[str, Any], *, dry_run: bool = True
) -> MemoryApplyInput:
    return MemoryApplyInput(
        **_ID, target=target, action="demote", reason="aging", demote=demote, dry_run=dry_run
    )


def _confidences(out: Any) -> list[tuple[str, float | None, float | None]]:
    return [(r.status, r.confidence, r.confidence_after) for r in out.rows]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("demote", "after"),
    [
        ({"confidence_factor": 0.5}, 0.4),
        ({"confidence_delta": -0.3}, 0.5),
        ({"confidence_delta": -0.9}, 0.05),  # the default floor
        ({"confidence_factor": 0.5, "floor": 0.6}, 0.6),
        ({"confidence_delta": 0.5}, 1.0),
    ],
)
async def test_a_demote_dry_run_row_carries_the_confidence_before_and_after(
    monkeypatch: pytest.MonkeyPatch, demote: dict[str, Any], after: float
) -> None:
    """A preview says what the demotion does to each row: the head's confidence and the
    clamped result, computed without a write. A row that says only `would_apply` fails."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    out = await handle_memory_apply(_demotion({"keys": ["a"]}, demote))
    assert _confidences(out) == [("would_apply", 0.8, after)]
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_head_read_as_a_float32_answers_four_decimals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The column is a Float32, so a head written at 0.8 is read as 0.800000011920929: the
    row answers the four decimals a demotion writes, not the widened value."""
    from server.core.numbers import float32

    stored = float32(0.8)
    assert stored != 0.8
    _stub(monkeypatch, {"a": _row("a", confidence=stored)}, _CH())
    out = await handle_memory_apply(_demotion({"keys": ["a"]}, {"confidence_factor": 0.5}))
    assert _confidences(out) == [("would_apply", 0.8, 0.4)]


@pytest.mark.asyncio
async def test_an_applied_demote_row_carries_the_confidence_it_replaced_and_the_one_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    out = await handle_memory_apply(_enforce("demote"))
    assert _confidences(out) == [("applied", 0.8, 0.4)]
    (written,) = _memory_rows(ch)
    assert written["confidence"] == 0.4


@pytest.mark.asyncio
async def test_a_demote_that_changes_nothing_answers_equal_confidences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head at the floor: the preview answers `would_apply` and the enforcing call
    `noop`, both with the same value twice, and nothing is written. Equal values are not
    a status: a head stored with more than four decimals is written at four, and that
    row answers `applied` with one value twice."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a", confidence=0.05)}, ch)
    preview = await handle_memory_apply(_demotion({"keys": ["a"]}, {"confidence_factor": 0.5}))
    assert _confidences(preview) == [("would_apply", 0.05, 0.05)]
    enforced = await handle_memory_apply(_enforce("demote"))
    assert _confidences(enforced) == [("noop", 0.05, 0.05)]
    assert ch.inserts == []

    ch = _CH()
    _stub(monkeypatch, {"a": _row("a", confidence=0.33333)}, ch)
    rounded = await handle_memory_apply(
        _demotion(_rows("a"), {"confidence_delta": 0.0}, dry_run=False)
    )
    assert _confidences(rounded) == [("applied", 0.3333, 0.3333)]
    (written,) = _memory_rows(ch)
    assert written["confidence"] == 0.3333


@pytest.mark.asyncio
async def test_a_refused_or_failed_demote_row_carries_no_confidence(
    monkeypatch: pytest.MonkeyPatch, memory_insert_keeper: Any
) -> None:
    """A row the demotion does not reach states no confidence: one a lock refuses, one
    named at another version, one with no live head, one whose head moved during the
    call and one whose write failed. A `no_delete` lock does not refuse a demotion, so
    that row carries both values."""
    half = {"confidence_factor": 0.5}
    locked = {"a": _row("a", lock_mode="read_only", lock_reason="hold")}
    ch = _CH()
    _stub(monkeypatch, locked, ch)
    by_keys = await handle_memory_apply(_demotion({"keys": ["a"]}, half))
    by_rows = await handle_memory_apply(_enforce("demote"))
    assert _confidences(by_keys) == _confidences(by_rows) == [("refused", None, None)]

    _stub(monkeypatch, {"a": _row("a")}, ch)
    at_another_version = await handle_memory_apply(_enforce("demote", version=99))
    assert at_another_version.rows[0].detail == ROW_CHANGED_SINCE_PREVIEW_DETAIL
    assert _confidences(at_another_version) == [("refused", None, None)]
    no_live_head = await handle_memory_apply(_demotion(_rows("elsewhere"), half, dry_run=False))
    assert no_live_head.rows[0].detail == NO_LIVE_HEAD_DETAIL
    assert _confidences(no_live_head) == [("refused", None, None)]

    _later_head(monkeypatch, ch, _row("a", version=200, value="edited since"))
    moved = await handle_memory_apply(_enforce("demote"))
    assert moved.rows[0].detail == ROW_CHANGED_DETAIL
    assert _confidences(moved) == [("refused", None, None)]
    assert ch.inserts == []

    class _Failing(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise RuntimeError("Code: 62. the insert did not land")

    _stub(monkeypatch, {"a": _row("a")}, _Failing())
    failed = await handle_memory_apply(_enforce("demote"))
    assert _confidences(failed) == [("failed", None, None)]
    memory_insert_keeper.advance(1000)  # an unanswered insert keeps its fence until then

    _stub(monkeypatch, {"a": _row("a", lock_mode="no_delete", lock_reason="audit")}, _CH())
    kept = await handle_memory_apply(_demotion({"keys": ["a"]}, half))
    assert _confidences(kept) == [("would_apply", 0.8, 0.4)]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["delete", "expire", "lock", "label"])
async def test_rows_of_another_action_carry_no_confidence(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Only a demotion changes a confidence: a row of any other action states neither
    value, and the answer still holds both keys."""
    _stub(monkeypatch, {"a": _row("a")}, _CH())
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"keys": ["a"]}, action=action, reason="r", **_ACTIONS[action]
        )
    )
    assert _confidences(out) == [("would_apply", None, None)]
    dumped = out.rows[0].model_dump()
    assert (dumped["confidence"], dumped["confidence_after"]) == (None, None)


@pytest.mark.asyncio
async def test_the_mcp_result_keeps_a_demote_rows_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The result an MCP call returns drops diagnostic keys by name and null values at
    every depth: the two numbers stay on the row that states them, and a refused row
    carries neither key."""
    from server.transport.lean_results import lean

    rows = {"a": _row("a"), "c": _row("c", lock_mode="read_only", lock_reason="hold")}
    _stub(monkeypatch, rows, _CH())
    out = await handle_memory_apply(_demotion({"keys": ["a", "c"]}, {"confidence_factor": 0.5}))
    would_apply, refused = lean(out.model_dump(mode="json"), top=True)["rows"]
    assert (would_apply["status"], refused["status"]) == ("would_apply", "refused")
    assert (would_apply["confidence"], would_apply["confidence_after"]) == (0.8, 0.4)
    assert "confidence" not in refused and "confidence_after" not in refused


# ------------------------------------------------- the rows a preview showed


@pytest.mark.asyncio
async def test_a_dry_run_row_carries_the_head_version_as_a_number_and_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that was not written carries the version of the head the call read, as a
    number and as its exact decimal text; a row with no live head carries neither."""
    big = 2**53 + 1  # a version a JavaScript number rounds
    ch = _CH()
    _stub(
        monkeypatch,
        {
            "a": _row("a", version=big),
            "locked": _row("locked", version=7, lock_mode="read_only", lock_reason="hold"),
            "moved": _row("moved", version=9),
        },
        ch,
    )
    by_keys = await handle_memory_apply(
        MemoryApplyInput(**_ID, target={"keys": ["a", "locked"]}, action="delete", reason="r")
    )
    assert [(r.status, r.version, r.version_text) for r in by_keys.rows] == [
        ("would_apply", big, str(big)),
        ("refused", 7, "7"),
    ]
    named = {
        "rows": [
            {"memory_key": "a", "version": big},
            {"memory_key": "locked", "version": 7},
            {"memory_key": "moved", "version": 8},
            {"memory_key": "gone", "version": 8},
        ]
    }
    by_rows = await handle_memory_apply(
        MemoryApplyInput(**_ID, target=named, action="delete", reason="r")
    )
    assert [(r.memory_key, r.status, r.version, r.version_text) for r in by_rows.rows] == [
        ("a", "would_apply", big, str(big)),
        ("locked", "refused", 7, "7"),
        ("moved", "refused", 9, "9"),  # the version a new preview would show
        ("gone", "refused", None, ""),
    ]
    assert by_rows.target == "rows" and ch.inserts == []
    assert all(
        r.version_text == ("" if r.version is None else str(r.version)) for r in by_rows.rows
    )


@pytest.mark.asyncio
async def test_an_applied_row_carries_the_version_written_and_a_noop_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a"), "b": _row("b", tags=["done"])}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target=_rows("a", "b"),
            action="label",
            label={"tags": ["done"], "mode": "replace"},
            reason="r",
            dry_run=False,
        )
    )
    applied, noop = out.rows
    (written,) = _memory_rows(ch)
    assert (applied.status, applied.version) == ("applied", written["version"])
    assert applied.version_text == str(written["version"]) and written["version"] > 100
    assert (noop.status, noop.version, noop.version_text) == ("noop", 100, "100")


@pytest.mark.parametrize(
    "target",
    [
        {"keys": ["a"]},
        {"filter": {"tags_any": ["q3"]}},
        {"search": {"query": "migration"}},
    ],
    ids=["keys", "filter", "search"],
)
def test_an_enforcing_call_without_rows_is_a_422_that_says_to_preview_first(
    target: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match="preview first") as ei:
        MemoryApplyInput(**_ID, target=target, action="delete", reason="r", limit=5, dry_run=False)
    assert "target.rows" in str(ei.value)
    # The same target as a dry run is accepted, and so is an enforcing call by rows.
    assert MemoryApplyInput(**_ID, target=target, action="delete", reason="r", limit=5).dry_run
    enforcing = MemoryApplyInput(
        **_ID, target=_rows("a"), action="delete", reason="r", dry_run=False
    )
    assert enforcing.target.kind == "rows" and enforcing.limit is None


@pytest.mark.asyncio
async def test_a_version_sent_as_text_matches_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    big = 1_799_000_000_000_000_001  # nanoseconds, above 2^53
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a", version=big)}, ch)
    inp = MemoryApplyInput(**_ID, target=_rows("a", version=str(big)), action="delete", reason="r")
    assert inp.target.rows is not None and inp.target.rows[0].version == big
    out = await handle_memory_apply(inp)
    assert [(r.status, r.version_text) for r in out.rows] == [("would_apply", str(big))]
    for not_a_version in ("1e3", "-1", "", "12 ", 2**64, None, 1.5):
        with pytest.raises(ValidationError):
            MemoryApplyInput(
                **_ID, target=_rows("a", version=not_a_version), action="delete", reason="r"
            )


def test_a_key_sent_twice_in_rows_is_a_422() -> None:
    twice = {"rows": [{"memory_key": k, "version": v} for k, v in (("a", 1), ("b", 1), ("a", 2))]}
    with pytest.raises(ValidationError, match="a key is named twice in `rows`: a"):
        MemoryApplyInput(**_ID, target=twice, action="delete", reason="r")


def test_rows_beside_another_target_form_is_a_422() -> None:
    for other in ({"keys": ["a"]}, {"filter": {"tags_any": ["q3"]}}, {"search": {"query": "q"}}):
        with pytest.raises(
            ValidationError, match=r"exactly one of keys \| filter \| search \| rows"
        ):
            MemoryApplyInput(
                **_ID, target={**_rows("a"), **other}, action="delete", reason="r", limit=5
            )


def test_rows_takes_one_to_a_thousand_entries() -> None:
    from server.memory.api.models_apply import MAX_ROWS

    def named(n: int) -> dict[str, Any]:
        return {"rows": [{"memory_key": f"k{i}", "version": 1} for i in range(n)]}

    assert MAX_ROWS == 1000
    assert MemoryApplyInput(**_ID, target=named(MAX_ROWS), action="delete", reason="r")
    for n in (0, MAX_ROWS + 1):
        with pytest.raises(ValidationError):
            MemoryApplyInput(**_ID, target=named(n), action="delete", reason="r")
    with pytest.raises(ValidationError):
        MemoryApplyInput(
            **_ID, target={"rows": [{"memory_key": "", "version": 1}]}, action="delete", reason="r"
        )


@pytest.mark.parametrize("axis", ["user_id", "session_id"])
def test_rows_under_a_wildcard_user_or_session_is_a_422(axis: str) -> None:
    """A `*` opens that axis in the bulk read, which would then answer another user's
    row of the key: `rows` refuses it. The other forms keep their reads."""
    with pytest.raises(ValidationError, match="read under one identity"):
        MemoryApplyInput(**_ID, **{axis: "*"}, target=_rows("a"), action="delete", reason="r")
    assert MemoryApplyInput(
        **_ID, **{axis: "*"}, target={"keys": ["a"]}, action="delete", reason="r"
    )
    assert MemoryApplyInput(**_ID, **{axis: "u-1"}, target=_rows("a"), action="delete", reason="r")


@pytest.mark.asyncio
async def test_rows_are_read_in_one_bulk_read_under_the_calls_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """600 named rows are one bulk read, strong, under the call's agent, user and
    session: never a read per key, and never a read by id."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    keys = [f"k{i:03d}" for i in range(600)]
    ch = _CH()
    _stub(monkeypatch, {key: _row(key, user_id="u-1", session_id="s-1") for key in keys}, ch)

    async def _one_key_at_a_time(*_: Any, **__: Any) -> None:
        raise AssertionError("a `rows` target reads its heads in bulk")

    monkeypatch.setattr("server.memory.store.get_by_key", _one_key_at_a_time)
    monkeypatch.setattr("server.memory.store.get_by_id", _one_key_at_a_time, raising=False)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            user_id="u-1",
            session_id="s-1",
            target=_rows(*keys),
            action="delete",
            reason="r",
        )
    )
    assert (out.matched, out.would_apply, out.truncated) == (600, 600, False)
    assert [r.memory_key for r in out.rows] == keys  # in the order sent
    assert [len(named) for _, named, _ in ch.bulk_reads] == [600]
    assert [key for _, named, _ in ch.bulk_reads for key in named] == keys
    for identity, _, kw in ch.bulk_reads:
        assert (identity.org, identity.namespace, identity.agent) == tuple(_ID.values())
        assert (identity.user_id, identity.session_id) == ("u-1", "s-1")
        assert kw == {"strong": True, "scope": WHOLE_NAMESPACE}
    assert ch.query_alls == []  # no statement besides the bulk read


@pytest.mark.asyncio
async def test_rows_with_long_keys_are_read_in_parts_that_each_fit_one_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse refuses a statement parameter longer than its form field limit, so
    the keys of one bulk read fit one field: 600 keys of 300 bytes are read in more
    than one bulk read, in the order sent, and every row is answered."""
    from server.core import ch_params

    keys = [f"{i:04d}".ljust(300, "k") for i in range(600)]
    ch = _CH()
    _stub(monkeypatch, {key: _row(key) for key in keys}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(**_ID, target=_rows(*keys), action="delete", reason="r")
    )
    assert (out.matched, out.would_apply) == (600, 600)
    assert [r.memory_key for r in out.rows] == keys
    reads = [named for _, named, _ in ch.bulk_reads]
    assert len(reads) > 1 and [key for named in reads for key in named] == keys
    assert all(ch_params.fits(named) for named in reads)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_row_with_no_live_head_is_refused_as_not_found_and_not_matched(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """A key with no live head under the call's identity is listed, refused with one
    text and not counted as matched; it carries the call's identity and no id, so the
    answer says nothing about a row another identity may hold. The next row still runs."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a", tags=["done"])}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            user_id="u-1",
            target=_rows("elsewhere", "a"),
            action="label",
            label={"tags": ["done"]},
            reason="r",
            dry_run=dry_run,
        )
    )
    missing, found = out.rows
    assert missing.model_dump() == {
        "memory_key": "elsewhere",
        "memory_id": "",
        "agent": "cursor",
        "user_id": "u-1",
        "session_id": "-",
        "status": "refused",
        "version": None,
        "version_text": "",
        "detail": "NOT_FOUND: no live memory of this key under this identity",
        "pinned": False,
        "verified": False,
        "has_files": False,
        "confidence": None,
        "confidence_after": None,
    }
    assert missing.detail == NO_LIVE_HEAD_DETAIL
    assert found.status == ("would_apply" if dry_run else "noop")
    assert (out.matched, out.refused, out.truncated) == (1, 1, False)
    assert ch.inserts == []


@pytest.mark.asyncio
@_EVERY_ACTION
async def test_a_row_at_another_version_is_refused_and_no_handler_runs(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A head that carries another version than the one named was written since the
    preview: the row is refused with the head's version and marks, and no single-row
    handler and no insert runs for it."""
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a", version=200, pinned=True)}, ch)

    async def _never(*_: Any, **__: Any) -> None:
        raise AssertionError("a row at another version reaches no handler")

    monkeypatch.setattr("server.memory.app.handlers.handle_memory_delete_version", _never)
    monkeypatch.setattr("server.memory.app.handlers.handle_memory_touch", _never)
    monkeypatch.setattr("server.memory.app.lock.handle_memory_lock", _never)
    monkeypatch.setattr("server.memory.store.insert_versions_over_heads", _never)

    out = await handle_memory_apply(_enforce(action))  # names version 100
    (row,) = out.rows
    assert (row.status, row.detail) == ("refused", ROW_CHANGED_SINCE_PREVIEW_DETAIL)
    assert row.detail == "PRECONDITION_FAILED: the row changed since the preview"
    assert (row.version, row.version_text, row.pinned) == (200, "200", True)
    assert (out.matched, out.refused, out.applied) == (1, 1, 0)
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_one_failing_row_leaves_the_rows_after_it_applied_and_reported(
    monkeypatch: pytest.MonkeyPatch, memory_insert_keeper: Any
) -> None:
    """The write of the second of three rows fails: it is reported as `failed`, the row
    after it is still written, and the first row's write is not rolled back."""

    class _FailsForB(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
            if table == "loom.memory" and rows[0]["memory_key"] == "b":
                raise RuntimeError("Code: 62. the insert of b did not land")
            await super().insert(table, rows, **kw)

    ch = _FailsForB()
    _stub(monkeypatch, {key: _row(key) for key in ("a", "b", "c")}, ch)

    async def _no_mirror(*_: Any, **__: Any) -> int:
        return 1

    monkeypatch.setattr("server.memory.store.reemit_embedding_rows_for_keys", _no_mirror)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target=_rows("a", "b", "c"),
            action="label",
            label={"tags": ["done"]},
            reason="r",
            dry_run=False,
        )
    )
    assert [(r.memory_key, r.status) for r in out.rows] == [
        ("a", "applied"),
        ("b", "failed"),
        ("c", "applied"),
    ]
    assert (out.matched, out.applied, out.failed, out.refused) == (3, 2, 1, 0)
    assert out.rows[1].detail == "RuntimeError: see the server log, request_id=-"
    # the failed row still names the head the call read
    assert (out.rows[1].version, out.rows[1].version_text) == (100, "100")
    assert [row["memory_key"] for row in _memory_rows(ch)] == ["a", "c"]
    memory_insert_keeper.advance(1000)  # an unanswered insert keeps its fence until then


def test_the_op_is_declared_idempotent() -> None:
    from server.memory.app.apply_ops import apply_audit_subject
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["memory.apply"]
    assert op.idempotent is True
    assert op.audit is True and op.audit_subject is apply_audit_subject


@pytest.mark.asyncio
async def test_filter_resolution_pins_the_identity_and_reports_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # three raw rows back for limit=2 → truncated
    raw = [
        {
            **_row(k).model_dump(),
            "memory_id": _row(k).memory_id,
            "value": f'"v:{k}"',
            "value_json": "{}",
        }
        for k in ("x", "y", "z")
    ]
    ch = _CH(filter_rows=raw)
    _stub(monkeypatch, {}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"filter": {"tags_any": ["q3"], "created_before": _NOW, "confidence_lte": 0.9}},
            action="delete",
            reason="cleanup",
            limit=2,
        )
    )
    assert out.target == "filter" and out.matched == 2 and out.truncated is True
    sql, params = ch.query_alls[0]
    for col in (
        "org = {org:String}",
        "namespace = {ns:String}",
        "agent = {agent:String}",
        "user_id = {uid:String}",
        "session_id = {sid:String}",
    ):
        assert col in sql, col
    assert "hasAny(tags, {tags_any:Array(String)})" in sql and "created_at < {cb:DateTime}" in sql
    assert "confidence <= {cl:Float32}" in sql and params["lim"] == 3
    assert "ALTER" not in sql and "FINAL" in sql
    # No narrowing predicate was given: the statement tests no mark.
    assert "pinned =" not in sql and "verified_by" not in sql.split("WHERE")[1]
    assert "(files)" not in sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("predicates", "clauses"),
    [
        (
            {"pinned": False, "verified": False, "has_files": True},
            ["pinned = 0", "NOT (verified_by != ''", "notEmpty(files)"],
        ),
        (
            {"pinned": True, "verified": True, "has_files": False},
            ["pinned = 1", "AND (verified_by != ''", "empty(files)"],
        ),
    ],
)
async def test_a_narrowing_predicate_adds_a_constant_clause(
    monkeypatch: pytest.MonkeyPatch, predicates: dict[str, bool], clauses: list[str]
) -> None:
    ch = _CH()
    _stub(monkeypatch, {}, ch)
    body = {"target": {"filter": {"tags_any": ["q3"], **predicates}}, "limit": 2}
    await handle_memory_apply(MemoryApplyInput(**_ID, action="delete", reason="cleanup", **body))
    sql, params = ch.query_alls[0]
    where = sql.split("WHERE")[1]
    for clause in clauses:
        assert f" {clause}" in where, clause
    # Each clause is a constant: the statement binds what it bound without them.
    assert set(params) == {"org", "ns", "agent", "uid", "sid", "lim", "tags_any"}


@pytest.mark.asyncio
async def test_search_target_touches_only_the_callers_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The search reads across agents, users and sessions, and every hit's key
    # also exists under the caller's own identity. Only the hit that IS the
    # caller's row may be acted on: never another owner's row, and never a
    # same-key row of the caller's that the search did not match.
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    record = _search_hit("rec", sid="s2")
    record._row_identity = None  # a record names no row: its key is read under the caller
    hits = [
        record,
        _search_hit("rec"),  # the caller's own row of that key, already read once
        # another owner's row of a key the caller holds too
        _search_hit("both", agent="other-agent"),
        _search_hit("both"),
        _search_hit("mine"),
        _search_hit("theirs", agent="other-agent"),
        _search_hit("other_user", uid="u2"),
        _search_hit("other_session", sid="s2"),
    ]

    asked: list[Any] = []

    async def _search(inp: Any) -> Any:
        asked.append(inp)
        return SimpleNamespace(results=hits, top_k_ceiling=0)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    reads: list[tuple[str, str, str, str]] = []

    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        reads.append((identity.agent, identity.user_id, identity.session_id, key))
        return _row(key, agent=identity.agent, user_id=identity.user_id)

    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"search": {"query": "q3"}}, action="delete", reason="r", limit=10
        )
    )
    assert out.matched == 3 and [r.memory_key for r in out.rows] == ["rec", "both", "mine"]
    assert reads == [
        ("cursor", "-", "-", "rec"),
        ("cursor", "-", "-", "both"),
        ("cursor", "-", "-", "mine"),
    ]
    # every session, so a long value's set chunks are found; over-fetched for other owners' rows
    assert (asked[0].session_id, asked[0].top_k) == (None, 33)
    # it reads one row past `limit`, so `truncated` means another row of the caller's exists
    reads.clear()
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"search": {"query": "q3"}}, action="delete", reason="r", limit=1
        )
    )
    assert [r.memory_key for r in out.rows] == ["rec"] and out.truncated is True
    assert reads == [("cursor", "-", "-", "rec"), ("cursor", "-", "-", "both")]
    # with a per-key cap of 1 the window still reaches one past `limit`
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 1)
    asked.clear()
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"search": {"query": "q3"}}, action="delete", reason="r", limit=1
        )
    )
    assert asked[0].top_k == 2 and out.truncated is True


def _search_hit(
    key: str, similarity: float = 0.9, *, agent: str = "cursor", uid: str = "-", sid: str = "-"
) -> Any:
    h = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=key,
        distance=1 - similarity,
        similarity=similarity,
        user_id=uid,
        session_id=sid,
    )
    h._row_identity = (agent, uid, sid)  # as every fact leg stamps it
    return h


async def _apply_search(
    monkeypatch: pytest.MonkeyPatch, hits: list[Any], *, ceiling: int = 0, **search: Any
) -> Any:
    async def _search(_: Any) -> Any:
        return SimpleNamespace(results=hits, top_k_ceiling=ceiling)

    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return _row(key, agent=identity.agent)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    return await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"search": {"query": "q", **search}},
            action="delete",
            reason="r",
            limit=10,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("other_rows", "ceiling", "truncated"),
    [(32, 0, True), (31, 0, False), (19, 20, True), (18, 20, False)],  # 20: a token's ceiling
)
async def test_a_full_search_window_may_hold_more_of_the_callers_rows(
    monkeypatch: pytest.MonkeyPatch, other_rows: int, ceiling: int, truncated: bool
) -> None:
    # limit 10 asks for 33 hits at the per-key cap of 3, or as many as the ceiling serves;
    # the search does not filter by writer, so a full window says more may match whoever
    # holds its last hits
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    hits = [_search_hit("mine"), *(_search_hit(f"k{i}", agent="x") for i in range(other_rows))]
    out = await _apply_search(monkeypatch, hits, ceiling=ceiling)
    assert [r.memory_key for r in out.rows] == ["mine"] and out.truncated is truncated


@pytest.mark.asyncio
async def test_min_score_is_a_hits_least_similarity(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = [_search_hit(k, sim) for k, sim in (("close", 0.8), ("at", 0.7), ("far", 0.6))]
    out = await _apply_search(monkeypatch, hits, min_score=0.7)
    assert [r.memory_key for r in out.rows] == ["close", "at"]


def test_apply_op_is_a_writer_op_and_audited() -> None:
    from server.operations.base import Role
    from server.operations.registry import ALL_OPERATIONS

    op = {o.name: o for o in ALL_OPERATIONS}["memory.apply"]
    assert op.required_role == Role.WRITER and op.audit


def test_a_newer_head_is_judged_by_the_filter_as_clickhouse_judges_it() -> None:
    """Under Postgres a filter target's newer head is applied to only while it still
    matches, compared as ClickHouse compares the read: `created_at` to the second and
    `confidence` as a Float32."""
    from server.core.numbers import float32
    from server.memory.api.models_apply import ApplyFilter
    from server.memory.app import apply

    # 0.3 as a Float32 is a hair above 0.3: ClickHouse still finds it `<= 0.3`.
    row = _row("k", confidence=float32(0.3), created_at=_NOW.replace(microsecond=400_000))
    assert float32(0.3) > 0.3 and apply._matches(ApplyFilter(confidence_lte=0.3), row)
    # Within the second of `created_after`, as a DateTime compares it.
    assert apply._matches(ApplyFilter(created_after=_NOW.replace(microsecond=900_000)), row)
    assert not apply._matches(ApplyFilter(created_before=_NOW.replace(microsecond=900_000)), row)
    assert not apply._matches(ApplyFilter(tags_all=["q3", "missing"]), row)
    assert apply._matches(ApplyFilter(tags_any=["infra"], key_prefix="k"), row)
    assert not apply._matches(ApplyFilter(memory_type="episodic"), row)
    assert not apply._matches(ApplyFilter(source_trace="elsewhere"), row)


def test_every_filter_field_can_reject_a_newer_head() -> None:
    """Each filter field, set so the row fails it, rejects the row: a field added later
    with no check in `_matches` would apply to heads the ClickHouse read leaves out."""
    from server.memory.api.models_apply import ApplyFilter
    from server.memory.app import apply

    row = _row("k", confidence=0.8, source_trace="t")
    failing = {
        "memory_type": "episodic",
        "tags_any": ["missing"],
        "tags_all": ["q3", "missing"],
        "key_prefix": "other",
        "created_before": _NOW - timedelta(days=30),
        "created_after": _NOW,
        "confidence_lte": 0.5,
        "source_trace": "elsewhere",
        # the row is not pinned, not verified and carries no file rule
        "pinned": True,
        "verified": True,
        "has_files": True,
    }
    assert set(failing) == set(ApplyFilter.model_fields)
    for name, value in failing.items():
        # A narrowing predicate is not a filter alone: it stands beside one the row meets.
        beside = {"key_prefix": "k"} if name in _NARROWING else {}
        if beside:
            assert apply._matches(ApplyFilter(**beside), row)
        assert not apply._matches(ApplyFilter(**beside, **{name: value}), row), name


def test_a_narrowing_predicate_of_false_rejects_a_head_that_carries_the_mark() -> None:
    """A head pinned, verified or given file rules after ClickHouse's copy was written is
    left out by the predicate of `false`, and kept by the predicate of `true`."""
    from server.memory.api.models_apply import ApplyFilter
    from server.memory.app import apply

    marked = {
        "pinned": {"pinned": True},
        "verified": {"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": _SHA},
        "has_files": {"files": ["src/*.py"]},
    }
    assert set(marked) == set(_NARROWING)
    for name, columns in marked.items():
        row = _row("k", **columns)
        assert not apply._matches(ApplyFilter(key_prefix="k", **{name: False}), row), name
        assert apply._matches(ApplyFilter(key_prefix="k", **{name: True}), row), name
        assert apply._matches(ApplyFilter(key_prefix="k"), row), name
