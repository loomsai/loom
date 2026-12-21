"""Who discovers a mirrored copy: each list's class, stored by its writer or derived from
its entries, hides an org-wide or link-shared copy from search and listing for a reader
no entry names, and a namespace administrator's `discover_org_wide` turns that off for a
source. The switch is stored in the row's options by every mode, written only once every
live process reads it, and set alone."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import (
    DISCOVERABILITY_MIGRATION,
    UNREAD,
    AccessList,
    allows,
    discoverable,
    effective_discoverability,
    named_only,
)
from server.knowledge.domain.assigned_source import AssignedSourceRefused, with_discovery
from server.knowledge.domain.sources import KnowledgeSource, discovers_org_wide
from server.knowledge.store import sources as store
from tests.unit import test_assigned_source as assigned
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

KEY = (ORG, NS, "design-decks")
ON = '{"discover_org_wide":true}'
_ASSIGNED = {"name": "notes", "source_id": "s1", "created": False, "changed": True}


# ---- each list's class ----


@pytest.mark.parametrize(
    ("access", "classified", "kind"),
    [
        (UNREAD, False, ""),
        (AccessList(), True, ""),
        (AccessList(owner="u1"), False, "owner"),
        (AccessList(owner="u1", emails=("ann@example.com",)), False, "named"),
        (AccessList(emails=("ann@example.com",), groups=("eng@example.com",)), False, "group"),
        (AccessList(groups=("eng@example.com",), domains=("example.com",)), True, "org"),
        (AccessList(domains=("example.com",), anyone=True), False, "public"),
        (AccessList(domains=("example.com",), anyone=True), True, "link"),
        (AccessList(anyone=True, discoverability="public"), True, "public"),
        (AccessList(emails=("ann@example.com",), discoverability="org"), False, "org"),
    ],
)
def test_a_lists_class_is_its_writers_else_the_widest_its_entries_give(
    access: AccessList, classified: bool, kind: str
) -> None:
    """Fails when a stored class is overridden by the entries, when `anyone` reads as
    findable on a source whose writer classes its lists, or an entry ranks wider than one
    that admits more readers."""
    assert effective_discoverability(access, classified=classified) == kind


_READERS = [
    {"subject": "u1", "canonical_owner": "u1"},
    {"subject": "u2", "emails": frozenset({"ann@example.com"})},
    {"subject": "u3", "domains": frozenset({"example.com"})},
    {"subject": "u4", "groups": frozenset({"eng@example.com"})},
    {"subject": "u5", "emails": frozenset({"bob@example.com"})},
    {"subject": ""},
]


def test_a_named_reader_is_admitted_by_the_named_entries_alone() -> None:
    """Over every list of the entries below: the named entries are the list's owner,
    emails and groups, and admit only a reader the full list admits. Fails when
    `named_only` keeps a domain or `anyone` entry, drops a named one, or admits a reader
    the list does not."""
    parts = {
        "owner": ("", "u1"),
        "emails": ((), ("ann@example.com",)),
        "groups": ((), ("eng@example.com",)),
        "domains": ((), ("example.com",)),
        "anyone": (False, True),
    }
    for values in itertools.product(*parts.values()):
        access = AccessList(**dict(zip(parts, values, strict=True)))
        named = named_only(access)
        assert (named.domains, named.anyone) == ((), False)
        assert (named.owner, named.emails, named.groups) == (
            access.owner,
            access.emails,
            access.groups,
        )
        for reader in _READERS:
            assert not allows(named, **reader) or allows(access, **reader)


@pytest.mark.parametrize(
    ("access", "opted_in", "classified", "shown"),
    [
        # Org-wide: shown to the domain's readers only where the source opts in.
        (AccessList(domains=("example.com",)), False, False, False),
        (AccessList(domains=("example.com",)), True, False, True),
        # An unclassed `anyone` share: public from a server read, link from a worker.
        (AccessList(anyone=True), False, False, True),
        (AccessList(anyone=True), False, True, False),
        (AccessList(anyone=True, discoverability="public"), False, True, True),
        # A named entry shows the copy to the reader it names, whatever the class.
        (AccessList(emails=("ann@example.com",), domains=("example.com",)), False, False, None),
    ],
)
def test_search_shows_a_copy_by_its_class_its_source_and_the_named_entries(
    access: AccessList, opted_in: bool, classified: bool, shown: bool | None
) -> None:
    """`discoverable` for a reader the list admits through its domain (`u3`) and one it
    names by email (`u2`); `shown` None: shown to the named reader alone. Fails when a
    class outside UNDISCOVERABLE_CLASSES or an opted-in source hides a copy, or a named
    entry does not show it."""
    by_domain, by_email = _READERS[2], _READERS[1]

    def shows(reader: dict[str, Any]) -> bool:
        return discoverable(
            access,
            opted_in=opted_in,
            classified=classified,
            admits=lambda named: allows(named, **reader),
        )

    assert shows(by_domain) is bool(shown)
    if shown is None:
        assert shows(by_email)


# ---- the switch in the row ----


def _row(src: KnowledgeSource, columns: dict[str, str]) -> dict[str, Any]:
    return {
        "org": src.org,
        "namespace": src.namespace,
        "name": src.name,
        "source_id": src.source_id,
        "credential_mode": src.credential_mode,
        "active": 1,
        **columns,
    }


def test_a_native_row_holds_the_key_only_when_on_and_reads_it_back() -> None:
    src = KnowledgeSource(org=ORG, namespace=NS, name="design-decks", kind="gdrive", source_id="s1")
    off = store._raw_columns(src)
    assert json.loads(off["options_json"]) == {}
    on = dataclasses.replace(src, discover_org_wide=True, repo="acme/docs")
    columns = store._raw_columns(on)
    assert json.loads(columns["options_json"]) == {"discover_org_wide": True, "repo": "acme/docs"}
    read = store._source(_row(on, columns))
    assert read.discover_org_wide and read.repo == "acme/docs"
    assert not store._source(_row(src, off)).discover_org_wide


def test_a_crawl_rows_selectors_read_the_same_beside_the_key() -> None:
    """Fails when the key changes the selectors a crawl reads (its approval's scope), or
    a value other than true is read as on or leaves the selectors readable."""
    selectors = {
        "directory_subject": "admin@example.com",
        "subjects": [{"type": "person", "email": "ann@example.com"}],
    }
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="drive",
        kind="gdrive",
        source_id="s2",
        credential_mode="crawl",
        crawl_options=selectors,
        discover_org_wide=True,
    )
    columns = store._raw_columns(src)
    assert json.loads(columns["options_json"]) == {**selectors, "discover_org_wide": True}
    read = store._source(_row(src, columns))
    assert read.discover_org_wide and read.crawl_options == selectors
    odd = {**columns, "options_json": json.dumps({**selectors, "discover_org_wide": "yes"})}
    read = store._source(_row(src, odd))
    assert not read.discover_org_wide and read.crawl_options == {}


def test_an_assigned_row_keeps_it_in_its_stored_options() -> None:
    row = with_discovery(assigned._row(), True)
    assert row.worker_history is not None and row.worker_history.options_json == ON
    assert store._history_columns(row, row.worker_history)["options_json"] == ON
    read = store._source(_row(row, store._history_columns(row, row.worker_history)))
    assert read.discover_org_wide and read.worker_history == row.worker_history
    off = with_discovery(row, False)
    assert off.worker_history is not None and off.worker_history.options_json == "{}"
    assert not off.discover_org_wide
    with pytest.raises(AssignedSourceRefused):
        with_discovery(dataclasses.replace(row, worker_history=None), True)


@pytest.mark.parametrize(
    ("stored", "on"),
    [(ON, True), ("{}", False), ('{"discover_org_wide":1}', False), ("[true]", False), ("", False)],
)
def test_only_true_turns_it_on(stored: str, on: bool) -> None:
    assert discovers_org_wide(stored) is on


# ---- knowledge.source.update ----


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Whether every live process reads the switch; each read is recorded."""
    state: dict[str, Any] = {"ready": True, "asked": []}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return bool(state["ready"]) or migration != DISCOVERABILITY_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _refused(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value


def _not_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(app.authz, "row_in_scope", no)


def _added(fake: _Store, **kw: Any) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add(**kw)))
    return fake.rows[KEY]


def _rollout(e: LoomServerError) -> None:
    assert (e.status_code, e.to_detail()["code"]) == (503, "OVERLOADED")
    assert e.extra["reason"] == "rollout_incomplete" and e.extra["retry_after_s"] == 30


def test_update_sets_and_clears_it_and_the_same_value_writes_nothing(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    _added(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(discover_org_wide=True)))
    assert out.name == "design-decks" and fake.rows[KEY].discover_org_wide
    assert fleet["asked"] == [DISCOVERABILITY_MIGRATION]
    written = fake.rows[KEY]
    asyncio.run(app.handle_knowledge_source_update(_update(discover_org_wide=True)))
    assert fake.rows[KEY] is written
    asyncio.run(app.handle_knowledge_source_update(_update(discover_org_wide=False)))
    assert not fake.rows[KEY].discover_org_wide
    # Every other field of the source stays as it was.
    assert dataclasses.replace(fake.rows[KEY], discover_org_wide=True) == written


def test_list_and_inspect_answer_it(fake: _Store, fleet: dict[str, Any]) -> None:
    """Fails when an operator cannot find the sources that hold the switch, which a
    downgrade turns off first."""
    _added(fake)
    for on in (True, False):
        asyncio.run(app.handle_knowledge_source_update(_update(discover_org_wide=on)))
        listed = asyncio.run(
            app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
        )
        seen = asyncio.run(
            app.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
            )
        )
        assert listed.sources[0].discover_org_wide is on and seen.discover_org_wide is on


def test_turning_it_on_waits_for_every_process_and_turning_it_off_does_not(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    """Fails when a build that drops the key could rewrite a row that holds it, or when
    hiding the copies again waits on the rollout."""
    _added(fake)
    fleet["ready"] = False
    _rollout(_refused(app.handle_knowledge_source_update(_update(discover_org_wide=True))))
    assert not fake.rows[KEY].discover_org_wide
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], discover_org_wide=True)
    asyncio.run(app.handle_knowledge_source_update(_update(discover_org_wide=False)))
    assert not fake.rows[KEY].discover_org_wide


def test_beside_another_change_it_is_refused(fake: _Store, fleet: dict[str, Any]) -> None:
    _added(fake)
    e = _refused(
        app.handle_knowledge_source_update(_update(discover_org_wide=True, include=["pdf"]))
    )
    assert e.to_detail()["code"] == "BAD_CONFIG" and e.extra["reason"] == "discovery_alone"
    assert "send it without include" in str(e)
    assert not fake.rows[KEY].discover_org_wide


def test_a_writer_who_is_no_admin_is_refused(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(fake)
    _not_admin(monkeypatch)
    for on in (True, False):
        e = _refused(app.handle_knowledge_source_update(_update(discover_org_wide=on)))
        assert (e.status_code, e.to_detail()["code"]) == (403, "AUTH_INSUFFICIENT")
        assert str(e.to_detail()["message"]).startswith(
            "discover_org_wide is set by a namespace administrator"
        )
    assert not fake.rows[KEY].discover_org_wide and fleet["asked"] == []


def test_a_crawl_source_takes_it_from_its_operator_alone(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace administrator without the crawl operator's permit, which
    every change of a crawl source needs, turns a crawl source's switch on or off."""
    from server.knowledge.app import crawl_sources

    src = _added(fake)
    fake.rows[KEY] = dataclasses.replace(
        src, credential_mode="crawl", access=domain.MIRRORED_ACCESS
    )
    asked: list[str] = []

    async def refuse(source: KnowledgeSource, **_: Any) -> None:
        asked.append(source.name)
        raise crawl_sources.unavailable()

    monkeypatch.setattr(crawl_sources, "require_operator", refuse)
    for on in (True, False):
        e = _refused(app.handle_knowledge_source_update(_update(discover_org_wide=on)))
        assert e.to_detail()["code"] == "CREDENTIAL_REFUSED"
    assert asked == ["design-decks", "design-decks"] and fleet["asked"] == []
    assert not fake.rows[KEY].discover_org_wide

    async def permit(source: KnowledgeSource, **_: Any) -> None:
        asked.append(source.name)

    monkeypatch.setattr(crawl_sources, "require_operator", permit)
    asyncio.run(app.handle_knowledge_source_update(_update(discover_org_wide=True)))
    assert fake.rows[KEY].discover_org_wide and len(asked) == 3


def test_a_worker_registration_not_assigned_takes_none(fake: _Store, fleet: dict[str, Any]) -> None:
    src = _added(fake)
    fake.rows[KEY] = dataclasses.replace(
        src, credential_mode="worker", access=domain.MIRRORED_ACCESS
    )
    e = _refused(app.handle_knowledge_source_update(_update(discover_org_wide=True)))
    assert e.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert fleet["asked"] == []


def test_the_audit_rows_name_it_when_sent(fake: _Store, fleet: dict[str, Any]) -> None:
    _added(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(discover_org_wide=True)))
    answer = out.model_dump()
    sent = app.source_update_audit_subject(_update(discover_org_wide=True), answer)
    assert sent["discover_org_wide"] is True
    assert "discover_org_wide" not in app.source_update_audit_subject(_update(), answer)


# ---- knowledge.source.add ----


def test_add_stores_it_for_an_admin_once_every_process_reads_it(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _added(fake, discover_org_wide=True).discover_org_wide
    asyncio.run(app.handle_knowledge_source_add(_add(name="plain")))
    assert not fake.rows[(ORG, NS, "plain")].discover_org_wide
    fleet["ready"] = False
    _rollout(_refused(app.handle_knowledge_source_add(_add(name="later", discover_org_wide=True))))
    # A dry run writes nothing, so it does not wait.
    asyncio.run(
        app.handle_knowledge_source_add(_add(name="later", discover_org_wide=True, dry_run=True))
    )
    assert (ORG, NS, "later") not in fake.rows
    fleet["ready"] = True
    _not_admin(monkeypatch)
    e = _refused(app.handle_knowledge_source_add(_add(name="later", discover_org_wide=True)))
    assert (e.status_code, e.to_detail()["code"]) == (403, "AUTH_INSUFFICIENT")
    assert (ORG, NS, "later") not in fake.rows


# ---- a source assigned to a worker ----


def _assigned_update(
    registry: _Registry,
    monkeypatch: pytest.MonkeyPatch,
    *,
    subject: str = assigned.HOST,
    **kw: Any,
) -> Any:
    async def held(org: str, namespace: str, role: Any = None, **_: Any) -> bool:
        from server.auth.context import current_auth

        auth = current_auth()
        return auth is not None and role in auth.roles

    monkeypatch.setattr(app.authz, "row_in_scope", held)

    async def call() -> Any:
        caller = principal("admin", subject=subject, namespaces=(assigned.HOME,))
        with acting_as(caller):
            return await app.handle_knowledge_source_update(
                KnowledgeSourceUpdateInput(
                    org=assigned.ORG, namespace=assigned.HOME, name="notes", **kw
                )
            )

    return asyncio.run(call())


def test_update_keeps_it_in_an_assigned_sources_stored_options(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.rows["notes"] = before = assigned._row()
    _assigned_update(registry, monkeypatch, discover_org_wide=True)
    row = registry.rows["notes"]
    assert row.discover_org_wide and row.worker_history is not None
    assert row.worker_history.options_json == ON
    assert (
        dataclasses.replace(row, discover_org_wide=False, worker_history=before.worker_history)
        == before
    )
    assert DISCOVERABILITY_MIGRATION in registry.fleet_asked
    _assigned_update(registry, monkeypatch, discover_org_wide=True)
    assert registry.written == [row]
    registry.fleet_behind.add(DISCOVERABILITY_MIGRATION)
    _assigned_update(registry, monkeypatch, discover_org_wide=False)
    assert registry.rows["notes"] == with_discovery(row, False)


def test_only_the_registrant_sets_it_on_an_assignment_this_build_reads(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when another namespace administrator rewrites an assignment's row, or when a
    held row this build does not read as an assignment is rewritten or answered as an
    internal error."""
    registry.rows["notes"] = before = assigned._row()
    with pytest.raises(LoomServerError) as refused:
        _assigned_update(registry, monkeypatch, subject="sa:other-admin", discover_org_wide=True)
    assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    assert before.worker_history is not None
    unread = dataclasses.replace(before.worker_history, config_json="{}")
    registry.rows["notes"] = dataclasses.replace(before, worker_history=unread)
    with pytest.raises(LoomServerError) as refused:
        _assigned_update(registry, monkeypatch, discover_org_wide=True)
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert registry.written == []


def test_worker_assign_sets_it_and_a_call_that_leaves_it_out_keeps_it(
    registry: _Registry,
) -> None:
    """Fails when an assignment that leaves the switch out turns it off, when one that
    turns it on is written before every process reads it, or one that keeps it waits."""
    registry.fleet_behind.add(DISCOVERABILITY_MIGRATION)
    assert assigned._refusal(discover_org_wide=True) == (503, "OVERLOADED")
    assert registry.written == []
    registry.fleet_behind.clear()
    assigned._assign(discover_org_wide=True)
    assert registry.rows["notes"].discover_org_wide
    registry.fleet_behind.add(DISCOVERABILITY_MIGRATION)
    assigned._assign(items=[{"id": "page-1"}])
    row = registry.rows["notes"]
    assert row.discover_org_wide and len(registry.written) == 2
    assert row.worker_history is not None and row.worker_history.options_json == ON
    assigned._assign(discover_org_wide=False)
    assert not registry.rows["notes"].discover_org_wide
    subject = assigned.assigned.worker_assign_audit_subject(
        assigned._body(discover_org_wide=False), _ASSIGNED
    )
    assert subject["discover_org_wide"] is False
    assert "discover_org_wide" not in assigned.assigned.worker_assign_audit_subject(
        assigned._body(), _ASSIGNED
    )
