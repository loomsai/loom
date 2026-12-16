"""`loom doctor`'s `cell_payload_clearing` line: the Postgres a cell clears payloads on, and
the backup interval and horizon the workers clear with (`server/cli/doctor_cell.py`)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.cli import doctor_cell
from server.core import cell, pg, pg_profile, settings_overrides
from server.core import runtime_overrides as ro
from server.settings import settings

ON = {
    "horizon": 2940,
    "configured": 2940,
    "horizon_setting": 0,
    "horizon_source": "default",
    "interval": 1440,
    "interval_source": "settings_file",
}
ONE_GB_KB = 1024 * 1024


def test_postgres_17_with_1gb_passes_and_names_the_horizon_and_the_backups() -> None:
    grade, detail = doctor_cell._clearing_grade(170000, ONE_GB_KB, **ON)
    assert grade == "PASS"
    assert detail.startswith("on: Postgres 17, autovacuum_work_mem 1024 MB; ")
    assert (
        "horizon 2940 minutes (twice the interval plus 60) at "
        "LOOM_CH_BACKUP_INTERVAL_MINUTES 1440 (settings_file)" in detail
    )
    assert "keep its last two backups" in detail


def test_postgres_16_warns_of_the_second_index_pass() -> None:
    grade, detail = doctor_cell._clearing_grade(160004, ONE_GB_KB, **ON)
    assert grade == "WARN"
    assert detail.startswith("Postgres 16: below 17 a vacuum holds at most 1 GB")
    assert "two index passes over five btrees" in detail
    assert "upgrade the service or set pg_payload_clear_enabled false" in detail


def test_a_small_vacuum_memory_warns_with_its_size() -> None:
    grade, detail = doctor_cell._clearing_grade(180001, 65536, **ON)
    assert grade == "WARN"
    assert detail == "autovacuum_work_mem is 64 MB: set 1GB on the Postgres service"


def test_an_unset_autovacuum_work_mem_warns() -> None:
    """At -1 autovacuum takes the server's maintenance_work_mem, which a role setting or
    the DSN may hide from the doctor's session, so the doctor does not read it."""
    assert "maintenance_work_mem" not in doctor_cell._VACUUM_MEMORY
    grade, detail = doctor_cell._clearing_grade(180001, -1, **ON)
    assert (grade, detail) == (
        "WARN",
        "autovacuum_work_mem is unset (-1): set 1GB on the Postgres service",
    )


def test_both_preconditions_missed_are_one_warn() -> None:
    grade, detail = doctor_cell._clearing_grade(160004, 65536, **ON)
    assert grade == "WARN"
    first, second = detail.split("pg_payload_clear_enabled false; ")
    assert first.startswith("Postgres 16") and second.startswith("autovacuum_work_mem is 64 MB")


class _Conn:
    def __init__(self, autovacuum_kb: int) -> None:
        self.row = {"version": 170004, "autovacuum_kb": autovacuum_kb}

    async def fetchrow(self, _sql: str) -> dict[str, int]:
        return self.row


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Clearing on under the Postgres authority, the stored overrides in `rows` (as
    `ro.load` reads them) and the Postgres session the line opens."""
    state: dict[str, Any] = {"rows": {}, "loads": 0, "sessions": 0, "conn": _Conn(ONE_GB_KB)}

    async def load(*, ch: Any = None) -> ro.Snapshot:
        state["loads"] += 1
        return {settings_overrides.KIND: dict(state["rows"])}

    @asynccontextmanager
    async def dedicated(**_kw: Any) -> Any:
        state["sessions"] += 1
        yield state["conn"]

    monkeypatch.setattr(ro, "load", load)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    for name, fresh in (("_applied", {}), ("_started_with", {}), ("_derived", set())):
        monkeypatch.setattr(settings_overrides, name, fresh)
    monkeypatch.setattr(settings_overrides, "_adopted", False)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_payload_clear_enabled", True)
    monkeypatch.setattr(settings, "ch_backup_interval_minutes", 1440)
    monkeypatch.setattr(settings, "pg_payload_restore_horizon_minutes", 0)
    yield state
    settings_overrides.adopt({})  # restores the values the overrides replaced


async def test_clearing_off_reads_neither_store(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "pg_payload_clear_enabled", False)
    assert await doctor_cell._clearing_reads(None) == (
        "PASS",
        "off: the journal keeps every payload",
    )
    assert (stores["loads"], stores["sessions"]) == (0, 0)


async def test_the_vacuum_memory_read_is_graded(stores: dict[str, Any]) -> None:
    stores["conn"] = _Conn(-1)
    grade, detail = await doctor_cell._clearing_reads(None)
    assert grade == "WARN" and detail.startswith("autovacuum_work_mem is unset"), detail


async def test_a_stored_interval_is_the_one_graded(stores: dict[str, Any]) -> None:
    stores["rows"] = {("ch_backup_interval_minutes",): 720}
    grade, detail = await doctor_cell._clearing_reads(None)
    assert grade == "PASS", detail
    assert (
        "horizon 1500 minutes (twice the interval plus 60) at "
        "LOOM_CH_BACKUP_INTERVAL_MINUTES 720 (override)" in detail
    )


async def test_a_stored_horizon_names_its_source(stores: dict[str, Any]) -> None:
    stores["rows"] = {("pg_payload_restore_horizon_minutes",): 1500}
    _grade, detail = await doctor_cell._clearing_reads(None)
    assert (
        "horizon 1500 minutes (override) at LOOM_CH_BACKUP_INTERVAL_MINUTES 1440 (default)"
        in detail
    )


async def test_a_horizon_below_its_floor_names_the_value_it_was_raised_from(
    stores: dict[str, Any],
) -> None:
    stores["rows"] = {("pg_payload_restore_horizon_minutes",): 600}
    _grade, detail = await doctor_cell._clearing_reads(None)
    assert "horizon 1500 minutes (override, raised from 600)" in detail


async def test_an_unread_override_opens_no_postgres_session(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(*, ch: Any = None) -> ro.Snapshot:
        raise OSError("ClickHouse did not answer")

    monkeypatch.setattr(ro, "load", unread)

    async def before(_ch: Any) -> str:
        return ""

    _fake_cell(monkeypatch, before)
    lines = {n: (g, d) for n, g, d in await doctor_cell._checks(None)}
    assert lines["cell_payload_clearing"] == (
        "WARN",
        "not read: OSError: ClickHouse did not answer",
    )
    assert stores["sessions"] == 0


def _fake_cell(monkeypatch: pytest.MonkeyPatch, before: Any) -> None:
    """The fakes of the other cell lines (tests/unit/test_cell_attach.py)."""

    async def marked() -> tuple[str, tuple[bool, str], bool, list[Any]]:
        return "enforced", (True, "first"), True, []

    async def unmarked() -> bool:
        return False

    async def writer_reads(_roles: Any) -> list[tuple[str, str, str]]:
        return [
            ("cell_tenancy_privilege", "PASS", "none"),
            ("cell_unchecked_writers", "PASS", "none"),
        ]

    async def registry(_ch: Any) -> list[tuple[str, str, str]]:
        return [("org_registry", "PASS", "read")]

    monkeypatch.setattr(doctor_cell, "_deployment_check", before)
    monkeypatch.setattr(doctor_cell, "_marked_session", marked)
    monkeypatch.setattr(doctor_cell, "_unmarked_session", unmarked)
    monkeypatch.setattr(doctor_cell, "_writer_reads", writer_reads)
    monkeypatch.setattr(doctor_cell, "_registry_reads", registry)


async def test_the_line_follows_the_writer_lines(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def before(_ch: Any) -> str:
        return ""

    _fake_cell(monkeypatch, before)
    names = [n for n, _g, _d in await doctor_cell._checks(None)]
    at = names.index("cell_unchecked_writers")
    assert names[at + 1] == "cell_payload_clearing"


async def test_an_unread_line_leaves_the_others(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def before(_ch: Any) -> str:
        return ""

    async def unread(_ch: Any) -> tuple[str, str]:
        raise OSError("the catalog read failed")

    _fake_cell(monkeypatch, before)
    monkeypatch.setattr(doctor_cell, "_clearing_reads", unread)
    lines = {n: (g, d) for n, g, d in await doctor_cell._checks(None)}
    assert lines["cell_payload_clearing"] == ("WARN", "not read: OSError: the catalog read failed")
    assert lines["cell_unchecked_writers"] == ("PASS", "none")
    assert lines["org_registry"] == ("PASS", "read")


async def test_a_refused_deployment_check_lists_no_clearing_line(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(_ch: Any) -> str:
        raise doctor_cell._Refused("another deployment")

    _fake_cell(monkeypatch, refused)
    names = [n for n, _g, _d in await doctor_cell._checks(None)]
    assert "cell_deployment" in names and "cell_payload_clearing" not in names


@pytest.mark.parametrize("dsn", ["", "postgresql://cell/x"], ids=["no dsn", "pre-copy dsn"])
async def test_the_clickhouse_authority_refuses_the_cell_checks_before_any_read(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch, dsn: str
) -> None:
    """The boot refuses LOOM_CELL under the ClickHouse authority, and so does the doctor:
    a Postgres a pre-copy bound to ClickHouse's deployment id would pass the deployment
    check, and the clearing line would grade a journal no worker clears."""
    calls = 0

    async def recorded(_ch: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"authority": "clickhouse", "deployment_id": "d", "epoch": 1}

    monkeypatch.setattr(pg_profile, "recorded_authority", recorded)
    monkeypatch.setattr(pg, "expect_deployment", lambda _expected: None)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "pg_dsn", dsn)
    lines = await doctor_cell._checks(None)
    assert lines[0] == (
        "cell_deployment",
        "FAIL",
        "deployment check refused: " + cell.NEEDS_POSTGRES,
    )
    assert "cell_payload_clearing" not in [n for n, _g, _d in lines]
    assert calls == 0
    assert (stores["loads"], stores["sessions"]) == (0, 0)
