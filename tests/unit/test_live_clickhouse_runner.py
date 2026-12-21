"""The ClickHouse runner reads one approved statement raw on the event loop, with its query
id, log comment, quota key and bound parameters, and answers rows only when the read ended
cleanly or Loom stopped it at a bound: an error trailer after rows, a header that drifted
from the spec or a driver error is a fixed failure that holds no upstream text."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from clickhouse_connect import common
from clickhouse_connect.driver._backend.operations import CommandOp, QueryOp
from clickhouse_connect.driver.asyncclient import AsyncClient
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError, ProgrammingError

from server.clients import upstream_draw
from server.core import upstream_budget
from server.core.ch_errors import error_code
from server.core.logging_config import request_id_var
from server.live.app import broker, registrations
from server.live.app.engines import clickhouse
from server.live.app.registrations import Pinned
from server.live.domain import digests, jsonrows
from server.live.domain.model import EngineAnswer, Leg, LegContext, LegFailure, LegResult, Spec
from server.settings import settings
from tests.fixtures.live.clickhouse import (
    ScriptedClient,
    ch_operation,
    clickhouse_registration,
    compact,
    serve,
    source_row,
)
from tests.fixtures.live.registrations import reach

REG = clickhouse_registration()
ROW = source_row(REG)
OP = ch_operation()
HEADER = list(OP.columns)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> ScriptedClient:
    """The client every leg gets, with the stored row and a vetted host behind it."""
    return serve(monkeypatch, ROW, ScriptedClient(compact(HEADER)))


def _leg(leg_id: str = "c0", **kw: Any) -> Leg:
    return Leg(
        id=leg_id,
        registration=REG,
        kind="op",
        runner=clickhouse.run_operation,
        operation=kw.pop("op", OP),
        params=kw.pop("params", {"service": "api"}),
        named=True,
        **kw,
    )


async def _run(*legs: Leg, wait_s: float = 5.0) -> list[LegResult]:
    return await broker.run(list(legs), time.monotonic() + wait_s, reach())


def _ctx(**kw: Any) -> LegContext:
    return LegContext(
        org="acme",
        request_id=kw.pop("request_id", "req-1"),
        index=kw.pop("index", 2),
        deadline=kw.pop("deadline", time.monotonic() + 30),
        request_deadline=time.monotonic() + 31,
        principal="p-alice",
        traceparent=kw.pop("traceparent", ""),
        nonce="0a1b2c3d",
        **kw,
    )


# The settings the target reports, each changeable unless `Wire.readonly` names it.
_TARGET_SETTINGS = ("max_execution_time", "log_comment", "date_time_output_format")


@dataclass
class Wire:
    """A real client whose HTTP requests stop at its transport: each request it sent, and
    the target's answer, a body or an error status with the code it names."""

    sent: list[dict[str, Any]] = field(default_factory=list)
    readonly: set[str] = field(default_factory=set)
    status: int = 200
    body: bytes = b""


class _Response:
    """An HTTP answer as the client's transport reads it."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body
        code = error_code(body.decode()) if status != 200 else None
        self.headers = {"X-ClickHouse-Exception-Code": str(code)} if code else {}
        self.content = SimpleNamespace(iter_any=self._chunks)

    async def _chunks(self) -> AsyncIterator[bytes]:
        yield self.body

    async def read(self) -> bytes:
        return self.body

    def close(self) -> None:
        pass


@pytest.fixture
async def wire(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Wire]:
    """Legs read through a real clickhouse-connect client: its start-up statements answer
    a 25.8 server's version and settings, and each request it sends is kept and answered
    at the transport."""
    held = Wire(body=compact(HEADER, ["2026-01-01", "1"]))

    async def start_up(self: AsyncClient, op: Any) -> Any:
        if isinstance(op, CommandOp):
            return ["25.8.1.1", "UTC"]
        if isinstance(op, QueryOp):
            return [
                {"name": name, "value": "", "readonly": int(name in held.readonly)}
                for name in _TARGET_SETTINGS
            ]
        raise OperationalError("no protocol probe")

    async def request(session: Any, method: str, url: Any, **kw: Any) -> _Response:
        held.sent.append({"method": method, "url": str(url), **kw})
        if held.status == 200 and dict(kw["params"])["query_id"].endswith("_estimate"):
            # An estimate that lists no table: the statement runs unestimated.
            return _Response(200, b"")
        return _Response(held.status, held.body)

    async def leg_row(_: Any) -> Any:
        return ROW

    async def pin(row: Any, host: str | None = None) -> Pinned:
        return Pinned(host or row.host, "203.0.113.7", "")

    async def draw(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(AsyncClient, "_execute_operation", start_up)
    monkeypatch.setattr(aiohttp.ClientSession, "request", request)
    monkeypatch.setattr(registrations, "leg_row", leg_row)
    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(clickhouse, "unseal", lambda purpose, sealed: "secret")
    monkeypatch.setattr(upstream_draw, "draw", draw)
    yield held
    for kept in list(clickhouse._CLIENTS._held.values()):
        await kept.client.close()


async def _direct(leg: Leg, ctx: LegContext) -> EngineAnswer:
    """The runner's answer for one leg, outside the broker, under a lease of its own."""
    with broker.result_lease():
        return await clickhouse.run_operation(leg, ctx)


# ---- what a statement sends


async def test_a_run_sends_bound_parameters_and_its_tags_in_settings(
    client: ScriptedClient,
) -> None:
    client.bodies = [compact(HEADER, ["2026-01-01", "3"])]
    [result] = await _run(_leg(params={"service": "x' OR 1=1 --"}))
    assert result.state == "searched"
    [call] = client.calls
    # The statement is the approved text; the value is a parameter, never in the text.
    assert call["sql"] == OP.body["sql"]
    assert call["parameters"] == {"service": "x' OR 1=1 --"}
    assert call["fmt"] == "JSONCompactEachRowWithNamesAndTypes"
    sent = call["settings"]
    assert sent["query_id"].startswith("loom_") and sent["query_id"].endswith("_0_0_run")
    assert sent["quota_key"] == digests.principal_tag(
        "p-alice@example.com", secret=settings.jwt_secret
    )
    assert json.loads(sent["log_comment"]) == {
        "loom_request": sent["query_id"].split("_")[1],
        "op": "team/events/daily",
        "principal": sent["quota_key"],
    }
    assert sent["date_time_output_format"] == "iso"
    assert "workload_admission_timeout_ms" not in sent
    assert result.stats is not None and result.stats.remote_query_id == sent["query_id"]
    # The client is pinned to the vetted address, waiting past the registration's bound.
    [built] = client.built  # type: ignore[attr-defined]
    assert built["address"] == "203.0.113.7" and built["host"] == "ch.example.com"
    assert built["read_timeout_s"] > REG.limits.max_execution_s


def test_statement_settings_bound_the_run_by_the_deadline_and_the_registration() -> None:
    ctx = _ctx()
    near = clickhouse.statement_settings(ROW, ctx, time.monotonic() + 0.2, "run", op="daily")
    assert near["max_execution_time"] == 1
    far = clickhouse.statement_settings(ROW, ctx, time.monotonic() + 3600, "run", op="daily")
    assert far["max_execution_time"] == int(REG.limits.max_execution_s)
    assert far["query_id"] == "loom_req-1_0a1b2c3d_2_0_run"
    newer = source_row(REG, server_version="26.9.1.1")
    admitted = clickhouse.statement_settings(newer, ctx, time.monotonic() + 10, "run", op="daily")
    assert 9_000 <= admitted["workload_admission_timeout_ms"] <= 10_000


def test_statement_headers_carry_only_a_trace_context() -> None:
    assert clickhouse.statement_headers(_ctx()) == {}
    assert clickhouse.statement_headers(_ctx(traceparent="00-a-b-01")) == {
        "traceparent": "00-a-b-01"
    }


async def test_statement_url_parameters_and_headers(wire: Wire) -> None:
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    answer = await _direct(_leg(), _ctx(traceparent=traceparent))
    assert answer.state == "searched"
    estimated, sent = wire.sent
    # The estimate goes first, with the run's parameters and tags under its own query id.
    assert dict(estimated["params"])["query_id"] == "loom_req-1_0a1b2c3d_2_0_estimate"
    assert dict(estimated["params"])["param_service"] == "api"
    assert estimated["data"].getvalue().decode().startswith("EXPLAIN ESTIMATE ")
    params = dict(sent["params"])
    # The query id and the quota key travel as URL parameters, where ClickHouse reads them.
    assert params.pop("query_id") == "loom_req-1_0a1b2c3d_2_0_run"
    assert params.pop("quota_key") == digests.principal_tag("p-alice", secret=settings.jwt_secret)
    assert (params.pop("param_service"), params.pop("database")) == ("api", "db")
    assert set(params) == {"max_execution_time", "log_comment", "date_time_output_format"}
    assert params["date_time_output_format"] == "iso"
    assert "invalid_setting_action" not in params
    headers = {k.lower(): v for k, v in sent["headers"].items()}
    assert headers["traceparent"] == traceparent
    assert "query_id" not in headers and "quota_key" not in headers
    # Read raw and uncompressed: nothing is decoded off the event loop.
    assert headers["accept-encoding"] == "identity"
    statement = sent["data"].getvalue().decode()
    assert statement.endswith("FORMAT JSONCompactEachRowWithNamesAndTypes")
    assert "api" not in statement


@pytest.mark.parametrize("action", ["error", "send"])
async def test_a_setting_the_target_holds_unchangeable_is_access_denied(
    wire: Wire, action: str
) -> None:
    """Whatever the client's process-wide option: refused in the client, or sent and
    refused by the target."""
    wire.readonly = {"log_comment"}
    wire.status = 500
    wire.body = b"Code: 164. DB::Exception: Cannot modify 'log_comment' setting in readonly mode."
    previous = common.get_setting("invalid_setting_action")
    common.set_setting("invalid_setting_action", action)
    try:
        with pytest.raises(LegFailure) as failed:
            await _direct(_leg(), _ctx())
    finally:
        common.set_setting("invalid_setting_action", previous)
    assert (failed.value.state, failed.value.reason) == ("unavailable", "upstream_error")
    assert failed.value.detail == {"class": "access_denied", "identifier": ""}
    assert len(wire.sent) == (0 if action == "error" else 1)


async def test_run_path_never_uses_the_executor(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow target holds only its leg's task, never a thread Loom's own reads need."""

    def refused(*_: Any, **__: Any) -> Any:
        raise AssertionError("a live read used an executor thread")

    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", refused)
    [read] = await _run(_leg())
    assert read.state == "searched" and read.table is not None
    monkeypatch.setattr(settings, "live_result_max_bytes", 40)
    wire.body = compact(HEADER, *([f"2026-01-{d:02}", str(d)] for d in range(1, 20)))
    [cut] = await _run(_leg(params={"service": "web"}))
    assert (cut.state, cut.reason) == ("cut_off", "bytes")


# ---- what a run answers


async def test_rows_decode_by_column_type(client: ScriptedClient) -> None:
    op = ch_operation(
        columns=(
            ("at", "DateTime64(3, 'UTC')"),
            ("big", "UInt64"),
            ("huge", "Int128"),
            ("price", "Decimal(18, 4)"),
            ("ratio", "Float64"),
            ("tags", "Array(Nullable(UInt64))"),
            ("attrs", "Map(String, Decimal(9, 2))"),
            ("pair", "Tuple(a UInt64, b String)"),
            ("note", "LowCardinality(Nullable(String))"),
        )
    )
    body = (
        b'["at","big","huge","price","ratio","tags","attrs","pair","note"]\n'
        b'["DateTime64(3, \'UTC\')","UInt64","Int128","Decimal(18, 4)","Float64",'
        b'"Array(Nullable(UInt64))","Map(String, Decimal(9, 2))","Tuple(a UInt64, b String)",'
        b'"LowCardinality(Nullable(String))"]\n'
        b'["2026-01-01T00:00:00.250Z","42","170141183460469231731687303715884105727",'
        b'0.0000,0.5,["1",null],{"k":12.50},{"a":"9007199254740993","b":"x"},null]\n'
    )
    client.bodies = [[body]]
    [result] = await _run(_leg(op=op))
    assert result.table is not None
    assert result.table.rows == (
        (
            "2026-01-01T00:00:00.250Z",
            42,
            "170141183460469231731687303715884105727",
            "0.0000",
            0.5,
            [1, None],
            {"k": "12.50"},
            {"a": "9007199254740993", "b": "x"},
            None,
        ),
    )


def test_decode_row_keeps_exact_decimals_and_safe_integers() -> None:
    decode = clickhouse.decode_row(
        ["Decimal(38, 10)", "Int64", "Float32", "Variant(String, UInt64)"]
    )
    assert decode([Decimal("0.0000001000"), "-9007199254740991", None, Decimal("1.5")]) == (
        "0.0000001000",
        -9007199254740991,
        None,
        1.5,
    )
    # A type the parser does not know still answers its values.
    assert clickhouse.decode_row(["Object('json')"])([{"a": Decimal("2.5")}]) == ({"a": 2.5},)


async def test_fields_project_and_reorder_with_their_own_types(client: ScriptedClient) -> None:
    client.bodies = [compact(HEADER, ["2026-01-02", "9007199254740993"])]
    [result] = await _run(_leg(fields=("n", "day")))
    assert result.table is not None
    assert result.table.columns == (("n", "UInt64"), ("day", "Date"))
    assert result.table.rows == (("9007199254740993", "2026-01-02"),)
    assert result.table.total_exact and result.table.total == 1


async def test_rows_split_across_chunks_are_read_whole(client: ScriptedClient) -> None:
    body = compact(HEADER, ["2026-01-01", "1"], ["2026-01-02", "2"])
    client.bodies = [[body[i : i + 7] for i in range(0, len(body), 7)]]
    [result] = await _run(_leg())
    assert result.table is not None and result.table.rows == (("2026-01-01", 1), ("2026-01-02", 2))
    assert client.opened[0].closed


@pytest.mark.parametrize(
    "trailer",
    [
        [b"Code: 241. DB::Exception: Memory limit exceeded at host-a for user loom_reader\n"],
        [b"__exception__\nCode: 241. DB::Exception: Memory limit (for query) exceeded\n"],
        # The marker and its code each split across chunks.
        [b"__excep", b"tion__\nwsdvvcj\nCode: 2", b"41. DB::Exception: Memory limit\n"],
    ],
)
async def test_an_error_after_rows_is_a_failure_never_a_short_answer(
    client: ScriptedClient, trailer: list[bytes]
) -> None:
    client.bodies = [[compact(HEADER, ["2026-01-01", "1"], ["2026-01-02", "2"]), *trailer]]
    [result] = await _run(_leg())
    assert (result.state, result.reason, result.table) == ("unavailable", "upstream_error", None)
    assert result.detail == {"class": "limit", "identifier": ""}
    assert "host-a" not in repr(result) and "loom_reader" not in repr(result)


async def test_a_trailer_with_no_code_in_its_first_bytes_is_class_other(
    client: ScriptedClient,
) -> None:
    padding = b"x" * clickhouse.TRAILER_MAX_BYTES
    client.bodies = [
        [compact(HEADER, ["2026-01-01", "1"]), b"__exception__\n", padding, b"Code: 241.\n"]
    ]
    [result] = await _run(_leg())
    assert (result.state, result.reason, result.table) == ("unavailable", "upstream_error", None)
    assert result.detail == {"class": "other", "identifier": ""}


async def test_a_body_cut_after_a_row_is_a_failure(client: ScriptedClient) -> None:
    client.bodies = [
        [
            compact(HEADER, ["2026-01-01", "1"]),
            aiohttp.ClientPayloadError("Response payload is not completed"),
        ]
    ]
    [result] = await _run(_leg())
    assert (result.state, result.reason, result.table) == ("unavailable", "upstream_error", None)


async def test_a_drifted_header_is_columns_mismatch(client: ScriptedClient) -> None:
    client.bodies = [compact([("day", "Date"), ("n", "UInt32")], ["2026-01-01", 1])]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail["class"] == "columns_mismatch"
    # The statement's own answer: the registration's other operations keep serving.
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_line_past_the_byte_bound_cuts_the_call(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_result_max_bytes", 64)
    client.bodies = [[compact(HEADER, ["2026-01-01", "1"]) + b'["' + b"x" * 200]]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("cut_off", "bytes")
    assert result.table is not None and result.table.rows == (("2026-01-01", 1),)
    assert result.table.total == 2 and not result.table.total_exact


async def test_rows_past_the_byte_bound_stop_the_read(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_result_max_bytes", 40)
    rows = [[f"2026-01-{d:02}", str(d)] for d in range(1, 20)]
    client.bodies = [compact(HEADER, *rows)]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("cut_off", "bytes")
    assert result.table is not None and len(result.table.rows) == 2
    assert client.opened[0].closed


async def test_a_full_process_bound_skips_the_call(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: 0)
    client.bodies = [compact(HEADER, ["2026-01-01", "1"])]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("skipped", "budget")
    assert broker._RESULTS.reserved == 0


_TEXT = ch_operation(columns=(("text", "String"),))


async def test_a_later_refused_chunk_cuts_the_call_with_its_rows(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: jsonrows.RESERVE_CHUNK)
    wide = "x" * (600 * 1024)
    client.bodies = [compact(_TEXT.columns, [wide], [wide], [wide])]
    [result] = await _run(_leg(op=_TEXT))
    assert (result.state, result.reason) == ("cut_off", "bytes")
    assert result.table is not None and result.table.rows == ((wide,),)
    assert result.table.total == 2 and not result.table.total_exact
    assert broker._RESULTS.reserved == 0


async def test_a_wide_row_counts_against_the_process_bound_while_it_is_read(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its bytes are asked for as they arrive, so a row the process has no room for
    stops the read before it is held, let alone parsed."""
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: 2 * jsonrows.RESERVE_CHUNK)
    piece = b"x" * (256 * 1024)
    client.bodies = [[compact(_TEXT.columns), b'["', *([piece] * 40), b'"]\n']]
    [result] = await _run(_leg(op=_TEXT))
    assert (result.state, result.reason) == ("skipped", "budget")
    # Stopped near 2 MiB of the 10 MiB line, and the response closed.
    [body] = client.opened
    assert body.closed and len(body._chunks) > 25


async def test_max_rows_keeps_its_rows_and_proves_one_more(client: ScriptedClient) -> None:
    client.bodies = [compact(HEADER, *([f"2026-01-0{d}", str(d)] for d in range(1, 6)))]
    [result] = await _run(_leg(max_rows=3))
    assert result.state == "searched" and result.table is not None
    assert [n for _, n in result.table.rows] == [1, 2, 3]
    assert (result.table.total, result.table.total_exact) == (4, False)
    assert client.opened[0].closed


@pytest.mark.parametrize(
    ("error", "cls", "identifier"),
    [
        (
            DatabaseError(
                "HTTPDriver for https://ch.example.com:8443 received ClickHouse error code 47\n"
                " Code: 47. DB::Exception: Unknown expression identifier `service` in scope "
                "SELECT ... (UNKNOWN_IDENTIFIER)"
            ),
            "unknown_identifier",
            "service",
        ),
        (
            DatabaseError("Code: 60. DB::Exception: Table db.secret_table does not exist."),
            "unknown_identifier",
            None,
        ),
        (
            ProgrammingError("Setting log_comment is read-only for user loom_reader"),
            "access_denied",
            None,
        ),
        (
            DatabaseError(
                "Code: 164. DB::Exception: loom_reader: Cannot modify 'max_execution_time'"
            ),
            "access_denied",
            None,
        ),
        (aiohttp.ClientPayloadError("Response payload is not completed"), "other", None),
        # An HTTP error status, raised before the first line.
        (DatabaseError("Code: 241. DB::Exception: Memory limit (total) exceeded"), "limit", None),
    ],
)
async def test_a_driver_error_is_a_fixed_class_with_a_declared_identifier(
    client: ScriptedClient, error: Exception, cls: str, identifier: str | None
) -> None:
    client.bodies = [error]
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail == {"class": cls, "identifier": identifier or ""}


async def test_a_dropped_connection_runs_once_more_with_a_new_query_id(
    client: ScriptedClient,
) -> None:
    client.bodies = [
        OperationalError("Network Error: Server disconnected"),
        compact(HEADER, ["2026-01-01", "1"]),
    ]
    [result] = await _run(_leg())
    assert result.state == "searched"
    first, second = (c["settings"]["query_id"] for c in client.calls)
    assert first.endswith("_0_run") and second.endswith("_1_run") and first != second


async def test_a_budget_refusal_sends_nothing(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def denied(*_: Any, **__: Any) -> None:
        raise upstream_draw.BudgetDenied(7.0, datetime.now(UTC), "rate_limited")

    monkeypatch.setattr(upstream_draw, "draw", denied)
    [result] = await _run(_leg())
    assert (result.state, result.retry_after_s) == ("rate_limited", 7)
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert client.calls == []
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_budget_store_that_does_not_answer_sends_nothing(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise upstream_budget.Unavailable("the budget store did not answer")

    monkeypatch.setattr(upstream_draw, "draw", down)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", None)
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert client.calls == []
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_failure_logs_no_host_login_or_value(
    client: ScriptedClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client.bodies = [
        DatabaseError(
            "HTTPDriver for https://ch-secret.example.com:8443 received ClickHouse error code 47"
            "\n Code: 47. DB::Exception: loom_reader: Unknown identifier `zq-canary` in scope "
            "SELECT ... WHERE service = 'zq-canary' (UNKNOWN_IDENTIFIER)"
        )
    ]
    [result] = await _run(_leg(params={"service": "zq-canary"}))
    assert result.detail == {"class": "unknown_identifier", "identifier": ""}
    assert caplog.records
    for secret in ("ch-secret.example.com", "loom_reader", "zq-canary"):
        assert secret not in caplog.text and secret not in repr(result)


async def test_request_errors_leave_the_breaker_closed(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A statement's own answer (a limit, an unknown name, a drifted header) says nothing
    of the source's health; three timeouts open its breaker."""
    monkeypatch.setattr(settings, "live_breaker_failures", 3)
    # Each run draws twice, its estimate and its statement: the default rate holds fewer.
    monkeypatch.setattr(settings, "upstream_budget_unknown_rps", 1000.0)
    limit = DatabaseError("Code: 241. DB::Exception: Memory limit (for query) exceeded")
    unknown = DatabaseError("Code: 47. DB::Exception: Unknown expression identifier `service`")
    drifted = compact([("day", "Date"), ("n", "Float64")], ["2026-01-01", 1.5])
    client.bodies = [limit, limit, limit, limit, unknown, drifted, compact(HEADER)]
    results = [(await _run(_leg()))[0] for _ in range(7)]
    assert [r.detail.get("class") for r in results[:6]] == [
        *(["limit"] * 4),
        "unknown_identifier",
        "columns_mismatch",
    ]
    assert results[6].state == "searched"
    assert broker._breaker(REG).state == "CLOSED"
    client.bodies = [DatabaseError("Code: 209. DB::Exception: Timeout exceeded while reading")]
    timeouts = [(await _run(_leg()))[0] for _ in range(3)]
    assert {r.detail.get("class") for r in timeouts} == {"timeout"}
    [paused] = await _run(_leg())
    assert (paused.state, paused.reason) == ("unavailable", "breaker_open")
    assert len(client.calls) == 10


async def test_query_ids_unique_per_attempt(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests bound to one request id (an SDK's retry) and Loom's own concurrent runs
    each send ids of their own: the target refuses a second running statement with an
    id it already runs."""
    client.bodies = [compact(HEADER, ["2026-01-01", "1"])]
    token = request_id_var.set("req-7")
    try:
        await asyncio.gather(
            _run(_leg(params={"service": "api"})), _run(_leg(params={"service": "web"}))
        )
    finally:
        request_id_var.reset(token)

    async def head(org: str, namespace: str, name: str, **_: Any) -> Any:
        return REG

    async def active_spec(reg: Any) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {OP.id: OP})

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    deadline = time.monotonic() + 5
    served = await asyncio.gather(
        broker.run_service("acme", "team", "events", "daily", {"service": "a"}, deadline),
        broker.run_service("acme", "team", "events", "daily", {"service": "b"}, deadline),
    )
    assert {r.state for r in served} == {"searched"}
    ids = [c["settings"]["query_id"] for c in client.calls]
    assert len(ids) == len(set(ids)) == 4
    assert all(i.startswith("loom_req-7_") for i in ids[:2])
    assert all(i.startswith("loom_svc_") for i in ids[2:])


async def test_a_refused_pin_refuses_the_leg(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(row: Any, host: str | None = None) -> Pinned:
        return Pinned(row.host, "", "the host resolves to a private address")

    monkeypatch.setattr(registrations, "pin", refused)
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert client.calls == []
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_hanging_target_is_cut_at_the_deadline(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(sql: str, **kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "raw_stream", hang)
    started = time.monotonic()
    [result] = await _run(_leg(), wait_s=0.6)
    assert (result.state, result.reason) == ("cut_off", "deadline")
    assert time.monotonic() - started < 1.5


async def test_a_timeout_of_the_clients_own_is_the_targets_not_the_deadline(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A target that took the connection but stalled its start-up fails long before the
    call's deadline: no longer deadline would help."""

    async def stalled(target: Any, **kw: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", stalled)
    [result] = await _run(_leg(), wait_s=30)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail == {"class": "timeout", "identifier": ""}


# ---- clients


async def test_one_client_per_source_generation_and_host_and_older_ones_close(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[ScriptedClient] = []

    async def build(target: Any, **kw: Any) -> ScriptedClient:
        clients.append(ScriptedClient(compact(HEADER)))
        return clients[-1]

    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", build)
    pinned = Pinned("ch.example.com", "203.0.113.7", "")
    first = await clickhouse._CLIENTS.get(ROW, pinned)
    assert await clickhouse._CLIENTS.get(ROW, pinned) is first
    assert first.users == 2
    clickhouse._CLIENTS.release(first)
    newer = source_row(REG, generation=2)
    second = await clickhouse._CLIENTS.get(newer, pinned)
    assert second is not first and first.retired
    # Still read through: it closes when its last reader leaves.
    await _settle()
    assert not clients[0].closed
    clickhouse._CLIENTS.release(first)
    await _settle()
    assert clients[0].closed and not clients[1].closed


async def test_a_client_retired_before_its_caller_resumes_is_built_again(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A newer generation's build that ends in the step after an older one's retires the
    older client before its caller resumes: the caller never reads through it. The client
    built again serves that caller alone and closes when it is done, beside the newer
    generation's."""
    gate = asyncio.Event()
    clients: list[ScriptedClient] = []

    async def build(target: Any, **kw: Any) -> ScriptedClient:
        await gate.wait()
        clients.append(ScriptedClient(compact(HEADER)))
        return clients[-1]

    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", build)
    pinned = Pinned("ch.example.com", "203.0.113.7", "")
    older = asyncio.ensure_future(clickhouse._CLIENTS.get(ROW, pinned))
    newer = asyncio.ensure_future(clickhouse._CLIENTS.get(source_row(REG, generation=2), pinned))
    await _settle()
    gate.set()
    held, current = await asyncio.gather(older, newer)
    await _settle()
    assert len(clients) == 3 and clients[0].closed
    assert held.client is clients[2] and not held.retired and held.users == 1
    assert list(clickhouse._CLIENTS._held.values()) == [current]
    clickhouse._CLIENTS.release(held)
    clickhouse._CLIENTS.release(current)
    await _settle()
    assert clients[2].closed and not clients[1].closed


async def test_the_least_recently_used_client_is_evicted(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[ScriptedClient] = []

    async def build(target: Any, **kw: Any) -> ScriptedClient:
        clients.append(ScriptedClient(compact(HEADER)))
        return clients[-1]

    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", build)
    monkeypatch.setattr(clickhouse, "_CLIENTS", clickhouse._Clients(max_clients=2))
    for host in ("a.example.com", "b.example.com", "c.example.com"):
        clickhouse._CLIENTS.release(
            await clickhouse._CLIENTS.get(ROW, Pinned(host, "203.0.113.7", ""))
        )
    await _settle()
    assert [c.closed for c in clients] == [True, False, False]


async def test_a_credential_that_cannot_be_opened_refuses_the_leg(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clickhouse, "unseal", lambda purpose, sealed: "")
    [result] = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "registration_refused")


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)
