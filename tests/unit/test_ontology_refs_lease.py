"""The refs lease of a repository's code namespace: `writer_leases` takes every lease in
sorted order and releases them at once on any exit before an insert was sent, a
refusal and a cancellation included, and leaves them to expire after one; a register
whose lease stays held leaves an owed item for every affected code namespace and never
fails; the follow slice settles each owed entry once under its lease; and two racing
registers leave the rows of the refs stored last."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.app import ontology_refs as refs
from server.identity.app.code_refs import ResolvedRef
from tests.unit.ontology_refs_fake import CNS, NS, ORG, RID, Entries, Leases, RefsTable

A = f"{RID}:models/customer.py#Customer"
B = f"{RID}:models/account.py#Account"
OTHER = "code-other"


@pytest.fixture
def leases(monkeypatch: pytest.MonkeyPatch) -> Leases:
    return Leases(monkeypatch)


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> RefsTable:
    return RefsTable(monkeypatch)


@pytest.fixture
def entries(monkeypatch: pytest.MonkeyPatch) -> Entries:
    return Entries(monkeypatch)


class Cursors:
    """The worker cursors the owed items are stored as."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.values: dict[str, str] = {}
        self.fail = False
        monkeypatch.setattr(refs.code, "write_worker_cursors", self.write)
        monkeypatch.setattr(refs.code, "worker_cursors", self.read)
        monkeypatch.setattr(refs.code, "delete_worker_cursors", self.delete)

    async def write(self, values: dict[str, str], *, namespace: str) -> None:
        assert namespace == refs.CURSOR_NS
        if self.fail:
            raise ConnectionError("cut")
        self.values |= values

    async def read(self, prefix: str, *, namespace: str) -> dict[str, str]:
        return {k: v for k, v in self.values.items() if k.startswith(prefix)}

    async def delete(self, keys: list[str], *, namespace: str) -> None:
        for k in keys:
            self.values.pop(k, None)

    def items(self) -> list[dict[str, str]]:
        return [json.loads(v) for v in self.values.values()]


@pytest.fixture
def cursors(monkeypatch: pytest.MonkeyPatch) -> Cursors:
    return Cursors(monkeypatch)


@pytest.fixture
def repos(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """CNS is RID's trunk; a stored ref resolves where it says; the refs resolved."""
    asked: list[str] = []
    monkeypatch.setattr(
        refs, "repositories_by_id", lambda _org: {RID: SimpleNamespace(code_namespace=CNS)}
    )

    async def resolve_stored(_org: str, stored: str) -> ResolvedRef:
        asked.append(stored)
        path, _, symbol = stored.partition(":")[2].partition("#")
        return ResolvedRef(
            stored, "", RID, "acme/billing", CNS, path, symbol, "class", "container", "h", "", False
        )

    async def being_erased(_org: str, _cns: str) -> bool:
        return False

    monkeypatch.setattr(refs, "resolve_stored", resolve_stored)
    monkeypatch.setattr(refs.erasing, "being_erased", being_erased)
    return asked


async def test_writer_leases_are_taken_sorted_and_released(leases: Leases) -> None:
    names = [refs.lease_name(ORG, OTHER), refs.lease_name(ORG, CNS), refs.lease_name(ORG, CNS)]
    async with refs.writer_leases(names, wait_s=2):
        pass
    assert leases.taken == sorted(set(names))
    # released in the reverse order, as the exit stack unwinds
    assert leases.released == leases.taken[::-1]
    assert leases.expired == []


@pytest.mark.parametrize("raised", [ValueError("refused"), asyncio.CancelledError()])
async def test_an_exit_before_an_insert_releases_the_leases_at_once(
    leases: Leases, raised: BaseException
) -> None:
    with pytest.raises(type(raised)):
        async with refs.writer_leases([refs.lease_name(ORG, CNS)], wait_s=2):
            raise raised
    assert (leases.released, leases.expired) == ([refs.lease_name(ORG, CNS)], [])


async def test_an_exit_after_an_insert_was_sent_leaves_the_leases_to_expire(
    leases: Leases,
) -> None:
    with pytest.raises(ConnectionError):
        async with refs.writer_leases([refs.lease_name(ORG, CNS)], wait_s=2) as held:
            held.sending()
            raise ConnectionError("the insert may still land")
    assert leases.expired == [refs.lease_name(ORG, CNS)]


async def test_a_busy_lease_owes_every_affected_repository(
    leases: Leases, table: RefsTable, entries: Entries, cursors: Cursors, repos: list[str]
) -> None:
    entries.put([A])
    leases.busy.add(refs.lease_name(ORG, OTHER))
    await refs.write_entry_rows(
        ORG, NS, "entity_type", "customer", resolved=[], actor="a@x", affected=[CNS, OTHER]
    )
    # all or none: the free lease was given back and nothing was written there
    assert leases.released == [refs.lease_name(ORG, CNS)]
    assert table.inserted == []
    assert sorted(i["code_namespace"] for i in cursors.items()) == [CNS, OTHER]
    assert cursors.items()[0] | {"code_namespace": ""} == {
        "org": ORG,
        "code_namespace": "",
        "namespace": NS,
        "kind": "entity_type",
        "name": "customer",
        "actor": "a@x",
    }
    # Each repository's slice settles its own item: CNS's writes the row at once.
    assert await refs.settle_owed_entries(ORG, CNS) == 1
    assert [r["declared"] for r in table.live()] == [A]
    assert [i["code_namespace"] for i in cursors.items()] == [OTHER]


async def test_a_failed_owed_item_is_noted_and_the_register_still_answers(
    leases: Leases,
    table: RefsTable,
    entries: Entries,
    cursors: Cursors,
    repos: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[tuple[str, str]] = []
    counted: list[str] = []
    monkeypatch.setattr(
        refs.degradations, "partial", lambda area, what, _e: noted.append((area, what))
    )
    monkeypatch.setattr(refs.metrics, "record_ontology_refs_owed", lambda r, n=1: counted.append(r))
    leases.busy.add(refs.lease_name(ORG, CNS))
    cursors.fail = True
    await refs.write_entry_rows(
        ORG, NS, "entity_type", "customer", resolved=[], actor="a@x", affected=[CNS]
    )
    assert (noted, counted) == ([("identity", "ontology_refs_deferred")], ["failed"])


async def test_a_failed_write_under_the_lease_is_left_owed(
    leases: Leases,
    table: RefsTable,
    entries: Entries,
    cursors: Cursors,
    repos: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries.put([A])

    async def failed(_rows: Any, **_: Any) -> None:
        raise ConnectionError("cut")

    monkeypatch.setattr(refs.store, "insert", failed)
    await refs.write_entry_rows(
        ORG, NS, "entity_type", "customer", resolved=[], actor="a@x", affected=[CNS]
    )
    assert [i["code_namespace"] for i in cursors.items()] == [CNS]
    assert leases.expired == [refs.lease_name(ORG, CNS)]  # the insert was sent


async def test_owed_items_settle_each_entry_once_and_only_their_own(
    table: RefsTable, entries: Entries, cursors: Cursors, repos: list[str]
) -> None:
    entries.put([A])
    for cns in (CNS, CNS, f"{CNS}-2"):
        await refs.defer_entry(ORG, NS, "entity_type", "customer", [cns], actor="a@x")
    assert await refs.settle_owed_entries(ORG, CNS) == 1
    assert repos == [A]  # once, for two items
    # an item of a code namespace whose name extends this one's is that one's
    assert [i["code_namespace"] for i in cursors.items()] == [f"{CNS}-2"]
    assert await refs.owed_code_namespaces() == {(ORG, f"{CNS}-2")}
    # past `until`, nothing is taken and the items stay
    await refs.defer_entry(ORG, NS, "entity_type", "customer", [CNS], actor="a@x")
    assert await refs.settle_owed_entries(ORG, CNS, until=0) == 0
    assert len(cursors.items()) == 2


async def test_racing_registers_leave_the_rows_of_the_stored_refs(
    leases: Leases, table: RefsTable, entries: Entries, cursors: Cursors, repos: list[str]
) -> None:
    resolved_a = ResolvedRef(
        A,
        "",
        RID,
        "acme/billing",
        CNS,
        "models/customer.py",
        "Customer",
        "class",
        "container",
        "h",
        "",
        False,
    )
    # B's whole register: its refs stored, then its rows
    entries.put([B])
    await refs.write_entry_rows(
        ORG, NS, "entity_type", "customer", resolved=[], actor="b@x", affected=[CNS]
    )
    # A takes its lease after: it reads the entry again and writes B's refs, not its own
    await refs.write_entry_rows(
        ORG, NS, "entity_type", "customer", resolved=[resolved_a], actor="a@x", affected=[CNS]
    )
    assert [r["declared"] for r in table.live()] == [B]


async def test_a_cancelled_register_leaves_no_lease_held(
    leases: Leases, table: RefsTable, entries: Entries, cursors: Cursors, repos: list[str]
) -> None:
    entries.put([A])
    started = asyncio.Event()

    async def slow(_org: str, _stored: str) -> Any:
        started.set()
        await asyncio.sleep(60)

    refs_resolve = refs.resolve_stored
    try:
        refs.resolve_stored = slow  # type: ignore[assignment]
        task = asyncio.create_task(
            refs.write_entry_rows(
                ORG, NS, "entity_type", "customer", resolved=[], actor="a@x", affected=[CNS]
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        refs.resolve_stored = refs_resolve  # type: ignore[assignment]
    assert (leases.released, leases.expired) == ([refs.lease_name(ORG, CNS)], [])
