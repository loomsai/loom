"""`loom restore-cleanup` runs the worker-source step, then the connected-account and
crawl restore cleanup, names a refusal, and only the type of any other error."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import app, restore
from server.knowledge.domain.restore import RestoreRefused


@pytest.mark.parametrize("apply", [False, True])
def test_the_command_runs_the_cleanups_in_order_under_its_gate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    """The worker step first: it refuses a row it cannot verify before a native cleanup
    retires anything. It is told there is no second store."""
    from server.knowledge.app import connected_restore, crawl_restore, worker_restore

    runs: list[tuple[str, bool]] = []
    gates: list[Any] = []

    def recorder(name: str) -> Any:
        async def restore_all(*, apply: bool, ch: Any) -> None:
            runs.append((name, apply))

        return restore_all

    async def worker(restored: Any, *, apply: bool, ch: Any, say: Any) -> None:
        assert restored is None
        runs.append(("worker", apply))

    def connected(run: Any, *, org_free: Any) -> int:
        import asyncio

        gates.append(org_free)
        return asyncio.run(run(object()))

    monkeypatch.setattr(worker_restore, "restore_all", worker)
    monkeypatch.setattr(connected_restore, "restore_all", recorder("connected"))
    monkeypatch.setattr(crawl_restore, "restore_all", recorder("crawl"))
    monkeypatch.setattr(restore, "run_connected", connected)
    assert app.main(["restore-cleanup", *(["--apply"] if apply else [])]) == 0
    assert runs == [("worker", apply), ("connected", apply), ("crawl", apply)]
    assert [g.kind for g in gates] == ["write" if apply else "read"]
    captured = capsys.readouterr()
    assert ("cleanup completed" in captured.out) is apply
    # A dry run ends with the CLI's one dry-run line.
    assert ("dry run" in captured.err) is not apply and "dry run" not in captured.out


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            RestoreRefused(
                "the deployment holds source worker rows that name an owner, and this "
                "cleanup cannot tell whether that owner was deleted"
            ),
            True,
        ),
        (ValueError("a stored value: secret-marker"), False),
    ],
)
def test_the_command_names_a_refusal_and_only_the_type_of_another_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    shown: bool,
) -> None:
    def failing(run: Any, *, org_free: Any) -> int:
        raise error

    monkeypatch.setattr(restore, "run_connected", failing)
    assert app.main(["restore-cleanup", "--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "restore check failed" in err and "keep the deployment stopped" in err
    assert (str(error) in err) is shown
    # Any other error shows its type only: its message can quote a stored value.
    assert "secret-marker" not in err and (shown or "ValueError" in err)
