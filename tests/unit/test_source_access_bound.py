"""The deployment's cap on a mirrored source's permission bound: a bound sent above it is
refused naming the setting and its value, every read clamps a stored bound to the cap in
force, inspect answers the bound reads apply and whether the cap cut it, and raising the
cap again restores the stored bound with no rewrite. The count `loom doctor` reports takes
a stored bound only as the reader does."""

from __future__ import annotations

import json
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_query_value

from server.core.errors import BadConfigError
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.assigned_source import (
    ASSIGNMENT,
    AssignedItem,
    AssignedSourceConfig,
    assigned_bound_s,
    encode_assigned_source,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS
from server.knowledge.store import sources as source_store
from server.settings import PERMISSION_LAG_CAP_SETTING, settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

CAP = "knowledge_source_permission_lag_max_seconds"


def _config(bound: int | None) -> AssignedSourceConfig:
    return AssignedSourceConfig(
        version=1,
        reader="pages",
        ref="notes-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="selected",
        changed_since=False,
        max_documents=2000,
        paused=False,
        permission_lag_bound_s=bound,
    )


def _rule(config: AssignedSourceConfig, access: str = MIRRORED_ACCESS) -> tuple[Any, Any]:
    src = encode_assigned_source(
        org="acme",
        namespace="team",
        name="notes",
        source_id="11111111-2222-4333-8444-555555555555",
        worker_subject="sa:fleet:scout",
        registrant="host-control",
        access=access,
        config=config if access == MIRRORED_ACCESS else _config(None),
        items=(AssignedItem(id="page-1"),),
    )
    rule = source_ops._access_rule(src, items_shown=True, assignment=config)
    return rule.permission_lag_bound_s, rule.capped


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(settings, CAP, 21_600)


def test_the_setting_named_is_the_cap() -> None:
    assert PERMISSION_LAG_CAP_SETTING == CAP
    assert type(settings).model_fields[CAP].default == 21_600


def test_a_bound_above_the_cap_is_refused_naming_the_setting_and_its_value() -> None:
    """Fails when a bound past the cap is taken, or its refusal does not carry the reason,
    the setting and the cap's value a client shows."""
    assigned._check_bound(21_600, access=MIRRORED_ACCESS)
    with pytest.raises(BadConfigError) as refused:
        assigned._check_bound(21_601, access=MIRRORED_ACCESS)
    detail = refused.value.to_detail()
    assert (detail["code"], detail["reason"], detail["setting"], detail["limit"]) == (
        "BAD_CONFIG",
        "bound_above_cap",
        CAP,
        21_600,
    )
    assert detail["message"].startswith("permission_lag_bound_s is at most 21600 s")
    assert "platform admin" in detail["message"]


def test_the_clamp_reads_a_lowered_cap_and_a_raised_cap_restores_the_stored_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stored bound above the cap is trusted whole, inspect does not say the
    cap cut it, or raising the cap again does not restore the bound the source stores."""
    stored = _config(43_200)
    assert assigned_bound_s(stored) == 21_600
    assert _rule(stored) == (21_600, True)
    monkeypatch.setattr(settings, CAP, 86_400)
    assert assigned_bound_s(stored) == 43_200
    assert _rule(stored) == (43_200, False)
    # A bound within the cap, and the default of a source that sets none, are never cut.
    monkeypatch.setattr(settings, CAP, 21_600)
    assert _rule(_config(7200)) == (7200, False)
    assert _rule(_config(None)) == (3600, False)
    # The default itself is held to a cap below it, and is no cut of the source's own.
    monkeypatch.setattr(settings, CAP, 1800)
    assert _rule(_config(None)) == (1800, False)
    # A source every reader of its namespace reads has no bound.
    assert _rule(_config(None), access=NAMESPACE_ACCESS) == (None, False)


def _config_json(**fields: Any) -> str:
    return json.dumps({ASSIGNMENT: json.dumps(fields)})


# Stored configs and whether each counts above a 21,600 s cap, on either store
# (`tests/integration/test_knowledge_sources_pg.py` counts them under Postgres): a bound
# counts only as the reader takes it, a JSON integer in the assignment's JSON text.
BOUND_CASES = [
    (_config_json(permission_lag_bound_s=43_200, paused=False), 1),
    (_config_json(permission_lag_bound_s=21_600), 0),
    (_config_json(paused=True), 0),
    (_config_json(permission_lag_bound_s=None), 0),
    (_config_json(permission_lag_bound_s=True), 0),
    (_config_json(permission_lag_bound_s="43200"), 0),
    (_config_json(permission_lag_bound_s=43_200.0), 0),
    (_config_json(permission_lag_bound_s=-43_200), 0),
    (_config_json(permission_lag_bound_s=10**23), 0),
    (json.dumps({ASSIGNMENT: {"permission_lag_bound_s": 43_200}}), 0),
    (json.dumps({ASSIGNMENT: "not json"}), 0),
    ("[]", 0),
    ("", 0),
]


def _assigned_row(config_json: str, **columns: Any) -> dict[str, Any]:
    """The registry columns of an active mirrored source assigned to a worker subject."""
    return {
        "org": "acme",
        "namespace": "team",
        "name": "notes",
        "source_id": "11111111-2222-4333-8444-555555555555",
        "kind": "mcp",
        "config_json": config_json,
        "access": MIRRORED_ACCESS,
        "credential_mode": "worker",
        "worker_subject": "sa:fleet:scout",
        "active": True,
        **columns,
    }


def _insert(*rows: dict[str, Any]) -> list[str]:
    return [
        f"INSERT INTO loom.knowledge_sources ({', '.join(row)}) "
        f"VALUES ({', '.join(str(format_query_value(v)) for v in row.values())})"
        for row in rows
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(("config_json", "counted"), BOUND_CASES)
async def test_the_capped_count_takes_a_stored_integer_bound_alone(
    config_json: str, counted: int
) -> None:
    ch = LocalCH(ddl("knowledge_sources"), *_insert(_assigned_row(config_json)))
    assert await source_store.count_bound_above(21_600, ch=ch) == counted  # type: ignore[arg-type]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_capped_count_reads_the_newest_live_mirrored_assignment_of_every_org() -> None:
    above, within = (_config_json(permission_lag_bound_s=s) for s in (43_200, 7200))
    ch = LocalCH(
        ddl("knowledge_sources"),
        *_insert(
            _assigned_row(above, name="a"),
            _assigned_row(above, name="b", org="globex"),
            _assigned_row(above, name="c", access=NAMESPACE_ACCESS),
            _assigned_row(above, name="d", active=False),
            _assigned_row(above, name="e", credential_mode="shared"),
            _assigned_row(above, name="f", worker_subject=""),
            # A source whose newest version stores a bound within the cap.
            _assigned_row(above, name="g", version=1),
            _assigned_row(within, name="g", version=2),
        ),
    )
    assert await source_store.count_bound_above(21_600, ch=ch) == 2  # type: ignore[arg-type]
    assert await source_store.count_bound_above(43_200, ch=ch) == 0  # type: ignore[arg-type]
