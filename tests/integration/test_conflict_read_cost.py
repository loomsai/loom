"""A write's conflict check reads one bounded page of the scope's nearest vectors and those
candidates' rows, and when they hold fewer live peers than it weighs, nothing wider but
the scope's pinned rows past them. A writer narrowed to one user pays, in the conflict
check, its own scoped read plus a read of the namespace's pinned rows' vectors, so at
most about twice a namespace-wide writer's cost; and another user's pinned row blocks it
whatever its vector row says and however many of the writer's rows sit closer. Measured
from system.query_log on the configured ClickHouse; skips without LOOM_CH_HOST."""

from __future__ import annotations

import secrets
from typing import Any

import pytest

from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

_USERS = 20
_ROWS_PER_USER = 500
_NS = "cost"
# The configured width: a coded vector column takes vectors of exactly it.
_DIM = settings.embedding_dim


def _vec(seed: str) -> str:
    return f"arrayMap(j -> toFloat32((cityHash64({seed}, j) % 2000) / 1000.0 - 1.0), range({_DIM}))"


# All semantic, or a quarter semantic (number % 4 = 3: row 47 and every u3 row are).
_TYPES = {
    "one_type": "'semantic'",
    "mixed_types": "if(number % 4 = 3, 'semantic', 'episodic')",
}


async def _seed(ch: Any, org: str, types: str) -> None:
    """20 users x 500 rows, every 47th row pinned: 47 is coprime with 20, so the
    pinned rows spread over every user (and every vector granule)."""
    user = f"concat('u', toString(number % {_USERS}))"
    mt = _TYPES[types]
    key = "concat('k', toString(number))"
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type,
             value, version, pinned)
        SELECT '{org}', '{_NS}', 'bot', {user}, '-', {key}, {mt},
               concat('fact ', toString(number)), 1, number % 47 = 0
        FROM numbers({_USERS * _ROWS_PER_USER})
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.memory_embeddings
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
             content_excerpt, embedding_model, embedding_dim, embedding, memory_key_embedding)
        SELECT '{org}', '{_NS}', 'bot', {user}, '-', {key}, {mt}, 'private',
               concat('fact ', toString(number)), 'fake', {_DIM}, {_vec("number")},
               arrayWithConstant({_DIM}, 0)
        FROM numbers({_USERS * _ROWS_PER_USER})
        """
    )


async def _logged(ch: Any, tag: str) -> list[dict[str, Any]]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return await ch.query_all(
        """
        SELECT query, read_rows, read_bytes, memory_usage,
               ProfileEvents['UserTimeMicroseconds']
                 + ProfileEvents['SystemTimeMicroseconds'] AS cpu_us
        FROM system.query_log
        WHERE type = 'QueryFinish'
          AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
        ORDER BY event_time_microseconds
        """,
        params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
    )


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import CHClient

    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


def _cost(logged: list[dict[str, Any]]) -> dict[str, int]:
    return {k: sum(int(q[k]) for q in logged) for k in ("read_rows", "read_bytes", "memory_usage")}


@pytest.mark.parametrize("types", sorted(_TYPES))
async def test_a_narrowed_writers_conflict_reads_cost_at_most_two_namespace_reads(
    ch: Any, types: str
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.ch import set_query_tag
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import conflicts

    org = unique_org("conflict-cost")
    await _seed(ch, org, types)
    # Row 47 is u7's and pinned, so it is the write's nearest row.
    emb = [round(float(x), 3) for x in (await ch.query_one(f"SELECT {_vec('47')} AS v"))["v"]]
    params = {
        "org": org,
        "ns": _NS,
        "mt": "semantic",
        "self_key": "new",
        "emb": emb,
        "max_dist": 2.0,
        "dim": _DIM,
    }
    run = secrets.token_hex(4)

    async def measured(phase: str, call: Any) -> Any:
        set_query_tag(f"it.conflict_cost.{run}.{phase}")
        try:
            return await call()
        finally:
            set_query_tag("")

    ew = EVERYWHERE_KEY
    wide = await measured("wide", lambda: conflicts.nearest_peer_rows(ch, params, write_scope=ew))
    set_current_auth(
        AuthInfo(
            subject="sa:bot",
            org=org,
            namespaces=(_NS,),
            roles=("writer",),
            is_service_account=True,
            read_user_id="u3",
        )
    )
    try:
        scope = conflicts._writer_scope("u3")
        own = await measured(
            "scoped", lambda: conflicts.nearest_peer_rows(ch, params, scope, write_scope=ew)
        )
        pinned = await measured(
            "pinned", lambda: conflicts._foreign_pinned_rows(ch, params, scope, write_scope=ew)
        )
    finally:
        set_current_auth(None)

    assert wide[0]["memory_key"] == "k47" and scope is not WHOLE_NAMESPACE
    assert len(own) == 10 and all(r["user_id"] == "u3" for r in own)
    assert [r["memory_key"] for r in pinned][:1] == ["k47"]
    assert all(r["pinned"] and r["user_id"] != "u3" for r in pinned)

    cost = {
        phase: _cost(await _logged(ch, f"it.conflict_cost.{run}.{phase}"))
        for phase in ("wide", "scoped", "pinned")
    }
    for phase, c in cost.items():
        print(f"{phase}: {c['read_rows']} rows, {c['read_bytes']} B, {c['memory_usage']} B mem")
    # With pins spread over every granule the pinned arm reads about as much as
    # the namespace-wide stage A (every vector, brute force, no vector index), so a
    # narrowed write costs its own scoped read on top of what any other writer pays. A
    # bulk write's facts each read as this one does.
    single = cost["scoped"]["read_bytes"] + cost["pinned"]["read_bytes"]
    assert single <= 2 * cost["wide"]["read_bytes"]
    assert cost["scoped"]["read_bytes"] < cost["wide"]["read_bytes"] / 5


@pytest.mark.slow
async def test_a_writes_conflict_check_reads_one_candidate_page_and_those_rows(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row of the namespace is superseded, so no candidate is a live peer: the
    check still reads the nearest vectors once, at most `memory_conflict_candidates_max`
    of them, then those candidates' memory rows by key, and answers no peer. Prints
    each read's rows, bytes and CPU: at this size the codes-first read's rescoring
    touches most granules, so its bytes say little about a large scope's. The gate's
    read then finds a pinned row past the candidates.

    No CPU bound is asserted. At 10,000 rows any bound passes, and a scope where a CPU
    bound would be meaningful (250,000 vectors of 3,072 dimensions) writes about 3 GB
    and takes minutes to seed, more than the integration job's ClickHouse is given. On
    such a scope the candidate read costs a scan of every vector's codes in scope plus
    one full-precision granule per row its short list rescores: the codes scan sets a
    floor no candidate count lowers, and a read below it needs an index method for
    memory vectors."""
    from server.core.ch import set_query_tag
    from server.memory.app import conflicts

    async def codes_first(org: str, namespace: str) -> str:
        return "codes_first"

    # The method's state is not read: the read and its log hold the two statements alone.
    monkeypatch.setattr(conflicts, "_serving_method", codes_first)

    org = unique_org("conflict-bounded")
    await _seed(ch, org, "one_type")
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type,
             value, version, status)
        SELECT '{org}', '{_NS}', 'bot', concat('u', toString(number % {_USERS})), '-',
               concat('k', toString(number)), 'semantic', concat('fact ', toString(number)),
               2, 'superseded'
        FROM numbers({_USERS * _ROWS_PER_USER})
        """
    )
    k = 20
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", k)
    emb = [round(float(x), 3) for x in (await ch.query_one(f"SELECT {_vec('47')} AS v"))["v"]]
    params = {
        "org": org,
        "ns": _NS,
        "mt": "semantic",
        "self_key": "new",
        "emb": emb,
        "max_dist": 2.0,
        "dim": _DIM,
    }
    sent: list[tuple[str, dict[str, Any]]] = []
    query_all = ch.query_all

    async def recorded(sql: str, *args: Any, params: Any = None, **kw: Any) -> Any:
        sent.append((sql, dict(params or {})))
        return await query_all(sql, *args, params=params, **kw)

    monkeypatch.setattr(ch, "query_all", recorded)
    tag = f"it.conflict_bounded.{secrets.token_hex(4)}"
    set_query_tag(tag)
    try:
        peers = await conflicts.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY)
    finally:
        set_query_tag("")
    statements = list(sent)
    monkeypatch.setattr(ch, "query_all", query_all)

    assert peers == []
    (stage_a,) = [(sql, p) for sql, p in statements if "memory_embeddings" in sql]
    (stage_b,) = [(sql, p) for sql, p in statements if "loom.memory FINAL" in sql]
    assert len(statements) == 2, [sql for sql, _ in statements]
    assert stage_a[1]["k"] == k and "LIMIT {k:UInt32}" in stage_a[0]
    assert 0 < len(stage_b[1]["ids"]) <= k

    logged = await _logged(ch, tag)
    assert len(logged) == 2, [q["query"] for q in logged]
    for q in logged:
        read = "candidates" if "memory_embeddings" in q["query"] else "rows"
        print(
            f"{read}: {q['read_rows']} rows, {q['read_bytes']} B, {int(q['cpu_us']) / 1e6:.3f} CPU-s"
        )

    # A pinned live row of the write's type, farther than every candidate: the gate's
    # read finds it past the page, which held no live peer.
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type,
             value, version, pinned)
        VALUES ('{org}', '{_NS}', 'bot', 'u1', '-', 'rule', 'semantic', 'the rule', 1, 1)
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.memory_embeddings
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
             content_excerpt, embedding_model, embedding_dim, embedding, memory_key_embedding)
        SELECT '{org}', '{_NS}', 'bot', 'u1', '-', 'rule', 'semantic', 'private', 'the rule',
               'fake', {_DIM}, arrayMap(x -> -x, {_vec("47")}), arrayWithConstant({_DIM}, 0)
        """
    )
    gate = await conflicts.nearest_peer_rows(
        ch, {**params, "max_dist": 2.01}, write_scope=EVERYWHERE_KEY, pinned=True
    )
    assert [(r["memory_key"], r["pinned"]) for r in gate] == [("rule", 1)]


def _small(i: int) -> str:
    """A vector at angle i/1000 from [1, 0, ...] in its first two axes: a larger i
    is farther. Zero-padded to the configured width."""
    return f"arrayResize([cos({i} / 1000), sin({i} / 1000)], {_DIM}, 0)"


async def _seed_close_rows(ch: Any, org: str, own_rows: int, vector_type: str) -> None:
    """V's pinned semantic memory row, its embedding row typed `vector_type`, and
    `own_rows` of U's own semantic rows closer to the write than V's."""
    rows = [("V", "v-fact", "V lives in Oslo", 1, 50, vector_type)] + [
        ("U", f"u-{i}", f"U note number {i}", 0, i % 40, "semantic") for i in range(own_rows)
    ]
    for user, key, value, pinned, angle, vtype in rows:
        await ch.execute(
            f"""
            INSERT INTO loom.memory
                (org, namespace, agent, user_id, session_id, memory_key, memory_type,
                 value, version, pinned)
            VALUES ('{org}', '{_NS}', 'bot', '{user}', '-', '{key}', 'semantic',
                    '{value}', 1, {pinned})
            """
        )
        await ch.execute(
            f"""
            INSERT INTO loom.memory_embeddings
                (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
                 content_excerpt, embedding_model, embedding_dim, embedding, memory_key_embedding)
            VALUES ('{org}', '{_NS}', 'bot', '{user}', '-', '{key}', '{vtype}', 'private',
                    '{value}', 'fake', {_DIM}, {_small(angle)}, arrayWithConstant({_DIM}, 0))
            """
        )


@pytest.mark.parametrize(("own_rows", "vector_type"), [(0, "episodic"), (40, "semantic")])
async def test_a_foreign_pinned_row_blocks_a_narrowed_write_single_and_bulk(
    ch: Any, monkeypatch: pytest.MonkeyPatch, own_rows: int, vector_type: str
) -> None:
    from types import SimpleNamespace

    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.ch import set_query_tag
    from server.memory.app import bulk_set, conflicts

    org = unique_org("conflict-pinned")
    await _seed_close_rows(ch, org, own_rows, vector_type)
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    emb = [1.0] + [0.0] * (_DIM - 1)
    keys = ["new0", "new1"]

    def check(key: str) -> Any:
        return conflicts.check_on_commit(
            new_user_id="U",
            org=org,
            namespace=_NS,
            agent="bot",
            memory_type="semantic",
            memory_key=key,
            new_value="U lives in Lisbon",
            new_embedding=emb,
            resolved_threshold=0.85,
            resolved_duplicate_threshold=0.9,
            resolved_policy="auto_reinforce",
            allowlisted_keys={},
            write_scope=EVERYWHERE_KEY,
        )

    put = SimpleNamespace(
        org=org,
        namespace=_NS,
        agent="bot",
        user_id="U",
        session_id="-",
        run_id="-",
        valid_at=None,
    )
    metas = [
        (SimpleNamespace(memory_type="semantic", memory_key=k, valid_at=None), "U lives in Lisbon")
        + ([], None, None)
        for k in keys
    ]
    tag = f"it.conflict_pinned.{secrets.token_hex(4)}.bulk"
    set_current_auth(
        AuthInfo(
            subject="sa:bot",
            org=org,
            namespaces=(_NS,),
            roles=("writer",),
            is_service_account=True,
            read_user_id="U",
        )
    )
    try:
        singles = [await check(k) for k in keys]
        set_query_tag(tag)
        bulk = await bulk_set._bulk_conflict_verdicts(
            put,
            [{"memory_type": "semantic"}] * len(keys),
            metas,
            [(i, None, None, None) for i in range(len(keys))],
            [emb] * len(keys),
            floors={"semantic": (0.85, 0.3)},
            ns_row={"default_conflict_policy": "auto_reinforce", "duplicate_threshold": 0.9},
        )
    finally:
        set_query_tag("")
        set_current_auth(None)
    for i, single in enumerate(singles):
        assert single.verdict == bulk[i].verdict == "rejected"
        assert single.pinned_blocker_id == bulk[i].pinned_blocker_id
        assert all(p.user_id == "U" for p in single.peers + bulk[i].peers), "V's row is unnamed"
    # Each fact read its peers codes-first, as memory.set does: one stage A per fact, no
    # batched join.
    logged = [q["query"] for q in await _logged(ch, tag)]
    assert len([q for q in logged if "embedding.size0" in q]) == len(keys)
    assert not [q for q in logged if "qidx" in q or "length(e.embedding)" in q]
