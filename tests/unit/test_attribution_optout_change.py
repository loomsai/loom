"""A change to a namespace's or a collection's attribution opt-out list is previewed, then
confirmed: its dry run counts the stored meeting maps it rewrites and writes nothing, a
call sent with the dry run's `preview_sha256` stores the list, files a counts-only audit
row and starts the rewrite, and a namespace that changed since, a fleet still on the older
build, an unreadable list or a change past its bounds is refused with nothing written. The
owner completing a namespace's registration, who is not its admin and so does not read the
list, is refused a change to it. The lists are refused on MCP, which names the commands a
person runs."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    BadConfigError,
    OverloadedError,
    PreconditionFailedError,
)
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import attribution_settings, namespace_lifecycle
from server.identity.app import collection_settings as h
from server.identity.app import namespace as register
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.identity.domain import settings_preview
from server.knowledge.app import attribution_optout
from server.knowledge.domain.attribution_optout import (
    COLUMN,
    MAX_ENTRIES,
    OptOutEntry,
    attribution_hash,
    decode,
    encode,
    entry_of,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_call

AT = datetime(2026, 11, 3, tzinfo=UTC)
ANA = "Ana Ruiz <ana@example.com>"
ADMIN = "admin@example.com"
OWNER = "owner@example.com"


@dataclass
class Maps:
    """The stored meeting maps a change reads, and what it starts."""

    by_email: list[str] = field(default_factory=lambda: ["doc-1", "doc-2"])
    by_name: list[str] = field(default_factory=lambda: ["doc-3"])
    heads: dict[str, int] = field(default_factory=lambda: {"doc-1": 3, "doc-2": 1, "doc-3": 2})
    held: set[str] = field(default_factory=lambda: {"doc-2"})
    mirrors: list[str] = field(default_factory=lambda: ["acl-" + "0" * 24])
    fleet: bool = True
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    started: list[tuple[str, str]] = field(default_factory=list)


@pytest.fixture
def maps(monkeypatch: pytest.MonkeyPatch) -> Maps:
    m = Maps()

    async def matching(org: str, ns: str, **kw: Any) -> list[tuple[str, int]]:
        assert kw["kind"] == "meeting"
        found = m.by_name if kw["name_only"] else m.by_email
        return [(u, m.heads.get(u, 1)) for u in found][: kw["limit"]]

    async def heads(org: str, ns: str, uris: Any) -> dict[str, int]:
        return {u: m.heads[u] for u in uris if u in m.heads}

    async def held(org: str, ns: str, uris: Any) -> dict[str, tuple[str, ...]]:
        return {u: ("hold-1",) for u in uris if u in m.held}

    async def mirrors(org: str, namespaces: Any, *, live_only: bool) -> list[str]:
        assert live_only
        return list(m.mirrors)

    async def emit(event: str, **kw: Any) -> None:
        m.events.append((event, kw["subject"]))

    async def fleet_at(_ch: Any, migration: int) -> bool:
        if migration == attribution_optout.ATTRIBUTION_OPT_OUT_MIGRATION:
            return m.fleet
        return migration == namespace_lifecycle.LIFECYCLE_MIGRATION

    monkeypatch.setattr(attribution_optout.speaker_matches, "matching_by_hash", matching)
    monkeypatch.setattr(attribution_optout.speaker_documents, "version_heads", heads)
    monkeypatch.setattr(attribution_optout.legal_holds, "held_documents", held)
    monkeypatch.setattr(attribution_optout, "mirrors_of", mirrors)
    monkeypatch.setattr(attribution_settings.audit, "emit", emit)
    monkeypatch.setattr(
        attribution_optout, "schedule_rewrite", lambda org, ns: m.started.append((org, ns))
    )
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return m


class Store:
    def __init__(self) -> None:
        self.held = False
        self.writes: list[tuple[dict[str, Any], Any]] = []
        self.row: dict[str, Any] = {
            "org": "o",
            "namespace": "col-a",
            "kind": "collection",
            "active": True,
            "archived_on": None,
            "preferred_namespaces": [],
            "archived_down_rank_factor": None,
            COLUMN: "[]",
            "updated_at": datetime(2026, 1, 2),
        }

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        assert self.held and table == "loom.namespaces"
        [row] = rows
        self.writes.append((dict(row), kw.get("settings")))
        self.row = dict(row)

    def listed(self) -> tuple[OptOutEntry, ...]:
        return decode(self.row[COLUMN])


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, maps: Maps) -> Store:
    s = Store()

    @asynccontextmanager
    async def held(org: str, ns: str) -> Any:
        s.held = True
        try:
            yield
        finally:
            s.held = False

    async def fetch(org: str, ns: str, **kw: Any) -> dict[str, Any]:
        assert s.held and (org, ns) == ("o", "col-a")
        return dict(s.row)

    async def live(org: str, ns: str, **kw: Any) -> dict[str, Any]:
        return {"namespace": ns}

    monkeypatch.setattr(h, "account_change", held)
    monkeypatch.setattr(h.namespaces_repo, "fetch_row", fetch)
    monkeypatch.setattr(h.collections_repo, "fetch", live)
    monkeypatch.setattr(h, "get_client", lambda: s)
    monkeypatch.setattr("server.core.ch.get_client", lambda: s)
    monkeypatch.setattr(h, "writer_actor", lambda fallback="": f"human:{ADMIN}")
    monkeypatch.setattr(h, "naive_utc_now_seconds", lambda: datetime(2026, 1, 3))
    return s


def request(**fields: Any) -> CollectionSettingsSetInput:
    return CollectionSettingsSetInput(org="o", namespace="col-a", **fields)


async def _preview(**fields: Any) -> str:
    out = await h.handle_collection_settings_set(request(dry_run=True, **fields))
    assert out.attribution_preview is not None
    return out.attribution_preview.preview_sha256


async def test_a_dry_run_counts_the_maps_it_rewrites_and_writes_nothing(
    store: Store, maps: Maps
) -> None:
    out = await h.handle_collection_settings_set(
        request(attribution_opt_out_add=[ANA], dry_run=True)
    )

    preview = out.attribution_preview
    assert preview is not None and not out.changed
    assert (preview.meeting_maps, preview.held, preview.mirrored) == (2, 1, True)
    assert (preview.added, preview.removed) == (1, 0)
    ana = entry_of("o", ANA, actor="", at=AT)
    expected = attribution_hash("o", "col-a", [ana], [], [("doc-1", 3), ("doc-3", 2)])
    assert preview.preview_sha256 == settings_preview.sha256(attribution=expected)
    assert store.writes == [] and maps.events == [] and maps.started == []


async def test_a_change_sent_without_the_hash_answers_its_dry_run(store: Store, maps: Maps) -> None:
    value = await _preview(attribution_opt_out_add=[ANA])
    out = await h.handle_collection_settings_set(request(attribution_opt_out_add=[ANA]))

    assert out.attribution_preview is not None
    assert out.attribution_preview.preview_sha256 == value and not out.changed
    assert store.writes == [] and maps.events == []


async def test_the_dry_runs_hash_stores_the_list_and_starts_the_rewrite(
    store: Store, maps: Maps
) -> None:
    value = await _preview(attribution_opt_out_add=[ANA])
    out = await h.handle_collection_settings_set(
        request(attribution_opt_out_add=[ANA], preview_sha256=value)
    )

    assert out.changed and out.attribution_preview is not None
    assert out.attribution_preview.meeting_maps == 2
    assert out.attribution_preview.preview_sha256 == ""
    [(row, settings)] = store.writes
    assert settings == {"async_insert": 0, "wait_for_async_insert": 1}
    [entry] = store.listed()
    assert entry.sha256 == entry_of("o", ANA, actor="", at=AT).sha256
    assert (entry.hint, entry.added_by) == ("a•••@example.com", f"human:{ADMIN}")
    assert "ana@example.com" not in row[COLUMN] and "Ana Ruiz" not in row[COLUMN]
    assert maps.events == [
        (
            attribution_settings.CHANGED_EVENT,
            {"added": 1, "removed": 0, "meeting_maps": 2, "held": 1},
        )
    ]
    assert maps.started == [("o", "col-a")]


async def test_a_removal_is_previewed_and_confirmed_too(store: Store, maps: Maps) -> None:
    store.row[COLUMN] = encode([entry_of("o", ANA, actor=ADMIN, at=AT)])
    value = await _preview(attribution_opt_out_remove=["ANA@example.com"])
    assert store.writes == []

    out = await h.handle_collection_settings_set(
        request(attribution_opt_out_remove=["ANA@example.com"], preview_sha256=value)
    )

    assert out.attribution_preview is not None
    assert (out.attribution_preview.removed, out.attribution_preview.meeting_maps) == (1, 0)
    assert store.listed() == ()


async def test_a_preview_counts_only_the_people_the_list_gains_or_loses(
    store: Store, maps: Maps
) -> None:
    """A removal names who comes off the list: an email not on it counts for nothing, so
    the dashboard can say no one matches before anything is confirmed. An addition of a
    person already listed counts for nothing too, and so does a call that removes and adds
    back the same listed person."""
    store.row[COLUMN] = encode([entry_of("o", ANA, actor=ADMIN, at=AT)])
    both = {
        "attribution_opt_out_add": ["ana@example.com"],
        "attribution_opt_out_remove": ["ana@example.com"],
    }

    for change, counts in (
        ({"attribution_opt_out_remove": ["ben@example.com"]}, (0, 0)),
        ({"attribution_opt_out_add": ["ana@example.com"]}, (0, 0)),
        ({"attribution_opt_out_add": ["ben@example.com"]}, (1, 0)),
        ({"attribution_opt_out_remove": ["ana@example.com", "ben@example.com"]}, (0, 1)),
        (both, (0, 0)),
    ):
        out = await h.handle_collection_settings_set(request(dry_run=True, **change))
        assert out.attribution_preview is not None
        assert (out.attribution_preview.added, out.attribution_preview.removed) == counts, change
    assert store.writes == []


async def test_a_namespace_that_changed_since_the_dry_run_is_refused(
    store: Store, maps: Maps
) -> None:
    value = await _preview(attribution_opt_out_add=[ANA])
    maps.heads["doc-1"] = 4  # a sync wrote the map again

    for sent in (value, "0" * 64):
        with pytest.raises(PreconditionFailedError) as refused:
            await h.handle_collection_settings_set(
                request(attribution_opt_out_add=[ANA], preview_sha256=sent)
            )
        assert refused.value.extra["reason"] == "preview_changed"
    assert store.writes == [] and maps.events == [] and maps.started == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_fleet_still_on_the_older_build_refuses_the_change(
    store: Store, maps: Maps, dry_run: bool
) -> None:
    maps.fleet = False
    with pytest.raises(OverloadedError) as refused:
        await h.handle_collection_settings_set(
            request(attribution_opt_out_add=[ANA], dry_run=dry_run)
        )
    assert refused.value.extra == {"reason": "rollout_incomplete", "retry_after_s": 30}
    assert store.writes == []


async def test_a_stored_list_that_does_not_read_refuses_the_change(store: Store) -> None:
    store.row[COLUMN] = "{not a list"
    with pytest.raises(BackendUnavailableError) as refused:
        await h.handle_collection_settings_set(request(attribution_opt_out_add=[ANA]))
    assert refused.value.extra["reason"] == "optout_unreadable"
    assert refused.value.extra["retry_after_s"] == 5
    assert store.writes == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"attribution_opt_out_add": ["Ana Ruiz"]}, "optout_person"),
        ({"attribution_opt_out_remove": ["not-an-address"]}, "optout_person"),
        ({"attribution_opt_out_add": ["Al <al@example.com>"]}, "optout_person"),
    ],
)
async def test_a_person_written_without_a_usable_address_or_name_is_refused(
    store: Store, change: dict[str, Any], reason: str
) -> None:
    with pytest.raises(BadConfigError) as refused:
        await h.handle_collection_settings_set(request(dry_run=True, **change))
    assert refused.value.extra["reason"] == reason


async def test_a_list_past_its_bound_is_refused(store: Store) -> None:
    store.row[COLUMN] = encode(
        [OptOutEntry(f"{i:064x}", (), "x•••@example.com", ADMIN, AT) for i in range(MAX_ENTRIES)]
    )
    with pytest.raises(BadConfigError) as refused:
        await h.handle_collection_settings_set(request(attribution_opt_out_add=[ANA]))
    assert refused.value.extra["reason"] == "optout_limit"


async def test_more_maps_than_one_preview_reads_is_refused(store: Store, maps: Maps) -> None:
    maps.by_email = [f"doc-{i}" for i in range(attribution_optout.PREVIEW_MAX + 1)]
    with pytest.raises(BadConfigError) as refused:
        await h.handle_collection_settings_set(request(attribution_opt_out_add=[ANA]))
    assert refused.value.extra["reason"] == "optout_too_large"


async def test_a_dry_run_that_changes_no_list_writes_nothing(store: Store) -> None:
    out = await h.handle_collection_settings_set(request(dry_run=True, archived_on=None))
    assert out.attribution_preview is None and not out.changed and store.writes == []


def test_the_list_reads_back_as_hints_and_dates_only() -> None:
    row = {COLUMN: encode([entry_of("o", ANA, actor=ADMIN, at=AT)])}
    [shown] = attribution_settings.read_back(row) or []
    assert shown.model_dump() == {"hint": "a•••@example.com", "added_at": AT}
    assert attribution_settings.read_back({COLUMN: "[{"}) is None
    assert attribution_settings.read_back(None) == []


def test_the_ops_audit_row_counts_the_people_and_names_none() -> None:
    subject = attribution_settings.audit_subject(
        request(attribution_opt_out_add=[ANA, "ben@example.com"], dry_run=True), None
    )
    assert subject["attribution_opt_out_add"] == 2
    assert "example.com" not in repr(subject)


@pytest.mark.parametrize(
    ("op_name", "fields"),
    [
        ("namespace.register", {"namespace": "team", "owner_email": ADMIN}),
        ("collection.settings_set", {"namespace": "col-a"}),
    ],
)
def test_an_opt_out_list_is_refused_over_mcp_and_names_the_commands(
    op_name: str, fields: dict[str, Any]
) -> None:
    op = OPERATIONS_BY_NAME[op_name]
    plain = op.input_model(org="acme", dry_run=True, **fields)
    assert mcp_call._person_field_refusal(1, op, plain, {}, "req-1") is None
    given = op.input_model(org="acme", attribution_opt_out_remove=["ana@example.com"], **fields)

    refused = mcp_call._person_field_refusal(1, op, given, {}, "req-1")

    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert shown["code"] == "OP_NOT_ON_MCP"
    assert shown["fields"] == ["attribution_opt_out_remove"]
    assert "loom namespace set <ns> --org <org>" in shown["instead"]
    assert "loom call collection.settings_set" in shown["instead"]
    assert "dry_run:=true" in shown["instead"] and "preview_sha256" in shown["instead"]


class _CH:
    """A namespace's registry row under ClickHouse alone."""

    def __init__(self, stored: dict[str, Any]) -> None:
        self.stored = stored
        self.inserts: list[tuple[str, dict[str, Any], Any]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        return dict(self.stored) if "FROM loom.namespaces" in sql else None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserts.extend((table, dict(r), settings) for r in rows)


def _registered(monkeypatch: pytest.MonkeyPatch, *, admin: bool) -> _CH:
    """A namespace a first write registered with the caller as its owner, who completes its
    registration while nobody else holds a grant there, and who administers it only when
    `admin`."""
    ch = _CH(
        {
            "owner_email": OWNER,
            "tags": [AUTO_REGISTER_TAG],
            "description": "plans",
            "visibility": "public",
            "active": True,
            "conversation_logging_enabled": False,
            COLUMN: "[]",
            "created_at": datetime(2026, 1, 1),
            "updated_at": datetime(2026, 1, 2),
        }
    )

    async def is_admin(*_a: Any, **_k: Any) -> bool:
        return admin

    monkeypatch.setattr(register, "get_client", lambda: ch)
    monkeypatch.setattr(register, "resolve_subject", lambda *_a, **_k: OWNER)
    monkeypatch.setattr(register, "_is_admin", is_admin)
    return ch


def _register(**fields: Any) -> NamespaceRegisterInput:
    return NamespaceRegisterInput(
        org="o", namespace="team", owner_email=OWNER, tags=[AUTO_REGISTER_TAG], **fields
    )


async def test_namespace_register_previews_then_stores_the_change(
    monkeypatch: pytest.MonkeyPatch, maps: Maps
) -> None:
    """An admin's change: the register path answers its dry run before anything else is
    judged or written, and writes the confirmed list on the row with every stored setting."""
    ch = _registered(monkeypatch, admin=True)

    dry = await register.handle_namespace_register(
        _register(attribution_opt_out_add=[ANA], dry_run=True)
    )
    assert dry.attribution_preview is not None and not dry.registered
    assert (dry.attribution_preview.meeting_maps, dry.visibility) == (2, "public")
    assert ch.inserts == [] and maps.events == []

    done = await register.handle_namespace_register(
        _register(
            attribution_opt_out_add=[ANA], preview_sha256=dry.attribution_preview.preview_sha256
        )
    )

    assert done.attribution_preview is not None
    assert done.attribution_preview.preview_sha256 == ""
    [row] = [r for table, r, _ in ch.inserts if table == "loom.namespaces"]
    [entry] = decode(row[COLUMN])
    assert entry.hint == "a•••@example.com" and row["description"] == "plans"
    assert [e for e, _ in maps.events] == [attribution_settings.CHANGED_EVENT]
    assert maps.started == [("o", "team")]


@pytest.mark.parametrize(
    "change",
    [
        {"attribution_opt_out_add": [ANA], "dry_run": True},
        {"attribution_opt_out_remove": ["ana@example.com"], "preview_sha256": "0" * 64},
    ],
)
async def test_the_owner_completing_the_registration_may_not_change_the_list(
    monkeypatch: pytest.MonkeyPatch, maps: Maps, change: dict[str, Any]
) -> None:
    """`namespace.get` answers that owner the list as null, so a dry run or a confirm from
    them is refused as from any caller who is not an admin, before the change is planned."""
    ch = _registered(monkeypatch, admin=False)

    async def plan(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the change was planned before the caller was refused")

    monkeypatch.setattr(attribution_settings, "plan", plan)

    with pytest.raises(AuthInsufficientError) as refused:
        await register.handle_namespace_register(_register(**change))

    assert refused.value.status_code == 403
    assert f"'{OWNER}' is not an admin of 'o/team'" in str(refused.value)
    assert ch.inserts == [] and maps.events == [] and maps.started == []


async def test_the_owner_completing_the_registration_still_sets_the_rest(
    monkeypatch: pytest.MonkeyPatch, maps: Maps
) -> None:
    ch = _registered(monkeypatch, admin=False)

    out = await register.handle_namespace_register(_register(description="plans for the year"))

    assert out.registered and out.attribution_preview is None
    [row] = [r for table, r, _ in ch.inserts if table == "loom.namespaces"]
    assert row["description"] == "plans for the year" and row[COLUMN] == "[]"
