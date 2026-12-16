"""An embedding change empties the index table and declares its index for the new
width, on a real ClickHouse.

A defect this fails on: rows of the old model left behind, an index left at the old
width (ClickHouse then refuses every insert at the new one), or a second publication
that changes anything. It redeclares the table's index, so it runs only on a
disposable database, before a server uses it, and puts the index back.
"""

import os

import pytest

from server.core.ch_errors import error_code
from server.core.repo_base import _default_client
from server.core.schema import vector_index_ddl
from server.insights.store.provider_index import reset_derived_index
from tests.integration._chunk_vectors import INSERT_VECTORS, vectors
from tests.integration._resources import unique_org

INCORRECT_DATA = 117
_DECLARED = (
    "SELECT type_full FROM system.data_skipping_indices WHERE database = currentDatabase() "
    "AND table = 'chunk_vectors' AND name = 'embedding_hnsw'"
)
_ONE_VECTOR = (
    "INSERT INTO loom.chunk_vectors (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, embedding) SELECT {org:String}, 'ns', 'm', 'doc://x', 0, 1, "
    "arrayMap(i -> toFloat32(i = 0), range({width:UInt32}))"
)


@pytest.mark.asyncio
async def test_publication_empties_the_index_table_and_declares_the_new_width():
    if os.environ.get("LOOM_PROVIDER_STAGING_LIVE_TEST") != "1":
        pytest.skip("Set LOOM_PROVIDER_STAGING_LIVE_TEST=1 for a disposable migrated database")
    client = _default_client()
    await client.connect()
    org = unique_org("idx-rebuild")

    async def declared() -> str:
        row = await client.query_one(_DECLARED)
        assert row is not None
        return str(row["type_full"])

    async def rows() -> int:
        row = await client.query_one("SELECT count() AS n FROM loom.chunk_vectors")
        assert row is not None
        return int(row["n"])

    before = await declared()
    width = int(before.split(",")[2])
    assert before == vector_index_ddl.index_type(width)  # as the migration runner rendered it
    new = 16 if width != 16 else 24
    try:
        await client.execute(INSERT_VECTORS, vectors(org, "ns", "alice", 3))
        assert await rows() >= 3

        await reset_derived_index(new, ch=client)
        assert await rows() == 0
        assert await declared() == vector_index_ddl.index_type(new)
        # the table takes the new width and refuses the old one whole
        await client.execute(_ONE_VECTOR, {"org": org, "width": new})
        with pytest.raises(Exception) as refused:  # the driver's error, told by its code
            await client.execute(_ONE_VECTOR, {"org": org, "width": width})
        assert error_code(refused.value) == INCORRECT_DATA
        assert await rows() == 1

        # a same-width change empties the table and leaves the index as it is
        await reset_derived_index(new, ch=client)
        assert await rows() == 0 and await declared() == vector_index_ddl.index_type(new)
    finally:
        await reset_derived_index(width, ch=client)
        assert await declared() == before
        assert await rows() == 0
        await client.disconnect()
