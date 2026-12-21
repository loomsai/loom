"""A fake live ClickHouse target for the checklist: each check statement answered as a
well configured read-only user answers it, with a knob per item to misconfigure it.

Install it with `monkeypatch.setattr(remote_clickhouse, "query", target.query)`; every
statement is recorded with the settings it was sent with.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from clickhouse_connect.driver.exceptions import DatabaseError

from server.live.domain import checks
from server.live.store import remote_clickhouse as remote

READONLY_CODE = 164
UNKNOWN_TABLE_CODE = 60


def failure(code: int) -> DatabaseError:
    """A server error carrying `code`, as the driver raises one."""
    return DatabaseError(f"Code: {code}. DB::Exception: refused. (FAKE)")


def _settings() -> dict[str, dict[str, Any]]:
    """A good user's settings: each limit pinned, each overflow mode `throw`, the
    client-close switch on, and every sent setting changeable."""
    rows: dict[str, dict[str, Any]] = {}
    for group in checks.PINNED_LIMITS:
        rows[group[0]] = {"value": "1000000", "readonly": 1}
    rows["max_execution_time"] = {"value": "30", "readonly": 0}
    for mode in checks.OVERFLOW_MODES:
        rows[mode] = {"value": "throw", "readonly": 1}
    rows[checks.CLIENT_CLOSE_CANCELS] = {"value": "1", "readonly": 1}
    for name in ("log_comment", "date_time_output_format", "workload_admission_timeout_ms"):
        rows[name] = {"value": "", "readonly": 0}
    return rows


@dataclass
class FakeTarget:
    version: str = "25.8.1"
    readonly: str = "1"
    allow_ddl: str = "0"
    settings: dict[str, dict[str, Any]] = field(default_factory=_settings)
    # Trial statements the server runs instead of refusing, by the setting they set.
    allowed_trials: set[str] = field(default_factory=set)
    grants: list[str] = field(default_factory=lambda: ["GRANT SELECT ON db.* TO reader"])
    roles: list[dict[str, Any]] = field(default_factory=list)
    # The plan of a count over system.processes; None: the user cannot read it (497).
    processes_plan: list[str] | None = None
    quota: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "quota_name": "loom_live",
                "max_queries": 1000,
                "max_query_selects": None,
                "max_read_rows": 1_000_000_000,
                "max_read_bytes": None,
                "max_execution_time": None,
            }
        ]
    )
    # The code the sent-settings statement fails with; None: it runs.
    sent_code: int | None = None
    # The code reading an object fails with, by object.
    object_codes: dict[str, int] = field(default_factory=dict)
    # Objects the catalogue does not list.
    undescribed: set[str] = field(default_factory=set)
    # The settings profiles the user has enabled, inherited ones included.
    profiles: set[str] = field(default_factory=lambda: {"live_work"})
    # Codes a statement fails with, by its text: a statement the item never expects to fail.
    codes: dict[str, int] = field(default_factory=dict)
    # Seconds each object read takes.
    object_delay_s: float = 0.0
    # What every statement after the login raises: a target lost mid-run.
    lost: BaseException | None = None
    statements: list[tuple[str, dict[str, Any] | None]] = field(default_factory=list)
    in_flight: int = 0
    most_in_flight: int = 0

    async def query(
        self,
        client: Any,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        settings: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        self.statements.append((sql, dict(settings) if settings is not None else None))
        if sql in self.codes:
            raise failure(self.codes[sql])
        if sql == "SELECT version() AS v":
            return [{"v": self.version}]
        if self.lost is not None:
            raise self.lost
        if sql == remote.MODE_SQL:
            return [{"readonly": self.readonly, "allow_ddl": self.allow_ddl}]
        if sql == remote.SETTINGS_SQL:
            names = set((params or {}).get("names", ()))
            return [{"name": n, **r} for n, r in self.settings.items() if n in names]
        if sql.startswith("SELECT 1 SETTINGS ") and sql.count("=") == 1:
            name = sql.removeprefix("SELECT 1 SETTINGS ").split(" = ")[0]
            if name in self.allowed_trials:
                return [{"1": 1}]
            raise failure(READONLY_CODE)
        if sql.startswith("SELECT 1 SETTINGS "):
            if self.sent_code is not None:
                raise failure(self.sent_code)
            return [{"1": 1}]
        if sql in remote.GRANTS_SQL:
            return [{"grants": g} for g in self.grants]
        if sql == remote.ENABLED_ROLES_SQL:
            return list(self.roles)
        if sql == remote.PROCESSES_PLAN_SQL:
            if self.processes_plan is None:
                raise failure(checks.ACCESS_DENIED)
            return [{"explain": line} for line in self.processes_plan]
        if sql == remote.QUOTA_SQL:
            return list(self.quota)
        if sql == remote.PROFILE_SQL:
            return [{"held": int((params or {}).get("name") in self.profiles)}]
        if sql == remote.OBJECT_SQL:
            return await self._object(params or {})
        if sql == remote.TABLES_SQL:
            return [
                {
                    "database": o.split(".", 1)[0],
                    "name": o.split(".", 1)[1],
                    "engine": "MergeTree",
                    "comment": "",
                    "sorting_key": "id",
                    "primary_key": "id",
                    "partition_key": "",
                    "total_rows": 10,
                }
                for o in self._listed(params)
            ]
        if sql == remote.COLUMNS_SQL:
            return [
                {
                    "database": o.split(".", 1)[0],
                    "table": o.split(".", 1)[1],
                    "name": "id",
                    "type": "UInt64",
                    "comment": "",
                    "is_in_primary_key": 1,
                    "is_in_sorting_key": 1,
                }
                for o in self._listed(params)
            ]
        raise AssertionError(f"the fake target does not answer {sql!r}")

    def _listed(self, params: Mapping[str, Any] | None) -> list[str]:
        return [o for o in (params or {}).get("objects", ()) if o not in self.undescribed]

    async def _object(self, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        obj = f"{params['db']}.{params['t']}"
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            if self.object_delay_s:
                await asyncio.sleep(self.object_delay_s)
            if obj in self.object_codes:
                raise failure(self.object_codes[obj])
            return []
        finally:
            self.in_flight -= 1

    def sent(self) -> list[tuple[str, dict[str, Any] | None]]:
        """The statements that sent transport settings."""
        return [(sql, s) for sql, s in self.statements if s]
