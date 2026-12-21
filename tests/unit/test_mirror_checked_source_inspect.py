"""Source inspection reads only the requested source's checked title sample."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.errors import AuthInsufficientError
from server.knowledge.api.models_sources import KnowledgeSourceInspectInput
from server.knowledge.app import (
    connected_accounts,
    crawl_authority,
    crawl_sources,
    source_access,
    source_titles,
)
from server.knowledge.app import sources as app
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import connected_accounts as account_store
from server.memory.app.decision_lineage import CascadeTally, SourceTally
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH

SID = "11111111-1111-4111-8111-111111111111"
MIRROR = "acl-" + "1" * 24
NOW = datetime(2025, 1, 1, tzinfo=UTC)
# The plan as the handler prepares it; `world` puts a stand-in under the module's name.
_PREPARE = source_access.prepare


@pytest.fixture
def world(monkeypatch):
    events = []
    # The decisions mined from the source's documents: a read of the memory plane's own.
    monkeypatch.setattr(
        app.decision_lineage, "cascade_by_source", AsyncMock(return_value=CascadeTally())
    )
    monkeypatch.setattr(
        app.decision_lineage, "source_decisions", AsyncMock(return_value=SourceTally())
    )
    plan = SimpleNamespace(marked=True, failed=False, unread=False)
    src = KnowledgeSource(
        "acme",
        "team",
        "notes",
        "gdrive",
        SID,
        access="mirrored",
        created_by="owner",
        created_at=NOW,
    )

    async def prepare(org, namespaces):
        assert (org, namespaces) == ("acme", ["team"])
        events.append("prepare")
        return plan

    async def registry(*args):
        assert args == ("acme", "team", "notes")
        events.append("registry")
        return src

    async def states(*args):
        assert args == ("acme", "team", {"notes": SID})
        events.append("states")
        return {}

    async def titles(checked, namespace, *, limit, source_id):
        assert checked is plan and namespace == "team" and limit == 200 and source_id == SID
        events.append("titles")
        return [
            source_titles.Title(
                "gdrive:file#native",
                "Notes",
                "html",
                "gdrive",
                "r1",
                7,
                0,
                NOW,
                SimpleNamespace(mirrored=True, check=AsyncMock(), fresh=lambda: True),
                (MIRROR, "gdrive:file#native"),
            )
        ]

    monkeypatch.setattr(source_access, "prepare", AsyncMock(side_effect=prepare))
    monkeypatch.setattr(app, "_source_or_404", AsyncMock(side_effect=registry))
    monkeypatch.setattr(app.store, "read_states", AsyncMock(side_effect=states))
    monkeypatch.setattr(
        app.store,
        "source_documents",
        AsyncMock(
            return_value=[
                {
                    "source_uri": "https://example.com/ordinary",
                    "title": "Ordinary",
                    "ingested_at": NOW,
                },
            ]
        ),
    )
    monkeypatch.setattr(source_titles, "collect", AsyncMock(side_effect=titles))
    # The turn map of the title's stored copy: a Meet export's markers.
    meet = TurnMap("meeting", "meeting", NOW, "marker", None, "", "", (), (), (), False)

    async def maps(org, keys, *, with_turns):
        assert org == "acme" and keys == [(MIRROR, "gdrive:file#native", 0)]
        assert not with_turns
        events.append("maps")
        return {keys[0]: meet}

    monkeypatch.setattr(app.discussion_turns, "turn_maps_many", AsyncMock(side_effect=maps))
    counts = {"turn": 0, "marker": 1, "section": 0, "pending": 0}
    monkeypatch.setattr(app.discussion_turns, "precision_counts", AsyncMock(return_value=counts))
    monkeypatch.setattr(
        app.discussion_turns,
        "precisions_of",
        AsyncMock(return_value={"https://example.com/ordinary": "marker"}),
    )
    return plan, src, events


async def inspect():
    return await app.handle_knowledge_source_inspect(
        KnowledgeSourceInspectInput(org="acme", namespace="team", name="notes")
    )


async def test_mirror_source_inspection_checks_own_titles_after_public_registry_state(world):
    output = await inspect()
    assert world[2] == ["prepare", "registry", "states", "titles", "maps"]
    assert output.name == "notes" and output.created_by == "owner"
    assert output.config == {}
    assert [doc.model_dump() for doc in output.documents] == [
        {
            "source_uri": "gdrive:file#native",
            "title": "Notes",
            "source_revision": "r1",
            "ingested_at": NOW.isoformat(),
            # A mirrored document names no upstream id: its source has no exclusion list.
            "document_id": "",
            "item_time": NOW.isoformat(),
            "time_precision": "marker",
        }
    ]
    # A mirror's counts are not shown: its documents are the checked sample.
    assert output.time_precision_counts == {}
    app.store.source_documents.assert_not_awaited()


async def test_an_unread_map_of_a_mirrored_title_leaves_its_turn_times_empty(world):
    app.discussion_turns.turn_maps_many.side_effect = RuntimeError("private row or cause")
    output = await inspect()
    assert [(d.item_time, d.time_precision) for d in output.documents] == [("", "")]


async def test_a_mirrored_source_with_no_checked_title_reads_no_turn_map(world):
    source_titles.collect.side_effect = None
    source_titles.collect.return_value = []
    output = await inspect()
    assert output.documents == [] and output.time_precision_counts == {}
    app.discussion_turns.turn_maps_many.assert_not_awaited()


async def test_an_export_the_reader_is_not_admitted_to_is_neither_listed_nor_counted(world):
    """The mirror holds a second export, which the reader's check leaves out of the
    titles: its map is not read, it is not listed, and no count reveals it."""
    admitted = (MIRROR, "gdrive:file#native")
    held = (MIRROR, "gdrive:other#native")
    meet = TurnMap("meeting", "meeting", NOW, "marker", None, "", "", (), (), (), False)
    stored = {(*admitted, 0): meet, (*held, 0): meet}

    async def maps(org, keys, *, with_turns):
        return {key: stored[key] for key in keys if key in stored}

    app.discussion_turns.turn_maps_many.side_effect = maps
    output = await inspect()
    assert [d.source_uri for d in output.documents] == ["gdrive:file#native"]
    assert output.time_precision_counts == {}
    [[_org, keys], _kwargs] = app.discussion_turns.turn_maps_many.await_args
    assert keys == [(*admitted, 0)]
    app.discussion_turns.precision_counts.assert_not_awaited()
    app.discussion_turns.precisions_of.assert_not_awaited()


async def test_ordinary_source_inspection_keeps_its_existing_document_lookup(world, monkeypatch):
    monkeypatch.setattr(
        app, "_source_or_404", AsyncMock(return_value=replace(world[1], access="namespace"))
    )
    output = await inspect()
    assert [doc.source_uri for doc in output.documents] == ["https://example.com/ordinary"]
    app.store.source_documents.assert_awaited_once_with("acme", "team", "source:notes")
    source_titles.collect.assert_not_awaited()
    assert world[2] == ["prepare", "states"]
    # A namespace source's counts and each document's precision come from its own reads.
    assert output.time_precision_counts == {"turn": 0, "marker": 1, "section": 0, "pending": 0}
    assert [d.time_precision for d in output.documents] == ["marker"]
    app.discussion_turns.precision_counts.assert_awaited_once_with("acme", "team", "source:notes")
    app.discussion_turns.turn_maps_many.assert_not_awaited()


async def test_denied_titles_do_not_expose_document_count_or_status(world):
    world[0].failed = True
    source_titles.collect.side_effect = None
    source_titles.collect.return_value = []
    output = await inspect()
    assert output.documents == []
    assert output.sync.status == ""
    app.store.source_documents.assert_not_awaited()


async def test_source_title_cancellation_propagates(world):
    source_titles.collect.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await inspect()


@pytest.fixture
def owned(world, monkeypatch):
    """The source as a connected one that its owner inspects with standing. The handler's
    own decisions and the plan are real; the mocks are the reads under them: the plan's
    (`sources`, `mirrors`, `listings`, `reader`, and `confirmed`, the owner's connection
    for this request), the caller's canonical subject (`caller`), the owner's account
    (`account`) and standing (`standing`), and the title read (`titles`)."""
    src = replace(world[1], credential_mode="connected", owner_subject="owner", connection_id="c-1")
    auth = AuthInfo(
        subject="owner",
        org="acme",
        namespaces=("team",),
        roles=(Role.WRITER,),
        session_id="sid",
        is_service_account=False,
    )
    reads = SimpleNamespace(
        sources=AsyncMock(
            return_value=[
                {
                    "namespace": "team",
                    "name": "notes",
                    "credential_mode": "connected",
                    "source_id": SID,
                    "owner_subject": "owner",
                }
            ]
        ),
        mirrors=AsyncMock(return_value={MIRROR: "team"}),
        listings=AsyncMock(
            return_value=[{"namespace": MIRROR, "source_id": SID, "started_at": NOW}]
        ),
        reader=AsyncMock(
            return_value=ReaderIdentity("owner", frozenset({"owner@example.com"}), frozenset())
        ),
        confirmed=AsyncMock(),
        caller=AsyncMock(return_value=("acme", "owner")),
        account=AsyncMock(return_value=SimpleNamespace()),
        standing=AsyncMock(),
        titles=AsyncMock(return_value=[]),
        at=NOW,
    )
    bound = request_work._current.set(None)
    request_work.begin()
    monkeypatch.setattr(source_access, "prepare", _PREPARE)
    monkeypatch.setattr(source_access, "current_auth", lambda: auth)
    monkeypatch.setattr(source_access.settings, "auth_required", True)
    monkeypatch.setattr(source_access.settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(source_access, "now", lambda: reads.at)
    monkeypatch.setattr(source_access, "check_authorized", AsyncMock())
    monkeypatch.setattr(source_access, "resolve_reader", reads.reader)
    monkeypatch.setattr(source_access.store, "active_sources", reads.sources)
    monkeypatch.setattr(source_access.mirrors_repo, "mirrors_of", reads.mirrors)
    monkeypatch.setattr(source_access.store, "listings", reads.listings)
    monkeypatch.setattr(connected_accounts, "validate_indexed", reads.confirmed)
    monkeypatch.setattr(connected_accounts, "own_subject", reads.caller)
    monkeypatch.setattr(connected_accounts, "_source_standing", reads.standing)
    monkeypatch.setattr(account_store, "get", reads.account)
    monkeypatch.setattr(app, "_source_or_404", AsyncMock(return_value=src))
    monkeypatch.setattr(app.store, "latest_source", AsyncMock(return_value=src))
    monkeypatch.setattr(source_titles, "collect", reads.titles)
    yield reads
    request_work._current.reset(bound)


async def test_the_owner_reads_fresh_then_stale_as_the_listing_ages(owned):
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == "fresh"
    owned.at = NOW + timedelta(seconds=3600)
    assert (await inspect()).permission_evidence == "fresh"
    # One second past the bound the check holds no current listing and admits nobody.
    owned.at = NOW + timedelta(seconds=3601)
    assert (await inspect()).permission_evidence == "stale"


@pytest.mark.parametrize(
    "subject",
    ["admin", "writer", None],
    ids=["an-admin-of-the-collection", "another-writer", "a-token"],
)
async def test_a_reader_who_is_not_the_owner_gets_no_evidence_state(owned, subject, monkeypatch):
    if subject == "admin":
        # An administrator by the token's role and by the collection's grant.
        admin = replace(source_access.current_auth(), roles=(Role.ADMIN,))
        monkeypatch.setattr(source_access, "current_auth", lambda: admin)
        monkeypatch.setattr(app.authz, "row_in_scope", AsyncMock(return_value=True))
    if subject:
        owned.caller.return_value = ("acme", subject)
    else:
        # A token reads as no person, so it has no canonical subject to own a source by.
        owned.caller.side_effect = AuthInsufficientError("a personal identity is required")
    seen = await inspect()
    owned.caller.assert_awaited_once()
    assert not seen.owned_by_caller and seen.permission_evidence == ""
    # The plan served the source all the while: its owner would have read `fresh`.
    owned.listings.assert_awaited_once()


@pytest.mark.parametrize("lapse", ["grant-lowered", "account-gone"])
async def test_an_owner_without_standing_gets_no_evidence_state(owned, lapse):
    if lapse == "grant-lowered":
        owned.standing.side_effect = connected_accounts.OwnerUnavailable()
    else:
        owned.account.return_value = None
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == ""
    owned.titles.assert_not_awaited()


@pytest.mark.parametrize("stage", ["sources", "mirrors", "listings", "reader"])
async def test_an_unreadable_plan_reads_unknown(owned, stage):
    getattr(owned, stage).side_effect = RuntimeError("private row or backend cause")
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == "unknown"


async def test_a_plan_that_fails_while_titles_are_read_answers_unknown(owned):
    async def failing(plan, namespace, *, limit, source_id):
        # Up to the title read the plan served the source, which reads as `fresh`.
        assert plan.serves("team", SID) and not plan.failed
        plan.failed = True
        return []

    owned.titles.side_effect = failing
    assert (await inspect()).permission_evidence == "unknown"
    owned.titles.assert_awaited_once()


async def test_an_unmarked_plan_answers_unknown(owned):
    # The plan found no mirrored registration to bind, so it read no listing at all:
    # `stale` would say a sync brings the listing back.
    owned.sources.return_value = []
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == "unknown"
    owned.listings.assert_not_awaited()
    plan = owned.titles.await_args.args[0]
    assert not plan.marked and not plan.unread and not plan.failed


@pytest.mark.parametrize(
    "cause", ["no-live-mirror", "two-live-mirrors", "a-connection-not-confirmed"]
)
async def test_a_source_the_check_dropped_reads_stale_never_fresh(owned, cause):
    if cause == "no-live-mirror":
        owned.mirrors.return_value = {}
    elif cause == "two-live-mirrors":
        owned.mirrors.return_value = {MIRROR: "team", "acl-" + "2" * 24: "team"}
    else:
        owned.confirmed.side_effect = connected_accounts.unavailable()
    assert (await inspect()).permission_evidence == "stale"
    plan = owned.titles.await_args.args[0]
    assert plan.marked and not plan.unread and not plan.failed


async def test_the_evidence_state_adds_no_statement(owned, monkeypatch):
    # Every read the handler makes is one of the fixture's; a statement beyond them
    # reaches this client, which records it.
    ch = RecordingCH().install(monkeypatch)
    assert (await inspect()).permission_evidence == "fresh"
    assert len(ch.calls) == 0
    # The plan's reads and the title read, once each: the state is read from that plan.
    for read in (owned.sources, owned.mirrors, owned.listings, owned.reader, owned.titles):
        read.assert_awaited_once()


@pytest.fixture
def administered(owned, monkeypatch):
    """`owned`'s world as an administrator of the collection who owns no source reads
    it: `grant` is the grant check on the source's namespace, and `register` replaces
    the registered source and the rows the plan reads of it. A crawl source's operator
    check refuses, so the administrator is shown none of its details."""
    owned.caller.return_value = ("acme", "admin")
    owned.grant = AsyncMock(return_value=True)
    # The handler acts for the principal the plan was prepared for.
    monkeypatch.setattr(app, "current_auth", source_access.current_auth)
    monkeypatch.setattr(app.authz, "row_in_scope", owned.grant)
    # The card read and the rate read ask the admin grant, and the retirements read asks
    # it or, for a mirrored source, the platform admin role, tested in
    # test_catalog_admin.py, test_source_rate_views.py and test_knowledge_sources.py: none
    # here, so `grant` counts the owner and listing state checks alone.
    monkeypatch.setattr(app.catalog_admin, "cards_of", AsyncMock(return_value={}))
    monkeypatch.setattr(app, "_fill_retirements", AsyncMock())
    monkeypatch.setattr(app, "_fill_rate", AsyncMock())
    monkeypatch.setattr(source_access.settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(
        crawl_sources, "require_operator", AsyncMock(side_effect=crawl_sources.unavailable())
    )
    monkeypatch.setattr(crawl_authority, "validate_indexed", AsyncMock())

    def register(**changes):
        src = replace(app._source_or_404.return_value, **changes)
        app._source_or_404.return_value = app.store.latest_source.return_value = src
        owned.sources.return_value = [
            {
                "namespace": "team",
                "name": "notes",
                "credential_mode": src.credential_mode,
                "source_id": SID,
                "owner_subject": src.owner_subject,
            }
        ]
        owned.listings.return_value = [
            {
                "namespace": MIRROR,
                "source_id": SID,
                "started_at": NOW,
                "crawl_generation": src.crawl_generation,
            }
        ]
        return src

    owned.register = register
    return owned


_UNOWNED = {"owner_subject": "", "connection_id": ""}


async def test_an_administrator_reads_the_state_of_a_crawl_source(administered):
    administered.register(credential_mode="crawl", **_UNOWNED)
    seen = await inspect()
    assert seen.permission_evidence == "fresh"
    # Nothing else of the source is the administrator's: its selection is an operator's.
    assert seen.items == [] and seen.created_by == "" and seen.owner_subject == ""
    administered.titles.assert_not_awaited()
    # One second past the bound the check holds no current listing and admits nobody.
    administered.at = NOW + timedelta(seconds=3601)
    assert (await inspect()).permission_evidence == "stale"


async def test_an_administrator_reads_the_state_of_a_shared_permission_checked_source(
    administered,
):
    administered.register(credential_mode="shared", **_UNOWNED)
    seen = await inspect()
    assert seen.access_rule.reader_policy == "source_permission_checked"
    assert seen.permission_evidence == "fresh"
    # Read from the plan the title sample used, after it.
    administered.titles.assert_awaited_once()
    administered.listings.return_value = []
    assert (await inspect()).permission_evidence == "stale"


async def test_an_administrator_gets_no_state_of_anothers_connected_source(administered):
    seen = await inspect()
    # The plan serves the source: its owner would read `fresh`, and that is the owner's.
    administered.listings.assert_awaited_once()
    assert seen.owner_subject == "owner" and not seen.owned_by_caller
    assert seen.permission_evidence == ""
    assert seen.items == [] and seen.config == {} and seen.created_by == ""
    assert seen.sync.status == "" and seen.documents == []
    administered.titles.assert_not_awaited()


@pytest.mark.parametrize("mode", ["connected", "shared", "crawl"])
async def test_a_reader_gets_neither_the_owner_nor_the_state(administered, mode):
    administered.grant.return_value = False
    if mode != "connected":
        administered.register(credential_mode=mode, **_UNOWNED)
    seen = await inspect()
    # The plan served the source all the while: an administrator would have read `fresh`.
    administered.listings.assert_awaited_once()
    administered.grant.assert_awaited_once_with("acme", "team", Role.ADMIN, hides_answer=False)
    assert seen.owner_subject == "" and seen.permission_evidence == ""


async def test_a_collection_wide_source_has_no_state(administered):
    # Every reader of the namespace reads its copies: no listing decides anything.
    administered.register(credential_mode="shared", access="namespace", **_UNOWNED)
    seen = await inspect()
    assert seen.access_rule.reader_policy == "collection_wide"
    assert seen.permission_evidence == "" and seen.owner_subject == ""
    administered.grant.assert_not_awaited()


@pytest.mark.parametrize("mode", ["connected", "shared", "crawl"])
async def test_sign_in_off_serves_neither(administered, mode, monkeypatch):
    # With sign-in off the grant check passes every caller, so it is never asked.
    monkeypatch.setattr(source_access.settings, "auth_required", False)
    if mode != "connected":
        administered.register(credential_mode=mode, **_UNOWNED)
    seen = await inspect()
    assert seen.owner_subject == "" and seen.permission_evidence == ""
    administered.grant.assert_not_awaited()


@pytest.mark.parametrize("mode", ["connected", "shared", "crawl"])
async def test_a_call_that_carries_no_principal_serves_neither(administered, mode, monkeypatch):
    # The grant check passes a call with no principal, so it is never asked.
    monkeypatch.setattr(app, "current_auth", lambda: None)
    if mode != "connected":
        administered.register(credential_mode=mode, **_UNOWNED)
    seen = await inspect()
    assert seen.owner_subject == "" and seen.permission_evidence == ""
    administered.grant.assert_not_awaited()


async def test_serving_the_owner_to_an_administrator_marks_the_request(administered):
    assert not request_work.mirror_marked()
    assert (await inspect()).owner_subject == "owner"
    # A marked request's stored arguments are masked, the owner's name among them.
    assert request_work.mirror_marked()


@pytest.mark.parametrize("mode", ["connected", "shared", "crawl"])
async def test_no_mark_serves_neither(administered, mode):
    if mode != "connected":
        administered.register(credential_mode=mode, **_UNOWNED)
    bag = request_work._current.set(None)
    try:
        seen = await inspect()
    finally:
        request_work._current.reset(bag)
    assert seen.owner_subject == "" and seen.permission_evidence == ""
    administered.grant.assert_not_awaited()


@pytest.mark.parametrize("mode", ["connected", "shared", "crawl"])
async def test_an_unverifiable_grant_shows_neither(administered, mode):
    administered.grant.side_effect = RuntimeError("private row or backend cause")
    if mode != "connected":
        administered.register(credential_mode=mode, **_UNOWNED)
    seen = await inspect()
    administered.grant.assert_awaited_once()
    assert seen.name == "notes" and seen.access_rule.reader_policy == "source_permission_checked"
    assert seen.owner_subject == "" and seen.permission_evidence == ""
