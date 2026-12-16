"""The statements of the memory vector index build, run on clickhouse-local against the
tables as schemas/schema.sql has them.

A defect these fail on: a fill that copies a tombstone, a status or a type an unfiltered
search does not serve, a stub, another model or width, or an older version under a
deleted head; a fill that copies a row twice; a walk whose cursor skips or repeats a
key; a dead row (a superseded version, the version under a tombstone, a key the source
no longer holds) counted live, or a live head counted dead; a recall check that compares
the vector's own key or reads across the scopes' partitions; partition rows not told
apart by scope; and a selection count that filters by width.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.memory.store import vector_index as repo
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
_USE = ["USE loom"]
WIDTH = 3072
SPAN = {"org": "o", "ns": "n", "model": "m", "dim": WIDTH}

# One search document version: its identity, its version, what the row predicate reads,
# and its vector, the unit vector along `axis` turned by `turn` towards the next axis. A
# stub has `embedding_dim` 0 and the codec's placeholder width.
_ROW = (
    "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, scope, "
    "memory_key, memory_type, embedding_model, embedding_dim, embedding, version, status, "
    "tombstoned_at, created_at, memory_key_embedding) SELECT 'o', {ns:String}, {agent:String}, 'u', 's', "
    "{scope:String}, {key:String}, {type:String}, {model:String}, {dim:UInt16}, "
    "arrayMap(i -> toFloat32(multiIf(i = {axis:UInt32}, 1, "
    "i = {axis:UInt32} + 1, {turn:Float32}, 0)), range(3072)), {v:UInt64}, {status:String}, "
    "if({tomb:Bool}, now(), NULL), toDateTime('2026-01-01 00:00:00'), "
    "arrayMap(i -> toFloat32(0), range(3072))"
)


class _Local:
    """The tables kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        tables = ("memory_embeddings", "memory_vectors", "memory_vector_state")
        run(["SET enable_quantized_codec = 1", *(ddl(t) for t in tables)], "SELECT 1", path=path)

    def run(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return run(_USE, sql, params, path=self.path)

    def row(self, key: str, v: int, **over: Any) -> None:
        values = {
            "ns": "n",
            "agent": "a",
            "scope": "private",
            "key": key,
            "type": "semantic",
            "model": "m",
            "dim": WIDTH,
            "axis": 0,
            "turn": 0.0,
            "v": v,
            "status": "active",
            "tomb": False,
        }
        self.run(_ROW, **{**values, **over})


def _cursor(scope: str, agent: str, key: str) -> str:
    return json.dumps([scope, agent, "u", "s", key])


def _all() -> dict[str, str]:
    return {"after": "", "upto": _cursor("shared", "~", "~")}


def _params(after: str, upto: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {**SPAN, "after": repo._cursor(after)}
    if upto is not None:
        out["upto"] = repo._cursor(upto)
    return out


_INDEXED = (
    "SELECT toString(scope) AS scope, agent, memory_key, version, created_at, "
    "length(embedding) AS width FROM loom.memory_vectors ORDER BY scope, agent, memory_key, "
    "version"
)


@needs_clickhouse
def test_the_fill_copies_the_servable_heads_of_the_build_model_and_width_once(
    tmp_path: Path,
) -> None:
    ch = _Local(tmp_path)
    ch.row("live", 1)
    ch.row("revised", 1)
    ch.row("revised", 2, axis=2)
    ch.row("deleted", 1)
    ch.row("deleted", 2, tomb=True)  # a tombstone over a live version: nothing copied
    ch.row("superseded", 1, status="superseded")
    ch.row("reflection", 1, type="reflection")
    ch.row("stub", 1, dim=0)
    ch.row("other-model", 1, model="m2")
    ch.row("other-ns", 1, ns="n2")
    ch.row("promoted", 1, agent="_shared", scope="shared")
    params = _params("", _all()["upto"])
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 3
    ch.run(repo.FILL, **params, rows=2)  # the limit bounds a statement by rows
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 1
    ch.run(repo.FILL, **params, rows=9)
    ch.run(repo.FILL, **params, rows=9)  # run again, it copies nothing
    indexed = ch.run(_INDEXED)
    assert [(r["scope"], r["memory_key"], int(r["version"])) for r in indexed] == [
        ("private", "live", 1),
        ("private", "revised", 2),
        ("shared", "promoted", 1),
    ]
    assert {r["width"] for r in indexed} == {WIDTH}
    assert {str(r["created_at"]) for r in indexed} == {"2026-01-01 00:00:00"}
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 0


@needs_clickhouse
def test_a_walk_moves_along_the_cursor_and_counts_dead_rows(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    for key in ("k1", "k2", "k3"):
        ch.row(key, 1)
    ch.row("k3", 2, axis=3)  # a second version of one cursor value
    end = ch.run(repo.BATCH_END, org="o", ns="n", model="m", after=repo._cursor(""), n=2)[0]
    assert end["upto"] == ["private", "a", "u", "s", "k2"] and int(end["n"]) == 2
    tail = ch.run(
        repo.BATCH_END,
        org="o",
        ns="n",
        model="m",
        after=repo._cursor(_cursor("private", "a", "k2")),
        n=9,
    )[0]
    assert tail["upto"] == ["private", "a", "u", "s", "k3"] and int(tail["n"]) == 2
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    # Revise k1 (its index row dies), tombstone k2 (dies), and leave a key the source
    # no longer holds.
    ch.row("k1", 2, axis=5)
    ch.row("k2", 2, tomb=True)
    ch.run(
        "INSERT INTO loom.memory_vectors (org, namespace, agent, user_id, session_id, scope, "
        "embedding_model, memory_key, version, created_at, embedding) SELECT 'o', 'n', 'a', "
        "'u', 's', 'private', 'm', 'z-gone', 1, now(), arrayMap(i -> toFloat32(i = 0), "
        "range(3072)) SETTINGS materialize_skip_indexes_on_insert = 0"
    )
    counted = ch.run(repo.COUNTS, **_params("", _cursor("private", "a", "k3")))[0]
    assert {k: int(counted[k]) for k in ("n", "keys", "dead")} == {"n": 3, "keys": 3, "dead": 2}
    tail_counts = ch.run(repo.COUNTS_TAIL, **_params(_cursor("private", "a", "k3")))[0]
    assert {k: int(tail_counts[k]) for k in ("n", "keys", "dead")} == {"n": 1, "keys": 1, "dead": 1}


@needs_clickhouse
def test_the_recall_check_reads_one_scope_without_the_vectors_own_key(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    ch.row("own", 1)
    ch.row("own", 2)  # a metadata copy: the same vector, a new version
    ch.row("near", 1, turn=0.1)
    ch.row("far", 1, turn=0.5)
    ch.row("promoted", 1, agent="_shared", scope="shared")
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    ch.run(
        "INSERT INTO loom.memory_vectors SELECT * FROM loom.memory_vectors "
        "WHERE memory_key = 'own' SETTINGS materialize_skip_indexes_on_insert = 0"
    )  # a dead row of the own key beside its head
    of = repo._stored_params("o", "n", "m", ("private", "a", "u", "s", "own", 2))
    rows = ch.run(repo.NEAREST_KEYS, **of, c=160, k=20)
    assert [(r["memory_key"], int(r["version"])) for r in rows] == [("near", 1), ("far", 1)]
    exact = ch.run(repo.EXACT_NEIGHBOURS, **of, dim=WIDTH, k=10)
    assert [(r["memory_key"], int(r["version"])) for r in exact] == [("near", 1), ("far", 1)]
    stored = ch.run(repo.CANDIDATES_OF_STORED, **of, c=160)
    assert {r["scope_name"] for r in stored} == {"private"}
    sampled = ch.run(repo.SAMPLE, org="o", ns="n", model="m", n=30)
    assert len(sampled) == 5 and {r["scope_name"] for r in sampled} == {"private", "shared"}
    held = ch.run(
        repo.HELD_KEYS,
        org="o",
        ns="n",
        model="m",
        keys=[("private", "a", "u", "s", "near", 1), ("private", "a", "u", "s", "gone", 1)],
    )
    assert int(held[0]["n"]) == 1
    ids = ch.run(repo.PARTITION_IDS, org="o", ns="n", model="m")
    assert sorted(r["scope"] for r in ids) == ["private", "shared"]


@needs_clickhouse
def test_the_selection_counts_every_row_the_shared_and_the_live_ones(tmp_path: Path) -> None:
    """An erased namespace, every row of it tombstoned, is left out of the answer. Each
    row is of its own key, so no merge collapses two."""
    ch = _Local(tmp_path)
    ch.row("a", 1)
    ch.row("gone", 2, tomb=True)
    ch.row("stub", 1, dim=0)
    ch.row("promoted", 1, agent="_shared", scope="shared")
    ch.row("small", 1, ns="n2")
    for key in ("x", "y", "z"):
        ch.row(key, 1, ns="erased", tomb=True)
    rows = ch.run(repo.SIZES, min_rows=2)
    counted = [
        (r["namespace"], int(r["rows"]), int(r["shared_rows"]), int(r["live_rows"])) for r in rows
    ]
    assert counted == [("n", 4, 1, 3), ("n2", 1, 0, 1)]
    assert [r["namespace"] for r in ch.run(repo.SIZES, min_rows=6)] == ["n"]
    assert [r["namespace"] for r in ch.run(repo.SIZES, min_rows=8)] == []
