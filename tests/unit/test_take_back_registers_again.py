"""A repository or tracker source that takes a name back from a soft-deleted directory
row writes it again before its entry or source: live, built as a first row from this add,
never behind the soft-deleted one, with the retention, review rule, cost caps and capture
choice the name had, and a restriction the name held stays. Every other caller of the
directory writers leaves a soft-deleted row as it is."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.code.app.index.registry as registry
import server.identity.app.namespace_classification as nc
import server.tracker.app.registry as tracker_registry
from server.core.errors import BackendUnavailableError, ValidationError
from tests.unit.code_fixtures import repo_config

LATER = datetime.now(UTC).replace(microsecond=0, tzinfo=None) + timedelta(days=30)
KEPT = {
    "retention_days": 30,
    "warm_days": 7,
    "retention_changed_at": LATER - timedelta(days=2),
    "retention_lowered_at": LATER - timedelta(days=2),
    "retention_lengthened_at": LATER - timedelta(days=9),
    "review_policy": "on",
    "daily_cost_cap_usd": 5.0,
    "daily_user_cost_cap_usd": 1.0,
    "capture_generation_io": False,
}


def _deleted(**over: Any) -> dict[str, Any]:
    """A soft-deleted row from an earlier registration, versioned ahead of this clock."""
    return {
        "org": "acme",
        "namespace": "code-p",
        "owner_email": "ops@x",
        "password_hash": "h",
        "contact_email": "ops@x",
        "description": "an earlier registration",
        "tags": ["code"],
        "active": False,
        "kind": "code",
        "visibility": "private",
        "classification": "standard",
        "join_policy": "inherit",
        "updated_at": LATER,
        **KEPT,
        **over,
    }


class _Client:
    def __init__(self, existing: dict[str, Any] | None, access: dict[str, Any] | None) -> None:
        self.existing, self.access = existing, access
        self.inserted: list[dict[str, Any]] = []
        self.fail = False

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        return self.access if "loom.code_repos" in sql else self.existing

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "loom.namespaces"
        if self.fail:
            raise TimeoutError("insert timed out")
        self.inserted.extend(rows)


def _cfg() -> Any:
    return repo_config(org="acme", namespace="code-p", repo="acme/p", git_branch="master")


def _first_row(row: dict[str, Any]) -> dict[str, Any]:
    """The inserted row without its `created_at`, which is the write's own clock."""
    created = row.pop("created_at")
    assert created <= LATER
    return row


ACCESS = {"classification": "standard", "join_policy": "open", "active": True}


@pytest.fixture(autouse=True)
def _reset() -> Any:
    registry.reset_for_tests()
    tracker_registry.reset_for_tests()
    nc.reset()
    yield
    registry.reset_for_tests()
    tracker_registry.reset_for_tests()
    nc.reset()


ROWS = pytest.mark.parametrize(
    ("row", "kept"),
    [
        (_deleted(classification="restricted"), "approval"),
        (_deleted(classification="restricted", join_policy="closed"), "closed"),
        (_deleted(), ""),
        (None, ""),
    ],
    ids=["restricted", "restricted closed", "standard", "never registered"],
)


def test_a_live_restricted_row_keeps_no_join_rule() -> None:
    """A live row is no take-back: an add refuses it as in use, and it keeps nothing."""
    from server.identity.domain.take_back import kept_join_rule

    assert kept_join_rule(_deleted(classification="restricted", active=True)) == ""


def _stub_rows(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None) -> _Client:
    """The directory answers `row`; returns the client every write goes to."""
    from contextlib import asynccontextmanager

    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        return row

    @asynccontextmanager
    async def _held(org: str, namespace: str) -> Any:
        yield

    client = _Client(row, None)
    monkeypatch.setattr("server.identity.app.registration.namespace_row", _row)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr("server.auth.grant_claims.admins_change", _held)
    return client


def _written(**want: Any) -> dict[str, Any]:
    """The first row a take-back writes over the soft-deleted `_deleted()` rows."""
    return {
        **KEPT,
        "owner_email": "",
        "active": True,
        "visibility": "private",
        "updated_at": LATER,  # never behind the soft-deleted row
        **want,
    }


@pytest.mark.asyncio
async def test_an_ingest_pass_leaves_a_soft_deleted_code_row_deleted() -> None:
    client = _Client(_deleted(), ACCESS)
    assert not await registry.ensure_registered(_cfg(), ch=client, sync=False)
    assert client.inserted == []


def _stub_code_add(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    """Stubs `repo_admin._register`'s other writes for acme/p; returns them by name."""
    from server.code.app import repo_admin
    from server.code.app.index import bootstrap

    stubs = {"entry": AsyncMock(), "stage": AsyncMock(), "sync": AsyncMock()}
    cfg = SimpleNamespace(org="acme", namespace="code-p")
    monkeypatch.setattr(repo_admin, "_namespace_taken", AsyncMock(return_value=False))
    # No erasure reaches the name: the add reads the ledger and refuses while one does.
    monkeypatch.setattr(
        "server.erasure.app.ledger_reads.unfinished_reaching", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", AsyncMock())
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", AsyncMock())
    monkeypatch.setattr(repo_admin.reg, "insert_entry", stubs["entry"])
    monkeypatch.setattr(repo_admin.reg, "refresh_db_repos", AsyncMock())
    monkeypatch.setattr(repo_admin, "registry_repos", lambda: [cfg])
    monkeypatch.setattr(registry, "ensure_registered", AsyncMock(return_value=False))
    monkeypatch.setattr(registry, "sync_maintainers", stubs["sync"])
    monkeypatch.setattr(bootstrap, "set_stage", stubs["stage"])
    return stubs


async def _code_add(join_policy: str = "open") -> Any:
    from server.code.app import repo_admin

    return await repo_admin._register(
        org="acme",
        namespace="code-p",
        repo="acme/p",
        git_remote="https://github.com/acme/p",
        provider="github",
        branch="master",
        classification="standard",
        join_policy=join_policy,
        github_token="",
        path_prefixes=[],
        exclude=[],
        remote_head="abc",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["open", "closed"])
@ROWS
async def test_a_repository_taken_back_is_written_again_keeping_its_restriction(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, kept: str, asked: str
) -> None:
    """Only a soft-deleted row is written again, from the add, with the narrower join rule
    a restriction it held keeps; the entry and the answer say the same."""
    client = _stub_rows(monkeypatch, row)
    stubs = _stub_code_add(monkeypatch)
    out = await _code_add(asked)
    narrower = "closed" if "closed" in (kept, asked) else "approval"
    classification, join_policy = ("restricted", narrower) if kept else ("standard", asked)
    (call,) = stubs["entry"].await_args_list
    assert (call.kwargs["classification"], call.kwargs["join_policy"]) == (
        classification,
        join_policy,
    )
    assert (out.classification, out.join_policy) == (classification, join_policy)
    if row is None:
        assert client.inserted == []
        return
    (written,) = client.inserted
    assert _first_row(written) == _written(
        org="acme",
        namespace="code-p",
        description=registry.describe("acme/p", "master"),
        tags=["code"],
        kind="code",
        classification=classification,
        join_policy=join_policy,
    )


@pytest.mark.asyncio
async def test_a_failed_take_back_write_refuses_the_add_before_its_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No pass writes a soft-deleted row again: the write comes before the entry, so a
    failure leaves nothing a retry of the add trips on."""
    _stub_rows(monkeypatch, _deleted()).fail = True
    stubs = _stub_code_add(monkeypatch)
    with pytest.raises(BackendUnavailableError, match="retry shortly"):
        await _code_add()
    for name in ("entry", "sync", "stage"):
        stubs[name].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [RuntimeError("insert failed"), asyncio.CancelledError()], ids=type
)
async def test_a_failed_entry_puts_the_soft_deleted_row_back(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    """The name is soft-deleted again, never behind the row the take-back wrote, so the
    add can be retried; an add the claim's time limit cuts short puts it back too."""
    client = _stub_rows(monkeypatch, _deleted())
    stubs = _stub_code_add(monkeypatch)
    stubs["entry"].side_effect = failure
    with pytest.raises(type(failure)):
        await _code_add()
    written, put_back = client.inserted
    assert (written["active"], put_back["active"]) == (True, False)
    assert put_back == {**_deleted(), "updated_at": put_back["updated_at"]}
    assert put_back["updated_at"] >= written["updated_at"]
    stubs["stage"].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["first row", "entry"])
async def test_an_add_cut_short_once_its_writes_began_keeps_the_name(
    monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    """A cancellation once the take-back began waits for it and the entry within the
    claims: both land, so the name stays live and nothing is put back after them."""
    client = _stub_rows(monkeypatch, _deleted())
    stubs = _stub_code_add(monkeypatch)
    writing, release = asyncio.Event(), asyncio.Event()

    async def _held_up(*_a: Any, **_k: Any) -> None:
        writing.set()
        await release.wait()

    if slow == "entry":
        stubs["entry"].side_effect = _held_up
    else:
        insert = client.insert

        async def _first_row(table: str, rows: list[dict[str, Any]]) -> None:
            await _held_up()
            await insert(table, rows)

        client.insert = _first_row  # type: ignore[method-assign]
    task = asyncio.create_task(_code_add())
    # An add that ends early fails below with its own error.
    task.add_done_callback(lambda _: writing.set())
    await writing.wait()
    task.cancel()
    # A cancel that waits for the write cannot end the add while the case holds the write up:
    # an add found cancelled after this wait did not wait for it.
    await asyncio.wait({task}, timeout=0.05)
    assert not task.cancelled()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [row["active"] for row in client.inserted] == [True]
    stubs["entry"].assert_awaited_once()
    stubs["stage"].assert_not_awaited()


@pytest.mark.asyncio
async def test_a_put_back_cut_short_writes_every_name_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation that reaches the put-back during its first write is raised once every
    name is soft-deleted again: no name of the add stays live."""
    from server.identity.app.registration import put_back

    client = _stub_rows(monkeypatch, None)
    writing, release = asyncio.Event(), asyncio.Event()
    insert = client.insert

    async def _slow(table: str, rows: list[dict[str, Any]]) -> None:
        writing.set()
        await release.wait()
        await insert(table, rows)

    client.insert = _slow  # type: ignore[method-assign]
    task = asyncio.create_task(put_back([_deleted(), None, _deleted(namespace="code-q")]))
    # A put-back that ends early fails below: it returns from a failed write, which it only logs.
    task.add_done_callback(lambda _: writing.set())
    await writing.wait()
    task.cancel()
    # As for the add above: a put-back found cancelled after this wait did not wait for its write.
    await asyncio.wait({task}, timeout=0.05)
    assert not task.cancelled()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [row["namespace"] for row in client.inserted] == ["code-p", "code-q"]


@pytest.mark.asyncio
async def test_a_put_back_ends_with_the_claims_the_add_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the claims a later add may take the name back: a put-back still running then
    is cut off and the claims are left to expire, so it never lands over that add's row,
    and the names stay live."""
    from unittest.mock import Mock

    from server.auth import grant_claims
    from server.identity.app.registration import put_back

    client = _stub_rows(monkeypatch, None)
    release = asyncio.Event()

    async def _stuck(table: str, rows: list[dict[str, Any]]) -> None:
        await release.wait()

    client.insert = _stuck  # type: ignore[method-assign]
    lease = Mock()
    token = grant_claims._held.set((time.monotonic() + 0.05, (lease,)))
    try:
        # A task copies the context when it is created: the claims are set before this one.
        task = asyncio.create_task(put_back([_deleted()]))
        done, _ = await asyncio.wait({task}, timeout=5)
        release.set()
        await task
    finally:
        grant_claims._held.reset(token)
    assert done  # the claims ended the put-back, not the release of its insert
    lease.let_expire.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("taken_back", "classification", "join_policy"),
    [(True, "standard", "open"), (True, "restricted", "closed"), (False, "standard", "open")],
)
async def test_a_tracker_name_is_registered_again_only_when_taken_back(
    taken_back: bool, classification: str, join_policy: str
) -> None:
    client = _Client(_deleted(namespace="tracker-ops"), None)
    registered = await tracker_registry.ensure_tracker_registered(
        "acme",
        "tracker-ops",
        ch=client,
        classification=classification,
        join_policy=join_policy,
        taken_back=taken_back,
    )
    assert registered is taken_back
    if not taken_back:
        assert client.inserted == []
        return
    (row,) = client.inserted
    assert _first_row(row) == {
        **KEPT,
        "org": "acme",
        "namespace": "tracker-ops",
        "owner_email": "",
        "description": "tracker record, read live (issues, PRs, triage, risk; read-only reference data)",
        "tags": ["tracker"],
        "active": True,
        "kind": "tracker",
        "visibility": "private",
        "classification": classification,
        "join_policy": join_policy,
        "updated_at": LATER,
    }


@pytest.mark.asyncio
async def test_a_tracker_take_back_registers_again_a_name_this_process_registered_before() -> None:
    assert await tracker_registry.ensure_tracker_registered(
        "acme", "tracker-ops", ch=_Client(None, None)
    )
    assert ("acme", "tracker-ops") in tracker_registry._DONE
    client = _Client(_deleted(namespace="tracker-ops"), None)
    assert await tracker_registry.ensure_tracker_registered(
        "acme", "tracker-ops", ch=client, taken_back=True
    )
    assert [r["active"] for r in client.inserted] == [True]


@pytest.mark.asyncio
@ROWS
async def test_a_tracker_name_taken_back_keeps_its_restriction(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, kept: str
) -> None:
    """A standard namespace over a restricted soft-deleted name is refused, as a tracker
    namespace's restriction decides what its source reads; a restricted one is written
    again keeping a closed rule, and the answer and a dry run say the same."""
    from server.tracker.app import sources

    if row is not None:
        row = {**row, "namespace": "tracker-ops", "kind": "tracker", "tags": ["tracker"]}
    client = _stub_rows(monkeypatch, row)
    monkeypatch.setattr(sources, "_namespace_taken", AsyncMock(return_value=False))
    deleted = row
    standard = {
        "namespace": "tracker-ops",
        "repos": [],
        "restricted": False,
        "join_policy": "",
        "audience": None,
    }
    if kept:
        with pytest.raises(ValidationError, match="restricted: true"):
            await sources._admit_namespace("acme", standard)
    else:
        assert await sources._admit_namespace("acme", standard) is deleted
    restricted = {**standard, "restricted": True}
    taken_back = {"tracker-ops": await sources._admit_namespace("acme", restricted)}
    assert taken_back["tracker-ops"] is deleted
    await sources._register_namespaces("acme", [restricted], taken_back)
    (answer,) = sources._planned_namespaces([restricted], taken_back)
    join_policy = "closed" if kept == "closed" else "approval"
    assert (answer["classification"], answer["join_policy"]) == ("restricted", join_policy)
    if deleted is None:
        assert [r["active"] for r in client.inserted] == [True]
        return
    (written,) = client.inserted
    assert _first_row(written) == _written(
        org="acme",
        namespace="tracker-ops",
        description="tracker record, read live (issues, PRs, triage, risk; read-only reference data)",
        tags=["tracker"],
        kind="tracker",
        classification="restricted",
        join_policy=join_policy,
    )
