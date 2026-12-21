"""A vector class's method slot written straight into the state store, as a build that
writes the method would write it: for a test of how this build reads a slot or a value
it does not write itself, such as another class's slot or a method it does not serve.

Call it inside `tests.integration._in_process.stores()`, against the stores the server
reads: the class's slots are Postgres's under the Postgres authority (every class but
memory, whose table stays in ClickHouse) and ClickHouse's otherwise.
"""

from __future__ import annotations

from server.core import pg
from server.core.ch import get_client
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VectorClass
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import state_spec

ACTOR = "test"

# A row newer than the one the slot holds, as the state module versions its own rows.
_PG_WRITE = (
    "INSERT INTO loom.chunk_vector_state AS t "
    "(org, namespace, slot, value, actor, written_at, vector_class) "
    f"VALUES ($1, $2, $3, $4, '{ACTOR}', date_trunc('milliseconds', clock_timestamp()), $5) "
    "ON CONFLICT (org, namespace, slot) DO UPDATE SET value = EXCLUDED.value, "
    "vector_class = EXCLUDED.vector_class, "
    "written_at = greatest(EXCLUDED.written_at, t.written_at + interval '1 millisecond')"
)


def _ch_write(table: str, *, classed: bool) -> str:
    """The same in ClickHouse. Memory's state table holds that one class and has no
    `vector_class` column."""
    column, value = (", vector_class", ", {cls:String}") if classed else ("", "")
    return (
        f"INSERT INTO {table} (org, namespace, slot, value, actor, written_at{column}) "
        f"SELECT {{org:String}}, {{ns:String}}, {{slot:String}}, {{value:String}}, '{ACTOR}', "
        f"{index_state.NEXT_VERSION}{value} "
        f"FROM (SELECT max(written_at) AS newest FROM {table} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND slot = {slot:String})"
    )


async def with_method(org: str, ns: str, cls: VectorClass, scope: str, method: str) -> None:
    """Write `method` as the `method` slot of the class's scope in the namespace. A
    process caches an org's state for `STATE_CACHE_SECONDS`: a server reads the row once
    its cached read of the org has expired, or at its first read of an org."""
    spec = state_spec(cls)
    slot = methods.slot("method", cls, scope)
    if index_state.in_postgres(spec):
        await pg.execute(_PG_WRITE, org, ns, slot, method, cls)
        return
    classed = spec is DOCUMENT_INDEX
    params = {"org": org, "ns": ns, "slot": slot, "value": method}
    await get_client().execute(
        _ch_write(spec.state_table, classed=classed),
        params=params | {"cls": cls} if classed else params,
        settings=index_state.STATE_WRITE_SETTINGS,
    )
