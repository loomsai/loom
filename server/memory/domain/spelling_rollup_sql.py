"""The fold of `loom.memory_spelling_freq`, the spelling roll-up `memory.search`'s
lookup reads, as SQL. Pure.

The roll-up counts, per (org, namespace, lowercase word, spelling), the identities of
the served rows that write that spelling. Its refresh view (migration 217) folds new
rows once a minute; the late-row fold and the rebuilds run the same SELECT under
`FINAL` through `fold_sql`, a rebuild one range of a namespace's sort key at a time.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Mapping
from typing import Any

from server.core.key_range import key_range_where
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.query_spelling import ROLLUP_WORD_PATTERN
from server.memory.domain.temporal_sql import served_status_sql

TABLE = "loom.memory_spelling_freq"
VIEW = "loom.memory_spelling_freq_refresh"


# The rows the roll-up counts: vector rows of the default read set (served statuses, no
# type an unfiltered search leaves out), not deleted. The refresh view's WHERE carries
# the same lists, which a unit test holds to these.
_ROWS = (
    "embedding_dim > 0 AND tombstoned_at IS NULL"
    f" AND {served_status_sql()} AND memory_type NOT IN"
    f" ({', '.join(repr(t) for t in excluded_from_unfiltered_search())})"
)


# Each statement of a rebuild's fold runs under this deadline, which ClickHouse enforces.
# It stops only a read-only statement whose client is gone (`ch.stops_when_cut`), so a
# statement cut off on its client runs on to the deadline.
FOLD_TIMEOUT_S = 60  # not a setting: the claim's TTL and wait are chosen against it
# The rows one statement of a rebuild reads, about: 200k rows of 1 KB excerpts fold in
# about 9 s. A statement reads only the granules of its range of the sort key, so a
# rebuild reads each row of its namespaces once.
SLICE_ROWS = 200_000  # not a setting: chosen against FOLD_TIMEOUT_S
# A rebuild renews its claim while it holds it. One that ends with an exception, cut off
# or with its lease lost, leaves the key to expire (`Lease.let_expire`), since its last
# statement may still land. A lease counts as lost half a TTL after its last renewal and
# the key expires a whole TTL after it, so half a TTL outlasts a statement's deadline and
# its transit.
CLAIM_TTL_S = 3 * FOLD_TIMEOUT_S  # not a setting: follows the fold's deadline
# How long a rebuild, or a namespace erasure, waits for another rebuild's claim: past a
# TTL and a statement, so it outlives a key left to expire. A live holder's fold of a
# large namespace, or its delete, which waits on its mutation, can take longer: a step
# that gives up answers busy and the saga runs it again.
CLAIM_WAIT_S = 300  # not a setting: chosen against the TTL and the fold's deadline


def rebuild_claim(org: str, namespace: str) -> str:
    """The lease every rebuild of the namespace's counts holds from its delete to the
    end of its fold. A fold reads its rows when it starts and lands when it ends, and a
    delete removes only the parts that exist when it starts: a fold that overlapped
    another rebuild's delete would put back the spellings of rows erased meanwhile."""
    return f"spelling.rebuild/{org}/{namespace}"


def fold_sql(where: str) -> str:
    """An INSERT of the roll-up rows of the `loom.memory_embeddings` rows under
    `where`, each key at its latest version. Folding a row twice changes nothing: a
    state counts each identity once."""
    word_re = ROLLUP_WORD_PATTERN.replace("\\", "\\\\")
    return f"""
    INSERT INTO loom.memory_spelling_freq (org, namespace, word, spelling, rows_state, ts_hwm)
    SELECT org, namespace, lower(spelling) AS word, spelling,
           uniqCombinedState(14)((toString(agent), user_id, session_id, toString(scope),
                                  memory_key)),
           max(version)
    FROM loom.memory_embeddings FINAL
    ARRAY JOIN arrayDistinct(extractAll(content_excerpt, '{word_re}')) AS spelling
    WHERE {where} AND {_ROWS}
    GROUP BY org, namespace, word, spelling
    """


# The sort key of `loom.memory_embeddings` after its org and namespace, less the scope and
# model it sorts between the session and the memory key, which the index prunes by within
# each scope and model. Every version of a row shares these columns, so a range of them
# holds every version of its rows, which FINAL needs.
SLICE_KEY = ("agent", "user_id", "session_id", "memory_key")
# The keys a rebuild cuts its ranges at: one row in SAMPLE_EVERY of the namespaces', picked
# by a hash of its key, so the sample holds every version of a picked key, of any status, as
# the fold reads them. A range spans about 200 picked rows, so its rows seldom stray a fifth
# from SLICE_ROWS.
SAMPLE_EVERY = 1024  # not a setting: chosen against SLICE_ROWS
SAMPLE_SQL = (
    f"SELECT namespace, {', '.join(SLICE_KEY)} FROM loom.memory_embeddings"
    " WHERE org = {org:String} AND namespace IN {ns:Array(String)}"
    f" AND cityHash64({', '.join(SLICE_KEY)}) % {{every:UInt64}} = 0"
    f" ORDER BY namespace, {', '.join(SLICE_KEY)}"
)


def fold_slices(
    org: str, namespaces: Iterable[str], sample: Iterable[Mapping[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    """Each statement, with its parameters, that together fold `namespaces`: one per
    range of a namespace's keys between every `SLICE_ROWS / SAMPLE_EVERY`-th of its
    `SAMPLE_SQL` rows `sample`, so each reads about `SLICE_ROWS` rows. A namespace with no
    row in the sample is one range."""
    keys: dict[str, list[tuple[str, ...]]] = {ns: [] for ns in namespaces}
    for row in sample:
        keys[str(row["namespace"])].append(tuple(str(row[c]) for c in SLICE_KEY))
    step = max(1, SLICE_ROWS // SAMPLE_EVERY)
    folds: list[tuple[str, dict[str, Any]]] = []
    for namespace, picked in keys.items():
        cuts = [None, *picked[step - 1 :: step], None]
        for after, upto in itertools.pairwise(cuts):
            params: dict[str, Any] = {"ns": namespace}
            where = "namespace = {ns:String}" + key_range_where(SLICE_KEY, org, after, upto, params)
            folds.append((fold_sql(where), params))
    return folds
