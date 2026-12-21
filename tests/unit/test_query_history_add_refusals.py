"""`knowledge.query_history.add` answers a probe failure its caller corrects with a 422
in fixed words and stores nothing; any other probe failure stays a 500.

Each failure is the exception the driver raises for it, with the caller's account,
address and password in its text, so an answer or a log line built from that text
fails here. The op runs behind the HTTP transport, which makes the status and the logs."""

from __future__ import annotations

import logging
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core import instances, leases
from server.core.errors import OverloadedError
from server.knowledge.api.models_query_history import (
    QueryHistoryAddInput,
    QueryHistoryListInput,
    QueryHistoryRemoveInput,
    QueryHistorySource,
)
from server.knowledge.app import query_history_sources as sources
from server.knowledge.store import query_history_remote as remote
from server.operations.base import Operation, Role
from server.transport import http as http_mod
from tests.unit.definition_queue_fake import install

HOST, ADDRESS, PORT = "db.example", "203.0.113.7", 18443
USER, PASSWORD = "reader_account", "p4ss-of-the-reader"
URL = f"https://{USER}:{PASSWORD}@{HOST}:{PORT}"
PATH = "/v1/knowledge.query_history.add"
# The caller's own values and the driver's words: none may reach an answer or a log line.
PRIVATE = (PASSWORD, USER, HOST, ADDRESS, "DB::Exception", "Network Error", "Cannot connect")
# The registration's own probe; the `registry` fixture stands a scripted one in for it.
PROBE = sources.probe


def registration(name: str) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "name": name,
        "host": HOST,
        "port": PORT,
        "user": USER,
        "password": PASSWORD,
        "databases": ["sales"],
    }


def clickhouse_error(code: int, name: str, text: str) -> DatabaseError:
    """ClickHouse's refusal as the driver raises it: the code and the name as attributes,
    the server's text and the request URL in the message."""
    return DatabaseError(
        f"Received ClickHouse exception, code: {code}, server response: Code: {code}. "
        f"DB::Exception: {text} ({name}) (version 26.1.1.1) (for url {URL})",
        code=code,
        name=name,
    )


def network_error(cause: BaseException) -> OperationalError:
    """The driver's wrap of a failure of its transport: `OperationalError` raised from it."""
    error = OperationalError(f"Network Error: {cause}")
    error.__cause__ = cause
    return error


def connect_failure(errno: int, why: str) -> aiohttp.ClientConnectorError:
    key = ConnectionKey(HOST, PORT, True, True, None, None, None)
    return aiohttp.ClientConnectorError(key, OSError(errno, f"{why} ('{ADDRESS}', {PORT})"))


@pytest.fixture
async def registry(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handler over a recording store, holding one source a passing probe registered:
    a refusal that still wrote would add a second row."""
    state = SimpleNamespace(rows=[], failure=None, events=[], fleet=[sources.QUERY_LOG_MIGRATION])
    install(monkeypatch)

    async def read_live(ch: Any, **kw: Any) -> list[dict[str, Any]]:
        """The schema version of each live replica, or the failure of the read."""
        if isinstance(state.fleet, Exception):
            raise state.fleet
        return [{"schema_version": version} for version in state.fleet]

    async def probe(row: dict[str, Any]) -> None:
        if state.failure is not None:
            raise state.failure

    async def insert(row: dict[str, Any], **kw: Any) -> None:
        state.rows.append(dict(row))

    @asynccontextmanager
    async def claim(*args: Any, **kw: Any) -> Any:
        yield True

    monkeypatch.setattr(leases, "holding", claim)
    monkeypatch.setattr(sources.settings, "knowledge_query_history_enabled", True)
    monkeypatch.setattr(sources, "require_draft_fleet", AsyncMock())
    monkeypatch.setattr(sources, "get_client", lambda: object())
    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(sources, "probe", probe)
    monkeypatch.setattr(sources, "seal", lambda *args: "sealed-password")
    monkeypatch.setattr(sources, "writer_actor", lambda *args: "user:admin")
    monkeypatch.setattr(sources.repo, "find", AsyncMock(return_value=None))
    monkeypatch.setattr(sources.repo, "list_sources", AsyncMock(return_value=[]))
    monkeypatch.setattr(sources.repo, "next_source_version", AsyncMock(return_value=1))
    monkeypatch.setattr(sources.repo, "insert", insert)
    await sources.handle_add(QueryHistoryAddInput(**registration("kept")))
    assert [row["name"] for row in state.rows] == ["kept"]
    return state


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, registry: Any) -> TestClient:
    """The op's handler behind the HTTP transport, with no ClickHouse and no token."""
    op = Operation(
        name="knowledge.query_history.add",
        input_model=QueryHistoryAddInput,
        output_model=QueryHistorySource,
        handler=sources.handle_add,
        idempotent=False,
        required_role=Role.VIEWER,
    )
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **kw: registry.events.append(kw))
    # The op's rate buckets live in the process and outlast a test.
    monkeypatch.setattr(http_mod.gates, "rate_limit", lambda *a, **kw: None)
    monkeypatch.setattr(http_mod.settings, "auth_required", False)
    monkeypatch.setattr(
        type(http_mod.settings), "auth_actually_required", lambda self: False, raising=False
    )
    app = FastAPI()
    app.add_api_route(op.http_path, http_mod._make_endpoint(op), methods=["POST"])
    return TestClient(app, raise_server_exceptions=False)


def refused(
    api: TestClient, registry: Any, caplog: pytest.LogCaptureFixture, failure: BaseException
) -> str:
    """Register a second source whose probe raises `failure`: a 422 `VALIDATION_FAILED`
    that stores nothing, with none of the caller's values or the driver's words in the
    answer, a log line or the refusal the ledger row is written from. Returns the sentence."""
    registry.failure = failure
    with caplog.at_level(logging.DEBUG):
        answer = api.post(PATH, json=registration("second"))
    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert set(detail) == {"code", "message"} and detail["code"] == "VALIDATION_FAILED"
    [event] = registry.events
    assert event["error_code"] == "VALIDATION_FAILED" and str(event["error"]) == detail["message"]
    # What a handler that logged the refusal with its traceback would print.
    printed = "".join(traceback.format_exception(event["error"]))
    for text in (answer.text, caplog.text, printed):
        assert [word for word in PRIVATE if word in text] == []
    assert str(PORT) not in answer.text
    assert [row["name"] for row in registry.rows] == ["kept"]
    return str(detail["message"])


@pytest.mark.parametrize(
    ("code", "name"),
    [
        (516, "AUTHENTICATION_FAILED"),
        (194, "REQUIRED_PASSWORD"),
        (193, "WRONG_PASSWORD"),
        (192, "UNKNOWN_USER"),
    ],
)
def test_a_refused_login_answers_422_and_names_no_credential(
    api: TestClient, registry: Any, caplog: pytest.LogCaptureFixture, code: int, name: str
) -> None:
    """Fails when the status is 500, or when the answer, a log line or the refusal's
    traceback holds the password, the account, the address or the driver's text."""
    failure = clickhouse_error(
        code,
        name,
        f"{USER}: Authentication failed: password is incorrect, or there is no user with "
        "such name.",
    )
    assert refused(api, registry, caplog, failure) == "the source refused the login"


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(
            network_error(connect_failure(111, "Connect call failed")), id="refused-connection"
        ),
        pytest.param(network_error(connect_failure(113, "No route to host")), id="no-route"),
        pytest.param(
            network_error(aiohttp.ConnectionTimeoutError(f"Connection timeout to host {URL}")),
            id="connect-timeout",
        ),
        pytest.param(network_error(TimeoutError()), id="transport-timeout"),
        pytest.param(TimeoutError(), id="read-deadline"),
    ],
)
def test_an_unreachable_host_answers_422(
    api: TestClient, registry: Any, caplog: pytest.LogCaptureFixture, failure: BaseException
) -> None:
    """Fails when a refused connection, an address with no route or a timeout answers
    500, or names the address it was sent."""
    assert refused(api, registry, caplog, failure) == "the source could not be reached"


def test_a_source_without_a_query_log_answers_422(
    api: TestClient, registry: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a source that answers and keeps no `system.query_log` reads as a server
    fault."""
    failure = clickhouse_error(
        60, "UNKNOWN_TABLE", "Unknown table expression identifier 'system.query_log'."
    )
    assert refused(api, registry, caplog, failure) == "the source has no readable query log"


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(
            clickhouse_error(241, "MEMORY_LIMIT_EXCEEDED", "Query memory limit exceeded."),
            id="source-state",
        ),
        pytest.param(
            OperationalError(f"HTTP driver received HTTP status 503 (for url {URL})"),
            id="proxy-status",
        ),
        pytest.param(
            network_error(aiohttp.ClientPayloadError("Response payload is not completed")),
            id="broken-answer",
        ),
        pytest.param(RuntimeError("the probe failed in its own code"), id="probe-fault"),
    ],
)
def test_an_unknown_probe_failure_stays_500_and_stores_nothing(
    api: TestClient, registry: Any, caplog: pytest.LogCaptureFixture, failure: BaseException
) -> None:
    """Fails when a row is written, or when a failure the probe cannot place is swallowed
    or answered as the caller's mistake."""
    registry.failure = failure
    with caplog.at_level(logging.ERROR, logger="server.transport.http"):
        answer = api.post(PATH, json=registration("second"))
    assert answer.status_code == 500, answer.text
    detail = answer.json()["detail"]
    assert detail["code"] == "INTERNAL_ERROR"
    assert detail["message"] == f"internal error; request_id={detail['request_id']}"
    # The failure itself reaches the transport, which logs it with its traceback.
    [record] = [r for r in caplog.records if "op.internal_error" in r.getMessage()]
    assert record.exc_info is not None and record.exc_info[1] is failure
    assert [row["name"] for row in registry.rows] == ["kept"]


# --- a source for schema checks only ---------------------------------------------------


def check_only(name: str, **fields: Any) -> QueryHistoryAddInput:
    return QueryHistoryAddInput(**{**registration(name), "query_log": False, **fields})


def scripted_source(monkeypatch: pytest.MonkeyPatch, grant: str) -> list[str]:
    """The registration's own probe over a source that answers `grant` to both grant
    reads and no role: returns the list each statement it runs is appended to."""
    statements: list[str] = []

    @asynccontextmanager
    async def connection(source: Any) -> Any:
        yield object()

    async def query(client: Any, sql: str, params: Any = None) -> Any:
        statements.append(sql)
        return [{"GRANTS": grant}] if sql.startswith("SHOW GRANTS") else []

    monkeypatch.setattr(remote, "connection", connection)
    monkeypatch.setattr(remote, "query", query)
    monkeypatch.setattr(sources, "probe", PROBE)
    return statements


async def test_a_check_only_add_is_accepted_with_drafting_off(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the deployment's drafting switch still gates a source that is never
    read for drafts."""
    monkeypatch.setattr(sources.settings, "knowledge_query_history_enabled", False)
    added = await sources.handle_add(check_only("checks"))
    assert added.query_log is False
    assert [(row["name"], row["query_log"]) for row in registry.rows] == [
        ("kept", True),
        ("checks", False),
    ]


async def test_a_check_only_probe_never_reads_the_query_log(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the probe of a source for schema checks only runs the query-log read,
    which would refuse a credential that holds no grant on the log."""
    statements = scripted_source(monkeypatch, "GRANT SELECT ON sales.* TO reader_account")
    await sources.handle_add(check_only("checks"))
    assert statements == [
        "SHOW GRANTS",
        "SHOW GRANTS FINAL",
        "SELECT role_name, with_admin_option FROM system.enabled_roles",
    ]
    statements.clear()
    await sources.handle_add(QueryHistoryAddInput(**registration("drafts")))
    assert len(statements) == 4 and "system.query_log" in statements[3]


async def test_a_check_only_add_still_refuses_a_credential_that_can_write(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source for schema checks only skips the read-only grant review."""
    scripted_source(monkeypatch, "GRANT SELECT, INSERT ON sales.* TO reader_account")
    with pytest.raises(sources.ValidationError) as refused:
        await sources.handle_add(check_only("checks"))
    assert refused.value.message.startswith("query history requires a read-only credential: ")
    assert "INSERT" in refused.value.message
    assert [row["name"] for row in registry.rows] == ["kept"]


async def test_a_check_only_add_refuses_a_cluster(registry: Any) -> None:
    """Fails when a source for schema checks only names a cluster: the cluster is how
    the log is read, and the grant review would then admit REMOTE."""
    with pytest.raises(sources.ValidationError) as refused:
        await sources.handle_add(check_only("checks", cluster="main"))
    assert refused.value.message == "cluster: a source for schema checks only names no cluster"
    assert [row["name"] for row in registry.rows] == ["kept"]


async def test_a_drafting_add_is_still_refused_with_drafting_off(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a drafting source can be registered where the operator left drafting
    off, with the field sent or left out."""
    monkeypatch.setattr(sources.settings, "knowledge_query_history_enabled", False)
    for body in (registration("second"), {**registration("second"), "query_log": True}):
        with pytest.raises(sources.ValidationError) as refused:
            await sources.handle_add(QueryHistoryAddInput(**body))
        assert refused.value.message == "query history is disabled on this deployment"
    assert [row["name"] for row in registry.rows] == ["kept"]


async def test_an_older_replica_refuses_a_check_only_add(registry: Any) -> None:
    """Fails when a source for schema checks only is stored while a live replica
    predates the column: that replica's worker would read the source for drafts."""
    registry.fleet = [sources.QUERY_LOG_MIGRATION, sources.QUERY_LOG_MIGRATION - 1]
    with pytest.raises(OverloadedError) as refused:
        await sources.handle_add(check_only("checks"))
    assert refused.value.extra == {"retry_after_s": 30}
    assert refused.value.message == (
        "not every replica knows a source for schema checks only; retry after the rollout"
    )
    assert [row["name"] for row in registry.rows] == ["kept"]
    # A drafting source is the form that replica knows: it is stored.
    await sources.handle_add(QueryHistoryAddInput(**registration("drafts")))
    assert [row["name"] for row in registry.rows] == ["kept", "drafts"]


async def test_a_replica_that_joins_during_the_probe_refuses_a_check_only_add(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the fleet is not read again under the namespace's lease."""

    async def probe(row: dict[str, Any]) -> None:
        registry.fleet = [sources.QUERY_LOG_MIGRATION - 1]

    monkeypatch.setattr(sources, "probe", probe)
    with pytest.raises(OverloadedError):
        await sources.handle_add(check_only("checks"))
    assert [row["name"] for row in registry.rows] == ["kept"]


async def test_an_unread_fleet_refuses_a_check_only_add(registry: Any) -> None:
    """Fails when a fleet that cannot be read, or that has no live replica, lets the
    add through."""
    for fleet in (RuntimeError("no heartbeat table"), []):
        registry.fleet = fleet
        with pytest.raises(OverloadedError) as refused:
            await sources.handle_add(check_only("checks"))
        assert refused.value.extra == {"retry_after_s": 30}
    assert [row["name"] for row in registry.rows] == ["kept"]


def test_the_fleet_gate_names_this_migration() -> None:
    """Fails when the column's migration is renumbered and the gate still opens at the
    old number."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [made] = [
        p.name
        for p in migrations.glob("*.sql")
        if "query_history_sources ADD COLUMN IF NOT EXISTS query_log" in p.read_text()
    ]
    assert made == f"{sources.QUERY_LOG_MIGRATION}_query_history_sources_query_log.sql"


async def test_add_and_list_serve_the_stored_form(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer of an add or a list drops the form, or when a row stored
    before the column reads as anything but a drafting source."""
    added = await sources.handle_add(check_only("checks"))
    assert added.model_dump()["query_log"] is False
    before_the_column = {k: v for k, v in registry.rows[0].items() if k != "query_log"}
    monkeypatch.setattr(
        sources.repo,
        "list_sources",
        AsyncMock(return_value=[before_the_column, registry.rows[1]]),
    )
    listed = await sources.handle_list(QueryHistoryListInput(org="o", namespace="n"))
    assert [(s["name"], s["query_log"]) for s in listed.model_dump()["sources"]] == [
        ("kept", True),
        ("checks", False),
    ]


async def test_a_remove_keeps_the_stored_form(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the tombstone of a source for schema checks only reads as a drafting
    source's."""
    await sources.handle_add(check_only("checks"))
    monkeypatch.setattr(sources.repo, "find", AsyncMock(return_value=dict(registry.rows[1])))
    removed = await sources.handle_remove(
        QueryHistoryRemoveInput(org="o", namespace="n", name="checks")
    )
    assert removed.removed
    tombstone = registry.rows[-1]
    assert tombstone["tombstoned_at"] is not None and tombstone["query_log"] is False
