"""The pass that undoes a person's worker account link past its deadline: what it reads,
when it refuses, and what it hands each row to. The stores and the worker are stand-ins;
`tests/integration/test_worker_authorize_routes.py` runs it against real ones."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest

from server.core.errors import OverloadedError
from server.knowledge.app import mcp_worker_credentials as credentials
from server.knowledge.store import pg_mcp_worker_enrollment as enrollment
from server.workers import pass_context, registry

_ORIGIN = enrollment.WriteOrigin("-", "session-alice", "human:alice", "asserted")


def _account(n: int) -> enrollment.AccountKey:
    return enrollment.AccountKey("example-org", "team", "alice", UUID(int=1), "a" * 64, UUID(int=n))


class _Sweep:
    """The pass with its rows, routes and cleanup replaced."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: int) -> None:
        self.rows = [(_account(n), _ORIGIN) for n in range(2, 2 + rows)]
        self.limits: list[int] = []
        self.undone: list[tuple[enrollment.AccountKey, float, enrollment.WriteOrigin]] = []
        self.routes: object | None = object()
        monkeypatch.setattr(credentials.enrollment, "expired_links", self._expired)
        monkeypatch.setattr(credentials, "delete_unlinked", self._undo)
        monkeypatch.setattr(credentials, "current_routes", lambda: self.routes)
        monkeypatch.setattr(credentials.settings, "knowledge_source_worker_routes_file", "")

    async def _expired(self, *, limit: int) -> list[Any]:
        self.limits.append(limit)
        return self.rows

    async def _undo(
        self, account: enrollment.AccountKey, until: float, origin: enrollment.WriteOrigin
    ) -> None:
        self.undone.append((account, until - asyncio.get_running_loop().time(), origin))


@pytest.mark.asyncio
async def test_a_pass_undoes_each_expired_link_with_a_bound_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep = _Sweep(monkeypatch, rows=3)
    assert await credentials.undo_expired_links() == 3
    assert sweep.limits == [32]
    assert [(account, origin) for account, _left, origin in sweep.undone] == sweep.rows
    # Each row's worker is asked for 3 seconds from the row's own start.
    assert all(2.5 < left <= 3.0 for _account, left, _origin in sweep.undone)


@pytest.mark.asyncio
async def test_a_pass_with_no_expired_link_never_asks_for_the_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep = _Sweep(monkeypatch, rows=0)
    sweep.routes = None
    monkeypatch.setattr(
        credentials.settings, "knowledge_source_worker_routes_file", "/etc/loom/routes.json"
    )
    assert await credentials.undo_expired_links() == 0
    assert sweep.undone == []


@pytest.mark.asyncio
async def test_a_pass_with_routes_configured_and_not_loaded_undoes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep = _Sweep(monkeypatch, rows=2)
    sweep.routes = None
    monkeypatch.setattr(
        credentials.settings, "knowledge_source_worker_routes_file", "/etc/loom/routes.json"
    )
    with pytest.raises(OverloadedError, match="worker-credential cleanup is incomplete; retry"):
        await credentials.undo_expired_links()
    assert sweep.undone == []
    # A deployment with no routes file has nobody to ask: each row is still undone.
    monkeypatch.setattr(credentials.settings, "knowledge_source_worker_routes_file", "")
    assert await credentials.undo_expired_links() == 2
    assert [account for account, _left, _origin in sweep.undone] == [_account(2), _account(3)]


@pytest.mark.asyncio
async def test_a_stopped_pass_undoes_no_further_link(monkeypatch: pytest.MonkeyPatch) -> None:
    sweep = _Sweep(monkeypatch, rows=3)

    def stop_after_the_first() -> None:
        if sweep.undone:
            raise pass_context.PassStopped

    monkeypatch.setattr(credentials.pass_context, "check_stop", stop_after_the_first)
    with pytest.raises(pass_context.PassStopped):
        await credentials.undo_expired_links()
    assert [account for account, _left, _origin in sweep.undone] == [_account(2)]


def test_the_registry_row_runs_the_pass_under_the_postgres_authority_alone() -> None:
    from server.knowledge.workers import worker_account_links

    (row,) = (w for w in registry._WORKERS if w.name == worker_account_links.WORKER)
    assert row.module == worker_account_links.__name__
    assert (row.enabled, row.interval, row.runs_under) == (None, 60, "postgres")
    assert worker_account_links.WORKER in registry.ORG_FREE_WORKERS
