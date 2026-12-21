"""An explicit rule attaches to its file, and a repository's
team namespace carries shared file rules.

* memory.set stores `files` — the caller's, else detected from the value,
  else the existing row's;
* memory.for_file reads `extra_namespaces` (the team namespace) beside the
  caller's, skipping an unreadable one, constraint-first, team rows marked;
* memory.for_file with `include_taken_up` reads the namespaces the caller took
  up, in one statement, and prints their rows after the others;
* a code repo entry names its `team_namespace` and code.repos exposes it.
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain.index.repo_documents import DEFAULT_AUTO_ANCHOR_EXCLUDE
from server.knowledge.domain import mark_notes
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app import for_file as mff
from server.memory.domain import files as mf
from tests.unit.code_fixtures import repo_config

# --- memory.set: files -------------------------------------------------------


def test_explicit_files_are_normalised_deduped_and_capped() -> None:
    got = mf.files_for_set(
        ["./src/a.cpp", "src\\b.h", "SRC/a.cpp", "", "  c.py  "], "text naming x.py", "", None
    )
    assert got == ["src/a.cpp", "src/b.h", "c.py"]
    many = [f"src/f{i}.cpp" for i in range(50)]
    assert len(mf.files_for_set(many, "", "", None)) == mf.MAX_FILES
    # [] is an explicit clear, even over detectable text and an existing row
    assert mf.files_for_set([], "src/a.cpp", "", SimpleNamespace(files=["old.cpp"])) == []


def test_input_model_bounds_files() -> None:
    base = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k", "value": "v"}
    assert MemorySetInput(**base).files is None
    assert MemorySetInput(**base, files=["a.py"]).files == ["a.py"]
    with pytest.raises(ValueError):
        MemorySetInput(**base, files=[f"f{i}.py" for i in range(33)])
    with pytest.raises(ValueError):
        MemorySetInput(**base, files=["x" * 1025])


def test_paths_detected_from_the_value() -> None:
    rule = (
        "Don't change the default bucket count in src/Interpreters/GraceHashJoin.cpp "
        "without the join benchmark; see also HashJoin.h."
    )
    assert mf.detect_value_files(rule) == ["src/Interpreters/GraceHashJoin.cpp", "HashJoin.h"]
    # a bare filename alone
    assert mf.detect_value_files("GraceHashJoin.cpp owns the buckets") == ["GraceHashJoin.cpp"]
    # dedupe, ./ and a line suffix dropped
    assert mf.detect_value_files("./src/a.py:12 and src/a.py and SRC/A.PY") == ["src/a.py"]


def test_no_false_positive_on_urls_versions_and_library_names() -> None:
    assert mf.detect_value_files("see https://github.com/o/r/blob/master/src/z.py") == []
    assert mf.detect_value_files("www.example.com/docs/index.html is the page") == []
    assert mf.detect_value_files("upgrade to 26.8.1.187, then v1.2.3 and 3.12") == []
    assert mf.detect_value_files("we run node.js 20") == []
    assert mf.detect_value_files("the team prefers short meetings") == []


def test_detection_is_capped() -> None:
    text = " ".join(f"src/m{i}.cpp" for i in range(40))
    got = mf.detect_value_files(text)
    assert 0 < len(got) <= mf.MAX_FILES and len(set(got)) == len(got)


def test_a_rewrite_that_names_no_file_keeps_the_rows() -> None:
    existing = SimpleNamespace(files=["src/keep.cpp"])
    assert mf.files_for_set(None, "no path here", "", existing) == ["src/keep.cpp"]
    # new paths in the new value replace them
    assert mf.files_for_set(None, "now src/new.cpp", "", existing) == ["src/new.cpp"]
    # a dict value is read through its serialization
    ser = json.dumps({"rule": "edit gen/x.py via the template"})
    assert mf.files_for_set(None, {"rule": "…"}, ser, None) == ["gen/x.py"]


_NOW = datetime(2026, 9, 25, 9, 0)


def _mrow(**over: Any) -> memory_repo.MemoryRow:
    from server.core.hashing import sha256_value

    base: dict[str, Any] = {
        "memory_id": "51c3cdf5-7ea2-4b79-9d34-a6b5d7a9a2b2",
        "org": "test",
        "namespace": "personal",
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "rules/join/bucket_count",
        "memory_type": "semantic",
        "value": "old rule",
        "confidence": 1.0,
        "version": 100,
        "pinned": False,
        "created_at": _NOW,
        "expires_at": None,
        "entities": [],
        "content_sha256": sha256_value("old rule"),
        "files": ["src/Interpreters/GraceHashJoin.cpp"],
    }
    base.update(over)
    return memory_repo.MemoryRow(**base)


def test_version_row_builders_carry_files() -> None:
    existing = _mrow()
    assert memory_repo.build_memory_version_row(existing, version=2)["files"] == [
        "src/Interpreters/GraceHashJoin.cpp"
    ]
    assert memory_repo.build_memory_version_row(existing, files=["b.py"])["files"] == ["b.py"]
    assert memory_repo.build_embedding_row(files=["src/a.cpp"])["files"] == ["src/a.cpp"]
    assert memory_repo.build_embedding_row()["files"] == []


class _CH:
    def __init__(self, existing=None) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.heads = {}
        if existing is not None:
            row = memory_repo.build_memory_version_row(existing)
            self.heads[memory_repo.identity_key(row)] = row

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))
        if table == "loom.memory":
            self.heads.update((memory_repo.identity_key(r), dict(r)) for r in rows)

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return None

    async def query_all(self, sql, params=None) -> list[dict[str, Any]]:
        if "FROM loom.memory FINAL" in sql:
            keys = set((params or {}).get("keys", self.heads))
            return [r for key, r in self.heads.items() if key in keys]
        return []

    async def execute(self, *_: Any, **__: Any) -> None:
        return None

    def rows(self, table: str) -> list[dict[str, Any]]:
        return [r for t, rs in self.inserts if t == table for r in rs]


def _wire(monkeypatch: pytest.MonkeyPatch, existing: memory_repo.MemoryRow | None) -> _CH:
    """memory.set against a fake store."""
    import server.memory.app.blacklist_guard as _bl
    import server.memory.app.conflicts as _cf
    from server.memory.app import handlers as mem_handlers
    from server.memory.app import restore as _restore_mod
    from server.memory.app import stack as _stack_mod

    ch = _CH(existing)
    monkeypatch.setattr(mem_handlers, "get_client", lambda: ch)
    monkeypatch.setattr(_stack_mod, "get_client", lambda: ch)
    monkeypatch.setattr(_restore_mod, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.write.get_client", mem_handlers.get_client)
    monkeypatch.setattr("server.memory.app.update.get_client", mem_handlers.get_client)
    monkeypatch.setattr("server.memory.app.lock.get_client", lambda: ch)

    async def _existing(*_: Any, **__: Any) -> memory_repo.MemoryRow | None:
        return existing

    monkeypatch.setattr("server.memory.store.get_by_key", _existing)
    monkeypatch.setattr("server.memory.store.get_by_id", _existing)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(_bl, "get_client", lambda: ch, raising=False)
    monkeypatch.setattr(_cf, "get_client", lambda: ch, raising=False)
    return ch


def _set(value: Any, **kw: Any) -> MemorySetInput:
    return MemorySetInput(
        org="test",
        namespace="personal",
        agent="claude-code",
        memory_key="rules/join/bucket_count",
        value=value,
        classify=False,
        **kw,
    )


@pytest.mark.asyncio
async def test_memory_set_stores_explicit_files_on_both_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import write as write_mod

    ch = _wire(monkeypatch, None)
    await write_mod.handle_memory_set(
        _set("Run the join benchmark first.", files=["./src/Interpreters/GraceHashJoin.cpp"])
    )
    assert ch.rows("loom.memory")[0]["files"] == ["src/Interpreters/GraceHashJoin.cpp"]
    assert ch.rows("loom.memory_embeddings")[0]["files"] == ["src/Interpreters/GraceHashJoin.cpp"]


@pytest.mark.asyncio
async def test_memory_set_detects_files_from_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import write as write_mod

    ch = _wire(monkeypatch, None)
    await write_mod.handle_memory_set(
        _set(
            "Don't change the default bucket count in GraceHashJoin.cpp without the join benchmark."
        )
    )
    assert ch.rows("loom.memory")[0]["files"] == ["GraceHashJoin.cpp"]
    assert ch.rows("loom.memory_embeddings")[0]["files"] == ["GraceHashJoin.cpp"]


@pytest.mark.asyncio
async def test_an_update_keeps_the_old_files(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import write as write_mod

    ch = _wire(monkeypatch, _mrow())
    await write_mod.handle_memory_set(_set("Run the join benchmark before any change."))
    assert ch.rows("loom.memory")[0]["files"] == ["src/Interpreters/GraceHashJoin.cpp"]


# --- memory.for_file: extra_namespaces ----------------------------------------

_NOWFF = datetime(2026, 9, 25, 12, 0)


class _NsCH:
    """Answers each namespace's query with its own rows; records the calls."""

    def __init__(self, by_ns: dict[str, list[dict[str, Any]]], fail: set[str] | None = None):
        self.by_ns = by_ns
        self.fail = fail or set()
        self.calls: list[dict[str, Any]] = []
        self.sql = ""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        p = dict(params or {})
        self.sql = sql
        self.calls.append(p)
        if p["ns"] in self.fail:
            raise RuntimeError("boom")
        return [dict(r) for r in self.by_ns.get(p["ns"], [])]


def _row(key: str, value: str, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "memory_key": key,
        "memory_type": "semantic",
        "value": value,
        "tags": [],
        "confidence": 0.9,
        "pinned": 0,
        "status_text": "active",
        "agent": "claude-code",
        "updated_at": datetime(2026, 9, 25, 9, 0),
        "matched_files": ["src/a.cpp"],
        "actor": "human:alice",
        "memory_id": f"id-{key}",
        "conflict_with": [],
    }
    base.update(over)
    return base


def _allow(readable: set[str]):
    async def fake(org: str, ns: str, role: Any = None) -> bool:
        return ns in readable

    return fake


@pytest.fixture
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    real = mff.render_block

    def _render(*a: Any, **kw: Any):
        kw.setdefault("now", _NOWFF)
        return real(*a, **kw)

    monkeypatch.setattr(mff, "render_block", _render)


@pytest.mark.asyncio
async def test_extra_namespace_rows_merge_constraint_first_with_author_and_age(
    monkeypatch: pytest.MonkeyPatch,
    fixed_now: None,
) -> None:
    from server.auth import authz

    ch = _NsCH(
        {
            "jdoe": [
                _row("my_note", "I prefer small diffs here.", actor="human:jdoe"),
                _row("shared", "same key, mine", actor="human:jdoe"),
            ],
            "code-clickhouse": [
                _row(
                    "rules/join/bucket_count",
                    "Don't change the default bucket count without the join benchmark.",
                    tags=["constraint"],
                    confidence=0.5,
                    updated_at=datetime(2026, 9, 22, 11, 0),
                ),
                _row("shared", "same key, team", actor="process:sa:bob"),
            ],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-clickhouse"}))
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(
            org="clickhouse",
            namespace="jdoe",
            path="src/a.cpp",
            tags=["repo:x"],
            extra_namespaces=["code-clickhouse", "jdoe"],
        )
    )
    # one query per namespace; the tag filter rides the caller's only
    assert [c["ns"] for c in ch.calls] == ["jdoe", "code-clickhouse"]
    assert ch.calls[0]["tags"] == ["repo:x"] and ch.calls[1]["tags"] == []
    assert "actor" in ch.sql and "conflict_with" in ch.sql
    keys = [(h.namespace, h.memory_key) for h in out.hits]
    assert keys[0] == ("code-clickhouse", "rules/join/bucket_count")  # constraint first
    # dedupe is by (namespace, key): the same key in two namespaces is two rows
    assert ("jdoe", "shared") in keys and ("code-clickhouse", "shared") in keys
    assert out.total == 4
    assert out.hits[0].actor == "human:alice" and out.hits[0].namespace == "code-clickhouse"
    lines = out.rendered.splitlines()
    assert lines[1] == (
        "- Team rule (by alice, 3 days ago) [constraint]: Don't change the default bucket "
        "count without the join benchmark. [id: rules/join/bucket_count]"
    )
    assert "- Team rule (by sa:bob, 3 hours ago): same key, team [id: shared]" in lines
    # a personal rule renders as before: no label, no author
    assert "- my_note: I prefer small diffs here." in lines
    assert "- shared: same key, mine" in lines
    # the removal footer, once, naming the code namespace
    assert lines[-1].startswith(
        '- A team rule wrong or outdated? memory.delete(namespace="code-clickhouse", memory_key=<id>)'
    )
    assert sum("memory.delete" in ln for ln in lines) == 1


@pytest.mark.asyncio
async def test_no_team_rules_no_footer(monkeypatch: pytest.MonkeyPatch, fixed_now: None) -> None:
    ch = _NsCH({"jdoe": [_row("mine", "v")]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(org="o", namespace="jdoe", path="src/a.cpp")
    )
    assert out.rendered == "Loom: 1 memory anchored to src/a.cpp — read before editing:\n- mine: v"


@pytest.mark.asyncio
async def test_a_newer_conflicting_rule_is_shown_above_the_older_one(
    monkeypatch: pytest.MonkeyPatch,
    fixed_now: None,
) -> None:
    """Reuses the conflict check's cross-link (`conflict_with`): the newer
    of two linked rules goes directly above the older, labelled."""
    from server.auth import authz

    old = _row(
        "rules/join/buckets_v1",
        "Keep 32 buckets.",
        tags=["constraint"],
        confidence=1.0,
        updated_at=datetime(2026, 9, 20, 12, 0),
        memory_id="u-old",
        status_text="conflicted",
    )
    other = _row(
        "rules/join/spill",
        "Spill path is tested by 02xxx.",
        tags=["constraint"],
        confidence=0.95,
        updated_at=datetime(2026, 9, 21, 12, 0),
        actor="human:carol",
    )
    new = _row(
        "rules/join/buckets_v2",
        "Keep 64 buckets since the 26.8 benchmark.",
        tags=["constraint"],
        confidence=0.6,
        updated_at=datetime(2026, 9, 25, 10, 0),
        actor="human:bob",
        memory_id="u-new",
        conflict_with=["u-old"],
        status_text="conflicted",
    )
    ch = _NsCH({"me": [], "code-clickhouse": [old, other, new]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-clickhouse"}))
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(
            org="o",
            namespace="me",
            path="src/a.cpp",
            extra_namespaces=["code-clickhouse"],
        )
    )
    assert [h.memory_key for h in out.hits] == [
        "rules/join/buckets_v2",
        "rules/join/buckets_v1",
        "rules/join/spill",
    ]
    assert out.hits[0].supersedes_key == "rules/join/buckets_v1"
    assert out.hits[0].supersedes == "alice"
    assert out.hits[0].supersedes_kind == "rule"
    assert out.rendered.splitlines()[1].startswith(
        "- Team rule (by bob, 2 hours ago; supersedes rule by alice) [constraint]: Keep 64"
    )


@pytest.mark.asyncio
async def test_a_rule_contradicting_an_older_tagged_decision_names_it_a_decision(
    monkeypatch: pytest.MonkeyPatch,
    fixed_now: None,
) -> None:
    from server.auth import authz

    # The conflict check links rows of one type, so the older is a rule tagged `decision`.
    old = _row(
        "design/join/buckets",
        json.dumps("Decided 32 buckets."),
        tags=["decision"],
        updated_at=datetime(2026, 9, 20, 12, 0),
        memory_id="u-old",
    )
    new = _row(
        "rules/join/buckets",
        json.dumps("Keep 64 buckets."),
        tags=["constraint"],
        updated_at=datetime(2026, 9, 25, 10, 0),
        actor="human:bob",
        memory_id="u-new",
        conflict_with=["u-old"],
    )
    monkeypatch.setattr(mff, "get_client", lambda: _NsCH({"me": [], "code-clickhouse": [old, new]}))
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-clickhouse"}))
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(
            org="o", namespace="me", path="src/a.cpp", extra_namespaces=["code-clickhouse"]
        )
    )
    assert [h.memory_key for h in out.hits] == ["rules/join/buckets", "design/join/buckets"]
    assert out.hits[0].supersedes_kind == "decision" and out.hits[1].supersedes_kind == ""
    assert out.rendered.splitlines()[1].startswith(
        "- Team rule (by bob, 2 hours ago; supersedes decision by alice) [constraint]: Keep 64"
    )


@pytest.mark.asyncio
async def test_a_superseded_team_row_leaves_the_block_with_its_superseder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import authz

    old = _row("rules/old", json.dumps("Keep 32."), updated_at=datetime(2026, 9, 20, 12, 0))
    new = _row(
        "rules/new",
        json.dumps("n" * 300),
        memory_id="u-new",
        conflict_with=["id-rules/old"],
        actor="human:bob",
    )
    monkeypatch.setattr(mff, "get_client", lambda: _NsCH({"me": [], "code-clickhouse": [old, new]}))
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-clickhouse"}))
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(
            org="o",
            namespace="me",
            path="src/a.cpp",
            token_budget=100,
            extra_namespaces=["code-clickhouse"],
        )
    )
    assert [h.memory_key for h in out.hits] == ["rules/new", "rules/old"]
    assert out.truncated is True and out.tokens_estimate <= 100
    assert "rules/new" not in out.rendered and "rules/old" not in out.rendered
    assert '- … 2 more; memory.for_file(path="src/a.cpp") lists them.' in out.rendered


@pytest.mark.asyncio
async def test_an_unreadable_or_failing_extra_namespace_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import authz

    ch = _NsCH(
        {"me": [_row("mine", "v")], "secret": [_row("leak", "x")], "broken": [_row("b", "x")]},
        fail={"broken"},
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"broken"}))
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(
            org="o",
            namespace="me",
            path="src/a.cpp",
            extra_namespaces=["secret", "broken"],
        )
    )
    assert "secret" not in [c["ns"] for c in ch.calls]  # never queried
    assert [h.memory_key for h in out.hits] == ["mine"]
    assert "Team rule" not in out.rendered


@pytest.mark.asyncio
async def test_merged_rows_keep_top_k_and_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import authz

    ch = _NsCH(
        {
            "me": [_row(f"m{i}", "x" * 200) for i in range(3)],
            "team": [_row(f"t{i}", "y" * 200, pinned=1) for i in range(3)],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"team"}))
    out = await mff.handle_memory_for_file(
        MemoryForFileInput(
            org="o",
            namespace="me",
            path="a.cpp",
            top_k=4,
            token_budget=150,
            extra_namespaces=["team"],
        )
    )
    assert out.total == 4
    assert [h.memory_key for h in out.hits][:3] == ["t0", "t1", "t2"]  # pinned before unpinned
    assert out.truncated is True and out.tokens_estimate <= 150
    assert "memory.delete" in out.rendered.splitlines()[-1]  # the footer survives the cut


_ME = "process:sa:ci"
_ME_BEFORE = "process:ci"  # another spelling of the caller's principal


class _OwnCH(_NsCH):
    """`_NsCH`, and the one statement over the caller's other namespaces: the rows of
    `nss` that one of `actors` wrote (every row when it names none), each with its
    namespace; with `linked`, those ids alone."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        from server.core.ch import statement_timeout_var

        p = dict(params or {})
        if "nss" not in p:
            return await super().query_all(sql, p)
        self.deadline = statement_timeout_var.get()
        self.calls.append(p)
        rows = [
            dict(r) | {"row_namespace": ns}
            for ns in p["nss"]
            for r in self.by_ns.get(ns, [])
            if p["any_actor"] or r["actor"] in p["actors"]
        ]
        if "linked" in p:
            return [r for r in rows if r["memory_id"] in p["linked"]]
        return [r for r in rows if r["matched_files"]]


def _fan_out(monkeypatch: pytest.MonkeyPatch, scope: str, others: list[str]) -> list[str | None]:
    """The deployment's default scope set to `scope`, the caller (`_ME`) holding the
    namespaces `others` beside the addressed one; returns the scopes the fan-out was
    asked with."""
    from server.auth import fanout
    from server.memory.app import provenance
    from server.memory.app.search import trace

    asked: list[str | None] = []

    async def fake(org: str, namespace: str, namespace_scope: str | None, **_: Any) -> fanout.Split:
        asked.append(namespace_scope)
        return fanout.Split([namespace, *others], [])

    async def spellings(org: str, me: str) -> list[str]:
        return [me, _ME_BEFORE]

    monkeypatch.setattr(fanout, "namespaces_to_search", fake)
    monkeypatch.setattr(type(mff.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": _ME)
    monkeypatch.setattr(trace, "reader_actors", spellings)
    monkeypatch.setattr(mff.settings, "memory_search_default_namespace_scope", scope)
    return asked


def _request(**over: Any) -> MemoryForFileInput:
    fields = {"org": "o", "namespace": "session", "path": "src/a.cpp", "tags": ["repo:x"]}
    return MemoryForFileInput(**(fields | over))


@pytest.mark.asyncio
async def test_all_mine_serves_the_rows_the_caller_wrote_in_their_other_namespaces(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    from server.auth import authz
    from server.observability.budget_shape import current_budget_shape, note_budget_shape

    ch = _OwnCH(
        {
            "session": [_row("mine", "A note of this session.", actor=_ME)],
            "records": [
                _row("lesson", "`run` retries on code 115.", actor=_ME_BEFORE),
                _row("theirs", "Another person's note on the file.", actor="human:bob"),
            ],
            "code-x": [_row("rule", "Keep the bucket count.", tags=["constraint"])],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-x"}))
    asked = _fan_out(monkeypatch, "all_mine", ["records", "code-x"])
    note_budget_shape("")
    out = await mff.handle_memory_for_file(
        _request(tags=["repo:x", "constraint"], extra_namespaces=[" code-x"])
    )
    assert asked == ["all_mine"] and current_budget_shape() == "own_namespaces"
    # one statement for the caller's other namespaces, whatever their number: by the
    # request's `repo:` tags alone, and without a namespace the request named
    own = [c for c in ch.calls if "nss" in c]
    assert ch.deadline == mff._OWN_ROWS_SECONDS  # the statements are bounded on the server too
    assert [(c["nss"], c["actors"], c["tags"]) for c in own] == [
        (["records"], [_ME, _ME_BEFORE], ["repo:x"])
    ]
    assert sorted(c["ns"] for c in ch.calls if "ns" in c) == ["code-x", "session"]
    # the request's own rows first, in their order; then the caller's row from elsewhere,
    # under any spelling of their principal. Another person's row there is a team's, and
    # is not read
    assert [(h.namespace, h.memory_key) for h in out.hits] == [
        ("code-x", "rule"),
        ("session", "mine"),
        ("records", "lesson"),
    ]
    lines = out.rendered.splitlines()
    assert lines[0].startswith("Loom: 3 memories anchored to src/a.cpp")
    assert lines[1].startswith("- Team rule (by alice, 3 hours ago) [constraint]: Keep the")
    assert lines[2] == "- mine: A note of this session."
    # a key alone reads the request's namespace, so the row says where it is
    assert lines[3] == '- lesson (namespace "records"): `run` retries on code 115.'
    # the removal footer is the team rule's, and names the team namespace alone
    assert 'memory.delete(namespace="code-x"' in lines[-1]
    assert sum("memory.delete" in ln for ln in lines) == 1
    assert [(p.namespace, p.memory_key) for p in out.printed] == [
        ("code-x", "rule"),
        ("session", "mine"),
        ("records", "lesson"),
    ]
    assert [p.line for p in out.printed] == lines[1:4]


@pytest.mark.asyncio
async def test_a_row_of_another_namespace_whose_postgres_head_is_redacted_is_not_served(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    ident = {"agent": "a", "user_id": "-", "session_id": "-", "version": 1}
    ch = _OwnCH(
        {
            "records": [
                _row("kept", "v", actor=_ME, **ident, content_sha256="h"),
                _row("redacted", "stale mirror text", actor=_ME, **ident, content_sha256="h"),
            ]
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        head = {"version": 1, "content_sha256": "h", "status": "active"}
        return {
            k: head
            | {
                "memory_id": f"id-{k[-1]}",
                "redacted_at": "2026-09-25" if k[-1] == "redacted" else None,
            }
            for k in keys
        }

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await mff.handle_memory_for_file(_request())
    assert [(h.namespace, h.memory_key) for h in out.hits] == [("records", "kept")]
    assert "stale mirror text" not in out.rendered


@pytest.mark.asyncio
async def test_a_row_behind_its_postgres_head_is_not_served_as_current(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """ClickHouse behind the head carries the old text and links: serving them under the
    newer revision would state a claim the head no longer holds, so the row waits."""
    ident = {"agent": "a", "user_id": "-", "session_id": "-"}
    ch = _OwnCH(
        {
            "records": [
                _row("kept", "v", actor=_ME, **ident, version=1, content_sha256="h"),
                _row("behind", "old text", actor=_ME, **ident, version=1, content_sha256="h"),
            ]
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        return {
            k: {"version": 2 if k[-1] == "behind" else 1, "content_sha256": "h"}
            | {"status": "active", "memory_id": f"id-{k[-1]}"}
            for k in keys
        }

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await mff.handle_memory_for_file(_request())
    assert [(h.namespace, h.memory_key) for h in out.hits] == [("records", "kept")]
    assert "old text" not in out.rendered


@pytest.mark.asyncio
async def test_a_failing_head_check_of_the_other_namespaces_leaves_the_requests_own_rows(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    ident = {"agent": "a", "user_id": "-", "session_id": "-", "version": 1}
    ch = _OwnCH(
        {
            "session": [_row("mine", "v", **ident, content_sha256="h")],
            "records": [_row("lesson", "v", actor=_ME, **ident, content_sha256="h")],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        if any(k[1] == "records" for k in keys):
            raise RuntimeError("postgres is down")
        head = {"version": 1, "content_sha256": "h", "status": "active", "memory_id": "id-mine"}
        return {k: head for k in keys}

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await mff.handle_memory_for_file(_request())
    assert [(h.namespace, h.memory_key) for h in out.hits] == [("session", "mine")]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_rows", [0, 1])
async def test_a_row_from_elsewhere_prints_capped_with_or_without_a_row_of_the_requests_own(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None, session_rows: int
) -> None:
    long = _row("design/x", json.dumps("d" * 7000), tags=["decision"], memory_type="decision")
    ch = _OwnCH(
        {
            "session": [_row("mine", "v")] * session_rows,
            "records": [_row("lesson", "v", actor=_ME), long | {"actor": _ME}],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    out = await mff.handle_memory_for_file(_request())
    lines = out.rendered.splitlines()
    # the header counts every row; no team heading, no removal footer
    assert (
        lines[0].startswith(f"Loom: {2 + session_rows} memories") and out.total == 2 + session_rows
    )
    assert '- lesson (namespace "records"): v' in lines
    # a decision of the caller's from elsewhere is one capped line that names where it is
    decision = next(ln for ln in lines if ln.startswith("- design/x"))
    assert (
        decision.startswith('- design/x (namespace "records") [decision]') and len(decision) < 320
    )
    assert not any("memory.delete" in ln or "Team rule" in ln for ln in lines)


@pytest.mark.asyncio
async def test_with_auth_off_every_row_of_the_other_namespaces_is_the_single_users(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.search import trace

    async def none(org: str, me: str) -> list[str]:
        return []

    ch = _OwnCH({"records": [_row("lesson", "v", actor="-")]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    monkeypatch.setattr(type(mff.settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(trace, "reader_actors", none)  # a call with no token
    out = await mff.handle_memory_for_file(_request())
    assert [(c["actors"], c["any_actor"]) for c in ch.calls if "nss" in c] == [([], 1)]
    assert [(h.namespace, h.memory_key) for h in out.hits] == [("records", "lesson")]


@pytest.mark.asyncio
async def test_with_auth_off_a_tokens_rows_are_still_its_principals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _OwnCH(
        {"records": [_row("lesson", "v", actor=_ME), _row("theirs", "w", actor="human:bob")]}
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    monkeypatch.setattr(type(mff.settings), "auth_actually_required", lambda self: False)
    out = await mff.handle_memory_for_file(_request())
    assert [(c["actors"], c["any_actor"]) for c in ch.calls if "nss" in c] == [
        ([_ME, _ME_BEFORE], 0)
    ]
    assert [(h.namespace, h.memory_key) for h in out.hits] == [("records", "lesson")]


@pytest.mark.asyncio
async def test_a_caller_with_no_principal_reads_no_other_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.search import trace

    async def none(org: str, me: str) -> list[str]:
        return []

    ch = _OwnCH({"records": [_row("lesson", "v", actor=_ME)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    monkeypatch.setattr(trace, "reader_actors", none)
    out = await mff.handle_memory_for_file(_request())
    assert out.total == 0 and not [c for c in ch.calls if "nss" in c]


@pytest.mark.asyncio
async def test_the_other_rows_take_only_the_places_top_k_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _OwnCH(
        {
            "session": [_row(f"s{i}", "x") for i in range(3)],
            "records": [
                _row(f"r{i}", "y", pinned=1, tags=["constraint"], actor=_ME) for i in range(4)
            ],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    out = await mff.handle_memory_for_file(_request(top_k=4))
    # every row the narrower read served is still served, however the others rank
    assert [h.memory_key for h in out.hits] == ["s0", "s1", "s2", "r0"]
    out = await mff.handle_memory_for_file(_request(top_k=3))
    assert [h.memory_key for h in out.hits] == ["s0", "s1", "s2"]


@pytest.mark.asyncio
async def test_the_other_rows_print_only_in_the_room_the_requests_rows_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = [_row(f"s{i}", "x" * 150) for i in range(4)]
    ch = _OwnCH({"session": own, "records": [_row("lesson", "y" * 40, actor=_ME)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "this", [])
    alone = await mff.handle_memory_for_file(_request(token_budget=180))
    assert not alone.truncated and alone.rendered.count("\n- s") == 4
    used = len(alone.rendered)
    _fan_out(monkeypatch, "all_mine", ["records"])
    # a budget the four rows fill: the fifth row has no room and costs none of them its
    # line. It is on no "… more" line: the call that line names would not list it, so
    # the header does not count it
    tight = await mff.handle_memory_for_file(_request(token_budget=(used + 3) // 4))
    assert [h.memory_key for h in tight.hits] == ["s0", "s1", "s2", "s3", "lesson"]
    assert tight.rendered.splitlines()[1:] == alone.rendered.splitlines()[1:]
    assert tight.rendered.splitlines()[0].startswith("Loom: 4 memories") and tight.truncated
    assert [(p.namespace, p.memory_key) for p in tight.printed] == [
        ("session", f"s{i}") for i in range(4)
    ]
    roomy = await mff.handle_memory_for_file(_request(token_budget=180 + 60))
    assert roomy.rendered.splitlines()[-1].startswith('- lesson (namespace "records"): yyy')
    assert not roomy.truncated


@pytest.mark.asyncio
async def test_a_newer_row_stays_above_the_older_one_it_contradicts_through_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _row("old", "retry on 115", actor=_ME, pinned=1, conflict_with=["id-new"])
    new = _row(
        "new",
        "never retry on 115: " + "the reason at length " * 7,
        actor=_ME,
        conflict_with=["id-old"],
        updated_at=datetime(2026, 9, 25, 10, 0),
    )
    ch = _OwnCH({"session": [_row("s0", "x" * 200)], "records": [old, new]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    out = await mff.handle_memory_for_file(_request(top_k=2))
    # one place left: the newer rule takes it, never the older one alone
    assert [h.memory_key for h in out.hits] == ["s0", "new"]
    # a budget with room for the older line and not the newer: neither prints
    small = await mff.handle_memory_for_file(_request(token_budget=100))
    assert [h.memory_key for h in small.hits] == ["s0", "new", "old"]
    printed = [ln.split(":", 1)[0] for ln in small.rendered.splitlines() if ln.startswith("- ")]
    assert printed == ["- s0"] and small.truncated
    roomy = await mff.handle_memory_for_file(_request(token_budget=400))
    printed = [ln.split(" ", 2)[1] for ln in roomy.rendered.splitlines() if ln.startswith("- ")]
    assert printed == ["s0:", "new", "old"]


@pytest.mark.asyncio
async def test_a_restored_copy_of_a_contradicting_pair_is_paired_in_its_own_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restored namespace keeps the ids: the caller's two namespaces hold the same older
    and newer row, and each newer row goes above the older one of its own namespace."""
    old = _row("old", "retry on 115", actor=_ME, pinned=1, conflict_with=["id-new"])
    new = _row(
        "new",
        "never retry on 115",
        actor=_ME,
        conflict_with=["id-old"],
        updated_at=datetime(2026, 9, 25, 10, 0),
    )
    ch = _OwnCH({"records": [old, new], "restored": [dict(old), dict(new)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records", "restored"])
    out = await mff.handle_memory_for_file(_request(token_budget=600))
    assert [(h.namespace, h.memory_key, h.supersedes_key) for h in out.hits] == [
        ("records", "new", "old"),
        ("records", "old", ""),
        ("restored", "new", "old"),
        ("restored", "old", ""),
    ]


def test_a_left_out_superseder_hides_the_older_row_of_its_own_namespace_alone() -> None:
    def hit(ns: str, key: str, value: str, **over: Any) -> dict[str, Any]:
        return _row(key, value, namespace=ns, own=True, **over)

    hits = [
        hit("records", "new", "never retry", supersedes_ids=["id-old"]),
        hit("restored", "new", "never retry: " + "the reason at length " * 9, memory_id="id-new")
        | {"supersedes_ids": ["id-old"]},
        hit("records", "old", "retry"),
        hit("restored", "old", "retry"),
    ]
    text, _, truncated = mff.render_block("src/a.cpp", hits, 60, home="session", now=_NOWFF)
    printed = [ln.split(":", 1)[0] for ln in text.splitlines() if ln.startswith("- ")]
    # the copy's newer row has no room, so its older row goes with it; the pair that
    # printed its newer row keeps the older one below it
    assert printed == ['- new (namespace "records")', '- old (namespace "records")']
    assert truncated


@pytest.mark.asyncio
async def test_a_request_that_names_no_repository_reads_no_other_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _OwnCH({"records": [_row("lesson", "about another repository's a.cpp", actor=_ME)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    asked = _fan_out(monkeypatch, "all_mine", ["records"])
    for tags in ([], ["project:testbed"]):
        out = await mff.handle_memory_for_file(_request(tags=tags))
        assert out.total == 0
    assert asked == [] and not [c for c in ch.calls if "nss" in c]


@pytest.mark.asyncio
async def test_a_row_of_another_own_namespace_reached_only_by_its_link_is_served(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    from server.memory.app import code_link_reads as app_reads
    from server.memory.store import code_links as store_links

    lesson = _row("lesson", "`run` retries on code 115.", matched_files=[], actor=_ME)
    asked_for: list[list[str]] = []

    async def links(
        org: str, trunks: list[str], paths: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        asked_for.append(list(kw["namespaces"]))
        if "records" not in kw["namespaces"]:
            return []
        return [
            {
                "memory_id": "id-lesson",
                "code_namespace": "code-x",
                "state": "changed",
                "anchored_commit": "0123456789abcdef",
            }
        ]

    async def current(org: str, held: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return held

    async def readable(org: str, nss: set[str]) -> set[str]:
        return set(nss)

    ch = _OwnCH({"records": [lesson]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(store_links, "for_paths", links)
    monkeypatch.setattr(app_reads, "current_links", current)
    monkeypatch.setattr(app_reads, "readable_namespaces", readable)
    monkeypatch.setattr(
        "server.code.app.memory_links.namespace_for_tags", lambda org, tags: "code-x"
    )
    _fan_out(monkeypatch, "all_mine", ["records"])
    out = await mff.handle_memory_for_file(_request())
    # the links of the caller's other namespaces are read, and the row comes with its state
    assert ["records"] in asked_for
    assert [(h.namespace, h.memory_key, h.code_state) for h in out.hits] == [
        ("records", "lesson", "changed")
    ]
    assert "code_state=changed rev=0123456789ab" in out.rendered.splitlines()[-1]


@pytest.mark.asyncio
async def test_the_shipped_scope_reads_the_addressed_namespace_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _OwnCH({"records": [_row("lesson", "v", actor=_ME)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    asked = _fan_out(monkeypatch, "this", ["records"])
    out = await mff.handle_memory_for_file(_request())
    assert asked == [] and [c.get("ns") for c in ch.calls] == ["session"]
    assert out.total == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raises", "slow"])
async def test_other_namespaces_that_fail_or_run_late_leave_the_requests_own_rows(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import asyncio

    from server.auth import fanout

    async def broken(*_: Any, **__: Any) -> fanout.Split:
        if failure == "slow":
            await asyncio.sleep(5)
        raise RuntimeError("the directory did not answer")

    ch = _OwnCH({"session": [_row("mine", "v")], "records": [_row("lesson", "v", actor=_ME)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(fanout, "namespaces_to_search", broken)
    monkeypatch.setattr(mff.settings, "memory_search_default_namespace_scope", "all_mine")
    monkeypatch.setattr(mff, "_OWN_ROWS_SECONDS", 0.05)
    out = await mff.handle_memory_for_file(_request())
    assert [h.memory_key for h in out.hits] == ["mine"]
    assert [c.get("ns") for c in ch.calls] == ["session"]


@pytest.mark.asyncio
async def test_a_listing_for_another_reader_reads_no_other_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _OwnCH({"records": [_row("lesson", "v", actor=_ME)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    asked = _fan_out(monkeypatch, "all_mine", ["records"])
    rows, _ = await mff.listing_rows(_request())
    assert rows == [] and asked == [] and [c.get("ns") for c in ch.calls] == ["session"]


# --- the namespaces the caller took up ---------------------------------------


class _TakenCH(_OwnCH):
    """`_OwnCH`, and the one statement over the taken-up namespaces: the rows of `nss`
    that name the file, each with its namespace. `broken` raises there and `slow` waits
    there; neither touches another statement."""

    broken = False
    slow = 0.0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        import asyncio

        from server.core.ch import statement_timeout_var

        p = dict(params or {})
        if "repo_tags" not in p:
            return await super().query_all(sql, p)
        self.taken_sql, self.taken_deadline = sql, statement_timeout_var.get()
        self.calls.append(p)
        if self.broken:
            raise RuntimeError("the taken-up read failed")
        if self.slow:
            await asyncio.sleep(self.slow)
        return [
            dict(r) | {"row_namespace": ns}
            for ns in p["nss"]
            for r in self.by_ns.get(ns, [])
            if r["matched_files"]
        ]


def _take_up(monkeypatch: pytest.MonkeyPatch, namespaces: list[str]) -> list[tuple[str, str]]:
    """The caller took up `namespaces`, in that order; returns the take-up reads made."""
    from server.identity.app import namespace_membership

    asked: list[tuple[str, str]] = []

    async def fake(org: str, home: str) -> list[str]:
        asked.append((org, home))
        return list(namespaces)

    monkeypatch.setattr(namespace_membership, "taken_up_memory_namespaces", fake)
    return asked


def _taken(ch: _NsCH) -> list[dict[str, Any]]:
    return [c for c in ch.calls if "repo_tags" in c]


def _noted() -> list[str]:
    """What the lookup noted in the request's `degraded`."""
    from server.observability import degradations

    return [note for note in degradations.current() if note.startswith("memory.for_file: ")]


def _team_rule(key: str = "rules/no-card-data", **over: Any) -> dict[str, Any]:
    fields = {"tags": ["constraint"], "actor": "human:lee", "updated_at": datetime(2026, 9, 22, 11)}
    value = over.pop("value", "Payments code never logs card data.")
    return _row(key, value, **(fields | over))


@pytest.mark.asyncio
async def test_eight_home_rules_do_not_hide_a_taken_up_rule(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when the taken-up rows compete inside `top_k`, or when the taken-up line is
    missing from a block whose budget the home rows fill."""
    home = [_row(f"note{i}", "A home note of this file. " * 8) for i in range(8)]
    ch = _TakenCH({"session": home, "team-pay": [_team_rule()]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _take_up(monkeypatch, ["team-pay"])
    out = await mff.handle_memory_for_file(_request(top_k=8, include_taken_up=True))
    assert out.total == 9 and len(out.hits) == 9
    assert [(h.namespace, h.memory_key) for h in out.hits][8] == ("team-pay", "rules/no-card-data")
    assert out.truncated is True  # the budget left home rows out, and never the team's
    assert (
        '- Team rule (namespace "team-pay", by lee, 3 days ago) [constraint]: Payments code '
        "never logs card data. [id: rules/no-card-data]"
    ) in out.rendered.splitlines()
    assert [c["nss"] for c in _taken(ch)] == [["team-pay"]]
    assert _taken(ch)[0]["lim"] == 8 and ch.taken_deadline == mff._TAKEN_UP_SECONDS
    assert "LIMIT {lim:UInt32} BY namespace" in ch.taken_sql


@pytest.mark.asyncio
async def test_the_other_rows_print_the_same_with_and_without_taken_up_rows(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when a taken-up row moves, cuts or leaves out a line of the other rows, or a
    closing line of theirs, in a block at the edge of its `token_budget`."""
    from server.auth import authz

    rows = {
        "session": [_row(f"note{i}", f"Home note {i}. " + "x" * 150) for i in range(5)],
        "code-x": [_row("rule", "Keep the bucket count.", tags=["constraint"])],
        "team-pay": [_team_rule(), _team_rule("rules/second", tags=[])],
    }
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-x"}))
    _take_up(monkeypatch, ["team-pay"])
    request = {"token_budget": 150, "extra_namespaces": ["code-x"]}
    answers = []
    for flag in (False, True):
        monkeypatch.setattr(mff, "get_client", lambda: _TakenCH(rows))
        answers.append(await mff.handle_memory_for_file(_request(include_taken_up=flag, **request)))
    plain, flagged = (a.rendered.splitlines() for a in answers)
    assert answers[0].truncated is True and answers[1].truncated is True
    more = next(i for i, line in enumerate(plain) if line.startswith("- … "))
    # The rows and the "… more" line as they were; the two taken-up lines between them.
    assert flagged[1:more] == plain[1:more] and flagged[more + 2 : -1] == plain[more:-1]
    assert [line.split(" (")[0] for line in flagged[more : more + 2]] == ["- Team rule"] * 2
    # The header counts the taken-up lines; the footer names where each team row is.
    assert plain[0].startswith("Loom: 6 memories") and flagged[0].startswith("Loom: 8 memories")
    assert 'memory.delete(namespace="code-x", memory_key=<id>)' in plain[-1]
    assert flagged[-1] == plain[-1].replace(
        'namespace="code-x"', 'namespace=<the namespace its line names, else "code-x">'
    )


@pytest.mark.asyncio
async def test_a_taken_up_line_names_its_namespace_and_author_and_is_capped(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when a taken-up constraint prints whole, on more than one line, or without
    its namespace, its author or its id."""
    long = _team_rule(value="Never log card data in this file.\n" + "y" * 2000)
    ch = _TakenCH({"team-pay": [long]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _take_up(monkeypatch, ["team-pay"])
    out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    [_, line, footer] = out.rendered.splitlines()
    head = '- Team rule (namespace "team-pay", by lee, 3 days ago) [constraint]: Never log card'
    assert line.startswith(head) and line.endswith("… [id: rules/no-card-data]")
    assert len(line) < len(head) + mff._LINE_CHARS + len(" [id: rules/no-card-data]")
    assert footer.startswith("- A team rule wrong or outdated? ")
    [printed] = out.printed
    assert (printed.namespace, printed.line, printed.binding) == ("team-pay", line, True)


@pytest.mark.asyncio
async def test_at_most_two_rows_of_each_taken_up_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a taken-up namespace gives more than two rows, when the rows are not
    its best two, or when the namespaces are not answered in the take-up order."""
    ch = _TakenCH(
        {
            "team-a": [_team_rule(f"a{i}", confidence=0.9 - i / 10) for i in range(4)],
            "team-b": [_team_rule("b0"), _team_rule("b0", agent="other"), _team_rule("b1")],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _take_up(monkeypatch, ["team-b", "team-a"])
    out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    # One row a key in a namespace, then two of each namespace.
    assert [(h.namespace, h.memory_key) for h in out.hits] == [
        ("team-b", "b0"),
        ("team-b", "b1"),
        ("team-a", "a0"),
        ("team-a", "a1"),
    ]
    assert out.total == 4 and out.namespaces_skipped == []


@pytest.mark.asyncio
async def test_the_first_three_taken_up_namespaces_are_read_and_the_rest_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fourth taken-up namespace is read, when a namespace the request reads
    by name takes one of the three places, or when the unread ones are not named."""
    from server.auth import authz

    taken = ["code-x", "t1", "session", "t2", "t3", "t4", "t5"]
    ch = _TakenCH({ns: [_team_rule()] for ns in taken})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-x"}))
    _take_up(monkeypatch, taken)
    out = await mff.handle_memory_for_file(
        _request(include_taken_up=True, extra_namespaces=[" code-x"])
    )
    assert [c["nss"] for c in _taken(ch)] == [["t1", "t2", "t3"]]
    assert out.namespaces_skipped == ["t4", "t5"]
    # The request's `repo:` tags say whose rows are read; its tag filter is not applied.
    assert (_taken(ch)[0]["repo_tags"], _taken(ch)[0]["tags"]) == (["repo:x"], [])
    assert [h.namespace for h in out.hits] == ["session", "code-x", "t1", "t2", "t3"]


def _printed_with(home: str, *rows: dict[str, Any]) -> list[str]:
    text, _, _ = mff.render_block("src/a.cpp", list(rows), 300, home=home, now=_NOWFF)
    return text.splitlines()


def test_the_footer_points_at_the_namespace_a_line_names() -> None:
    """Fails when the removal call names one namespace for a row that is in another."""
    extra = _row("rule", "Keep the bucket count.", namespace="code-x")
    taken = _team_rule(namespace="team-pay", taken_up=True)
    call = "- A team rule wrong or outdated? memory.delete(namespace={}, memory_key=<id>) "
    assert _printed_with("me", extra)[-1].startswith(call.format('"code-x"'))
    assert _printed_with("me", taken)[-1].startswith(call.format("<the namespace its line names>"))
    assert _printed_with("me", extra, taken)[-1].startswith(
        call.format('<the namespace its line names, else "code-x">')
    )
    # Its other words are chosen over the team rows of both kinds.
    decision = _team_rule("decisions/pci", namespace="team-pay", taken_up=True, tags=["decision"])
    both = _printed_with("me", extra, decision)
    assert both[-1].startswith("- A team rule or decision wrong or outdated? ")
    assert both[2].startswith('- Decision (namespace "team-pay", by lee, 3 days ago): Payments')


def test_a_block_of_taken_up_rows_alone_has_its_header() -> None:
    """Fails when a block that holds only taken-up rows is empty or has no header."""
    taken = [_team_rule(f"r{i}", namespace="team-pay", taken_up=True) for i in range(2)]
    shown: list[dict[str, Any]] = []
    text, tokens, truncated = mff.render_block(
        "src/a.cpp", taken, 50, home="me", now=_NOWFF, shown=shown
    )
    lines = text.splitlines()
    assert lines[0] == "Loom: 2 memories anchored to src/a.cpp — read before editing:"
    assert len(lines) == 4 and all(line.startswith("- Team rule (namespace") for line in lines[1:3])
    assert tokens == (len(text) + 3) // 4 and truncated is False
    assert [h["line"] for h in shown] == lines[1:3]


@pytest.mark.asyncio
async def test_a_taken_up_row_shows_no_code_state(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when a taken-up row is marked `unlinked`, or the block says what was
    compared for it: its links to code are not read."""
    said = "In src/a.cpp the charge path never logs card data."
    ch = _TakenCH({"session": [_row("mine", said)], "team-pay": [_team_rule(value=said)]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _take_up(monkeypatch, ["team-pay"])
    out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    mine, team = out.rendered.splitlines()[-3:-1]
    # The home row names the file with no link to its code, and says so; the team's does not.
    assert "code_state=unlinked" in mine and mine.startswith("- mine")
    assert team.startswith("- Team rule (namespace") and "code_state" not in team
    assert [h.code_state for h in out.hits] == ["", ""]


@pytest.mark.asyncio
async def test_a_narrowed_request_reads_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request narrowed to one user or session makes the take-up read or
    reads a taken-up namespace."""
    from server.identity.app import request_scope

    ch = _TakenCH({"session": [_row("mine", "v")], "team-pay": [_team_rule()]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    asked = _take_up(monkeypatch, ["team-pay"])
    monkeypatch.setattr(request_scope, "request_narrowed", lambda: True)
    out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    assert asked == [] and _taken(ch) == []
    assert [h.memory_key for h in out.hits] == ["mine"] and out.namespaces_skipped == []


@pytest.mark.asyncio
async def test_without_the_flag_no_take_up_read_is_made(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request without the flag makes the take-up read, reads a taken-up
    namespace or carries a taken-up row."""
    ch = _TakenCH({"session": [_row("mine", "v")], "team-pay": [_team_rule()]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    asked = _take_up(monkeypatch, ["team-pay"])
    out = await mff.handle_memory_for_file(_request())
    assert asked == [] and [c.get("ns") for c in ch.calls] == ["session"]
    assert [h.memory_key for h in out.hits] == ["mine"] and "Team rule" not in out.rendered


@pytest.mark.asyncio
async def test_a_failing_taken_up_read_is_dropped_and_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read of the taken-up namespaces loses the home rows or the
    rows of a named namespace, or when `degraded` does not say the taken-up rows are
    missing."""
    from server.auth import authz
    from server.observability import degradations

    ch = _TakenCH(
        {
            "session": [_row("mine", "v")],
            "code-x": [_row("rule", "Keep the bucket count.")],
            "team-pay": [_team_rule()],
        }
    )
    ch.broken = True
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"code-x"}))
    _take_up(monkeypatch, ["team-pay", "team-ops"])
    degradations.begin()
    out = await mff.handle_memory_for_file(
        _request(include_taken_up=True, extra_namespaces=["code-x"])
    )
    assert sorted(h.memory_key for h in out.hits) == ["mine", "rule"]
    assert [c["nss"] for c in _taken(ch)] == [["team-pay", "team-ops"]]  # one statement
    assert _noted() == ["memory.for_file: taken_up_dropped (RuntimeError)"]


@pytest.mark.asyncio
async def test_a_slow_taken_up_read_is_dropped_inside_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read of the taken-up namespaces that runs past its bound holds the
    answer, loses the home rows or is not reported."""
    import asyncio

    from server.observability import degradations

    ch = _TakenCH({"session": [_row("mine", "v")], "team-pay": [_team_rule()]})
    ch.slow = 30.0
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(mff, "_TAKEN_UP_SECONDS", 0.05)
    _take_up(monkeypatch, ["team-pay"])
    degradations.begin()
    async with asyncio.timeout(5):
        out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    assert [h.memory_key for h in out.hits] == ["mine"]
    assert ch.taken_deadline == 0.05  # the statement ends on ClickHouse at the same bound
    assert _noted() == ["memory.for_file: taken_up_dropped (TimeoutError)"]


@pytest.mark.asyncio
async def test_a_failed_take_up_read_answers_the_home_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a take-up read that raises fails the lookup, reads a namespace anyway
    or is not reported."""
    from server.identity.app import namespace_membership
    from server.observability import degradations

    async def broken(org: str, home: str) -> list[str]:
        raise RuntimeError("the grants did not answer")

    ch = _TakenCH({"session": [_row("mine", "v")], "team-pay": [_team_rule()]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(namespace_membership, "taken_up_memory_namespaces", broken)
    degradations.begin()
    out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    assert [h.memory_key for h in out.hits] == ["mine"] and _taken(ch) == []
    assert out.namespaces_skipped == []
    assert _noted() == ["memory.for_file: taken_up_unread (RuntimeError)"]


@pytest.mark.asyncio
async def test_a_row_the_caller_wrote_in_a_taken_up_namespace_is_read_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row the caller wrote in a taken-up namespace is answered twice, or as
    a team rule and not as the caller's own row, or when another writer's row of that
    namespace is lost with it."""
    ch = _TakenCH(
        {
            "records": [_row("lesson", "`run` retries on code 115.", actor=_ME)],
            "team-pay": [_team_rule(actor=_ME), _team_rule("rules/theirs", confidence=0.5)],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records", "team-pay"])
    _take_up(monkeypatch, ["team-pay"])
    out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    # The caller's other namespaces are read as without the flag, a taken-up one included.
    own = [c for c in ch.calls if "any_actor" in c]
    assert {tuple(c["nss"]) for c in own} == {("records", "team-pay")}
    assert [(h.namespace, h.memory_key) for h in out.hits] == [
        ("team-pay", "rules/no-card-data"),
        ("records", "lesson"),
        ("team-pay", "rules/theirs"),
    ]
    mine, lesson, theirs = out.rendered.splitlines()[1:4]
    assert mine.startswith('- rules/no-card-data (namespace "team-pay") [constraint]: Payments')
    assert lesson.startswith('- lesson (namespace "records"): ')
    assert theirs.startswith('- Team rule (namespace "team-pay", by lee, ')
    assert out.rendered.count("rules/no-card-data") == 1


@pytest.mark.asyncio
async def test_the_callers_own_rows_in_a_taken_up_namespace_print_the_same_with_the_flag(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when the flag takes a namespace of the caller out of the read of their own
    rows: a third row of it is lost, or its rows print as team rules and become binding."""
    mine = [_row(f"lesson{i}", f"Lesson {i} of this file.", actor=_ME) for i in range(3)]
    _fan_out(monkeypatch, "all_mine", ["records"])
    _take_up(monkeypatch, ["records"])
    answers = []
    for flag in (False, True):
        monkeypatch.setattr(mff, "get_client", lambda: _TakenCH({"records": mine}))
        answers.append(await mff.handle_memory_for_file(_request(include_taken_up=flag)))
    plain, flagged = answers
    assert [h.memory_key for h in plain.hits] == ["lesson0", "lesson1", "lesson2"]
    assert (
        plain.rendered.splitlines()[1] == '- lesson0 (namespace "records"): Lesson 0 of this file.'
    )
    assert flagged.hits == plain.hits and flagged.total == 3
    assert flagged.rendered == plain.rendered and flagged.truncated is plain.truncated
    assert flagged.printed == plain.printed
    assert [p.binding for p in flagged.printed] == [False, False, False]


def _pay_rule(key: str, hour: int, links: list[str], **over: Any) -> dict[str, Any]:
    """A rule of `team-pay` written at `hour`, cross-linked to the rules `links` name."""
    fields = {
        "conflict_with": [f"id-{k}" for k in links],
        "updated_at": datetime(2026, 9, 25, hour),
    }
    return _team_rule(key, value=over.pop("value", f"What {key} says."), **(fields | over))


async def _pay_answer(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], **request: Any):
    """`memory.for_file` with the flag for a caller who took up `team-pay`, which holds
    `rows` (newest first, as the statement answers them), beside four home rows."""
    home = [_row(f"note{i}", "A home note of this file. " * 8) for i in range(4)]
    ch = _TakenCH({"session": home, "team-pay": rows})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["team-pay"])
    _take_up(monkeypatch, ["team-pay"])
    out = await mff.handle_memory_for_file(_request(include_taken_up=True, **request))
    assert [h.memory_key for h in out.hits][:4] == [f"note{i}" for i in range(4)]
    lines = {p.memory_key: p.line for p in out.printed if p.namespace == "team-pay"}
    return out, lines


_TEAM_HEAD = '- Team rule (namespace "team-pay", by lee, '


@pytest.mark.asyncio
@pytest.mark.parametrize("token_budget", [50, 2000])
async def test_a_taken_up_rule_the_callers_row_supersedes_says_so_on_its_line(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None, token_budget: int
) -> None:
    """Fails when the block shows a superseded rule of a taken-up namespace as current: its
    line does not name the caller's newer row, which `token_budget` can leave out, or that
    row's hit and line do not say what it supersedes. The read of the caller's own rows
    never sees the older row, so only the dropped taken-up copy carried the pair."""
    value = "Never retry on code 115: " + "the reason at length " * 7 + "ends."
    new = _pay_rule("rules/new", 10, ["rules/old"], actor=_ME, value=value)
    old = _pay_rule("rules/old", 9, ["rules/new"], value="Retry on code 115.")
    out, lines = await _pay_answer(monkeypatch, [new, old], token_budget=token_budget)
    # Both reads select the caller's row: it is answered once, as their own row.
    tail = [(h.memory_key, h.supersedes_key, h.supersedes, h.supersedes_kind) for h in out.hits]
    assert tail[4:] == [("rules/new", "rules/old", "lee", "rule"), ("rules/old", "", "", "")]
    assert lines.pop("rules/old") == (
        f"{_TEAM_HEAD}3 hours ago; superseded by rules/new, by sa:ci) [constraint]: "
        "Retry on code 115. [id: rules/old]"
    )
    mine = f'- rules/new (namespace "team-pay") [constraint]: {value}'
    assert lines == ({"rules/new": mine} if token_budget == 2000 else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("token_budget", [50, 2000])
async def test_the_callers_older_row_stays_under_their_newer_one_beside_a_taken_up_rule(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None, token_budget: int
) -> None:
    """Fails when the caller's newer row, which supersedes their older row and another
    writer's rule, leaves the caller's rows: the older one then prints as current. Fails
    too when the other writer's rule does not name the row that supersedes it."""
    value = "Never retry on code 115: " + "the reason at length " * 7 + "ends."
    new = _pay_rule("rules/n", 11, ["rules/o", "rules/c"], actor=_ME, value=value)
    theirs = _pay_rule("rules/o", 10, ["rules/n"])
    first = _pay_rule("rules/c", 9, ["rules/n"], actor=_ME)
    out, lines = await _pay_answer(monkeypatch, [new, theirs, first], token_budget=token_budget)
    assert [(h.memory_key, h.supersedes_key) for h in out.hits][4:] == [
        ("rules/n", "rules/c"),
        ("rules/c", ""),
        ("rules/o", ""),
    ]
    assert lines.pop("rules/o") == (
        f"{_TEAM_HEAD}2 hours ago; superseded by rules/n, by sa:ci) [constraint]: "
        "What rules/o says. [id: rules/o]"
    )
    # With no room for the newer row, the caller's older row leaves the block with it.
    assert list(lines.items()) == (
        [
            (
                "rules/n",
                f'- rules/n (namespace "team-pay") [constraint]: {value}',
            ),
            ("rules/c", '- rules/c (namespace "team-pay") [constraint]: What rules/c says.'),
        ]
        if token_budget == 2000
        else []
    )


@pytest.mark.asyncio
async def test_the_callers_row_a_taken_up_rule_supersedes_says_so_on_its_line(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when the caller's row prints as current above the taken-up rule of another
    writer that supersedes it."""
    theirs = _pay_rule("rules/w", 10, ["rules/c"])
    mine = _pay_rule("rules/c", 9, ["rules/w"], actor=_ME)
    out, lines = await _pay_answer(monkeypatch, [theirs, mine], token_budget=2000)
    assert [(h.memory_key, h.supersedes_key, h.supersedes) for h in out.hits][4:] == [
        ("rules/c", "", ""),
        ("rules/w", "rules/c", "sa:ci"),
    ]
    assert lines == {
        "rules/c": '- rules/c (namespace "team-pay") [constraint] (superseded by rules/w): '
        "What rules/c says.",
        "rules/w": f"{_TEAM_HEAD}2 hours ago; supersedes rule by sa:ci) [constraint]: "
        "What rules/w says. [id: rules/w]",
    }


@pytest.mark.asyncio
async def test_a_chain_across_the_callers_rows_and_a_taken_up_rule_names_each_superseder(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when a row in the middle or at the end of a chain reads as current: the
    caller's newest row supersedes another writer's rule, which supersedes the caller's
    oldest row, and no pair of them is in one section of the block."""
    newest = _pay_rule("rules/a", 11, ["rules/b"], actor=_ME)
    theirs = _pay_rule("rules/b", 10, ["rules/a", "rules/c"])
    oldest = _pay_rule("rules/c", 9, ["rules/b"], actor=_ME)
    out, lines = await _pay_answer(monkeypatch, [newest, theirs, oldest], token_budget=2000)
    assert [(h.memory_key, h.supersedes_key, h.supersedes) for h in out.hits][4:] == [
        ("rules/a", "rules/b", "lee"),
        ("rules/c", "", ""),
        ("rules/b", "rules/c", "sa:ci"),
    ]
    assert lines == {
        "rules/a": '- rules/a (namespace "team-pay") [constraint]: What rules/a says.',
        "rules/c": '- rules/c (namespace "team-pay") [constraint] (superseded by rules/b): '
        "What rules/c says.",
        "rules/b": f"{_TEAM_HEAD}2 hours ago; supersedes rule by sa:ci; superseded by rules/a, "
        "by sa:ci) [constraint]: What rules/b says. [id: rules/b]",
    }


@pytest.mark.asyncio
async def test_a_taken_up_rule_names_the_callers_row_that_only_a_code_link_reaches(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when a pair is tied only where the taken-up read selects the caller's row
    too: this row's `files` do not name the file, so only the read of the caller's own
    rows reaches it, by its link to code in the file."""
    from server.memory.app import code_link_reads as app_reads
    from server.memory.store import code_links as store_links

    async def links(org: str, trunks: list[str], paths: list[str], **kw: Any) -> list[Any]:
        link = {"memory_id": "id-rules/new", "code_namespace": "code-x", "state": "changed"}
        return (
            [link | {"anchored_commit": "0123456789ab"}] if "team-pay" in kw["namespaces"] else []
        )

    async def current(org: str, held: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return held

    async def readable(org: str, nss: set[str]) -> set[str]:
        return set(nss)

    monkeypatch.setattr(store_links, "for_paths", links)
    monkeypatch.setattr(app_reads, "current_links", current)
    monkeypatch.setattr(app_reads, "readable_namespaces", readable)
    monkeypatch.setattr(
        "server.code.app.memory_links.namespace_for_tags", lambda org, tags: "code-x"
    )
    new = _pay_rule("rules/new", 10, ["rules/old"], actor=_ME, matched_files=[])
    old = _pay_rule("rules/old", 9, ["rules/new"])
    out, lines = await _pay_answer(monkeypatch, [new, old], token_budget=2000)
    assert [(h.memory_key, h.supersedes_key, h.code_state) for h in out.hits][4:] == [
        ("rules/new", "rules/old", "changed"),
        ("rules/old", "", ""),
    ]
    assert lines["rules/old"] == (
        f"{_TEAM_HEAD}3 hours ago; superseded by rules/new, by sa:ci) [constraint]: "
        "What rules/old says. [id: rules/old]"
    )


@pytest.mark.asyncio
async def test_the_callers_hit_names_no_rule_the_two_row_cap_left_out(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when the caller's row says it supersedes a taken-up rule the answer does not
    carry: the namespace's two rows are another writer's rule and the caller's row, and
    the older rule is its third."""
    top = _pay_rule("rules/top", 11, [])
    new = _pay_rule("rules/new", 10, ["rules/old"], actor=_ME)
    old = _pay_rule("rules/old", 9, ["rules/new"])
    out, lines = await _pay_answer(monkeypatch, [top, new, old], token_budget=2000)
    assert [(h.memory_key, h.supersedes_key, h.supersedes) for h in out.hits][4:] == [
        ("rules/new", "", ""),
        ("rules/top", "", ""),
    ]
    assert lines == {
        "rules/new": '- rules/new (namespace "team-pay") [constraint]: What rules/new says.',
        "rules/top": f"{_TEAM_HEAD}1 hour ago) [constraint]: What rules/top says. [id: rules/top]",
    }


def test_a_taken_up_line_stays_capped_with_the_row_that_supersedes_it() -> None:
    """Fails when the key of the row that supersedes a taken-up rule prints uncut."""
    new = _row("k" * 500, "never retry", namespace="team-pay", own=True, actor=_ME)
    old = _team_rule("rules/old", namespace="team-pay", taken_up=True, value="y" * 2000)
    printed = _printed_with("session", new | {"supersedes_ids": ["id-rules/old"]}, old)
    [line] = [ln for ln in printed if ln.endswith("[id: rules/old]")]
    head, _, rest = line.partition(") [constraint]: ")
    assert head.endswith("; superseded by " + "k" * (mff._NAMED_KEY_CHARS - 1) + "…, by sa:ci")
    assert len(rest) == mff._LINE_CHARS + len(" [id: rules/old]")


@pytest.mark.asyncio
async def test_a_failing_taken_up_read_leaves_the_callers_superseding_row_as_it_is(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when the caller's row that supersedes a taken-up rule changes its hit or its
    line though the taken-up rows are not read."""
    from server.observability import degradations

    new = _pay_rule("rules/new", 10, ["rules/old"], actor=_ME)
    old = _pay_rule("rules/old", 9, ["rules/new"])
    monkeypatch.setattr(_TakenCH, "broken", True)
    degradations.begin()
    out, lines = await _pay_answer(monkeypatch, [new, old], token_budget=2000)
    assert [(h.memory_key, h.supersedes_key) for h in out.hits][4:] == [("rules/new", "")]
    assert lines == {
        "rules/new": '- rules/new (namespace "team-pay") [constraint]: What rules/new says.'
    }
    assert _noted() == ["memory.for_file: taken_up_dropped (RuntimeError)"]


@pytest.mark.asyncio
async def test_a_pair_the_caller_wrote_in_a_taken_up_namespace_prints_the_same_with_the_flag(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Fails when the flag moves the newer row of a pair the caller wrote to a taken-up
    line: the read of their own rows pairs the two, and leaves them out together."""
    old = _row("old", "retry on 115", actor=_ME, conflict_with=["id-new"])
    later = datetime(2026, 9, 25, 10, 0)
    new = _row("new", "never retry", actor=_ME, conflict_with=["id-old"], updated_at=later)
    _fan_out(monkeypatch, "all_mine", ["records"])
    _take_up(monkeypatch, ["records"])
    answers = []
    for flag in (False, True):
        monkeypatch.setattr(mff, "get_client", lambda: _TakenCH({"records": [old, new]}))
        answers.append(await mff.handle_memory_for_file(_request(include_taken_up=flag)))
    plain, flagged = answers
    assert [(h.memory_key, h.supersedes_key) for h in plain.hits] == [("new", "old"), ("old", "")]
    assert flagged.hits == plain.hits and flagged.rendered == plain.rendered
    assert flagged.printed == plain.printed


@pytest.mark.asyncio
async def test_a_slow_take_up_read_answers_the_home_rows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a take-up read that does not answer holds the lookup, loses the home
    rows or is not reported, or when the cut at its bound is logged as a failure."""
    import asyncio
    import logging

    from server.identity.app import namespace_membership
    from server.observability import degradations

    async def slow(org: str, home: str) -> list[str]:
        await asyncio.sleep(30)
        return ["team-pay"]

    ch = _TakenCH({"session": [_row("mine", "v")], "team-pay": [_team_rule()]})
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(namespace_membership, "taken_up_memory_namespaces", slow)
    monkeypatch.setattr(mff, "_TAKEN_UP_SECONDS", 0.05)
    degradations.begin()
    with caplog.at_level(logging.DEBUG, logger=mff.log.name):
        async with asyncio.timeout(5):
            out = await mff.handle_memory_for_file(_request(include_taken_up=True))
    assert [h.memory_key for h in out.hits] == ["mine"] and _taken(ch) == []
    assert out.namespaces_skipped == []
    assert _noted() == ["memory.for_file: taken_up_unread (TimeoutError)"]
    # A bound the lookup sets for itself is not a failure: one debug line, as the file's
    # other bounds log.
    logged = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == mff.log.name]
    assert logged == [(logging.DEBUG, "memory.for_file: the take-up read ran past its bound")]


def test_extra_namespaces_is_bounded() -> None:
    with pytest.raises(ValueError):
        MemoryForFileInput(org="o", namespace="n", path="a", extra_namespaces=["a", "b", "c"])


def test_render_block_without_home_marks_nothing() -> None:
    text, _, _ = mff.render_block(
        "x.py", [{"memory_key": "k", "value": "v", "tags": [], "namespace": "team"}], 300
    )
    assert "Team rule" not in text and "memory.delete" not in text


def test_age_rendering() -> None:
    now = datetime(2026, 9, 25, 12, 0)
    assert mff._age(datetime(2026, 9, 25, 11, 59, 30), now) == "just now"
    assert mff._age(datetime(2026, 9, 25, 11, 0), now) == "1 hour ago"
    assert mff._age(datetime(2026, 9, 24, 12, 0), now) == "1 day ago"
    assert mff._age(datetime(2026, 9, 25, 11, 55), now) == "5 minutes ago"
    assert mff._age(None, now) == ""


# --- code.repos: primary_namespace --------------------------------------------


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch):
    """code.repos over a fake plane."""
    import server.auth.authz as authz
    import server.code.domain.index.repos as repos
    import server.identity.app.namespace_classification as nc
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.app import index_status
    from server.code.app import repos as repos_mod
    from server.operations.base import Role

    def _cfg(ns: str, repo: str, branch: str) -> Any:
        return repo_config(
            org="clickhouse",
            namespace=ns,
            repo=repo,
            git_branch=branch,
            classification="standard",
            org_readable=True,
        )

    entries = [
        _cfg("code-clickhouse-26-8", "ClickHouse/ClickHouse", "26.8"),
        _cfg("code-clickhouse", "ClickHouse/ClickHouse", "master"),
        _cfg("code-example-private", "ClickHouse/example-private", "master"),
        _cfg("code-loom", "ClickHouse/loom", "main"),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(index_status, "require_code_intel", lambda: None)

    async def _refresh() -> None:
        return None

    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _refresh)

    async def _status(cfg: Any) -> Any:
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=0.0,
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)
    index_status.reset_repo_status_cache()

    async def _allow(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(authz, "check_authorized", _allow)

    async def _state(auth: Any) -> Any:
        return repos_mod._DirectoryState({}, {}, {}, {}, None)

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    nc.reset()
    set_current_auth(
        AuthInfo(
            subject="sa:x",
            org="clickhouse",
            namespaces=("jdoe",),
            roles=(Role.VIEWER,),
            is_service_account=True,
        )
    )
    yield repos_mod
    nc.reset()
    set_current_auth(None)


@pytest.mark.asyncio
async def test_code_repos_rows_name_the_repositorys_primary_namespace(
    plane: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_repos import CodeReposInput
    from server.code.app import pr_decisions_state
    from server.code.domain import pr_decisions

    async def undecided(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        return {("clickhouse", "code-loom"): 2}

    async def uncapped(org: str, ns: str, **kw: Any) -> Any:
        return SimpleNamespace(cap_source="uncapped")

    monkeypatch.setattr(plane.code_plane_reads, "undecided_pr_decisions", undecided)
    monkeypatch.setattr(pr_decisions_state, "budget_snapshot", uncapped)
    monkeypatch.setattr(pr_decisions_state, "model_ok", lambda: True)

    out = await plane.handle_code_repos(CodeReposInput(org="clickhouse"))
    got = {r.namespace: r.primary_namespace for r in out.repos}
    assert got == {
        "code-clickhouse-26-8": "code-clickhouse",  # a release branch reads its trunk's rules
        "code-clickhouse": "code-clickhouse",
        "code-example-private": "code-example-private",  # never the public repo's
        "code-loom": "code-loom",
    }
    # projectable like every other field
    out = await plane.handle_code_repos(
        CodeReposInput(org="clickhouse", repo="ClickHouse/loom", fields=["primary_namespace"])
    )
    assert out.repos[0].model_dump() == {
        "namespace": "code-loom",
        "primary_namespace": "code-loom",
        "tier_health": [],  # always returned
        "groups": [],  # always returned
        "default_branch": "",  # always returned
        "documents": {  # always returned; the option was never set
            "enabled": False,
            "paths": ["**/*.md"],
            "link_template": "",
            "namespace": "code-loom",
            "collection": "",
            "link_strip_prefix": "",
            "link_extension": "keep",
            "link_index_names": [],
            "path_tag_segments": 0,
            "unavailable": "",
            "leaving": False,
            "count": 0,
            "head": "",
            "left_out": 0,
            "auto_anchors": True,
            "auto_anchor_exclude": list(DEFAULT_AUTO_ANCHOR_EXCLUDE),
            "body_marks": "demote",
            "repo_id": "",  # the fixture's entry has no remote to take an id from
            "can_enable": True,  # a server with auth off admits everyone
            "notice": "",  # with no repo_id the option cannot be turned on
            "enable_effects": mark_notes.documents_enable_effects("code-loom"),
        },
        "pr_decisions": {  # always returned; a maintainer's rows carry the switches
            "namespace": "code-loom",
            "offers": True,
            "read_back": False,
            "read_back_since": "",
            "effects": {
                "offers": pr_decisions.offers_sentence("ClickHouse/loom", "github"),
                "read_back": pr_decisions.read_back_sentence(
                    "ClickHouse/loom", per_day=200, capped=False
                ),
            },
            # PR history is off by default, and the fixture's entry was never indexed
            "inactive_because": ["pr_history_off", "awaiting_first_index"],
            "inactive_lines": [
                pr_decisions.cause_line("pr_history_off", "github.com"),
                pr_decisions.cause_line("awaiting_first_index", "github.com"),
            ],
            "undecided": 2,
            "set_at": "",  # the switches were never set
        },
    }


def test_code_repos_row_field_defaults_empty() -> None:
    from server.code.api.models_repos import CodeRepoSummary

    assert CodeRepoSummary.model_fields["primary_namespace"].default == ""
