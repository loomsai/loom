"""Builders of registrations, operations and legs, and reaches whose verdicts a test
sets, for the broker's tests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.core.datetimes import naive_utc_now_ms
from server.live.app.reach import LiveReach
from server.live.domain.model import (
    CredentialMode,
    Engine,
    Leg,
    Limits,
    Operation,
    Registration,
    Runner,
)
from server.operations.base import Role

# Stands for the time a registration is built: its last check passed just now.
_NOW = datetime.min


def registration(
    name: str = "docs",
    *,
    org: str = "acme",
    namespace: str = "team",
    engine: Engine = "native",
    credential_mode: CredentialMode = "service",
    state: str = "ready",
    max_execution_s: float = 60.0,
    max_in_flight: int = 4,
    permission_lag_s: float = 60.0,
    generation: int = 1,
    active_spec: str = "spec-1",
    check_ok_at: datetime | None = _NOW,
) -> Registration:
    """A registration; its last passing check is now unless `check_ok_at` says when (None:
    none passed)."""
    return Registration(
        org=org,
        namespace=namespace,
        source_name=name,
        source_id=f"src-{namespace}-{name}",
        engine=engine,
        credential_mode=credential_mode,
        generation=generation,
        limits=Limits(
            max_execution_s=max_execution_s,
            max_in_flight=max_in_flight,
            permission_lag_s=permission_lag_s,
        ),
        active_spec=active_spec,
        state=state,  # type: ignore[arg-type]
        check_ok_at=naive_utc_now_ms() if check_ok_at is _NOW else check_ok_at,
    )


def operation(
    op_id: str = "recent", *, audience: tuple[str, ...] = (), cache_ttl_s: float | None = None
) -> Operation:
    return Operation(
        id=op_id,
        kind="query",
        title="Recent rows",
        description="The newest rows.",
        audience=audience,
        cache_ttl_s=cache_ttl_s,
    )


def leg(
    reg: Registration,
    runner: Runner,
    *,
    leg_id: str | None = None,
    op: Operation | None = None,
    params: Mapping[str, Any] | None = None,
    fields: tuple[str, ...] | None = None,
    max_rows: int | None = None,
    max_age_s: float | None = None,
) -> Leg:
    return Leg(
        id=leg_id or f"live:{reg.source_name}",
        registration=reg,
        kind="op" if op is not None else "search",
        runner=runner,
        operation=op,
        params=params or {},
        query=None if op is not None else "question",
        fields=fields,
        max_rows=max_rows,
        max_age_s=max_age_s,
    )


@dataclass(eq=False)
class ScriptedReach(LiveReach):
    """A reach whose role on each namespace is set by the test: `verdicts[namespace]`,
    else `default`; None is a reach that could not be read."""

    verdicts: dict[str, bool | None] = field(default_factory=dict)
    default: bool | None = True
    reads: list[tuple[str, Role]] = field(default_factory=list)

    async def admits(self, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        self.reads.append((namespace, role))
        if self.unreadable:
            return None
        return self.verdicts.get(namespace, self.default)


def reach(
    *,
    org: str = "acme",
    subject: str = "alice@example.com",
    headless: bool = False,
    unreadable: bool = False,
    default: bool | None = True,
    reader: str = "",
    **verdicts: bool | None,
) -> ScriptedReach:
    return ScriptedReach(
        org=org,
        subject=subject,
        principal=f"p-{subject}",
        headless=headless,
        unreadable=unreadable,
        reader=reader,
        verdicts=dict(verdicts),
        default=default,
    )
