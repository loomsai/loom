"""A document source's access rule (`domain.access_rule`): the policy each registry row
answers, and that no policy names a reader the permission check refuses."""

from __future__ import annotations

import dataclasses
import itertools
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.knowledge.api.models_worker_setup import WorkerSourceSetup
from server.knowledge.app import source_access, source_sync, source_sync_mirror
from server.knowledge.app import sources as source_ops
from server.knowledge.app.mcp_worker_setup_source import servable
from server.knowledge.domain import access_list, source_crawl
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.mcp_identity import ResourceIdentity, selection_sha256
from server.knowledge.domain.mcp_worker_setup import (
    ApprovedWorkerAccount,
    SetupCaller,
    SetupDestination,
    SetupIntent,
    SetupState,
    VerifiedSelectionGrant,
    plan_worker_setup,
)
from server.knowledge.domain.mcp_worker_source import (
    WORKER_REGISTRATION,
    ReaderConnection,
    WorkerSourceConfig,
    copy_kept,
    encode_worker_source,
    worker_access_rule,
    worker_copied,
)
from server.knowledge.domain.sources import AccessRule, KnowledgeSource, access_rule
from server.settings import settings
from tests.unit.principals import acting_as, principal

_MIRROR = "acl-" + "a" * 24
_SOURCE_ID = "11111111-2222-4333-8444-555555555555"
# Every kind and mode whose copies the sync writes into a mirror (`mirror_synced`).
_MIRRORED = [
    ("gdrive", "shared"),
    ("gdrive", "connected"),
    ("gdrive", "crawl"),
    ("notion", "connected"),
    ("linear", "connected"),
]
# Sign-in, mirrored sources, worker team reads and worker copies, each on and off.
_SWITCHES = list(itertools.product([True, False], repeat=4))
# Every switch on: the deployment stops no read.
_ON = {"auth_on": True, "mirrors_on": True, "team_reads_on": True, "copies_on": True}


def _source(
    kind: str, mode: str = "shared", access: str = "namespace", **kw: Any
) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="plans",
        kind=kind,
        source_id=_SOURCE_ID,
        credential_mode=mode,
        access=access,
        owner_subject="owner" if mode == "connected" else "",
        mirror=_MIRROR if access == domain.MIRRORED_ACCESS else "",
        **kw,
    )


def _mirrored(kind: str, mode: str) -> KnowledgeSource:
    return _source(kind, mode, domain.MIRRORED_ACCESS)


@pytest.mark.parametrize("kind", domain.KINDS)
def test_a_shared_credential_source_is_read_by_every_reader(kind: str) -> None:
    for auth_on, mirrors_on, team_reads_on, copies_on in _SWITCHES:
        rule = access_rule(
            _source(kind),
            auth_on=auth_on,
            mirrors_on=mirrors_on,
            team_reads_on=team_reads_on,
            copies_on=copies_on,
        )
        # Neither switch stops a namespace's own documents, and no limit narrows them.
        assert rule == AccessRule(domain.POLICY_COLLECTION_WIDE, stores_copy=True)


async def _written(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource, turn_list: AccessList
) -> AccessList:
    """The permission list `write_document` hands the upsert for a turn's `turn_list`."""
    seen: list[AccessList] = []

    async def free(_src: KnowledgeSource, _uri: str) -> bool:
        return True

    async def upsert(_request: Any, *, permissions: AccessList, **_: Any) -> None:
        seen.append(permissions)

    monkeypatch.setattr(source_sync, "_may_write", free)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", upsert)
    wrote = await source_sync.write_document(
        src,
        {"id": "file-1", "name": "Plan"},
        "https://store.example/file-1",
        "text",
        ingested_format="text",
        permissions=turn_list,
    )
    assert wrote
    return seen[0]


@pytest.mark.parametrize(("kind", "mode"), _MIRRORED)
async def test_a_connected_page_store_source_is_read_by_its_owner_alone(
    monkeypatch: pytest.MonkeyPatch, kind: str, mode: str
) -> None:
    src = _mirrored(kind, mode)
    turn_list = AccessList(emails=("named@example.com",), groups=("team@example.com",))
    written = await _written(monkeypatch, src, turn_list)
    # The writer and the rule ask one predicate: where it holds the stored list names the
    # owner alone, and elsewhere the turn's list is stored as read.
    assert domain.owner_only(src) is ((kind, mode) == ("notion", "connected"))
    assert written == (AccessList(owner="owner") if domain.owner_only(src) else turn_list)
    rule = access_rule(src, **_ON)
    assert (rule.reader_policy == domain.POLICY_OWNER_ONLY) is domain.owner_only(src)
    if domain.owner_only(src):
        assert rule == AccessRule(domain.POLICY_OWNER_ONLY, stores_copy=True)


@pytest.mark.parametrize(
    "src",
    [
        # A worker row no worker was assigned to, by each of its markers.
        _source("mcp"),
        _source("gdrive", "worker"),
        _source("gdrive", worker_history=domain.WorkerSourceHistory("mcp", "", "{}", "[]", "{}")),
        # An `access` or a mode this build does not write.
        _source("gdrive", access="a-later-build"),
        _source("notion", "shared", domain.MIRRORED_ACCESS),
        _source("recording", "connected", domain.MIRRORED_ACCESS),
        _source("notion", "crawl", domain.MIRRORED_ACCESS),
        _source("gdrive", "connected"),
        _source("gdrive", "a-later-mode", domain.MIRRORED_ACCESS),
    ],
)
def test_a_worker_row_and_an_unserved_access_state_no_rule(src: KnowledgeSource) -> None:
    for auth_on, mirrors_on, team_reads_on, copies_on in _SWITCHES:
        # Never `collection_wide` (everyone) nor `unavailable` (nobody): another build or
        # a worker may serve the row.
        assert access_rule(
            src,
            auth_on=auth_on,
            mirrors_on=mirrors_on,
            team_reads_on=team_reads_on,
            copies_on=copies_on,
        ) == AccessRule(domain.POLICY_NOT_STATED)


def test_a_kind_the_sync_gains_states_no_rule_until_a_row_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(domain, "mirror_synced", lambda _src: True)
    src = _source("recording", "connected", domain.MIRRORED_ACCESS)
    assert access_rule(src, **_ON) == AccessRule(domain.POLICY_NOT_STATED)


@pytest.mark.parametrize(("kind", "mode"), _MIRRORED)
async def test_a_mirrored_source_is_unavailable_with_sign_in_off(
    monkeypatch: pytest.MonkeyPatch, kind: str, mode: str
) -> None:
    for mirrors_on in (True, False):
        rule = access_rule(
            _mirrored(kind, mode), **{**_ON, "auth_on": False, "mirrors_on": mirrors_on}
        )
        assert rule == AccessRule(
            domain.POLICY_UNAVAILABLE, domain.REASON_AUTH_OFF, stores_copy=True
        )

    async def unread(*_a: Any, **_k: Any) -> list[Any]:
        raise AssertionError("sign-in off reads no registration")

    # The gate's plan with sign-in off holds no source, so it admits nothing.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(source_access.store, "active_sources", unread)
    with acting_as(principal("viewer", namespaces=("docs",), service_account=False)):
        plan = await source_access.prepare("acme", ["docs"])
    assert plan.sources == {} and not plan.marked
    assert await plan.check([{"namespace": _MIRROR, "source_uri": "https://x/1"}]) == []


def test_mirrored_sources_off_stops_a_connected_or_crawl_rule_and_not_a_shared_mirrored_one() -> (
    None
):
    for kind, mode in _MIRRORED:
        rule = access_rule(_mirrored(kind, mode), **{**_ON, "mirrors_on": False})
        if mode == "shared":
            # The switch gates the connected and crawl authorities, not a shared mirror.
            assert rule.reader_policy == domain.POLICY_SOURCE_PERMISSION_CHECKED
        else:
            assert rule == AccessRule(
                domain.POLICY_UNAVAILABLE, domain.REASON_MIRRORED_SOURCES_OFF, stores_copy=True
            )


@pytest.mark.parametrize(
    ("kind", "items", "later"),
    [
        ("gdrive", [{"type": "file", "id": "f1"}], False),
        ("gdrive", [{"type": "file", "id": "f1"}, {"type": "file", "id": "f2"}], False),
        ("gdrive", [{"type": "file", "id": "f1"}, {"type": "folder", "id": "d1"}], True),
        ("gdrive", [{"type": "shared_drive", "id": "d1"}], True),
        ("gdrive", [{"type": "filter", "name_contains": "plan"}], True),
        ("gdrive", [], True),
        ("notion", [{"type": "page", "id": "p1"}], True),
        ("notion", [{"type": "database", "id": "p1"}], True),
        ("linear", [{"type": "project", "id": "p1"}], True),
        # A file-shaped item of another kind lists a set all the same.
        ("notion", [{"type": "file", "id": "f1"}], True),
        ("recording", [], True),
    ],
)
def test_later_matches_is_false_only_when_every_item_names_one_file(
    kind: str, items: list[dict[str, Any]], later: bool
) -> None:
    assert domain.takes_later_matches(kind, items) is later


@dataclasses.dataclass(frozen=True)
class _Reader:
    """A reader of the place and how the provider admits them to the file: as the
    `owner`, by a share to their `email`, by a share to a `group` (one the crawl selects
    or not), by a `link` anyone may open, or not at all ("")."""

    name: str
    by: str
    subject: str = "reader"
    emails: frozenset[str] = frozenset()
    # The groups Loom holds a current members row naming the reader for.
    selected_groups: frozenset[str] = frozenset()


_OWNER = "owner@example.com"
_READERS = [
    _Reader("the owner", "owner", subject="owner", emails=frozenset({_OWNER})),
    _Reader("a named reader", "email", emails=frozenset({"named@example.com"})),
    _Reader("an unnamed reader", "", emails=frozenset({"unnamed@example.com"})),
    _Reader("a group-only reader", "group", emails=frozenset({"member@example.com"})),
    _Reader(
        "a reader of a selected group",
        "group",
        emails=frozenset({"member@example.com"}),
        selected_groups=frozenset({"team@example.com"}),
    ),
    _Reader("a link-only share", "link", emails=frozenset({"linked@example.com"})),
    # A service account's or an agent's token: no person, so no email proves anything.
    _Reader("a token that reads as nobody", "", subject=""),
    # The provider shares with named@example.com; this reader has not verified it.
    _Reader("a reader whose verified email is not on the list", ""),
]
# The provider's share list of one file: its owner, a person, a group and a link.
_PERMISSIONS = [
    {"type": "user", "role": "owner", "emailAddress": _OWNER},
    {"type": "user", "role": "reader", "emailAddress": "named@example.com"},
    {"type": "group", "role": "reader", "emailAddress": "team@example.com"},
    {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
]


def _named(rule: AccessRule, reader: _Reader, *, listed: bool) -> bool:
    """Whether `rule` names `reader` among those who read the copy. `listed`: the store
    gave the file's share list."""
    if rule.reader_policy == domain.POLICY_COLLECTION_WIDE:
        return True
    if rule.reader_policy == domain.POLICY_OWNER_ONLY:
        return reader.by == "owner"
    if rule.reader_policy != domain.POLICY_SOURCE_PERMISSION_CHECKED or not reader.subject:
        return False
    if reader.by == "group":
        if domain.LIMIT_GROUPS_NOT_EXPANDED in rule.limits:
            return False
        selected_only = domain.LIMIT_SELECTED_GROUPS_ONLY in rule.limits
        return listed and (bool(reader.selected_groups) or not selected_only)
    if reader.by == "link":
        return listed and domain.LIMIT_LINK_SHARES_NOT_READ not in rule.limits
    return reader.by == "owner" or (reader.by == "email" and listed)


async def _turn_list(src: KnowledgeSource, *, listed: bool) -> AccessList:
    """The list `src`'s turn reads for the file, as its sync builds it."""
    permissions = _PERMISSIONS if listed else None
    if src.kind == "linear":
        # `source_sync_linear.turn`: the owner and the project's members.
        return AccessList(owner=src.owner_subject, emails=(_OWNER, "named@example.com"))
    if src.kind == "notion":
        return access_list.UNREAD  # its turn reads no share list
    if src.credential_mode == "crawl":
        person = source_crawl.Person("customer", "person-1", _OWNER, ())
        owners = [{"me": True, "emailAddress": _OWNER}]
        return source_crawl.crawl_access(person, {"permissions": permissions, "owners": owners})
    return await source_sync_mirror._source_access(
        src, "token", {"id": "file-1", "permissions": permissions}, source_sync.TurnResult()
    )


def _evidence(src: KnowledgeSource, stored: AccessList, reader: _Reader) -> Any:
    groups = reader.selected_groups if src.credential_mode == "crawl" else frozenset()
    return source_access.AccessEvidence(
        _MIRROR,
        _SOURCE_ID,
        stored,
        canonical_owner=stored.owner,
        groups=tuple((group, datetime.now(UTC)) for group in groups),
        reader_emails=reader.emails,
    )


# Each mirrored kind and mode with a file whose share list the store gave, and, for the
# folder store, one it gave no list for.
_FILES = [(*source, True) for source in _MIRRORED] + [
    (kind, mode, False) for kind, mode in _MIRRORED if kind == "gdrive"
]


@pytest.mark.parametrize(("kind", "mode", "listed"), _FILES)
async def test_no_rule_names_a_reader_the_permission_check_refuses(
    monkeypatch: pytest.MonkeyPatch, kind: str, mode: str, listed: bool
) -> None:
    src = _mirrored(kind, mode)
    rule = access_rule(src, **_ON)
    stored = await _written(monkeypatch, src, await _turn_list(src, listed=listed))
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    for reader in _READERS:
        if reader.by == "owner" and mode == "shared" and not listed:
            # No list and no account of the owner's: nothing proves who owns the file.
            reader = dataclasses.replace(reader, by="")
        if kind != "gdrive" and reader.by in ("group", "link"):
            # A tracker project and a page have members, no group or link share.
            reader = dataclasses.replace(reader, by="")
        evidence = _evidence(src, stored, reader)
        allowed = access_list.allows(
            stored,
            subject=reader.subject,
            canonical_owner=evidence.canonical_owner,
            emails=reader.emails,
            groups=frozenset(group for group, _ in evidence.groups),
        )
        # The rule names exactly the readers the check admits: a policy that promised
        # more, or a limit left out, names one it refuses.
        assert _named(rule, reader, listed=listed) is allowed, reader.name
        plan = source_access.ReadPlan("acme")
        plan.reader = ReaderIdentity(reader.subject, reader.emails, frozenset())
        plan.listing_starts = {(_MIRROR, _SOURCE_ID): datetime.now(UTC)}
        assert plan.current_evidence(evidence) is allowed, reader.name
        # Without a current complete listing the check admits nobody, the owner included.
        plan.listing_starts = {}
        assert plan.current_evidence(evidence) is False, reader.name


_WORKER_ID = UUID("0b0b0b0b-1111-4222-8333-444444444444")
_CONNECTION = UUID("0c0c0c0c-1111-4222-8333-444444444444")
_DIGEST = "ab" * 32
_PAGE = ResourceIdentity(type="resource", id="urn:page:1")
_MODES = ("live", "snapshot", "selected_refresh")
_POLICIES = ("owner_only", "current_team_access")
# The worker switches alone, with sign-in on: team reads, then copies.
_WORKER_SWITCHES = list(itertools.product([True, False], repeat=2))


def _config(mode: str = "snapshot", policy: str = "owner_only", *, paused: bool = False) -> Any:
    return WorkerSourceConfig(
        version=1,
        worker_id=_WORKER_ID,
        profile_digest=_DIGEST,
        approval_generation=7,
        owner_connection_id=_CONNECTION,
        owner_connection_generation=3,
        selection_generation=2,
        mode=mode,
        reader_policy=policy,
        interval_seconds=900 if mode == "selected_refresh" else None,
        paused=paused,
    )


def _registration(
    mode: str = "snapshot", policy: str = "owner_only", *, paused: bool = False
) -> KnowledgeSource:
    """A source worker's registration as the registry stores it."""
    return encode_worker_source(
        org="acme",
        namespace="docs",
        name="wiki",
        source_id=UUID(_SOURCE_ID),
        owner="owner",
        config=_config(mode, policy, paused=paused),
        selection=(_PAGE,),
    )


def _worker_rule(
    src: KnowledgeSource,
    *,
    auth_on: bool = True,
    mirrors_on: bool = True,
    team_reads_on: bool = True,
    copies_on: bool = True,
) -> AccessRule:
    return access_rule(
        src,
        auth_on=auth_on,
        mirrors_on=mirrors_on,
        team_reads_on=team_reads_on,
        copies_on=copies_on,
    )


def _deployment(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_on: bool = True,
    mirrors_on: bool = True,
    team_reads_on: bool = True,
    copies_on: bool = True,
) -> None:
    """The switches as the handlers, the sync and the setup read them."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_on)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", mirrors_on)
    monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", team_reads_on)
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", copies_on)


@pytest.mark.parametrize("mode", _MODES)
def test_a_registered_worker_source_states_owner_only(mode: str) -> None:
    # Fails when a registration its owner reads keeps answering `not_stated`.
    rule = _worker_rule(_registration(mode))
    assert rule == AccessRule(domain.POLICY_OWNER_ONLY, stores_copy=mode != "live")


def test_a_team_worker_source_states_current_team_access() -> None:
    # Fails when a source shared with the team reads as its owner's alone.
    rule = _worker_rule(_registration("live", "current_team_access"))
    assert rule == AccessRule(domain.POLICY_CURRENT_TEAM_ACCESS, stores_copy=False)
    # A team source of another mode is one no setup registers: no reader is named.
    for mode in ("snapshot", "selected_refresh"):
        stored = _worker_rule(_registration(mode, "current_team_access"))
        assert stored == AccessRule(domain.POLICY_NOT_STATED)


@pytest.mark.parametrize("policy", _POLICIES)
def test_a_live_worker_source_stores_no_copy(policy: str) -> None:
    # Fails when a live read is said to leave a copy, with copies on or off.
    for copies_on in (True, False):
        rule = _worker_rule(_registration("live", policy), copies_on=copies_on)
        assert rule.stores_copy is False and rule.reason == ""


def test_no_mode_takes_later_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when any mode answers true or null beside a stated policy: a registration
    # names exact resources, so the answer needs no item the caller is not shown.
    stated = 0
    for mode, policy, paused in itertools.product(_MODES, _POLICIES, (False, True)):
        for auth_on, mirrors_on, team_reads_on, copies_on in _SWITCHES:
            _deployment(
                monkeypatch,
                auth_on=auth_on,
                mirrors_on=mirrors_on,
                team_reads_on=team_reads_on,
                copies_on=copies_on,
            )
            answered = source_ops._access_rule(
                _registration(mode, policy, paused=paused), items_shown=False
            )
            if answered.reader_policy == domain.POLICY_NOT_STATED:
                assert answered.later_matches is None
            else:
                stated += 1
                assert answered.later_matches is False, (mode, policy, paused)
            assert answered.limits == []
    assert stated


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("policy", _POLICIES)
def test_sign_in_off_answers_unavailable(mode: str, policy: str) -> None:
    # Fails when a deployment that checks no reader names one, or claims a copy state.
    for paused, (team_reads_on, copies_on) in itertools.product((False, True), _WORKER_SWITCHES):
        rule = _worker_rule(
            _registration(mode, policy, paused=paused),
            auth_on=False,
            team_reads_on=team_reads_on,
            copies_on=copies_on,
        )
        assert rule == AccessRule(domain.POLICY_UNAVAILABLE, domain.REASON_AUTH_OFF)


@pytest.mark.parametrize("policy", _POLICIES)
def test_mirrored_sources_off_answers_unavailable_for_a_live_registration(policy: str) -> None:
    # Fails when a live registration names a reader while every live read is refused.
    for team_reads_on, copies_on in _WORKER_SWITCHES:
        rule = _worker_rule(
            _registration("live", policy),
            mirrors_on=False,
            team_reads_on=team_reads_on,
            copies_on=copies_on,
        )
        assert rule == AccessRule(
            domain.POLICY_UNAVAILABLE, domain.REASON_MIRRORED_SOURCES_OFF, stores_copy=False
        )


@pytest.mark.parametrize("mode", ["snapshot", "selected_refresh"])
def test_copies_turned_off_answer_unavailable_for_a_snapshot(mode: str) -> None:
    # Fails when the rule names the owner while no read serves a copy, or claims a copy
    # state: one written while the switch was on stays stored.
    rule = _worker_rule(_registration(mode), copies_on=False)
    assert rule == AccessRule(domain.POLICY_UNAVAILABLE, domain.REASON_WORKER_COPIES_OFF)


def test_team_reads_turned_off_leave_a_team_source_to_its_owner() -> None:
    # Fails when a team source names its members while every team read is refused, or
    # says nobody reads it while its owner's read is served.
    rule = _worker_rule(_registration("live", "current_team_access"), team_reads_on=False)
    assert rule == AccessRule(domain.POLICY_OWNER_ONLY, stores_copy=False)
    # The switch stops no owner-only source.
    owner = _worker_rule(_registration("live"), team_reads_on=False)
    assert owner.reader_policy == domain.POLICY_OWNER_ONLY


def test_a_paused_snapshot_claims_no_copy_state() -> None:
    # Fails when a paused registration, which the sync no longer refreshes, claims a
    # copy state.
    for mode in ("snapshot", "selected_refresh"):
        assert _worker_rule(_registration(mode, paused=True)).stores_copy is None
        assert copy_kept(_config(mode, paused=True), copies_on=True) is False


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("policy", _POLICIES)
def test_a_paused_registration_answers_unavailable(mode: str, policy: str) -> None:
    # Fails when a paused registration names its owner as a reader: every read of it
    # is refused.
    for team_reads_on, copies_on in _WORKER_SWITCHES:
        rule = _worker_rule(
            _registration(mode, policy, paused=True),
            team_reads_on=team_reads_on,
            copies_on=copies_on,
        )
        assert rule == AccessRule(
            domain.POLICY_UNAVAILABLE,
            domain.REASON_WORKER_PAUSED,
            stores_copy=False if mode == "live" else None,
        )


def _setup(mode: str, policy: str) -> WorkerSourceSetup:
    """The setup that registers `mode` and `policy`, as the read path's gate takes it."""
    return WorkerSourceSetup(
        org="acme",
        namespace="docs",
        name="wiki",
        worker_id=_WORKER_ID,
        profile_digest=_DIGEST,
        connection_id=_CONNECTION,
        mode=mode,
        interval_seconds=900 if mode == "selected_refresh" else None,
        team_access=policy == "current_team_access",
        selection=[_PAGE],
    )


def test_the_rule_agrees_with_the_sync_and_the_read_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the rule and the sync derive "a copy is kept" differently, or when the
    # rule names a reader of a registration the deployment does not serve.
    for mode, policy, paused in itertools.product(_MODES, _POLICIES, (False, True)):
        for mirrors_on, (team_reads_on, copies_on) in itertools.product(
            (True, False), _WORKER_SWITCHES
        ):
            _deployment(
                monkeypatch, mirrors_on=mirrors_on, team_reads_on=team_reads_on, copies_on=copies_on
            )
            row = _registration(mode, policy, paused=paused)
            rule = _worker_rule(
                row, mirrors_on=mirrors_on, team_reads_on=team_reads_on, copies_on=copies_on
            )
            case = (mode, policy, paused, mirrors_on, team_reads_on, copies_on)
            if rule.stores_copy is not None:
                assert rule.stores_copy is worker_copied(row), case
            # Every live read needs mirrored sources; a stored copy's read does not.
            open_ = not paused and (mirrors_on or mode != "live")
            served = open_ and servable(_setup(mode, policy))
            # The owner of a live team source reads it with team reads off.
            owner_alone = open_ and mode == "live" and policy == "current_team_access"
            if policy == "owner_only":
                assert (rule.reader_policy == domain.POLICY_OWNER_ONLY) is served, case
            else:
                team = rule.reader_policy == domain.POLICY_CURRENT_TEAM_ACCESS
                assert team is served, case
                owner = rule.reader_policy == domain.POLICY_OWNER_ONLY
                assert owner is (owner_alone and not team_reads_on), case
            if rule.stores_copy:
                assert rule.reader_policy == domain.POLICY_OWNER_ONLY, case


def _setup_state(intent: SetupIntent, *, copies_on: bool) -> SetupState:
    """A team collection's writer with an approved account, as a setup step resolves it."""
    now = 1_800_000_000
    caller = SetupCaller("acme", "owner", "assistant")
    account = ApprovedWorkerAccount(
        "acme",
        ReaderConnection("owner", _WORKER_ID, _CONNECTION, 3, _DIGEST),
        approval_generation=7,
        active=True,
        modes=frozenset(_MODES),
        verified_resource_space="realm",
        exact_reader_checks=True,
    )
    grant = VerifiedSelectionGrant(
        "acme",
        account.connection,
        account.approval_generation,
        selection_sha256(intent.selection),
        now - 1,
        now + 10,
        "docs",
        UUID(int=5),
        UUID(_SOURCE_ID),
        2,
    )
    return SetupState(
        caller=caller,
        destination=SetupDestination(
            "acme", "docs", UUID(int=5), "team", 6, 7, caller, True, True, team_approved=True
        ),
        account=account,
        selection_grant=grant,
        source_id=UUID(_SOURCE_ID),
        selection_generation=2,
        policy_generation=10,
        now=now,
        # The setup takes both from the copies switch.
        store_qualified=copies_on,
        erasure_qualified=copies_on,
    )


def test_the_preview_and_the_function_answer_one_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when the setup preview promises a reader or a copy the registered source's
    # rule does not state.
    compared = set()
    for mode, policy in itertools.product(_MODES, _POLICIES):
        for team_reads_on, copies_on in _WORKER_SWITCHES:
            _deployment(monkeypatch, team_reads_on=team_reads_on, copies_on=copies_on)
            if not servable(_setup(mode, policy)):
                continue
            intent = SetupIntent(
                (_PAGE,),
                mode,
                interval_seconds=900 if mode == "selected_refresh" else None,
                share_with_team=policy == "current_team_access",
            )
            plan = plan_worker_setup(_setup_state(intent, copies_on=copies_on), intent)
            rule = worker_access_rule(
                plan.config,
                auth_on=True,
                mirrors_on=True,
                team_reads_on=team_reads_on,
                copies_on=copies_on,
            )
            assert (rule.reader_policy, rule.stores_copy) == (
                plan.preview.reader_policy,
                plan.preview.stores_copy,
            ), (mode, policy, team_reads_on, copies_on)
            assert rule.reason == "" and rule.limits == ()
            compared.add((mode, policy))
    # Every registration a setup can make was compared.
    assert compared == {(mode, "owner_only") for mode in _MODES} | {("live", "current_team_access")}


def test_a_registration_with_an_unknown_mode_answers_not_stated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a registration this build cannot read claims a rule: a reader, a copy
    # or "nobody".
    row = _registration()
    assert row.worker_history is not None
    payload = json.loads(json.loads(row.worker_history.config_json)[WORKER_REGISTRATION])
    later_mode = json.dumps({WORKER_REGISTRATION: json.dumps(payload | {"mode": "a-later-mode"})})
    for config_json in (later_mode, json.dumps({WORKER_REGISTRATION: "{not json"}), "not json"):
        broken = dataclasses.replace(
            row, worker_history=dataclasses.replace(row.worker_history, config_json=config_json)
        )
        assert domain.is_worker_source(broken)
        for auth_on, mirrors_on, team_reads_on, copies_on in _SWITCHES:
            assert access_rule(
                broken,
                auth_on=auth_on,
                mirrors_on=mirrors_on,
                team_reads_on=team_reads_on,
                copies_on=copies_on,
            ) == AccessRule(domain.POLICY_NOT_STATED)
        _deployment(monkeypatch)
        answered = source_ops._access_rule(broken, items_shown=False)
        assert answered.model_dump(exclude_defaults=True) == {"reader_policy": "not_stated"}


def test_the_dashboard_words_every_code_a_rule_carries() -> None:
    # A code the dashboard has no sentence for reads there as one it does not know, and
    # such a policy offers no Add: a code added to the rule needs its sentence with it.
    lib = (Path(__file__).resolve().parents[2] / "frontend/src/lib/knowledgeSources.ts").read_text()
    table = lib[
        lib.index("const POLICY_WORDS") : lib.index("\n}\n", lib.index("function accessRuleWords"))
    ]
    worded = set(re.findall(r'"([a-z_]+)"', table))
    codes = {
        value
        for name, value in vars(domain).items()
        if name.startswith(("POLICY_", "REASON_", "LIMIT_"))
    }
    # The prefixes still collect one code of each kind.
    assert {
        domain.POLICY_OWNER_ONLY,
        domain.REASON_AUTH_OFF,
        domain.LIMIT_LINK_SHARES_NOT_READ,
    } <= codes
    assert codes - worded == set()
