"""The delete of a drop of undeclared edge links: how many statements it sends, and
which rows, values and entities each one names. Every statement is a mutation that
rewrites the parts holding a matching row, and none is a lightweight delete: the
table carries a projection."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.ch_params import fits
from server.memory.store import edge_row_links
from tests.unit.ch_fake import RecordingCH

_DELETE = "ALTER TABLE loom.entity_edge_rows DELETE"
_NAMES = [f"person {n}" for n in range(10)]
_PAIRS = [(a, b) for i, a in enumerate(_NAMES) for b in _NAMES[i + 1 :]]


def _ids(count: int) -> list[str]:
    return sorted(str(uuid.UUID(int=n + 1)) for n in range(count))


def _sha(memory_id: str) -> str:
    return memory_id.replace("-", "") * 2


async def test_a_drop_of_hundreds_of_rows_mined_links_sends_one_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the drop names every link: 300 rows of ten entities hold 13,500 links,
    # which is one statement per parameter batch of them.
    from server.memory.app import edge_links, projections

    async def nothing(*a: Any, **kw: Any) -> list[str]:
        return []

    monkeypatch.setattr(projections, "end_edges", nothing)
    monkeypatch.setattr(edge_links, "_restore_kept_links", nothing)
    ids = _ids(300)
    links = [
        {"id": memory_id, "sha": _sha(memory_id), "entity_a": a, "entity_b": b}
        for memory_id in ids
        for a, b in _PAIRS
    ]
    ch = RecordingCH()
    ch.on("FROM loom.entity_edge_rows", lambda sql, params: links)
    ch.on("FROM loom.memory FINAL", lambda sql, params: [{"id": i, "entities": []} for i in ids])
    await edge_links._drop_links_of(
        SimpleNamespace(org="o", namespace="ns"),
        {memory_id: set() for memory_id in ids},
        dict.fromkeys(ids, 1),
        ch=ch,
        op="memory.bulk_set",
    )
    assert len(links) == 13_500
    (delete,) = ch.statements(_DELETE, kind="execute")
    assert delete.params == {
        "org": "o",
        "ns": "ns",
        "ids": ids,
        "values": [(memory_id, _sha(memory_id)) for memory_id in ids],
        "kept": [],
        "named": [],
    }


async def test_a_delete_of_more_rows_than_one_parameter_carries_is_split_by_row() -> None:
    # Fails when a statement binds a list ClickHouse refuses as one form field, when a
    # value is named twice or not at all, or when a row's entities travel in another
    # statement than its values: that statement would take the links the row names.
    ids = _ids(3000)
    values = [(memory_id, _sha(memory_id)) for memory_id in ids]
    ch = RecordingCH()
    await edge_row_links.delete_links_outside(
        ch,
        org="o",
        namespace="ns",
        values=values,
        kept={memory_id: {"alice", "bob"} for memory_id in ids},
        named={memory_id: {"alice", "carol"} for memory_id in ids},
    )
    deletes = ch.statements(_DELETE, kind="execute")
    assert 1 < len(deletes) < 20
    assert sorted(v for d in deletes for v in d.params["values"]) == values
    for delete in deletes:
        params = delete.params
        assert all(fits(params[name]) for name in ("ids", "values", "kept", "named"))
        rows = sorted({memory_id for memory_id, _ in params["values"]})
        assert params["ids"] == rows
        assert params["kept"] == [(i, e) for i in rows for e in ("alice", "bob")]
        assert params["named"] == [(i, e) for i in rows for e in ("alice", "carol")]


async def test_a_row_with_two_values_is_named_once_with_both() -> None:
    # Fails when the statement names a row once per value: its id and its entity lists
    # would repeat.
    (row,) = _ids(1)
    ch = RecordingCH()
    await edge_row_links.delete_links_outside(
        ch,
        org="o",
        namespace="ns",
        values=[(row, "b" * 64), (row, "a" * 64), (row, "a" * 64)],
        kept={row: {"alice"}},
        named={},
    )
    (delete,) = ch.statements(_DELETE, kind="execute")
    assert delete.params["ids"] == [row]
    assert delete.params["values"] == [(row, "a" * 64), (row, "b" * 64)]
    assert delete.params["kept"] == [(row, "alice")]
    assert delete.params["named"] == []


async def test_a_row_with_more_values_than_one_parameter_carries_is_split_by_value() -> None:
    # Fails when a row's values are bound whole: ClickHouse refuses the form field, the
    # drop is owed and its replay sends the same statement, so the links never go. Fails
    # too when a slice travels without the row's entities, which would take kept links.
    (row,) = _ids(1)
    values = [(row, f"{n:064x}") for n in range(2000)]
    ch = RecordingCH()
    await edge_row_links.delete_links_outside(
        ch,
        org="o",
        namespace="ns",
        values=values,
        kept={row: {"alice", "bob"}},
        named={row: {"alice", "carol"}},
    )
    deletes = ch.statements(_DELETE, kind="execute")
    assert len(deletes) > 1
    assert sorted(v for d in deletes for v in d.params["values"]) == values
    for delete in deletes:
        params = delete.params
        assert all(fits(params[name]) for name in ("ids", "values", "kept", "named"))
        assert params["ids"] == [row]
        assert params["kept"] == [(row, "alice"), (row, "bob")]
        assert params["named"] == [(row, "alice"), (row, "carol")]


@pytest.mark.parametrize(
    ("kept", "named", "bound"),
    [
        ({"alice", "bob"}, {"alice", "bob"}, (["alice", "bob"], [])),
        ({"alice", "bob"}, {"alice"}, (["alice", "bob"], [])),
        ({"alice"}, {"alice", "bob"}, ([], ["alice", "bob"])),
        ({"alice", "bob"}, {"alice", "carol"}, (["alice", "bob"], ["alice", "carol"])),
    ],
)
async def test_a_rows_entities_are_bound_once_unless_its_two_reads_differ(
    kept: set[str], named: set[str], bound: tuple[list[str], list[str]]
) -> None:
    # Fails when a list that keeps a pair the other does not is left out: the links of
    # that pair would go. Fails too when two equal lists are both bound, which halves
    # the rows one statement carries.
    (row,) = _ids(1)
    ch = RecordingCH()
    await edge_row_links.delete_links_outside(
        ch, org="o", namespace="ns", values=[(row, "a" * 64)], kept={row: kept}, named={row: named}
    )
    (delete,) = ch.statements(_DELETE, kind="execute")
    assert delete.params["kept"] == [(row, entity) for entity in bound[0]]
    assert delete.params["named"] == [(row, entity) for entity in bound[1]]


async def test_a_delete_of_links_is_a_mutation_that_waits_for_every_replica() -> None:
    # Fails when a delete of links is a lightweight `DELETE FROM`. That masks the links
    # in their part, and ClickHouse 26.4 builds the projection of a masked part with
    # the masked links in it, so a read by pair answers a deleted link. Fails too when
    # the statement returns before the mutation ran: the caller reads the links next.
    (row,) = _ids(1)
    ch = RecordingCH()
    await edge_row_links.delete_links(
        ch, org="o", namespace="ns", links=[(row, "a" * 64, "alice", "bob")]
    )
    await edge_row_links.delete_links_outside(
        ch, org="o", namespace="ns", values=[(row, "a" * 64)], kept={}, named={}
    )
    sent = [" ".join(call.sql.split()) for call in ch.calls]
    assert len(sent) == 2
    for sql in sent:
        assert sql.startswith(f"{_DELETE} WHERE org = {{org:String}} AND namespace = {{ns:String}}")
        assert sql.endswith("SETTINGS mutations_sync = 2")
        assert "DELETE FROM" not in sql


async def test_no_value_sends_no_delete() -> None:
    # Fails when an empty drop sends a mutation that matches nothing.
    ch = RecordingCH()
    await edge_row_links.delete_links_outside(
        ch, org="o", namespace="ns", values=[], kept={}, named={}
    )
    assert ch.calls == []


def test_the_pairs_a_delete_takes_are_inside_neither_of_the_rows_lists() -> None:
    # Fails when a pair inside one list counts as taken (the restore would write a link
    # the delete left), and when a pair across the two lists or outside both does not:
    # the delete matched its link, so the restore would leave it deleted.
    pairs = edge_row_links.pairs_outside(
        ["dave", "carol", "bob", "alice", "bob"], kept={"alice", "bob"}, named={"alice", "carol"}
    )
    assert ("alice", "bob") not in pairs  # inside the first list
    assert ("alice", "carol") not in pairs  # inside the second
    assert pairs == [
        ("alice", "dave"),  # Dave is in neither list
        ("bob", "carol"),  # each in a list, not the same one
        ("bob", "dave"),
        ("carol", "dave"),
    ]


def test_with_no_list_every_pair_of_the_entities_is_taken() -> None:
    # Fails when a row that named no entity at either read of the drop, so that the
    # delete took every link of its value, has a pair of its entities left out, or when
    # an entity is paired with itself.
    names = ["bob", "alice", "dave", "alice"]
    assert edge_row_links.pairs_outside(names, (), ()) == [
        ("alice", "bob"),
        ("alice", "dave"),
        ("bob", "dave"),
    ]
    assert edge_row_links.pairs_outside(["alice"], (), ()) == []


def test_the_unread_links_of_a_row_are_those_of_the_value_it_holds_while_high() -> None:
    # Fails when a row whose delete went in slices of values gets no link (the lists
    # are the row's, whichever slice named the value it holds), when a row made plain
    # or holding a value the delete did not name gets one, or when a pair the delete
    # left is written.
    from server.memory.app import edge_links

    row, plain, revised = _ids(3)
    held = f"{7:064x}"
    deleted = {(row, f"{n:064x}", "alice", "carol") for n in range(2000)}
    deleted.update({(plain, "a" * 64, "alice", "carol"), (revised, "a" * 64, "alice", "carol")})
    names = ["alice", "bob", "erin"]
    current = {
        row: {"sha": held, "sensitivity": "high", "entities": names},
        plain: {"sha": "a" * 64, "sensitivity": "low", "entities": names},
        revised: {"sha": "b" * 64, "sensitivity": "high", "entities": names},
    }
    lists = dict.fromkeys(current, {"alice", "bob"})
    assert edge_links._links_taken_unread(current, deleted, lists, lists) == {
        (row, held, "alice", "erin"),
        (row, held, "bob", "erin"),
    }
    # A record with no list of the delete for a row names no pair the delete took
    # unread: the row gets no link.
    assert edge_links._links_taken_unread(current, deleted, {}, {}) == set()
    assert edge_links._links_taken_unread(current, deleted, lists, {}) == set()


def test_a_restore_record_holds_the_deletes_lists_of_each_row_it_named() -> None:
    # Fails when the record of an owed restore leaves out the two entity lists of the
    # delete, or holds those of a row whose links the delete left: its replay would
    # link every pair a row names, or none.
    import json

    from server.memory.app import edge_links

    row, left = _ids(2)
    sha = "a" * 64
    drop = [(row, sha, "alice", "carol"), (left, sha, "alice", "carol")]
    kept = {row: {"bob", "alice"}, left: {"alice", "bob"}}
    named = {row: {"alice", "dave", "bob"}, left: {"alice", "bob", "carol"}}
    record = edge_links.restore_payload(drop, {drop[0]}, ["c1"], kept, named)
    payload = json.loads(json.dumps(record))
    assert payload == {
        "links": [[row, sha, "alice", "carol", True], [left, sha, "alice", "carol", False]],
        "close_ids": ["c1"],
        "kept": {row: ["alice", "bob"]},
        "named": {row: ["alice", "bob", "dave"]},
    }
    # The replay applies the rule of the direct restore to those lists: Erin is in
    # neither, and Alice and Bob are together in both.
    current = {row: {"sha": sha, "sensitivity": "high", "entities": ["alice", "bob", "erin"]}}
    assert edge_links._links_taken_unread(
        current, {drop[0]}, payload["kept"], payload["named"]
    ) == {(row, sha, "alice", "erin"), (row, sha, "bob", "erin")}
