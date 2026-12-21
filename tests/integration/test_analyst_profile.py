"""insights.query's ClickHouse entities under an operator's settings profile, on the test's
own ClickHouse, whose Loom user has access management.

The main profile inherits the operator's profile first, so its settings reach the analyst
and Loom's pins and caps win over it; a profile ClickHouse does not have stops the write
before the stamp, named by its setting; and with an analyst host named, the analyst's
statements run on a client of their own, under their own name."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import ch
from server.core.ch_errors import error_code
from server.insights.app import analysis as app
from server.insights.domain import analysis as boundary
from server.insights.store import analysis as store
from server.settings import settings
from tests.integration import _in_process
from tests.integration._resources import ch_client_from_env

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse settings profiles; chDB runs every statement as its one user"
)


@pytest_asyncio.fixture
async def work(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """An operator's profile that sets a priority and more threads than Loom's cap. The
    analyst is written back without it afterwards, and the profile dropped."""
    raw = ch_client_from_env()
    name = f"analyst_work_{uuid.uuid4().hex[:10]}"
    try:
        raw.command(f"CREATE SETTINGS PROFILE {name} SETTINGS priority = 7, max_threads = 64")
        async with _in_process.stores():
            try:
                yield name
            finally:
                monkeypatch.setattr(settings, "ch_profile_analyst", "")
                await app.rewrite()
    finally:
        raw.command(f"DROP SETTINGS PROFILE IF EXISTS {name}")
        raw.close()


async def _as_analyst(sql: str, **extra: Any) -> tuple[Any, ...]:
    _, _, rows = await store.run_statement(sql, password=app._password(), extra=extra)
    return rows[0]


async def test_the_analyst_runs_under_the_operator_profile_and_loom_wins(
    work: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ch_profile_analyst", work)
    await app.rewrite()
    assert work in await store.own_profiles(password=app._password(), extra={})
    priority, threads, readonly = await _as_analyst(
        "SELECT getSetting('priority'), getSetting('max_threads'), getSetting('readonly')"
    )
    assert int(priority) == 7  # the operator's
    assert int(threads) == settings.ch_analysis_max_threads  # Loom's cap
    assert int(readonly) == 2  # Loom's pin
    # The probe finds the profile among the analyst's and passes every check.
    assert await app._probe() == ("", False, "")


async def test_a_missing_operator_profile_stops_the_write_before_the_stamp(
    work: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ch_profile_analyst", work)
    await app.rewrite()
    stamped = await store.stored_entities(app._names())
    monkeypatch.setattr(settings, "ch_profile_analyst", f"{work}_missing")
    with pytest.raises(DatabaseError) as refused:
        await app.rewrite()
    assert error_code(refused.value) == boundary.PROFILE_MISSING
    assert await store.stored_entities(app._names()) == stamped
    cause, _ = app.shown_cause(refused.value)
    assert cause.endswith("named by LOOM_CH_PROFILE_ANALYST does not exist in ClickHouse")


async def test_a_named_analyst_host_runs_the_statements_on_a_client_of_their_own(
    work: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await app.rewrite()
    # Another name for the same server: what matters is the client the statement takes.
    other = "127.0.0.1" if settings.ch_host == "localhost" else settings.ch_host
    monkeypatch.setattr(settings, "ch_analyst_host", other)
    monkeypatch.setattr(ch, "_analyst", None)
    query_id = f"analyst-host-{uuid.uuid4().hex}"
    try:
        assert await _as_analyst("SELECT 1", query_id=query_id) == (1,)
        assert isinstance(await ch.analyst_client(), ch.AnalystCHClient)
    finally:
        await ch.disconnect_analyst_client()
    raw = ch_client_from_env()
    try:
        raw.command("SYSTEM FLUSH LOGS query_log")
        [(user, agent)] = raw.query(
            "SELECT user, http_user_agent FROM system.query_log "
            "WHERE query_id = {q:String} AND type = 'QueryFinish'",
            parameters={"q": query_id},
        ).result_rows
    finally:
        raw.close()
    assert user == boundary.ANALYST_USER
    assert " analyst " in agent
