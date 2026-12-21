"""The memory one sync turn holds for a namespace's keep-out list: `--entries` synthetic
entries of the shape SHAPE describes, written by one `INSERT ... SELECT` into a namespace
of their own on the ClickHouse the LOOM_CH_* settings name, then read and indexed as a
sync write reads them (`suppression.suppressor`). It prints the read's bytes and peak
memory from system.query_log, and how much the process's resident memory grew while it
holds the suppressor. Needs no provider and no server; the entries are deleted after the
read. It also prints the bytes read by the one read a write that applies no suppressor
makes (`speaker_entries.erased_whole_at`), for an address no entry erased. One size a
process, so no earlier read's freed memory hides the growth:

    for n in 10000 50000; do
        PYTHONPATH=$PWD .venv/bin/python bench/keep_out_memory.py --entries $n
    done
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import os
import uuid
from typing import Any

ORG = "bench-keep-out"
TAG = "bench.keep_out_memory"
# Hashes per entry, about 40 in all: the person's identifiers and name runs, four retitled
# documents, two narrowed documents of four turns each, two upstream ids, two documents
# erased whole and twelve forms.
SHAPE = {
    "email_sha256": 2,
    "slack_id_sha256": 2,
    "name_sha256": 2,
    "title_token_sha256": 6,
    "retitled_sha256": 4,
    "uid_sha256": 2,
    "added_sha256": 2,
    "form_sha256": 12,
}
SELECTED, TURNS = 2, 4


def _hashes(column: str, n: int) -> str:
    """`n` distinct hex SHA-256 values of the row's `number`, as the column holds them."""
    return (
        f"arrayMap(i -> lower(hex(SHA256(concat(toString(number), '{column}', toString(i))))),"
        f" range({n}))"
    )


def _insert(namespace: str, n: int) -> tuple[str, dict[str, Any]]:
    arrays = ", ".join(f"{_hashes(c, k)} AS {c}" for c, k in SHAPE.items())
    selected = (
        f"mapFromArrays({_hashes('selected', SELECTED)},"
        f" arrayMap(d -> {_hashes('turn', TURNS)}, range({SELECTED})))"
    )
    columns = ", ".join(SHAPE)
    sql = (
        "INSERT INTO loom.speaker_suppressions (org, namespace, entry_id, erasure_id,"
        f" {columns}, selected, state, version)"
        " SELECT {org:String}, {ns:String}, concat('sx_', leftPad(toString(number), 12, '0')),"
        f" generateUUIDv4(), {arrays}, {selected} AS selected, 'active', 1"
        " FROM numbers({n:UInt64})"
    )
    return sql, {"org": ORG, "ns": namespace, "n": n}


def _rss_bytes() -> int:
    with open("/proc/self/status", encoding="ascii") as f:
        kb = next(line.split()[1] for line in f if line.startswith("VmRSS:"))
    return int(kb) * 1024


async def _measure(ch: Any, n: int) -> dict[str, float]:
    from server.core.ch import query_tag
    from server.erasure.app import speaker_entries
    from server.erasure.store import speaker_suppressions
    from server.knowledge.app import suppression

    namespace = f"keep-out-{n}-{uuid.uuid4().hex[:8]}"
    sql, params = _insert(namespace, n)
    await ch.execute(sql, params)
    try:
        gc.collect()
        before = _rss_bytes()
        with query_tag(f"{TAG} {namespace} list"):
            held = await suppression.suppressor(ORG, namespace)
        gc.collect()
        grown = _rss_bytes() - before
        assert len(held.entries) == n, (len(held.entries), n)
        del held
        with query_tag(f"{TAG} {namespace} address"):
            assert not await speaker_entries.erased_whole_at(ORG, namespace, "0" * 64)
        await ch.execute("SYSTEM FLUSH LOGS")
        row = await _logged(ch, f"{TAG} {namespace} list")
        address = await _logged(ch, f"{TAG} {namespace} address")
    finally:
        await speaker_suppressions.delete_entries_by_namespace(ORG, namespace, ch=ch)
    mib = 1024 * 1024
    return {
        "read": int(row["read_bytes"]) / mib,
        "result": int(row["result_bytes"]) / mib,
        "ch_peak": int(row["memory_usage"]) / mib,
        "held": grown / mib,
        "address_read": int(address["read_bytes"]) / mib,
    }


async def _logged(ch: Any, tag: str) -> dict[str, Any]:
    """The query log's row of the read whose tag starts `tag`: the client appends to it."""
    row = await ch.query_one(
        "SELECT read_bytes, result_bytes, memory_usage FROM system.query_log"
        " WHERE type = 'QueryFinish' AND log_comment LIKE {tag:String}"
        " AND query LIKE '%speaker_suppressions%' ORDER BY event_time_microseconds DESC"
        " LIMIT 1",
        {"tag": f"{tag}%"},
    )
    assert row is not None, f"the read tagged {tag!r} is not in system.query_log"
    return row


async def main(n: int) -> None:
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        m = await _measure(ch, n)
    finally:
        await ch.disconnect()
    print(
        f"{n:,} entries: read {m['read']:.1f} MiB, result {m['result']:.1f} MiB,"
        f" ClickHouse peak {m['ch_peak']:.1f} MiB, process held {m['held']:.1f} MiB;"
        f" one address read {m['address_read']:.1f} MiB"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--entries", type=int, default=10_000)
    args = parser.parse_args()
    # The read refuses a list past the setting, so the setting is the size read.
    os.environ["LOOM_ERASURE_KEEP_OUT_MAX_ENTRIES"] = str(args.entries)
    asyncio.run(main(args.entries))
