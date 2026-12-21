"""Indexed connected content retains its owner generation and the actual reader ACL."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth.context import current_auth_var
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.knowledge.app import connected_accounts as accounts
from server.knowledge.app import coverage_tally
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList, to_json
from server.operations.base import Role, grant_rank
from tests.unit.principals import acting_as
from tests.unit.test_connected_source_authority import _auth
from tests.unit.test_connected_source_authority import _World as _AuthorityWorld

_SID = "11111111-1111-4111-8111-111111111111"
_MIRROR = "acl-" + "a" * 24
_URI = "https://docs.example/file#" + _SID


class _World(_AuthorityWorld):
    """External directory, source discovery and indexed permission metadata."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, http: httpx.AsyncClient) -> None:
        super().__init__(monkeypatch, http)
        assert self.source is not None
        self.source = replace(self.source, source_id=_SID, mirror=_MIRROR)
        self.started = datetime.now(UTC)
        self.source_queries: list[str] = []
        self.document = {
            "org": "team",
            "namespace": _MIRROR,
            "source_uri": _URI,
            "tags": ["source-id:" + _SID],
            "version": 10,
            "revision": 1,
            "title": "A checked document",
            "superseded_at": None,
            "access_json": to_json(AccessList(owner="person", emails=("reader@example.com",))),
        }
        monkeypatch.setattr(app.store, "_default_client", lambda: self)
        monkeypatch.setattr(app.mirrors_repo, "mirrors_of", self.mirrors)
        monkeypatch.setattr(app.store, "listings", self.listings)
        monkeypatch.setattr(app.store, "metadata", self.metadata)
        monkeypatch.setattr(app.pg, "enabled", lambda: False)
        monkeypatch.setattr(app.settings, "knowledge_source_acl_stale_seconds", 3600)

    async def query_all(self, query: str, params: dict[str, Any], **kw: Any):
        if "FROM loom.knowledge_sources FINAL" in query:
            assert params == {"org": "team", "names": ["shared-space"]}
            self.source_queries.append(query)
            # This fake applies the discovery SQL's persisted credential-mode predicate.
            if self.source is None or "credential_mode = 'shared'" in query:
                return []
            return [
                {
                    "namespace": "shared-space",
                    "name": "documents",
                    "credential_mode": self.source.credential_mode,
                    "source_id": self.source.source_id,
                }
            ]
        if params.get("sub") in {"reader", "reader@example.com"}:
            assert "FROM loom.namespaces" in query and params["org"] == "team"
            return [
                {
                    "namespace": "personal-reader",
                    "owner_email": "reader",
                    "contact_email": "reader@example.com",
                    "password_hash": "verified-reader-password-hash",
                    "hosted_domain": "",
                    "issuer": "",
                }
            ]
        return await super().query_all(query, params, **kw)

    async def query_one(self, query: str, params: dict[str, Any], **kw: Any):
        if "AS grants" in query and params["sub"] in {"reader", "reader@example.com"}:
            assert params["org"] == "team"
            return {
                "grants": [("shared-space", grant_rank("viewer"))],
                "spellings": ["reader", "reader@example.com"],
                "held": ["reader", "reader@example.com"],
            }
        if "SELECT role FROM loom.namespace_grants" in query and "reader" in params["subs"]:
            assert params["org"] == "team" and params["ns"] == "shared-space"
            return {"role": "viewer"}
        return await super().query_one(query, params, **kw)

    async def deactivated(self, email: str, *, org: str = "") -> bool:
        if email == "reader@example.com":
            return False
        return await super().deactivated(email, org=org)

    async def mirrors(self, org: str, namespaces: list[str], **kw: Any):
        assert org == "team" and kw == {"live_only": True}
        return {_MIRROR: "shared-space"} if "shared-space" in namespaces else {}

    async def listings(self, org: str, pairs: list[tuple[str, str]]):
        assert org == "team"
        return (
            [{"namespace": _MIRROR, "source_id": _SID, "started_at": self.started}]
            if (_MIRROR, _SID) in pairs
            else []
        )

    async def metadata(self, org: str, pairs: list[tuple[str, str]]):
        assert org == "team" and pairs == [(_MIRROR, _URI)]
        return [dict(self.document)]


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch):
    async def no_provider(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("indexed reads cannot mint or use a provider token")

    token = request_work._current.set(None)
    bag = request_work.begin()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(no_provider)) as http:
            state = _World(monkeypatch, http)
            yield state, bag
            assert state.refresh_requests == state.native_requests == []
            assert state.writes == []
    finally:
        request_work._current.reset(token)


def _candidate() -> dict[str, Any]:
    return {"namespace": _MIRROR, "source_uri": _URI, "doc_version": 10, "revision": 1}


@pytest.mark.parametrize("subject", ("person@example.com", "reader@example.com"))
async def test_current_connected_owner_and_independently_admitted_reader_can_read(
    world, subject: str
) -> None:
    state, bag = world
    with acting_as(_auth(subject=subject)):
        plan = await app.prepare("team", ["shared-space"])
        assert plan.sources == {(_MIRROR, _SID): "shared-space"}
        [admitted] = await plan.check([_candidate()], chunks=True)
        assert admitted.document == state.document and admitted.namespace == "shared-space"
        assert plan.current(admitted)
    assert plan.marked and not plan.unread and bag.mirror_marked
    assert state.source_queries


async def test_namespace_viewer_without_the_documents_acl_is_not_its_owner(world) -> None:
    state, bag = world
    state.document["access_json"] = to_json(AccessList(owner="person"))
    with acting_as(_auth(subject="reader@example.com")):
        plan = await app.prepare("team", ["shared-space"])
        assert plan.sources == {(_MIRROR, _SID): "shared-space"}
        assert await plan.check([_candidate()], chunks=True) == []
    assert bag.mirror_marked


@pytest.mark.parametrize("change", ("generation", "owner-grant", "scim", "items", "auth"))
async def test_scope_refresh_removes_retained_evidence_after_authority_changes(
    world, change: str
) -> None:
    state, _bag = world
    auth = _auth()
    with acting_as(auth):
        plan = await app.prepare("team", ["shared-space"])
        [admitted] = await plan.check([_candidate()], chunks=True)
        evidence = app.AccessEvidence.from_admitted(admitted)
        assert plan.current_evidence(evidence)
        assert state.source is not None
        if change == "generation":
            account = state.rows["team", "person", "gdrive"]
            generation = accounts._next_connection(account.connection_id)
            state.rows["team", "person", "gdrive"] = replace(account, connection_id=generation)
            state.fences[accounts._fence_key(generation)] = generation
            state.source = replace(state.source, connection_id=generation)
        elif change == "owner-grant":
            state.grant = Role.VIEWER
        elif change == "scim":
            state.scim_ended = True
        elif change == "items":
            # In-place mutation must not mutate the request's deep-copied source pin.
            state.source.items.append({"id": "another-file", "kind": "file"})
        else:
            current_auth_var.set(replace(auth))
        assert await plan.check([_candidate()], chunks=True) == []
        assert not plan.current_evidence(evidence)
        assert plan.sources == {} and plan.listing_starts == {}


async def test_a_replaced_registration_cannot_join_an_existing_discovery_plan(world) -> None:
    state, _bag = world
    with acting_as(_auth()):
        plan = await app.prepare("team", ["shared-space"])
        [admitted] = await plan.check([_candidate()], chunks=True)
        assert state.source is not None
        state.source = replace(state.source, source_id="22222222-2222-4222-8222-222222222222")
        assert await plan.check([_candidate()], chunks=True) == []
        assert not plan.current(admitted)
        assert plan.discovery_sources == {(_MIRROR, _SID): "shared-space"}


def _group_read(state: Any, monkeypatch: pytest.MonkeyPatch, *, members: list[str]) -> None:
    """The document readable through one group, whose members were read a year ago."""
    state.document["access_json"] = to_json(AccessList(groups=("staff@example.com",)))

    async def group_members(org: str, wanted: list[tuple[str, str, str]]) -> list[dict]:
        return [
            {
                "namespace": ns,
                "source_id": sid,
                "group": group,
                "members": members,
                "deleted": False,
                "read_at": datetime(2020, 1, 1, tzinfo=UTC),
            }
            for ns, sid, group in wanted
        ]

    monkeypatch.setattr(app.store, "group_members", group_members)


async def test_a_copy_refused_for_its_group_reads_age_is_counted_withheld(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader the access list admits is told its copy was held back for a stale list;
    fails when the age check drops the copy before the count, or counts it twice."""
    state, _bag = world
    _group_read(state, monkeypatch, members=["reader@example.com"])
    with acting_as(_auth(subject="reader@example.com")), coverage_tally.collect() as tally:
        plan = await app.prepare("team", ["shared-space"], keeps_stale=True)
        assert await plan.check([_candidate()], chunks=True) == []
        assert await plan.check([_candidate()], chunks=True) == []
    assert tally.counts() == {"acl_stale": 1}


async def test_a_copy_under_a_stale_listing_is_counted_withheld(world) -> None:
    """A plan that keeps stale lists keeps a source whose listing is past the bound out
    of its discovery scope, in `stale_sources`, so its copies are never searched for the
    answer, and a reader the copy's access list admits is told of one held back for a
    stale list (`count_stale`); fails when the source joins discovery, the copy is
    served, the listing reads as current, or the count is missed or doubled."""
    state, _bag = world
    state.started = datetime.now(UTC) - timedelta(hours=2)
    with acting_as(_auth(subject="reader@example.com")), coverage_tally.collect() as tally:
        plan = await app.prepare("team", ["shared-space"], keeps_stale=True)
        assert plan.discovery_sources == {}
        assert plan.stale_sources == plan.searched_sources == {(_MIRROR, _SID): "shared-space"}
        assert not plan.serves("shared-space", _SID)
        assert await plan.check([_candidate()], chunks=True) == []
        assert tally.counts() == {}
        await plan.count_stale([_candidate()], chunks=True)
        await plan.count_stale([_candidate()], chunks=True)
    assert tally.counts() == {"acl_stale": 1}
    assert not plan.failed


async def test_a_listing_current_again_stops_its_stale_count(world) -> None:
    """A source that completes a listing during the request leaves `stale_sources` at
    the next count and does not join discovery: fails when it is still counted, or
    when its copies are served by a plan that never searched them."""
    state, _bag = world
    state.started = datetime.now(UTC) - timedelta(hours=2)
    with acting_as(_auth(subject="reader@example.com")), coverage_tally.collect() as tally:
        plan = await app.prepare("team", ["shared-space"], keeps_stale=True)
        state.started = datetime.now(UTC)
        await plan.count_stale([_candidate()], chunks=True)
        assert plan.stale_sources == {} and plan.discovery_sources == {}
    assert tally.counts() == {}


@pytest.mark.parametrize("stale", ["group read", "listing"])
async def test_a_stale_copy_the_reader_could_not_read_is_counted_nowhere(
    world, monkeypatch: pytest.MonkeyPatch, stale: str
) -> None:
    """The count discloses nothing: a copy whose access list leaves the reader out is
    not counted, however old its group read or its listing."""
    state, _bag = world
    if stale == "listing":
        state.started = datetime.now(UTC) - timedelta(hours=2)
        state.document["access_json"] = to_json(AccessList(owner="person"))
    else:
        _group_read(state, monkeypatch, members=["someone@example.com"])
    with acting_as(_auth(subject="reader@example.com")), coverage_tally.collect() as tally:
        plan = await app.prepare("team", ["shared-space"], keeps_stale=True)
        assert await plan.check([_candidate()], chunks=True) == []
        await plan.count_stale([_candidate()], chunks=True)
    assert tally.counts() == {}


@pytest.mark.parametrize("stale", ["group read", "listing"])
async def test_a_plan_that_keeps_no_stale_list_leaves_it_out_when_read(
    world, monkeypatch: pytest.MonkeyPatch, stale: str
) -> None:
    """A read that counts nothing (knowledge.list, knowledge.get, a source read) drops a
    listing or a group read past the bound as it reads it: the stale mirror is neither
    searched nor checked, and nothing is counted though a tally is open. Fails when a
    plan keeps stale lists it was not asked to."""
    state, _bag = world
    if stale == "listing":
        state.started = datetime.now(UTC) - timedelta(hours=2)
    else:
        _group_read(state, monkeypatch, members=["reader@example.com"])
    with acting_as(_auth(subject="reader@example.com")), coverage_tally.collect() as tally:
        plan = await app.prepare("team", ["shared-space"])
        assert await plan.check([_candidate()], chunks=True) == []
        await plan.count_stale([_candidate()], chunks=True)
        found = plan.searched_sources
    assert tally.counts() == {} and plan.stale_sources == {}
    assert found == ({} if stale == "listing" else {(_MIRROR, _SID): "shared-space"})


@pytest.mark.parametrize("keeps_stale", [False, True])
async def test_a_current_copy_is_counted_nowhere(world, keeps_stale: bool) -> None:
    with acting_as(_auth(subject="reader@example.com")), coverage_tally.collect() as tally:
        plan = await app.prepare("team", ["shared-space"], keeps_stale=keeps_stale)
        assert plan.serves("shared-space", _SID)
        assert len(await plan.check([_candidate()], chunks=True)) == 1
    assert tally.counts() == {}


def test_a_copy_refused_for_a_stale_group_read_alone_is_counted() -> None:
    """`stale_counted` takes every group read as current, so a copy refused only for its
    group's age is counted; `current` still refuses it. The listing is current, so the
    group read's age alone decides."""
    old, now = datetime(2025, 1, 1, tzinfo=UTC), datetime.now(UTC)
    reader = ReaderIdentity("lee", frozenset({"lee@example.com"}), frozenset())
    plan = app.ReadPlan("acme", listing_starts={(_MIRROR, _SID): now}, reader=reader)
    document = {"namespace": _MIRROR, "source_uri": _URI, "tags": ["source-id:" + _SID]}

    def item(groups: tuple[str, ...], *, read_at: datetime = old) -> app.Admitted:
        return app.Admitted(
            "team",
            _candidate(),
            document,
            AccessList(groups=groups),
            groups=(("staff@example.com", read_at),),
            reader_emails=reader.emails,
        )

    assert plan.current(item(("staff@example.com",), read_at=now))
    assert plan.stale_counted(item(("staff@example.com",)))
    assert not plan.current(item(("staff@example.com",)))
    assert not plan.stale_counted(item(("other@example.com",)))
