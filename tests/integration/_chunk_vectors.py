"""Rows of `loom.chunk_vectors` for the tests of its erasure.

Nothing in the server writes the table, so a test fills it with one statement.
The vectors take the width the table's index was declared at on this ClickHouse,
read from `system.data_skipping_indices`: ClickHouse refuses a whole insert that
carries a vector of another width.
"""

from __future__ import annotations

from typing import Any

# `{n}` unit vectors of one user in one namespace and model, one chunk a document.
INSERT_VECTORS = """
INSERT INTO loom.chunk_vectors
    (org, namespace, embedding_model, source_uri, chunk_idx, doc_version, user_id, embedding)
WITH (
    SELECT toUInt32(extract(type_full, '[0-9]+')) FROM system.data_skipping_indices
    WHERE database = currentDatabase() AND table = 'chunk_vectors' AND name = 'embedding_hnsw'
) AS width
SELECT {org:String}, {ns:String}, {model:String},
       concat('doc://', {uid:String}, '/', toString(number)), 0, 1, {uid:String},
       arrayMap(i -> toFloat32(i = number % width), range(width))
FROM numbers({n:UInt32})
"""

COUNT_BY_NAMESPACE_AND_USER = """
SELECT namespace, user_id, count() AS n FROM loom.chunk_vectors
WHERE org = {org:String} GROUP BY namespace, user_id ORDER BY namespace, user_id
"""


def vectors(org: str, namespace: str, user_id: str, n: int, model: str = "m") -> dict[str, Any]:
    """The parameters of `INSERT_VECTORS`."""
    return {"org": org, "ns": namespace, "uid": user_id, "n": n, "model": model}
