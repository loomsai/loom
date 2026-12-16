"""`loom code forget-tier`: an operator drops the failing tier-health records of a tier
nothing runs any more, through the record's own writer path (`tier_health.forget`),
after the tier's worker has stopped passing, and skips what a pass would skip."""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import code_scip
from server.cli.code_scip import FORGET_TIER_WORKER_RUNS_EXIT, _forget_tier
from server.code.app.index import entry_lock as entry_lock_mod
from server.code.app.index import erasing
from server.code.app.index import tier_health as recorder
from server.code.domain.index import tier_health
from server.core import org_registry, pg
from server.settings import settings
from server.workers import status_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl
from tests.unit.test_code_tier_metrics import _Cfg, _failing

# The registry's point read, which conftest's `org_registry_unread` replaces.
_READ_ROW = org_registry._read_row
# The real worker-status read, which the `run` fixture replaces.
_SUPERVISOR_PASSES = status_store.supervisor_passes


@pytest.fixture(autouse=True)
def _grades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_tier_failing_warn_passes", 3)
    monkeypatch.setattr(settings, "code_tier_failing_warn_hours", 3.0)
    monkeypatch.setattr(settings, "code_tier_failing_error_lag_commits", 100)


class _TierStore:
    """The code_index_state rows of the entries as (value, detail) per (org, ns, key),
    and the reads and writes made of them."""

    def __init__(self) -> None:
        self.state: dict[tuple[str, str, str], tuple[str, str]] = {}
        self.record_reads = 0
        self.reads: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str, str]] = []
        self.broken: set[tuple[str, str]] = set()  # entries whose write raises

    def put(self, org: str, ns: str, health: tier_health.TierHealth) -> None:
        key = tier_health.state_key(health.tier)
        self.state[(org, ns, key)] = (health.to_json(), health.kind)

    def value(self, org: str, ns: str, tier: str) -> tuple[str, str]:
        return self.state.get((org, ns, tier_health.state_key(tier)), ("", ""))

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads.append((org, ns))
        return self.state.get((org, ns, key), ("", ""))[0]

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        if (org, ns) in self.broken:
            raise RuntimeError("insert refused")
        self.writes.append((org, ns, key))
        self.state[(org, ns, key)] = (value, detail)

    async def tier_records(self, prefix: str) -> list[dict[str, Any]]:
        # as the statement reads them: a non-empty record, its value only when failing
        self.record_reads += 1
        out = []
        for (org, ns, key), (value, _) in self.state.items():
            if key.startswith(prefix) and value:
                failing = value if json.loads(value)["state"] == "failing" else ""
                tier = key.removeprefix(prefix)
                out.append({"org": org, "namespace": ns, "tier": tier, "failing": failing})
        return out

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> Any:
        return {p: {} for p in pairs}


class _Run:
    """What one `_forget_tier` call was given: the connect's declaration, the locks
    taken and the worker rows read."""

    def __init__(self) -> None:
        self.declared: dict[str, Any] = {}
        self.log: list[str] = []
        self.locked: list[tuple[str, str]] = []
        self.held: set[tuple[str, str]] = set()  # entries another pass holds
        self.lock_errors: dict[tuple[str, str], Exception] = {}
        self.erased: set[tuple[str, str]] = set()
        self.worker_rows: list[dict[str, Any]] = []


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> _Run:
    seen = _Run()

    async def _connect(ch: Any, **kwargs: Any) -> None:
        seen.declared = kwargs

    @contextlib.asynccontextmanager
    async def _lock(org: str, ns: str, *, wait: bool) -> AsyncIterator[Path]:
        assert wait is False
        if (org, ns) in seen.held:
            raise entry_lock_mod.EntryLockHeld(org, ns, "lock")
        if (org, ns) in seen.lock_errors:
            raise seen.lock_errors[(org, ns)]
        seen.locked.append((org, ns))
        seen.log.append(f"lock {ns}")
        try:
            yield Path("lock")
        finally:
            seen.log.append(f"unlock {ns}")

    async def _erased(org: str, ns: str) -> bool:
        seen.log.append(f"being_erased {ns}")
        return (org, ns) in seen.erased

    async def _passes(worker: str) -> list[dict[str, Any]]:
        return [r for r in seen.worker_rows if r["worker"] == worker]

    monkeypatch.setattr(code_scip, "connect_declared", _connect)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(entry_lock_mod, "entry_lock", _lock)
    monkeypatch.setattr(erasing, "being_erased", _erased)
    monkeypatch.setattr(status_store, "supervisor_passes", _passes)
    return seen


def _over(monkeypatch: pytest.MonkeyPatch, cfgs: list[_Cfg], store: _TierStore) -> None:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda ch=None: store)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: cfgs)
    monkeypatch.setattr("server.code.app.index.repo_registry.registry_read", lambda: True)

    async def _open(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(recorder, "_restricted", _open)


def _args(tier: str, org: str | None = None, namespace: str | None = None) -> argparse.Namespace:
    return argparse.Namespace(tier=tier, org=org, namespace=namespace)


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def _worker_row(worker: str, seconds_ago: float) -> dict[str, Any]:
    """A `status_store.supervisor_passes` row of `worker`, which the fake filters on."""
    return {
        "worker": worker,
        "instance_label": "workers-0",
        "finished": _ago(seconds_ago),
        "interval_s": 600.0,
        "deadline_s": 1800.0,
    }


def _problems() -> list[tuple[str, str]]:
    rows = recorder.problem_rows()
    assert rows is not None
    return sorted((r["namespace"], r["tier"]) for r in rows)


@pytest.mark.asyncio
async def test_forget_tier_drops_the_failing_records_and_the_problem_goes(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o1", "b"), _Cfg("o2", "c"), _Cfg("o2", "d")]
    store.put("o1", "a", _failing("disk", tier="go"))
    store.put("o1", "b", _failing("cmake", tier="go"))
    store.put("o2", "c", tier_health.recovered("go", datetime.now(UTC)))
    store.put("o2", "d", _failing("disk", tier="python"))
    _over(monkeypatch, cfgs, store)
    await recorder.refresh_failing()
    assert _problems() == [("a", "go"), ("b", "go"), ("d", "python")]
    ok_go, python = store.value("o2", "c", "go"), store.value("o2", "d", "python")

    assert await _forget_tier(_args("go")) == 0

    assert store.value("o1", "a", "go") == ("", "not run")
    assert store.value("o1", "b", "go") == ("", "not run")
    assert store.value("o2", "c", "go") == ok_go
    assert store.value("o2", "d", "python") == python
    out = capsys.readouterr().out
    assert "o1 a\n" in out and "o1 b\n" in out
    assert "forget-tier go: 2 dropped, 0 failed, 0 skipped" in out
    await recorder.refresh_failing()
    assert _problems() == [("d", "python")]


@pytest.mark.asyncio
async def test_forget_tier_reads_the_records_once_and_touches_only_failing_entries(
    monkeypatch: pytest.MonkeyPatch, run: _Run
) -> None:
    store = _TierStore()
    cfgs = [_Cfg(f"o{i % 20}", f"e{i}") for i in range(200)]
    for c in cfgs[2:]:
        store.put(c.org, c.namespace, tier_health.recovered("go", datetime.now(UTC)))
    for c in cfgs[:2]:
        store.put(c.org, c.namespace, _failing("disk", tier="go"))
    _over(monkeypatch, cfgs, store)

    assert await _forget_tier(_args("go")) == 0

    failing = [(c.org, c.namespace) for c in cfgs[:2]]
    assert store.record_reads == 1
    assert sorted(store.reads) == failing
    assert sorted((o, n) for o, n, _ in store.writes) == failing
    assert sorted(run.locked) == failing


@pytest.mark.asyncio
async def test_forget_tier_with_org_and_namespace_drops_only_that_entry(
    monkeypatch: pytest.MonkeyPatch, run: _Run
) -> None:
    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o1", "b"), _Cfg("o2", "a")]
    for c in cfgs:
        store.put(c.org, c.namespace, _failing("disk", tier="go"))
    _over(monkeypatch, cfgs, store)

    assert await _forget_tier(_args("go", org="o1", namespace="a")) == 0
    assert run.declared == {"orgs": ("o1",)}
    assert [(o, n) for o, n, _ in store.writes] == [("o1", "a")]

    assert await _forget_tier(_args("go")) == 0
    free = run.declared["org_free"]
    assert free.kind == "write"
    assert sorted((o, n) for o, n, _ in store.writes) == [("o1", "a"), ("o1", "b"), ("o2", "a")]


@pytest.mark.asyncio
async def test_forget_tier_touches_only_configured_entries(
    monkeypatch: pytest.MonkeyPatch, run: _Run
) -> None:
    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o2", "a"), _Cfg("o2", "b")]
    for c in cfgs:
        store.put(c.org, c.namespace, _failing("disk", tier="go"))
    store.put("o3", "gone", _failing("disk", tier="go"))  # a removed entry's record
    gone = store.value("o3", "gone", "go")
    _over(monkeypatch, cfgs, store)

    assert await _forget_tier(_args("go", namespace="a")) == 0
    assert run.declared["org_free"].kind == "write"
    assert sorted((o, n) for o, n, _ in store.writes) == [("o1", "a"), ("o2", "a")]

    assert await _forget_tier(_args("go")) == 0
    assert store.value("o3", "gone", "go") == gone
    assert ("o3", "gone") not in run.locked


@pytest.mark.asyncio
async def test_forget_tier_refuses_an_unconfigured_entry_before_declaring_its_org(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _TierStore()
    store.put("o1", "a", _failing("disk", tier="go"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)

    assert await _forget_tier(_args("go", org="typo")) == 2
    assert await _forget_tier(_args("go", org="o1", namespace="typo")) == 2
    assert await _forget_tier(_args("go", namespace="typo")) == 2
    assert run.declared == {}  # no org declared, so a `recording` cell records none
    assert "no configured entry" in capsys.readouterr().err
    assert store.writes == [] and store.record_reads == 0


def _registry_rows(monkeypatch: pytest.MonkeyPatch, states: dict[str, str | None]) -> list[str]:
    """`pg.fetchrow` answering the registry's point read (`_ROW`) for each org; the orgs
    asked, in order."""
    asked: list[str] = []

    async def _fetchrow(sql: str, org: str) -> dict[str, Any]:
        assert sql == org_registry._ROW
        asked.append(org)
        return {"state": states[org], "required": True}

    monkeypatch.setattr(pg, "fetchrow", _fetchrow)
    monkeypatch.setattr(org_registry, "_read_row", _READ_ROW)
    return asked


@pytest.mark.asyncio
async def test_forget_tier_skips_what_a_pass_skips(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o1", "b"), _Cfg("o1", "c"), _Cfg("o2", "d"), _Cfg("o3", "e")]
    for c in cfgs:
        store.put(c.org, c.namespace, _failing("disk", tier="go"))
    _over(monkeypatch, cfgs, store)
    monkeypatch.setattr(settings, "cell", "cell-a")
    monkeypatch.setattr(org_registry, "_holds", False)
    monkeypatch.setattr(org_registry, "_loaded", False)
    # o2 suspended; o3 has no live row while the registry is required
    asked = _registry_rows(monkeypatch, {"o1": "active", "o2": "suspended", "o3": None})
    run.erased.add(("o1", "b"))
    run.held.add(("o1", "c"))

    assert await _forget_tier(_args("go")) == 1

    assert [(o, n) for o, n, _ in store.writes] == [("o1", "a")]
    assert sorted(asked) == ["o1", "o2", "o3"]  # one point read per org, not per entry
    err = capsys.readouterr().err
    assert "o2 d: skipped: org not taking work" in err
    assert "o3 e: skipped: org not taking work" in err
    assert "o1 b: skipped: being erased" in err and "o1 c: skipped: entry lock held" in err


@pytest.mark.asyncio
async def test_forget_tier_writes_nothing_when_the_registry_is_unread(
    monkeypatch: pytest.MonkeyPatch, run: _Run
) -> None:
    from server.core.errors import BackendUnavailableError

    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o2", "b")]
    for c in cfgs:
        store.put(c.org, c.namespace, _failing("disk", tier="go"))
    _over(monkeypatch, cfgs, store)
    monkeypatch.setattr(settings, "cell", "cell-a")
    monkeypatch.setattr(org_registry, "_holds", False)
    monkeypatch.setattr(org_registry, "_loaded", False)

    async def _down(sql: str, org: str) -> Any:
        raise ConnectionError("no answer")

    monkeypatch.setattr(pg, "fetchrow", _down)
    monkeypatch.setattr(org_registry, "_read_row", _READ_ROW)
    with pytest.raises(BackendUnavailableError):
        await _forget_tier(_args("go"))
    assert store.writes == [] and run.locked == []


@pytest.mark.asyncio
async def test_forget_tier_off_a_cell_reads_no_registry(
    monkeypatch: pytest.MonkeyPatch, run: _Run
) -> None:
    store = _TierStore()
    store.put("o1", "a", _failing("disk", tier="go"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)
    monkeypatch.setattr(settings, "cell", "")
    asked = _registry_rows(monkeypatch, {})

    assert await _forget_tier(_args("go")) == 0
    assert asked == [] and len(store.writes) == 1


@pytest.mark.asyncio
async def test_forget_tier_checks_erasure_under_the_entry_lock(
    monkeypatch: pytest.MonkeyPatch, run: _Run
) -> None:
    store = _TierStore()
    store.put("o1", "a", _failing("disk", tier="ingest"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)
    written = store.set_state

    async def _set(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        run.log.append(f"set_state {ns}")
        await written(org, ns, key, value, detail)

    monkeypatch.setattr(store, "set_state", _set)

    assert await _forget_tier(_args("ingest")) == 0
    assert run.log == ["lock a", "being_erased a", "set_state a", "unlock a"]


@pytest.mark.asyncio
async def test_forget_tier_counts_a_lock_error_as_failed(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o1", "b"), _Cfg("o1", "c")]
    for c in cfgs:
        store.put(c.org, c.namespace, _failing("disk", tier="clang"))
    _over(monkeypatch, cfgs, store)
    run.lock_errors[("o1", "a")] = entry_lock_mod.EntryLockUnavailable("keeper down")
    run.lock_errors[("o1", "b")] = PermissionError(13, "Permission denied", "/var/lock/x")

    assert await _forget_tier(_args("clang")) == 1

    assert [(o, n) for o, n, _ in store.writes] == [("o1", "c")]
    captured = capsys.readouterr()
    assert "o1 a: failed: EntryLockUnavailable: keeper down" in captured.err
    assert "o1 b: failed: PermissionError" in captured.err
    assert "forget-tier clang: 1 dropped, 2 failed, 0 skipped" in captured.out


@pytest.mark.asyncio
async def test_forget_tier_survives_an_unusable_lock_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real `entry_lock`: its lock file cannot be made, before any lease is asked."""
    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o1", "b")]
    for c in cfgs:
        store.put(c.org, c.namespace, _failing("disk", tier="go"))
    _over(monkeypatch, cfgs, store)
    monkeypatch.setattr(code_scip, "connect_declared", _no_connect)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(status_store, "supervisor_passes", _no_rows)
    monkeypatch.setattr(erasing, "being_erased", _not_erased)
    # a lock dir under a regular file: makedirs fails whatever the test's uid
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "file" / "locks"))

    assert await _forget_tier(_args("go")) == 1

    assert store.writes == []
    captured = capsys.readouterr()
    assert captured.err.count(": failed: ") == 2
    assert "forget-tier go: 0 dropped, 2 failed, 0 skipped" in captured.out


async def _no_connect(ch: Any, **kwargs: Any) -> None:
    return None


async def _no_rows(worker: str) -> list[dict[str, Any]]:
    return []


async def _not_erased(org: str, ns: str) -> bool:
    return False


@pytest.mark.asyncio
async def test_forget_tier_refuses_while_the_tiers_worker_passed_recently(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _TierStore()
    store.put("o1", "a", _failing("disk", tier="go"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)
    run.worker_rows = [_worker_row("code_scip_go_delta", 60)]

    assert await _forget_tier(_args("go")) == FORGET_TIER_WORKER_RUNS_EXIT == 4
    err = capsys.readouterr().err
    assert "code_scip_go_delta passed at" in err and "on workers-0" in err
    assert "rerun after" in err
    assert store.writes == [] and store.record_reads == 0

    run.worker_rows = [_worker_row("code_scip_go_delta", 2 * (600 + 1800) + 60)]
    assert await _forget_tier(_args("go")) == 0
    assert len(store.writes) == 1


def _status_rows(*rows: tuple[str, str, int]) -> str:
    """An insert of finished worker_status passes: (worker, trigger, seconds ago), each on
    the workers pod's instance label, with the code_ingest worker's interval and deadline
    on a supervisor row and none on a manual one, as `record_manual_pass` writes it."""
    values = ", ".join(
        f"('{w}', '{t}', {ago}, {0 if t == 'manual' else 120}, {0 if t == 'manual' else 900})"
        for w, t, ago in rows
    )
    return (
        "INSERT INTO loom.worker_status (pass_id, worker, instance_label, pass_started, "
        "pass_finished, status, trigger, interval_s, deadline_s, version) "
        "SELECT generateUUIDv4(), w, 'workers-0', now64(3) - toIntervalSecond(a + 5), "
        "now64(3) - toIntervalSecond(a), 'ok', t, i, d, toUInt64(1e9) - a "
        f"FROM values('w String, t String, a UInt32, i Float32, d Float32', {values})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_forget_tier_reads_supervisor_passes_past_a_newer_manual_one(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    """A manual pass in the workers pod carries its instance label: a supervisor pass
    before it still refuses, and a manual pass alone does not."""
    store = _TierStore()
    store.put("o1", "a", _failing("disk", tier="ingest"))
    store.put("o1", "a", _failing("disk", tier="clang"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)
    ch = LocalCH(
        ddl("worker_status"),
        # a backfill after the supervisor's pass; a scip-delta run by hand
        _status_rows(("code_ingest", "interval", 120), ("code_ingest", "manual", 30)),
        _status_rows(("code_scip_delta", "manual", 60)),
    )
    monkeypatch.setattr(
        status_store, "supervisor_passes", functools.partial(_SUPERVISOR_PASSES, ch=ch)
    )

    assert await _forget_tier(_args("ingest")) == FORGET_TIER_WORKER_RUNS_EXIT
    assert "code_ingest passed at" in capsys.readouterr().err
    assert await _forget_tier(_args("clang")) == 0
    assert store.writes == [("o1", "a", "tier_health:clang")]


@pytest.mark.asyncio
async def test_forget_tier_refuses_when_worker_state_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _TierStore()
    store.put("o1", "a", _failing("disk", tier="go"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)

    async def _unread(worker: str) -> list[dict[str, Any]]:
        raise ConnectionError("no answer")

    monkeypatch.setattr(status_store, "supervisor_passes", _unread)
    assert await _forget_tier(_args("go")) == 1
    assert "worker state not read" in capsys.readouterr().err
    assert store.writes == []


@pytest.mark.asyncio
async def test_forget_tier_reports_a_failed_drop(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _TierStore()
    cfgs = [_Cfg("o1", "a"), _Cfg("o1", "b")]
    for c in cfgs:
        store.put(c.org, c.namespace, _failing("disk", tier="go"))
    _over(monkeypatch, cfgs, store)
    store.broken.add(("o1", "a"))

    assert await _forget_tier(_args("go")) == 1

    assert [(o, n) for o, n, _ in store.writes] == [("o1", "b")]
    captured = capsys.readouterr()
    assert "o1 a: failed: " in captured.err
    assert "o1 b\n" in captured.out and "o1 a\n" not in captured.out
    assert "forget-tier go: 1 dropped, 1 failed, 0 skipped" in captured.out


@pytest.mark.asyncio
async def test_forget_tier_under_lite(
    monkeypatch: pytest.MonkeyPatch, run: _Run, capsys: pytest.CaptureFixture[str]
) -> None:
    """Loom Lite runs it with the server stopped: no worker passes while it runs, so a
    worker the configuration no longer enables never holds it back, and one it still
    enables refuses at once, since the server's next start writes the record again."""
    store = _TierStore()
    store.put("o1", "a", _failing("network", tier="fetch"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(settings, "code_ingest_enabled", True)
    asked = _registry_rows(monkeypatch, {})
    # a row from before the switch-off is never read under chDB
    run.worker_rows = [_worker_row("code_ingest", 60)]

    assert await _forget_tier(_args("fetch")) == FORGET_TIER_WORKER_RUNS_EXIT
    assert "code_ingest is enabled" in capsys.readouterr().err
    assert store.writes == []

    monkeypatch.setattr(settings, "code_ingest_enabled", False)
    assert await _forget_tier(_args("fetch")) == 0
    assert store.value("o1", "a", "fetch") == ("", "not run")
    assert asked == []
    # `switched_off_tiers` still hides a switched-off compiler tier on Lite
    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", False)
    assert "go" in recorder.switched_off_tiers()


@pytest.mark.asyncio
async def test_forget_tier_on_a_cell_refuses_when_its_state_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import _ch
    from server.cli._ch import OrgNotHeld
    from server.core import pg_profile

    store = _TierStore()
    store.put("o1", "a", _failing("disk", tier="go"))
    _over(monkeypatch, [_Cfg("o1", "a")], store)

    class _CH:
        connected = True

    async def _configured(ch: Any) -> None:
        return None

    async def _unread() -> tuple[str, str]:
        raise ConnectionError("no answer")

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(pg_profile, "check_configured", _configured)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "cell", "cell-a")
    monkeypatch.setattr(org_registry, "_holds", False)
    monkeypatch.setattr(org_registry, "_loaded", False)
    monkeypatch.setattr(_ch, "_read_state", _unread)
    monkeypatch.setattr(status_store, "supervisor_passes", _no_rows)
    monkeypatch.setattr(erasing, "being_erased", _not_erased)

    @contextlib.asynccontextmanager
    async def _lock(org: str, ns: str, *, wait: bool) -> AsyncIterator[Path]:
        yield Path("lock")

    monkeypatch.setattr(entry_lock_mod, "entry_lock", _lock)

    with pytest.raises(OrgNotHeld):
        await _forget_tier(_args("go"))
    assert store.writes == []

    async def _own() -> tuple[str, str]:
        return "enforced", "cell-a"

    monkeypatch.setattr(_ch, "_read_state", _own)
    _registry_rows(monkeypatch, {"o1": "active"})
    assert await _forget_tier(_args("go")) == 0
    assert store.writes == [("o1", "a", "tier_health:go")]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_forget_tier_round_trips_through_clickhouse_local(
    monkeypatch: pytest.MonkeyPatch, run: _Run, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.code.store.index import CodeRepo

    kept = KeptCH(tmp_path, ddl("code_index_state"))
    ok = tier_health.recovered("go", datetime.now(UTC)).to_json()
    bad = _failing("disk", tier="go").to_json()
    for ns, value in (("a", bad), ("b", ok)):
        await kept.insert(
            "loom.code_index_state",
            [{"org": "o", "namespace": ns, "state_key": "tier_health:go", "state_value": value}],
        )
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda ch=None: CodeRepo(kept))
    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos", lambda: [_Cfg("o", "a"), _Cfg("o", "b")]
    )

    assert await _forget_tier(_args("go")) == 0

    assert "forget-tier go: 1 dropped, 0 failed, 0 skipped" in capsys.readouterr().out
    got = await CodeRepo(kept).tier_records(tier_health.STATE_PREFIX)
    assert [(r["namespace"], r["tier"], r["failing"]) for r in got] == [("b", "go", "")]
