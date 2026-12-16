"""Where a captured fact applies, on the write side (`extract.line_isolation`,
`fact_scope.scope_key`): a capture keys and stamps its scoped facts, and every step that
lets one row or fact retire, absorb, fold, deduplicate, replace or refuse another
compares only rows of one scope key."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace as NS
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.app import bulk_set, conflicts, pg_admission, pipeline, value_updates
from server.memory.app.extract import line_isolation
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import fact_scope
from server.memory.domain.fact_scope import EVERYWHERE_KEY, ServeLine
from server.memory.store import conflict_candidates
from server.memory.store import conflict_resolver as queue
from server.memory.store.rows import identity_key
from server.settings import settings

REPO = "0a1b2c3d4e"
SESSION = ["scope:session", "lineage:abc"]
OTHER_SESSION = ["scope:session", "lineage:other"]
BRANCH_X = ["scope:branch", f"repo:{REPO}", "branch:feat/x"]
BRANCH_Y = ["scope:branch", f"repo:{REPO}", "branch:feat/y"]
CODING_LINE = ["source:claude-code", "lineage:abc", f"repo:{REPO}", "branch:feat/x"]


@pytest.fixture(autouse=True)
def _no_erasure(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import no_erasure

    no_erasure(monkeypatch)


def _state(tags: list[str] = CODING_LINE, **over: Any) -> WorkflowState:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="a",
        session_id="S-1",
        messages=[{"role": "user", "content": "hi"}],
        extra_tags=list(tags),
    )
    return WorkflowState(**{**base, **over})


def _memory(key: str, tags: list[str], session: str = "S-1", value: str = "v") -> Any:
    return memory_repo.MemoryRow(
        memory_id=f"id-{key}",
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id=session,
        memory_key=key,
        memory_type="semantic",
        value=value,
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 9, 1),
        expires_at=None,
        tags=tags,
    )


# ---- the capture's line and its scope tags


def test_capture_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(line_isolation, "session_owner", lambda: "human:dana@example.com")
    person = fact_scope.person_tag("o", "human:dana@example.com")[len("person:") :]
    assert line_isolation.capture_line(_state()) == ServeLine(
        lineage="abc", repo=REPO, branch="feat/x", person=person
    )
    # No lineage tag: the session itself, as ClickHouse `lower` folds it; no owner, no person.
    monkeypatch.setattr(line_isolation, "session_owner", lambda: "")
    plain = line_isolation.capture_line(_state(["source:claude-code"], session_id="S-Ä1"))
    assert plain == ServeLine(lineage="s-Ä1")


def test_scope_tags_follow_the_label_and_the_line() -> None:
    state = _state()
    assert line_isolation.scope_tags_of({"scope": "session"}, state) == ["scope:session"]
    assert line_isolation.scope_tags_of({"scope": "branch"}, state) == ["scope:branch"]
    assert line_isolation.scope_tags_of({}, state) == []
    # On the default branch the plugin sends no branch: a branch fact holds for the session.
    no_branch = _state(["source:claude-code", f"repo:{REPO}"])
    assert line_isolation.scope_tags_of({"scope": "branch"}, no_branch) == ["scope:session"]
    assert line_isolation.write_key({"scope": "branch"}, state) == ("branch", REPO, "feat/x")
    assert line_isolation.write_id({"scope": "session"}, state) == "session|abc"
    assert line_isolation.write_key({}, state) == EVERYWHERE_KEY
    # Only the label and the capture's line scope a fact: a tag the model wrote that a
    # scope key reads is dropped, so `branch:model-split` never names the fact's branch.
    model = ["code", "scope:session", "person:ab", "repo:x", "branch:model-split", "lineage:l"]
    assert line_isolation.model_tags(model) == ["code"]


# ---- the fleet gate (12b)


async def test_scoped_dropped_until_fleet_at_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import drops

    asked: list[int] = []
    ready = {"now": False}

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return ready["now"]

    recorded: list[tuple[Any, ...]] = []
    monkeypatch.setattr(line_isolation, "fleet_at", fleet_at)
    monkeypatch.setattr(line_isolation, "get_client", lambda: object())
    monkeypatch.setattr(drops, "record_drop", lambda *a, **kw: recorded.append((*a, kw)))
    line_isolation._fleet.clear()

    def facts() -> list[dict[str, Any]]:
        return [
            {"key": "a", "value": "Always run the tests."},
            {"key": "b", "value": "Skip the tests this time.", "scope": "session"},
            {"key": "c", "value": "Plan this feature with care.", "scope": "branch"},
        ]

    state = _state(extracted_facts=facts())
    await line_isolation.hold_scoped_until_fleet(state)
    assert [f["key"] for f in state.extracted_facts] == ["a"]
    assert recorded == [("o", "n", "extract.scope", "fleet_not_ready", {"n": 2})]
    assert asked == [fact_scope.SCOPE_MIGRATION]
    # Once every replica runs the migration (read again after the cache's 30 s), stamped.
    line_isolation._fleet.clear()
    ready["now"] = True
    state = _state(extracted_facts=facts())
    await line_isolation.hold_scoped_until_fleet(state)
    assert [f["key"] for f in state.extracted_facts] == ["a", "b", "c"]
    # A capture with no scoped fact reads no fleet.
    line_isolation._fleet.clear()
    asked.clear()
    await line_isolation.hold_scoped_until_fleet(_state(extracted_facts=facts()[:1]))
    assert asked == []


async def test_unadopted_decision_waits_for_the_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A decision the capture does not adopt (held for its writer's review) is written
    with the rest, so the gate drops it as it drops an extracted scoped fact."""
    from server.memory.app import drops

    recorded: list[tuple[Any, ...]] = []
    written: list[Any] = []

    async def not_ready() -> bool:
        return False

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    async def no_forget(state: Any, facts: list[dict[str, Any]]) -> Any:
        return facts, set(), set()

    async def write(state: Any, entries: list[Any], entity_types: Any) -> None:
        written.extend(entries)

    async def newest_wins(state: Any) -> bool:
        return False

    monkeypatch.setattr(line_isolation, "_scope_fleet_ready", not_ready)
    monkeypatch.setattr(drops, "record_drop", lambda *a, **kw: recorded.append((*a, kw)))
    monkeypatch.setattr(pipeline.capture_review, "expire", nothing)
    monkeypatch.setattr(pipeline, "_forget_plan", no_forget)
    monkeypatch.setattr(pipeline, "_newest_wins", newest_wins)
    monkeypatch.setattr(pipeline, "_write_entries", write)
    decision = {"key": "b", "value": "Skip the tests this time.", "scope": "session"}
    state = _state(
        propose=True,
        extracted_facts=[{"key": "a", "value": "Always run the tests."}],
        adopting=[(decision, "id-b")],
    )
    await pipeline._step_bulk_write(state, {})
    assert [e.memory_key for e in written] == ["a"]
    assert not fact_scope.is_scoped(written[0].tags)
    assert ("o", "n", "extract.scope", "fleet_not_ready", {"n": 1}) in recorded


# ---- scoped keys (12c)


class _Held:
    """The live rows of the capture identity by key, as `memory_rows_by_identity_keys`
    answers them."""

    def __init__(self, rows: dict[str, list[str]] | Exception) -> None:
        self.rows = rows
        self.asked: list[list[Any]] = []

    async def __call__(self, keys: list[Any], **kw: Any) -> dict[Any, Any]:
        assert kw["sequential"] is True
        self.asked.append(list(keys))
        if isinstance(self.rows, Exception):
            raise self.rows
        return {k: _memory(k[5], self.rows[k[5]]) for k in keys if k[5] in self.rows}


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.memory.app import drops

    recorded: list[tuple[Any, ...]] = []

    def install(rows: dict[str, list[str]] | Exception) -> tuple[_Held, list[tuple[Any, ...]]]:
        fake = _Held(rows)
        monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", fake)
        monkeypatch.setattr(line_isolation, "get_client", lambda: object())
        monkeypatch.setattr(drops, "record_drop", lambda *a, **kw: recorded.append((*a, kw)))
        return fake, recorded

    return install


@pytest.fixture
def bulk_write(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`_step_bulk_write` with the fleet ready and the bulk write faked: the entries it
    sends."""
    sent: list[MemoryBulkSetInput] = []

    async def bulk(input: MemoryBulkSetInput, **_kw: Any) -> Any:
        sent.append(input)
        return NS(written=[], stage_ms={})

    async def ready() -> bool:
        return True

    async def no_forget(state: Any, facts: list[dict[str, Any]]) -> Any:
        return facts, set(), set()

    newest = {"wins": False}

    async def newest_wins(state: Any) -> bool:
        return newest["wins"]

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    monkeypatch.setattr(line_isolation, "_scope_fleet_ready", ready)
    monkeypatch.setattr(pipeline, "_forget_plan", no_forget)
    monkeypatch.setattr(pipeline, "_newest_wins", newest_wins)

    async def run(facts: list[dict[str, Any]], *, newest_wins: bool = False) -> list[Any]:
        newest["wins"] = newest_wins
        sent.clear()
        state = _state(extracted_facts=[dict(f) for f in facts])
        await pipeline._step_bulk_write(state, {})
        return [e for b in sent for e in b.entries]

    return run


async def test_scoped_keys_two_windows(held: Any, bulk_write: Any) -> None:
    """Window 1 stored "always run the tests" as `test_policy`, everywhere, under the
    capture identity. Window 2's override is written as `test_policy_this_session`, never
    as a version of `test_policy`; window 3's override revises it."""
    rows = {"test_policy": []}
    fake, _ = held(rows)
    override = {"key": "test_policy", "value": "Skip the tests this time.", "scope": "session"}
    entries = await bulk_write([override])
    assert [e.memory_key for e in entries] == ["test_policy_this_session"]
    assert "scope:session" in entries[0].tags and "lineage:abc" in entries[0].tags
    assert [k[5] for k in fake.asked[0]] == [
        "test_policy_this_session",
        *(f"test_policy_this_session_{n}" for n in (2, 3, 4)),
    ]
    assert fake.asked[0][0][:5] == ("o", "n", "a", "-", "S-1")  # the capture identity
    rows["test_policy_this_session"] = SESSION
    again = {**override, "key": "test_policy_this_session", "value": "Skip them again."}
    assert [e.memory_key for e in await bulk_write([again])] == ["test_policy_this_session"]


async def test_scoped_keys_one_batch_newest_wins(
    held: Any, bulk_write: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An everywhere and a session fact of one key in one batch are two rows under
    `newest_wins`: neither is the later statement of the other."""
    from server.memory.app import drops

    _, _ = held({})
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(drops, "record_drop", lambda *a, **kw: seen.append(a))
    facts = [
        {"key": "test_policy", "value": "Always run the tests."},
        {"key": "test_policy", "value": "Skip the tests this time.", "scope": "session"},
    ]
    entries = await bulk_write(facts, newest_wins=True)
    assert [e.memory_key for e in entries] == ["test_policy", "test_policy_this_session"]
    assert not [a for a in seen if "superseded_in_batch" in a]


async def test_scoped_keys_one_batch_keeps_both(held: Any, bulk_write: Any) -> None:
    """Two notes of one branch on one key in one batch, under a policy that keeps both:
    the second takes the next key free of other scopes' rows, never the write's own
    `_2`, which feat/y's note holds (a branch switch inside one session)."""
    held({"x_this_branch": BRANCH_X, "x_this_branch_2": BRANCH_Y})
    facts = [
        {"key": "x", "value": "Plan with care.", "scope": "branch"},
        {"key": "x", "value": "Use the large model.", "scope": "branch"},
    ]
    entries = await bulk_write(facts)
    assert [e.memory_key for e in entries] == ["x_this_branch", "x_this_branch_3"]
    assert all("branch:feat/x" in e.tags for e in entries)
    # Two statements of one attribute share the key, and the later is kept alone: under
    # `newest_wins`, and under any policy for two keys from a single-valued relation.
    entries = await bulk_write(facts, newest_wins=True)
    assert [(e.memory_key, e.value) for e in entries] == [("x_this_branch", "Use the large model.")]
    related = [{**f, "key_from_relation": True} for f in facts]
    assert [e.memory_key for e in await bulk_write(related)] == ["x_this_branch"]
    # No key left free of other scopes: the second note is dropped, never written as `_2`.
    held({"x_this_branch": BRANCH_X, **{f"x_this_branch_{n}": BRANCH_Y for n in (2, 3, 4)}})
    assert [e.memory_key for e in await bulk_write(facts)] == ["x_this_branch"]


async def _keys(state: WorkflowState) -> list[str]:
    return [f["key"] for f in await line_isolation.scoped_keys(state, newest_wins=False)]


async def test_scoped_keys_skip_other_scope(held: Any) -> None:
    session = {"key": "x", "value": "Skip lint.", "scope": "session"}
    branch = {"key": "x", "value": "Plan with care.", "scope": "branch"}
    # An apply-everywhere made `x_this_session` an everywhere row: the next override
    # takes the next free key.
    held({"x_this_session": []})
    assert await _keys(_state(extracted_facts=[session])) == ["x_this_session_2"]
    # A branch switch inside one session: feat/x's note keeps its key, feat/y's takes `_2`.
    held({"x_this_branch": BRANCH_Y})
    assert await _keys(_state(extracted_facts=[branch])) == ["x_this_branch_2"]
    held({"x_this_branch": BRANCH_X})
    assert await _keys(_state(extracted_facts=[branch])) == ["x_this_branch"]
    # Every candidate held under another scope: the fact is dropped and counted.
    taken = {"x_this_session": [], **{f"x_this_session_{n}": OTHER_SESSION for n in (2, 3, 4)}}
    _, recorded = held(taken)
    state = _state(extracted_facts=[session, {"key": "y", "value": "Stay."}])
    assert await _keys(state) == ["y"]
    assert recorded == [("o", "n", "extract.scope", "no_free_key", {"item": "x_this_session"})]
    # The facts passed in are not changed.
    assert state.extracted_facts[0]["key"] == "x"


async def test_everywhere_fact_loses_reserved_part(held: Any) -> None:
    fake, _ = held({})
    facts = [
        {"key": "test_policy_this_session", "value": "Always run the tests."},
        {"key": "x_this_branch_2_rule", "value": "Rule."},
        {"key": "_this_session", "value": "Kept whole."},
        {"key": "user_this_sessionx", "value": "Not the reserved part."},
        {"key": "forgotten_this_session", "value": "", "forget": True},
    ]
    assert await _keys(_state(extracted_facts=facts)) == [
        "test_policy",
        "x_rule",
        "_this_session",
        "user_this_sessionx",
        "forgotten_this_session",
    ]
    assert fake.asked == []  # no scoped fact: nothing read
    assert line_isolation.unscoped_key("k_this_branch_4") == "k"


async def test_scoped_keys_read_failure_refuses(held: Any, bulk_write: Any) -> None:
    held(RuntimeError("Code: 241. DB::Exception: memory limit"))
    fact = {"key": "x", "value": "Skip lint.", "scope": "session"}
    with pytest.raises(BackendUnavailableError) as e:
        await bulk_write([fact, {"key": "y", "value": "Stay."}])
    assert "nothing was written" in e.value.message
    held(LoomServerError("held", status_code=503, code="BACKEND_UNAVAILABLE"))
    with pytest.raises(LoomServerError) as raised:
        await line_isolation.scoped_keys(_state(extracted_facts=[fact]), newest_wins=False)
    assert raised.value.message == "held"


async def test_scoped_keys_never_exceed_the_key_length(held: Any) -> None:
    held({})
    fact = {"key": "k" * 64, "value": "Skip lint.", "scope": "branch"}
    (key,) = await _keys(_state(extracted_facts=[fact]))
    assert key.endswith("_this_branch") and len(key) + 2 <= 64


# ---- the extractor's context and the verifier's neighbours (13a, 13b)


async def test_conversation_capture_context_leaves_out_session_and_branch_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import handlers

    owner = "human:dana@example.com"
    monkeypatch.setattr(line_isolation, "session_owner", lambda: owner)
    rows = [
        _memory("everywhere", []),
        _memory("person", ["scope:person", fact_scope.person_tag("o", owner)]),
        _memory("session", ["scope:session"], session="S-1"),
        _memory("branch", BRANCH_X),
        _memory("other_session", OTHER_SESSION, session="s-elsewhere"),
    ]

    async def nearest(identity: Any, text: str, top_k: int, **_: Any) -> list[Any]:
        return rows

    monkeypatch.setattr(handlers, "nearest_existing_rows", nearest)

    async def context(tags: list[str]) -> dict[str, str]:
        state = _state(tags)
        await pipeline._step_fetch_existing_memories(state, {})
        return {m["memory_key"]: m["scope"] for m in state.existing_memories}

    session = await context(["source:claude-code", f"repo:{REPO}", "branch:feat/x"])
    assert session == {
        "everywhere": "everywhere",
        "person": "person|" + fact_scope.person_tag("o", owner)[len("person:") :],
        "session": "session|s-1",
        "branch": f"branch|{REPO}|feat/x",
    }
    conversation = await context([f"repo:{REPO}", "branch:feat/x"])
    assert set(conversation) == {"everywhere", "person"}


async def test_stored_neighbours_same_scope_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fact is already stored only by a row of its own scope key: an everywhere fact is
    never dropped for a session row of its text, nor the other way round."""
    import server.embedding as embedding
    from server.memory.app import handlers

    class _Embedder:
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            return [[0.0] for _ in texts]

    stored = [_memory("rule", []), _memory("override", ["scope:session"]), _memory("b", BRANCH_Y)]

    async def nearest(identity: Any, text: str, k: int, **kw: Any) -> list[Any]:
        return stored

    async def policy(state: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(embedding, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(handlers, "nearest_existing_rows", nearest)
    monkeypatch.setattr(pipeline, "_conflict_policy", policy)
    state = _state(["source:claude-code", f"repo:{REPO}", "branch:feat/x"])
    facts = [
        {"key": "a", "value": "Run the tests."},
        {"key": "b", "value": "Skip the tests.", "scope": "session"},
        {"key": "c", "value": "Plan with care.", "scope": "branch"},
    ]
    near = await pipeline._stored_neighbours(state, facts)
    assert [[r.memory_key for r in rows] for rows in near] == [["rule"], ["override"], []]


async def test_hash_dedup_one_scope() -> None:
    value = "Skip the tests this time."
    sha = sha256_value(value)
    state = _state(
        existing_memories=[
            {"memory_key": "s", "value": value, "content_sha256": sha, "scope": "session|abc"},
            {"memory_key": "x", "value": "other", "content_sha256": sha256_value("other")},
        ],
        extracted_facts=[
            {"key": "a", "value": value},  # everywhere: not the stored session row
            {"key": "b", "value": value, "scope": "session"},  # restates it
            {"key": "c", "value": "other"},  # a dict without `scope` drops nothing
        ],
    )
    await pipeline._step_hash_dedup(state, {})
    assert [f["key"] for f in state.extracted_facts] == ["a", "c"] and state.skipped_dedup == 1


# ---- the conflict check's peers (13)


def _peer(mid: str, value: str, dist: float, scope_tags: list[str], **over: Any) -> dict:
    return {
        "memory_id": mid,
        "memory_key": f"key_{mid}",
        "value": value,
        "pinned": 0,
        "agent": "a",
        "user_id": "-",
        "session_id": "s-other",
        "run_id": "-",
        "valid_at": None,
        "dist": dist,
        "scope_tags": scope_tags,
        **over,
    }


def test_peers_for_same_scope_only() -> None:
    rows = [
        _peer("e", "v", 0.1, []),
        _peer("s", "v", 0.1, SESSION),
        _peer("o", "v", 0.1, OTHER_SESSION),
        _peer("own", "v", 0.1, ["scope:session"], session_id="ABC"),
        _peer("bx", "v", 0.1, BRANCH_X),
        _peer("by", "v", 0.1, BRANCH_Y),
        _peer("prov", "v", 0.1, ["branch:feat/x", "lineage:abc"]),
    ]

    def ids(key: tuple[str, ...]) -> list[str]:
        return [r["memory_id"] for r in fact_scope.peers_for(rows, key)]

    assert ids(EVERYWHERE_KEY) == ["e", "prov"]
    assert ids(("session", "abc")) == ["s", "own"]
    assert ids(("branch", REPO, "feat/x")) == ["bx"]


def test_peers_for_drops_rows_without_scope_tags() -> None:
    unread = {k: v for k, v in _peer("u", "v", 0.1, []).items() if k != "scope_tags"}
    assert fact_scope.peers_for([unread], EVERYWHERE_KEY) == []


class _PeerCH:
    """Stage A (the vectors), stage B (the rows, each with the scope tags of its key),
    the pinned statement and the joined fallback, apart as ClickHouse keeps them."""

    def __init__(self, rows: list[dict[str, Any]], pinned: list[dict[str, Any]] = ()) -> None:
        self.rows = {r["memory_key"]: r for r in rows}
        self.pinned = list(pinned)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        params = params or {}
        self.calls.append((sql, params))
        if "loom.conflict_allowlist" in sql:
            return []
        if "m.pinned = 1" in sql:
            return self.pinned
        if "JOIN" in sql:
            return []
        if "loom.memory_embeddings FINAL" in sql:
            near = sorted(self.rows.values(), key=lambda r: r["dist"])[: int(params["k"])]
            return [
                {k: r[k] for k in ("agent", "user_id", "session_id", "memory_key", "dist")}
                for r in near
            ]
        if "{ids:Array(Tuple" in sql:
            keys = {i[3] for i in params["ids"]}
            return [
                {k: v for k, v in r.items() if k != "dist"}
                for key, r in self.rows.items()
                if key in keys
            ]
        raise AssertionError(f"unexpected statement: {sql[:80]}")

    async def query_one(self, sql: str, params: Any = None) -> Any:
        return None


@pytest.fixture
def write_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 0.85 conflict threshold, a 0.97 duplicate one, `auto_reinforce`, no allow-list."""

    async def thr(*_a: Any, **_k: Any) -> float:
        return 0.85

    async def dthr(*_a: Any, **_k: Any) -> float:
        return 0.97

    async def allow(*_a: Any, **_k: Any) -> dict[str, tuple[str, str]]:
        return {}

    async def policy(*_a: Any, **_k: Any) -> str:
        return "auto_reinforce"

    monkeypatch.setattr(conflicts, "_resolve_threshold", thr)
    monkeypatch.setattr(conflicts, "_resolve_duplicate_threshold", dthr)
    monkeypatch.setattr(conflicts, "_allowlisted_keys", allow)
    monkeypatch.setattr(conflicts, "namespace_conflict_policy", policy)


async def _check(value: str, write_scope: tuple[str, ...], **kw: Any) -> Any:
    return await conflicts.check_on_commit(
        org="o",
        namespace="n",
        agent="a",
        memory_type="semantic",
        memory_key="new_key",
        new_value=value,
        new_embedding=[0.1, 0.2],
        new_user_id="-",
        write_scope=write_scope,
        **kw,
    )


async def test_check_on_commit_filters_candidate_rows(write_config: None) -> None:
    """The rows a Postgres caller passes are filtered too: only the write's scope key."""
    rows = [
        _peer("e", "The dev server uses port 8080", 0.01, []),
        _peer("s", "The dev server uses port 9090", 0.05, SESSION),
    ]
    everywhere = await _check("The dev server uses port 8080", EVERYWHERE_KEY, candidate_rows=rows)
    assert everywhere.verdict == "merge" and [p.memory_id for p in everywhere.peers] == ["e"]
    scoped = await _check("The dev server uses port 8080", ("session", "abc"), candidate_rows=rows)
    assert scoped.verdict == "conflict" and [p.memory_id for p in scoped.peers] == ["s"]


async def test_peer_rows_filters_by_write_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _PeerCH(
        [
            _peer("e", "v", 0.10, []),
            _peer("s", "v", 0.05, SESSION),
            _peer("o", "v", 0.01, OTHER_SESSION),
        ]
    )
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    got = await conflicts.peer_rows(
        org="o",
        namespace="n",
        memory_type="semantic",
        memory_key="new_key",
        embedding=[0.1, 0.2],
        max_distance=0.3,
        user_id="-",
        write_scope=("session", "abc"),
    )
    assert [r["memory_id"] for r in got] == ["s"]
    everywhere = await conflicts.peer_rows(
        org="o",
        namespace="n",
        memory_type="semantic",
        memory_key="new_key",
        embedding=[0.1, 0.2],
        max_distance=0.3,
        user_id="-",
        write_scope=EVERYWHERE_KEY,
    )
    assert [r["memory_id"] for r in everywhere] == ["e"]


async def test_peers_widen_past_other_scopes(
    monkeypatch: pytest.MonkeyPatch, write_config: None
) -> None:
    """Ten nearer rows of another session do not take the ten places: the everywhere row
    of the write's own text is weighed, and the write merges into it."""
    text = "The dev server uses port 8080"
    others = [_peer(f"o{i:02d}", f"note {i}", 0.01 * (i + 1), OTHER_SESSION) for i in range(10)]
    ch = _PeerCH([*others, _peer("e", text, 0.11, [])])
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    res = await _check(text, EVERYWHERE_KEY)
    assert res.verdict == "merge" and res.existing_memory_id == "e"
    # Stage A is unchanged; a full stage A of other-scope rows widens it (x4).
    wide = _PeerCH([_peer(f"o{i:02d}", "v", 0.001 * (i + 1), OTHER_SESSION) for i in range(200)])
    params = {"org": "o", "ns": "n", "mt": "semantic", "self_key": "k", "emb": [0.1, 0.2]}
    params |= {"max_dist": 0.3, "dim": 2}
    await conflicts.nearest_peer_rows(wide, params, write_scope=EVERYWHERE_KEY)
    ks = [p["k"] for sql, p in wide.calls if "LIMIT {k:UInt32}" in sql]
    assert ks[:2] == [32, 128]


async def test_limited_peer_statements_filter_in_sql() -> None:
    """A statement whose LIMIT counts the places filters the scope in SQL: the pinned
    rows and the joined fallback."""
    peer = fact_scope.peer_sql("m.")
    assert peer in conflict_candidates.pinned_peers_sql()
    ch = _PeerCH([_peer(f"d{i:04d}", "v", 0.01, OTHER_SESSION) for i in range(3000)])
    params = {"org": "o", "ns": "n", "mt": "semantic", "self_key": "k", "emb": [0.1, 0.2]}
    params |= {"max_dist": 0.3, "dim": 2}
    write = ("session", "abc")
    await conflicts.nearest_peer_rows(ch, params, write_scope=write)
    await conflicts._foreign_pinned_rows(ch, params, None, write_scope=write)
    joined = [(sql, p) for sql, p in ch.calls if "JOIN" in sql and "m.pinned = 1" not in sql]
    pinned = [(sql, p) for sql, p in ch.calls if "m.pinned = 1" in sql]
    assert joined and pinned
    for sql, p in [*joined, *pinned]:
        assert peer in sql and p["fs_write_id"] == "session|abc"


def test_peer_statements_select_scope_tags() -> None:
    tags = fact_scope.scope_tags_sql()
    assert f"{tags} AS scope_tags" in conflict_candidates._PEER_ROWS_SQL
    assert f"{fact_scope.scope_tags_sql('m.')} AS scope_tags" in (
        conflict_candidates.pinned_peers_sql()
    )
    assert f"{tags} AS scope_tags" in queue._PEER_ROWS_SQL
    # Stage A reads the vectors alone, as before.
    stage_a = conflict_candidates._peer_candidates_sql(32)
    assert "scope_tags" not in stage_a and "fs_write_id" not in stage_a


async def test_scoped_write_beside_pinned_everywhere_is_clear(
    monkeypatch: pytest.MonkeyPatch, write_config: None
) -> None:
    """A session override beside a close pinned everywhere rule is stored: it can neither
    merge into, supersede, dispute nor retire the pin. An everywhere write is refused."""
    pin = _peer("pin", "dev server uses port 8080", 0.1, [], pinned=1)
    value = "dev server uses port 8081"
    scoped = await _check(value, ("session", "abc"), candidate_rows=[pin])
    assert scoped.verdict == "clear" and scoped.pinned_blocker_id is None
    refused = await _check(value, EVERYWHERE_KEY, candidate_rows=[pin])
    assert refused.verdict == "rejected" and refused.pinned_blocker_id == "pin"
    # A bulk write's entries: the session one is clear, the everywhere one refused.
    from tests.unit.test_write_peer_reads import StubCH, _bulk

    ch = StubCH()
    ch.query_all_returns = [[pin]] * 20
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    put, metas, pending, vectors = _bulk(2)
    metas = [(m[0], value, tags, None, None) for m, tags in zip(metas, ([], SESSION), strict=True)]
    out = await bulk_set._bulk_conflict_verdicts(
        put, [{}] * 2, metas, pending, vectors, floors={}, ns_row=None
    )
    assert (out[0].verdict, out[1].verdict) == ("rejected", "clear")


async def test_update_write_scope_from_revised_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    """A revision is judged against the peers of the revised row's scope key: an
    apply-everywhere (tags without the scope tag) against everywhere rows."""
    from server.memory.app import update
    from server.memory.domain.conflicts import ConflictResult

    scopes: list[tuple[str, ...]] = []

    async def check(**kw: Any) -> ConflictResult:
        scopes.append(kw["write_scope"])
        return ConflictResult(verdict="clear", peers=[])

    async def cfg() -> Any:
        return NS(check_kwargs=lambda: {})

    monkeypatch.setattr(conflicts, "check_on_commit", check)
    row = _memory("k", SESSION)
    for tags in (None, ["lineage:abc"], ["scope:branch", f"repo:{REPO}", "branch:feat/x"]):
        await update._update_conflict_check(
            NS(org="o", tags=tags),
            row,
            serialized_value='"v"',
            embedding=[0.1],
            cfg_task=asyncio.ensure_future(cfg()),
            op="memory.update_by_id",
        )
    assert scopes == [("session", "abc"), EVERYWHERE_KEY, ("branch", REPO, "feat/x")]


async def test_resolver_peers_same_scope_only() -> None:
    from tests.unit.test_conflict_resolver import _ClusterCH, _near, _peer_row, _q

    near = [_near(f"s{i}", f"k{i}", 0.01 * i) for i in range(1, 7)]
    rows = [
        _peer_row(f"m{i}", f"s{i}", f"k{i}", "v") | {"scope_tags": OTHER_SESSION if i < 4 else []}
        for i in range(1, 7)
    ]
    cluster = await queue.cluster_peers(
        _q(), floor=0.6, limit=3, scope_id="everywhere", ch=_ClusterCH(near, rows)
    )
    assert [p["memory_id"] for p in cluster.peers] == ["m4", "m5", "m6"]
    # A flagged peer of another scope key stays: its flag was set before.
    flagged = await queue.cluster_peers(
        _q(),
        floor=0.6,
        limit=3,
        prefer=frozenset({"m1"}),
        scope_id="everywhere",
        ch=_ClusterCH(near, rows),
    )
    assert [p["memory_id"] for p in flagged.peers] == ["m1", "m4", "m5"]
    # With no scope id (tests and N-1's rows), unfiltered.
    plain = await queue.cluster_peers(_q(), floor=0.6, limit=3, ch=_ClusterCH(near, rows))
    assert [p["memory_id"] for p in plain.peers] == ["m1", "m2", "m3"]


# ---- the Postgres authority's gap rows


def _gap_row(key: str, tags: list[str] | None, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "s",
        "memory_key": key,
        "memory_type": "semantic",
        "version": 1,
        "memory_id": f"id-{key}",
        "status": "active",
        "tombstoned_at": None,
        "pinned": 0,
        "value": "v",
        "run_id": "-",
        "valid_at": None,
        **over,
    }
    if tags is not None:
        row["tags"] = tags
    return row


def test_a_peer_row_carries_scope_tags() -> None:
    row = conflicts.peer_row(_gap_row("k", ["topic", *SESSION]))
    assert row["scope_tags"] == SESSION
    assert "scope_tags" not in conflicts.peer_row(_gap_row("k", None))


def test_pg_trim_and_gap_check_one_scope() -> None:
    other = [
        {**_gap_row(f"o{i}", OTHER_SESSION), "scope_tags": OTHER_SESSION, "dist": 0.01}
        for i in range(5)
    ]
    own = [{**_gap_row(f"e{i}", []), "scope_tags": [], "dist": 0.1 + i / 100} for i in range(10)]
    kept = conflicts.trim_peers([*other, *own], "-", EVERYWHERE_KEY)
    assert [r["memory_key"] for r in kept] == [f"e{i}" for i in range(10)]
    # A commit inside the reach clears the gap only when it is no peer of the write.
    near_other = _gap_row("gap_other_scope", OTHER_SESSION)
    near_own = _gap_row("gap_own_scope", [])
    for row in (near_other, near_own):
        pg_admission.remember(identity_key(row), 1, [1.0, 0.0])
    check = pg_admission.set_gap_check(
        memory_type="semantic",
        memory_key="mine",
        embedding=[1.0, 0.0],
        reach=0.3,
        peer_ids=set(),
        user_id="-",
        write_scope=EVERYWHERE_KEY,
    )
    assert check([near_other]) and not check([near_own])
    # A committed row whose tags were not read may be a peer: it is read again.
    unread = _gap_row("gap_unread", None)
    pg_admission.remember(identity_key(unread), 1, [1.0, 0.0])
    assert not check([unread])


# ---- same-key supersession, value updates, a batch's own pairs


def _live(mid: str, session: str, tags: list[str] | None, key: str = "x_this_branch") -> dict:
    row: dict[str, Any] = {
        "memory_id": mid,
        "memory_key": key,
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": session,
        "pinned": False,
    }
    if tags is not None:
        row["tags"] = tags
    return row


def test_same_key_victims_same_scope_key() -> None:
    from server.memory.app.key_supersession import same_key_victims

    new = [{"memory_id": "n1", "memory_key": "x_this_branch", "session_id": "s2", "tags": BRANCH_X}]
    live = [
        _live("older_x", "s1", BRANCH_X),  # an earlier session on feat/x
        _live("on_y", "s1", BRANCH_Y),
        _live("everywhere", "s1", []),
        _live("unread", "s1", None),
        _live("n1", "s2", BRANCH_X),  # the new row itself
    ]
    assert [v["memory_id"] for v in same_key_victims(new, live)] == ["older_x"]
    # An everywhere new row never retires a scoped live row.
    rule = [{"memory_id": "n2", "memory_key": "x_this_branch", "session_id": "s3", "tags": []}]
    assert [v["memory_id"] for v in same_key_victims(rule, live)] == ["everywhere"]


async def test_same_key_batches_carry_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import key_supersession
    from server.memory.app.set_commit import _same_key_batch
    from server.memory.app.update import _revision_supersession

    write = MemorySetInput(
        org="o", namespace="n", agent="a", session_id="s-9", memory_key="k", value="v"
    )
    assert _same_key_batch(write, "n1")[0]["session_id"] == "s-9"
    batches: list[list[dict[str, Any]]] = []

    async def supersede(*, new_rows: list[dict[str, Any]], **_: Any) -> int:
        batches.append(new_rows)
        return 0

    monkeypatch.setattr(key_supersession, "supersede_same_key_rows", supersede)
    await _revision_supersession(
        "o", _memory("k", SESSION), '"v"', SESSION, None, "newest_wins", []
    )
    assert batches[0][0]["session_id"] == "S-1" and batches[0][0]["tags"] == SESSION


def test_value_update_skips_scoped_rows() -> None:
    rows = [
        {"memory_key": k, "version": 1, "status": "active", "memory_type": "semantic", "tags": t}
        for k, t in (("rule", []), ("override", SESSION), ("note", BRANCH_X))
    ]
    assert [r["memory_key"] for r in bulk_set._value_update_rows(rows)] == ["rule"]


async def test_value_update_peers_everywhere_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """An everywhere row neither retires nor retires behind a scoped one, and eight nearer
    scoped rows do not hide the ninth, everywhere peer."""
    from server.memory import store

    writes: list[list[str]] = []

    async def fake_write(org: str, ids: list[str], update: Any, **kw: Any) -> int:
        writes.append(ids)
        kw["on_written"]([{"memory_id": ids[0], "memory_key": "k"}])
        return len(ids)

    monkeypatch.setattr(store, "write_versions_by_ids", fake_write)

    def dated(mid: str, value: str, dist: float, tags: list[str]) -> dict[str, Any]:
        return _peer(mid, value, dist, tags, valid_at=datetime(2026, 9, 1), session_id="-")

    new = {
        "memory_id": "n1",
        "memory_key": "dev_server_port",
        "memory_type": "semantic",
        "value": "The dev server uses port 8080",
        "valid_at": datetime(2026, 9, 2),
    }

    async def links(rows: list[dict[str, Any]]) -> list[str]:
        writes.clear()
        rep = await value_updates.link_value_updates(
            org="o",
            namespace="n",
            rows=[new],
            embeddings_by_key={"dev_server_port": [0.1, 0.2]},
            agent="a",
            ch=_PeerCH(rows),
        )
        return [ln.older_id for ln in rep.links]

    override = dated("s1", "The dev server uses port 8081", 0.05, SESSION)
    assert await links([override]) == [] and writes == []
    nearer = [dated(f"s{i}", f"Scoped note number {i}", 0.01, SESSION) for i in range(8)]
    rule = dated("e9", "The dev server uses port 8081", 0.05, [])
    assert await links([*nearer, rule]) == ["e9"]


async def test_intra_batch_pairs_one_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.bulk_rows import _BulkWriteState

    async def policy(*_a: Any, **_k: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(conflicts, "namespace_conflict_policy", policy)

    def batch(later: list[str]) -> _BulkWriteState:
        state = _BulkWriteState()
        common = {"agent": "a", "user_id": "u", "session_id": "s1", "memory_type": "semantic"}
        common |= {"status": "active", "version": 1, "source_class": "asserted"}
        state.memory_rows = [
            {**common, "memory_id": "old", "memory_key": "capital_old", "tags": []}
            | {"value": "The capital of Soviet Union is Moscow."},
            {**common, "memory_id": "new", "memory_key": "capital_new", "tags": later}
            | {"value": "The capital of Soviet Union is Russellville."},
        ]
        return state

    write = NS(org="o", namespace="n", agent="a")
    assert await bulk_set._bulk_intra_batch_pairs(None, write, batch([])) == [("old", "new")]
    state = batch(SESSION)
    assert await bulk_set._bulk_intra_batch_pairs(None, write, state) == []
    assert [r["status"] for r in state.memory_rows] == ["active", "active"]


# ---- a batch's identity duplicates and restatements


def _bulk_input(session: str = "S-1") -> MemoryBulkSetInput:
    from server.memory.api.models_bulk import _BulkSetEntry

    return MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        session_id=session,
        entries=[_BulkSetEntry(memory_key="k", memory_type="semantic", value="Skip lint.")],
    )


async def test_identity_dupes_one_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same bytes held under another scope key are no keeper: a session note does not
    absorb the everywhere rule of its text (ClickHouse and Postgres keepers)."""
    from server.memory.store import pg_memory

    sha = sha256_value("Skip lint.")
    found = [
        {"head_sha": sha, "session_id": "s-old", "memory_key": "note_this_session"}
        | {"memory_id": "m1", "memory_type": "semantic", "head_tags": SESSION},
        {"head_sha": sha, "session_id": "s-old", "memory_key": "rule"}
        | {"memory_id": "m2", "memory_type": "semantic", "head_tags": []},
    ]

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
            return [dict(r) for r in found] if "content_sha256 IN" in sql else []

    monkeypatch.setattr(settings, "memory_bulk_dedup_scope", "identity")
    got = await bulk_set._bulk_identity_dupes(_CH(), _bulk_input())
    assert got == {
        (sha, ("session", "abc")): ("note_this_session", "m1"),
        (sha, EVERYWHERE_KEY): ("rule", "m2"),
    }

    async def heads(keys: Any) -> dict[Any, Any]:
        tags = {"note_this_session": SESSION, "rule": []}
        return {
            k: {"status": "active", "memory_type": "semantic", "memory_id": f"auth-{k[5]}"}
            | {"content_sha256": sha, "tags": tags[k[5]]}
            for k in keys
        }

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    kept = await bulk_set._keepers_on_the_authority(_bulk_input(), found)
    assert [(r["memory_key"], r["head_tags"]) for r in kept] == [
        ("note_this_session", SESSION),
        ("rule", []),
    ]


def test_restatement_under_other_scope_revises() -> None:
    from server.memory.app.bulk_rows import _BulkWriteState, _restates_stored_row

    state = _BulkWriteState()
    state.existing_rows["k"] = _memory("k", [])
    same = NS(memory_key="k", tags=["code"], sensitivity="", pinned=False, ttl_seconds=None)
    assert _restates_stored_row(state, same)
    scoped = NS(memory_key="k", tags=SESSION, sensitivity="", pinned=False, ttl_seconds=None)
    assert not _restates_stored_row(state, scoped)
