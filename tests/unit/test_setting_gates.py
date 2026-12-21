"""A gated setting value waits for the fleet: `outbound_hosts_mode=enforce`, a
`knowledge_source_max_documents` above 200,000 and an `erasure_keep_out_max_entries`
above 10,000 are refused at save (409,
`fleet_not_ready`) while a live process runs a release before the setting's gate
migration, with nothing stored or audited; an allowed value, a clear and an invalid value
need no read."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import hosts, settings_overrides
from server.core.errors import PreconditionFailedError, ValidationError
from server.erasure.domain.keep_out import KEEP_OUT_BEFORE_GATE, KEEP_OUT_UIDS_MIGRATION
from server.insights.app import setting_gates, settings_changes
from server.knowledge.domain.sources import DOCUMENTS_BEFORE_GATE, MAX_DOCUMENTS_MIGRATION
from server.settings import KEEP_OUT_MAX_SETTING, MAX_DOCUMENTS_SETTING, OUTBOUND_HOSTS_MODE_SETTING

# Each gated setting with a value it refuses before its migration.
GATED = [
    pytest.param(OUTBOUND_HOSTS_MODE_SETTING, "Enforce", hosts.EGRESS_MIGRATION, id="enforce"),
    pytest.param(
        MAX_DOCUMENTS_SETTING, DOCUMENTS_BEFORE_GATE + 1, MAX_DOCUMENTS_MIGRATION, id="bound"
    ),
    pytest.param(
        KEEP_OUT_MAX_SETTING, KEEP_OUT_BEFORE_GATE + 1, KEEP_OUT_UIDS_MIGRATION, id="keep-out"
    ),
]


class _Fleet:
    def __init__(self, at: bool) -> None:
        self.at = at
        self.reads: list[int] = []

    async def __call__(self, ch: Any, migration: int) -> bool:
        self.reads.append(migration)
        return self.at


def _fleet(monkeypatch: pytest.MonkeyPatch, at: bool) -> _Fleet:
    fleet = _Fleet(at)
    monkeypatch.setattr(setting_gates.machines, "fleet_at", fleet)
    return fleet


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "value", "migration"), GATED)
async def test_a_gated_value_is_refused_while_an_older_process_serves(
    name: str, value: Any, migration: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = _fleet(monkeypatch, at=False)
    with pytest.raises(PreconditionFailedError) as refused:
        await setting_gates.refuse_early(name, value, clear=False, ch=object())
    assert refused.value.status_code == 409
    body = refused.value.to_detail()
    assert body.get("reason") == "fleet_not_ready" and body.get("setting") == name
    assert "once the rollout ends" in str(refused.value)
    assert fleet.reads == [migration]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "value", "migration"), GATED)
async def test_a_gated_value_saves_once_every_process_runs_its_release(
    name: str, value: Any, migration: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = _fleet(monkeypatch, at=True)
    await setting_gates.refuse_early(name, value, clear=False, ch=object())
    assert fleet.reads == [migration]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value", "clear"),
    [
        (OUTBOUND_HOSTS_MODE_SETTING, "report", False),
        (OUTBOUND_HOSTS_MODE_SETTING, "off", False),
        (OUTBOUND_HOSTS_MODE_SETTING, None, True),
        (MAX_DOCUMENTS_SETTING, DOCUMENTS_BEFORE_GATE, False),
        (MAX_DOCUMENTS_SETTING, None, True),
        (KEEP_OUT_MAX_SETTING, KEEP_OUT_BEFORE_GATE, False),
        (KEEP_OUT_MAX_SETTING, 1_000, False),
        (KEEP_OUT_MAX_SETTING, None, True),
        ("outbound_hosts_allowlist", "api.example.com", False),
        ("http_client_timeout_s", 30, False),
    ],
)
async def test_what_an_older_process_handles_alike_needs_no_read(
    name: str, value: Any, clear: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = _fleet(monkeypatch, at=False)
    await setting_gates.refuse_early(name, value, clear=clear, ch=object())
    assert fleet.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value"),
    [
        (OUTBOUND_HOSTS_MODE_SETTING, "block"),
        (MAX_DOCUMENTS_SETTING, "many"),
        (KEEP_OUT_MAX_SETTING, "many"),
        (KEEP_OUT_MAX_SETTING, 999),
        (KEEP_OUT_MAX_SETTING, 50_001),
    ],
)
async def test_an_invalid_value_is_refused_by_its_own_check_first(
    name: str, value: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = _fleet(monkeypatch, at=False)
    with pytest.raises(ValidationError):
        await setting_gates.refuse_early(name, value, clear=False, ch=object())
    assert fleet.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "value", "migration"), GATED)
async def test_a_refused_change_stores_and_audits_nothing(
    name: str, value: Any, migration: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = _fleet(monkeypatch, at=False)
    stored: list[str] = []

    async def change(name: str, *args: Any, **kwargs: Any) -> Any:
        stored.append(name)
        raise AssertionError("stored")

    async def emit(*args: Any, **kwargs: Any) -> None:
        stored.append("audit")

    monkeypatch.setattr(settings_overrides, "change", change)
    monkeypatch.setattr(settings_changes.audit, "emit", emit)
    with pytest.raises(PreconditionFailedError):
        await settings_changes.change(name, value, actor="admin@example.com", ch=object())
    assert stored == [] and fleet.reads == [migration]


def test_every_gated_setting_is_a_live_setting_with_a_migration() -> None:
    from server.settings import Settings
    from server.settings._live import is_live

    for name, gate in setting_gates.FLEET_GATED.items():
        field = Settings.model_fields[name]
        assert is_live(field), name
        assert gate.migration > 0
