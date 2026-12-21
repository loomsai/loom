"""The loaded bytes of one HNSW graph against the allocator's block model.

For each leg it builds a table of `rows` random vectors under the index Loom's vector
tables declare (`cosineDistance`, the connections and the candidate list of
`server.core.schema.vector_index_ddl`), at `--dim` and `--quantization`, merges it to
one part, drops the replica's vector index cache, and reads the growth of
`VectorSimilarityIndexCacheBytes` when one search loads the graph. The growth is
compared with `server.core.vectors.index.arena.model_bytes`, the figure the memory
budget counts a graph at before a build observes it; a leg more than `--tolerance`
away fails the run. Each leg prints one Markdown row for docs/benchmarks/results.md.

Needs no provider and no Loom server, only a ClickHouse you started for this, whose
`vector_similarity_index_cache_size` holds the largest graph (3,000,000 rows of 64
dimensions at i8 load about 1.3 GiB), and the `clickhouse-connect` package. It writes
one `vlb_*` table at a time into `--database` and drops it at the end of its leg,
failed legs included. Dropping the cache empties it for every table of that ClickHouse.
`dev/ci_start_clickhouse.sh` starts a ClickHouse with user `loom`, password `loomdev`:

    LOOM_CH_CONTAINER=ch-vlb LOOM_CH_HOST_PORT=18434 LOOM_CH_NATIVE_HOST_PORT=19434 \
        bash dev/ci_start_clickhouse.sh
    PYTHONPATH=$PWD .venv/bin/python bench/vector_loaded_bytes.py \
        --port 18434 --user loom --password loomdev
    docker rm -f -v ch-vlb
"""

from __future__ import annotations

import argparse
import sys
import uuid

import clickhouse_connect

from server.core.schema import vector_index_ddl
from server.core.vectors.index import arena

CACHE_BYTES = "SELECT value FROM system.metrics WHERE metric = 'VectorSimilarityIndexCacheBytes'"


def ddl(table: str, dim: int, quantization: str) -> str:
    index = vector_index_ddl.index_type(dim, quantization)
    return (
        f"CREATE TABLE {table} (id UInt32, embedding Array(BFloat16) CODEC(NONE), "
        f"INDEX h embedding TYPE {index} GRANULARITY {vector_index_ddl.GRANULARITY}) "
        "ENGINE = MergeTree ORDER BY id SETTINGS index_granularity = 16"
    )


def cache_bytes(client: clickhouse_connect.driver.Client) -> int:
    return int(client.query(CACHE_BYTES).result_rows[0][0])


def leg(client: clickhouse_connect.driver.Client, rows: int, args: argparse.Namespace) -> dict:
    """One graph of `rows` vectors: its modelled and its observed loaded bytes."""
    table = f"{args.database}.vlb_{uuid.uuid4().hex[:8]}"
    client.command(ddl(table, args.dim, args.quantization))
    try:
        client.command(
            f"INSERT INTO {table} SELECT number, arrayMap(i -> toBFloat16(randNormal(0, 1)), "
            f"range({args.dim})) FROM numbers({rows})",
            settings={"max_insert_block_size": rows + 1, "min_insert_block_size_rows": rows + 1},
        )
        client.command(f"OPTIMIZE TABLE {table} FINAL")
        parts = client.query(
            "SELECT count() FROM system.parts WHERE database = {db:String} "
            "AND table = {t:String} AND active",
            parameters={"db": args.database, "t": table.split(".", 1)[1]},
        ).result_rows[0][0]
        if parts != 1:
            raise SystemExit(f"{table}: {parts} parts after OPTIMIZE FINAL, one expected")
        client.command("SYSTEM DROP VECTOR SIMILARITY INDEX CACHE")
        before = cache_bytes(client)
        client.query(
            f"WITH (SELECT CAST(embedding AS Array(Float32)) FROM {table} WHERE id = 7) AS r "
            f"SELECT id FROM {table} ORDER BY cosineDistance(embedding, r) LIMIT 10"
        )
        grown = cache_bytes(client) - before
    finally:
        client.command(f"DROP TABLE IF EXISTS {table} SYNC")
    modelled = arena.model_bytes(
        rows, args.dim, args.quantization, vector_index_ddl.MAX_CONNECTIONS
    )
    return {"rows": rows, "modelled": modelled, "observed": grown}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--user", default="default")
    parser.add_argument("--password", default="")
    parser.add_argument("--database", default="default")
    parser.add_argument("--rows", default="200000,1000000,3000000", help="comma-separated legs")
    parser.add_argument("--dim", type=int, default=64)
    parser.add_argument("--quantization", default="i8", choices=sorted(arena.QUANTIZED_BYTES))
    parser.add_argument("--tolerance", type=float, default=0.05)
    args = parser.parse_args()
    client = clickhouse_connect.get_client(
        host=args.host, port=args.port, username=args.user, password=args.password
    )
    version = client.query("SELECT version()").result_rows[0][0]
    print(f"ClickHouse {version}, {args.dim} dimensions, {args.quantization}")
    print("| Rows | Modelled bytes | Observed bytes | Off by |")
    print("| ---: | ---: | ---: | ---: |")
    failed = False
    for rows in (int(n) for n in args.rows.split(",")):
        got = leg(client, rows, args)
        off = (got["observed"] - got["modelled"]) / got["observed"] if got["observed"] else 1.0
        failed |= abs(off) > args.tolerance
        print(f"| {rows:,} | {got['modelled']:,} | {got['observed']:,} | {off:+.2%} |")
    if failed:
        print(f"a leg is more than {args.tolerance:.0%} off the model", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
