"""A namespace's memory vector index: its `IndexSpec`, the row predicate a write and the
build's fill share, the memory bounds of its build, and the selection of the namespaces
that get an index. The slots, the build's values and the bounds every index shares are
in `server/core/vectors/index/domain.py`.

`loom.memory_vectors` is a side copy of `loom.memory_embeddings`: it proposes keys,
versions and distances, and `loom.memory_embeddings` decides what a search serves. It
holds a row for every version that met the row predicate when it was written or
filled, so a key's 6-tuple (scope, agent, user_id, session_id, memory_key, version)
names one row, and the index needs no `FINAL`.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final, NamedTuple

from server.core.vectors.index.domain import IndexSpec, IndexState
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.temporal_sql import served_statuses
from server.settings import settings

MEMORY_INDEX: Final = IndexSpec(
    index_table="loom.memory_vectors",
    state_table="loom.memory_vector_state",
    migration=174,  # tests/unit/test_memory_vector_selection.py ties it to the file
    worker="memory_vector_index",
    cap=lambda: settings.memory_vector_index_max_namespaces_per_org,
)

# Every index of the deployment. Their graphs share ClickHouse's vector index cache, so
# a build's cache check and `knowledge.vector_search_set` sum the graphs of all of them.
INDEX_SPECS: Final = (DOCUMENT_INDEX, MEMORY_INDEX)

# Provisional, until a measurement on a corpus of production size pins them.
# The rows one fill statement copies, about.
# not a setting: a fill statement must end inside FILL_TIME_LIMIT_SECONDS.
FILL_BATCH_ROWS: Final = 40_000
# The keys a reader of the candidates takes beyond its page: an index row that is not
# the servable head of its key uses one up.
CANDIDATE_SPARE_KEYS: Final = 10
# Dead rows (index rows that are not the servable head of their key) that start a build:
# more than this share of the index, that is more dead rows than live ones. Every new
# version of a key kills its last one, metadata copies included, so a namespace rebuilds
# after about as many indexed versions as it holds heads. There is no age bound: a dead
# row is the vector of a version `loom.memory_embeddings` still holds, and content
# leaves both tables by the erasure drop, the purge request and the retention TTL.
DEAD_ROWS_SHARE: Final = 0.5

# What an index row copies from the `loom.memory_embeddings` row it mirrors: the
# identity, the scope, the model, the key, the version and `created_at`, which the
# retention TTL of both tables reads. Its retention stamps are set by `ch.insert` on a
# write, as the source row's are, and copied from the source row by the build's fill.
# `actor` and `source_class` stay in the source table, as `content_excerpt` and every
# other column a search returns.
INDEX_COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "scope",
    "embedding_model",
    "memory_key",
    "version",
    "created_at",
    "embedding",
)
# The partition key of the index table: one graph per read set and model.
PARTITION_COLUMNS: Final = ("org", "namespace", "embedding_model", "scope")

# A row's key in a namespace's index: (scope, agent, user_id, session_id, memory_key,
# version).
Key = tuple[str, str, str, str, str, int]


def parse_key(raw: Any) -> Key:
    """A key as a `build` row's `detail` holds it: a list of six values."""
    scope, agent, user_id, session_id, memory_key, version = raw
    return str(scope), str(agent), str(user_id), str(session_id), str(memory_key), int(version)


def worn(counts: Mapping[str, int], state: IndexState) -> bool:
    """Whether the index is to be built again from an empty partition: it holds a key
    twice (two fills inserted one row), or more dead rows than live ones."""
    return counts["n"] != counts["keys"] or counts["dead"] > DEAD_ROWS_SHARE * counts["n"]


def servable(row: Mapping[str, Any]) -> bool:
    """The row predicate's terms that are fixed per row version: no tombstone, a status
    an unfiltered search serves and a type it reads. A search that widens any of them
    cannot read the index. `expires_at` and `valid_to` depend on the clock, so they stay
    post-filters of the read."""
    return (
        row.get("tombstoned_at") is None
        and str(row.get("status") or "active") in served_statuses()
        and row.get("memory_type") not in excluded_from_unfiltered_search()
    )


def index_rows(
    rows: Iterable[Mapping[str, Any]], *, targets: Mapping[str, tuple[str, int]]
) -> list[dict[str, Any]]:
    """The index rows of an embedding batch: one for every row that meets the row
    predicate, of a namespace in `targets` whose vector is of the model and the width
    that namespace's build names. A stub (no vector yet) has width 0 and gets none."""
    out = []
    for r in rows:
        target = targets.get(str(r["namespace"]))
        if target is None or not servable(r):
            continue
        model, width = target
        if r["embedding_model"] == model and r["embedding_dim"] == width == len(r["embedding"]):
            out.append({column: r[column] for column in INDEX_COLUMNS})
    return out


def partition(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """The index table partition an index row goes to."""
    return tuple(row[column] for column in PARTITION_COLUMNS)


class Size(NamedTuple):
    """What the selection counted of one namespace: every `loom.memory_embeddings` row,
    the read set of a private namespace-wide search's exact scan (the count the scope
    ceiling judges by), the shared rows, a shared search's, and the rows with no
    tombstone, which the choice ranks by: an erased namespace's rows stay in the
    table as tombstones."""

    org: str
    namespace: str
    rows: int
    shared_rows: int
    live_rows: int


def select(
    sizes: Iterable[Size], *, indexed: set[tuple[str, str]], cap: int, min_rows: int
) -> set[tuple[str, str]]:
    """The namespaces whose method is to be `hnsw`: in each org, the largest by live
    rows with at least `min_rows` of them, up to `cap`. A namespace that has an index
    keeps it while it holds at least half of `min_rows`, ahead of a larger one that has
    none, so the choice does not flap; past a lowered cap the smallest lose it."""
    by_org: dict[str, list[tuple[bool, int, str]]] = {}
    for s in sizes:
        held = (s.org, s.namespace) in indexed
        if s.live_rows >= min_rows or (held and 2 * s.live_rows >= min_rows):
            by_org.setdefault(s.org, []).append((held, s.live_rows, s.namespace))
    chosen: set[tuple[str, str]] = set()
    for org, candidates in by_org.items():
        candidates.sort(key=lambda c: (not c[0], -c[1], c[2]))
        chosen |= {(org, namespace) for _, _, namespace in candidates[:cap]}
    return chosen
