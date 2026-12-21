"""The read-only items of the ClickHouse checklist (4 to 10) against a fake target: a well
configured user passes each, each misconfiguration fails its own item with its fixed
sentence, a trial counts as refused only for the two codes the server answers a setting
the user may not change, and the stored description of the objects stays bounded."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.live.app import checklist
from server.live.domain import checks
from server.live.domain.model import Limits
from server.live.store import remote_clickhouse
from server.tracker.app.onboarding import review_grants
from tests.fixtures.live.remote import FakeTarget


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> FakeTarget:
    t = FakeTarget()
    monkeypatch.setattr(remote_clickhouse, "query", t.query)
    return t


def _candidate(**changes: Any) -> checklist.Candidate:
    fields: dict[str, Any] = {
        "org": "acme",
        "engine": "clickhouse",
        "credential_mode": "service",
        "engine_json": "{}",
        "host": "db.example.com",
        "port": 8443,
        "secure": True,
        "database": "default",
        "login": "reader",
        "replica_hosts": (),
        "objects": ("db.events",),
        "cluster_reads": False,
        "limits": Limits(),
    }
    return checklist.Candidate(**(fields | changes))


async def _run(target: FakeTarget, **changes: Any) -> dict[str, checks.CheckResult]:
    results, _ = await checklist.run_read_only_checks(
        object(), _candidate(**changes), target.version, principal="p-alice"
    )
    return {r.code: r for r in results}


def _failing(results: dict[str, checks.CheckResult]) -> list[str]:
    return [code for code, r in results.items() if not r.ok]


async def test_a_well_configured_user_passes_every_item(target: FakeTarget) -> None:
    results = await _run(target)
    assert list(results) == [
        "readonly",
        "ddl",
        "limits",
        "grants",
        "quota",
        "sent_settings",
        "objects",
    ]
    assert _failing(results) == []
    assert [r.item for r in results.values()] == list(range(4, 11))


@pytest.mark.parametrize(
    ("profiles", "ok"), [({"live_work"}, True), ({"loom_live_reader", "default"}, False)]
)
async def test_a_named_live_profile_is_item_11(
    target: FakeTarget, monkeypatch: pytest.MonkeyPatch, profiles: set[str], ok: bool
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_profile_live", "live_work")
    target.profiles = profiles
    results = await _run(target)
    assert _failing(results) == ([] if ok else ["profile"])
    profile = results["profile"]
    assert profile.item == 11
    (sql, _) = target.statements[-1]
    assert sql == remote_clickhouse.PROFILE_SQL
    if ok:
        return
    assert checks.refusal_text([profile]) == (
        "The user does not have the settings profile live_work enabled (LOOM_CH_PROFILE_LIVE)."
    )
    [item] = checks.items_of([profile], login="reader")
    assert item["statement"] == "INHERIT 'live_work' in the user's settings profile"


async def test_a_profile_read_that_fails_fails_item_11(
    target: FakeTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_profile_live", "live_work")
    target.codes[remote_clickhouse.PROFILE_SQL] = 46  # UNKNOWN_FUNCTION
    assert _failing(await _run(target)) == ["profile"]


@pytest.mark.parametrize(
    ("knob", "value", "item"),
    [
        ("readonly", "0", "readonly"),
        ("allow_ddl", "1", "ddl"),
        ("quota", [], "quota"),
        ("grants", ["GRANT SELECT, INSERT ON db.* TO reader"], "grants"),
        ("roles", [{"role_name": "r", "with_admin_option": 1}], "grants"),
        ("processes_plan", ["Expression", "  ReadFromSystemProcesses"], "grants"),
        ("sent_code", 164, "sent_settings"),
        ("object_codes", {"db.events": 497}, "objects"),
        ("undescribed", {"db.events"}, "objects"),
    ],
)
async def test_each_misconfiguration_fails_its_own_item(
    target: FakeTarget, knob: str, value: Any, item: str
) -> None:
    setattr(target, knob, value)
    assert _failing(await _run(target)) == [item]


@pytest.mark.parametrize(
    ("allowed", "item"),
    [
        ("readonly", "readonly"),
        ("max_execution_time", "limits"),
        ("result_overflow_mode", "limits"),
    ],
)
async def test_a_trial_the_server_runs_fails_its_item(
    target: FakeTarget, allowed: str, item: str
) -> None:
    target.allowed_trials = {allowed}
    assert _failing(await _run(target)) == [item]


@pytest.mark.parametrize(("code", "ok"), [(164, True), (452, True), (62, False), (0, False)])
async def test_a_trial_counts_as_refused_only_for_its_two_codes(
    target: FakeTarget, caplog: pytest.LogCaptureFixture, code: int, ok: bool
) -> None:
    trial = checks.trial("readonly", 0)
    if code:
        target.codes[trial] = code
    else:
        target.allowed_trials = {"readonly"}
    with caplog.at_level("INFO", logger=checklist.log.name):
        assert (await _run(target))["readonly"].ok is ok
    # Only a failure the item does not expect is logged, by its code.
    assert (f"{trial!r} failed with code" in caplog.text) is (code == 62)


def test_each_trial_is_built_from_the_constant_names_with_an_integer() -> None:
    assert checks.trial("readonly", 0) == "SELECT 1 SETTINGS readonly = 0"
    assert checks.trial("max_result_rows", checks.raised("12.5")) == (
        "SELECT 1 SETTINGS max_result_rows = 125"
    )
    assert checks.trial("read_overflow_mode", "break") == (
        "SELECT 1 SETTINGS read_overflow_mode = 'break'"
    )
    with pytest.raises(ValueError):
        checks.trial("log_comment", 1)


@pytest.mark.parametrize(
    ("plan", "limited"),
    [
        (
            ["Expression ((Project names + Projection))", "└──Filter (Row-level security filter)"],
            True,
        ),
        (["  Filter (Row-level security filter)"], True),
        (["Expression", "  ReadFromSystemProcesses"], False),
        (["Filter (WHERE)"], False),
    ],
)
def test_the_processes_plan_shows_a_row_policy(plan: list[str], limited: bool) -> None:
    assert checks.processes_limited(plan) is limited


async def test_an_unreadable_processes_table_passes(target: FakeTarget) -> None:
    target.processes_plan = None  # 497
    assert (await _run(target))["grants"].ok


async def test_a_plan_that_fails_otherwise_reads_unread_and_logs_its_code(
    target: FakeTarget, caplog: pytest.LogCaptureFixture
) -> None:
    target.processes_plan = ["ReadFromSystemProcesses"]
    target.codes[remote_clickhouse.PROCESSES_PLAN_SQL] = 159  # TIMEOUT_EXCEEDED
    with caplog.at_level("INFO", logger=checklist.log.name):
        grants = (await _run(target))["grants"]
    assert not grants.ok and grants.detail == checks.GRANTS_UNREAD
    assert "failed with code 159" in caplog.text
    assert "refused. (FAKE)" not in caplog.text


async def test_a_failed_read_logs_its_code_and_fails_with_the_fixed_sentence(
    target: FakeTarget, caplog: pytest.LogCaptureFixture
) -> None:
    target.codes[remote_clickhouse.QUOTA_SQL] = 210  # NETWORK_ERROR
    with caplog.at_level("INFO", logger=checklist.log.name):
        quota = (await _run(target))["quota"]
    assert checks.refusal_text([quota]) == checks.CHECK_ITEMS["quota"].refusal
    assert "failed with code 210" in caplog.text


async def test_a_grants_failure_names_every_kind_with_its_fix(target: FakeTarget) -> None:
    target.grants = ["GRANT SELECT, dictGet ON *.* TO reader", "GRANT analyst TO reader"]
    target.processes_plan = ["ReadFromSystemProcesses"]
    grants = (await _run(target))["grants"]
    assert grants.detail == (
        "The user holds more than read access (dictGet). The user holds roles that are not "
        "default roles (analyst). The user can read other users' statements in "
        "system.processes; give it a row policy."
    )
    assert grants.fix.split("; ") == [
        "REVOKE <grant> ON <scope> FROM <login>",
        "SET DEFAULT ROLE ALL TO <login>",
        "CREATE ROW POLICY loom_own_queries ON system.processes USING user = currentUser() "
        "TO <login>",
    ]


async def test_the_sent_statement_carries_only_the_query_id_and_quota_key(
    target: FakeTarget,
) -> None:
    await _run(target)
    [(sql, sent)] = target.sent()
    assert sql == checks.sent_statement(target.version, 30)
    assert sent is not None and set(sent) == {"query_id", "quota_key"}
    assert sent["query_id"].startswith("loom_check_") and sent["query_id"].endswith("_sent")
    assert "p-alice" not in sent["quota_key"]
    assert all("invalid_setting_action" not in (s or {}) for _, s in target.statements)
    assert not any("readonly" in (s or {}) for _, s in target.statements)


async def test_a_setting_the_user_cannot_change_fails_the_sent_item(target: FakeTarget) -> None:
    target.settings["log_comment"]["readonly"] = 1
    sent = (await _run(target))["sent_settings"]
    assert not sent.ok and sent.detail == "log_comment"
    assert checks.refusal_text([sent]) == (
        "The user cannot change log_comment, which Loom sends on every statement."
    )


def test_the_admission_wait_is_sent_only_from_the_release_that_has_it() -> None:
    older = checks.sent_settings_for("26.8.66.20")
    assert "workload_admission_timeout_ms" not in older and "date_time_output_format" in older
    newer = checks.sent_settings_for("26.9.1")
    assert {"workload_admission_timeout_ms", "date_time_output_format"} <= set(newer)


@pytest.mark.parametrize("pinned", ["max_rows_to_read", "max_bytes_to_read"])
async def test_either_name_of_a_pair_pins_it(target: FakeTarget, pinned: str) -> None:
    del target.settings["max_rows_to_read"]
    target.settings[pinned] = {"value": "1000", "readonly": 1}
    assert (await _run(target))["limits"].ok


async def test_a_pair_pinned_by_neither_name_is_named(target: FakeTarget) -> None:
    del target.settings["max_result_rows"]
    target.settings["result_overflow_mode"]["value"] = "break"
    limits = (await _run(target))["limits"]
    assert not limits.ok
    assert limits.detail == "max_result_rows or max_result_bytes, result_overflow_mode"


def test_a_live_user_holds_fewer_access_types_than_a_tracker_user() -> None:
    lines = ["GRANT SELECT, CREATE TEMPORARY TABLE, dictGet ON db.* TO reader"]
    narrowed = review_grants(lines, [], read_access=checks.LIVE_READ_ACCESS)
    assert narrowed.refused == ["CREATE TEMPORARY TABLE", "dictGet"]
    remote = review_grants(
        ["GRANT REMOTE ON *.* TO reader"], [], read_access=checks.LIVE_READ_ACCESS
    )
    assert remote.refused == ["REMOTE"]
    assert not review_grants(
        ["GRANT REMOTE ON *.* TO reader"],
        [],
        allow_remote=True,
        read_access=checks.LIVE_READ_ACCESS,
    ).refused
    # The tracker's own set is unchanged.
    assert review_grants(lines, []).refused == []


async def test_an_object_read_failure_names_the_object_and_why(target: FakeTarget) -> None:
    target.object_codes = {"db.events": 60}
    objects = (await _run(target))["objects"]
    assert objects.subject == "db.events"
    assert (
        checks.refusal_text([objects]) == "An allowed object cannot be read: db.events (not found)."
    )
    assert checks.items_of([objects], login="reader")[0]["statement"] == (
        "GRANT SELECT ON db.events TO reader"
    )


def test_the_objects_description_is_bounded() -> None:
    columns = [
        {
            "database": "db",
            "table": f"t{t}",
            "name": f"c{n}",
            "type": "String",
            "comment": "x" * 2_000,
            "is_in_primary_key": 0,
            "is_in_sorting_key": 0,
        }
        for t in range(3)
        for n in range(1_200)
    ]
    tables = [
        {"database": "db", "name": f"t{t}", "engine": "MergeTree", "total_rows": 7}
        for t in range(3)
    ]
    out = checks.describe_objects(("db.t0", "db.t1", "db.t2"), tables, columns, attested=("db.t1",))
    assert len(out.encode()) <= 2 * 1024 * 1024
    objects = json.loads(out)
    assert all(len(o["columns"]) <= 1_000 for o in objects)
    assert all(len(c["comment"]) <= 1_000 for o in objects for c in o["columns"])
    assert any(o["columns_capped"] for o in objects)
    assert [o["total_rows"] for o in objects] == [None, 7, None]
