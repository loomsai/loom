"""The org directory's cell side and its rules (docs/architecture/cells.md, "The org
directory"): the name rule, the boot refusals, the org ops' declarations and refusals, the
router's refusals as the cell answers them, the sync worker's reload and carry, and the
backfill worker's switch and closing wait. The router's statements run against a real
Postgres in tests/integration/test_org_directory_pg.py."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.core import cell, instances, org_names, org_registry
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    CellFullError,
    DirectoryReconcilingError,
    NotFoundError,
    OrgExistsError,
    OrgNotFoundError,
    OrgRegistryUnavailableError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.api import ops_org
from server.identity.api.models_org import OrgCreateInput, OrgDeleteInput
from server.identity.app import orgs as handlers
from server.identity.store import org_replica
from server.identity.workers import org_backfill, org_directory_sync
from server.operations.base import Role
from server.router import directory
from server.settings import settings
from server.workers.registry import _WORKERS
from tests.unit.principals import acting_as, principal

RESERVED = org_names.reserved()


@pytest.mark.parametrize(
    "name", ["Acme", "a.b", "a_b", "xn--x", "a" * 64, "-a", "a-", "", "admin", "mcp"]
)
def test_a_new_org_name_outside_the_rule_is_refused(name: str) -> None:
    assert org_names.refusal(name, RESERVED)


def test_a_reserved_name_is_refused_unless_a_platform_admin_creates_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "org_reserved_names", " billing , ,eu-1")
    taken = org_names.reserved(["cell-a"])
    for name in ("admin", "billing", "cell-a"):
        assert "reserved" in org_names.refusal(name, taken)
        assert org_names.refusal(name, taken, reserved_ok=True) == ""
    assert org_names.refusal("acme-2", taken) == ""
    # An org placed before the rule keeps its name, recorded as legacy.
    assert org_names.legacy("Acme", taken) and org_names.legacy("admin", taken)
    assert not org_names.legacy("acme", taken)


def test_the_reserved_names_hold_the_shared_hosts_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "org_reserved_names", "")
    monkeypatch.setattr(settings, "router_shared_host", "loom.example")
    assert {"eu-1", "loom", "www"} <= directory.reserved_for(["eu-1.loom.example"])
    monkeypatch.setattr(settings, "router_shared_host", "")
    taken = directory.reserved_for(["eu-1.loom.example"])
    assert "eu-1" in taken and "loom" not in taken and "" not in taken


@pytest.mark.parametrize(
    ("pattern", "refused"),
    [("acme-*", False), ("*", False), ("Acme_*", True), ("a.b*", True), ("xn--*", True)],
)
def test_an_end_user_pattern_must_be_able_to_match_a_name_the_rule_accepts(
    pattern: str, refused: bool
) -> None:
    assert bool(org_names.pattern_refusal(pattern)) is refused


def _cell_settings(monkeypatch: pytest.MonkeyPatch, *patterns: str) -> None:
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    issuers = {"https://idp.example": SimpleNamespace(orgs=list(patterns))}
    monkeypatch.setattr(type(settings), "end_user_issuers", lambda self: issuers)


def test_boot_refuses_a_required_registry_with_no_router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "org_registry_required", True)
    monkeypatch.setattr(settings, "cell", "")
    assert "LOOM_CELL" in cell.settings_problem()
    _cell_settings(monkeypatch, "Acme_*")
    assert "Acme_*" in cell.settings_problem()
    _cell_settings(monkeypatch, "acme-*", "Exact_Org")
    assert cell.settings_problem() == ""
    # Off, the patterns are not judged.
    monkeypatch.setattr(settings, "org_registry_required", False)
    _cell_settings(monkeypatch, "Acme_*")
    assert cell.settings_problem() == ""


def test_the_org_ops_are_a_platform_admins_and_name_their_target() -> None:
    declared = {op.name: op for op in ops_org.OPERATIONS}
    assert set(declared) == {"org.create", "org.delete", "org.get", "org.list", "org.update"}
    for op in declared.values():
        assert op.required_role == Role.PLATFORM_ADMIN
        assert "org" not in op.input_model.model_fields
    assert not declared["org.create"].replays  # the directory's request hash replays it
    assert "name" in OrgCreateInput.model_fields


def test_the_workers_are_registry_rows() -> None:
    rows = {w.name: w for w in _WORKERS}
    assert rows["org_directory_sync"].module == "server.identity.workers.org_directory_sync"
    assert rows["org_backfill"].module == "server.identity.workers.org_backfill"
    assert rows["org_directory_sync"].runs_under == rows["org_backfill"].runs_under == "cell"


async def test_the_org_ops_refuse_a_postgres_deployment_with_no_router_or_a_non_platform_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    with acting_as(principal("admin")), pytest.raises(AuthInsufficientError):
        await handlers.handle_create(OrgCreateInput(name="acme"))
    # A Postgres deployment with no router has no directory; with no router under the
    # ClickHouse authority the ops serve from its own (test_org_owner_claims_ch.py).
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    with acting_as(principal(Role.PLATFORM_ADMIN)):
        with pytest.raises(OrgRegistryUnavailableError, match="LOOM_CELL") as refused:
            await handlers.handle_create(OrgCreateInput(name="acme"))
        assert (refused.value.code, refused.value.status_code) == ("ORG_REGISTRY_UNAVAILABLE", 503)
        with pytest.raises(OrgRegistryUnavailableError, match="LOOM_CELL"):
            await handlers.handle_delete(OrgDeleteInput(name="acme"))
        monkeypatch.setattr(settings, "cell", "eu-2")
        monkeypatch.setattr(cell, "is_first", lambda: False)
        with pytest.raises(OrgRegistryUnavailableError, match="first cell"):
            await handlers.handle_create(OrgCreateInput(name="acme"))
        # Before the first cell-state read lands it may still be the first: retry.
        monkeypatch.setattr(cell, "is_first", lambda: None)
        with pytest.raises(BackendUnavailableError, match="retry"):
            await handlers.handle_create(OrgCreateInput(name="acme"))


def _router(
    monkeypatch: pytest.MonkeyPatch, status: int, answer: Any, headers: dict[str, str] | None = None
) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, json=answer, headers=headers)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(_handler), **kw)
    )
    return calls


@pytest.fixture
def first_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "cell_router_url", "https://router.test")
    monkeypatch.setattr(settings, "cell_router_token", "lcr_" + "0" * 128)
    monkeypatch.setattr(cell, "is_first", lambda: True)


@pytest.mark.parametrize(
    ("status", "code", "raised"),
    [
        (409, "ORG_EXISTS", OrgExistsError),
        (409, "CELL_FULL", CellFullError),
        (409, "PRECONDITION_FAILED", PreconditionFailedError),
        (400, "VALIDATION_FAILED", ValidationError),
        (404, "ORG_NOT_FOUND", NotFoundError),
        (409, "DIRECTORY_RECONCILING", DirectoryReconcilingError),
        # A router replica of the previous build has no org routes: 503, retried.
        (404, "", BackendUnavailableError),
    ],
)
async def test_the_first_cell_answers_the_routers_refusals(
    first_cell: None,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    code: str,
    raised: type[Exception],
) -> None:
    body = {"error": "refused", **({"code": code} if code else {})}
    calls = _router(monkeypatch, status, body, {"Retry-After": "7"})
    with acting_as(principal(Role.PLATFORM_ADMIN)), pytest.raises(raised) as refused:
        await handlers.handle_create(OrgCreateInput(name="acme", display_name="Acme Inc"))
    sent = json.loads(calls[0].content)
    assert calls[0].url.path == "/cells/v1/cells/eu-1/orgs/create"
    assert {k: sent[k] for k in ("name", "display_name", "origin")} == {
        "name": "acme",
        "display_name": "Acme Inc",
        "origin": "admin",
    }
    if raised in (BackendUnavailableError, DirectoryReconcilingError):
        assert refused.value.extra["retry_after_s"] == 7


async def test_a_create_names_a_dns_label_before_it_calls_the_router(
    first_cell: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _router(monkeypatch, 200, {})
    with acting_as(principal(Role.PLATFORM_ADMIN)), pytest.raises(ValidationError):
        await handlers.handle_create(OrgCreateInput(name="Acme"))
    assert calls == []


def test_the_request_hash_covers_each_field_apart() -> None:
    one = org_names.request_hash("acme", "Acme", "admin")
    assert one == org_names.request_hash("acme", "Acme", "admin")
    # Length-prefixed: moving a character between fields changes the hash.
    assert one != org_names.request_hash("acm", "eAcme", "admin")
    assert one != org_names.request_hash("acme", "Acme Inc", "admin")


def test_org_not_found_names_org_create() -> None:
    assert "org.create" in OrgNotFoundError("acme").message


# -- the sync worker ---------------------------------------------------------------------


def _row(org: str, version: int, state: str = "active", shown: str = "") -> dict[str, Any]:
    at = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    return {
        "org": org,
        "state": state,
        "display_name": shown or org,
        "legacy_name": False,
        "origin": "admin",
        "version": version,
        "created_at": at,
        "updated_at": at,
        "cell": "eu-1",
        "request_hash": None,
        "owner_claim_sha256": None,
        "owner_claim_expires_at": None,
        "owner_claim_version": 0,
        "claimed_at": None,
    }


class _Feed:
    """The router's org routes for one cell, and the cell's replica, as dicts."""

    def __init__(self, generation: str, entries: list[dict[str, Any]], *, reconciled: bool):
        self.generation, self.entries, self.reconciled = generation, entries, reconciled
        self.top = 0  # the feed's highest seq, other cells' entries included
        self.asked: list[tuple[str, Any]] = []
        self.state: tuple[str | None, int] = (None, 0)
        self.local: dict[str, dict[str, Any]] = {}
        self.applied: list[list[str]] = []

    async def ask(self, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        self.asked.append((path, kw.get("params") or kw.get("json")))
        if path == "/changes":
            after = int(kw["params"]["after"])
            page = [e for e in self.entries if e["seq"] > after]
            return {
                "generation": self.generation,
                "reconciled": self.reconciled,
                "changes": page,
                "more": False,
                "cursor": max([after, self.top, *(e["seq"] for e in page)]),
            }
        if path == "/reconciled":
            self.reconciled = True
            return {"reconciled": True}
        assert path == "/carry"
        return {}

    async def sync_state(self, _cell: str) -> tuple[str | None, int]:
        return self.state

    async def local_rows(self, names: list[str]) -> dict[str, dict[str, Any]]:
        return {o: self.local[o] for o in names if o in self.local}

    async def apply(self, _cell: str, generation: str, seq: int, rows: list[Any]) -> None:
        # No version guard: that is the upsert's, which the integration suite runs
        # (test_overlapping_sync_passes_keep_the_newer_version).
        self.applied.append([f"{r['org']}:{r['state']}:{r['version']}" for r in rows])
        self.state = (generation, seq)


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> _Feed:
    fake = _Feed("g1", [], reconciled=False)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_directory_sync, "ask", fake.ask)
    for name in ("sync_state", "local_rows", "apply"):
        monkeypatch.setattr(org_replica, name, getattr(fake, name))
    return fake


async def test_a_pass_copies_the_directorys_rows_and_reconciles_at_the_end(feed: _Feed) -> None:
    feed.entries = [
        {"org": "a", "seq": 3, "row": _row("a", 1)},
        {"org": "placed", "seq": 4, "row": None},  # placed with no row: nothing written
        # The copy is not where the active-only rule lives: any state the directory holds
        # reaches loom.orgs.
        {"org": "b", "seq": 5, "row": _row("b", 2, state="suspended")},
    ]
    assert await org_directory_sync.sync("eu-1") == 2
    assert feed.applied == [["a:active:1", "b:suspended:2"]]
    assert feed.state == ("g1", 5)
    assert ("/reconciled", {"generation": "g1"}) in feed.asked
    # Caught up and reconciled: the next pass asks once and writes nothing.
    feed.asked.clear()
    assert await org_directory_sync.sync("eu-1") == 0
    assert feed.asked == [("/changes", {"after": "5"})] and len(feed.applied) == 1


async def test_a_new_generation_reloads_from_zero_and_carries_a_rewound_row(feed: _Feed) -> None:
    feed.state = ("g0", 90)  # read under the generation before a restore
    feed.local = {"a": {**org_replica.stored(_row("a", 3, shown="Renamed")), "org": "a"}}
    feed.entries = [{"org": "a", "seq": 2, "row": _row("a", 1)}]
    feed.generation = "g1"
    await org_directory_sync.sync("eu-1")
    assert [a for a in feed.asked if a[0] == "/changes"] == [
        ("/changes", {"after": "90"}),
        ("/changes", {"after": "0"}),
    ]
    carried = next(body for path, body in feed.asked if path == "/carry")
    assert carried["org"] == "a" and carried["version"] == 3
    assert carried["display_name"] == "Renamed"
    # The page is still applied after the carry; the upsert's version guard keeps the
    # cell's newer row.
    assert feed.applied == [["a:active:1"]] and feed.state == ("g1", 2)
    assert feed.asked[-1] == ("/reconciled", {"generation": "g1"})


async def test_a_quiet_cell_stores_the_cursor_past_other_cells_entries(feed: _Feed) -> None:
    """A page with none of this cell's orgs still moves the stored position to the cursor
    the router names, so the next poll does not read the other cells' entries again."""
    feed.entries = [{"org": "a", "seq": 3, "row": _row("a", 1)}]
    feed.top = 40
    await org_directory_sync.sync("eu-1")
    assert feed.state == ("g1", 40)
    feed.top = 55
    await org_directory_sync.sync("eu-1")
    assert feed.state == ("g1", 55) and feed.applied == [["a:active:1"], []]
    # Nothing moved: nothing written.
    await org_directory_sync.sync("eu-1")
    assert len(feed.applied) == 2


async def test_a_refused_carry_leaves_the_directorys_row(
    feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _refuse(what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        if path == "/carry":
            raise NotFoundError("org 'a' is not placed on cell 'eu-1' in this directory")
        return await feed.ask(what, method, path, **kw)

    monkeypatch.setattr(org_directory_sync, "ask", _refuse)
    feed.local = {"a": org_replica.stored(_row("a", 3))}
    feed.entries = [{"org": "a", "seq": 2, "row": _row("a", 1)}]
    await org_directory_sync.sync("eu-1")
    assert feed.state == ("g1", 2)
    # An unreachable router fails the pass before the page is applied.

    async def _down(what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        if path == "/carry":
            raise BackendUnavailableError("the router did not answer")
        return await feed.ask(what, method, path, **kw)

    monkeypatch.setattr(org_directory_sync, "ask", _down)
    feed.state, feed.applied = ("g1", 0), []
    with pytest.raises(BackendUnavailableError):
        await org_directory_sync.sync("eu-1")
    assert feed.applied == []


# -- the backfill worker -----------------------------------------------------------------


class _Cell:
    """The cell's registry rows, its sync position and its Postgres clock."""

    def __init__(self) -> None:
        self.required_at: datetime | None = None
        self.backfilled_at: datetime | None = None
        self.clock = datetime(2026, 1, 1, tzinfo=UTC)
        self.synced = 0
        self.feed_seq = 10
        self.backfills = 0

    async def registry_state(self) -> org_replica.RegistryState:
        return org_replica.RegistryState(self.required_at, self.backfilled_at)

    async def cell_now(self) -> datetime:
        return self.clock

    async def require(self) -> None:
        self.required_at = self.required_at or self.clock

    async def mark_backfilled(self) -> None:
        self.backfilled_at = self.backfilled_at or self.clock

    async def sync_state(self, _cell: str) -> tuple[str, int]:
        return "g1", self.synced

    async def ask(self, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        assert path == "/backfill"
        self.backfills += 1
        return {"registered": 0, "more": False, "seq": self.feed_seq}


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> _Cell:
    fake = _Cell()
    org_backfill._reset_for_tests()
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "org_registry_required", True)
    monkeypatch.setattr(settings, "workers_process", "child")
    monkeypatch.setattr(org_backfill, "ask", fake.ask)
    monkeypatch.setattr(org_backfill, "get_client", lambda: None)
    for name in ("registry_state", "cell_now", "require", "mark_backfilled", "sync_state"):
        monkeypatch.setattr(org_replica, name, getattr(fake, name))
    monkeypatch.setattr(instances, "_live", None)
    monkeypatch.setattr(org_registry, "fence_window", lambda: 30.0)
    return fake


def _heartbeats(monkeypatch: pytest.MonkeyPatch, *versions: int | None) -> list[int]:
    """`read_live` answering live processes at `versions` (None: the read fails)."""
    reads: list[int] = []

    async def _read_live(_ch: Any, **_kw: Any) -> list[dict[str, Any]]:
        reads.append(1)
        if versions == (None,):
            raise OSError("ClickHouse did not answer")
        rows = [{"schema_version": v} for v in versions]
        instances._live = (instances.time.monotonic(), rows)
        return rows

    monkeypatch.setattr(instances, "read_live", _read_live)
    return reads


async def test_required_waits_for_every_live_process_at_the_gate_and_the_sync(
    registry: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = org_registry.GATE_MIGRATION
    _heartbeats(monkeypatch, gate, gate - 1)
    assert await org_backfill.run_pass() == "gate" and registry.required_at is None
    _heartbeats(monkeypatch, None)
    with pytest.raises(OSError):
        await org_backfill.run_pass()
    assert registry.required_at is None
    reads = _heartbeats(monkeypatch, gate, gate + 1)
    registry.synced = 9  # the sync worker is one entry behind backfill's seq
    assert await org_backfill.run_pass() == "syncing" and registry.required_at is None
    registry.synced = 10
    assert await org_backfill.run_pass() == "required" and registry.required_at is not None
    # The workers child reads the heartbeats itself: nothing else fills its cache.
    assert len(reads) == 2


async def test_without_its_own_heartbeat_read_the_pass_never_requires(
    registry: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bug the read guards against: in the workers child no loop reads the heartbeats,
    so `every_live_replica_at` answers no forever."""
    registry.synced = 10

    async def _cached_only() -> bool:
        return instances.every_live_replica_at(org_registry.GATE_MIGRATION)

    monkeypatch.setattr(org_backfill, "_every_process_gated", _cached_only)
    for _ in range(3):
        await org_backfill.run_pass()
    assert registry.required_at is None


async def test_off_the_switch_nothing_is_required(
    registry: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "org_registry_required", False)
    _heartbeats(monkeypatch, org_registry.GATE_MIGRATION)
    registry.synced = 10
    assert await org_backfill.run_pass() == "backfilled"
    assert registry.required_at is None and registry.backfills == 1


async def test_the_closing_pass_waits_one_fence_window_on_the_cell_clock(
    registry: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    _heartbeats(monkeypatch, org_registry.GATE_MIGRATION)
    registry.synced = 10
    assert await org_backfill.run_pass() == "required"
    seen = registry.clock
    registry.backfills = 0
    registry.clock = seen + timedelta(seconds=29)
    assert await org_backfill.run_pass() == "waiting"
    assert registry.backfills == 0  # step 1 runs only after the wait's end
    # A restarted process reads a fresh time, which only waits longer.
    org_backfill._reset_for_tests()
    assert await org_backfill.run_pass() == "waiting"
    registry.clock = seen + timedelta(seconds=30)
    assert await org_backfill.run_pass() == "waiting"
    registry.clock = seen + timedelta(seconds=59)
    # An org placed meanwhile: its feed seq is ahead of the sync worker.
    registry.feed_seq = 11
    assert await org_backfill.run_pass() == "syncing" and registry.backfilled_at is None
    registry.synced = 11
    assert await org_backfill.run_pass() == "closed" and registry.backfilled_at is not None
    assert await org_backfill.run_pass() == ""  # done: nothing more, ever


async def test_the_doctor_names_each_registry_defect(monkeypatch: pytest.MonkeyPatch) -> None:
    """A held org with no row, required without backfilled, a live process below the gate
    and a row the router's feed of this cell does not list: one line each."""
    import contextlib

    from server.cli import doctor_cell
    from server.core import cell_router, pg

    required = datetime(2030, 1, 1, tzinfo=UTC)

    class Conn:
        async def fetchrow(self, sql: str) -> dict[str, Any]:
            assert "org_registry_state" in sql
            return {"required_at": required, "backfilled_at": None}

        async def fetch(self, sql: str) -> list[dict[str, str]]:
            if "loom.tenancy" in sql:
                return [{"org": "held"}]
            return [{"org": "acme"}, {"org": "lost"}]

    @contextlib.asynccontextmanager
    async def dedicated(**_kw: Any) -> Any:
        yield Conn()

    async def below(_ch: Any, migration: int) -> tuple[float, list[str]]:
        assert migration == org_registry.GATE_MIGRATION
        return 0.0, ["old-process"]

    async def ask(_what: str, _method: str, _path: str, **_kw: Any) -> dict[str, Any]:
        return {"changes": [{"org": "acme", "seq": 1}], "more": False, "cursor": 1}

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(instances, "read_below", below)
    monkeypatch.setattr(cell_router, "unset", lambda: [])
    monkeypatch.setattr(org_directory_sync, "ask", ask)
    lines = {name: (grade, text) for name, grade, text in await doctor_cell._registry_reads(None)}
    assert set(lines) == {
        "org_registry_rows",
        "org_registry_switch",
        "org_registry_gate",
        "org_registry_placements",
    }
    assert {grade for grade, _ in lines.values()} == {doctor_cell.WARN}, {
        n: g for n, (g, _) in lines.items()
    }
    assert (
        "held" in lines["org_registry_rows"][1] and "ORG_NOT_FOUND" in lines["org_registry_rows"][1]
    )
    assert "not backfilled yet" in lines["org_registry_switch"][1]
    assert "lost" in lines["org_registry_placements"][1]
    assert "acme" not in lines["org_registry_placements"][1]

    # A router that cannot be read fails its own line alone.
    async def down(_what: str, _method: str, _path: str, **_kw: Any) -> dict[str, Any]:
        raise BackendUnavailableError("the router answered 404")

    monkeypatch.setattr(org_directory_sync, "ask", down)
    unread = {name: (grade, text) for name, grade, text in await doctor_cell._registry_reads(None)}
    assert set(unread) == set(lines)
    assert unread["org_registry_placements"][1].startswith("not read: BackendUnavailableError")
    assert unread["org_registry_rows"] == lines["org_registry_rows"]
