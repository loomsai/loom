"""The entity type statements on clickhouse-local, against the tables as schema.sql has
them: the writer's rows read back column by column, and the count by entity over the rows
that hold their value (`TYPE_HOLDER_SQL`), at most `VOTE_SAMPLE` of them per entity."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.app import namespace_ontology
from server.identity.app.namespace_ontology import OntologyEntry
from server.identity.store import ontology as ontology_store
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.app.identity import EntityIdentity
from server.memory.app.projections import value_sha256, write_entity_types
from server.memory.store import entity_type_rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

A, B, C, D, E, F, G, H, J = (f"00000000-0000-0000-0000-00000000000{n:x}" for n in range(1, 10))
SHA = {m: f"{n}" * 64 for n, m in enumerate((A, B, C, D, E, F, G, H, J), start=1)}
COLUMNS = (
    "SELECT org, namespace, entity, entity_type, toString(memory_id) AS memory_id, user_id,"
    " content_sha256, agent, session_id, memory_key FROM loom.entity_type_rows FINAL"
    " ORDER BY org, entity, memory_id"
)


def _row(
    entity: str, entity_type: str, memory_id: str, org: str = "o", sha: str = "", key: str = ""
) -> dict[str, Any]:
    """A type row of the `loom.memory` row `_memory` writes for `memory_id`."""
    return {
        "org": org,
        "namespace": "n",
        "entity": entity,
        "entity_type": entity_type,
        "memory_id": memory_id,
        "user_id": "u",
        "content_sha256": sha or SHA[memory_id],
        "agent": "a",
        "session_id": "-",
        "memory_key": key or f"k/{memory_id}",
    }


def _accept(
    *names: str, status: str = "accepted", at: str = "now()", org: str = "o", ns: str = "n"
) -> str:
    """`loom.namespace_ontology` entries of `names` as entity types of namespace (org, ns)."""
    values = ", ".join(f"('{org}', '{ns}', 'entity_type', '{n}', '{status}', {at})" for n in names)
    return (
        "INSERT INTO loom.namespace_ontology (org, namespace, kind, name, status, updated_at) "
        f"VALUES {values}"
    )


def _memory(memory_id: str, sha: str, version: int = 1, **state: str) -> str:
    """A `loom.memory` row; `state` sets columns by name to SQL values."""
    cols = {"version": str(version), "memory_id": f"'{memory_id}'", "content_sha256": f"'{sha}'"}
    cols.update(state)
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_type, value, {', '.join(cols)}) VALUES ('o', 'n', 'a', 'u', '-', "
        f"'k/{memory_id}', 'semantic', 'v', {', '.join(cols.values())})"
    )


@pytest.mark.asyncio
async def test_the_writer_stores_every_column_of_each_named_entity(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("entity_type_rows"))
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        entries=[_BulkSetEntry(memory_key="k", value="Maria runs billing.", entities=["maria"])],
    )
    results = [_BulkSetResult(memory_key="k", version=1, memory_id=A)]
    types = {"k": {"maria": "person", "billing": "service"}}  # billing is not on the row
    await write_entity_types(bulk, results, types, ch=ch)
    sha = value_sha256(bulk.entries[0])
    assert len(sha) == 64
    assert await ch.query_all(COLUMNS) == [_row("maria", "person", A, sha=sha, key="k")]


@pytest.mark.asyncio
async def test_two_spellings_of_one_name_store_one_type_for_the_row(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("entity_type_rows"))
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        entries=[_BulkSetEntry(memory_key="k", value="PG is pg.", entities=["pg", "PG"])],
    )
    results = [_BulkSetResult(memory_key="k", version=1, memory_id=A)]
    types = {"k": {"pg": "service", "PG": "database"}}
    await write_entity_types(bulk, results, types, ch=ch)
    sha = value_sha256(bulk.entries[0])
    # One row votes once: the first spelling by name gives the type.
    assert await ch.query_all(COLUMNS) == [_row("pg", "database", A, sha=sha, key="k")]


@pytest.mark.asyncio
async def test_a_type_counts_while_its_row_holds_the_value_its_window_ended_or_not(
    tmp_path: Path,
) -> None:
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_type_rows"),
        ddl("namespace_ontology"),
        _accept("person", "team", "service"),
        _memory(A, SHA[A]),
        _memory(B, SHA[B]),
        _memory(C, SHA[C], tombstoned_at="now()"),  # deleted
        _memory(D, "e" * 64),  # revised since it typed its entities
        _memory(E, SHA[E], status="'superseded'"),
        _memory(F, SHA[F], status="'rejected'"),
        _memory(G, SHA[G], sensitivity="'high'"),
        _memory(H, SHA[H], expires_at="now() - INTERVAL 1 DAY"),
        _memory(J, SHA[J], valid_to="now() - INTERVAL 1 DAY"),
    )
    await ch.insert(
        "loom.entity_type_rows",
        [
            _row("maria", "person", A),
            _row("maria", "person", A),  # a replay
            _row("billing api", "service", A),
            _row("maria", "team", B),
            *(_row("maria", "team", m) for m in (C, D, E, F, G, H)),
            _row("atlas", "team", D),
            _row("ledger", "service", J),
            _row("maria", "person", B, org="other"),
            # Read without the org filter, these two would type `ledger` `team` in org `o`.
            _row("ledger", "team", J, org="other"),
            _row("ledger", "team", A, org="other"),
        ],
    )
    entities = ["maria", "billing api", "atlas", "ledger", "nobody"]

    async def types() -> dict[str, str]:
        return await entity_type_rows.entity_types(ch, org="o", namespace="n", entities=entities)

    # One vote each for `person` and `team`: the deleted, revised, retired, 'high' and
    # expired rows do not count, the replay counts once, and the first by name wins the
    # tie. A row whose validity window has ended still types its entity.
    assert await types() == {
        "maria": "person",
        "billing api": "service",
        "ledger": "service",
    }
    # A tombstoned type is not served, though another namespace and another org accept it.
    await ch.execute(_accept("service", ns="elsewhere"))
    await ch.execute(_accept("service", org="other"))
    await ch.execute(_accept("person", "service", status="tombstoned", at="now() + 1"))
    assert await types() == {"maria": "team"}
    # Restoring the value that typed `atlas` brings its vote back.
    await ch.execute(_memory(D, SHA[D], version=2))
    assert await types() == {"maria": "team", "atlas": "team"}


@pytest.mark.asyncio
async def test_an_entity_typed_in_more_rows_than_the_sample_is_voted_on_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = (A, B, C, D, E, F, G, H, J)
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_type_rows"),
        ddl("namespace_ontology"),
        _accept("person", "team"),
        *(_memory(m, SHA[m]) for m in ids),
    )
    await ch.insert(
        "loom.entity_type_rows",
        [
            *(_row("maria", "team" if m in (D, B, H) else "person", m) for m in ids),
            _row("atlas", "team", A),
        ],
    )

    async def types() -> dict[str, str]:
        return await entity_type_rows.entity_types(
            ch, org="o", namespace="n", entities=["maria", "atlas"]
        )

    assert await types() == {"maria": "person", "atlas": "team"}
    # Six rows say `person` and three `team`; by cityHash64 of the id, the first three are
    # D, B and H, which say `team`.
    monkeypatch.setattr(entity_type_rows, "VOTE_SAMPLE", 3)
    assert await types() == {"maria": "team", "atlas": "team"}


@pytest.mark.asyncio
async def test_a_revised_rows_older_types_take_no_place_in_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = (A, B, C, D, E, F, G, H, J)
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_type_rows"),
        ddl("namespace_ontology"),
        _accept("person", "team"),
        *(_memory(m, SHA[m]) for m in ids),
    )
    await ch.insert(
        "loom.entity_type_rows",
        [
            *(_row("maria", "team" if m in (B, H) else "person", m) for m in ids),
            # Three earlier versions of D, first by the hash: their rows no longer vote.
            *(_row("maria", "person", D, sha=c * 64) for c in "efa"),
            _row("maria", "person", D),  # a replay
        ],
    )

    async def types() -> dict[str, str]:
        return await entity_type_rows.entity_types(ch, org="o", namespace="n", entities=["maria"])

    assert await types() == {"maria": "person"}
    # The three rows are D, B and H, each once: `team` two votes to one. Taking type rows
    # instead, D's five would fill the sample.
    monkeypatch.setattr(entity_type_rows, "VOTE_SAMPLE", 3)
    assert await types() == {"maria": "team"}


@pytest.mark.asyncio
async def test_a_row_whose_value_was_given_two_types_votes_once(tmp_path: Path) -> None:
    """A's value typed `team` by one extraction and `service` by a later one: A votes for
    `service`, the first by name, and ties B's `team`, which the name order breaks."""
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_type_rows"),
        ddl("namespace_ontology"),
        _accept("service", "team"),
        _memory(A, SHA[A]),
        _memory(B, SHA[B]),
    )
    await ch.insert(
        "loom.entity_type_rows",
        [_row("ledger", "team", A), _row("ledger", "service", A), _row("ledger", "team", B)],
    )
    got = await entity_type_rows.entity_types(ch, org="o", namespace="n", entities=["ledger"])
    assert got == {"ledger": "service"}  # counting A for both would give `team` two votes


@pytest.mark.asyncio
async def test_past_its_row_cap_the_type_read_fails_and_the_page_has_no_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import facts

    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_type_rows"),
        ddl("namespace_ontology"),
        _accept("person"),
        *(_memory(m, SHA[m]) for m in (A, B, C)),
    )
    await ch.insert("loom.entity_type_rows", [_row("maria", "person", m) for m in (A, B, C)])

    async def accepts(org: str, namespace: str) -> tuple[OntologyEntry, ...]:
        return (OntologyEntry("entity_type", "person", "", ""),)

    monkeypatch.setattr(namespace_ontology, "load_ontology", accepts)
    noted: list[str] = []
    monkeypatch.setattr(facts.degradations, "partial", lambda op, reason, *_a: noted.append(reason))
    scope = SimpleNamespace(org="o", namespace="n")
    names = EntityIdentity("o", "n")
    assert await facts.cluster_types(ch, scope, ["maria"], names, op="facts.list") == {
        "maria": "person"
    }
    # Three type rows, read three times, and their memory rows: past a cap of 5 rows.
    monkeypatch.setattr(entity_type_rows, "MAX_ROWS_READ", 5)
    assert await facts.cluster_types(ch, scope, ["maria"], names, op="facts.list") == {}
    assert noted == ["entity_types_unread"]


@pytest.mark.asyncio
async def test_a_type_no_longer_accepted_counts_toward_no_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`entity_type` follows `entity` in the sort key, so the accepted types' subquery skips
    the granules that hold only a tombstoned type's rows: they count toward no cap."""
    retired = [f"00000000-0000-0000-0001-{n:012x}" for n in range(1000)]
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_type_rows"),
        ddl("namespace_ontology"),
        _accept("person"),
        _accept("service", status="tombstoned"),
        _memory(A, SHA[A]),
    )
    await ch.insert(
        "loom.entity_type_rows",
        [_row("maria", "person", A), *(_row("maria", "service", m, sha=SHA[A]) for m in retired)],
    )
    # Read three times, the 1,001 type rows alone would pass the cap; the accepted one's
    # 128-row granule does not.
    monkeypatch.setattr(entity_type_rows, "MAX_ROWS_READ", 1000)
    assert await entity_type_rows.entity_types(ch, org="o", namespace="n", entities=["maria"]) == {
        "maria": "person"
    }


@pytest.mark.asyncio
async def test_the_type_read_finds_each_memory_row_by_its_sort_key(tmp_path: Path) -> None:
    """The check reads `loom.memory` by all six columns of its sort key; a tuple missing
    one would fall back to reading the namespace."""
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_type_rows"),
        ddl("namespace_ontology"),
        _memory(A, SHA[A]),
    )
    await ch.insert("loom.entity_type_rows", [_row("maria", "person", A)])
    sent: list[tuple[str, dict[str, Any]]] = []

    class Spy:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            sent.append((sql, params))
            return []

    await entity_type_rows.entity_types(Spy(), org="o", namespace="n", entities=["maria"])
    ((sql, params),) = sent
    # EXPLAIN does not expand an IN subquery's plan: explain the `loom.memory` one itself,
    # under the statement's `WITH`.
    voting = sql[sql.index("WITH voting") : sql.index("SELECT entity, first_type")]
    start = sql.index("SELECT memory_id, content_sha256 FROM loom.memory")
    check = sql[start : sql.rindex(")", start, sql.index("GROUP BY"))]
    plan = "\n".join(
        r["explain"]
        for r in await ch.query_all(f"EXPLAIN indexes = 1 {voting}{check}", params=params)
    )
    pk = plan[plan.index("PrimaryKey") :]
    keys = pk[pk.index("Keys:") : pk.index("Condition:")].split()[1:]
    assert keys == ["org", "namespace", "agent", "user_id", "session_id", "memory_key"], plan


@pytest.mark.asyncio
async def test_the_ontology_read_cuts_a_types_description_on_a_character(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = KeptCH(tmp_path, ddl("namespace_ontology"))
    entry = {"org": "o-cut", "namespace": "n", "status": "accepted"}
    await ch.insert(
        "loom.namespace_ontology",
        [
            {**entry, "kind": "relation_verb", "name": "own_by", "description": "who owns it"},
            {**entry, "kind": "entity_type", "name": "team", "description": "é" * 200},
            {**entry, "kind": "entity_type", "name": "person", "description": "a human"},
            {**entry, "kind": "entity_type", "name": "gone", "status": "tombstoned"},
        ],
    )
    monkeypatch.setattr(ontology_store, "_default_client", lambda: ch)
    namespace_ontology._ontology_cache.clear()
    # 160 characters of two bytes each, none split; a verb's description is unused; by
    # kind, then name; a tombstoned entry is not read.
    assert await namespace_ontology.load_ontology("o-cut", "n") == (
        OntologyEntry("entity_type", "person", "a human", ""),
        OntologyEntry("entity_type", "team", "é" * 160, ""),
        OntologyEntry("relation_verb", "own_by", "", ""),
    )
