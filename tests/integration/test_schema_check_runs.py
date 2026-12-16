"""Runs of a schema check against a real source: the test's ClickHouse, reached through
a relay the test closes, opens again or stalls. The handlers run in the pytest process,
because the suite's server allows no source on a local address; the recipe and its
check are written over HTTP, and another tenant's reads go over HTTP too. A report
that cites a result as evidence is filed and read over HTTP. The weekly reminder's
pass runs in the pytest process too, and the task it posts is read over HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core.datetimes import naive_utc_now
from server.core.errors import LoomServerError, OverloadedError, PreconditionFailedError
from server.knowledge.api.models_schema_checks import (
    SchemaCheckRunInput,
    SchemaCheckRunOutput,
)
from server.knowledge.domain import schema_checks as rules
from server.memory.domain import reminders as reminder_rules
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration._schema_checks import CheckedSource
from tests.integration._spawn import loom_server
from tests.integration.test_namespace_reminder import NOTHING_ELSE, passes_of
from tests.integration.test_schema_checks import (
    AGENT,
    ZERO_UUID,
    _post,
    _rows,
    _settled,
    _Team,
    reminded,
    reminders_of,
)
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.lite_differs(
    "signs in as another ClickHouse account; chDB runs every statement as one user"
)

KEY = "recipes/daily-users"


class _Checked:
    """A team whose shared memory `recipes/daily-users` names a column of the source
    and carries a check of that column, on a registration for schema checks only."""

    def __init__(self, team: _Team, source: CheckedSource, models: list[str]) -> None:
        self.team, self.source, self.models = team, source, models
        self.admin = principal("admin", org=team.org, namespaces=(team.ns,), subject="lead")
        self.runner = principal("writer", org=team.org, namespaces=(team.ns,), subject="runner")

    async def register(self) -> None:
        from server.knowledge.api.models_query_history import QueryHistoryAddInput
        from server.knowledge.app.query_history_sources import handle_add

        with acting_as(self.admin):
            await handle_add(QueryHistoryAddInput(**self.team.base, **self.source.registration()))

    async def unregister(self) -> None:
        from server.knowledge.api.models_query_history import QueryHistoryRemoveInput
        from server.knowledge.app.query_history_sources import handle_remove

        with acting_as(self.admin):
            await handle_remove(QueryHistoryRemoveInput(**self.team.base, name="warehouse"))

    async def recipe(self, column: str = "user_id", key: str = KEY) -> str:
        """Write the recipe naming `column` and return the hash memory.get serves."""
        value = (
            f"Daily users: SELECT count() FROM {self.source.database}.events "
            f"GROUP BY {self.source.database}.events.{column}. Note {uuid.uuid4().hex}."
        )
        await asyncio.to_thread(
            self.team.call, "memory.set", agent=AGENT, memory_key=key, value=value
        )
        got = await asyncio.to_thread(self.team.call, "memory.get", agent=AGENT, memory_key=key)
        return str(got["content_sha256"])

    async def attach(self, sha: str, column: str = "user_id", **target: Any) -> dict[str, Any]:
        body = {
            **self.team.target(KEY),
            "source": "warehouse",
            "objects": [self.source.column(column)],
            "if_match_sha256": sha,
            **target,
        }
        out = await asyncio.to_thread(self.team.call, "knowledge.schema_checks.set", **body)
        return dict(out["item"])

    async def run(self, **target: Any) -> SchemaCheckRunOutput:
        """One run in this process, as the writer `runner`."""
        from server.knowledge.app.schema_checks import handle_schema_checks_run

        body = {**self.team.base, **self.team.target(KEY), **target}
        with acting_as(self.runner):
            return await handle_schema_checks_run(SchemaCheckRunInput(**body))

    async def get(self, **fields: Any) -> dict[str, Any]:
        body = {**self.team.target(KEY), **fields}
        return await asyncio.to_thread(self.team.call, "knowledge.schema_checks.get", **body)

    def results(self) -> list[dict[str, Any]]:
        return [r for r in _rows(self.team.ch, self.team.org) if r["event"] == "result"]


@pytest_asyncio.fixture
async def checked(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Checked]:
    """The source, the team, the registration, the recipe and its check. The run
    interval is off except where a test is about it, and the model client getter
    counts."""
    from server.core.ch import get_client
    from server.llm import client as llm_client
    from server.llm.fake import FakeLLMClient
    from server.settings import settings

    models: list[str] = []

    class Counting(FakeLLMClient):
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            models.append(user)
            return await super().complete(system, user, **kw)

    monkeypatch.setattr(llm_client, "get_llm_client", Counting)
    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    monkeypatch.setattr(rules, "MIN_RUN_INTERVAL_S", 0)
    store = get_client()
    await store.connect()
    source = CheckedSource(ch_client)
    try:
        team = await asyncio.to_thread(
            _Team, control_plane_url, mint_test_token, ch_client, "checks-run"
        )
        made = _Checked(team, source, models)
        await made.register()
        await made.attach(await made.recipe())
        yield made
    finally:
        source.drop()
        await store.disconnect()


def _row_of(checked: _Checked, out: SchemaCheckRunOutput, **columns: Any) -> dict[str, Any]:
    """The stored row a run's answer describes."""
    result = out.result
    return {
        "namespace": checked.team.ns,
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "target_kind": "memory",
        "target_key": KEY,
        "event": "result",
        "event_id": result.result_id,
        "definition_id": out.item.definition_id,
        "target_sha256": columns.pop("target_sha256"),
        "target_version": result.target_version,
        "source_name": "warehouse",
        "source_id": result.source_id or ZERO_UUID,
        "objects": "[]",
        "outcome": result.outcome,
        "reason": result.reason or "",
        "ok_count": result.ok_count,
        "evidence": json.dumps([f.model_dump() for f in result.findings], separators=(",", ":")),
        "actor": "process:runner",
        "source_class": "derived",
        "at": result.checked_at.astimezone(UTC).replace(tzinfo=None),
        **columns,
    }


@pytest.mark.asyncio
async def test_a_declared_column_that_exists_passes(checked: _Checked, ch_client: Any) -> None:
    """Once for the shared memory and once for a document of the namespace: the run
    answers `passed`, and the stored row is read back and compared in every field."""
    sha = (await asyncio.to_thread(checked.team.call, "memory.get", agent=AGENT, memory_key=KEY))[
        "content_sha256"
    ]
    out = await checked.run()
    result = out.result
    assert (result.outcome, result.reason, result.findings, result.ok_count) == (
        "passed",
        None,
        [],
        1,
    )
    assert (result.of_current_content, result.of_current_definition) == (True, True)
    assert (result.checked_by, result.source) == ("process:runner", "warehouse")
    assert result.target_version_text == str(result.target_version)
    assert uuid.UUID(result.source_id).int != 0
    assert (out.item.state, out.item.last_result.result_id) == ("passed", result.result_id)  # type: ignore[union-attr]
    assert sha not in out.model_dump_json()
    [stored] = checked.results()
    assert stored == _row_of(checked, out, target_sha256=sha)
    served = await checked.get()
    assert served["results"] == [result.model_dump(mode="json")]
    assert served["item"] == out.item.model_dump(mode="json") and served["next_before"] is None

    uri = "handbook/daily-users.md"
    text = f"Daily users read {checked.source.database}.events.user_id. Note {uuid.uuid4().hex}."
    await asyncio.to_thread(
        checked.team.call, "knowledge.add", source_uri=uri, title="Daily users", content=text
    )
    read = await asyncio.to_thread(checked.team.call, "knowledge.get", source_uri=uri)
    document = {"target_kind": "document", "target_key": uri}
    await checked.attach(read["content_sha256"], **document)
    of_document = await checked.run(**document)
    assert (of_document.result.outcome, of_document.item.agent) == ("passed", "-")
    [row] = [r for r in checked.results() if r["target_kind"] == "document"]
    assert row == _row_of(
        checked,
        of_document,
        target_sha256=read["content_sha256"],
        target_kind="document",
        target_key=uri,
        agent="-",
    )
    listed = await asyncio.to_thread(checked.team.call, "knowledge.schema_checks.list")
    assert listed["counts"] == {"total": 2, "by_state": {"passed": 2}}
    assert all("findings" not in item["last_result"] for item in listed["items"])
    assert checked.models == []


@pytest.mark.asyncio
async def test_a_renamed_column_reads_drift_and_names_it(checked: _Checked, ch_client: Any) -> None:
    """Fails when a rename on the source still reads `passed`, or the finding names
    anything but the declared column."""
    assert (await checked.run()).result.outcome == "passed"
    ch_client.command(
        f"ALTER TABLE {checked.source.database}.events RENAME COLUMN user_id TO account_id"
    )
    out = await checked.run()
    assert (out.result.outcome, out.result.reason, out.result.ok_count) == ("drift", None, 0)
    assert [f.model_dump() for f in out.result.findings] == [
        {
            "database": checked.source.database,
            "table": "events",
            "column": "user_id",
            "finding": "column_missing",
            "expected": "UInt",
            "live_type": "",
        }
    ]
    assert "account_id" not in out.model_dump_json()
    assert (await checked.get())["item"]["state"] == "drift"


@pytest.mark.asyncio
async def test_a_drift_result_reaches_next_weeks_reminder(
    checked: _Checked, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check that drifted is missing from the next week's task or causes
    no post, when a check that passed causes one, when a second pass posts again, or
    when a token of another organization reads the task."""
    team = checked.team
    inbox = await asyncio.to_thread(reminded, team)
    passes = await passes_of(team.org, monkeypatch)
    now = naive_utc_now()
    nothing = {"namespaces": 1, "posted": 0, "cancelled": 0, "skipped": 0, "busy": 0, "failed": 0}

    # This week the check passes: nothing waits and nothing is posted.
    assert (await checked.run()).result.outcome == "passed"
    assert await passes(now) == nothing
    assert await asyncio.to_thread(reminders_of, team, inbox) == []

    ch_client.command(
        f"ALTER TABLE {checked.source.database}.events RENAME COLUMN user_id TO account_id"
    )
    assert (await checked.run()).result.outcome == "drift"
    later = now + timedelta(days=7)
    assert await passes(later) == {**nothing, "posted": 1}
    (task,) = await asyncio.to_thread(reminders_of, team, inbox)
    got = await asyncio.to_thread(team.call, "task.get", task_id=task["task_id"])
    brief = got["task"]["brief"]
    assert brief["waiting"] == {**NOTHING_ELSE, "schema_checks_failing": 1}
    assert brief["objective"] == (
        f"Waiting in {team.ns}: 1 schema check failed or went out of date."
    )
    assert brief["week"] == reminder_rules.week_key(later)
    # The task holds the number alone: no key, source or column of the check.
    for word in (KEY, "warehouse", checked.source.database, "user_id"):
        assert word not in json.dumps(got["task"])

    # A second pass of the week posts none.
    assert await passes(later + timedelta(hours=1)) == nothing
    assert len(await asyncio.to_thread(reminders_of, team, inbox)) == 1

    # Another organization's token reads no task of this one: the gate refuses the org
    # it does not hold, and its own org holds neither the task nor the inbox.
    stranger = unique_org("checks-reminder-other")
    token = mint_test_token(org=stranger, namespaces=["*"], roles=["admin"], subject="x")
    for org, statuses in ((team.org, (403, 403)), (stranger, (200, 404))):
        body = {"org": org, "namespace": team.ns}
        by_id = await asyncio.to_thread(
            _post, team.url, token, "task.get", {**body, "task_id": task["task_id"]}
        )
        listed = await asyncio.to_thread(
            _post, team.url, token, "task.list", {**body, "inbox": inbox}
        )
        assert (by_id.status_code, listed.status_code) == statuses, (by_id.text, listed.text)
        if by_id.status_code == 200:
            assert (by_id.json()["found"], by_id.json()["task"]) == (False, None)
        for answer in (by_id, listed):
            assert "schema_checks_failing" not in answer.text and "Waiting in" not in answer.text


@pytest.mark.asyncio
async def test_a_revoked_grant_reads_access_refused_not_drift(checked: _Checked) -> None:
    """Fails when a table the account can no longer read is reported as dropped."""
    checked.source.revoke()
    out = await checked.run()
    assert (out.result.outcome, out.result.reason) == ("unable", "access_refused")
    assert [f.finding for f in out.result.findings] == ["not_granted"]
    checked.source.grant()
    assert (await checked.run()).result.outcome == "passed"


@pytest.mark.asyncio
async def test_a_stopped_source_reads_source_unavailable(checked: _Checked) -> None:
    """The relay is closed: fails when an unreachable source reads as drift, or the
    next run after it opens does not pass."""
    checked.source.relay.close()
    out = await checked.run()
    assert (out.result.outcome, out.result.reason) == ("unable", "source_unavailable")
    assert (out.result.findings, out.result.ok_count) == ([], 0)
    checked.source.relay.open()
    assert (await checked.run()).result.outcome == "passed"


@pytest.mark.asyncio
async def test_a_failed_grant_read_reads_grants_unreadable(
    checked: _Checked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection drops on the first grant check and everything else reaches the
    real source: fails when the run then judges the table."""
    from clickhouse_connect.driver.exceptions import OperationalError

    from server.knowledge.store import query_history_remote

    real = query_history_remote.connection

    @asynccontextmanager
    async def dropping(source: dict[str, Any]) -> AsyncIterator[Any]:
        async with real(source) as client:
            query = client.query

            async def first_grant_fails(sql: str, *args: Any, **kw: Any) -> Any:
                if sql.startswith("CHECK GRANT"):
                    await client.close()
                    raise OperationalError("the connection was closed")
                return await query(sql, *args, **kw)

            client.query = first_grant_fails
            yield client

    monkeypatch.setattr(query_history_remote, "connection", dropping)
    out = await checked.run()
    assert (out.result.outcome, out.result.reason) == ("unable", "grants_unreadable")
    assert out.result.findings == []


@pytest.mark.asyncio
async def test_a_source_that_accepts_and_never_answers_reads_timeout(
    checked: _Checked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relay stalls under a read timeout of 2 seconds: fails when the outcome is
    not `timeout`, or the source read outlasts the timeout by a second."""
    from server.knowledge.app import schema_checks as app
    from server.settings import settings

    read, took = app.schema_check_remote.read, []

    async def timed(*args: Any) -> Any:
        began = time.monotonic()
        try:
            return await read(*args)
        finally:
            took.append(time.monotonic() - began)

    monkeypatch.setattr(app.schema_check_remote, "read", timed)
    monkeypatch.setattr(settings, "knowledge_query_history_read_timeout_s", 2.0)
    checked.source.relay.stall()
    out = await checked.run()
    assert (out.result.outcome, out.result.reason) == ("unable", "timeout")
    assert len(took) == 1 and 1.9 <= took[0] < 3.0, took


@pytest.mark.asyncio
async def test_a_corrected_recipe_passes_a_new_check_and_the_old_result_is_history(
    checked: _Checked, ch_client: Any
) -> None:
    """The column is renamed, the run reads drift, the recipe is rewritten: the run is
    refused until the check is attached to the new content, then passes, and the drift
    result is listed as history."""
    ch_client.command(
        f"ALTER TABLE {checked.source.database}.events RENAME COLUMN user_id TO account_id"
    )
    drift = (await checked.run()).result
    assert drift.outcome == "drift"
    sha = await checked.recipe("account_id")
    with pytest.raises(PreconditionFailedError) as refused:
        await checked.run()
    assert refused.value.message.startswith("the check is attached to earlier content")
    assert len(checked.results()) == 1
    item = await checked.attach(sha, "account_id")
    assert item["state"] == "never_run" and item["last_result"]["result_id"] == drift.result_id
    passed = await checked.run()
    assert passed.result.outcome == "passed"
    served = await checked.get()
    assert served["item"]["state"] == "passed"
    newest, oldest = served["results"]
    assert newest["result_id"] == passed.result.result_id
    assert (oldest["result_id"], oldest["outcome"]) == (drift.result_id, "drift")
    assert (oldest["of_current_content"], oldest["of_current_definition"]) == (False, False)
    assert [f["column"] for f in oldest["findings"]] == ["user_id"]


@pytest.mark.asyncio
async def test_a_removed_registration_reads_source_removed_and_earlier_results_are_listed(
    checked: _Checked,
) -> None:
    """Fails when removing the registration deletes a result, detaches the check, or a
    later run reads anything but `source_removed`."""
    first = (await checked.run()).result
    await checked.unregister()
    out = await checked.run()
    assert (out.result.outcome, out.result.reason) == ("unable", "source_removed")
    assert (out.result.source, out.result.source_id) == ("warehouse", "")
    served = await checked.get()
    assert served["found"] and served["item"]["state"] == "unable"
    assert [r["result_id"] for r in served["results"]] == [out.result.result_id, first.result_id]
    assert checked.results()[-1]["source_id"] == ZERO_UUID


@pytest.mark.asyncio
async def test_a_registration_added_again_runs_without_attaching_again(
    checked: _Checked,
) -> None:
    """The account's password is rotated and the registration added again under its
    name: fails when the check must be attached again, or the result does not hold the
    new registration's id."""
    first = await checked.run()
    checked.source.rotate()
    refused = (await checked.run()).result
    assert (refused.outcome, refused.reason) == ("unable", "access_refused")
    await checked.unregister()
    await checked.register()
    again = await checked.run()
    assert again.result.outcome == "passed"
    assert again.result.source_id not in ("", first.result.source_id)
    assert again.result.definition_id == first.result.definition_id


@pytest.mark.asyncio
async def test_a_run_inside_ten_seconds_names_the_wait(
    checked: _Checked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the real interval: fails when a second run at once stores a result, or the
    refusal does not name a wait of 1 to 10 seconds."""
    monkeypatch.setattr(rules, "MIN_RUN_INTERVAL_S", 10)
    assert (await checked.run()).result.outcome == "passed"
    with pytest.raises(OverloadedError) as refused:
        await checked.run()
    wait = refused.value.extra["retry_after_s"]
    assert 1 <= wait <= 10
    assert refused.value.message == f"this check ran a moment ago; run it again in {wait} seconds"
    assert len(checked.results()) == 1


@pytest.mark.asyncio
async def test_a_second_tenant_cannot_list_the_results(
    checked: _Checked, control_plane_url: str, mint_test_token: Any
) -> None:
    """Another namespace's viewer, writer and admin and another organization's token
    get the gate's refusal for get, list and run: fails when an answer holds a result
    id or a declared name."""
    ran = await checked.run()
    team = checked.team
    elsewhere = f"other-{uuid.uuid4().hex[:8]}"
    tokens = [
        mint_test_token(org=team.org, namespaces=[elsewhere], roles=[role], subject=role)
        for role in ("viewer", "writer", "admin")
    ]
    stranger = unique_org("checks-run-other")
    tokens.append(mint_test_token(org=stranger, namespaces=["*"], roles=["admin"], subject="x"))
    secrets = (ran.result.result_id, checked.source.database, "user_id", ran.result.source_id)
    for token in tokens:
        for op in ("get", "list", "run"):
            body = {**team.base, **(team.target(KEY) if op != "list" else {})}
            r = await asyncio.to_thread(
                _post, control_plane_url, token, f"knowledge.schema_checks.{op}", body
            )
            assert r.status_code == 403, f"{op}: {r.status_code} {r.text[:300]}"
            assert not [s for s in secrets if s in r.text]
    # A viewer of the namespace reads the result and may not run the check.
    viewer = mint_test_token(org=team.org, namespaces=[team.ns], roles=["viewer"], subject="v")
    got = await asyncio.to_thread(
        team.call, "knowledge.schema_checks.get", viewer, **team.target(KEY)
    )
    assert [r["result_id"] for r in got["results"]] == [ran.result.result_id]
    refused = await asyncio.to_thread(
        team.refused, "knowledge.schema_checks.run", viewer, **team.target(KEY)
    )
    assert refused.status_code == 403, refused.text
    assert len(checked.results()) == 1


@pytest.mark.asyncio
async def test_a_check_runs_with_drafting_switched_off(
    checked: _Checked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run needs the deployment's drafting switch."""
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_query_history_enabled", False)
    assert (await checked.run()).result.outcome == "passed"


@pytest.mark.asyncio
async def test_no_model_is_called_and_only_metadata_reaches_the_source(
    checked: _Checked,
) -> None:
    """The source's query log for the account holds the grant check and the two
    metadata reads: fails when a statement reads the data table, or a model is called."""
    before = len(checked.source.statements())
    assert (await checked.run()).result.outcome == "passed"
    database = checked.source.database
    ran = checked.source.statements()[before:]
    ours = [q for q in ran if database in q or "CHECK GRANT" in q or "{dbs:" in q]
    assert ours[0] == f"CHECK GRANT SELECT(`user_id`) ON `{database}`.`events`"
    assert len(ours) == 3
    assert " FROM system.tables WHERE " in ours[1]
    assert " FROM system.columns WHERE " in ours[2]
    # Whatever else the driver sent to open the connection names no object of the source.
    assert not [q for q in ran if q not in ours and ("events" in q or database in q)]
    assert checked.models == []


@pytest.mark.asyncio
async def test_an_edit_then_set_run_and_list_never_read_a_lagging_head(
    checked: _Checked,
) -> None:
    """Three rounds of rewrite, set, run and list with no wait between them: fails when
    one answers `out_of_date` or `missing`, or anything but the state of the new
    content or a 503 that names a retry."""

    async def settled(call: Any) -> Any:
        for _ in range(60):
            try:
                return await call()
            except OverloadedError as busy:
                await asyncio.sleep(float(busy.extra.get("retry_after_s") or 1))
        raise AssertionError("still refused with 503 after sixty sends")

    for _ in range(3):
        sha = await checked.recipe()
        item = await checked.attach(sha)
        assert item["state"] == "never_run", item
        out = await settled(checked.run)
        assert (out.result.outcome, out.item.state) == ("passed", "passed")
        listed = await asyncio.to_thread(checked.team.call, "knowledge.schema_checks.list")
        assert [i["state"] for i in listed["items"]] == ["passed"], listed
    assert len(checked.results()) == 3


async def _runs_until(checked: _Checked, stop: asyncio.Event) -> list[Any]:
    """One caller of the check until `stop`: every answer it got, a result or the
    refusal's error."""
    answers: list[Any] = []
    while not stop.is_set():
        try:
            answers.append(await checked.run())
        except LoomServerError as refused:
            answers.append(refused)
            await asyncio.sleep(min(1.0, float(refused.extra.get("retry_after_s") or 0.2)))
    return answers


@pytest.mark.slow
@pytest.mark.asyncio
async def test_twenty_concurrent_runs_and_a_source_stopped_and_started(
    checked: _Checked, monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """Twenty callers of one check for two minutes at the real interval, the relay
    closed after one minute and opened 20 seconds later. Fails when a call answers
    anything but a result or a 503, when two results are less than 10 seconds apart or
    not stamped in strictly rising time, when a result stamped while the relay was
    closed reads `passed` or `drift`, or when the first run after it opens does not
    read `passed`, from this process and from a second server process."""
    monkeypatch.setattr(rules, "MIN_RUN_INTERVAL_S", 10)
    stop = asyncio.Event()
    callers = [asyncio.create_task(_runs_until(checked, stop)) for _ in range(20)]
    await asyncio.sleep(60)
    checked.source.relay.close()
    closed_at = datetime.now(UTC).replace(tzinfo=None)
    await asyncio.sleep(20)
    checked.source.relay.open()
    opened_at = datetime.now(UTC).replace(tzinfo=None)
    await asyncio.sleep(40)
    stop.set()
    answers = [a for caller in await asyncio.gather(*callers) for a in caller]
    assert all(isinstance(a, SchemaCheckRunOutput | OverloadedError) for a in answers), {
        type(a).__name__ for a in answers
    }
    stored = checked.results()
    stamps = [r["at"] for r in stored]
    assert len(stored) >= 8 and stamps == sorted(set(stamps))
    assert all((b - a).total_seconds() >= 10 for a, b in zip(stamps, stamps[1:], strict=False))
    # A run that began before the relay closed may be stamped just after it: the
    # margin is one read of the source.
    during = [r for r in stored if closed_at.replace(microsecond=0) < r["at"] < opened_at]
    assert during and all(r["outcome"] == "unable" for r in during[1:]), during
    after = [r for r in stored if r["at"] > opened_at]
    assert after and all(r["outcome"] == "passed" for r in after[1:]), after
    assert {r["outcome"] for r in stored} <= {"passed", "unable"}
    assert {a.result.result_id for a in answers if isinstance(a, SchemaCheckRunOutput)} == {
        r["event_id"] for r in stored
    }

    # With the relay open the next run reads `passed`: once from this process and,
    # an interval later, over HTTP from a second server process.
    while True:
        try:
            here = await checked.run()
            break
        except OverloadedError as early:
            await asyncio.sleep(float(early.extra["retry_after_s"]))
    assert here.result.outcome == "passed"
    team = checked.team
    scheduler = mint_test_token(
        org=team.org, namespaces=[team.ns], roles=["writer"], subject="scheduler"
    )
    allow = {
        "LOOM_TRACKER_SELF_SERVICE_ALLOW_PRIVATE_HOSTS": "true",
        "LOOM_INSTANCE_LABEL": f"it:schema-check-run:{uuid.uuid4().hex[:8]}",
    }
    with contextlib.ExitStack() as second:
        url = await asyncio.to_thread(second.enter_context, loom_server("schema-check-run", allow))
        body = {**team.base, **team.target(KEY)}
        there = await asyncio.to_thread(
            _settled, lambda: _post(url, scheduler, "knowledge.schema_checks.run", body)
        )
    assert there.status_code == 200, there.text
    result = there.json()["result"]
    assert (result["outcome"], result["checked_by"]) == ("passed", "process:scheduler")
    assert result["source_id"] == here.result.source_id
    newest = checked.results()[-1]
    assert newest["event_id"] == result["result_id"]
    assert (newest["at"] - stamps[-1]).total_seconds() >= 20


async def _twenty_runs(checked: _Checked) -> list[Any]:
    """Twenty runs of the check sent together: each one's answer, a result or the
    refusal's error."""

    async def one() -> Any:
        try:
            return await checked.run()
        except LoomServerError as refused:
            return refused

    return list(await asyncio.gather(*(one() for _ in range(20))))


async def _erase_around_twenty_runs(
    checked: _Checked,
    monkeypatch: pytest.MonkeyPatch,
    control_plane_url: str,
    mint_test_token: Any,
    scope_type: str,
    scope_value: str,
) -> list[Any]:
    """Twenty runs that store a result, then twenty more of which the one that holds
    the claim is kept inside its source read until the erasure has completed. The
    erasure is sent again until it completes. Returns every run's answer."""
    from server.knowledge.app import schema_checks as app
    from server.settings import settings

    team = checked.team
    # The held run keeps its claim for the whole erasure.
    monkeypatch.setattr(settings, "knowledge_query_history_read_timeout_s", 120.0)
    answers = await _twenty_runs(checked)
    assert len(checked.results()) == 1

    read = app.schema_check_remote.read
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(*args: Any) -> Any:
        entered.set()
        await release.wait()
        return await read(*args)

    monkeypatch.setattr(app.schema_check_remote, "read", held)
    in_flight = asyncio.create_task(_twenty_runs(checked))
    await asyncio.wait_for(entered.wait(), timeout=60)
    ops = mint_test_token(
        org=team.org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="ops"
    )
    body = {
        "org": team.org,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "ops@example.com",
    }
    for _ in range(10):
        erased = await asyncio.to_thread(
            _settled, lambda: _post(control_plane_url, ops, "erasure.request", body)
        )
        assert erased.status_code == 200, erased.text
        if erased.json()["status"] == "completed":
            break
    assert erased.json()["status"] == "completed", erased.text
    release.set()
    answers += await in_flight
    refusals = {a.status_code for a in answers if isinstance(a, LoomServerError)}
    assert refusals <= {409, 422, 503}, refusals
    assert all(isinstance(a, SchemaCheckRunOutput | LoomServerError) for a in answers)
    # The run held through the erasure was refused at its insert, not answered.
    assert 422 in refusals
    assert len([a for a in answers if isinstance(a, SchemaCheckRunOutput)]) == 1
    return answers


@pytest.mark.slow
@pytest.mark.asyncio
async def test_a_namespace_erasure_during_twenty_runs_leaves_no_row(
    checked: _Checked, monkeypatch: pytest.MonkeyPatch, control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a run in flight while its namespace is erased stores a result after
    the erasure, or a row of the namespace is left."""
    await _erase_around_twenty_runs(
        checked, monkeypatch, control_plane_url, mint_test_token, "namespace", checked.team.ns
    )
    assert _rows(checked.team.ch, checked.team.org) == []


@pytest.mark.slow
@pytest.mark.asyncio
async def test_an_erasure_of_the_runner_during_twenty_runs_leaves_no_actor(
    checked: _Checked, monkeypatch: pytest.MonkeyPatch, control_plane_url: str, mint_test_token: Any
) -> None:
    """The runner's subject has upper-case letters. Fails when a run in flight while
    its runner is erased stores a result after the erasure, or a row keeps a spelling
    of the account as its actor."""
    user = f"Rui-{uuid.uuid4().hex[:8]}@Example.com"
    team = checked.team
    checked.runner = principal(
        "writer", org=team.org, namespaces=(team.ns,), subject=user, service_account=False
    )
    await _erase_around_twenty_runs(
        checked, monkeypatch, control_plane_url, mint_test_token, "user_id", user
    )
    rows = _rows(team.ch, team.org)
    assert [(r["event"], r["actor"]) for r in rows] == [
        ("define", "process:lead"),
        ("result", "<erased>"),
    ]
    assert not [r for r in rows if user.lower() in json.dumps(r, default=str).lower()]


async def _drift_result(checked: _Checked, ch_client: Any) -> str:
    """The reference to a `drift` result of the recipe: its column is renamed on the
    source, then the check runs."""
    ch_client.command(
        f"ALTER TABLE {checked.source.database}.events RENAME COLUMN user_id TO account_id"
    )
    out = await checked.run()
    assert out.result.outcome == "drift"
    return f"schema_check:{out.result.result_id}"


def _outdated(key: str, *evidence: str) -> dict[str, Any]:
    """The body of an `outdated` report about the shared memory at `key`."""
    return {
        "agent": AGENT,
        "kind": "outdated",
        "target_kind": "memory",
        "target_key": key,
        "problem": "The recipe groups by a column the table no longer has.",
        "evidence": list(evidence),
    }


async def _begun_run(team: _Team, token: str) -> str:
    """The reference to a run the token's holder began in the team's namespace."""
    begun = await asyncio.to_thread(
        team.call, "run.begin", token, agent=AGENT, goal="count daily users"
    )
    return f"run:{begun['run_id']}"


@pytest.mark.asyncio
async def test_a_report_cites_a_drift_result_and_a_second_tenant_cannot_resolve_it(
    checked: _Checked, control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the reporter's report does not serve the reference, when a report of
    another namespace or about another memory resolves it, or when a refusal names the
    checked item."""
    team = checked.team
    cited = await _drift_result(checked, ch_client)
    reporter = mint_test_token(
        org=team.org, namespaces=[team.ns], roles=["writer"], subject="reporter"
    )
    call = partial(asyncio.to_thread, team.call)
    filed = await call("knowledge.reports.submit", reporter, **_outdated(KEY, cited))
    report = {"report_id": filed["report_id"]}
    got = await call("knowledge.reports.get", reporter, **report)
    assert got["found"] and got["report"]["evidence"] == [cited]
    # The report holds the reference and no word of the result.
    count = "SELECT count() FROM loom.knowledge_reports FINAL WHERE org = {org:String}"
    held = ch_client.query(
        "SELECT evidence, problem, suggested_correction FROM loom.knowledge_reports FINAL"
        " WHERE org = {org:String} AND report_id = {id:String}",
        parameters={"org": team.org, "id": filed["report_id"]},
    ).result_rows
    assert [list(row[0]) for row in held] == [[cited]]
    assert "column_missing" not in json.dumps(held)

    run = await _begun_run(team, reporter)
    await call("knowledge.reports.evidence", reporter, **report, evidence=[run])
    got = await call("knowledge.reports.get", reporter, **report)
    assert got["report"]["evidence"] == [cited, run]

    # Another namespace of the organization: its writer's report on its own memory.
    other = await asyncio.to_thread(
        _Team, control_plane_url, mint_test_token, ch_client, "checks-run", org=team.org
    )
    writer = mint_test_token(org=team.org, namespaces=[other.ns], roles=["writer"], subject="w")
    await asyncio.to_thread(other.remember, KEY)
    elsewhere = await asyncio.to_thread(
        other.refused, "knowledge.reports.submit", writer, **_outdated(KEY, cited)
    )
    # Another memory of the result's own namespace.
    await asyncio.to_thread(team.remember, "recipes/weekly-users")
    beside = await asyncio.to_thread(
        team.refused,
        "knowledge.reports.submit",
        reporter,
        **_outdated("recipes/weekly-users", cited),
    )
    for refused in (elsewhere, beside):
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["message"] == f"evidence {cited!r} was not found"
        assert checked.source.database not in refused.text and "user_id" not in refused.text
    assert await call("knowledge.reports.get", writer, **other.base, **report) == {
        "found": False,
        "report": None,
    }
    outside = await asyncio.to_thread(team.refused, "knowledge.reports.get", writer, **report)
    assert outside.status_code == 403 and cited not in outside.text
    assert ch_client.query(count, parameters={"org": team.org}).result_rows == [(1,)]


@pytest.mark.slow
@pytest.mark.asyncio
async def test_a_report_whose_check_rows_were_erased_still_reads(
    checked: _Checked, control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Twenty readers of one report loop while the erasure step of the schema-check
    table deletes the namespace's rows. Fails when a read answers anything but the
    report, when a read made after the step returned still serves the check result,
    or when the run beside it stops being served."""
    from server.erasure.store import steps_ledgers

    team = checked.team
    cited = await _drift_result(checked, ch_client)
    reporter = mint_test_token(
        org=team.org, namespaces=[team.ns], roles=["writer"], subject="reporter"
    )
    run = await _begun_run(team, reporter)
    filed = await asyncio.to_thread(
        team.call, "knowledge.reports.submit", reporter, **_outdated(KEY, cited, run)
    )
    body = {**team.base, "report_id": filed["report_id"]}
    headers = {"Authorization": f"Bearer {reporter}"}
    stop, every_reader_read = asyncio.Event(), asyncio.Event()
    first_reads = 0

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120.0) as http:

        async def read() -> httpx.Response:
            return await past_rate_limit(
                lambda: http.post("/v1/knowledge.reports.get", json=body, headers=headers)
            )

        async def reader() -> tuple[list[httpx.Response], httpx.Response]:
            """Every answer until `stop`, and one more read sent after it."""
            nonlocal first_reads
            answers = [await read()]
            first_reads += 1
            if first_reads == 20:
                every_reader_read.set()
            while not stop.is_set():
                answers.append(await read())
            return answers, await read()

        readers = [asyncio.create_task(reader()) for _ in range(20)]
        await asyncio.wait_for(every_reader_read.wait(), timeout=120)
        # The definition and the result.
        assert await steps_ledgers.delete_schema_checks_by_namespace(team.org, team.ns) == 2
        stop.set()
        read_by = await asyncio.gather(*readers)
    assert _rows(team.ch, team.org) == []
    during = [answer for answers, _ in read_by for answer in answers]
    after = [last for _, last in read_by]
    for answer in during + after:
        assert answer.status_code == 200, answer.text
        served = answer.json()
        assert served["found"] and run in served["report"]["evidence"], served
    assert cited in during[0].json()["report"]["evidence"]
    assert [answer.json()["report"]["evidence"] for answer in after] == [[run]] * 20
