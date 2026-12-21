"""The erasure of a code namespace deletes the vocabulary refs anchored in it, the copied
declaration heads and member lines with them: the saga step `ontology_code_refs.purge`
runs right after `code_index.purge`, takes the refs leases of the scope's code namespaces
that hold rows or owed items (and none for a scope that holds neither), deletes every
version in one lightweight delete and forgets the owed items; a lease held past its wait
raises so the saga runs the step again; and the census counts the table by code
namespace in a namespace scope only."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import leases as core_leases
from server.erasure.app import saga_steps
from server.erasure.store import census, mutations
from server.identity.app import ontology_refs as refs
from tests.unit.ch_fake import RecordingCH
from tests.unit.ontology_refs_fake import CNS, ORG, Leases, RefsTable, row

OTHER = "code-other"
STEP = "ontology_code_refs.purge"


@pytest.fixture
def leases(monkeypatch: pytest.MonkeyPatch) -> Leases:
    return Leases(monkeypatch)


@pytest.fixture
def owed(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The owed items, as the worker cursors hold them."""
    import json

    items: dict[str, str] = {}

    async def read(prefix: str, *, namespace: str) -> dict[str, str]:
        return {k: v for k, v in items.items() if k.startswith(prefix)}

    async def delete(keys: list[str], *, namespace: str) -> None:
        for k in keys:
            items.pop(k, None)

    monkeypatch.setattr(refs.code, "worker_cursors", read)
    monkeypatch.setattr(refs.code, "delete_worker_cursors", delete)
    for cns in (OTHER,):
        item = {"org": ORG, "code_namespace": cns, "namespace": "eng", "kind": "entity_type"}
        items[f"{refs.OWED_PREFIX}{ORG}/{cns}/1"] = json.dumps(item | {"name": "plan"})
    return items


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> tuple[RecordingCH, list[dict[str, Any]]]:
    """The count each delete reads first (3 rows), and the lightweight deletes sent."""
    ch = RecordingCH().on("SELECT count() AS n FROM loom.ontology_code_refs", [{"n": 3}])
    ch.install(monkeypatch)
    sent: list[dict[str, Any]] = []

    async def lightweight(table: str, *, where: str, params: dict[str, Any], **_: Any) -> None:
        sent.append({"table": table, "where": where, "params": params})

    monkeypatch.setattr(mutations, "run_lightweight_delete", lightweight)
    return ch, sent


def test_the_step_runs_right_after_the_code_index_purge_in_every_namespace_erasure() -> None:
    late = [name for name, _ in saga_steps._LATE_STEPS_NS]
    assert late[-2:] == ["code_index.purge", STEP]
    names = [name for name, _ in saga_steps.NAMESPACE_STEPS]
    assert names.index(STEP) == names.index("code_index.purge") + 1
    assert "loom.ontology_code_refs" in mutations.LIGHTWEIGHT_PURGE_TABLES


async def test_the_step_deletes_the_rows_and_owed_items_under_the_leases(
    monkeypatch: pytest.MonkeyPatch,
    leases: Leases,
    owed: dict[str, str],
    deletes: tuple[RecordingCH, list[dict[str, Any]]],
) -> None:
    table = RefsTable(monkeypatch)
    table.put(row())  # CNS holds a row; OTHER only an owed item; "code-empty" neither
    n = await saga_steps._step_purge_ontology_code_refs_by_ns(ORG, ["code-empty", OTHER, CNS])
    assert n == 3
    assert leases.taken == sorted([refs.lease_name(ORG, CNS), refs.lease_name(ORG, OTHER)])
    assert set(leases.waits) == {refs.PURGE_LEASE_WAIT_S}
    _ch, sent = deletes
    [delete] = sent
    assert delete["table"] == "loom.ontology_code_refs"
    assert "code_namespace IN {ns:Array(String)}" in delete["where"]
    assert delete["params"]["ns"] == sorted([CNS, OTHER])
    assert owed == {}


async def test_a_scope_with_no_row_and_no_owed_item_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch,
    leases: Leases,
    owed: dict[str, str],
    deletes: tuple[RecordingCH, list[dict[str, Any]]],
) -> None:
    RefsTable(monkeypatch)
    assert await saga_steps._step_purge_ontology_code_refs_by_ns(ORG, "code-empty") == 0
    assert (leases.taken, deletes[1]) == ([], [])


async def test_a_lease_held_past_the_wait_raises_for_the_saga_to_run_it_again(
    monkeypatch: pytest.MonkeyPatch,
    leases: Leases,
    owed: dict[str, str],
    deletes: tuple[RecordingCH, list[dict[str, Any]]],
) -> None:
    table = RefsTable(monkeypatch)
    table.put(row())
    leases.busy.add(refs.lease_name(ORG, CNS))
    with pytest.raises(core_leases.LeaseBusy):
        await saga_steps._step_purge_ontology_code_refs_by_ns(ORG, CNS)
    assert (table.live() != [], deletes[1]) == (True, [])


def test_the_census_counts_the_table_by_code_namespace_in_a_namespace_scope_only() -> None:
    assert census.scope_predicate("loom.ontology_code_refs", "namespace") is not None
    assert "code_namespace = {ns:String}" in str(
        census.scope_predicate("loom.ontology_code_refs", "namespace")
    )
    assert "loom.ontology_code_refs" in census.census_tables("namespace")
    assert "loom.ontology_code_refs" not in census.census_tables("user_id")
    assert "loom.ontology_code_refs" not in census.namespace_tables()
    assert census.step_owners("namespace")[STEP] == ("loom.ontology_code_refs",)
