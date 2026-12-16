"""The `by_fact` projection of the row-link tables against ClickHouse: a read that
asks which rows link a fact reads the projection, parts stored before the migration
carry it once the migration ran, a delete or an erasure of links leaves none of them
in it, and the columns that name a link's row are read through it from every part,
whenever the part was written.

Every delete here is the mutation the server sends to a link table,
`ALTER TABLE … DELETE`: it writes the part again without the links. The cases hold on
every supported ClickHouse release, and CI runs them on the oldest one too."""

from __future__ import annotations

import asyncio
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.ch import query_tag
from server.core.ch_names import database
from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import split_statements
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import (
    KEY,
    NS,
    USER,
    _mentions,
    _open_edge_pairs,
    _stated,
    _today,
    _walks_to,
)

pytestmark = pytest.mark.oldest_clickhouse

# What the triple writer stores for "favourite_city".
PARIS = ("user", "favourit_city", "paris")
PAIR = ("alice", "bob")
_FACTS = {"entity_triple_rows": PARIS, "entity_edge_rows": PAIR}
_FACT_COLUMNS = {
    "entity_triple_rows": ("subject", "relation", "object"),
    "entity_edge_rows": ("entity_a", "entity_b"),
}
# The namespace's other links: four index granules of them, and the table's fact
# linked by one row in every `_EVERY`. Row ids are random, so those links lie in every
# granule of the table's own order, where the skip index excludes none, and side by
# side in the projection's: ClickHouse reads the projection when it costs fewer marks.
_FILLER = 4 * 8192
_EVERY = 1024
_FILL = {
    "entity_triple_rows": """
        INSERT INTO {table}
            (org, namespace, memory_id, user_id, content_sha256, subject, relation, object)
        SELECT {{org:String}}, {{ns:String}}, generateUUIDv4(), 'filler',
               hex(SHA256(toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[1],
                  concat('s', toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[2], 'near'),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[3],
                  concat('o', toString(number)))
        FROM numbers({{n:UInt32}})
    """,
    "entity_edge_rows": """
        INSERT INTO {table}
            (org, namespace, memory_id, user_id, content_sha256, entity_a, entity_b)
        SELECT {{org:String}}, {{ns:String}}, generateUUIDv4(), 'filler',
               hex(SHA256(toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[1],
                  concat('a', toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[2],
                  concat('b', toString(number)))
        FROM numbers({{n:UInt32}})
    """,
}


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("by-fact")


@pytest.fixture
async def before(ch: Any) -> AsyncIterator[str]:
    """A database holding both link tables as they were before the migration: no
    projection, neither projection setting."""
    db = f"it_by_fact_{secrets.token_hex(4)}"
    await ch.execute(f"CREATE DATABASE {db}")
    try:
        for table in _FACT_COLUMNS:
            await ch.execute(f"CREATE TABLE {db}.{table} AS loom.{table}")
            await ch.execute(
                f"ALTER TABLE {db}.{table} DROP PROJECTION by_fact", settings={"mutations_sync": 2}
            )
            await ch.execute(
                f"ALTER TABLE {db}.{table} RESET SETTING deduplicate_merge_projection_mode,"
                " lightweight_mutation_projection_mode"
            )
        yield db
    finally:
        await ch.execute(f"DROP DATABASE IF EXISTS {db} SYNC")


def _migration(db: str) -> list[str]:
    """The migration's statements, addressed to the tables of `db`."""
    (path,) = MIGRATIONS_DIR.glob("*_graph_links_by_fact.sql")
    return [s.replace("loom.", f"{db}.") for s in split_statements(path.read_text())]


async def _migrate(ch: Any, statements: list[str]) -> None:
    for statement in statements:
        await ch.execute(statement, settings={"mutations_sync": 2})


async def _fill(ch: Any, org: str, table: str, db: str = "loom", n: int = _FILLER) -> None:
    await ch.execute(
        _FILL[table].format(table=f"{db}.{table}"),
        params={"org": org, "ns": NS, "n": n, "every": _EVERY, "fact": list(_FACTS[table])},
    )


async def _projections_used(ch: Any, tag: str, fragment: str) -> list[list[str]]:
    """The projections read by each statement tagged `tag` whose text holds `fragment`.
    ClickHouse logs a statement after it answers, so the log is read until it has one."""
    for _ in range(50):
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        rows = await ch.query_all(
            """
            SELECT projections FROM system.query_log
            WHERE type = 'QueryFinish' AND event_date >= yesterday()
              AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
              AND position(query, {fragment:String}) > 0
            """,
            # A statement digest may follow the tag.
            params={"tag": tag, "tag_sp": f"{tag} ", "fragment": fragment},
        )
        if rows:
            return [[str(p) for p in r["projections"]] for r in rows]
        await asyncio.sleep(0.1)
    return []


async def _in_projection(ch: Any, db: str, table: str, org: str, fact: tuple | None = None) -> int:
    """How many of the org's links the projection's own parts hold, of `fact` or of any."""
    columns = ", ".join(_FACT_COLUMNS[table])
    of_fact = (
        f"AND ({columns}) = {{fact:Tuple({', '.join(['String'] * len(fact))})}}" if fact else ""
    )
    rows = await ch.query_all(
        f"""
        SELECT count() AS n FROM mergeTreeProjection({db}, {table}, by_fact)
        WHERE org = {{org:String}} {of_fact}
        """,
        params={"org": org, "fact": fact},
    )
    return int(rows[0]["n"])


async def _by_fact(ch: Any, db: str, table: str, org: str, fact: tuple) -> list[str]:
    """The ids of the rows linking `fact`, read through the projection: the statement
    is refused when ClickHouse answers it from the table's own order."""
    columns = ", ".join(_FACT_COLUMNS[table])
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS id FROM {db}.{table}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ({columns}) IN ({{fact:Tuple({", ".join(["String"] * len(fact))})}})
        SETTINGS force_optimize_projection = 1, force_optimize_projection_name = 'by_fact'
        """,
        params={"org": org, "ns": NS, "fact": fact},
    )
    return sorted(str(r["id"]) for r in rows)


async def _delete_some(ch: Any, db: str, table: str, org: str) -> tuple[int, list[str]]:
    """Delete about half of the org's links, some of the fact's among them, with the
    mutation the server deletes links with: the part is written again without them and
    no part keeps a row behind a mask. Returns how many links are left and the ids of
    the rows still linking the table's fact."""
    fact = _FACTS[table]
    params = {"org": org, "ns": NS, "fact": fact}
    await ch.execute(
        f"""
        ALTER TABLE {db}.{table} DELETE
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND cityHash64(content_sha256) % 2 = 0
        SETTINGS mutations_sync = 2
        """,
        params=params,
    )
    parts = await ch.query_all(
        "SELECT sum(rows) AS stored, countIf(has_lightweight_delete) AS masked"
        " FROM system.parts WHERE database = {db:String} AND table = {table:String} AND active",
        params={"db": db, "table": table},
    )
    left = await ch.query_all(
        f"""
        SELECT count() AS n,
               groupArrayIf(
                   toString(memory_id),
                   ({", ".join(_FACT_COLUMNS[table])})
                       = {{fact:Tuple({", ".join(["String"] * len(fact))})}}
               ) AS ids
        FROM {db}.{table}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
        """,
        params=params,
    )
    # The database holds this org's links only: the deleted ones left the parts.
    assert (int(parts[0]["stored"]), int(parts[0]["masked"])) == (int(left[0]["n"]), 0)
    return int(left[0]["n"]), sorted(str(i) for i in left[0]["ids"])


async def _holders_of_a_triple(ch: Any, org: str) -> None:
    from server.memory.app import graph_holders

    await graph_holders.live_holders(org, NS, [PARIS], ch=ch)


async def _unlinked_holders_of_a_triple(ch: Any, org: str) -> None:
    from server.memory.app import graph_holders

    await graph_holders.held_by_unlinked_rows(org, NS, [PARIS], ch=ch)


async def _holders_of_a_pair(ch: Any, org: str) -> None:
    from server.memory.app import projections

    await projections.end_edges(ch, org=org, namespace=NS, ends=[(*PAIR, _today())])


# Each read of the write path that asks a link table by fact, with a fragment of the
# statement that makes it.
_READS = {
    "the links of a triple": ("entity_triple_rows", _holders_of_a_triple, "links AS"),
    "the rows of a key that link a triple": (
        "entity_triple_rows",
        _unlinked_holders_of_a_triple,
        "linked AS",
    ),
    "the links of a pair": ("entity_edge_rows", _holders_of_a_pair, "rowed AS"),
}


@pytest.mark.parametrize("read", sorted(_READS))
async def test_a_read_of_links_by_fact_uses_the_projection(ch: Any, org: str, read: str) -> None:
    # Fails when the table has no projection sorted by the fact, or when the read's
    # filter or settings keep ClickHouse on the table's own order.
    table, call, fragment = _READS[read]
    await _fill(ch, org, table)
    row = await _stated(ch, org, "s1", "My favourite city is Paris")
    await _mentions(ch, org, row, *PAIR)
    tag = f"it.by_fact.{secrets.token_hex(4)}"
    with query_tag(tag):
        await call(ch, org)
    used = await _projections_used(ch, tag, fragment)
    assert used and all(u == [f"{database()}.{table}.by_fact"] for u in used), used


@pytest.mark.parametrize("table", sorted(_FACT_COLUMNS))
async def test_links_written_before_the_migration_are_read_through_the_projection(
    ch: Any, org: str, before: str, table: str
) -> None:
    # Fails when the migration adds the projection and leaves the stored parts
    # without it: a read by fact would then scan them in the table's order. The parts
    # are those a delete rewrote.
    await _fill(ch, org, table, db=before)
    left, linking = await _delete_some(ch, before, table, org)
    assert 0 < len(linking) < _FILLER // _EVERY and len(linking) < left < _FILLER
    assert not await ch.query_all(
        "SELECT name FROM system.projections"
        " WHERE database = {db:String} AND table = {table:String} AND name = 'by_fact'",
        params={"db": before, "table": table},
    )
    await _migrate(ch, _migration(before))
    assert await _in_projection(ch, before, table, org) == left
    assert await _by_fact(ch, before, table, org, _FACTS[table]) == linking


async def test_the_migration_can_be_run_twice(ch: Any, org: str, before: str) -> None:
    # Fails when a statement of the migration is refused on a table that already has
    # the settings or the projection, or when a run that stopped before a
    # MATERIALIZE leaves the parts stored until then outside the projection for good.
    statements = _migration(before)
    stopped = [s for s in statements if "MATERIALIZE" not in s]
    for table in _FACT_COLUMNS:
        await _fill(ch, org, table, db=before, n=100)
    await _migrate(ch, stopped)
    for table in _FACT_COLUMNS:
        await _fill(ch, org, table, db=before, n=50)
    await _migrate(ch, statements)
    await _migrate(ch, statements)
    for table in _FACT_COLUMNS:
        # The second fill repeats the first 50 links' facts under other row ids.
        assert await _in_projection(ch, before, table, org) == 150
        created = await ch.query_all(f"SHOW CREATE TABLE {before}.{table}")
        assert str(next(iter(created[0].values()))).count("PROJECTION by_fact") == 1


async def test_a_link_delete_still_runs_and_is_gone_from_the_projection(ch: Any, org: str) -> None:
    # Fails when the server's delete of a link is refused on a table with a
    # projection, or hides the link in the table's parts and leaves it in the
    # projection's, as a lightweight delete does on ClickHouse 26.4.
    from server.memory.store import edge_row_links

    row = await _stated(ch, org, "s1", "My favourite city is Paris")
    await _mentions(ch, org, row, "alice", "bob", "carol")
    assert await _in_projection(ch, database(), "entity_edge_rows", org) == 3
    await edge_row_links.delete_links(
        ch,
        org=org,
        namespace=NS,
        links=[(str(row["memory_id"]), str(row["content_sha256"]), *PAIR)],
    )
    assert await _in_projection(ch, database(), "entity_edge_rows", org, PAIR) == 0
    assert await _in_projection(ch, database(), "entity_edge_rows", org) == 2


async def test_an_erasure_removes_a_rows_links_from_the_projection(ch: Any, org: str) -> None:
    # Fails when the erasure's delete of link rows is refused on a table with a
    # projection, or removes the rows and leaves their copies in the projection.
    from server.erasure.store.steps_graph import delete_graph_links_by_namespace

    row = await _stated(ch, org, "s1", "My favourite city is Paris")
    await _mentions(ch, org, row, *PAIR)
    for table in _FACT_COLUMNS:
        assert await _in_projection(ch, database(), table, org) == 1
    await delete_graph_links_by_namespace(org, NS, ch=ch)
    for table in _FACT_COLUMNS:
        assert await _in_projection(ch, database(), table, org) == 0
        rows = await ch.query_all(
            f"SELECT count() AS n FROM loom.{table} WHERE org = {{org:String}}"
            " SETTINGS select_sequential_consistency = 1",
            params={"org": org},
        )
        assert rows[0]["n"] == 0


async def test_an_erased_users_links_are_gone_from_every_read(ch: Any, org: str) -> None:
    # One part holds a link of the user's row and a link of another user's. The server
    # deletes the first, as when its row stops naming the pair; the row then links a
    # pair in a part of its own, and the user is erased with `erasure.request`. Fails
    # when the server's delete hides the link in its part and leaves it in the part's
    # projection: the erasure then matches no stored link of that part, the part is not
    # written again, and a read by pair still answers the erased user's link.
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import handlers
    from server.memory.store import edge_row_links

    row = await _stated(ch, org, "s1", "My favourite city is Paris")
    mine = {
        "org": org,
        "namespace": NS,
        "memory_id": str(row["memory_id"]),
        "user_id": USER,
        "content_sha256": str(row["content_sha256"]),
        "entity_a": PAIR[0],
        "entity_b": PAIR[1],
        "agent": "bot",
        "session_id": "s1",
        "memory_key": KEY,
    }
    other = {"memory_id": str(uuid.uuid4()), "user_id": "u2"}
    theirs = {**mine, **other, "entity_a": "carol", "entity_b": "dave"}
    await ch.insert("loom.entity_edge_rows", [mine, theirs])
    await edge_row_links.delete_links(
        ch, org=org, namespace=NS, links=[(mine["memory_id"], mine["content_sha256"], *PAIR)]
    )
    await _mentions(ch, org, row, "alice", "erin")
    assert await _open_edge_pairs(ch, org) == {("alice", "erin")}

    out = await handlers.handle_erasure_request(
        ErasureRequestInput(org=org, scope_type="user_id", scope_value=USER, requester="it")
    )
    assert out.status == "completed", out

    # The projection's own parts, a read by pair in the table's order and in whichever
    # order ClickHouse answers it from, and a walk: the other user's link is the one
    # link left, and no pair of the erased user's row is read.
    assert await _in_projection(ch, database(), "entity_edge_rows", org, PAIR) == 0
    assert await _in_projection(ch, database(), "entity_edge_rows", org) == 1
    for use_projections in (0, 1):
        rows = await ch.query_all(
            f"""
            SELECT user_id, entity_a, entity_b FROM loom.entity_edge_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (entity_a, entity_b) IN {{pairs:Array(Tuple(String, String))}}
            SETTINGS select_sequential_consistency = 1,
                     optimize_use_projections = {use_projections}
            """,
            params={"org": org, "ns": NS, "pairs": [PAIR, ("alice", "erin"), ("carol", "dave")]},
        )
        assert rows == [{"user_id": "u2", "entity_a": "carol", "entity_b": "dave"}], use_projections
    assert not await _walks_to(org, "erin")


# The columns a link names its row by, beside the `user_id` it already carried.
_KEY_COLUMNS = ("agent", "session_id", "memory_key")
_ROW_KEY = ("bot", "s1", "desk")
_NO_KEY = ("", "", "")


@pytest.fixture
async def before_keys(ch: Any) -> AsyncIterator[str]:
    """A database holding both link tables as they were before a link carried its row's
    key: the projection and its settings, and none of the three columns. Neither table
    merges parts by itself, so each insert stays a part of its own, and a delete and an
    `OPTIMIZE` still run."""
    db = f"it_link_key_{secrets.token_hex(4)}"
    await ch.execute(f"CREATE DATABASE {db}")
    try:
        for table in _FACT_COLUMNS:
            created = await ch.query_all(f"SHOW CREATE TABLE loom.{table}")
            text = str(next(iter(created[0].values())))
            before = re.sub(rf"\s*`(?:{'|'.join(_KEY_COLUMNS)})` [^,\n]+,", "", text)
            assert not any(f"`{column}`" in before for column in _KEY_COLUMNS), before
            await ch.execute(before.replace(f"loom.{table}", f"{db}.{table}", 1))
            await ch.execute(
                f"ALTER TABLE {db}.{table}"
                " MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
            )
        yield db
    finally:
        await ch.execute(f"DROP DATABASE IF EXISTS {db} SYNC")


def _key_migration(db: str) -> list[str]:
    """The statements of the migration that adds the key columns, addressed to `db`."""
    (path,) = MIGRATIONS_DIR.glob("*_graph_link_row_key.sql")
    return [s.replace("loom.", f"{db}.") for s in split_statements(path.read_text())]


async def _link_part(
    ch: Any, db: str, table: str, org: str, key: tuple[str, str, str] | None = None, links: int = 1
) -> dict[str, tuple[str, str, str]]:
    """One part of `links` links of the table's fact, each to a new row: written by an
    insert that names every column when `key` is given, and none of the key columns
    otherwise. Returns the key each row's link then reads back with, by row id."""
    rows = [str(uuid.uuid4()) for _ in range(links)]
    fact = ", ".join(f"{{fact:Array(String)}}[{i}]" for i in range(1, len(_FACTS[table]) + 1))
    named = ", ".join(f"{{key:Array(String)}}[{i}]" for i in range(1, len(_KEY_COLUMNS) + 1))
    await ch.execute(
        f"""
        INSERT INTO {db}.{table}
            (org, namespace, memory_id, user_id, content_sha256,
             {", ".join(_FACT_COLUMNS[table])}{", " + ", ".join(_KEY_COLUMNS) if key else ""})
        SELECT {{org:String}}, {{ns:String}}, row, 'u1', hex(SHA256(toString(row))),
               {fact}{", " + named if key else ""}
        FROM (SELECT arrayJoin({{rows:Array(UUID)}}) AS row)
        """,
        params={
            "org": org,
            "ns": NS,
            "rows": rows,
            "fact": list(_FACTS[table]),
            "key": list(key or ()),
        },
    )
    return dict.fromkeys(rows, key or _NO_KEY)


def _keys_read(db: str, table: str) -> str:
    """The links of the table's fact with the key each carries, as a walk reads the
    links of the pairs it reached: refused when ClickHouse reads no part through the
    projection."""
    fact = _FACTS[table]
    return f"""
        SELECT {", ".join(_FACT_COLUMNS[table])}, agent, user_id, session_id, memory_key,
               toString(memory_id) AS id, content_sha256
        FROM {db}.{table}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ({", ".join(_FACT_COLUMNS[table])})
              IN ({{fact:Tuple({", ".join(["String"] * len(fact))})}})
        SETTINGS force_optimize_projection = 1, force_optimize_projection_name = 'by_fact'
    """


async def _keys_by_fact(ch: Any, db: str, table: str, org: str) -> dict[str, tuple[str, ...]]:
    """The key of each link of the table's fact, by row id, read through the projection
    from every part: the plan names the projection over all of the table's parts and no
    read in the table's own order."""
    params = {"org": org, "ns": NS, "fact": _FACTS[table]}
    rows = await ch.query_all(_keys_read(db, table), params=params)
    plan = await ch.query_all(
        f"EXPLAIN indexes = 1, projections = 1 {_keys_read(db, table)}", params=params
    )
    explained = "\n".join(str(next(iter(r.values()))) for r in plan)
    parts = await ch.query_all(
        "SELECT count() AS n FROM system.parts"
        " WHERE database = {db:String} AND table = {table:String} AND active",
        params={"db": db, "table": table},
    )
    assert "ReadFromMergeTree (by_fact)" in explained, explained
    assert f"ReadFromMergeTree ({db}.{table})" not in explained, explained
    assert f"Parts: {parts[0]['n']}/{parts[0]['n']}" in explained, explained
    return {str(r["id"]): tuple(str(r[column]) for column in _KEY_COLUMNS) for r in rows}


async def _mutations(ch: Any, db: str, table: str) -> int:
    rows = await ch.query_all(
        "SELECT count() AS n FROM system.mutations"
        " WHERE database = {db:String} AND table = {table:String}",
        params={"db": db, "table": table},
    )
    return int(rows[0]["n"])


async def _three_parts(
    ch: Any, db: str, table: str, org: str, links: int = 1
) -> list[dict[str, tuple[str, str, str]]]:
    """A part written before the key columns were added, then the migration, then a part
    written with its rows' key and one by an insert that names none of the three, as a
    build that does not know them writes it. Returns each part's links, as `_link_part`."""
    old = await _link_part(ch, db, table, org, links=links)
    await _migrate(ch, _key_migration(db))
    # ADD COLUMN changes the table's metadata only: no part is rewritten.
    assert await _mutations(ch, db, table) == 0
    keyed = await _link_part(ch, db, table, org, _ROW_KEY, links=links)
    bare = await _link_part(ch, db, table, org, links=links)
    return [old, keyed, bare]


@pytest.mark.parametrize("table", sorted(_FACT_COLUMNS))
async def test_the_key_columns_are_read_through_the_projection_from_every_part(
    ch: Any, org: str, before_keys: str, table: str
) -> None:
    # Fails when the migration rewrites a part, when a part written before it, or by an
    # insert that omits the three columns, is read in the table's own order once a read
    # by fact names them, or when a merge loses a key or the projection.
    db = before_keys
    old, keyed, bare = await _three_parts(ch, db, table, org)
    want = old | keyed | bare
    assert sorted(want.values()) == [_NO_KEY, _NO_KEY, _ROW_KEY]
    assert await _keys_by_fact(ch, db, table, org) == want
    created = await ch.query_all(f"SHOW CREATE TABLE {db}.{table}")
    after = str(next(iter(created[0].values())))
    assert after.count("PROJECTION by_fact") == 1
    assert all(f"`{column}`" in after for column in _KEY_COLUMNS)

    # The migration can run again, and the three parts merge into one that keeps both.
    await _migrate(ch, _key_migration(db))
    await ch.execute(f"OPTIMIZE TABLE {db}.{table} FINAL")
    assert await _keys_by_fact(ch, db, table, org) == want
    assert await _mutations(ch, db, table) == 0


@pytest.mark.parametrize("table", sorted(_FACT_COLUMNS))
async def test_a_delete_after_the_key_migration_leaves_the_keys_read_through_the_projection(
    ch: Any, org: str, before_keys: str, table: str
) -> None:
    # The delete the server issues on a link table, for a row's undeclared pair links
    # and for an erasure alike, is a mutation that rewrites a part and its projection.
    # Fails when the rewrite of a part written before the migration leaves its
    # projection without the key columns (the read by fact then reads that part in the
    # table's order), gives a surviving link a key it never had, or takes the key of a
    # link written with one.
    db = before_keys
    parts = await _three_parts(ch, db, table, org, links=2)
    gone = [next(iter(part)) for part in parts]
    want = {row: key for part in parts for row, key in part.items() if row not in gone}
    assert sorted(want.values()) == [_NO_KEY, _NO_KEY, _ROW_KEY]
    await ch.execute(
        f"ALTER TABLE {db}.{table} DELETE"
        " WHERE org = {org:String} AND memory_id IN {ids:Array(UUID)}",
        params={"org": org, "ids": gone},
        settings={"mutations_sync": 2},
    )
    assert await _mutations(ch, db, table) == 1
    assert await _keys_by_fact(ch, db, table, org) == want
