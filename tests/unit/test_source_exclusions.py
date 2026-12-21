"""`knowledge.source.exclude` and what reads its list: a source's administrator names
documents by the address of the source's copy; the copy is retired at once, an upload of
a listed document stores nothing, a claim retires a copy that came back, and a list that
cannot be decoded stops the source instead of reading as empty. The registry, the sync
states, the lease table, the documents and the list rows are in memory; the list's two
statements are checked as the store sends them."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.erasure.domain.person_hash import person_hash
from server.knowledge.api.models_sources import (
    KnowledgeSourceExcludeInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import catalog_tags, mirrors, source_sync
from server.knowledge.app import source_exclusions as app
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import source_exclusions as exclusions
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_prefix, assigned_uri
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.source_exclusions import Exclusion
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import legal_holds as legal_holds_store
from server.knowledge.store import source_exclusions as exclusion_store
from server.knowledge.store import sources as source_store
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit import test_assigned_source as assigned
from tests.unit import test_source_worker_ops as ops
from tests.unit.ch_fake import RecordingCH
from tests.unit.conftest import ExclusionRows
from tests.unit.legal_holds_fake import HoldsWorld
from tests.unit.principals import acting_as, principal
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

ORG, HOME, HOST = ops.ORG, ops.HOME, ops.HOST
# The real store functions: the suite's fixture answers the module's own from memory.
_READ, _WRITE = exclusion_store.read, exclusion_store.write


@pytest.fixture
def copies(world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one read of the op that the turn ops' fakes lack: the live copies at named
    addresses that are one source's own, each with its title and the upstream's id."""

    async def copies_named(
        org: str, namespace: str, uris: list[str], *, tag: str = "", prefix: str = ""
    ) -> dict[str, tuple[str, str]]:
        found = {}
        for uri in uris:
            row = library.docs.get(uri)
            if row is None or row["actor"] != domain.SYNC_WORKER_ACTOR:
                continue
            if not uri.startswith(prefix) or (tag and tag not in row["tags"]):
                continue
            found[uri] = (row["title"], json.loads(row["metadata"]).get("source_document_id", ""))
        return found

    async def no_mirror(org: str, namespace: str) -> str:
        return ""

    world.copies_named = copies_named  # type: ignore[attr-defined]
    monkeypatch.setattr(app, "source_store", world)
    monkeypatch.setattr(mirrors, "live_mirror", no_mirror)


def _host(*roles: str) -> Any:
    """The subject that assigned the source."""
    return principal(*(roles or ("writer",)), subject=HOST, namespaces=(HOME,))


def _exclude(auth: Any = None, *, name: str = "notes", **fields: Any) -> Any:
    body = {"org": ORG, "namespace": HOME, "name": name, **fields}

    async def call() -> Any:
        with acting_as(_host() if auth is None else auth):
            return await app.handle_knowledge_source_exclude(KnowledgeSourceExcludeInput(**body))

    return asyncio.run(call())


def _refused(call: Any) -> tuple[int, str, str]:
    with pytest.raises(LoomServerError) as refused:
        call()
    detail = refused.value.to_detail()
    return refused.value.status_code, detail["code"], detail["message"]


def _reason(call: Any) -> str | None:
    """The `detail.reason` a refusal carries, which a client matches on; None for none."""
    with pytest.raises(LoomServerError) as refused:
        call()
    return refused.value.to_detail().get("reason")


def _stored(rows: ExclusionRows, name: str = "notes") -> tuple[Exclusion, ...]:
    return exclusions.decode(rows.rows[(ORG, HOME, name)][1])


def _shared(world: ops._World, name: str = "decks") -> KnowledgeSource:
    """A source every reader of the namespace reads, which the sync worker itself
    reads."""
    return world.write(
        KnowledgeSource(
            org=ORG,
            namespace=HOME,
            name=name,
            kind="gdrive",
            source_id="22222222-3333-4444-8555-000000000001",
        )
    )


def _shared_copy(library: ops._Library, src: KnowledgeSource, uri: str, title: str) -> str:
    library.docs[uri] = dict(
        documents_repo.build_document_row(
            prior=None,
            org=ORG,
            namespace=HOME,
            source_uri=uri,
            content="The text of a deck.",
            title=title,
            actor=domain.SYNC_WORKER_ACTOR,
            version=1,
            tags=[domain.source_tag(src.name)],
        )
    )
    return uri


# -- the op -----------------------------------------------------------------------------


def test_excluding_retires_the_copy_at_once(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the excluded copy is still live when the op answers, when another
    copy of the source goes with it, when the answer does not name what it retired, or
    when the list is written after the copy is retired (an upload between the two would
    read no list)."""
    src = world.assign()
    gone = library.seed(src.source_id, "page-1")
    kept = library.seed(src.source_id, "page-2")
    wrote: list[int] = []
    delete = library.bulk_delete

    async def after_the_list(input: Any, **_: Any) -> None:
        wrote.append(len(exclusion_rows.writes))
        await delete(input)

    monkeypatch.setattr(ops.kh, "handle_knowledge_bulk_delete", after_the_list)
    answer = _exclude(add=[gone])
    assert (answer.name, answer.excluded, answer.retired) == ("notes", 1, [gone])
    assert library.copies(src.source_id) == [kept]
    assert library.deletes == [[gone]] and wrote == [1]
    # One audit row for the retirement: the source, the count, why and the address's
    # hash, which a document check matches; no address.
    (row,) = library.audits
    assert row["event_type"] == "knowledge.delete"
    assert row["subject"].pop("pass_id").startswith("p_")
    assert row["subject"] == {
        "source_id": src.source_id,
        "source_name": "notes",
        "documents": 1,
        "reason": "excluded",
        "mechanism": "privacy_exclusion",
        "profile_digest": ops.DIGEST,
        "address_sha256s": [address_sha256(gone)],
    }
    # An address already on the list is no error and changes nothing.
    again = _exclude(add=[gone])
    assert (again.excluded, again.retired) == (1, [])
    assert len(exclusion_rows.writes) == 1 and library.deletes == [[gone]]


def test_the_row_keeps_the_address_the_upstream_id_and_the_title(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when an entry lacks the address, the upstream's id from the copy's metadata
    or the copy's title, when the row is not stored for the source's own id, or when
    list and inspect do not show the count and the entries."""
    src = world.assign()
    first = library.seed(src.source_id, "page-1", title="Tide tables")
    second = library.seed(src.source_id, "page/2 é", title="Harbour rules")
    assert _exclude(add=[first, second]).excluded == 2
    assert exclusion_rows.rows[(ORG, HOME, "notes")][0] == src.source_id
    assert _stored(exclusion_rows) == (
        Exclusion(first, "page-1", "Tide tables"),
        Exclusion(second, "page/2 é", "Harbour rules"),
    )
    # A shared source the sync worker reads itself: the address is the upstream's id.
    decks = _shared(world)
    deck = _shared_copy(library, decks, "https://docs.example.com/d/deck-1", "Launch deck")
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _exclude(as_admin, name="decks", add=[deck]).retired == [deck]
    assert _stored(exclusion_rows, "decks") == (Exclusion(deck, deck, "Launch deck"),)
    assert deck not in library.docs

    async def shown() -> tuple[Any, Any]:
        async def accepts(org: str, namespace: str) -> None:
            return None

        async def no_plan(org: str, namespaces: list[str]) -> Any:
            return SimpleNamespace(marked=False)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source_ops, "place_refusal", accepts)
            patch.setattr(source_ops.source_access, "prepare", no_plan)
            with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
                listed = await source_ops.handle_knowledge_source_list(
                    KnowledgeSourceListInput(org=ORG, namespace=HOME)
                )
                inspected = await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
                )
        return listed, inspected

    listed, inspected = asyncio.run(shown())
    assert {entry.name: entry.excluded for entry in listed.sources} == {"notes": 2, "decks": 1}
    assert [entry.model_dump() for entry in inspected.exclusions] == [
        {"source_uri": first, "document_id": "page-1", "title": "Tide tables"},
        {"source_uri": second, "document_id": "page/2 é", "title": "Harbour rules"},
    ]
    # The list's lists were one read for both sources, not one a source.
    assert exclusion_rows.reads[-2] == (ORG, HOME, ("notes", "decks"))


def test_excluding_a_copy_under_legal_hold_writes_nothing(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the exclusion of a copy a legal hold covers writes the list or retires
    a copy: an excluded copy is deleted, so the hold refuses the whole call (423)."""
    src = world.assign()
    gone, kept = library.seed(src.source_id, "page-1"), library.seed(src.source_id, "page-2")
    holds = HoldsWorld()
    holds.seed(1, ("document", gone), ns=HOME)
    monkeypatch.setattr(legal_holds_store, "active_rows", holds.active_rows)
    status, code, _ = _refused(lambda: _exclude(add=[kept, gone]))
    assert (status, code) == (423, "LEGAL_HOLD")
    assert exclusion_rows.writes == [] and library.deletes == []
    assert library.copies(src.source_id) == [gone, kept]


def test_an_address_of_another_source_is_refused(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an address that is no live copy of this source is listed or retired:
    another source's copy, a document a member wrote at one of the source's addresses,
    an address that holds nothing; or when the refusal does not name the address or
    carry the reason `not_a_copy`, when another 422 of the op carries a reason, or when
    a call that names one such address stores the others."""
    src, other = world.assign(), world.assign("maps")
    own = library.seed(src.source_id, "page-1")
    theirs = library.seed(other.source_id, "page-9")
    written = assigned_uri(src.source_id, "page-2")
    library.docs[written] = {**library.docs[own], "source_uri": written, "actor": "wes"}
    empty = assigned_uri(src.source_id, "page-3")
    for stranger in (theirs, written, empty, "https://docs.example.com/d/deck-1"):
        status, code, message = _refused(lambda uri=stranger: _exclude(add=[own, uri]))
        assert (status, code) == (422, "VALIDATION_FAILED")
        assert domain.shown(stranger) in message and "'notes'" in message
        assert _reason(lambda uri=stranger: _exclude(add=[own, uri])) == "not_a_copy"
    assert exclusion_rows.writes == [] and library.deletes == []
    assert library.copies(src.source_id) == [own] and theirs in library.docs
    # Nothing named, more than 100 over both lists, and one address in both.
    many = [assigned_uri(src.source_id, f"page-{n}") for n in range(101)]
    for body in ({}, {"add": many[:60], "remove": many[60:]}, {"add": [own], "remove": [own]}):
        assert _refused(lambda body=body: _exclude(**body))[:2] == (422, "VALIDATION_FAILED")
        assert _reason(lambda body=body: _exclude(**body)) is None
    assert exclusion_rows.writes == []

    # A mirrored source's list names its copies in the namespace's mirror; with no
    # mirror it holds none, and an address is refused as any other.
    async def fleet_at(client: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    world.write(dataclasses.replace(_shared(world, "private"), access=domain.MIRRORED_ACCESS))
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _reason(lambda: _exclude(as_admin, name="private", add=[own])) == "not_a_copy"
    assert exclusion_rows.writes == []


def test_removing_the_entry_requests_a_full_turn(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a removed entry stays on the list, when no full sync request is
    recorded for the turn that brings the document back, when a turn already running
    could take that request as the one it started with, or when removing an address
    that is not listed writes anything."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    _exclude(add=[uri])
    claim = ops._claim().claim  # a turn runs while the entry is removed
    world.tick(5)
    writes = world.state_writes
    answer = _exclude(remove=[uri])
    assert (answer.excluded, answer.retired) == (0, [])
    assert _stored(exclusion_rows) == () and world.state_writes == writes + 1
    detail = world.detail()
    assert detail["full"] is True and detail["requested_at"] == world.now.isoformat(
        timespec="microseconds"
    )
    # The running turn ends and leaves the request: it was set after its claim.
    ops._done(claim)
    assert world.detail()["requested_at"] == detail["requested_at"]
    world.tick(1)
    turn = ops._claim()
    assert turn.status == "claimed" and turn.source.full is True
    # The document is stored again by that turn.
    assert ops._put(turn.claim).status == "stored"
    # An address the list does not hold: nothing is written and nothing is asked.
    lists, states = len(exclusion_rows.writes), world.state_writes
    assert _exclude(remove=[assigned_uri(src.source_id, "page-7")]).excluded == 0
    assert (len(exclusion_rows.writes), world.state_writes) == (lists, states)


def test_a_remove_during_the_turn_a_request_started_keeps_that_turn_full(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a `remove` made while a turn runs replaces the request that turn
    started with: the turn would no longer read as full, its commit that reports a
    document missing from the listing would be refused and no full listing would be
    recorded. Fails too when that `remove` starts no full turn of its own, or when a
    `remove` over a request no turn has started with keeps the older stamp."""
    src = world.assign(**ops.LISTED)
    first, second, third = (library.seed(src.source_id, f"doc-{n}") for n in (1, 2, 3))
    library.seed(src.source_id, "doc-a")
    # A full listing completed on this registration: only a request makes a turn full.
    ops._done(ops._claim().claim, counts={"listed": 4})
    _exclude(add=[first, second, third])
    world.tick(5)
    _exclude(remove=[first])
    world.tick(5)
    # No turn started with the waiting request: a second one is stamped now.
    _exclude(remove=[third])
    asked = world.detail()["requested_at"]
    assert asked == world.now.isoformat(timespec="microseconds")
    world.tick(5)
    turn = ops._claim()
    assert turn.status == "claimed" and turn.source.full is True
    world.tick(5)
    assert _exclude(remove=[second]).excluded == 0
    # The running turn started with the waiting request, which keeps its stamp.
    assert world.detail()["requested_at"] == asked
    world.tick(5)
    answer = ops._done(turn.claim, counts={"listed": 3}, observations=ops.ABSENT)
    assert (answer.status, answer.retired) == ("ok", 1)
    ended = world.detail()
    assert ended["last_full_at"] == world.now.replace(microsecond=0).isoformat()
    # The `remove` made during the turn is a full request of its own, set at its end.
    assert ended["full"] is True and "full_again" not in ended
    assert ended["requested_at"] == world.now.isoformat(timespec="microseconds")
    world.tick(1)
    following = ops._claim()
    assert following.status == "claimed" and following.source.full is True
    ops._done(following.claim, counts={"listed": 3})
    assert not {"requested_at", "full", "full_again"} & set(world.detail())
    assert ops._claim().status == "none"


@pytest.mark.parametrize("failing", ["request", "list"])
def test_a_remove_sent_again_after_a_failed_write_still_requests_the_full_turn(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """Fails when a `remove` whose full sync request or list write failed leaves the
    entry off the list with no request: the call sent again would find nothing to remove
    and ask for no turn, and the document would stay out until some other full turn."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    _exclude(add=[uri])
    world.tick(5)

    async def fails(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the write failed")

    with monkeypatch.context() as broken:
        if failing == "request":
            broken.setattr(source_ops, "request_full_turn", fails)
        else:
            broken.setattr(exclusion_store, "write", fails)
        with pytest.raises(RuntimeError):
            _exclude(remove=[uri])
    # The entry is still listed, so the call sent again has something to remove.
    assert [e.source_uri for e in _stored(exclusion_rows)] == [uri]
    world.tick(5)
    assert _exclude(remove=[uri]).excluded == 0
    assert _stored(exclusion_rows) == ()
    detail = world.detail()
    assert detail["full"] is True and detail["requested_at"] == world.now.isoformat(
        timespec="microseconds"
    )


def test_the_list_is_bounded_at_1000_entries_and_256_kib(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a list of more than 1,000 entries or more than 256 KiB is stored, when
    the refusal does not say to remove entries or carry the reason `list_full`, when the
    refused call retires a copy or records a full sync request, or when a stored list
    past either bound is read as a list."""
    src = world.assign()
    full = tuple(
        Exclusion(assigned_uri(src.source_id, f"old-{n}"), f"old-{n}", "") for n in range(1000)
    )
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode(full))
    uri = library.seed(src.source_id, "page-1")
    status, code, message = _refused(lambda: _exclude(add=[uri]))
    assert (status, code) == (422, "VALIDATION_FAILED")
    assert "1000 documents and 256 KiB" in message and message.endswith("Remove entries first.")
    assert _reason(lambda: _exclude(add=[uri])) == "list_full"
    assert exclusion_rows.writes == [] and library.copies(src.source_id) == [uri]
    # A refused call that also removes an entry asks for no full turn: nothing changed.
    second = library.seed(src.source_id, "page-2")
    states = world.state_writes
    refused = _refused(lambda: _exclude(remove=[full[0].source_uri], add=[uri, second]))
    assert refused[:2] == (422, "VALIDATION_FAILED")
    assert exclusion_rows.writes == [] and world.state_writes == states
    assert library.copies(src.source_id) == [uri, second]
    # Removing one makes room for one.
    assert _exclude(remove=[full[0].source_uri], add=[uri]).excluded == 1000
    # The byte bound, with few entries: 200 titles of 1,400 bytes are over 256 KiB.
    wide = [library.seed(src.source_id, f"wide-{n}", title="t" * 1400) for n in range(200)]
    exclusion_rows.rows.pop((ORG, HOME, "notes"))
    assert _exclude(add=wide[:100]).excluded == 100
    status, code, message = _refused(lambda: _exclude(add=wide[100:]))
    assert (status, code) == (422, "VALIDATION_FAILED") and "Remove entries first." in message
    assert _reason(lambda: _exclude(add=wide[100:])) == "list_full"
    assert len(_stored(exclusion_rows)) == 100
    assert set(wide[100:]) <= set(library.copies(src.source_id))
    # The decoder holds the same bounds: a longer stored list is unreadable, not cut.
    over = [e._asdict() for e in (*full, Exclusion("source-doc:x", "x", ""))]
    for detail in (json.dumps(over), json.dumps([{**over[0], "title": "t" * 262_144}])):
        with pytest.raises(exclusions.ExclusionsUnreadable):
            exclusions.decode(detail)
    with pytest.raises(exclusions.ExclusionsFull):
        exclusions.encode(Exclusion(*e.values()) for e in over)


def test_only_who_may_remove_the_source_changes_its_list(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a source that is not there is answered anything but not found, or when
    a caller who may not remove the source changes its list: a namespace administrator
    who did not assign an assigned source, a writer on a shared one. The namespace gate
    of the transports refuses a caller without the writer role before the handler runs
    (`tests/integration/test_source_exclusions.py`)."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    assert _refused(lambda: _exclude(name="no-such-source", add=[uri]))[:2] == (
        404,
        "SOURCE_NOT_FOUND",
    )
    # An assigned source's list is changed where the source was turned on: a namespace
    # administrator is refused by the gate a removal has.
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _refused(lambda: _exclude(as_admin, add=[uri]))[:2] == (
        403,
        "SOURCE_MANAGED_BY_REGISTRANT",
    )
    # A shared source's by a namespace administrator, not by a writer.
    decks = _shared(world)
    deck = _shared_copy(library, decks, "https://docs.example.com/d/deck-1", "Launch deck")
    as_writer = principal("writer", subject="wes", namespaces=(HOME,))
    assert _refused(lambda: _exclude(as_writer, name="decks", add=[deck]))[0] == 403
    assert exclusion_rows.writes == [] and library.deletes == []
    assert _exclude(as_admin, name="decks", add=[deck]).excluded == 1


def test_the_op_is_audited() -> None:
    """Fails when the op writes no audit row, its subject carries an address, an upstream
    id or a title, or it leaves out the hashes of the addresses excluded and let back in
    (a document check finds the row by them)."""
    op = OPERATIONS_BY_NAME["knowledge.source.exclude"]
    assert op.audit is True and op.required_role.name == "WRITER" and not op.idempotent
    uri = assigned_uri("11111111-2222-4333-8444-000000000005", "page-1")
    subject = op.audit_subject(
        KnowledgeSourceExcludeInput(
            org=ORG, namespace=HOME, name="Notes", add=[uri, uri], remove=["source-doc:gone"]
        ),
        {"name": "notes", "excluded": 4, "retired": [uri]},
    )
    assert subject == {
        "org": ORG,
        "namespace": HOME,
        "name": "notes",
        "reason": "other",
        "add": 1,
        "remove": 1,
        "excluded": 4,
        "retired": 1,
        "address_sha256s": [address_sha256(uri)],
        "released_sha256s": [address_sha256("source-doc:gone")],
    }
    assert uri not in json.dumps(subject) and "source-doc" not in json.dumps(subject)


def _mirrored(world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A mirrored source of HOME with one copy in its mirror, every live process at the
    build that enforces its list, and each bulk delete's namespace recorded."""
    src = world.write(dataclasses.replace(_shared(world, "private"), access=domain.MIRRORED_ACCESS))
    address = "https://docs.example.com/d/offer-1"
    uri = domain.mirror_uri(address, src.source_id)
    _shared_copy(library, src, uri, "Offer letter")
    library.docs[uri]["tags"] = [domain.source_id_tag(src.source_id)]
    deleted_in: list[str] = []
    fleet = {"at": True}

    async def mirror(org: str, namespace: str) -> str:
        return "acl-mirror-of-home"

    async def bulk_delete(input: Any, **_: Any) -> None:
        deleted_in.append(input.namespace)
        await library.bulk_delete(input)

    async def fleet_at(client: Any, migration: int) -> bool:
        return fleet["at"]

    monkeypatch.setattr(mirrors, "live_mirror", mirror)
    monkeypatch.setattr(ops.kh, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return SimpleNamespace(src=src, address=address, uri=uri, deleted_in=deleted_in, fleet=fleet)


def test_a_mirrored_source_s_copy_is_excluded_and_retired_in_the_mirror(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's copy is looked for in the namespace, listed without
    the source's suffix, retired anywhere but in the mirror in one bulk delete, or counted
    in a knowledge.delete audit row of the namespace."""
    m = _mirrored(world, library, monkeypatch)
    audits = len(library.audits)
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    # The address as the source names it: the copy is found at its mirror address.
    answer = _exclude(as_admin, name="private", add=[m.address])
    assert answer.retired == [m.uri] and library.deletes == [[m.uri]]
    assert m.deleted_in == ["acl-mirror-of-home"] and m.uri not in library.docs
    assert [e.source_uri for e in _stored(exclusion_rows, "private")] == [m.uri]
    assert library.audits[audits:] == []


def test_a_mirrored_copy_s_title_and_upstream_id_reach_no_reader_of_the_namespace(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the list of a mirrored source stores the copy's title or upstream id,
    or when list or inspect shows a viewer, whom the copy's access need not admit, any
    entry of it: the mirror shows a copy only to the readers its access list admits."""
    m = _mirrored(world, library, monkeypatch)
    library.docs[m.uri]["metadata"] = json.dumps({"source_document_id": "drive-file-77"})
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    answer = _exclude(as_admin, name="private", add=[m.address])
    assert _stored(exclusion_rows, "private") == (Exclusion(m.uri, "", ""),)
    # The list's size is withheld from the answer and its audit row, as list withholds it.
    assert answer.excluded == 0
    assert (
        app.exclude_audit_subject(
            KnowledgeSourceExcludeInput(org=ORG, namespace=HOME, name="private", add=[m.address]),
            answer.model_dump(mode="json"),
        )["excluded"]
        == 0
    )

    async def shown() -> tuple[Any, Any]:
        async def accepts(org: str, namespace: str) -> None:
            return None

        async def no_plan(org: str, namespaces: list[str]) -> Any:
            return SimpleNamespace(marked=False)

        async def no_titles(*_: Any, **__: Any) -> list[Any]:
            return []

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source_ops, "place_refusal", accepts)
            patch.setattr(source_ops.source_access, "prepare", no_plan)
            patch.setattr(source_ops.source_titles, "collect", no_titles)
            with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
                listed = await source_ops.handle_knowledge_source_list(
                    KnowledgeSourceListInput(org=ORG, namespace=HOME)
                )
                inspected = await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="private")
                )
        return listed, inspected

    listed, inspected = asyncio.run(shown())
    assert inspected.exclusions == []
    assert {e.name: e.excluded for e in listed.sources}["private"] == 0
    answers = json.dumps([listed.model_dump(mode="json"), inspected.model_dump(mode="json")])
    for secret in ("Offer letter", "drive-file-77", m.address):
        assert secret not in answers


def test_a_mirrored_source_s_list_waits_for_every_process_to_enforce_it(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's list is changed while a process of the build before
    this one is live: that build enforces no mirrored list, so its next listing writes an
    excluded copy back, and once every process is new nothing removes it again."""
    m = _mirrored(world, library, monkeypatch)
    m.fleet["at"] = False
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    for body in ({"add": [m.address]}, {"remove": [m.address]}):
        status, code, _ = _refused(lambda body=body: _exclude(as_admin, name="private", **body))
        assert (status, code) == (503, "OVERLOADED")
        assert _reason(lambda body=body: _exclude(as_admin, name="private", **body)) == (
            "rollout_incomplete"
        )
    assert exclusion_rows.writes == [] and library.deletes == [] and m.uri in library.docs
    # A namespace source's list is enforced by both builds: served while the fleet is mixed.
    decks = _shared(world)
    deck = _shared_copy(library, decks, "https://docs.example.com/d/deck-1", "Launch deck")
    assert _exclude(as_admin, name="decks", add=[deck]).retired == [deck]


def test_a_removal_for_good_is_refused_here_before_any_read(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when `mode: privacy` reads or writes anything, or does not send the caller to
    the document rule; or when a requester that is neither an email address nor a
    principal is taken."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    status, code, message = _refused(lambda: _exclude(add=[uri], mode="privacy"))
    assert (status, code) == (422, "VALIDATION_FAILED")
    assert "knowledge.source.set_rules" in message and "loom sources rules add" in message
    assert _reason(lambda: _exclude(add=[uri], mode="privacy")) == "privacy_mode_uses_rules"
    assert _reason(lambda: _exclude(add=[uri], requester="the legal team")) == "requester_invalid"
    # The code knowledge.source.remove and set_rules answer for the same requester.
    assert _refused(lambda: _exclude(add=[uri], requester="the legal team"))[:2] == (
        422,
        "BAD_CONFIG",
    )
    assert exclusion_rows.reads == exclusion_rows.writes == [] and library.deletes == []
    assert _exclude(add=[uri], reason="legal", requester="user:Ada").retired == [uri]


def test_the_audit_row_names_a_requester_s_email_only_by_its_hash() -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.exclude"]
    body = {"org": ORG, "namespace": HOME, "name": "notes", "add": ["source-doc:1"]}
    answer = {"name": "notes", "excluded": 1, "retired": []}
    by_mail = op.audit_subject(
        KnowledgeSourceExcludeInput(**body, reason="legal", requester="Ada@Example.com"), answer
    )
    assert by_mail["reason"] == "legal" and "requester" not in by_mail
    assert by_mail["requester_person_sha256"] == person_hash(ORG, "email", "ada@example.com")
    assert "example.com" not in json.dumps(by_mail)
    by_name = op.audit_subject(KnowledgeSourceExcludeInput(**body, requester="user:Ada"), answer)
    assert (by_name["reason"], by_name["requester"]) == ("other", "user:ada")


# -- the turn ops -------------------------------------------------------------------------


def test_an_upload_of_an_excluded_document_answers_unchanged_and_stores_nothing(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when an upload of a listed document writes a row or a chunk or calls the
    embedder, when it is answered a status a worker one release behind does not know,
    or when the list refuses a document it does not name."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    _exclude(add=[uri])
    claim = ops._claim().claim
    # A sentinel write lands first, so "nothing was written" is not an idle fake.
    assert ops._put(claim, ops._upload("page-2")).status == "stored"
    writes, embeds = library.writes, library.embedder.calls
    for upload in (ops._upload(), ops._upload(revision="r9", text=ops.TEXT + " More.")):
        answer = ops._put(claim, upload)
        assert (answer.status, answer.source_uri) == ("unchanged", uri)
    assert (library.writes, library.embedder.calls) == (writes, embeds)
    assert library.copies(src.source_id) == [assigned_uri(src.source_id, "page-2")]
    # The turn's count of copies does not take the excluded document either.
    assert ops._done(claim).status == "ok"


def test_a_claim_retires_a_held_copy_of_an_excluded_document(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a claim starts a turn while the source still holds a copy of a listed
    document (one a replica that does not read the list wrote), when it retires a copy
    the list does not name or an address outside the source's own range, or when a
    source with an empty list is read for copies."""
    src, other = world.assign(), world.assign("maps")
    uri = library.seed(src.source_id, "page-1")
    kept = library.seed(src.source_id, "page-2")
    theirs = library.seed(other.source_id, "page-1")
    _exclude(add=[uri])
    # A replica one release behind stores the document again, and a row edited by hand
    # names another source's copy.
    back = library.seed(src.source_id, "page-1")
    listed = (*_stored(exclusion_rows), Exclusion(theirs, "page-1", ""))
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode(listed))
    assert back == uri and library.copies(src.source_id) == [uri, kept]
    deletes, audits = len(library.deletes), len(library.audits)
    looked: list[tuple[str, list[str]]] = []
    held = world.assigned_held

    async def counted(org: str, namespace: str, source_id: str, uris: list[str]) -> list[str]:
        looked.append((source_id, uris))
        return list(await held(org, namespace, source_id, uris))

    world.assigned_held = counted  # type: ignore[method-assign]
    turns = ops._claims()
    assert set(turns) == {"notes", "maps"}
    assert library.copies(src.source_id) == [kept] and theirs in library.docs
    assert library.deletes[deletes:] == [[uri]]
    assert [row["subject"]["reason"] for row in library.audits[audits:]] == ["excluded"]
    # Only the listed address of the source's own range was looked at, and the source
    # with no list was not read for copies.
    assert looked == [(src.source_id, [uri])]


def test_an_undecodable_list_blocks_the_claim(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a list row that does not decode is read as an empty list: the source
    is claimed, an upload in a running turn is stored, or list and inspect do not say
    `blocked` with the reason; and when writing the list again does not clear it."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    for broken in ("{not json", '{"source_uri": "x"}', '[{"source_uri": "x"}]', "[1]"):
        exclusion_rows.rows.clear()
        world.tick(30)
        claim = ops._claim().claim
        exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, broken)
        # A turn already running stores nothing more, and its lease is given back.
        ops._refused(lambda claim=claim: ops._put(claim, ops._upload("page-2")), "CLAIM_LOST")
        assert world.leases == {} and library.copies(src.source_id) == [uri]
        # No turn starts, the lease the poll took is given back, and the poll names why.
        answer = ops._claim()
        assert answer.status == "none" and world.leases == {}
        assert [(a.name, a.status, a.reason) for a in answer.attention] == [
            ("notes", "blocked", "exclusions_unreadable")
        ]
    # A list that names no source is not one any writer leaves.
    exclusion_rows.rows[(ORG, HOME, "notes")] = ("", exclusions.encode([Exclusion(uri, "x", "")]))
    assert ops._claim().status == "none"

    async def shown() -> tuple[Any, Any]:
        async def accepts(org: str, namespace: str) -> None:
            return None

        async def no_plan(org: str, namespaces: list[str]) -> Any:
            return SimpleNamespace(marked=False)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source_ops, "place_refusal", accepts)
            patch.setattr(source_ops.source_access, "prepare", no_plan)
            with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
                listed = await source_ops.handle_knowledge_source_list(
                    KnowledgeSourceListInput(org=ORG, namespace=HOME)
                )
                inspected = await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
                )
        return listed.sources[0], inspected

    for entry in asyncio.run(shown()):
        sync = entry.sync
        assert (sync.status, sync.reason, sync.next_due_at) == (
            "blocked",
            "exclusions_unreadable",
            "",
        )
    listed, inspected = asyncio.run(shown())
    assert listed.excluded == 0 and inspected.exclusions == []
    # Writing the list again with the op clears it: the list is what the call adds.
    assert _exclude(add=[uri]).excluded == 1
    assert _stored(exclusion_rows) == (Exclusion(uri, "page-1", ""),)
    assert ops._claim().status == "claimed"
    assert asyncio.run(shown())[0].sync.status != "blocked"


def test_an_exclude_between_claim_and_put_leaves_no_copy(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Three orders of one exclusion against one turn's upload of the document: before
    the upload, after it, and inside it, after the upload read the list and before its
    rows landed. Fails when a copy of the document is live after the source's next
    claim."""
    src = world.assign()
    uri = assigned_uri(src.source_id, "page-1")

    def fresh() -> str:
        """A turn on a source that holds one copy of the document and lists nothing."""
        library.docs.clear()
        library.chunked.clear()
        exclusion_rows.rows.clear()
        library.embedder.during = None
        world.leases.clear()
        world.states.clear()
        library.seed(src.source_id, "page-1")
        return str(ops._claim().claim)

    def after_the_next_claim(claim: str) -> None:
        ops._done(claim, listing="partial")  # the source is due again at once
        assert ops._claim().status == "claimed"
        assert library.copies(src.source_id) == [], "a copy of an excluded document is live"

    upload = ops._upload(revision="r2")
    # The exclusion first: the upload stores nothing.
    claim = fresh()
    _exclude(add=[uri])
    assert ops._put(claim, upload).status == "unchanged"
    assert library.copies(src.source_id) == []
    after_the_next_claim(claim)
    # The upload first: the exclusion retires what it stored.
    claim = fresh()
    assert ops._put(claim, upload).status == "stored"
    assert _exclude(add=[uri]).retired == [uri]
    assert library.copies(src.source_id) == []
    after_the_next_claim(claim)
    # The exclusion inside the upload, which read an empty list: its rows land over the
    # retired copy, and the claim retires them.
    claim = fresh()
    library.embedder.during = lambda: _run_inside(lambda: _exclude(add=[uri]))
    assert ops._put(claim, upload).status == "stored"
    assert len(_stored(exclusion_rows)) == 1 and library.copies(src.source_id) == [uri]
    after_the_next_claim(claim)


def test_the_claim_answer_carries_the_upstream_ids(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a claimed turn does not name the upstream ids of the source's list,
    when it names an address in their place, when it names the id of an entry whose
    address is not the one the source uploads that id to (the engine would skip a
    document an upload stores), when a source with no list answers anything but an
    empty one, or when the claim reads the list twice."""
    src, other = world.assign(), world.assign("maps")
    first = library.seed(src.source_id, "page-1")
    second = library.seed(src.source_id, "page/2 é")
    theirs = library.seed(other.source_id, "page-9")
    _exclude(add=[first, second])
    # A row edited by hand names another source's copy, and an address with no id.
    listed = (
        *_stored(exclusion_rows),
        Exclusion(theirs, "page-9", ""),
        Exclusion(assigned_uri(src.source_id, "page-3"), assigned_uri(src.source_id, "page-3"), ""),
    )
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode(listed))
    reads = len(exclusion_rows.reads)
    answers = {}
    while (answer := ops._claim()).status == "claimed":
        answers[answer.source.name] = answer.source
    assert answers["notes"].excluded == ["page-1", "page/2 é"]
    assert answers["maps"].excluded == []
    # One read of the list a claimed source: the one that retires its held copies.
    assert exclusion_rows.reads[reads:] == [(ORG, HOME, ("maps",)), (ORG, HOME, ("notes",))]
    assert theirs in library.docs
    wire = OPERATIONS_BY_NAME["knowledge.source.worker.claim"].output_model.model_json_schema()
    assert wire["$defs"]["KnowledgeSourceWorkerTurn"]["properties"]["excluded"]["maxItems"] == (
        exclusions.MAX_ENTRIES
    )


def test_a_list_changed_between_two_claims_is_read_fresh_each_turn(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Three turns of one source with the list changed between them: an entry added,
    then the first one removed. Fails when a turn answers the list an earlier claim
    read, in either direction."""
    src = world.assign()
    first = library.seed(src.source_id, "page-1")
    second = library.seed(src.source_id, "page-2")

    def turn() -> list[str]:
        """The list a new turn of the source answers; the turn ends at once."""
        world.tick(30)
        answer = ops._claim()
        assert answer.status == "claimed"
        ops._done(answer.claim, listing="partial")  # the source is due again at once
        return list(answer.source.excluded)

    _exclude(add=[first])
    assert turn() == ["page-1"]
    _exclude(add=[second])
    assert turn() == ["page-1", "page-2"]
    _exclude(remove=[first])
    assert turn() == ["page-2"]
    _exclude(remove=[second])
    assert turn() == []


def test_a_native_source_does_not_write_an_excluded_page(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn of a source the sync worker reads itself stores a page on the
    source's list, refuses a page the list does not name, reads a list that does not
    decode as an empty one, can no longer retire a copy at a listed address, or reads a
    list for a mirrored source, which has none."""
    src = _shared(world)
    page = _shared_copy(library, src, "https://pages.example.com/rota", "Rota")
    other = "https://pages.example.com/tides"
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _exclude(as_admin, name="decks", add=[page]).retired == [page]
    wrote: list[str] = []
    deleted: list[str] = []

    async def upsert(request: Any, **_: Any) -> None:
        wrote.append(request.source_uri)

    async def delete(request: Any, **_: Any) -> Any:
        deleted.append(request.source_uri)
        return SimpleNamespace(deleted=library.docs.pop(request.source_uri, None) is not None)

    async def no_audit(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", delete)
    monkeypatch.setattr(source_sync.audit, "emit", no_audit)
    monkeypatch.setattr(catalog_tags, "trunk_repo_tag", lambda _src: "")

    async def write(uri: str, source: KnowledgeSource = src) -> bool:
        item = {"id": uri, "name": "A page", "modifiedTime": "2026-01-02T03:04:05Z"}
        return await source_sync.write_document(
            source, item, uri, "The text of a page.", ingested_format="markdown"
        )

    # A sentinel write lands first, so "nothing was written" is not an idle fake.
    assert asyncio.run(write(other)) and wrote == [other]
    # The check before the fetch and the one before the write both refuse the page.
    assert not asyncio.run(source_sync._may_write(src, page))
    assert not asyncio.run(write(page)) and wrote == [other]
    assert asyncio.run(source_sync._may_write(src, other))
    # A copy at a listed address, which a replica that does not read the list wrote, is
    # still the source's to retire.
    _shared_copy(library, src, page, "Rota")
    lookup = Decided("lookup")
    assert asyncio.run(source_sync.retire(src, page, decided=lookup)) and deleted == [page]
    # A list that does not decode is never read as empty: the write is refused, as a
    # failure the turn records, for a page the list may or may not name.
    exclusion_rows.rows[(ORG, HOME, "decks")] = (src.source_id, "{not json")
    with pytest.raises(exclusions.ExclusionsUnreadable):
        asyncio.run(write(other))
    assert wrote == [other]
    # Off the list the page is written again.
    assert _exclude(as_admin, name="decks", remove=[page]).excluded == 0
    assert asyncio.run(write(page)) and wrote == [other, page]
    # A mirrored source's turn reads its list too.
    mirrored = dataclasses.replace(
        src, name="private", access=domain.MIRRORED_ACCESS, mirror="mirror-of-private"
    )
    reads = len(exclusion_rows.reads)
    assert asyncio.run(write(page, mirrored)) and len(exclusion_rows.reads) == reads + 1


def _run_inside(call: Any) -> None:
    """Run `call`, which starts its own event loop, from inside a running one: on a
    thread, to its end."""
    failed: list[BaseException] = []

    def run() -> None:
        try:
            call()
        except BaseException as e:  # noqa: BLE001 — the test's thread reports it
            failed.append(e)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    assert not failed, failed


# -- removal ------------------------------------------------------------------------------


def test_removing_the_source_removes_its_list(
    registry: assigned._Registry, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a removed source leaves its list's entries stored, when a source added
    later under the same name reads the removed one's list, or when removing a source
    that has no list writes a row."""
    assert (assigned.ORG, assigned.HOME) == (ORG, HOME)
    assigned._assign()
    src = registry.rows["notes"]
    entry = Exclusion(assigned_uri(src.source_id, "page-1"), "page-1", "Tide tables")
    detail = exclusions.encode([entry])
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, detail)
    assigned._remove()
    assert registry.rows["notes"].active is False
    assert exclusion_rows.rows[(ORG, HOME, "notes")] == ("", "")
    assert exclusion_rows.writes == [(ORG, HOME, "notes", "", "")]
    # A list a failed write left behind names the removed source's id: the source that
    # takes the name next reads none.
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, detail)
    registry.queue.clear()  # the removed source's copies are retired: its name is free
    assigned._assign()
    later = registry.rows["notes"]
    assert later.source_id != src.source_id
    assert asyncio.run(app.held(later)) == ()
    assert asyncio.run(app.held(src)) == (entry,)
    # A source without a list: its removal reads the row and writes none.
    exclusion_rows.rows.clear()
    writes = len(exclusion_rows.writes)
    assigned._remove()
    assert len(exclusion_rows.writes) == writes


def test_a_source_retired_with_its_namespace_leaves_no_list(
    registry: assigned._Registry, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a source retired because its namespace goes away keeps the titles of
    its excluded documents, or when its list is written empty before its row is
    inactive."""
    assigned._assign()
    src = registry.rows["notes"]
    entry = Exclusion(assigned_uri(src.source_id, "page-1"), "page-1", "Tide tables")
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode([entry]))
    write = exclusion_rows.write
    active: list[bool] = []

    async def after_the_row(*args: Any, **kwargs: Any) -> None:
        active.append(registry.rows["notes"].active)
        await write(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(exclusion_store, "write", after_the_row)
        assert asyncio.run(source_ops.deactivate_namespace_sources(ORG, HOME)) == ["notes"]
    assert exclusion_rows.rows[(ORG, HOME, "notes")] == ("", "") and active == [False]


# -- the statements -----------------------------------------------------------------------


def test_the_list_is_one_row_read_by_key() -> None:
    """Fails when the read leaves `(org, namespace)` or the row's key, reads without
    `FINAL` or a `LIMIT`, sends a statement for no source, or the write stores the list
    anywhere but the source's own row."""
    ch = RecordingCH().on(
        "FROM loom.code_index_state",
        [
            {
                "state_key": "knowledge_source_exclusions:notes",
                "state_value": "id-1",
                "detail": "[]",
            }
        ],
    )
    found = asyncio.run(_READ(ORG, HOME, ["notes", "decks", "notes"], ch=ch))
    assert found == {"notes": exclusion_store.StoredList("id-1", "[]")}
    (statement,) = ch.statements()
    assert statement.sql == (
        "SELECT state_key, state_value, detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND state_key IN {keys:Array(String)} LIMIT {limit:UInt32}"
    )
    assert statement.params == {
        "org": ORG,
        "ns": HOME,
        "keys": ["knowledge_source_exclusions:decks", "knowledge_source_exclusions:notes"],
        "limit": 2,
    }
    assert asyncio.run(_READ(ORG, HOME, [], ch=ch)) == {} and len(ch.statements()) == 1
    asyncio.run(_WRITE(ORG, HOME, "notes", source_id="id-1", detail="[]", ch=ch))
    assert ch.inserted("loom.code_index_state") == [
        {
            "org": ORG,
            "namespace": HOME,
            "state_key": "knowledge_source_exclusions:notes",
            "state_value": "id-1",
            "detail": "[]",
        }
    ]


def test_the_named_copies_are_read_at_their_addresses() -> None:
    """Fails when the read of the copies an exclusion names leaves `(org, namespace)`,
    the sync's actor, the live rows or the source's own range or tag, reads a document's
    text, or reads with no `LIMIT`."""
    prefix = assigned_prefix("00000000-0000-0000-0000-000000000001")
    held = prefix + "a" * 64
    ch = RecordingCH().on(
        "FROM loom.documents",
        [{"source_uri": held, "title": "Tide tables", "document_id": "page-1"}],
    )
    found = asyncio.run(
        source_store.copies_named(ORG, HOME, [held, prefix + "b" * 64, held], prefix=prefix, ch=ch)
    )
    assert found == {held: ("Tide tables", "page-1")}
    (statement,) = ch.statements()
    assert "content" not in statement.sql.replace("content_sha256", "")
    documents = statement.sql.split("FROM loom.documents FINAL", 1)[1]
    for predicate in (
        "WHERE org = {org:String} AND namespace = {ns:String}",
        "source_uri IN {uris:Array(String)}",
        "startsWith(source_uri, {prefix:String})",
        "({tag:String} = '' OR has(tags, {tag:String}))",
        "actor = {actor:String} AND superseded_at IS NULL",
        "LIMIT {limit:UInt32}",
    ):
        assert predicate in documents, predicate
    assert statement.params == {
        "org": ORG,
        "ns": HOME,
        "uris": sorted({held, prefix + "b" * 64}),
        "prefix": prefix,
        "tag": "",
        "actor": domain.SYNC_WORKER_ACTOR,
        "limit": 2,
    }
    assert asyncio.run(source_store.copies_named(ORG, HOME, [], tag="source:decks", ch=ch)) == {}
    assert len(ch.statements()) == 1


def test_the_decoder_refuses_what_the_encoder_does_not_write() -> None:
    """Fails when a row with an extra or missing field, a value that is not text, an
    entry without an address or two entries at one address reads as a list, or an empty
    row does not read as no list."""
    entry = Exclusion("source-doc:a", "page-1", "Tide tables")
    assert exclusions.decode("") == () and exclusions.encode([]) == ""
    assert exclusions.decode(exclusions.encode([entry])) == (entry,)
    good = entry._asdict()
    for bad in (
        {**good, "extra": ""},
        {k: v for k, v in good.items() if k != "title"},
        {**good, "document_id": 7},
        {**good, "source_uri": ""},
        "source-doc:a",
    ):
        with pytest.raises(exclusions.ExclusionsUnreadable):
            exclusions.decode(json.dumps([bad]))
    for detail in (json.dumps([good, good]), json.dumps({"entries": [good]}), "null", "0"):
        with pytest.raises(exclusions.ExclusionsUnreadable):
            exclusions.decode(detail)
    # An address listed twice keeps its first entry; a removed one can be added again.
    other = Exclusion("source-doc:a", "page-1", "Renamed")
    assert exclusions.changed((entry,), [other], []) == (entry,)
    assert exclusions.changed((entry,), [other], ["source-doc:a"]) == (other,)
