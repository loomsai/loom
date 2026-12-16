"""What a run of a schema check answers: the read of the source over a scripted client
that answers by statement and records each one, and the judgement of what it read.
The handlers run over an in-memory table in tests/unit/test_schema_check_run.py, and a
real source answers in tests/integration/test_schema_check_runs.py."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core.errors import ValidationError
from server.knowledge.domain import schema_checks as rules
from server.knowledge.domain.schema_checks import DeclaredObject, SourceRead
from server.knowledge.store import schema_check_remote as remote
from server.memory.domain.stewardship import Head
from server.settings import settings
from tests.unit.schema_check_source_fake import ScriptedSource

SOURCE = {"source_id": "s1", "host": "db.internal.example", "user": "reader_account"}
ID = DeclaredObject("sales", "orders", "id", "")
TOTAL = DeclaredObject("sales", "orders", "total", "Float")
RUN = DeclaredObject("ops", "runs", "id", "UUID")
HELD = {
    ("sales", "orders", "id"): "UInt64",
    ("sales", "orders", "total"): "Nullable(Float64)",
    ("ops", "runs", "id"): "UUID",
}
BOTH = ["sales", "ops"]
_GRANT = re.compile(
    r"^CHECK GRANT SELECT\(`[A-Za-z_][A-Za-z0-9_]*`(, `[A-Za-z_][A-Za-z0-9_]*`)*\) "
    r"ON `[A-Za-z_][A-Za-z0-9_]*`\.`[A-Za-z_][A-Za-z0-9_]*`$"
)


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> ScriptedSource:
    return ScriptedSource(HELD).install(monkeypatch)


async def _judge(
    objects: list[DeclaredObject], allowlist: list[str] = BOTH
) -> tuple[rules.Evaluation, SourceRead]:
    read = await remote.read(SOURCE, rules.tables_in(objects, allowlist))
    return rules.evaluate(objects, True, allowlist, read), read


def _found(verdict: rules.Evaluation) -> dict[str, str]:
    return {f"{f['database']}.{f['table']}.{f['column']}": f["finding"] for f in verdict.findings}


async def test_drift_on_a_granted_table_is_reported_beside_a_refused_one(
    source: ScriptedSource,
) -> None:
    """Fails when a refused table hides a rename on a granted one."""
    del source.columns[("sales", "orders", "total")]
    source.columns[("sales", "orders", "amount")] = "Float64"
    source.grants[("ops", "runs")] = 0
    verdict, read = await _judge([ID, TOTAL, RUN])
    assert (verdict.outcome, verdict.reason) == ("drift", "")
    assert _found(verdict) == {
        "ops.runs.id": "not_granted",
        "sales.orders.total": "column_missing",
    }
    assert verdict.ok_count == 1 and read.granted == {("sales", "orders")}
    # The refused table is never asked about: no metadata read names it.
    for _, parameters in source.metadata_reads():
        assert "ops" not in parameters["dbs"] and "runs" not in parameters["tables"]


async def test_a_grant_answer_that_is_neither_0_nor_1_is_grants_unreadable(
    source: ScriptedSource,
) -> None:
    """Fails when an answer the run cannot read counts as granted or as refused."""
    for answer in (2, "yes", None, ""):
        source.sent.clear()
        source.grants[("sales", "orders")] = answer
        verdict, _ = await _judge([ID, TOTAL])
        assert (verdict.outcome, verdict.reason) == ("unable", "grants_unreadable"), answer
        assert (verdict.findings, verdict.ok_count) == ([], 0)
        assert source.metadata_reads() == []


async def test_a_failing_grant_statement_is_never_drift_or_passed(source: ScriptedSource) -> None:
    """A source build without the column-list grant check raises on it: fails when the
    run reads the tables anyway and judges them, or asks for grants another way."""
    source.fail["grants"] = DatabaseError("Code: 62. DB::Exception: Syntax error (SYNTAX_ERROR)")
    del source.columns[("sales", "orders", "total")]
    verdict, _ = await _judge([ID, TOTAL, RUN])
    assert (verdict.outcome, verdict.reason) == ("unable", "grants_unreadable")
    assert verdict.findings == [] and len(source.sent) == 1


async def test_a_missing_table_under_a_database_wide_grant_is_drift(
    source: ScriptedSource,
) -> None:
    """A grant on the whole database answers 1 for a table that is gone: fails when
    that reads `passed` or `access_refused`."""
    source.columns = {("ops", "runs", "id"): "UUID"}
    verdict, read = await _judge([ID, TOTAL, RUN])
    assert read.granted == {("sales", "orders"), ("ops", "runs")}
    assert (verdict.outcome, verdict.reason, verdict.ok_count) == ("drift", "", 1)
    assert _found(verdict) == {
        "sales.orders.id": "table_missing",
        "sales.orders.total": "table_missing",
    }


async def test_a_refused_metadata_read_is_access_refused(source: ScriptedSource) -> None:
    """Fails when a source that refuses its metadata reads as a dropped table."""
    for stage in ("tables", "columns"):
        source.fail = {
            stage: DatabaseError("Code: 497. DB::Exception: reader: Not enough privileges")
        }
        verdict, _ = await _judge([ID, TOTAL])
        assert (verdict.outcome, verdict.reason, verdict.findings) == (
            "unable",
            "access_refused",
            [],
        )


async def test_a_metadata_read_over_a_limit_is_source_unavailable(source: ScriptedSource) -> None:
    """Fails when a read cut by a result bound is judged as if it were whole."""
    source.fail["columns"] = DatabaseError("Code: 396. DB::Exception: Limit for result exceeded")
    verdict, _ = await _judge([ID, TOTAL])
    assert (verdict.outcome, verdict.reason, verdict.findings) == (
        "unable",
        "source_unavailable",
        [],
    )


async def test_a_refused_login_is_access_refused_and_an_unreachable_host_is_source_unavailable(
    source: ScriptedSource,
) -> None:
    """Fails when a refused account reads as a source that is down, or the reverse."""
    refused = DatabaseError("Code: 516. DB::Exception: reader: Authentication failed")
    for error, reason in (
        (refused, "access_refused"),
        (OperationalError("Error HTTPConnectionPool: connection refused"), "source_unavailable"),
        (ConnectionResetError("dropped"), "source_unavailable"),
        (ValidationError("host resolves to a private address"), "source_unavailable"),
        (
            DatabaseError("Code: 81. DB::Exception: Database system does not exist"),
            "source_unavailable",
        ),
    ):
        source.fail = {"connect": error}
        verdict, _ = await _judge([ID])
        assert (verdict.outcome, verdict.reason) == ("unable", reason), error
    assert source.sent == []


async def test_22_slow_statements_end_as_timeout_at_the_deadline(
    source: ScriptedSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deadline of 0.2 s over statements of 0.05 s: fails when the outcome is not
    `timeout`, when all 22 statements were sent, or when each statement got a timeout
    of its own."""
    monkeypatch.setattr(settings, "knowledge_query_history_read_timeout_s", 0.2)
    objects = [DeclaredObject("sales", f"t{i:02d}", "id", "") for i in range(rules.MAX_TABLES)]
    source.columns = {(o.database, o.table, o.column): "UInt64" for o in objects}
    whole = await remote.read(SOURCE, rules.tables_in(objects, BOTH))
    assert whole.failed == "" and len(source.sent) == 22
    source.sent.clear()
    source.delay_s = 0.05
    began = time.monotonic()
    verdict, _ = await _judge(objects)
    assert time.monotonic() - began < 0.6
    assert (verdict.outcome, verdict.reason, verdict.findings) == ("unable", "timeout", [])
    assert 0 < len(source.sent) < 22


def test_no_live_registration_is_source_removed() -> None:
    """Fails when a check whose registration is gone reads as drift, or lists a
    finding."""
    verdict = rules.evaluate([ID, TOTAL], False, [], SourceRead())
    assert verdict == rules.Evaluation("unable", "source_removed", [], 0)


async def test_a_database_outside_the_live_allowlist_is_not_granted_without_a_statement(
    source: ScriptedSource,
) -> None:
    """The registration was added again with a narrower allowlist: fails when the run
    asks the source about a database the registration no longer lists."""
    verdict, _ = await _judge([ID, RUN], ["sales"])
    assert (verdict.outcome, verdict.reason) == ("unable", "access_refused")
    assert _found(verdict) == {"ops.runs.id": "not_granted"} and verdict.ok_count == 1
    assert all("ops" not in sql and "ops" not in str(p) for sql, p in source.sent)
    # No declared table inside the allowlist: the source is not contacted at all.
    source.sent.clear()
    source.connections = 0
    verdict, _ = await _judge([RUN], ["sales"])
    assert (verdict.outcome, verdict.reason) == ("unable", "access_refused")
    assert (source.connections, source.sent) == (0, [])


async def test_only_findings_that_are_not_ok_are_stored_with_the_ok_count(
    source: ScriptedSource,
) -> None:
    """Fails when an `ok` object is kept as a finding, or the count is off."""
    passed, _ = await _judge([ID, TOTAL, RUN])
    assert passed == rules.Evaluation("passed", "", [], 3)
    source.columns[("sales", "orders", "total")] = "String"
    drift, _ = await _judge([RUN, TOTAL, ID])
    assert (drift.outcome, drift.reason, drift.ok_count) == ("drift", "", 2)
    assert drift.findings == [
        {
            "database": "sales",
            "table": "orders",
            "column": "total",
            "finding": "type_changed",
            "expected": "Float",
            "live_type": "String",
        }
    ]


async def test_a_live_type_is_stored_cut_to_128(source: ScriptedSource) -> None:
    """An `Enum8` with long labels is compared whole and kept cut: fails when a
    declared type equal to the cut text passes, or the stored type is longer."""
    labels = ", ".join(f"'status_label_number_{i:03d}' = {i}" for i in range(40))
    live = f"Enum8({labels})"
    assert len(live) > 128
    source.columns[("sales", "orders", "state")] = live
    family, _ = await _judge([DeclaredObject("sales", "orders", "state", "String")])
    assert family.outcome == "passed"
    for declared in ("UInt", live[:128]):
        verdict, _ = await _judge([DeclaredObject("sales", "orders", "state", declared)])
        [finding] = verdict.findings
        assert (finding["finding"], finding["expected"]) == ("type_changed", declared)
        assert finding["live_type"] == live[:128]


async def test_a_wrapped_live_type_matches_the_declared_family(source: ScriptedSource) -> None:
    """Fails when a `Nullable` or `LowCardinality` wrapper on the source reads as a
    changed type, when an array declared with its exact wrapped element type reads as
    changed, or an empty declared type asks for more than the column."""
    for declared, live in (
        ("String", "LowCardinality(Nullable(String))"),
        ("UInt", "Nullable(UInt64)"),
        ("DateTime", "DateTime64(3, 'UTC')"),
        ("Array(String)", "Array(LowCardinality(String))"),
        ("Array(Nullable(String))", "Array(Nullable(String))"),
        ("Array(LowCardinality(String))", "Array(LowCardinality(String))"),
        ("Array(Nullable(String))", "Array(String)"),
        ("Array(Array(Nullable(UInt)))", "Array(Array(UInt8))"),
        ("Float64", "Nullable(Float64)"),
        ("", "Map(String, UInt8)"),
    ):
        source.columns[("sales", "orders", "c")] = live
        verdict, _ = await _judge([DeclaredObject("sales", "orders", "c", declared)])
        assert verdict.outcome == "passed", (declared, live)
    source.columns[("sales", "orders", "c")] = "Nullable(String)"
    changed, _ = await _judge([DeclaredObject("sales", "orders", "c", "UInt")])
    assert _found(changed) == {"sales.orders.c": "type_changed"}


async def test_the_source_receives_only_grant_checks_and_two_metadata_reads(
    source: ScriptedSource,
) -> None:
    """Fails on any other statement, on a name outside backticks, on a metadata read
    without its two `IN` conjuncts, or on a metadata read sent before a grant check."""
    await _judge([ID, TOTAL, RUN])
    statements = [sql for sql, _ in source.sent]
    assert statements[:2] == [
        "CHECK GRANT SELECT(`id`) ON `ops`.`runs`",
        "CHECK GRANT SELECT(`id`, `total`) ON `sales`.`orders`",
    ]
    assert all(_GRANT.fullmatch(sql) for sql in statements[:2])
    (tables, table_names), (columns, column_names) = source.sent[2:]
    assert tables.startswith("SELECT database, name FROM system.tables")
    assert columns.startswith("SELECT database, table, name, type FROM system.columns")
    for sql, column in ((tables, "name"), (columns, "table")):
        assert "database IN {dbs:Array(String)}" in sql
        assert f"{column} IN {{tables:Array(String)}}" in sql
        assert "sales" not in sql and "orders" not in sql
    assert table_names == {
        "dbs": ["ops", "sales"],
        "tables": ["orders", "runs"],
        "pairs": [("ops", "runs"), ("sales", "orders")],
    }
    assert column_names["triples"] == [
        ("ops", "runs", "id"),
        ("sales", "orders", "id"),
        ("sales", "orders", "total"),
    ]
    # A name that is not a plain identifier is never written into a statement.
    source.sent.clear()
    for table, column in (("or`ders", "id"), ("orders", "id`) ON `system`.`users")):
        read = await remote.read(SOURCE, {("sales", table): [column]})
        assert read.failed == "grants_unreadable"
    assert source.sent == []
    # No granted table: neither metadata read is sent.
    source.grants = {("sales", "orders"): 0, ("ops", "runs"): 0}
    refused, _ = await _judge([ID, RUN])
    assert (refused.outcome, refused.reason) == ("unable", "access_refused")
    assert source.metadata_reads() == [] and len(source.sent) == 2


async def test_a_failure_is_logged_without_the_drivers_text(
    source: ScriptedSource, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the host or the account of the driver's message reaches the log, or
    when a failure is logged more than once."""
    source.fail["connect"] = DatabaseError(
        "Code: 516. DB::Exception: reader_account: Authentication failed at db.internal.example"
    )
    with caplog.at_level(logging.WARNING):
        await _judge([ID])
    [record] = caplog.records
    assert "stage=connect error=DatabaseError code=516 reason=access_refused" in record.getMessage()
    assert "reader_account" not in caplog.text and "db.internal.example" not in caplog.text


def test_an_outcome_this_build_does_not_know_reads_never_run() -> None:
    """Fails when a newer build's outcome reads as `passed`, when a result whose reason
    this build cannot serve is the state, or when a result of other content or of
    another definition is the state."""
    head = Head(content_sha256="a" * 64, version=3)

    def state(**result: Any) -> str:
        row = {
            "target_sha256": "a" * 64,
            "definition_id": "d1",
            "outcome": "passed",
            "reason": "",
            **result,
        }
        return rules.state_of(head, "a" * 64, "d1", row)

    assert state() == "passed"
    assert state(outcome="drift") == "drift" and state(outcome="unable") == "unable"
    assert state(outcome="unable", reason="timeout") == "unable"
    assert state(outcome="unable", reason="quota_exceeded") == "never_run"
    assert state(outcome="skipped") == "never_run" and state(outcome="") == "never_run"
    assert state(target_sha256="b" * 64) == "never_run"
    assert state(definition_id="d0") == "never_run"
    assert rules.state_of(head, "a" * 64, "d1", None) == "never_run"
    assert rules.state_of(head, "b" * 64, "d1", {"outcome": "passed"}) == "out_of_date"
    assert rules.state_of(Head(unavailable="absent"), "a" * 64, "d1", None) == "missing"


def test_the_claim_of_a_run_hashes_its_target() -> None:
    """Fails when a long or odd `source_uri` reaches the claim's name, or two targets
    share a claim."""
    uri = "wiki://recipes/" + "x/" * 400 + "ö"
    name = rules.run_claim_name("acme", "team", ("document", uri, "-"))
    assert re.fullmatch(r"schema_checks\.run/acme/team/[0-9a-f]{32}", name)
    assert name != rules.run_claim_name("acme", "team", ("memory", uri, "-"))
    assert name != rules.run_claim_name("acme", "team", ("document", uri, "docs"))
