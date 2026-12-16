"""code.refresh namespace scoping (code/app/ingest.py + code/workers/ingest.py).

GATE: only a branch an operator configured ever gets indexed. A refresh
addressed to an unconfigured namespace must 404 (not silently run a global
pass), and a refresh for one namespace must run the ingest pass for that
repo entry alone — never the whole fleet.
"""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_ingest import CodeRefreshInput
from server.code.app import ingest as handler_mod
from server.code.app.index.ingest_pass import selected_repos
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.app.ingest import handle_code_refresh
from server.core.errors import NotFoundError
from server.core.leases import LeaseBusy
from server.memory.app import code_link_recheck
from server.settings import settings
from tests.unit.claims_fake import FakeLockTable, HeldLease

real_take_lease = handler_mod._take_lease


@pytest.fixture(autouse=True)
def _scalars(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "clickhouse")
    monkeypatch.setattr(settings, "code_namespace", "code-clickhouse")
    monkeypatch.setattr(settings, "code_repo", "ClickHouse/ClickHouse")
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/clickhouse.git")
    monkeypatch.setattr(settings, "code_git_branch", "master")
    monkeypatch.setattr(settings, "code_path_prefixes", "src/,base/")
    monkeypatch.setattr(settings, "code_github_token", "")
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"},'
        ' {"namespace": "code-clickhouse-25-8", "git_branch": "25.8"}]',
    )
    monkeypatch.setattr(handler_mod, "_take_lease", _no_lease)
    # no ClickHouse here: no memory links to the repository, unless a test says so
    monkeypatch.setattr(code_link_recheck, "recheck_repository", _no_lease)


async def _no_lease(org: str, ns: str) -> None:
    return None


def _passes(monkeypatch: pytest.MonkeyPatch, ran: list[str], *, fails: bool = False) -> None:
    """An ingest pass that records itself in `ran`, and raises with `fails`."""
    import server.code.app.index.ingest_pass as worker_mod

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        ran.append("pass")
        if fails:
            raise RuntimeError("the fetch failed")
        return CodeIngestResult(head="abc123")

    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)


class _FakeCodeRepo:
    written: list[tuple[str, str, str, str, str]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "head-" + ns

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        _FakeCodeRepo.written.append((org, ns, key, value, detail))


def test_selected_repos_defaults_to_all() -> None:
    assert [c.namespace for c in selected_repos()] == [
        "code-clickhouse",
        "code-clickhouse-25-8",
    ]


def test_selected_repos_scopes_to_addressed_namespace() -> None:
    repos = selected_repos("clickhouse", "code-clickhouse-25-8")
    assert [c.namespace for c in repos] == ["code-clickhouse-25-8"]
    assert repos[0].git_branch == "25.8"
    # the release entry inherits the shared bare clone
    assert repos[0].git_dir == "var/code_repos/clickhouse.git"


def test_selected_repos_empty_for_unconfigured() -> None:
    assert selected_repos("clickhouse", "code-clickhouse-99-9") == []


async def test_refresh_unconfigured_namespace_404s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    with pytest.raises(NotFoundError):
        await handle_code_refresh(
            CodeRefreshInput(org="clickhouse", namespace="code-clickhouse-99-9")
        )


async def test_refresh_runs_pass_scoped_to_addressed_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    calls: list[tuple[str, str]] = []

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        calls.append((org, namespace))
        return CodeIngestResult(head="abc123")

    import server.code.app.index.ingest_pass as worker_mod

    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)
    out = await handle_code_refresh(
        CodeRefreshInput(org="clickhouse", namespace="code-clickhouse-25-8", wait=True)
    )
    assert out.triggered is True
    assert calls == [("clickhouse", "code-clickhouse-25-8")]
    assert out.head_before == "head-code-clickhouse-25-8"


async def test_refresh_empty_identity_defaults_to_scalar_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    calls: list[tuple[str, str]] = []

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        calls.append((org, namespace))
        return CodeIngestResult(head="abc123")

    import server.code.app.index.ingest_pass as worker_mod

    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)
    out = await handle_code_refresh(CodeRefreshInput(wait=True))
    assert out.triggered is True
    assert calls == [("clickhouse", "code-clickhouse")]


async def test_refresh_breadcrumb_leaves_out_fields_the_caller_left_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    _FakeCodeRepo.written.clear()

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        return CodeIngestResult(head="abc123")

    import server.code.app.index.ingest_pass as worker_mod

    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)
    await handle_code_refresh(
        CodeRefreshInput(org="clickhouse", namespace="code-clickhouse-25-8", agent="ci", wait=True)
    )
    details = [d for (_, _, key, _, d) in _FakeCodeRepo.written if key == "last_refresh_at"]
    assert details == ["agent=ci"]


async def test_a_refresh_another_replica_runs_is_already_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace's lease is held elsewhere: this replica runs no pass of its own."""
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    held_elsewhere = FakeLockTable()
    held_elsewhere.seed("code_refresh:clickhouse/code-clickhouse", "other-replica")
    monkeypatch.setattr("server.core.ch.get_client", lambda: held_elsewhere)
    monkeypatch.setattr(handler_mod, "_take_lease", real_take_lease)
    calls: list[str] = []

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        calls.append(namespace)
        return CodeIngestResult()

    import server.code.app.index.ingest_pass as worker_mod

    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)
    out = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    assert out.already_running is True and out.triggered is False and calls == []


class _PollerHolds:
    """`leases.take` while the poller's pass holds the refresh lease, until `done`."""

    def __init__(self) -> None:
        self.done = asyncio.Event()
        self.waits: list[float] = []

    async def take(self, name: str, *, wait_s: float = 0.0, **_: Any) -> HeldLease | None:
        self.waits.append(wait_s)
        if not self.done.is_set():
            try:
                async with asyncio.timeout(None if math.isinf(wait_s) else wait_s):
                    await self.done.wait()
            except TimeoutError:
                return None
        return HeldLease(name)


def _postgres_mode(monkeypatch: pytest.MonkeyPatch) -> _PollerHolds:
    from server.core import leases

    poller = _PollerHolds()
    monkeypatch.setattr(handler_mod, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(handler_mod, "_take_lease", real_take_lease)
    monkeypatch.setattr(leases, "take", poller.take)
    return poller


async def test_in_postgres_mode_a_waiting_refresh_runs_its_pass_after_the_pollers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The poller's pass holds the lease and may have fetched before the push: the call
    waits for it, then indexes the push in a pass of its own."""
    poller = _postgres_mode(monkeypatch)
    ran: list[str] = []
    _passes(monkeypatch, ran)
    call = asyncio.create_task(
        handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    )
    await asyncio.sleep(0.05)
    assert ran == [] and not call.done()
    poller.done.set()
    out = await call
    assert (out.triggered, out.already_running, ran) == (True, False, ["pass"])
    assert out.head_after == "head-code-clickhouse" and poller.waits == [math.inf]


async def test_in_postgres_mode_triggers_meanwhile_join_the_waiting_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trigger that finds a refresh here waiting for the lease answers `already_running`:
    the waiting pass fetches after its push."""
    poller = _postgres_mode(monkeypatch)
    ran: list[str] = []
    _passes(monkeypatch, ran)
    first = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse"))
    await asyncio.sleep(0.05)
    second = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse"))
    assert (first.triggered, second.already_running, ran) == (True, True, [])
    poller.done.set()
    await asyncio.gather(*handler_mod._REFRESH_TASKS)
    assert ran == ["pass"]


async def test_in_postgres_mode_a_background_refresh_waits_at_most_a_pollers_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    poller = _postgres_mode(monkeypatch)
    monkeypatch.setattr("server.workers.registry.pass_deadline_seconds", lambda name: 0.05)
    ran: list[str] = []
    _passes(monkeypatch, ran)
    out = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse"))
    await asyncio.gather(*handler_mod._REFRESH_TASKS)
    assert out.triggered is True and ran == [] and poller.waits == [0.05]


def _store_unanswered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Postgres mode with a lease store that does not answer; returns the list a pass
    that runs appends to."""
    from server.core import leases

    _postgres_mode(monkeypatch)

    async def unanswered(name: str, **_: Any) -> None:
        raise leases.LeaseUnavailable("the lease store did not answer", operation=name)

    monkeypatch.setattr(leases, "take", unanswered)
    ran: list[str] = []
    _passes(monkeypatch, ran)
    return ran


async def test_in_postgres_mode_a_waiting_refresh_the_lease_store_fails_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store fails to answer while the poller's pass may still hold the lease: the
    refresh runs no pass beside it, as the poller runs no entry without its lease, and a
    waiting caller hears so and can send it again."""
    from server.core import leases

    ran = _store_unanswered(monkeypatch)
    with pytest.raises(leases.LeaseUnavailable) as raised:
        await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    assert raised.value.status_code == 503 and ran == []
    # the lock is free again: the next call waits for the lease, not `already_running`
    assert not handler_mod._REFRESH_LOCKS.get(("clickhouse", "code-clickhouse")).locked()


async def test_in_postgres_mode_a_background_refresh_the_lease_store_fails_runs_no_pass(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ran = _store_unanswered(monkeypatch)
    out = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse"))
    await asyncio.gather(*handler_mod._REFRESH_TASKS)
    assert out.triggered is True and ran == []
    assert "the lease store did not answer; no pass ran" in caplog.text


async def test_the_refresh_lease_is_released_after_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = FakeLockTable()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(handler_mod, "_take_lease", real_take_lease)
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        assert list(ch.keys) == ["code_refresh:clickhouse/code-clickhouse"]
        return CodeIngestResult()

    import server.code.app.index.ingest_pass as worker_mod

    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)
    out = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    assert out.triggered is True and ch.keys == {}


async def test_a_refresh_whose_lease_is_lost_stops_its_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = FakeLockTable()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(handler_mod, "_take_lease", real_take_lease)
    monkeypatch.setattr(handler_mod, "entry_lease_ttl_s", lambda: 0.6)
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    finished: list[str] = []

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        ch.keys["code_refresh:clickhouse/code-clickhouse"]["holder"] = "other-replica"
        await asyncio.sleep(3)
        finished.append(namespace)
        return CodeIngestResult()

    import server.code.app.index.ingest_pass as worker_mod

    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)
    await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    assert finished == []
    assert ch.holder("code_refresh:clickhouse/code-clickhouse") == "other-replica"


async def test_a_refresh_releases_its_lease_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import leases

    ch = FakeLockTable()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(handler_mod, "_take_lease", real_take_lease)
    monkeypatch.setattr(handler_mod, "CodeRepo", _FakeCodeRepo)
    releases: list[str] = []
    release = leases.Lease.release

    async def _counted(self: leases.Lease) -> None:
        releases.append(self.name)
        await release(self)

    async def _fake_run_pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        return CodeIngestResult()

    import server.code.app.index.ingest_pass as worker_mod

    monkeypatch.setattr(leases.Lease, "release", _counted)
    monkeypatch.setattr(worker_mod, "run_pass", _fake_run_pass)
    await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    assert releases == ["code_refresh:clickhouse/code-clickhouse"]


@pytest.mark.parametrize("wait", [True, False])
async def test_a_refresh_rechecks_the_memory_links_after_its_pass(
    monkeypatch: pytest.MonkeyPatch, wait: bool
) -> None:
    """The links follow the head the pass indexed inside the call, or right after the pass
    in the background: no link worker interval in between."""
    ran: list[str] = []

    async def _recheck(org: str, ns: str) -> None:
        ran.append(f"links {org}/{ns}")

    _passes(monkeypatch, ran)
    monkeypatch.setattr(code_link_recheck, "recheck_repository", _recheck)
    out = await handle_code_refresh(
        CodeRefreshInput(org="clickhouse", namespace="code-clickhouse-25-8", wait=wait)
    )
    await asyncio.gather(*handler_mod._REFRESH_TASKS)
    assert out.triggered is True
    assert ran == ["pass", "links clickhouse/code-clickhouse-25-8"]


@pytest.mark.parametrize("failure", [LeaseBusy("code_links/x"), RuntimeError("no answer")])
async def test_a_refresh_answers_whatever_its_link_recheck_does(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Links another pass is checking, or a recheck that fails, are the link worker's next
    pass: the refresh answers for the index."""

    async def _recheck(org: str, ns: str) -> None:
        raise failure

    _passes(monkeypatch, [])
    monkeypatch.setattr(code_link_recheck, "recheck_repository", _recheck)
    out = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    assert (out.triggered, out.head_after) == (True, "head-code-clickhouse")


async def test_a_link_recheck_that_outlasts_the_wait_is_cut_and_the_refresh_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cut: list[str] = []

    async def _recheck(org: str, ns: str) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cut.append(ns)
            raise

    _passes(monkeypatch, [])
    monkeypatch.setattr(code_link_recheck, "recheck_repository", _recheck)
    # below the wire minimum, so the test does not wait ten seconds
    short = CodeRefreshInput(namespace="code-clickhouse", wait=True).model_copy(
        update={"wait_timeout_seconds": 0.2}
    )
    out = await handle_code_refresh(short)
    assert out.triggered is True and cut == ["code-clickhouse"]


async def test_a_pass_that_fails_rechecks_no_links(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    async def _recheck(org: str, ns: str) -> None:
        ran.append("links")

    _passes(monkeypatch, ran, fails=True)
    monkeypatch.setattr(code_link_recheck, "recheck_repository", _recheck)
    out = await handle_code_refresh(CodeRefreshInput(namespace="code-clickhouse", wait=True))
    assert out.triggered is True and ran == ["pass"]
