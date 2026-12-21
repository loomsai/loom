"""Decision versions, the people read and the record rewrites on the real schema
(`server.memory.app.decision_versions_read`, `server.memory.app.decision_people_read`,
`records.write_closed_record`, `records.restamp_records` and
`decision_sources.stamp_versions`).

A single-version decision reads as one current version with its edges. The people read
finds a key by a people tag through the tags bloom index and pages by key. A closed record
joins the key and leaves its active one. A rewrite keeps the record id and queues no
mutation unless it is the erasure form, and the record-time history still serves what it
served before it. A status swap whose record moved after the call's read leaves every
record. The erasure form deletes every lower row of its records with one
statement a table. The decision history's newest record and ordinal hold across a closed
record and a rewrite, and on keys holding only unstamped records they answer as before.

Handlers run in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now, utc_now
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.app import records as record_app
from server.memory.app.decision_people_read import naming
from server.memory.app.decision_versions_read import versions
from server.memory.domain.decision_schema import OWNER_TAG, SCHEMA_NAME
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import (
    decision_people,
    decision_sources,
    next_version,
    record_rewrites,
    records,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "decisions"
AGENT = "claude-code"
URI = "design/rollout.md"
RECORD_TABLES = ("memory_records", "memory_record_fields", "memory_record_versions")


@pytest.fixture
async def org() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    return unique_org("dreads")


async def _decide(org: str, scenario: str, outcome: str = "Blue-green", **kw: Any) -> str:
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=NS,
            agent=AGENT,
            category="deploy",
            scenario=scenario,
            reasoning="A failed release rolls back in seconds.",
            outcome=outcome,
            alternatives=["canary: no traffic split yet"],
            **kw,
        )
    )
    return str(out.memory_key)


async def _records(org: str, key: str) -> dict[str, dict[str, Any]]:
    """record id -> the key's decision record at its latest version, any status."""
    rows = await get_client().query_all(
        "SELECT toString(record_id) AS rid, toString(status) AS state, record_json, valid_at,"
        " valid_to, tombstoned_at, version FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND memory_key = {key:String}",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME, "key": key},
    )
    return {str(r["rid"]): dict(r) for r in rows}


async def _active(org: str, key: str) -> tuple[str, dict[str, Any]]:
    (rid,) = [rid for rid, r in (await _records(org, key)).items() if r["state"] == "active"]
    return rid, json.loads((await _records(org, key))[rid]["record_json"])


async def _closed(
    org: str, key: str, record: dict[str, Any], *, said: datetime, **changed: Any
) -> str:
    """A superseded version of the key written beside its active one, said at `said`,
    holding `record` with `changed` over it."""
    fields = {
        name: RecordFieldInput(value=value)
        for name, value in (record | changed).items()
        if value not in (None, "")
    }
    return await record_app.write_closed_record(
        MemoryRecordWriteInput(
            org=org,
            namespace=NS,
            schema_name=SCHEMA_NAME,
            memory_key=key,
            agent=AGENT,
            fields=fields,
            valid_at=said.replace(tzinfo=None, microsecond=0),
        )
    )


async def _history(org: str, key: str) -> records.RecordHistory:
    return (await records.decision_record_history(org, NS, [key]))[key]


async def _count(sql: str, params: dict[str, Any]) -> int:
    row = await get_client().query_one(f"SELECT count() AS n FROM {sql}", params)
    return int((row or {}).get("n") or 0)


async def _mutations(org: str) -> int:
    """Mutations of the record tables whose statement names the org."""
    return await _count(
        "system.mutations WHERE database = 'loom' AND table IN {tables:Array(String)}"
        " AND position(command, {org:String}) > 0",
        {"tables": [*RECORD_TABLES, "memory_record_conflicts"], "org": org},
    )


async def _edge(org: str, key: str, quotes: list[Quote], **over: Any) -> LineageEdge:
    """A live edge of the key's decision row citing `URI`, written to the store and read
    back at its stored version."""
    from server.memory.app import decision_lineage
    from server.memory.store import memory_rows_by_identity_keys

    ident = (org, NS, AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    fresh = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=NS,
        source_uri=URI,
        section="Rollout",
        doc_revision=1,
        doc_metadata={},
        quotes=quotes,
        check_flags=(),
    )
    await decision_sources.write_edges([replace(fresh, **over)])
    (stored,) = (await decision_sources.edges_of_decisions(org, [fresh.key]))[fresh.key]
    return stored


def _quote(text: str, record_id: str = "") -> Quote:
    return Quote(text, None, "", None, None, None, "", record_id=record_id)


async def test_a_single_version_decision_reads_as_one_current_version_with_its_edges(
    org: str,
) -> None:
    """Fails when a decision that never changed reads as anything but one current active
    version holding its texts, its edge and the memory version it was written with."""
    key = await _decide(org, f"How releases roll out {uuid.uuid4().hex[:6]}")
    rid, _record = await _active(org, key)
    edge = await _edge(org, key, [_quote("Blue-green")])
    head = await get_client().query_one(
        "SELECT version FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {key:String}",
        {"org": org, "ns": NS, "key": key},
    )
    assert head is not None

    (version,) = (await versions(org, NS, [key]))[key]
    assert (version.version_id, version.status, version.current) == (rid, "active", True)
    assert version.texts["outcome"] == "Blue-green"
    assert [(e.source_uri, e.record_ids) for e in version.edges] == [(URI, ())]
    assert version.edges[0].quotes == edge.quotes
    assert version.memory_versions == (int(head["version"]),)
    assert (version.source_gone, version.scrubbed, version.proposal) == (False, False, False)
    assert await versions(org, NS, [f"{key}-none"]) == {}


async def test_naming_finds_a_key_by_its_owner_tag_through_the_bloom_index_and_pages(
    org: str, ch_client: Any
) -> None:
    """Fails when the people read misses a key whose row carries an owner tag, an expired
    row included, finds a deleted one, does not use the tags index, or repeats or skips a
    key across pages."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete
    from server.memory.store import lifecycle

    keys = sorted(
        [await _decide(org, f"Who owns step {n} {uuid.uuid4().hex[:6]}") for n in range(3)]
    )
    # The second key's row has expired: an erasure of the person must still reach it.
    expired = {keys[1]: {"expires_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)}}
    for key in keys:
        row = await get_client().query_one(
            "SELECT toString(memory_id) AS id, tags FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
            {"org": org, "ns": NS, "key": key},
        )
        assert row is not None
        update: dict[str, Any] = {"tags": [*row["tags"], f"{OWNER_TAG}k-ana"]}
        update |= expired.get(key, {})
        assert await lifecycle.write_versions_by_ids(
            org, [row["id"]], lambda _r, update=update: update, namespace=NS
        )
    await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=NS, agent=AGENT, memory_key=keys[2])
    )

    first = await naming(org, [NS], ["k-ana", "k-ben"], limit=1)
    assert [(n.memory_key, n.fields) for n in first] == [(keys[0], frozenset({"owner"}))]
    rest = await naming(org, [NS], ["k-ana"], limit=5, after=(NS, first[0].memory_key))
    assert [n.memory_key for n in rest] == [keys[1]]
    assert await naming(org, [NS], ["k-ana"], fields=frozenset({"decision_maker"}), limit=5) == []

    params = {
        "org": org,
        "nss": [NS],
        "tags": [f"{OWNER_TAG}k-ana"],
        "after_ns": "",
        "after_key": "",
        "lim": 5,
    }
    plan = [
        str(r[0])
        for r in ch_client.query(
            f"EXPLAIN indexes = 1 {decision_people._NAMING}", parameters=params
        ).result_rows
    ]
    assert any("tags_skip" in line for line in plan), plan


async def test_a_closed_record_joins_the_key_and_leaves_its_active_one(org: str) -> None:
    """Fails when a closed record replaces or closes the active one, lands without its
    field rows, or does not read as an earlier, not current, version."""
    scenario = f"Which queue holds retries {uuid.uuid4().hex[:6]}"
    key = await _decide(org, scenario)
    rid, record = await _active(org, key)
    said = utc_now() - timedelta(days=3)
    closed = await _closed(org, key, record, said=said, outcome="One queue a tenant")

    stored = await _records(org, key)
    assert {r: (stored[r]["state"], stored[r]["valid_to"]) for r in stored} == {
        rid: ("active", None),
        closed: ("superseded", None),
    }
    fields = await get_client().query_all(
        "SELECT field_name, value_string FROM loom.memory_record_fields FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND record_id = {rid:UUID}",
        {"org": org, "ns": NS, "rid": closed},
    )
    assert {str(f["field_name"]): str(f["value_string"]) for f in fields}["outcome"] == (
        "One queue a tenant"
    )
    read = (await versions(org, NS, [key]))[key]
    assert [(v.version_id, v.status, v.current) for v in read] == [
        (closed, "superseded", False),
        (rid, "active", True),
    ]
    # A closed record said after the active one's write stays behind it: the active
    # record is current, as the record history answers it.
    later = await _closed(org, key, record, said=utc_now() + timedelta(days=1))
    read = (await versions(org, NS, [key]))[key]
    assert [(v.version_id, v.current) for v in read] == [
        (closed, False),
        (rid, True),
        (later, False),
    ]
    assert json.loads((await _history(org, key)).newest_json) == record


async def test_a_rewrite_keeps_the_id_and_sets_only_what_it_names(org: str) -> None:
    """Fails when a rewrite mints a record, drops a stored `valid_to`, status or
    `tombstoned_at` it did not name, ignores one it named, lets a key hold two active
    records, or lands half of a status swap whose other record moved since its read."""
    key = await _decide(org, f"Where audit logs live {uuid.uuid4().hex[:6]}")
    rid, record = await _active(org, key)
    closed = await _closed(org, key, record, said=utc_now() - timedelta(days=2))
    ends = datetime(2026, 1, 5, 12, 0, 0)

    changed = {rid: record_app.RecordChange(record | {"owner": "Ana"})}
    changed[closed] = record_app.RecordChange(record, valid_to=ends)
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, changed) == 2
    stored = await _records(org, key)
    assert set(stored) == {rid, closed}
    assert json.loads(stored[rid]["record_json"])["owner"] == "Ana"
    assert (stored[rid]["state"], stored[rid]["valid_to"], stored[rid]["tombstoned_at"]) == (
        "active",
        None,
        None,
    )
    assert (stored[closed]["state"], stored[closed]["valid_to"]) == ("superseded", ends)

    with pytest.raises(record_app.SecondActiveRecordError):
        await record_app.restamp_records(
            org, NS, SCHEMA_NAME, key, {closed: record_app.RecordChange(record, status="active")}
        )
    read = {r: int(v["version"]) for r, v in (await _records(org, key)).items()}
    half = {
        closed: record_app.RecordChange(record, status="active", read_version=read[closed] - 1),
        rid: record_app.RecordChange(record, status="superseded", read_version=read[rid]),
    }
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, half) == 0
    stored = await _records(org, key)
    assert {r: stored[r]["state"] for r in stored} == {closed: "superseded", rid: "active"}
    swap = {
        closed: record_app.RecordChange(record, status="active", valid_to=None),
        rid: record_app.RecordChange(record, status="superseded", valid_to=ends),
    }
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, swap) == 2
    stored = await _records(org, key)
    assert {r: stored[r]["state"] for r in stored} == {closed: "active", rid: "superseded"}

    retire = {rid: record_app.RecordChange(record, status="tombstoned")}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, retire) == 1
    stored = await _records(org, key)
    assert stored[rid]["state"] == "tombstoned" and stored[rid]["tombstoned_at"] is not None
    assert stored[rid]["valid_to"] == ends


async def test_a_swap_over_a_write_that_landed_after_its_read_leaves_every_record(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a status swap lands half because the record it retires was superseded
    between the call's read and its insert: the record it promotes would stand active
    beside the newer write's."""
    key = await _decide(org, f"Where build caches live {uuid.uuid4().hex[:6]}")
    rid, record = await _active(org, key)
    closed = await _closed(org, key, record, said=utc_now() - timedelta(days=2))
    read = record_rewrites.stored

    async def read_then_superseded(*args: Any, **kwargs: Any) -> Any:
        out = await read(*args, **kwargs)
        now = naive_utc_now()
        await records.supersede_active_record(
            org, NS, SCHEMA_NAME, key, close_at=now, version=next_version(), now=now
        )
        return out

    monkeypatch.setattr(record_rewrites, "stored", read_then_superseded)
    swap = {
        closed: record_app.RecordChange(record, status="active"),
        rid: record_app.RecordChange(record, status="superseded"),
    }
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, swap) == 0
    stored = await _records(org, key)
    assert {r: stored[r]["state"] for r in stored} == {closed: "superseded", rid: "superseded"}


async def test_a_rewrite_queues_no_mutation_and_the_record_time_history_keeps_the_old_record(
    org: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a rewrite sends a mutation, leaves FINAL serving two rows of a record or
    a field, changes what a read at an earlier record time serves or which records its
    filter matches, overwrites a record stored at another version than the one its change
    was built from, empties a required field, or stores a list as a field's text."""
    key = await _decide(org, f"How long traces are kept {uuid.uuid4().hex[:6]}")
    rid, record = await _active(org, key)
    await asyncio.sleep(0.05)
    before = utc_now()
    await asyncio.sleep(0.05)
    mutations = await _mutations(org)
    held = (await _records(org, key))[rid]["version"]

    change = record_app.RecordChange(record | {"outcome": "Thirty days"}, read_version=held)
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, {rid: change}) == 1
    assert await _mutations(org) == mutations
    params = {"org": org, "ns": NS, "rid": rid}
    assert (
        await _count(
            "loom.memory_records FINAL WHERE org = {org:String} AND namespace = {ns:String}"
            " AND record_id = {rid:UUID}",
            params,
        )
        == 1
    )
    fields = await get_client().query_all(
        "SELECT field_name, count() AS n, any(value_string) AS value"
        " FROM loom.memory_record_fields FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND record_id = {rid:UUID} GROUP BY field_name",
        params,
    )
    assert {int(f["n"]) for f in fields} == {1}
    assert {str(f["field_name"]): str(f["value"]) for f in fields}["outcome"] == "Thirty days"

    query = MemoryRecordQueryInput(org=org, namespace=NS, schema_name=SCHEMA_NAME)
    (now,) = (await record_app.handle_memory_record_query(query)).rows
    (then,) = (
        await record_app.handle_memory_record_query(
            query.model_copy(update={"known_as_of": before})
        )
    ).rows
    assert (now.record_id, now.record["outcome"]) == (rid, "Thirty days")
    assert (then.record_id, then.record["outcome"]) == (rid, "Blue-green")
    # A field filter at the earlier time judges the record as it served it then.
    for outcome, at, found in (
        ("Blue-green", before, [rid]),
        ("Thirty days", before, []),
        ("Thirty days", None, [rid]),
    ):
        filtered = query.model_copy(update={"filters": {"outcome": outcome}, "known_as_of": at})
        rows = (await record_app.handle_memory_record_query(filtered)).rows
        assert [r.record_id for r in rows] == found, (outcome, at)

    stale = record_app.RecordChange(record | {"outcome": "Ninety days"}, read_version=held)
    with caplog.at_level(logging.WARNING, logger=record_app.__name__):
        assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, {rid: stale}) == 0
    assert "left 1 of 1" in caplog.text
    assert json.loads((await _records(org, key))[rid]["record_json"])["outcome"] == "Thirty days"

    emptied = record_app.RecordChange(record | {"outcome": ""})
    with pytest.raises(HTTPException) as refused:
        await record_app.restamp_records(org, NS, SCHEMA_NAME, key, {rid: emptied})
    assert refused.value.status_code == 400
    assert refused.value.detail["code"] == "MISSING_REQUIRED_FIELD"
    listed = record_app.RecordChange(record | {"outcome": ["Thirty days", "Ninety days"]})
    with pytest.raises(TypeError):
        await record_app.restamp_records(org, NS, SCHEMA_NAME, key, {rid: listed})
    assert json.loads((await _records(org, key))[rid]["record_json"])["outcome"] == "Thirty days"


async def test_the_erasure_form_deletes_every_lower_row_with_one_statement_a_table(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a scrub leaves a lower row of one of its records in a record table or a
    conflict row naming one, sends more than one delete a table for 50 records, or refuses
    to empty a required field."""
    key = await _decide(org, f"Which region serves Europe {uuid.uuid4().hex[:6]}")
    _rid, record = await _active(org, key)
    said = utc_now() - timedelta(days=30)
    closed = [
        await _closed(org, key, record, said=said + timedelta(minutes=n), outcome=f"Region {n}")
        for n in range(50)
    ]
    await get_client().insert(
        "loom.memory_record_conflicts",
        [
            {
                "org": org,
                "namespace": NS,
                "schema_name": SCHEMA_NAME,
                "memory_key": key,
                "field_name": "outcome",
                "prior_value": '"Region 0"',
                "incoming_value": '"Region 1"',
                "prior_record_id": closed[0],
                "incoming_record_id": closed[1],
                "prior_memory_id": None,
                "incoming_memory_id": None,
                "detected_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
                "resolved_at": None,
                "version": 1,
                "tombstoned_at": None,
            }
        ],
    )
    client = get_client()
    sent: list[str] = []
    execute = client.execute

    async def counted(sql: str, *args: Any, **kw: Any) -> Any:
        sent.append(sql.lstrip())
        return await execute(sql, *args, **kw)

    monkeypatch.setattr(client, "execute", counted)
    changes = {
        rid: record_app.RecordChange(record | {"outcome": "", "scrubbed": True}) for rid in closed
    }
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, changes, scrub=True) == 50
    monkeypatch.undo()

    deletes = sorted(s.split()[2] for s in sent if s.startswith("DELETE FROM"))
    assert deletes == sorted(f"loom.{t}" for t in (*RECORD_TABLES, "memory_record_conflicts"))
    stored = await _records(org, key)
    top = stored[closed[0]]["version"]
    params = {"org": org, "ns": NS, "ids": closed, "top": top}
    for table in RECORD_TABLES:
        assert (
            await _count(
                f"loom.{table} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
                " AND record_id IN {ids:Array(UUID)} AND version < {top:UInt64}",
                params,
            )
            == 0
        ), table
    assert (
        await _count(
            "loom.memory_record_conflicts WHERE org = {org:String} AND namespace = {ns:String}",
            params,
        )
        == 0
    )
    assert await _mutations(org) >= 4
    outcome = await get_client().query_all(
        "SELECT toString(value_state) AS state FROM loom.memory_record_fields FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND record_id IN {ids:Array(UUID)} AND field_name = 'outcome'",
        params,
    )
    assert [str(r["state"]) for r in outcome] == ["absent"] * 50
    assert {json.loads(stored[r]["record_json"])["outcome"] for r in closed} == {""}


async def test_stamp_versions_empties_only_the_quotes_of_the_versions_named(org: str) -> None:
    """Fails when a version stamp leaves a quote that supports only stamped versions, empties
    another version's quote, empties the speaker while a quote of another version stays,
    keeps it once no quote is left, or rewrites an edge it changes nothing on."""
    key = await _decide(org, f"Who reviews schema changes {uuid.uuid4().hex[:6]}")
    rid, record = await _active(org, key)
    closed = await _closed(org, key, record, said=utc_now() - timedelta(days=1))
    edge = await _edge(
        org,
        key,
        [_quote("Two reviewers", closed), _quote("One reviewer", rid)],
        record_ids=(closed, rid),
        speaker="Ben",
        speaker_keys=("k-ben",),
    )

    stamp = decision_sources.stamp_versions
    assert await stamp(org, edge.key, [closed], active_id=rid, cause="redact") == 1
    (once,) = (await decision_sources.edges_of_decisions(org, [edge.key]))[edge.key]
    assert [(q.text, q.record_id) for q in once.quotes] == [("One reviewer", rid)]
    assert (once.speaker, once.speaker_keys, once.cause) == ("Ben", ("k-ben",), "redact")
    # Stamped again, the edge holds nothing of that version: it is not rewritten.
    assert await stamp(org, edge.key, [closed], active_id=rid, cause="again") == 0
    (still,) = (await decision_sources.edges_of_decisions(org, [edge.key]))[edge.key]
    assert (still.version, still.cause) == (once.version, "redact")
    # The last quote goes with the second version, and the speaker with it.
    assert await stamp(org, edge.key, [rid], active_id=rid, cause="redact") == 1
    (twice,) = (await decision_sources.edges_of_decisions(org, [edge.key]))[edge.key]
    assert (twice.quotes, twice.speaker, twice.speaker_keys) == ((), "", ())
    assert (twice.state, twice.source_uri, twice.record_ids) == (
        edge.state,
        edge.source_uri,
        (closed, rid),
    )


async def test_the_newest_record_and_ordinal_hold_across_a_closed_record_and_a_rewrite(
    org: str,
) -> None:
    """Fails when an earlier-said closed record storing the current ordinal, or a rewrite
    of it, moves the key's newest record, its version, its ordinal or its state."""
    from server.memory.app.decision_targets import key_states

    key = await _decide(org, f"How the cache is warmed {uuid.uuid4().hex[:6]}")
    _rid, record = await _active(org, key)
    first = await _history(org, key)
    state = (await key_states(org, NS, [key]))[key]
    closed = await _closed(
        org, key, record, said=utc_now() - timedelta(days=5), revision=first.ordinal
    )
    stamped = record | {"revision": first.ordinal, "outcome": "Lazy fill"}
    change = {closed: record_app.RecordChange(stamped)}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, change) == 1

    after = await _history(org, key)
    assert (after.newest_json, after.newest_version, after.ordinal) == (
        first.newest_json,
        first.newest_version,
        first.ordinal,
    )
    now = (await key_states(org, NS, [key]))[key]
    assert (now.ordinal, now.claims, now.outcome) == (state.ordinal, state.claims, state.outcome)


async def test_the_ordinal_is_the_highest_revision_a_record_stores(org: str) -> None:
    """Fails when a scrub lowers the ordinal of records that store their revision, or a
    rewrite that makes an earlier record current at a higher revision does not raise it."""
    key = await _decide(org, f"Which build cache is shared {uuid.uuid4().hex[:6]}")
    rid, record = await _active(org, key)
    said = utc_now() - timedelta(days=4)
    one = await _closed(org, key, record, said=said, revision=1)
    two = {rid: record_app.RecordChange(record | {"revision": 2})}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, two) == 1
    assert (await _history(org, key)).ordinal == 2

    scrub = {one: record_app.RecordChange(record | {"revision": 1, "scrubbed": True})}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, scrub, scrub=True) == 1
    assert (await _history(org, key)).ordinal == 2

    current = {
        one: record_app.RecordChange(record | {"revision": 3}, status="active", valid_to=None),
        rid: record_app.RecordChange(record | {"revision": 2}, status="superseded"),
    }
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, current) == 2
    history = await _history(org, key)
    assert history.ordinal == 3
    assert json.loads(history.newest_json)["revision"] == 3


async def test_a_key_of_unstamped_records_counts_them_until_a_stamped_one_lands(
    org: str,
) -> None:
    """Fails when a key written by decision.record alone (two revisions, then a delete)
    answers another newest record or ordinal than the latest record and the count of its
    record ids, or when a stamped record does not set the ordinal."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    scenario = f"Which retry budget applies {uuid.uuid4().hex[:6]}"
    key = await _decide(org, scenario)
    await _decide(org, scenario, outcome="Three retries")
    history = await _history(org, key)
    assert history.ordinal == 2
    assert json.loads(history.newest_json)["outcome"] == "Three retries"

    await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=NS, agent=AGENT, memory_key=key)
    )
    deleted = await _history(org, key)
    assert deleted.ordinal == 2
    assert json.loads(deleted.newest_json)["outcome"] == "Three retries"
    assert {r["state"] for r in (await _records(org, key)).values()} == {
        "superseded",
        "tombstoned",
    }

    record = json.loads(deleted.newest_json)
    await _closed(org, key, record, said=utc_now() - timedelta(days=9), revision=7)
    assert (await _history(org, key)).ordinal == 7
