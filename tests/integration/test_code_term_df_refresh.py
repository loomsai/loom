"""`code_term_df_refresh` rebuilds the code term snapshot only after its source
tables changed: a refresh that finds their parts as the snapshot recorded them
writes the snapshot back as it is."""

from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.unit.schema_ddl import ddl  # noqa: E402

_SOURCES = ("code_term_freq", "code_doc_stats")
# The filter of the view's first branch, where a refresh takes the hash of the parts.
_COPY_FILTER = "WHERE parts_now = parts_then\n"


def _private_snapshot(ch_client: Any, db: str, *, pause_before_hash: bool = False) -> None:
    """The dumped view over private copies of its three tables. Its refreshes
    run only when the test asks, and the copies do not merge, so a part changes
    only when the test writes. `pause_before_hash` makes a refresh sleep three
    seconds before it takes the hash."""
    view = ddl("code_term_df_refresh")
    view = view[view.index("CREATE MATERIALIZED VIEW") :].rstrip().rstrip(";")
    view = view.replace("REFRESH AFTER 1 HOUR", "REFRESH AFTER 1 YEAR")
    view = view.replace("DEFINER = loom", "EMPTY DEFINER = CURRENT_USER")
    view = view.replace("loom.", f"{db}.")
    if pause_before_hash:
        assert view.count(_COPY_FILTER) == 1
        paused = "WHERE ((SELECT sleep(3)) = 0) AND (parts_now = parts_then)\n"
        view = view.replace(_COPY_FILTER, paused)
    ch_client.command(f"CREATE DATABASE {db}")
    for table in (*_SOURCES, "code_term_df"):
        ch_client.command(f"CREATE TABLE {db}.{table} AS loom.{table}")
    for table in _SOURCES:
        ch_client.command(f"SYSTEM STOP MERGES {db}.{table}")
    ch_client.command(view)


def _index_chunk(ch_client: Any, db: str, namespace: str, terms: list[str]) -> None:
    """One chunk's rows as the insert-time views write them."""
    chunk = str(uuid.uuid4())
    ch_client.command(
        f"INSERT INTO {db}.code_term_freq (org, namespace, term, df_state) "
        "SELECT 'o', {ns:String}, term, uniqExactState(toUUID({chunk:String})) "
        "FROM (SELECT arrayJoin({terms:Array(String)}) AS term) GROUP BY term",
        parameters={"ns": namespace, "chunk": chunk, "terms": terms},
    )
    ch_client.insert(
        f"{db}.code_doc_stats",
        [["o", namespace, chunk, len(terms), time.time_ns()]],
        column_names=["org", "namespace", "chunk_id", "token_count", "version"],
    )


def _refresh(
    ch_client: Any, db: str
) -> tuple[dict[tuple[str, str], tuple[int, float]], set[Any], list[str]]:
    """Refresh once: `{(namespace, term): (df, avgdl)}` of the rows a reader can ask
    for, the distinct `refreshed_at` values of every row, and the stored hashes of the
    source parts (the `term` of the row with `org = ''`)."""
    ch_client.command(f"SYSTEM REFRESH VIEW {db}.code_term_df_refresh")
    ch_client.command(f"SYSTEM WAIT VIEW {db}.code_term_df_refresh")
    rows = ch_client.query(
        f"SELECT org, namespace, term, df, avgdl, refreshed_at FROM {db}.code_term_df"
    ).result_rows
    return (
        {(r[1], r[2]): (r[3], r[4]) for r in rows if r[0]},
        {r[5] for r in rows},
        [r[2] for r in rows if not r[0]],
    )


def test_the_snapshot_is_rebuilt_after_a_change_and_copied_otherwise(ch_client: Any) -> None:
    db = f"term_df_probe_{uuid.uuid4().hex[:8]}"
    try:
        _private_snapshot(ch_client, db)
        _index_chunk(ch_client, db, "n1", ["alpha", "beta"])
        _index_chunk(ch_client, db, "n1", ["beta"])
        _index_chunk(ch_client, db, "n2", ["gamma"])
        first = {
            ("n1", "alpha"): (1, 0.0),
            ("n1", "beta"): (2, 0.0),
            ("n1", ""): (2, 1.5),  # two chunks, three tokens
            ("n2", "gamma"): (1, 0.0),
            ("n2", ""): (1, 1.0),
        }
        df, built, parts = _refresh(ch_client, db)
        assert df == first
        assert len(built) == 1 and len(parts) == 1 and parts[0].isdigit()

        # Nothing written: the rows come back as they were, their stamp included.
        time.sleep(1.1)  # `refreshed_at` counts seconds; a rebuild would stamp a later one
        assert _refresh(ch_client, db) == (first, built, parts)

        # A chunk written: the next refresh counts it and stamps every row again.
        _index_chunk(ch_client, db, "n1", ["alpha", "delta"])
        second = {
            **first,
            ("n1", "alpha"): (2, 0.0),
            ("n1", "delta"): (1, 0.0),
            ("n1", ""): (3, 5 / 3),
        }
        df, rebuilt, parts_after_write = _refresh(ch_client, db)
        assert {k: v[0] for k, v in df.items()} == {k: v[0] for k, v in second.items()}
        assert abs(df["n1", ""][1] - 5 / 3) < 1e-6
        assert len(rebuilt) == 1 and min(rebuilt) > max(built)
        assert len(parts_after_write) == 1 and parts_after_write != parts

        # A namespace purged from both tables: its rows leave with the next refresh.
        for table in _SOURCES:
            ch_client.command(f"SYSTEM START MERGES {db}.{table}")
            ch_client.command(f"DELETE FROM {db}.{table} WHERE namespace = 'n2'")
        df, _, parts_after_purge = _refresh(ch_client, db)
        assert {k: v[0] for k, v in df.items()} == {
            k: v[0] for k, v in second.items() if k[0] != "n2"
        }
        assert len(parts_after_purge) == 1 and parts_after_purge != parts_after_write
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {db} SYNC")


def test_a_chunk_written_while_a_refresh_takes_its_hash_is_counted(ch_client: Any) -> None:
    """The hash is taken before the source tables are read: a part that lands in
    between is in the rebuilt rows, or the stored hash is not the one that counts it
    and the next refresh rebuilds. A hash that counted a part the rows missed would
    hide that part until the next write."""
    db = f"term_df_probe_{uuid.uuid4().hex[:8]}"
    try:
        _private_snapshot(ch_client, db, pause_before_hash=True)
        _index_chunk(ch_client, db, "n1", ["alpha"])
        ch_client.command(f"SYSTEM REFRESH VIEW {db}.code_term_df_refresh")
        time.sleep(1.2)  # the refresh is asleep, its hash not taken yet
        _index_chunk(ch_client, db, "n1", ["landed"])
        ch_client.command(f"SYSTEM WAIT VIEW {db}.code_term_df_refresh")
        df, _, _ = _refresh(ch_client, db)
        assert {k: v[0] for k, v in df.items()} == {
            ("n1", "alpha"): 1,
            ("n1", "landed"): 1,
            ("n1", ""): 2,
        }
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {db} SYNC")
