"""knowledge.move beside an erasure that waits on a legal hold, on `clickhouse local` with
the production tables. The handler runs over the document stand-ins of
`test_knowledge_move.py`; its hold check, its read of the waiting erasures and its ledger
read run their statements, and the rows a move writes land in `loom.documents`, where the
release leg's statements then run under the filter of the waiting address."""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.erasure.domain.held_scope import DocFilter
from server.erasure.store import mutations, steps_memory
from server.erasure.store import steps_living_documents as living
from server.knowledge.app import move, protection
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from tests.unit import clickhouse_local
from tests.unit.test_knowledge_move import ORG, URI, _answers, _doc, _run
from tests.unit.test_knowledge_move import store as store  # the fixture

pytestmark = [
    pytest.mark.legal_holds,
    pytest.mark.skipif(
        clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
    ),
]

ERASURE = "00000000-0000-0000-0000-0000000000e1"
ANA = "ana@acme.com"
_ERASING = move._erasing  # the handler's own read: the `store` fixture stands one in
_TABLES = (
    "documents",
    "legal_holds",
    "knowledge_mirrors",  # a hold read takes a mirror's holds from its namespace
    "erasure_hold_waits",
    "erasure_requests",
)


class _World:
    """The handler's documents (`state`, the `store` fixture's) beside the same rows in
    `loom.documents`, where a move's copy and tombstone land too."""

    def __init__(self, ch: clickhouse_local.KeptCH, state: dict[str, Any]) -> None:
        self.ch, self.state = ch, state

    async def put(self, doc: DocumentRow) -> None:
        self.state[doc.namespace][doc.source_uri] = doc
        await self.ch.insert("loom.documents", [documents_repo.build_document_row(doc)])

    async def hold(self, namespace: str, state: str = "active", *, version: int = 1) -> None:
        """The row, in `state`, of a hold on the document at `URI` in `namespace`, or a
        later `version` of it."""
        await self.ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets,"
            " placed_by, placed_at, version) VALUES ({org:String}, {ns:String}, 1,"
            " {state:String}, 'Matter 14', [('document', {uri:String}, '')],"
            " 'human:dana@acme.com', '2026-01-02 09:00:00', {v:UInt64})",
            {"org": ORG, "ns": namespace, "state": state, "uri": URI, "v": version},
        )

    async def released_hold(self, namespace: str) -> None:
        """A hold on the document at `URI`, placed and released since."""
        await self.hold(namespace)
        await self.hold(namespace, "released", version=2)

    async def wait(
        self, namespace: str, scope_type: str, state: str = "waiting", *, version: int = 1
    ) -> None:
        """The row of an erasure that skipped the held document at `URI` in `namespace`,
        or a later `version` of it."""
        await self.ch.execute(
            "INSERT INTO loom.erasure_hold_waits (org, namespace, erasure_id, source_uri,"
            " scope_type, hold_ids, state, version) VALUES ({org:String}, {ns:String},"
            " {id:UUID}, {uri:String}, {scope:String}, [1], {state:String}, {v:UInt64})",
            {
                "org": ORG,
                "ns": namespace,
                "id": ERASURE,
                "uri": URI,
                "scope": scope_type,
                "state": state,
                "v": version,
            },
        )

    async def documents(self, where: str = "1") -> list[tuple[str, int, bool, str]]:
        """(namespace, version, deleted, protected_by) of every stored version."""
        rows = await self.ch.query_all(
            "SELECT namespace, version, superseded_at IS NOT NULL AS deleted, protected_by"
            f" FROM loom.documents WHERE org = {{org:String}} AND {where}"
            " ORDER BY namespace, version",
            {"org": ORG},
        )
        return [
            (str(r["namespace"]), int(r["version"]), bool(r["deleted"]), str(r["protected_by"]))
            for r in rows
        ]

    async def leg_filter(self, namespace: str) -> DocFilter:
        """The filter the release leg binds for the waiting address in `namespace`."""
        row = await self.ch.query_one(
            "SELECT cityHash64({ns:String}, {uri:String}) AS k", {"ns": namespace, "uri": URI}
        )
        return DocFilter(mode="include", doc_keys=((int(row["k"]),),), docs=((namespace, URI),))


@pytest.fixture
def world(store: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    """No document, hold or erasure: a case puts its own. A move's copy and tombstone are
    built as the handler builds them and inserted into `loom.documents`."""
    ch = clickhouse_local.KeptCH(tmp_path, *(clickhouse_local.ddl(t) for t in _TABLES))
    store["src"] = {}

    async def copy(
        doc: DocumentRow, dst: str, there: Any, originals: Any, admission: Any, **_: Any
    ) -> move._Copy:
        version = documents_repo.version_past(max(doc.version, documents_repo.version_of(there)))
        row = documents_repo.build_document_row(
            doc,
            namespace=dst,
            doc_id=str(uuid.uuid4()),
            version=version,
            **protection.kept(doc, there),
        )
        await ch.insert("loom.documents", [row])
        return move._Copy(doc, dst, version, [], [], row, there)

    async def delete(doc: DocumentRow) -> None:
        tombstone = documents_repo.build_document_row(
            doc, version=documents_repo.version_past(doc.version), superseded_at=naive_utc_now()
        )
        await ch.insert("loom.documents", [tombstone])

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(move, "_erasing", _ERASING)
    monkeypatch.setattr(move, "_copy", copy)
    monkeypatch.setattr(move, "_delete_source", delete)
    # A protected document is moved by a person only.
    monkeypatch.setattr(move.document_rules, "review_actor", lambda: "human:dana@acme.com")
    return _World(ch, store)


async def test_a_document_naming_an_erased_user_stays_while_their_erasure_waits_on_it(
    world: _World,
) -> None:
    """Another writer's document whose protector a user erasure still owes a rewrite: its
    hold is released and the release leg has not run. Moved, the copy would keep the name
    where the leg does not look."""
    await world.put(_doc("src", user_id="bo", protected_by=f"human:{ANA}"))
    await world.released_hold("src")
    await world.wait("src", "user_id")

    assert _answers(await _run()) == [(URI, False, "erased")]
    assert await world.documents("namespace = 'dst'") == []
    assert await world.documents() == [("src", 10, False, f"human:{ANA}")]

    with mutations.doc_filter_scope(await world.leg_filter("src")):
        assert await living.scrub_document_people(ORG, [ANA, f"human:{ANA}"], ch=world.ch) == 1
    assert await world.documents() == [("src", 10, False, "<erased>")]


async def test_an_erased_users_own_document_stays_once_the_ledger_forgot_their_erasure(
    world: _World,
) -> None:
    """The erasure's ledger row is gone (it is kept 90 days, and a hold can outlast it):
    the waiting row alone keeps the user's document where the release leg deletes it."""
    await world.put(_doc("src", user_id=ANA))
    await world.released_hold("src")
    await world.wait("src", "user_id")

    assert _answers(await _run()) == [(URI, False, "erased")]
    assert await world.documents("namespace = 'dst'") == []
    assert [d[:3] for d in await world.documents()] == [("src", 10, False)]


async def test_a_document_stays_out_of_an_address_a_namespace_erasure_waits_on(
    world: _World,
) -> None:
    """A namespace erasure waits on the address the document would take, where the held
    document was deleted since the release: the leg deletes every version there, so a
    document moved in would be live in neither namespace."""
    await world.put(_doc("src", user_id="bo"))
    await world.put(_doc("dst", user_id="cy", version=5, superseded_at=datetime(2026, 2, 1)))
    await world.released_hold("dst")
    await world.wait("dst", "namespace")

    assert _answers(await _run()) == [(URI, False, "erased")]
    assert [d[:3] for d in await world.documents()] == [("dst", 5, True), ("src", 10, False)]

    with mutations.doc_filter_scope(await world.leg_filter("dst")):
        assert await steps_memory.delete_documents_by_namespace(ORG, "dst", ch=world.ch) == 1
    assert [d[:3] for d in await world.documents()] == [("src", 10, False)]


async def test_a_document_stays_out_of_a_waiting_address_whose_hold_is_still_active(
    world: _World,
) -> None:
    """The hold still keeps the deleted document at the address the moved one would take,
    and the copy would keep its source tags, so no hold refuses the call: the erasure
    waiting on that address does."""
    tags = ["source:weekly"]
    await world.put(_doc("src", user_id="bo", tags=tags))
    there = _doc("dst", user_id="cy", version=5, superseded_at=datetime(2026, 2, 1), tags=tags)
    await world.put(there)
    await world.hold("dst")
    await world.wait("dst", "namespace")

    assert _answers(await _run()) == [(URI, False, "erased")]
    assert [d[:3] for d in await world.documents()] == [("dst", 5, True), ("src", 10, False)]


async def test_a_finished_wait_and_another_namespaces_wait_let_the_move_through(
    world: _World,
) -> None:
    """The release leg writes `done` as a newer version of the waiting row: the read takes
    the newest version of a row, so the finished wait refuses nothing."""
    await world.put(_doc("src", user_id="bo"))
    await world.released_hold("src")
    await world.wait("src", "user_id")
    await world.wait("src", "user_id", state="done", version=2)
    await world.wait("other", "user_id")

    assert _answers(await _run()) == [(URI, True, "")]
    left = [d[:3] for d in await world.documents()]
    assert [(ns, deleted) for ns, _, deleted in left] == [
        ("dst", False),
        ("src", False),
        ("src", True),
    ]
