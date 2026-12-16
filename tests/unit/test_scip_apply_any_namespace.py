"""The apply worker serves every namespace holding a complete
pending batch, not only the registry's, in one statement."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.code.workers import scip_apply as w
from tests.unit.scip_apply_fakes import FakeApplyRepo, pending_batch


def _patch(monkeypatch, repo, *, apply=None) -> None:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    import server.code.app.index.scip_delta as sd

    async def fake_apply(repo_, org, ns, delta, **_):
        return SimpleNamespace(files=3, symbols_new=2, edges_new=1)

    monkeypatch.setattr(sd, "apply_delta", apply or fake_apply)


@pytest.mark.asyncio
async def test_an_unregistered_namespaces_batch_is_applied_from_one_poll(monkeypatch):
    repo = FakeApplyRepo([pending_batch("code-oss-fastapi", "b1")])
    _patch(monkeypatch, repo)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert repo.polls == [{"per_namespace": 3, "refused": []}], "one statement for every namespace"
    assert repo.upserts == [("code-oss-fastapi", "b1", "applied")]
    assert repo.states and repo.states[0][:2] == ("code-oss-fastapi", "scip_commit_py")
    assert result.batches_applied == 1 and result.files == 3


@pytest.mark.asyncio
async def test_a_failed_failure_mark_does_not_stop_the_next_batch(monkeypatch):
    repo = FakeApplyRepo([pending_batch("ns-a", "bad"), pending_batch("ns-b", "good")])
    repo.fail_mark = {"bad"}

    async def apply(repo_, org, ns, delta, **_):
        if ns == "ns-a":
            raise ValueError("corrupt delta")
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    _patch(monkeypatch, repo, apply=apply)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert repo.upserts == [("ns-b", "good", "applied")]
    assert result.batches_failed == 1 and result.batches_applied == 1


def test_the_poll_caps_batches_per_namespace_in_the_statement() -> None:
    import inspect

    from server.code.store.index.scip_staging import ScipStagingMixin

    src = inspect.getsource(ScipStagingMixin.pending_scip_batches)
    assert "LIMIT {per_ns:UInt32} BY b.org, b.namespace" in src
    assert "parts.org = b.org AND parts.namespace = b.namespace" in src
