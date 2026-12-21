"""Whether a live source serves: one rule (`registrations.serving_state`) for the broker
and the list row. A ready registration serves until its last passing check is
`live_registration_check_max_age_s` old; a pending or refused one never does; a native
source has no checklist and is not aged."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now_ms
from server.live.app import broker, registrations
from server.live.app import sources as handlers
from server.live.domain.model import SourceRow
from server.settings import settings
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import leg, reach, registration

_NEVER = datetime(1970, 1, 1)
_AGE_S = 7200


@pytest.fixture(autouse=True)
def _age(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "live_registration_check_max_age_s", _AGE_S)


@pytest.fixture(autouse=True)
def _no_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def emit(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(broker, "_emit", emit)


def _row(state: str, passed: datetime) -> SourceRow:
    columns = {f: "" for f in SourceRow.__dataclass_fields__} | {
        "version": 1,
        "deleted": 0,
        "port": 8443,
        "secure": 1,
        "generation": 1,
        "replica_hosts": [],
        "objects": ["db.events"],
        "attested_objects": [],
        "value_columns": [],
        "ad_hoc_sql": 0,
        "cluster_reads": 0,
        "engine": "clickhouse",
        "credential_mode": "service",
        "check_state": state,
        "checked_at": passed,
        "check_ok_at": passed,
        "created_at": passed,
        "updated_at": passed,
    }
    return SourceRow.of(columns)


def _cases() -> list[tuple[str, str, timedelta | None]]:
    """(check state, serving, how long ago the last check passed; None: none passed)."""
    return [
        ("ready", "ready", timedelta(seconds=60)),
        ("ready", "stale", timedelta(seconds=_AGE_S + 1)),
        ("ready", "stale", None),
        ("pending", "pending", timedelta(seconds=60)),
        ("refused", "refused", timedelta(seconds=60)),
    ]


@pytest.mark.parametrize(("state", "serving", "ago"), _cases())
async def test_the_broker_and_the_list_row_agree(
    state: str, serving: str, ago: timedelta | None
) -> None:
    now = naive_utc_now_ms()
    passed = now - ago if ago is not None else _NEVER
    row = _row(state, passed)
    got, expires = registrations.serving_state(row, now)
    assert got == serving
    assert expires == (None if ago is None else passed + timedelta(seconds=_AGE_S))
    viewer = handlers.view(row, admin=False)
    assert (viewer.serving, viewer.check_expires_at) == (got, expires)

    engine = ScriptedEngine()
    reg = registration(engine="clickhouse", state=state, check_ok_at=row.registration().check_ok_at)
    [result] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach())
    if serving == "ready":
        assert result.state == "searched" and engine.calls["live:docs"] == 1
    else:
        assert (result.state, result.reason) == ("unavailable", "registration_refused")
        assert engine.calls["live:docs"] == 0


def test_a_state_this_build_does_not_know_reads_refused() -> None:
    reg = registration(engine="clickhouse", state="unknown")
    assert registrations.serving_state(reg, naive_utc_now_ms())[0] == "refused"


async def test_a_native_source_is_not_aged() -> None:
    engine = ScriptedEngine()
    reg = registration(engine="native", check_ok_at=None)
    [result] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach())
    assert result.state == "searched" and engine.calls["live:docs"] == 1


def test_the_age_covers_the_recheck_spacing() -> None:
    from server.settings.catalog import LiveSettings

    with pytest.raises(ValueError, match="at least live_registration_recheck_s"):
        LiveSettings(live_registration_recheck_s=7200, live_registration_check_max_age_s=3600)
    assert LiveSettings().live_registration_check_max_age_s >= (
        LiveSettings().live_registration_recheck_s
    )
