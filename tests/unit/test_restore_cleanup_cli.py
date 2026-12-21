"""`loom restore-cleanup` runs the worker-source step, then the connected-account and
crawl restore cleanup, names a refusal, an unreachable ClickHouse's address and the
authority to set, leaves a shutdown that did not complete to the line `loom` prints for
every command, and prints only the type of any other error."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import app, restore
from server.cli._ch import ClickHouseUnreachable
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


def test_a_clickhouse_it_cannot_reach_still_says_to_keep_the_deployment_stopped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused connect is an exit, not an Exception: the command still names the
    address it tried and that the restored authority is still there."""

    def unreachable(run: Any, *, org_free: Any) -> int:
        raise ClickHouseUnreachable("  ✗ could not connect to ClickHouse at ch:8123 (refused)")

    monkeypatch.setattr(restore, "run_connected", unreachable)
    assert app.main(["restore-cleanup", "--apply"]) == 1
    err = capsys.readouterr().err
    assert "restore cleanup failed: could not connect to ClickHouse at ch:8123" in err
    assert "keep the deployment stopped" in err


def test_a_store_for_another_authority_names_the_setting_and_keeps_the_deployment_stopped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A shell set up for another memory authority reaches no store and cleans nothing:
    the line says which setting to change, as every other command does, and that the
    restored authority is still there."""
    from server.core.pg import AuthorityMismatch

    def mismatched(run: Any, *, org_free: Any) -> int:
        raise AuthorityMismatch("set LOOM_STORAGE_AUTHORITY to match")

    monkeypatch.setattr(restore, "run_connected", mismatched)
    assert app.main(["restore-cleanup", "--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "restore check failed: set LOOM_STORAGE_AUTHORITY to match" in err
    assert "keep the deployment stopped" in err


def test_an_upgrade_step_not_yet_passed_names_the_command_that_runs_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A connected account's claims are read under Postgres only once the upgrade's
    one-time step copied them: the line names the command that runs it."""
    from server.core.mode_steps import StepOpen

    def step_open(run: Any, *, org_free: Any) -> int:
        raise StepOpen("table_copied:oauth_signin_state")

    monkeypatch.setattr(restore, "run_connected", step_open)
    assert app.main(["restore-cleanup", "--apply"]) == 1
    err = capsys.readouterr().err
    assert "restore cleanup failed: the upgrade's one-time step table_copied:" in err
    assert "run `loom migrate`" in err and "keep the deployment stopped" in err
    assert "start a server" not in err  # a restore keeps every server stopped


def test_a_cleanup_whose_shutdown_did_not_complete_says_so_and_not_that_it_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The cleanup ran and said so: a shutdown that did not complete afterwards is the
    one line `loom` prints for any command's, with its remedy, never a failed cleanup."""
    from server.core.retirement import UNFINISHED

    def unfinished(run: Any, *, org_free: Any) -> int:
        error = RuntimeError("buffers not flushed")
        error.add_note(UNFINISHED)
        raise error

    monkeypatch.setattr(restore, "run_connected", unfinished)
    assert app.main(["restore-cleanup", "--apply"]) == 1
    err = capsys.readouterr().err
    assert "the command returned, but its shutdown did not complete" in err
    assert "a provider change waits for participant" in err
    assert "keep the deployment stopped" not in err
