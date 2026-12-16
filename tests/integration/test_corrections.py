"""Corrections against a real ClickHouse. Who opens and reads one goes through the server
with tokens of distinct people: the stored row and the served record, a repeat that
resumes, an input the caller cannot read, another writer and an admin. The store, erasure
and failure cases run the functions in process with the caller set through the auth seam:
both erasure steps, the twenty-first attempt, a lost reply and an erasure that lands
between the input read and the insert. The listing and the cancel go through the server:
who lists what, the filters and the cursor in one statement, a cancel and its repeat, a
closed correction, a stranger, a screened reason and the canceller's erasure. The stages
and the results go through the server too: every stored and served field, the three
states of an inspected reference, `changed_since` after an edit, the stripped external
address, the spend limit, a repeat, the bounds, who records and closes, and the reads a
get issues at the reference bound. A change plan goes through the server as well: what
the row stores and each reader is served, every refusal at submission, a rejection, a
repeat, and the document reads a get of the largest plan issues; a cancel that lands
during the checks, a lost reply and the erasure of a person a plan names run in process."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.auth.jwt import AuthInfo  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from server.core.cursors import encode_bound_cursor  # noqa: E402
from server.core.datetimes import naive_utc_now  # noqa: E402
from server.core.errors import (  # noqa: E402
    ErasureRunningError,
    PreconditionFailedError,
    ValidationError,
)
from server.erasure.store import steps_ledgers  # noqa: E402
from server.knowledge.api.models_corrections import (  # noqa: E402
    KnowledgeCorrectionsCancelInput,
    KnowledgeCorrectionsCheckpointInput,
    KnowledgeCorrectionsCloseInput,
    KnowledgeCorrectionsGetInput,
    KnowledgeCorrectionsOpenInput,
)
from server.knowledge.api.models_reports import KnowledgeReportsSubmitInput  # noqa: E402
from server.knowledge.app import correction_plan as plans  # noqa: E402
from server.knowledge.app import corrections as corrections_app  # noqa: E402
from server.knowledge.app import report_refs  # noqa: E402
from server.knowledge.app import reports as reports_app  # noqa: E402
from server.knowledge.domain import corrections as rules  # noqa: E402
from server.knowledge.domain.citations import compared_text, text_sha256  # noqa: E402
from server.knowledge.store import corrections as corrections_store  # noqa: E402
from server.memory.api.models_crud import MemoryGetInput, MemorySetInput  # noqa: E402
from server.memory.app.handlers import handle_memory_get  # noqa: E402
from server.memory.app.provenance import writer_actor  # noqa: E402
from server.memory.app.write import handle_memory_set  # noqa: E402
from server.operations.base import Role  # noqa: E402
from server.settings import settings  # noqa: E402
from server.tasks.api.models_run import RunBeginInput  # noqa: E402
from server.tasks.app.run import handle_run_begin  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_knowledge_reports_reads import _Team  # noqa: E402

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "corrections"


@pytest.fixture(autouse=True)
async def _ch_connected() -> AsyncIterator[None]:
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


@pytest.fixture
async def team(control_plane_url: str, mint_test_token: Callable[..., str]) -> AsyncIterator[_Team]:
    made = _Team(control_plane_url, mint_test_token, "corr")
    await made.paced()
    yield made
    await made.paced(clear=True)
    await made.http.aclose()


async def _versions(org: str, namespace: str) -> list[dict[str, Any]]:
    """Every stored version of the namespace's corrections, unmerged: the test's own read."""
    rows = await get_client().query_all(
        "SELECT * FROM loom.corrections WHERE org = {org:String} AND namespace = {ns:String}"
        " ORDER BY correction_id, version SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace},
    )
    return [dict(r) for r in rows]


async def _heads(org: str, namespace: str) -> dict[str, dict[str, Any]]:
    """The newest stored version of each of the namespace's corrections. A merge may
    already have folded the versions below it, so a test counts no versions."""
    return {r["correction_id"]: r for r in await _versions(org, namespace)}


async def _inputs(team: _Team, token: str) -> dict[str, dict[str, Any]]:
    """A report, a fact and a document `token`'s person wrote, each as its own op serves it."""
    key = {"agent": "cli", "memory_key": "pricing/plan"}
    await team.call(token, "memory.set", **key, value="The plan is $10 a month.")
    memory = await team.call(token, "memory.get", **key)
    filed = await team.call(
        token, "knowledge.reports.submit", agent="cli", kind="missing", problem="No refund policy."
    )
    uri = "docs/pricing:2030.md"
    await team.call(
        token, "knowledge.add", source_uri=uri, title="Pricing", content="The plan is $10."
    )
    document = await team.call(token, "knowledge.get", source_uri=uri)
    return {
        f"report:{filed['report_id']}": {"revision": filed["version"], "sha256": ""},
        f"memory:{memory['memory_id']}": {
            "revision": int(memory["version_text"]),
            "sha256": memory["content_sha256"],
        },
        f"document:{uri}": {
            "revision": document["revision"],
            "sha256": document["content_sha256"],
        },
    }


async def test_open_stores_every_column_and_get_reads_it_back(team: _Team) -> None:
    ann = team.token("ann", "writer")
    read = await _inputs(team, ann)
    refs = list(read)
    limits = {"max_stages": 5, "max_refs": 12, "max_usd": 1.5, "max_idle_s": 600}
    out = await team.call(
        ann,
        "knowledge.corrections.open",
        agent="cli",
        session_id="s1",
        inputs=refs,
        limits=limits,
        run_id="-",
    )
    correction = out["correction"]
    cid = correction["correction_id"]
    assert out["resumed"] is False and re.fullmatch(rules.ID_PATTERN, cid)
    served_inputs = [
        {
            "ref": ref,
            "kind": ref.partition(":")[0],
            "revision": read[ref]["revision"],
            "revision_text": str(read[ref]["revision"]),
            "sha256": read[ref]["sha256"],
            "changed_since": False,
        }
        for ref in refs
    ]
    opener = f"human:{team.name('ann')}"
    assert correction == {
        "correction_id": cid,
        "version": 1,
        "namespace": team.ns,
        "agent": "cli",
        "user_id": "-",
        "session_id": "s1",
        "opened_by": opener,
        "attempt": 1,
        "run_id": "",
        "state": "open",
        "result": "",
        "reason": "",
        "decided_by": "",
        "decision_reason": "",
        "cost_usd": 0.0,
        "limits": limits,
        "inputs": served_inputs,
        "stages": [],
        "interrupted": False,
        "actions": ["cancel"],
        "action_reasons": {"apply": "state"},
        "plan": [],
        "plan_sha256": "",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "outcomes": [],
        "reports": [],
        "opened_at": correction["opened_at"],
        "updated_at": correction["updated_at"],
    }
    got = await team.call(ann, "knowledge.corrections.get", correction_id=cid)
    assert got == {"found": True, "correction": correction}

    (row,) = await _versions(team.org, team.ns)
    assert row["opened_at"] == row["updated_at"]
    stored = {k: v for k, v in row.items() if k not in ("opened_at", "updated_at")}
    assert stored == {
        "org": team.org,
        "namespace": team.ns,
        "agent": "cli",
        "user_id": "-",
        "session_id": "s1",
        "correction_id": cid,
        "version": 1,
        "attempt": 1,
        "opened_by": opener,
        "people": [team.name("ann")],
        "report_ids": [refs[0].partition(":")[2]],
        "run_id": "",
        "inputs": row["inputs"],
        "limits": row["limits"],
        "max_idle_s": 600,
        "state": "open",
        "result": "",
        "reason": "",
        "stages": "[]",
        "cost_usd": 0.0,
        "plan": "",
        "plan_sha256": "",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "outcomes": "[]",
        "decided_by": "",
        "decision_reason": "",
        "actor": opener,
        "source_class": "asserted",
    }
    assert json.loads(row["limits"]) == {"max_stages": 5, "max_refs": 12, "max_usd": 1.5}
    assert json.loads(row["inputs"]) == [
        {k: v for k, v in i.items() if k not in ("revision_text", "changed_since")}
        for i in served_inputs
    ]


async def test_open_twice_returns_the_same_correction(team: _Team) -> None:
    ann = team.token("ann", "writer")
    run = (await team.call(ann, "run.begin", agent="cli", goal="Check the price."))["run_id"]
    first = await team.call(ann, "knowledge.corrections.open", inputs=[f"run:{run}"])
    again = await team.call(
        ann, "knowledge.corrections.open", inputs=[f"run:{run}"], limits={"max_stages": 2}
    )
    assert again == {"correction": first["correction"], "resumed": True}
    assert len(await _versions(team.org, team.ns)) == 1


async def test_an_unreadable_input_refuses_the_open_as_an_absent_one(team: _Team) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    run = (await team.call(ann, "run.begin", agent="cli", goal="Check the price."))["run_id"]
    bens = await team.call(
        ben, "knowledge.reports.submit", agent="cli", kind="missing", problem="No returns policy."
    )
    answers = []
    for report_id in (bens["report_id"], "0" * 32):
        got = await team.send(
            ann, "knowledge.corrections.open", inputs=[f"run:{run}", f"report:{report_id}"]
        )
        answers.append((got.status_code, got.json()["detail"]))
    assert answers[0] == answers[1]
    status, detail = answers[0]
    assert (status, detail["code"]) == (422, "VALIDATION_FAILED")
    assert (detail["reason"], detail["index"]) == ("input_not_found", 1)
    assert bens["report_id"] not in json.dumps(detail)
    assert await _versions(team.org, team.ns) == []
    # The filer opens on it, and so does an admin.
    for token in (ben, team.token("mia", "admin")):
        opened = await team.call(
            token, "knowledge.corrections.open", inputs=[f"report:{bens['report_id']}"]
        )
        assert opened["resumed"] is False


async def test_another_writer_reads_a_correction_as_missing_and_an_admin_reads_it(
    team: _Team,
) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    admin = team.token("mia", "admin")
    read = await _inputs(team, ann)
    refs = list(read)
    cid = (await team.call(ann, "knowledge.corrections.open", inputs=refs))["correction"][
        "correction_id"
    ]
    missing = cid[:-2] + "07"
    theirs = await team.call(ben, "knowledge.corrections.get", correction_id=cid)
    assert theirs == await team.call(ben, "knowledge.corrections.get", correction_id=missing)
    assert theirs == {"found": False, "correction": None}
    # A viewer does not reach the op at all.
    refused = await team.send(
        team.token("vic", "viewer"), "knowledge.corrections.get", correction_id=cid
    )
    assert refused.status_code == 403
    mine = (await team.call(ann, "knowledge.corrections.get", correction_id=cid))["correction"]
    seen = (await team.call(admin, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert seen == mine
    # The fact is deleted: the admin cannot read it now, the opener reads what was stored.
    await team.call(ann, "memory.delete", agent="cli", memory_key="pricing/plan")
    after = (await team.call(admin, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert after["inputs"][1] == {
        "ref": "",
        "kind": "memory",
        "revision": 0,
        "revision_text": "0",
        "sha256": "",
        "changed_since": None,
    }
    assert [after["inputs"][0], after["inputs"][2]] == [mine["inputs"][0], mine["inputs"][2]]
    # The opener keeps the reference; whether it changed is not known for a row that is gone.
    own = (await team.call(ann, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert own["inputs"][1] == {**mine["inputs"][1], "changed_since": None}
    assert {**own, "inputs": mine["inputs"]} == mine


async def test_twenty_concurrent_opens_of_one_input_set_leave_one_open_correction(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    run = (await team.call(ann, "run.begin", agent="cli", goal="Check the price."))["run_id"]
    answers = await asyncio.gather(
        *(team.send(ann, "knowledge.corrections.open", inputs=[f"run:{run}"]) for _ in range(20))
    )
    # A contended claim or fence asks for a retry; nothing else is refused.
    assert {a.status_code for a in answers} <= {200, 503}
    opened = [a.json() for a in answers if a.status_code == 200]
    assert opened and len({o["correction"]["correction_id"] for o in opened}) == 1
    assert [o["resumed"] for o in opened].count(False) == 1
    rows = await _versions(team.org, team.ns)
    assert [(r["state"], r["attempt"], r["version"]) for r in rows] == [("open", 1, 1)]


# ---- in process, with the caller set through the auth seam


def _as(
    monkeypatch: pytest.MonkeyPatch, org: str, subject: str | None, role: Role, **claims: Any
) -> None:
    auth = (
        None
        if subject is None
        else AuthInfo(
            subject=subject,
            org=org,
            namespaces=(NS,),
            roles=(role,),
            is_service_account=bool(claims.get("creator")),
            **claims,
        )
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


@pytest.fixture
def rolled_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet gates pass: no server of this build heartbeats for an in-process call."""
    ready = AsyncMock(return_value=True)
    monkeypatch.setattr(corrections_app, "every_replica_stores_corrections", ready)
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", ready)


async def _open(org: str, inputs: list[str], **kw: Any) -> Any:
    return await corrections_app.handle_knowledge_corrections_open(
        KnowledgeCorrectionsOpenInput(org=org, namespace=NS, agent="cli", inputs=inputs, **kw)
    )


async def _run(org: str) -> str:
    out = await handle_run_begin(
        RunBeginInput(org=org, namespace=NS, agent="cli", goal="Check the price.")
    )
    return f"run:{out.run_id}"


async def _report(org: str) -> str:
    filed = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org, namespace=NS, agent="cli", kind="missing", problem="No refund policy."
        )
    )
    return f"report:{filed.report_id}"


@pytest.mark.usefixtures("rolled_out")
async def test_a_blank_opener_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrb")
    _as(monkeypatch, org, None, Role.WRITER)
    # On a single-user server only this machine reaches, a call without a token opens as
    # the one user (`server.auth.single_user`); a server bound beyond loopback has none.
    monkeypatch.setattr(settings, "bind_host", "0.0.0.0")
    ref = await _run(org)
    with pytest.raises(ValidationError) as refused:
        await _open(org, [ref])
    assert (refused.value.status_code, refused.value.to_detail()["reason"]) == (422, "signed_out")
    assert await _versions(org, NS) == []


@pytest.mark.usefixtures("rolled_out")
async def test_namespace_erasure_removes_the_correction(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrn")
    _as(monkeypatch, org, "alice", Role.WRITER)
    ref = await _run(org)
    opened = await _open(org, [ref])
    row = await corrections_store.latest(org, NS, opened.correction.correction_id)
    assert row is not None
    await corrections_store.insert_version({**row, "namespace": "other"})
    await corrections_store.insert_version({**row, "version": 2, "state": "closed"})
    assert await _versions(org, NS)
    await steps_ledgers.delete_corrections_by_namespace(org, NS)
    assert await _versions(org, NS) == []
    assert len(await _versions(org, "other")) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_filer_removes_the_correction(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrf")
    _as(monkeypatch, org, "bob", Role.WRITER)
    report = await _report(org)
    run = await _run(org)
    # An admin opens on bob's report; the row rests on bob although alice opened it.
    _as(monkeypatch, org, "alice", Role.ADMIN)
    on_report = (await _open(org, [report])).correction.correction_id
    on_run = (await _open(org, [run])).correction.correction_id
    row = await corrections_store.latest(org, NS, on_report)
    assert row is not None and row["people"] == ["alice", "bob"]
    await corrections_store.insert_version({**row, "version": 2, "state": "closed"})
    await steps_ledgers.delete_corrections_by_user(org, ["bob"])
    left = await _versions(org, NS)
    assert [r["correction_id"] for r in left] == [on_run]
    assert "bob" not in json.dumps(left, default=str)


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_opener_of_a_service_account_token_removes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corrs")
    _as(monkeypatch, org, "sa:maria-bot", Role.WRITER, creator="maria")
    ref = await _run(org)
    opened = (await _open(org, [ref])).correction
    row = await corrections_store.latest(org, NS, opened.correction_id)
    assert row is not None
    # The account's principal is not maria's name: `people` is what ties the row to her.
    assert (row["opened_by"], row["actor"], row["people"]) == (
        "process:sa:maria-bot",
        "process:sa:maria-bot",
        ["maria"],
    )
    await steps_ledgers.delete_corrections_by_user(org, ["maria"])
    assert await _versions(org, NS) == []


@pytest.mark.usefixtures("rolled_out")
async def test_a_twenty_first_attempt_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrt")
    _as(monkeypatch, org, "alice", Role.WRITER)
    ref = await _run(org)
    first = (await _open(org, [ref])).correction
    row = await corrections_store.latest(org, NS, first.correction_id)
    assert row is not None
    base = rules.base_id(org, NS, writer_actor(), [ref])
    assert first.correction_id == rules.correction_id(base, 1)
    for attempt in range(1, rules.MAX_ATTEMPTS + 1):
        finished = {
            **row,
            "correction_id": rules.correction_id(base, attempt),
            "attempt": attempt,
            "version": 2,
            "state": "closed" if attempt % 2 else "cancelled",
        }
        await corrections_store.insert_version(finished)
    newest = await corrections_store.newest_attempt(org, NS, *rules.attempt_range(base))
    assert newest is not None and (newest["attempt"], newest["version"]) == (20, 2)
    with pytest.raises(PreconditionFailedError) as refused:
        await _open(org, [ref])
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"]) == (409, "attempts_exhausted")
    # Twenty attempts and no twenty-first; a merge may already have folded a version.
    stored = {r["correction_id"] for r in await _versions(org, NS)}
    assert stored == {rules.correction_id(base, n) for n in range(1, rules.MAX_ATTEMPTS + 1)}


@pytest.mark.usefixtures("rolled_out")
async def test_an_open_whose_reply_is_lost_is_answered_by_its_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corrl")
    _as(monkeypatch, org, "alice", Role.WRITER)
    ref = await _run(org)
    insert = corrections_store.insert_version

    async def lands_then_fails(row: dict[str, Any]) -> None:
        await insert(row)
        raise ConnectionError("the reply was lost")

    monkeypatch.setattr(corrections_store, "insert_version", lands_then_fails)
    with pytest.raises(ConnectionError):
        await _open(org, [ref])
    monkeypatch.setattr(corrections_store, "insert_version", insert)
    (stored,) = await _versions(org, NS)
    retry = await _open(org, [ref])
    assert retry.resumed and retry.correction.correction_id == stored["correction_id"]
    assert retry.correction.version == 1 and len(await _versions(org, NS)) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_an_erasure_between_the_input_read_and_the_insert_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corre")
    _as(monkeypatch, org, "bob", Role.WRITER)
    report = await _report(org)
    _as(monkeypatch, org, "alice", Role.ADMIN)
    read_each = report_refs.read_each
    erasure = {
        "id": uuid.uuid4(),
        "org": org,
        "scope_type": "user_id",
        "scope_value": "bob",
        "requester": "test",
        "status": "in_progress",
        "failure_reason": "",
        "version": time.time_ns(),
    }

    async def then_bob_is_erased(*args: Any, **kw: Any) -> Any:
        reads = await read_each(*args, **kw)
        await get_client().insert("loom.erasure_requests", [erasure])
        return reads

    monkeypatch.setattr(report_refs, "read_each", then_bob_is_erased)
    try:
        with pytest.raises(ErasureRunningError):
            await _open(org, [report])
        assert await _versions(org, NS) == []
        # A sentinel write lands beside it: the table takes rows, the refusal stored none.
        monkeypatch.setattr(report_refs, "read_each", read_each)
        _as(monkeypatch, org, "carol", Role.WRITER)
        opened = await _open(org, [await _run(org)])
        rows = await _versions(org, NS)
        assert [r["correction_id"] for r in rows] == [opened.correction.correction_id]
        assert "bob" not in json.dumps(rows, default=str)
    finally:
        # A recovery worker would otherwise run this saga.
        await get_client().execute(
            "DELETE FROM loom.erasure_requests WHERE org = {org:String}", {"org": org}
        )


@pytest.mark.usefixtures("rolled_out")
async def test_get_serves_an_interrupted_correction_to_its_opener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corri")
    _as(monkeypatch, org, "alice", Role.WRITER)
    opened = (await _open(org, [await _run(org)], limits={"max_idle_s": 60})).correction
    ask = KnowledgeCorrectionsGetInput(org=org, namespace=NS, correction_id=opened.correction_id)
    got = await corrections_app.handle_knowledge_corrections_get(ask)
    assert got.found and got.correction == opened
    later = naive_utc_now() + timedelta(seconds=61)
    monkeypatch.setattr(corrections_app, "naive_utc_now", lambda: later)
    idle = await corrections_app.handle_knowledge_corrections_get(ask)
    assert idle.correction is not None and idle.correction.interrupted
    assert len(await _versions(org, NS)) == 1


# ---- the listing and the cancel

WORDS = "Superseded by the pricing review."


def _stored(org: str, namespace: str, n: int, **over: Any) -> dict[str, Any]:
    """Version 1 of an open correction of a host no token of the tests names, with every
    column the table declares."""
    now = naive_utc_now()
    row = {
        "org": org,
        "namespace": namespace,
        "agent": "cli",
        "user_id": "-",
        "session_id": "-",
        "correction_id": f"cor-{n:020x}-01",
        "version": 1,
        "attempt": 1,
        "opened_by": "process:sa:host",
        "people": ["host"],
        "report_ids": [],
        "run_id": "",
        "inputs": "[]",
        "limits": "{}",
        "max_idle_s": 3600,
        "state": "open",
        "result": "",
        "reason": "",
        "stages": "[]",
        "cost_usd": 0.0,
        "plan": "",
        "plan_sha256": "",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "outcomes": "[]",
        "decided_by": "",
        "decision_reason": "",
        "actor": "process:sa:host",
        "source_class": "asserted",
        "opened_at": now,
        "updated_at": now,
    }
    return {**row, **over}


async def _store(rows: list[dict[str, Any]]) -> None:
    await get_client().insert(
        corrections_store.TABLE,
        [{c: row[c] for c in corrections_store.COLUMNS} for row in rows],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def _run_ref(team: _Team, token: str) -> str:
    run = await team.call(token, "run.begin", agent="cli", goal="Check the price.")
    return f"run:{run['run_id']}"


async def _opened(team: _Team, token: str, inputs: list[str] | None = None) -> str:
    out = await team.call(
        token, "knowledge.corrections.open", inputs=inputs or [await _run_ref(team, token)]
    )
    assert out["resumed"] is False
    return str(out["correction"]["correction_id"])


async def _cancel(team: _Team, token: str, cid: str, reason: str = WORDS) -> Any:
    """The cancel's answer; a busy claim or fence asks for a retry and gets one."""
    for _ in range(20):
        got = await team.send(
            token, "knowledge.corrections.cancel", correction_id=cid, reason=reason
        )
        if got.status_code != 503:
            break
        await asyncio.sleep(0.5)
    return got


async def test_the_interrupted_filter_pages_in_the_statement(team: _Team) -> None:
    admin = team.token("mia", "admin")
    idle = naive_utc_now() - timedelta(seconds=120)
    rows = [_stored(team.org, team.ns, n) for n in range(30)]
    for row in rows[4:7]:
        row.update(max_idle_s=60, updated_at=idle)
    # Idle as long, and not interrupted: its own bound is longer, and a closed one is done.
    rows[7].update(updated_at=idle)
    rows[8].update(max_idle_s=60, updated_at=idle, state="closed")
    await _store(rows)
    stopped = {row["correction_id"] for row in rows[4:7]}
    page = await team.call(admin, "knowledge.corrections.list", interrupted=True, limit=3)
    assert {i["correction_id"] for i in page["items"]} == stopped
    assert all(i["interrupted"] for i in page["items"]) and page["next_cursor"] == ""
    first = await team.call(admin, "knowledge.corrections.list", interrupted=True, limit=2)
    assert len(first["items"]) == 2 and first["next_cursor"]
    rest = await team.call(admin, "knowledge.corrections.list", interrupted=False, limit=100)
    assert len(rest["items"]) == 27 and not any(i["interrupted"] for i in rest["items"])
    assert stopped.isdisjoint(i["correction_id"] for i in rest["items"])
    # An open one that is not idle, together with the state filter.
    live = await team.call(
        admin, "knowledge.corrections.list", states=["open"], interrupted=False, limit=100
    )
    assert len(live["items"]) == 26


async def test_a_writer_lists_only_their_own_and_an_admin_lists_all(team: _Team) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    admin = team.token("mia", "admin")
    hers, his = await _opened(team, ann), await _opened(team, ben)
    await _store([_stored(team.org, team.ns, 1)])
    listed = {}
    for who, token in (("ann", ann), ("ben", ben), ("mia", admin)):
        out = await team.call(token, "knowledge.corrections.list")
        assert out["next_cursor"] == ""
        listed[who] = {i["correction_id"]: i for i in out["items"]}
    assert set(listed["ann"]) == {hers} and set(listed["ben"]) == {his}
    assert set(listed["mia"]) == {hers, his, _stored(team.org, team.ns, 1)["correction_id"]}
    item = listed["ann"][hers]
    got = (await team.call(ann, "knowledge.corrections.get", correction_id=hers))["correction"]
    assert item == {
        "correction_id": hers,
        "version": 1,
        "state": "open",
        "result": "",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "opened_by": f"human:{team.name('ann')}",
        "report_ids": [],
        "attempt": 1,
        "cost_usd": 0.0,
        "interrupted": False,
        "opened_at": got["opened_at"],
        "updated_at": got["updated_at"],
    }
    # A writer who opened none reads an empty list, and a viewer does not reach the op.
    none = await team.call(team.token("cat", "writer"), "knowledge.corrections.list")
    assert none == {"items": [], "next_cursor": ""}
    refused = await team.send(team.token("vic", "viewer"), "knowledge.corrections.list")
    assert refused.status_code == 403


async def test_the_cursor_walks_every_correction_once(team: _Team) -> None:
    admin = team.token("mia", "admin")
    start = naive_utc_now().replace(microsecond=0) - timedelta(minutes=5)
    # Four rows share each millisecond: the id breaks the tie.
    rows = [
        _stored(team.org, team.ns, n, updated_at=start + timedelta(milliseconds=7 * (n // 4)))
        for n in range(25)
    ]
    await _store(rows)
    seen: list[str] = []
    sizes = []
    cursor = ""
    for _ in range(4):
        page = await team.call(admin, "knowledge.corrections.list", limit=10, cursor=cursor)
        seen += [i["correction_id"] for i in page["items"]]
        sizes.append(len(page["items"]))
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert sizes == [10, 10, 5] and cursor == ""
    order = sorted(rows, key=lambda r: (r["updated_at"], r["correction_id"]), reverse=True)
    assert seen == [r["correction_id"] for r in order]
    # A cursor nobody issued and one issued for another namespace are the caller's error.
    other = encode_bound_cursor(
        [corrections_app.LIST_OP, team.org, "another"], start, rows[0]["correction_id"]
    )
    for bad in ("bm90LWEtY3Vyc29y", other):
        refused = await team.send(admin, "knowledge.corrections.list", cursor=bad)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == "VALIDATION_FAILED"


async def test_the_report_filter_finds_the_corrections_opened_on_a_report(team: _Team) -> None:
    ann = team.token("ann", "writer")
    filed = await team.call(
        ann, "knowledge.reports.submit", agent="cli", kind="missing", problem="No refund policy."
    )
    report = f"report:{filed['report_id']}"
    on_report = await _opened(team, ann, [report, await _run_ref(team, ann)])
    await _opened(team, ann)
    out = await team.call(ann, "knowledge.corrections.list", report_id=filed["report_id"])
    assert [i["correction_id"] for i in out["items"]] == [on_report]
    assert out["items"][0]["report_ids"] == [filed["report_id"]]
    none = await team.call(ann, "knowledge.corrections.list", report_id="0" * 32)
    assert none == {"items": [], "next_cursor": ""}
    # The plan filter: no correction has a plan yet.
    planned = await team.call(ann, "knowledge.corrections.list", plan_states=["awaiting_review"])
    assert planned["items"] == []


async def test_a_cancelled_correction_takes_no_further_write_and_the_next_open_is_a_new_attempt(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    ref = await _run_ref(team, ann)
    cid = await _opened(team, ann, [ref])
    before = (await team.call(ann, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert (before["actions"], before["action_reasons"]) == (["cancel"], {"apply": "state"})
    first = (await _heads(team.org, team.ns))[cid]
    got = await _cancel(team, ann, cid, f"  {WORDS}\n")
    assert got.status_code == 200, got.text
    cancelled = got.json()["correction"]
    assert cancelled == {
        **before,
        "version": 2,
        "state": "cancelled",
        "reason": WORDS,
        "decided_by": team.name("ann"),
        "actions": [],
        "action_reasons": {"cancel": "state", "apply": "state"},
        "updated_at": cancelled["updated_at"],
    }
    read = await team.call(ann, "knowledge.corrections.get", correction_id=cid)
    assert read == {"found": True, "correction": cancelled}
    second = (await _heads(team.org, team.ns))[cid]
    changed = {k for k in second if second[k] != first[k]}
    assert changed == {"version", "state", "reason", "decided_by", "updated_at"}
    assert (second["actor"], second["source_class"]) == (f"human:{team.name('ann')}", "asserted")
    # A second cancel writes nothing, and the next open is the second attempt.
    assert (await _cancel(team, ann, cid)).status_code == 200
    assert (await _heads(team.org, team.ns))[cid] == second
    again = await team.call(ann, "knowledge.corrections.open", inputs=[ref])
    assert again["resumed"] is False
    assert again["correction"]["correction_id"] == cid[:-2] + "02"
    assert (again["correction"]["attempt"], again["correction"]["state"]) == (2, "open")
    listed = await team.call(ann, "knowledge.corrections.list", states=["cancelled"])
    assert [(i["correction_id"], i["version"]) for i in listed["items"]] == [(cid, 2)]


async def test_cancel_twice_answers_the_stored_correction(team: _Team) -> None:
    ann, admin = team.token("ann", "writer"), team.token("mia", "admin")
    cid = await _opened(team, ann)
    first = await _cancel(team, admin, cid)
    assert first.status_code == 200, first.text
    assert first.json()["correction"]["decided_by"] == team.name("mia")
    repeat = await _cancel(team, admin, cid, "Another reason.")
    assert repeat.status_code == 200, repeat.text
    assert repeat.json() == first.json()
    # The opener's repeat reads the same record, with the inputs as she stored them.
    hers = await _cancel(team, ann, cid, "A third reason.")
    assert hers.status_code == 200 and hers.json()["correction"]["reason"] == WORDS
    head = (await _heads(team.org, team.ns))[cid]
    assert (head["version"], head["state"], head["reason"]) == (2, "cancelled", WORDS)
    assert head["decided_by"] == team.name("mia")


async def test_a_cancel_on_a_closed_correction_is_refused_with_its_state(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid = await _opened(team, ann)
    row = await corrections_store.latest(team.org, team.ns, cid)
    assert row is not None
    await corrections_store.insert_version({**row, "version": 2, "state": "closed"})
    refused = await _cancel(team, ann, cid)
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"]) == (409, "PRECONDITION_FAILED")
    assert (detail["reason"], detail["state"]) == ("state", "closed")
    head = (await _heads(team.org, team.ns))[cid]
    assert (head["version"], head["state"], head["reason"]) == (2, "closed", "")
    closed = (await team.call(ann, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert (closed["actions"], closed["action_reasons"]) == (
        [],
        {"cancel": "state", "apply": "state"},
    )


async def test_a_stranger_cancels_into_not_found(team: _Team) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    cid = await _opened(team, ann)
    answers = []
    for target in (cid, cid[:-2] + "07"):
        got = await team.send(
            ben, "knowledge.corrections.cancel", correction_id=target, reason=WORDS
        )
        detail = got.json()["detail"]
        answers.append((got.status_code, detail["code"], detail["message"], sorted(detail)))
    assert answers[0] == answers[1]
    assert answers[0][:2] == (404, "RESOURCE_NOT_FOUND")
    assert [(r["version"], r["state"]) for r in await _versions(team.org, team.ns)] == [(1, "open")]
    # A viewer does not reach the op.
    refused = await team.send(
        team.token("vic", "viewer"), "knowledge.corrections.cancel", correction_id=cid, reason=WORDS
    )
    assert refused.status_code == 403


async def test_a_reason_that_reads_as_a_credential_is_refused_and_nothing_is_stored(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    cid = await _opened(team, ann)
    # The shape of a credential with a nonce body, never a real one.
    key = "sk-" + "proj-" + uuid.uuid4().hex + uuid.uuid4().hex[:8]
    refused = await _cancel(team, ann, cid, f"The host leaked the key {key}.")
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"]) == (422, "VALIDATION_FAILED")
    assert (detail["reason"], detail["field"]) == ("sensitive_text", "reason")
    assert key not in json.dumps(detail)
    for blank in ("   ", "x" * 501):
        short = await _cancel(team, ann, cid, blank)
        assert (short.status_code, short.json()["detail"]["field"]) == (422, "reason")
    # A cancel that is stored lands beside them: the refusals stored nothing.
    other = await _opened(team, ann)
    assert (await _cancel(team, ann, other)).status_code == 200
    heads = await _heads(team.org, team.ns)
    assert {k: (r["version"], r["state"]) for k, r in heads.items()} == {
        cid: (1, "open"),
        other: (2, "cancelled"),
    }
    assert key not in json.dumps(await _versions(team.org, team.ns), default=str)


async def test_cancel_and_a_second_cancel_at_once_write_one_version(team: _Team) -> None:
    ann, admin = team.token("ann", "writer"), team.token("mia", "admin")
    cid = await _opened(team, ann)
    answers = await asyncio.gather(
        team.send(
            ann, "knowledge.corrections.cancel", correction_id=cid, reason="The host stopped."
        ),
        team.send(admin, "knowledge.corrections.cancel", correction_id=cid, reason=WORDS),
    )
    # A contended claim or fence asks for a retry; nothing else is refused.
    assert {a.status_code for a in answers} <= {200, 503}
    done = [a.json()["correction"] for a in answers if a.status_code == 200]
    assert done and all(d == done[0] for d in done)
    head = (await _heads(team.org, team.ns))[cid]
    assert (head["version"], head["state"]) == (2, "cancelled")
    assert (head["reason"], head["decided_by"]) == (done[0]["reason"], done[0]["decided_by"])


# The JSON columns a listing never reads, each as a whole word of a statement.
_JSON_COLUMNS = re.compile(r"\b(inputs|limits|stages|plan|outcomes)\b")


async def test_the_listing_at_ten_thousand_corrections_reads_one_range(team: _Team) -> None:
    admin = team.token("mia", "admin")
    idle = naive_utc_now() - timedelta(hours=2)
    states = ("open", "closed", "cancelled")
    plans = ("", "awaiting_review", "applied")
    await _store(
        [
            _stored(
                team.org,
                team.ns,
                n,
                state=states[n % 3],
                plan_state=plans[n % 3],
                report_ids=[f"rep-{n % 50}"],
                updated_at=idle if n % 7 == 0 else naive_utc_now(),
                inputs=json.dumps([{"ref": f"run:{n}", "kind": "run"}] * 10),
            )
            for n in range(10_000)
        ]
    )
    filters: list[dict[str, Any]] = [
        {},
        {"states": ["open"]},
        {"plan_states": ["awaiting_review", "applied"]},
        {"interrupted": True},
        {"interrupted": False},
        {"report_id": "rep-7"},
        {
            "states": ["open", "closed"],
            "plan_states": ["awaiting_review"],
            "interrupted": False,
            "report_id": "rep-10",
        },
    ]
    requests = []
    for body in filters:
        got = await team.send(admin, "knowledge.corrections.list", limit=100, **body)
        assert got.status_code == 200, got.text
        page = got.json()
        assert page["items"] and (len(page["items"]) == 100) == bool(page["next_cursor"])
        if "interrupted" in body:
            assert {i["interrupted"] for i in page["items"]} == {body["interrupted"]}
        requests.append(got.headers["X-Request-Id"])
    await get_client().execute("SYSTEM FLUSH LOGS query_log")
    for body, request_id in zip(filters, requests, strict=True):
        # The statements of the request that read the corrections table and no other:
        # the namespace's first call also probes every table for the namespace's rows.
        logged = await get_client().query_all(
            "SELECT query FROM system.query_log WHERE type = 'QueryFinish'"
            " AND event_date >= yesterday() AND position(log_comment, {rid:String}) > 0"
            " AND tables = ['loom.corrections']",
            params={"rid": request_id},
        )
        statements = [str(r["query"]) for r in logged]
        assert len(statements) == 1, (body, statements)
        assert not _JSON_COLUMNS.search(statements[0]), statements[0]


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_canceller_clears_the_name_and_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corrx")
    _as(monkeypatch, org, "alice", Role.WRITER)
    opened = (await _open(org, [await _run(org)])).correction
    # An admin who is not among the row's people cancels it.
    _as(monkeypatch, org, "mia", Role.ADMIN)
    out = await corrections_app.handle_knowledge_corrections_cancel(
        KnowledgeCorrectionsCancelInput(
            org=org, namespace=NS, correction_id=opened.correction_id, reason=WORDS
        )
    )
    assert (out.correction.state, out.correction.decided_by) == ("cancelled", "mia")
    head = (await _heads(org, NS))[opened.correction_id]
    assert (head["version"], head["reason"], head["decided_by"], head["actor"]) == (
        2,
        WORDS,
        "mia",
        "human:mia",
    )
    await steps_ledgers.delete_corrections_by_user(org, ["mia"])
    for _ in range(120):
        left = await _versions(org, NS)
        if "mia" not in json.dumps(left, default=str):
            break
        await asyncio.sleep(0.25)
    # The correction stays its opener's; no version holds the canceller or the words.
    assert "mia" not in json.dumps(left, default=str)
    assert WORDS not in json.dumps(left, default=str)
    kept = left[-1]
    assert (kept["version"], kept["state"], kept["people"]) == (2, "cancelled", ["alice"])
    assert (kept["reason"], kept["decided_by"], kept["actor"]) == ("", "", "")


# ---- stages and results


async def _again(team: _Team, token: str, op: str, **body: Any) -> Any:
    """The op's answer; a busy claim or fence asks for a retry and gets one."""
    for _ in range(20):
        got = await team.send(token, op, **body)
        if got.status_code != 503:
            break
        await asyncio.sleep(0.5)
    return got


async def _stage(team: _Team, token: str, cid: str, stage: str = "read", **body: Any) -> Any:
    """A checkpoint's answer, `completed` unless the body says otherwise."""
    sent = {"correction_id": cid, "stage": stage, "outcome": "completed", **body}
    return await _again(team, token, "knowledge.corrections.checkpoint", **sent)


async def _close(team: _Team, token: str, cid: str, result: str, reason: str = WORDS) -> Any:
    return await _again(
        team, token, "knowledge.corrections.close", correction_id=cid, result=result, reason=reason
    )


async def _open_with(team: _Team, token: str, inputs: list[str], **limits: Any) -> str:
    out = await team.call(token, "knowledge.corrections.open", inputs=inputs, limits=limits)
    assert out["resumed"] is False
    return str(out["correction"]["correction_id"])


def _refused(got: Any) -> tuple[int, str, str]:
    detail = got.json()["detail"]
    return got.status_code, detail["code"], detail.get("reason", "")


async def test_a_stage_stores_every_field_and_get_reads_it_back(team: _Team) -> None:
    """A gap is an admin's reference and is read in the unit tests; every kind a writer
    reads is inspected here."""
    ann = team.token("ann", "writer")
    read = await _inputs(team, ann)
    run = await _run_ref(team, ann)
    reflection = f"reflection:{run.partition(':')[2]}"
    await team.call(ann, "memory.set", agent="cli", memory_key=reflection, value="It went well.")
    lesson = await team.call(ann, "memory.get", agent="cli", memory_key=reflection)
    read[run] = {"revision": 0, "sha256": ""}
    read[reflection] = {
        "revision": int(lesson["version_text"]),
        "sha256": lesson["content_sha256"],
    }
    out = await team.call(
        ann, "knowledge.corrections.open", agent="cli", inputs=[run], limits={"max_usd": 5}
    )
    cid = out["correction"]["correction_id"]
    outputs = [f"memory:{uuid.uuid4()}", "document:docs/pricing-next.md"]
    cost = {"usd": 0.42, "input_tokens": 1200, "output_tokens": 300, "model": "model-1"}
    got = await _stage(
        team,
        ann,
        cid,
        "read.sources:1",
        reason="  Read every source.\n",
        inspected=list(read),
        external=[
            {
                "label": "  The vendor's price page ",
                "address": "https://vendor.example/pricing",
                "state": "read",
            }
        ],
        outputs=outputs,
        cost=cost,
    )
    assert got.status_code == 200, got.text
    correction = got.json()["correction"]
    stored_refs = [
        {
            "ref": ref,
            "kind": ref.partition(":")[0],
            "revision": read[ref]["revision"],
            "sha256": read[ref]["sha256"],
            "state": "read",
        }
        for ref in read
    ]
    external = {
        "label": "The vendor's price page",
        "address": "https://vendor.example/pricing",
        "state": "read",
    }
    (stage,) = correction["stages"]
    assert stage == {
        "stage": "read.sources:1",
        "outcome": "completed",
        "reason": "Read every source.",
        "inspected": [
            {**i, "revision_text": str(i["revision"]), "changed_since": False} for i in stored_refs
        ],
        "external": [{**external, "verified": False}],
        "outputs": outputs,
        "cost": {**cost, "source": "reported"},
        "at": correction["updated_at"],
    }
    assert (correction["version"], correction["state"], correction["cost_usd"]) == (2, "open", 0.42)
    assert (correction["result"], correction["reason"]) == ("", "")
    served = await team.call(ann, "knowledge.corrections.get", correction_id=cid)
    assert served == {"found": True, "correction": correction}

    row = (await _heads(team.org, team.ns))[cid]
    (kept,) = json.loads(row["stages"])
    at = kept.pop("at")
    assert kept == {
        "stage": "read.sources:1",
        "outcome": "completed",
        "reason": "Read every source.",
        "inspected": stored_refs,
        "external": [external],
        "outputs": outputs,
        "cost": {**cost, "source": "reported"},
    }
    assert at == row["updated_at"].isoformat(timespec="milliseconds")
    opener = f"human:{team.name('ann')}"
    assert (row["version"], row["state"], row["cost_usd"]) == (2, "open", 0.42)
    assert (row["actor"], row["source_class"], row["opened_by"]) == (opener, "asserted", opener)
    assert (row["agent"], row["user_id"], row["session_id"]) == ("cli", "-", "-")
    assert row["people"] == [team.name("ann")] and row["inputs"] == json.dumps(
        [{"ref": run, "kind": "run", "revision": 0, "sha256": ""}]
    )
    # A request cannot say who measured its cost: the field is not the op's.
    claimed = await _stage(team, ann, cid, "claimed", cost={"usd": 0.1, "source": "metered"})
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["correction"]["stages"][1]["cost"]["source"] == "reported"


async def test_a_stage_keeps_the_revision_it_read_and_a_later_edit_shows_as_changed(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    read = await _inputs(team, ann)
    report, memory, document = list(read)
    run = await _run_ref(team, ann)
    cid = await _open_with(team, ann, [document, run])
    got = await _stage(team, ann, cid, inspected=[document, memory, report, run])
    assert got.status_code == 200, got.text

    def changed(correction: dict[str, Any]) -> dict[str, Any]:
        return {
            "inputs": {i["ref"]: i["changed_since"] for i in correction["inputs"]},
            "stage": {i["ref"]: i["changed_since"] for i in correction["stages"][0]["inspected"]},
        }

    untouched = {
        "inputs": {document: False, run: False},
        "stage": {document: False, memory: False, report: False, run: False},
    }
    assert changed(got.json()["correction"]) == untouched
    await team.call(
        ann, "knowledge.add", source_uri="docs/pricing:2030.md", title="Pricing", content="$20."
    )
    await team.call(
        ann, "memory.set", agent="cli", memory_key="pricing/plan", value="The plan is $20."
    )
    after = (await team.call(ann, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert changed(after) == {
        "inputs": {document: True, run: False},
        "stage": {document: True, memory: True, report: False, run: False},
    }
    # The record keeps what the stage read.
    kept = {i["ref"]: (i["revision"], i["sha256"]) for i in after["stages"][0]["inspected"]}
    assert kept[document] == (read[document]["revision"], read[document]["sha256"])
    assert kept[memory] == (read[memory]["revision"], read[memory]["sha256"])


async def test_an_unreadable_reference_is_a_gap_without_a_hash(team: _Team) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    bens = await team.call(
        ben, "knowledge.reports.submit", agent="cli", kind="missing", problem="No returns policy."
    )
    theirs, absent = f"report:{bens['report_id']}", f"report:{'0' * 32}"
    gone = f"memory:{uuid.uuid4()}"
    cid = await _opened(team, ann)
    got = await _stage(team, ann, cid, inspected=[theirs, absent, gone])
    assert got.status_code == 200, got.text
    gaps = got.json()["correction"]["stages"][0]["inspected"]
    assert [g.pop("ref") for g in gaps] == [theirs, absent, gone]
    gap = {
        "revision": 0,
        "revision_text": "0",
        "sha256": "",
        "state": "unreadable",
        "changed_since": None,
    }
    assert gaps == [{"kind": "report", **gap}, {"kind": "report", **gap}, {"kind": "memory", **gap}]
    stored = json.loads((await _heads(team.org, team.ns))[cid]["stages"])[0]["inspected"]
    assert [(s["state"], s["revision"], s["sha256"]) for s in stored] == [("unreadable", 0, "")] * 3
    # The filer of the report the stage could not read is not a person the row rests on.
    assert (await _heads(team.org, team.ns))[cid]["people"] == [team.name("ann")]


async def test_a_document_that_is_not_there_is_missing_and_a_named_older_revision_keeps_no_hash(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    uri = "docs/returns.md"
    for text in ("Returns within 14 days.", "Returns within 30 days."):
        await team.call(ann, "knowledge.add", source_uri=uri, title="Returns", content=text)
    head = await team.call(ann, "knowledge.get", source_uri=uri)
    older, newer = head["revision"] - 1, head["revision"] + 1
    assert older >= 1
    refs = [
        "document:docs/never-written.md",
        f"run:{uuid.uuid4().hex}",
        f"document:{uri}@{older}",
        f"document:{uri}@{head['revision']}",
        f"document:{uri}@{newer}",
        f"document:{uri}",
    ]
    cid = await _opened(team, ann)
    got = await _stage(team, ann, cid, inspected=refs)
    assert got.status_code == 200, got.text
    found = {
        i["ref"]: (i["state"], i["revision"], i["sha256"], i["changed_since"])
        for i in got.json()["correction"]["stages"][0]["inspected"]
    }
    missing = ("missing", 0, "", None)
    at_head = ("read", head["revision"], head["content_sha256"], False)
    assert found == {
        refs[0]: missing,
        refs[1]: missing,
        # The head has moved on from the named revision: Loom reads a document at its head.
        refs[2]: ("read", older, "", True),
        refs[3]: at_head,
        refs[4]: missing,
        refs[5]: at_head,
    }


async def test_an_external_address_is_stored_without_userinfo_query_or_fragment(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    cid = await _opened(team, ann)
    secrets = ("pw-" + uuid.uuid4().hex, "tok-" + uuid.uuid4().hex, "frag-" + uuid.uuid4().hex)
    address = f"https://reader:{secrets[0]}@Vendor.example:8443/a/b?token={secrets[1]}#{secrets[2]}"
    got = await _stage(
        team,
        ann,
        cid,
        external=[
            {"label": "The vendor's price page", "address": address, "state": "no_access"},
            {"label": "A phone call", "state": "unavailable"},
        ],
    )
    assert got.status_code == 200, got.text
    assert got.json()["correction"]["stages"][0]["external"] == [
        {
            "label": "The vendor's price page",
            "address": "https://vendor.example:8443/a/b",
            "state": "no_access",
            "verified": False,
        },
        {"label": "A phone call", "address": "", "state": "unavailable", "verified": False},
    ]
    # The shape of a credential with a nonce body, never a real one.
    key = "sk-" + "proj-" + uuid.uuid4().hex + uuid.uuid4().hex[:8]
    refusals = {
        "address_form": {"label": "A page", "address": "vendor.example/pricing", "state": "read"},
        "sensitive_text": {"label": f"The page behind {key}", "state": "read"},
    }
    for reason, source in refusals.items():
        refused = await _stage(team, ann, cid, f"refused-{reason}", external=[source])
        assert _refused(refused) == (422, "VALIDATION_FAILED", reason), refused.text
        assert key not in refused.text
    assert refused.json()["detail"]["field"] == "external.label"
    rows = json.dumps(await _versions(team.org, team.ns), default=str)
    assert not [s for s in (*secrets, key, "reader:", "refused-") if s in rows]
    assert (await _heads(team.org, team.ns))[cid]["version"] == 2


async def test_spend_past_the_limit_closes_the_correction_as_budget_exhausted(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    # No limit was set: the default of 0 makes the first reported spend the last.
    cid = await _opened(team, ann)
    free = await _stage(team, ann, cid, "plan")
    assert free.status_code == 200 and free.json()["correction"]["state"] == "open", free.text
    got = await _stage(team, ann, cid, "ask-a-model", cost={"usd": 0.01, "model": "model-1"})
    assert got.status_code == 200, got.text
    closed = got.json()["correction"]
    assert [s["stage"] for s in closed["stages"]] == ["plan", "ask-a-model"]
    assert (closed["state"], closed["result"], closed["cost_usd"]) == (
        "closed",
        "budget_exhausted",
        0.01,
    )
    assert closed["reason"] == (
        "Reported spend is above the limit of this correction; open the next attempt with a limit."
    )
    assert (closed["actions"], closed["action_reasons"]) == (
        [],
        {"cancel": "state", "apply": "state"},
    )
    row = (await _heads(team.org, team.ns))[cid]
    assert (row["version"], row["state"], row["result"], row["cost_usd"]) == (
        3,
        "closed",
        "budget_exhausted",
        0.01,
    )
    # With a limit above the spend the correction stays open, up to the limit itself.
    bounded = await _open_with(team, ann, [await _run_ref(team, ann)], max_usd=0.5)
    for stage, usd, state in (
        ("one", 0.25, "open"),
        ("two", 0.25, "open"),
        ("three", 0.01, "closed"),
    ):
        spent = await _stage(team, ann, bounded, stage, cost={"usd": usd})
        assert spent.status_code == 200, spent.text
        assert spent.json()["correction"]["state"] == state, stage
    assert spent.json()["correction"]["cost_usd"] == 0.51


async def test_a_repeated_checkpoint_writes_nothing_and_a_different_one_is_refused(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    run = await _run_ref(team, ann)
    cid = await _opened(team, ann, [run])
    body: dict[str, Any] = {
        "outcome": "failed",
        "reason": "The page was down.",
        "inspected": [run],
        "external": [
            {"label": "The page", "address": "https://vendor.example/p?x=1", "state": "unavailable"}
        ],
        "outputs": [run],
        "cost": {"usd": 0.2, "input_tokens": 5},
    }
    first = await _stage(team, ann, cid, "fetch", **body)
    assert first.status_code == 200, first.text
    # The address is compared as it was stored, so the retry sends what it sent before.
    again = await _stage(team, ann, cid, "fetch", **body)
    assert again.status_code == 200 and again.json() == first.json(), again.text
    for other in (
        {"outcome": "skipped"},
        {"reason": "Another reason."},
        {"inspected": []},
        {"external": []},
        {"outputs": []},
        {"cost": {"usd": 0.3, "input_tokens": 5}},
    ):
        differs = await _stage(team, ann, cid, "fetch", **{**body, **other})
        assert _refused(differs) == (409, "PRECONDITION_FAILED", "stage_differs"), other
    # The spend closed the correction; its stage is still answered, and no other is taken.
    closed = first.json()["correction"]
    assert (closed["state"], closed["result"]) == ("closed", "budget_exhausted")
    late = await _stage(team, ann, cid, "late")
    assert _refused(late) == (409, "PRECONDITION_FAILED", "state")
    assert (late.json()["detail"]["state"], late.json()["detail"]["result"]) == (
        "closed",
        "budget_exhausted",
    )
    row = (await _heads(team.org, team.ns))[cid]
    assert (row["version"], len(json.loads(row["stages"])), row["cost_usd"]) == (2, 1, 0.2)


def _stage_row(name: str, sources: int = 0) -> dict[str, Any]:
    """A stored stage that cites `sources` external sources."""
    return {
        "stage": name,
        "outcome": "completed",
        "reason": "",
        "inspected": [],
        "external": [
            {"label": f"source {n}", "address": "", "state": "read"} for n in range(sources)
        ],
        "outputs": [],
        "cost": {
            "usd": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "model": "",
            "source": "reported",
        },
        "at": naive_utc_now().isoformat(timespec="milliseconds"),
    }


async def test_the_stage_and_source_limits_refuse_the_next_one(team: _Team) -> None:
    ann = team.token("ann", "writer")
    mine = {"opened_by": f"human:{team.name('ann')}", "people": [team.name("ann")]}
    limits = json.dumps({"max_stages": 20, "max_refs": 50, "max_usd": 0})
    full = _stored(
        team.org,
        team.ns,
        1,
        **mine,
        limits=limits,
        stages=json.dumps([_stage_row(f"stage-{n}") for n in range(20)]),
    )
    cited = _stored(
        team.org, team.ns, 2, **mine, limits=limits, stages=json.dumps([_stage_row("first", 49)])
    )
    await _store([full, cited])
    source = {"label": "One more", "state": "read"}
    run = await _run_ref(team, ann)
    # The 21st stage, and the 51st source: the 50th is taken.
    refused = await _stage(team, ann, full["correction_id"], "stage-20")
    assert _refused(refused) == (422, "VALIDATION_FAILED", "stages_exhausted"), refused.text
    over = await _stage(
        team, ann, cited["correction_id"], "second", inspected=[run], external=[source]
    )
    assert _refused(over) == (422, "VALIDATION_FAILED", "refs_exhausted"), over.text
    last = await _stage(team, ann, cited["correction_id"], "second", external=[source])
    assert last.status_code == 200, last.text
    one_more = await _stage(team, ann, cited["correction_id"], "third", inspected=[run])
    assert _refused(one_more) == (422, "VALIDATION_FAILED", "refs_exhausted")
    # A correction opened with smaller limits holds to them.
    small = await _open_with(team, ann, [run], max_stages=1, max_refs=2)
    wide = await _stage(team, ann, small, "only", inspected=[run], external=[source, source])
    assert _refused(wide) == (422, "VALIDATION_FAILED", "refs_exhausted")
    assert (
        await _stage(team, ann, small, "only", inspected=[run], external=[source])
    ).status_code == 200
    assert _refused(await _stage(team, ann, small, "next")) == (
        422,
        "VALIDATION_FAILED",
        "stages_exhausted",
    )
    heads = await _heads(team.org, team.ns)
    assert [
        heads[c]["version"] for c in (full["correction_id"], cited["correction_id"], small)
    ] == [
        1,
        2,
        2,
    ]


async def test_only_the_opener_checkpoints_and_closes(team: _Team) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    admin = team.token("mia", "admin")
    cid = await _opened(team, ann)
    absent = cid[:-2] + "07"
    for send in (
        lambda token, target: _stage(team, token, target),
        lambda token, target: _close(team, token, target, "no_correction_needed"),
    ):
        theirs, missing = await send(ben, cid), await send(ben, absent)
        assert theirs.status_code == missing.status_code == 404
        assert theirs.json()["detail"] == missing.json()["detail"]
        assert theirs.json()["detail"]["code"] == "RESOURCE_NOT_FOUND" and cid not in theirs.text
        refused = await send(admin, cid)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT")
        # An admin reads the correction, so an id that does not exist is said to be absent.
        assert (await send(admin, absent)).status_code == 404
    # The opener's stage lands beside them: the refusals stored nothing.
    assert (await _stage(team, ann, cid)).status_code == 200
    row = (await _heads(team.org, team.ns))[cid]
    assert (row["version"], row["state"], len(json.loads(row["stages"]))) == (2, "open", 1)


async def test_close_twice_with_the_same_result_answers_and_another_result_is_refused(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    run = await _run_ref(team, ann)
    cid = await _opened(team, ann, [run])
    first = await _close(team, ann, cid, "evidence_unavailable", "  The page was down.\n")
    assert first.status_code == 200, first.text
    closed = first.json()["correction"]
    assert (closed["version"], closed["state"], closed["result"], closed["reason"]) == (
        2,
        "closed",
        "evidence_unavailable",
        "The page was down.",
    )
    assert closed["decided_by"] == "" and closed["actions"] == []
    again = await _close(team, ann, cid, "evidence_unavailable", "Another reason.")
    assert again.status_code == 200 and again.json() == first.json()
    for send in (
        _close(team, ann, cid, "no_correction_needed"),
        _stage(team, ann, cid),
        _cancel(team, ann, cid),
    ):
        refused = await send
        assert _refused(refused) == (409, "PRECONDITION_FAILED", "state"), refused.text
        assert refused.json()["detail"]["state"] == "closed"
    assert (await _close(team, ann, cid, "no_correction_needed")).json()["detail"]["result"] == (
        "evidence_unavailable"
    )
    row = (await _heads(team.org, team.ns))[cid]
    opener = f"human:{team.name('ann')}"
    assert (row["version"], row["state"], row["result"], row["reason"], row["actor"]) == (
        2,
        "closed",
        "evidence_unavailable",
        "The page was down.",
        opener,
    )
    # A result the op does not take, and a reason the screen refuses.
    other = await _opened(team, ann, [run])
    assert other == cid[:-2] + "02"
    for body in ({"result": "awaiting_review"}, {"result": "budget_exhausted", "reason": "  "}):
        sent = {"result": "no_correction_needed", "reason": WORDS, **body}
        bad = await team.send(ann, "knowledge.corrections.close", correction_id=other, **sent)
        assert bad.status_code == 422, bad.text
    # A cancelled correction takes no result.
    assert (await _cancel(team, ann, other)).status_code == 200
    late = await _close(team, ann, other, "no_correction_needed")
    assert _refused(late) == (409, "PRECONDITION_FAILED", "state")
    assert late.json()["detail"]["state"] == "cancelled" and "result" not in late.json()["detail"]


async def test_a_reader_who_cannot_read_a_reference_gets_no_identifier_and_no_changed_since(
    team: _Team,
) -> None:
    ann, admin = team.token("ann", "writer"), team.token("mia", "admin")
    user = team.name("ann")
    key = {"agent": "cli", "user_id": user, "memory_key": "notes/price"}
    await team.call(ann, "memory.set", **key, value="I was quoted $12.")
    fact = await team.call(ann, "memory.get", **key)
    ref = f"memory:{fact['memory_id']}"
    cid = await _opened(team, ann)
    got = await _stage(team, ann, cid, inspected=[ref])
    assert got.status_code == 200, got.text
    (mine,) = got.json()["correction"]["stages"][0]["inspected"]
    assert (mine["ref"], mine["state"], mine["changed_since"]) == (ref, "read", False)
    # The row rests on the user whose fact the stage read.
    assert user in (await _heads(team.org, team.ns))[cid]["people"]
    await team.call(ann, "memory.delete", **key)
    seen = (await team.call(admin, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert seen["stages"][0]["inspected"] == [
        {
            "ref": "",
            "kind": "memory",
            "revision": 0,
            "revision_text": "0",
            "sha256": "",
            "state": "read",
            "changed_since": None,
        }
    ]
    assert fact["memory_id"] not in json.dumps(seen)
    # The opener keeps what the stage read; whether it changed is not known for a row that is gone.
    own = (await team.call(ann, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert own["stages"][0]["inspected"] == [{**mine, "changed_since": None}]


async def test_two_checkpoints_of_different_stages_at_once_both_land(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid = await _open_with(team, ann, [await _run_ref(team, ann)], max_usd=10)
    names = [f"stage-{n}" for n in range(8)]
    answers = await asyncio.gather(
        *(_stage(team, ann, cid, name, cost={"usd": 0.25}) for name in names)
    )
    assert [a.status_code for a in answers] == [200] * 8, [a.text[:200] for a in answers]
    row = (await _heads(team.org, team.ns))[cid]
    stages = json.loads(row["stages"])
    assert sorted(s["stage"] for s in stages) == names
    assert (row["version"], row["cost_usd"], row["state"]) == (9, 2.0, "open")


@pytest.mark.usefixtures("rolled_out")
async def test_a_checkpoint_killed_after_the_insert_is_resumed_by_its_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corrk")
    _as(monkeypatch, org, "alice", Role.WRITER)
    ref = await _run(org)
    cid = (await _open(org, [ref], limits={"max_usd": 1})).correction.correction_id
    body = KnowledgeCorrectionsCheckpointInput(
        org=org,
        namespace=NS,
        correction_id=cid,
        stage="fetch",
        outcome="completed",
        inspected=[ref],
        cost={"usd": 0.4},
    )
    insert = corrections_store.insert_version

    async def lands_then_fails(row: dict[str, Any]) -> None:
        await insert(row)
        raise ConnectionError("the reply was lost")

    monkeypatch.setattr(corrections_store, "insert_version", lands_then_fails)
    with pytest.raises(ConnectionError):
        await corrections_app.handle_knowledge_corrections_checkpoint(body)
    monkeypatch.setattr(corrections_store, "insert_version", insert)
    retry = (await corrections_app.handle_knowledge_corrections_checkpoint(body)).correction
    assert (retry.version, [s.stage for s in retry.stages], retry.cost_usd) == (2, ["fetch"], 0.4)
    head = (await _heads(org, NS))[cid]
    assert (head["version"], len(json.loads(head["stages"])), head["cost_usd"]) == (2, 1, 0.4)


async def test_get_at_the_reference_bound_issues_a_fixed_number_of_reads(team: _Team) -> None:
    ann = team.token("ann", "writer")

    def refs(n: int, tag: str) -> list[dict[str, Any]]:
        """`n` stored references, a third of each kind the get reads in one statement."""
        made = [
            (f"report:{tag}{i:030x}", f"memory:{uuid.uuid4()}", f"document:docs/{tag}-{i}.md")[
                i % 3
            ]
            for i in range(n)
        ]
        return [
            {
                "ref": ref,
                "kind": ref.partition(":")[0],
                "revision": 1,
                "sha256": "",
                "state": "read",
            }
            for ref in made
        ]

    stages = [{**_stage_row(f"stage-{n}"), "inspected": refs(10, f"s{n}")} for n in range(5)]
    row = _stored(
        team.org,
        team.ns,
        7,
        opened_by=f"human:{team.name('ann')}",
        people=[team.name("ann")],
        limits=json.dumps({"max_stages": 20, "max_refs": 50, "max_usd": 0}),
        inputs=json.dumps([{k: v for k, v in r.items() if k != "state"} for r in refs(10, "in")]),
        stages=json.dumps(stages),
    )
    await _store([row])
    # The namespace's first call also probes every table for the namespace's rows.
    await team.call(ann, "knowledge.corrections.list")
    got = await team.send(ann, "knowledge.corrections.get", correction_id=row["correction_id"])
    assert got.status_code == 200, got.text
    served = got.json()["correction"]
    assert len(served["inputs"]) == 10
    assert sum(len(s["inspected"]) for s in served["stages"]) == 50
    await get_client().execute("SYSTEM FLUSH LOGS query_log")
    logged = await get_client().query_all(
        "SELECT arrayJoin(tables) AS read, count() AS statements FROM system.query_log"
        " WHERE type = 'QueryFinish' AND event_date >= yesterday()"
        " AND position(log_comment, {rid:String}) > 0 GROUP BY read",
        params={"rid": got.headers["X-Request-Id"]},
    )
    statements = {str(r["read"]): int(r["statements"]) for r in logged}
    counted = ("loom.corrections", "loom.knowledge_reports", "loom.memory", "loom.documents")
    assert {table: statements.get(table) for table in counted} == dict.fromkeys(counted, 1)


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_filer_of_an_inspected_report_removes_the_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corri")
    _as(monkeypatch, org, "bob", Role.WRITER)
    report = await _report(org)
    # An admin's stage reads bob's report: the row now rests on bob.
    _as(monkeypatch, org, "alice", Role.ADMIN)
    inspected = (await _open(org, [await _run(org)])).correction.correction_id
    untouched = (await _open(org, [await _run(org)])).correction.correction_id
    await corrections_app.handle_knowledge_corrections_checkpoint(
        KnowledgeCorrectionsCheckpointInput(
            org=org,
            namespace=NS,
            correction_id=inspected,
            stage="read",
            outcome="skipped",
            reason="The report names no page.",
            inspected=[report],
        )
    )
    row = await corrections_store.latest(org, NS, inspected)
    assert row is not None and row["people"] == ["alice", "bob"]
    await corrections_app.handle_knowledge_corrections_close(
        KnowledgeCorrectionsCloseInput(
            org=org,
            namespace=NS,
            correction_id=inspected,
            result="evidence_unavailable",
            reason=WORDS,
        )
    )
    await steps_ledgers.delete_corrections_by_user(org, ["bob"])
    left = await _versions(org, NS)
    # The version stored before the stage names nothing of bob and goes with the rest:
    # a closed correction never reads as open again.
    assert {r["correction_id"] for r in left} == {untouched}
    kept = json.dumps(left, default=str)
    assert "bob" not in kept and report.partition(":")[2] not in kept


# ---- change plans

_BEFORE = " ".join(f"clause{n:03d}" for n in range(60))
_AFTER = " ".join(f"annex{n:03d}" for n in range(60))
HANDBOOK = (
    f"{_BEFORE} The standard plan costs twelve dollars a month for every seat. "
    f"Refunds are issued within thirty days of purchase. {_AFTER}"
)
QUOTE = "plan costs twelve dollars a month"
ALTERED = "plan costs thirteen dollars a month"
NO_COUNTS = {"found": 0, "not_in_cited_revision": 0, "unchecked": 0}


async def _fact(
    team: _Team, token: str, key: str = "pricing/plan", value: str = "", **scope: Any
) -> dict[str, Any]:
    """A fact `token` wrote, as `memory.get` serves it."""
    at = {"agent": "cli", "memory_key": key, **scope}
    await team.call(token, "memory.set", **at, value=value or "The plan is $10 a month.")
    return await team.call(token, "memory.get", **at)


async def _handbook(
    team: _Team, token: str, uri: str = "docs/handbook.md", text: str = HANDBOOK, **scope: Any
) -> dict[str, Any]:
    """A document `token` wrote, with what `knowledge.get` serves of it."""
    await team.call(token, "knowledge.add", source_uri=uri, title="Handbook", content=text, **scope)
    got = await team.call(token, "knowledge.get", source_uri=uri, **scope)
    return {**got, "uri": uri}


def _cite(document: dict[str, Any], quote: str = QUOTE, **ref: Any) -> dict[str, Any]:
    return {"ref": {"key": document["uri"], "version": document["revision"], **ref}, "quote": quote}


def _revise(memory: dict[str, Any], name: str = "price", **more: Any) -> dict[str, Any]:
    target = {
        "memory_id": memory["memory_id"],
        "version": memory["version_text"],
        "content_sha256": memory["content_sha256"],
    }
    item = {"item": name, "action": "revise", "target": target}
    return {**item, "value": "The plan is $12 a month.", **more}


async def _submit(team: _Team, token: str, cid: str, plan: list[dict[str, Any]]) -> Any:
    sent = {"correction_id": cid, "result": "awaiting_review", "reason": WORDS, "plan": plan}
    return await _again(team, token, "knowledge.corrections.close", **sent)


async def _on_a_fact(team: _Team, token: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """An open correction on a fact of `token`, the fact and a handbook."""
    fact = await _fact(team, token)
    document = await _handbook(team, token)
    cid = await _opened(team, token, [f"memory:{fact['memory_id']}"])
    return cid, fact, document


async def _plan_of(team: _Team, token: str, cid: str) -> list[dict[str, Any]]:
    read = await team.call(token, "knowledge.corrections.get", correction_id=cid)
    return list(read["correction"]["plan"])


async def _still_open(team: _Team, cid: str) -> None:
    """The correction holds no plan and no second version: a refusal stored nothing."""
    row = (await _heads(team.org, team.ns))[cid]
    assert (row["version"], row["state"], row["plan"], row["plan_state"]) == (1, "open", "", "")


async def test_a_plan_with_one_true_and_one_altered_citation_counts_one_not_in_the_cited_revision(
    team: _Team,
) -> None:
    """Fails when the counts are not one `found` and one `not_in_cited_revision`, when
    the row stores a quote, or when any stored or served field of the plan is wrong."""
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    got = await _submit(
        team, ann, cid, [_revise(fact, citations=[_cite(document), _cite(document, ALTERED)])]
    )
    assert got.status_code == 200, got.text
    served = got.json()["correction"]
    state = ("state", "result", "plan_state", "plan_items", "applied_items", "version")
    closed = ("closed", "awaiting_review", "awaiting_review", 1, 0, 2)
    assert tuple(served[f] for f in state) == closed
    assert served["actions"] == ["cancel"] and served["reason"] == WORDS

    row = (await _heads(team.org, team.ns))[cid]
    assert tuple(row[f] for f in state) == closed
    assert row["plan_sha256"] == hashlib.sha256(row["plan"].encode()).hexdigest()
    assert served["plan_sha256"] == row["plan_sha256"]
    assert row["actor"] == f"human:{team.name('ann')}" and row["source_class"] == "asserted"
    target = {
        "memory_id": fact["memory_id"],
        "version": int(fact["version_text"]),
        "content_sha256": fact["content_sha256"],
        "memory_key": "pricing/plan",
        "memory_type": "semantic",
        "agent": "cli",
        "user_id": "-",
        "session_id": "-",
    }
    (kept,) = json.loads(row["plan"])
    (reference,) = kept.pop("citations")
    (token,) = reference.pop("recheck")
    assert re.fullmatch(r"[0-9]+:[0-9]+:[0-9a-f]{64}", token)
    assert reference == {
        "kind": "document",
        "namespace": team.ns,
        "key": document["uri"],
        "version": document["revision"],
        "sha256": text_sha256(compared_text(HANDBOOK)),
        "doc_sha256": document["content_sha256"],
        "missed": 1,
    }
    assert kept == {
        "item": "price",
        "action": "revise",
        "target": target,
        "value": "The plan is $12 a month.",
        "conflicting": [],
        "supports": [],
        "resolves": [],
    }
    stored = json.dumps(row, default=str)
    assert QUOTE not in stored and ALTERED not in stored

    (item,) = served["plan"]
    assert item["verdict_counts"] == {**NO_COUNTS, "found": 1, "not_in_cited_revision": 1}
    assert item["reason_counts"] == {} and "not that they" in item["note"]
    named = {"namespace": team.ns, "key": document["uri"], "version": document["revision"]}
    found, missed = item["citations"]
    assert {k: found[k] for k in (*named, "verdict", "reason")} == {
        **named,
        "verdict": "found",
        "reason": "",
    }
    assert missed == {
        **named,
        "verdict": "not_in_cited_revision",
        "reason": "",
        "passage": "",
        "quote_spans": [],
    }
    assert (item["item"], item["action"], item["proposed"]) == ("price", "revise", kept["value"])
    # A memory item serves the procedure fields empty.
    served_target = {**target, "version_text": fact["version_text"], "graph_digest": ""}
    assert item["target"] == served_target and item["proposed_steps"] == []
    assert item["existing"] == {
        "value": "The plan is $10 a month.",
        "version": int(fact["version_text"]),
        "version_text": fact["version_text"],
        "content_sha256": fact["content_sha256"],
        "graph": None,
        "revision": 0,
        "digest": "",
        "steps": [],
    }
    assert (item["target_changed"], item["readers"], item["resolves"]) == (False, "namespace", [])
    assert item["affects"] == [
        {
            "kind": "memory",
            "memory_id": fact["memory_id"],
            "memory_key": "pricing/plan",
            "version_text": fact["version_text"],
            "revision": 0,
        }
    ]
    assert not any(part in json.dumps(served) for part in ("recheck", "doc_sha256", token))
    # A plan changes no memory, and a get serves what the close answered.
    now = await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan")
    assert now["version_text"] == fact["version_text"]
    assert await _plan_of(team, ann, cid) == served["plan"]


async def test_a_found_citation_is_served_with_its_passage_and_spans(team: _Team) -> None:
    """Fails when the passage is missing for `found`, present for another verdict, a span
    does not select the quoted words, or the passage is in the stored row."""
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    plan = [_revise(fact, citations=[_cite(document), _cite(document, ALTERED)])]
    assert (await _submit(team, ann, cid, plan)).status_code == 200
    found, missed = (await _plan_of(team, ann, cid))[0]["citations"]
    ((start, end),) = found["quote_spans"]
    assert found["passage"][start:end] == QUOTE
    assert found["passage"] in compared_text(HANDBOOK)
    assert len(found["passage"]) - len(QUOTE) > 400
    assert start <= 240 and len(found["passage"]) - end <= 240
    assert found["passage"].startswith("clause") and found["passage"][-1].isdigit()
    assert (missed["passage"], missed["quote_spans"]) == ("", [])
    stored = json.dumps((await _heads(team.org, team.ns))[cid], default=str)
    assert "clause0" not in stored and "annex0" not in stored and "twelve" not in stored


async def test_a_source_edited_after_submission_reads_unchecked_superseded(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    assert (
        await _submit(team, ann, cid, [_revise(fact, citations=[_cite(document)])])
    ).status_code == 200
    await _handbook(team, ann, text=HANDBOOK.replace("twelve", "fourteen"))
    (item,) = await _plan_of(team, ann, cid)
    assert item["verdict_counts"] == {**NO_COUNTS, "unchecked": 1}
    assert item["reason_counts"] == {"superseded": 1}
    assert item["citations"] == [
        {
            "namespace": team.ns,
            "key": document["uri"],
            "version": document["revision"],
            "verdict": "unchecked",
            "reason": "superseded",
            "passage": "",
            "quote_spans": [],
        }
    ]


async def test_a_reviewer_without_access_sees_a_count_and_no_document_name(team: _Team) -> None:
    """Fails when the answer of a reader who cannot read the cited document holds its
    namespace, its key, its revision or a hash of it."""
    other = f"elsewhere-{team.tag}"
    wide = str(
        team.mint(
            org=team.org,
            namespaces=[team.ns, other],
            roles=["writer"],
            subject=team.name("ann"),
            is_service_account=False,
        )
    )
    fact = await _fact(team, wide, user_id="u1")
    document = await _handbook(team, wide, uri="docs/elsewhere-only.md", namespace=other)
    cid = await _opened(team, wide, [f"memory:{fact['memory_id']}"])
    cited = [_cite(document, namespace=other)]
    got = await _submit(team, wide, cid, [_revise(fact, citations=cited)])
    assert got.status_code == 200, got.text
    (own,) = got.json()["correction"]["plan"]
    assert (own["citations"][0]["key"], own["citations"][0]["verdict"]) == (
        document["uri"],
        "found",
    )
    assert own["readers"] == "user"
    row = (await _heads(team.org, team.ns))[cid]
    assert "u1" in row["people"]

    bob = team.token("bob", "admin")
    read = await team.call(bob, "knowledge.corrections.get", correction_id=cid)
    (item,) = read["correction"]["plan"]
    assert item["verdict_counts"] == {**NO_COUNTS, "unchecked": 1}
    assert item["citations"] == [
        {
            "namespace": None,
            "key": None,
            "version": None,
            "verdict": "unchecked",
            "reason": "unreadable",
            "passage": "",
            "quote_spans": [],
        }
    ]
    answer = json.dumps(read)
    hashes = (document["content_sha256"], text_sha256(compared_text(HANDBOOK)))
    assert not any(part in answer for part in (document["uri"], other, "clause0", *hashes))


async def test_after_the_source_is_erased_the_plan_holds_none_of_its_text(team: _Team) -> None:
    """Fails when any column of the row contains a sampled span of the document."""
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    plan = [_revise(fact, citations=[_cite(document), _cite(document, ALTERED)])]
    assert (await _submit(team, ann, cid, plan)).status_code == 200
    await team.call(ann, "knowledge.delete", source_uri=document["uri"])
    versions = json.dumps(await _versions(team.org, team.ns), default=str)
    spans = [HANDBOOK[n : n + 16] for n in range(0, len(HANDBOOK) - 16, 53)]
    assert len(spans) > 20 and not any(span in versions for span in spans)
    (item,) = await _plan_of(team, ann, cid)
    assert item["verdict_counts"] == {**NO_COUNTS, "unchecked": 1, "not_in_cited_revision": 1}
    assert {(c["key"], c["verdict"], c["passage"]) for c in item["citations"]} == {
        (None, "unchecked", ""),
        (None, "not_in_cited_revision", ""),
    }


async def test_an_unchecked_citation_refuses_the_plan_with_the_checks_reason(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    personal = await _fact(team, ann, user_id="u1")
    await _handbook(team, ann, text=HANDBOOK.replace("twelve", "fourteen"))
    hidden = {"uri": "docs/not-mine.md", "revision": 1}
    for item, reason in (
        (_revise(fact, citations=[_cite(document)]), "superseded"),
        (
            _revise(personal, citations=[_cite(hidden, namespace=f"hidden-{team.tag}")]),
            "unreadable",
        ),
    ):
        refused = await _submit(team, ann, cid, [item])
        assert _refused(refused) == (422, "VALIDATION_FAILED", "citation_unchecked"), refused.text
        detail = refused.json()["detail"]
        assert (detail["check_reason"], detail["item"], detail["index"]) == (reason, "price", 0)
    await _still_open(team, cid)


async def test_a_namespace_wide_item_citing_a_personal_document_is_refused(team: _Team) -> None:
    other = f"elsewhere-{team.tag}"
    wide = str(
        team.mint(
            org=team.org,
            namespaces=[team.ns, other],
            roles=["writer"],
            subject=team.name("ann"),
            is_service_account=False,
        )
    )
    cid, fact, shared = await _on_a_fact(team, wide)
    alice = str(
        team.mint(org=team.org, namespaces=[team.ns], roles=["writer"], read_user_id="alice")
    )
    personal = await _handbook(team, alice, uri="docs/alices-notes.md")
    elsewhere = await _handbook(team, wide, uri="docs/elsewhere.md", namespace=other)
    for cited, index in (
        ([_cite(shared), _cite(personal)], 1),
        ([_cite(elsewhere, namespace=other)], 0),
    ):
        refused = await _submit(team, wide, cid, [_revise(fact, citations=cited)])
        assert _refused(refused) == (422, "VALIDATION_FAILED", "citation_not_shared"), refused.text
        assert (refused.json()["detail"]["item"], refused.json()["detail"]["index"]) == (
            "price",
            index,
        )
    await _still_open(team, cid)


async def test_a_plan_that_names_a_report_it_cannot_resolve_is_refused_at_submission(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    fact = await _fact(team, ann)
    await _fact(team, ann, key="pricing/other", value="Seats are billed yearly.")
    document = await _handbook(team, ann)

    async def report(**target: Any) -> str:
        filed = await team.call(
            ann,
            "knowledge.reports.submit",
            agent="cli",
            kind="incorrect",
            problem="The price is wrong.",
            **target,
        )
        return str(filed["report_id"])

    on_document = await report(
        target_kind="document", target_key=document["uri"], target_doc_id=document["doc_id"]
    )
    on_other = await report(target_kind="memory", target_key="pricing/other")
    on_fact = await report(target_kind="memory", target_key="pricing/plan")
    refs = [f"report:{on_document}", f"report:{on_other}", f"report:{on_fact}"]
    cid = await _opened(team, ann, [f"memory:{fact['memory_id']}", *refs])
    for unresolved in (on_document, on_other, "never-filed"):
        refused = await _submit(
            team, ann, cid, [_revise(fact, supports=refs, resolves=[unresolved])]
        )
        assert _refused(refused) == (
            422,
            "VALIDATION_FAILED",
            "report_not_resolved_by_plan",
        ), refused.text
        assert refused.json()["detail"]["item"] == "price"
    await _still_open(team, cid)
    # The report on the row the item revises is resolved, and the plan rests on it alone.
    got = await _submit(team, ann, cid, [_revise(fact, supports=refs[2:], resolves=[on_fact])])
    assert got.status_code == 200, got.text
    (item,) = got.json()["correction"]["plan"]
    assert item["resolves"] == [on_fact] and item["verdict_counts"] == NO_COUNTS
    assert item["supports"] == [{"ref": refs[2], "kind": "report", "readable": True}]
    row = (await _heads(team.org, team.ns))[cid]
    assert set(row["report_ids"]) == {on_document, on_other, on_fact}
    assert team.name("ann") in row["people"]


async def test_an_unsupported_item_and_an_unreadable_reference_are_refused(team: _Team) -> None:
    """Fails when an item that rests on a run alone, or on a quote that is not in the
    cited revision, is stored, or when a reference that does not exist is told apart
    from one the author cannot read."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    run = await _run_ref(team, ann)
    for item in (
        _revise(fact, supports=[run]),
        _revise(
            fact, citations=[_cite(document, ALTERED)], supports=[f"document:{document['uri']}"]
        ),
    ):
        refused = await _submit(team, ann, cid, [item])
        assert _refused(refused) == (422, "VALIDATION_FAILED", "unsupported"), refused.text
    filed = await team.call(
        bob, "knowledge.reports.submit", agent="cli", kind="missing", problem="No refund policy."
    )
    details = []
    for ref in (f"report:{filed['report_id']}", "report:never-filed"):
        refused = await _submit(team, ann, cid, [_revise(fact, supports=[run, ref])])
        assert _refused(refused) == (422, "VALIDATION_FAILED", "reference_not_found"), refused.text
        details.append(refused.json()["detail"])
    assert details[0] == details[1] and details[0]["index"] == 1
    await _still_open(team, cid)


async def test_a_plan_on_a_moved_target_is_refused_at_close(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    await _fact(team, ann, value="The plan is $11 a month.")
    refused = await _submit(team, ann, cid, [_revise(fact, citations=[_cite(document)])])
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "target_changed"), refused.text
    assert refused.json()["detail"]["item"] == "price"
    add = {"item": "new", "action": "add", "target": {"agent": "cli", "memory_key": "pricing/plan"}}
    held = await _submit(
        team, ann, cid, [{**add, "value": "Seats are yearly.", "citations": [_cite(document)]}]
    )
    assert _refused(held) == (409, "PRECONDITION_FAILED", "key_holds_row"), held.text
    await _still_open(team, cid)


async def test_an_unreadable_target_is_answered_as_an_absent_one(team: _Team) -> None:
    """Fails when a row in another namespace and an id that names no row are answered
    differently. A token bound to one user is refused the op before any read."""
    other = f"elsewhere-{team.tag}"
    wide = str(
        team.mint(
            org=team.org,
            namespaces=[team.ns, other],
            roles=["writer"],
            subject=team.name("ann"),
            is_service_account=False,
        )
    )
    cid, _, document = await _on_a_fact(team, wide)
    elsewhere = await _fact(team, wide, namespace=other)
    absent = {**elsewhere, "memory_id": str(uuid.uuid4())}
    details = []
    for memory in (elsewhere, absent):
        refused = await _submit(team, wide, cid, [_revise(memory, citations=[_cite(document)])])
        assert _refused(refused) == (409, "PRECONDITION_FAILED", "target_not_found"), refused.text
        details.append(refused.json()["detail"])
    assert details[0] == details[1]
    await _still_open(team, cid)
    bound = str(
        team.mint(
            org=team.org,
            namespaces=[team.ns],
            roles=["writer"],
            subject=team.name("ann"),
            is_service_account=False,
            read_user_id="u1",
        )
    )
    narrowed = await _submit(team, bound, cid, [_revise(elsewhere, citations=[_cite(document)])])
    assert narrowed.status_code == 403, narrowed.text


async def test_a_revise_that_changes_nothing_is_refused(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    same = _revise(fact, value="The plan is $10 a month.", citations=[_cite(document)])
    refused = await _submit(team, ann, cid, [same])
    assert _refused(refused) == (422, "VALIDATION_FAILED", "no_change"), refused.text
    for body in (
        {"result": "awaiting_review"},
        {"result": "awaiting_review", "plan": []},
        {"result": "no_correction_needed", "plan": [_revise(fact, citations=[_cite(document)])]},
        {"result": "awaiting_review", "plan": [_revise(fact), _revise(fact, name="again")]},
        {"result": "awaiting_review", "plan": [_revise(fact, citations=[{"ref": {"key": "k"}}])]},
    ):
        bad = await team.send(
            ann, "knowledge.corrections.close", correction_id=cid, reason=WORDS, **body
        )
        assert bad.status_code == 422, bad.text
    await _still_open(team, cid)


async def test_a_blacklisted_value_refuses_the_plan_and_stores_nothing(team: _Team) -> None:
    """Fails when a value the write refuses is stored as a plan, or is refused with
    another status or code than the write's own."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, fact, document = await _on_a_fact(team, ann)
    await team.call(
        bob,
        "blacklist.add",
        pattern="never-store-this-phrase",
        pattern_type="substring",
        scope="namespace",
        reason="consent",
        created_by="bob",
    )
    value = "The plan is never-store-this-phrase a month."
    direct = await team.send(ann, "memory.set", agent="cli", memory_key="pricing/x", value=value)
    assert direct.status_code >= 400, direct.text
    plan = [_revise(fact, value=value, citations=[_cite(document)])]
    refused = await _submit(team, ann, cid, plan)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (
        direct.status_code,
        direct.json()["detail"]["code"],
    ), refused.text
    assert refused.json()["detail"]["item"] == "price"
    # A sentinel write lands after the refusal; the correction still holds no plan.
    await _fact(team, ann, key="pricing/sentinel", value="Seats are billed yearly.")
    await _still_open(team, cid)


async def test_a_value_that_reads_as_a_credential_and_a_revise_of_a_high_row_are_refused(
    team: _Team,
) -> None:
    """Fails when a plan stores a value that reads as a credential, or judges the write
    over a row its writer declared `high` at the level of the proposed text."""
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    # The shape of a credential with a nonce body, never a real one.
    key = "sk-" + "proj-" + uuid.uuid4().hex + uuid.uuid4().hex[:8]
    add = {"item": "price", "action": "add", "target": {"agent": "cli", "memory_key": "ops/key"}}
    private = {"agent": "cli", "memory_key": "pricing/staff"}
    await team.call(ann, "memory.set", **private, value="Staff pay $9 a month.", sensitivity="high")
    declared = await team.call(ann, "memory.get", **private)
    assert declared["sensitivity"] == "high"
    for item in (
        _revise(fact, value=f"The plan key is {key}."),
        {**add, "value": {"note": f"The plan key is {key}."}},
        _revise(declared),
    ):
        refused = await _submit(team, ann, cid, [{**item, "citations": [_cite(document)]}])
        assert _refused(refused) == (422, "VALIDATION_FAILED", "sensitive_text"), refused.text
        assert refused.json()["detail"]["item"] == "price"
    await _still_open(team, cid)


async def test_a_value_over_the_rows_char_limit_refuses_the_plan(team: _Team) -> None:
    """Fails when a revise of a capped row passes with a value over the cap: the write
    an acceptance makes carries the row's `char_limit`."""
    ann = team.token("ann", "writer")
    document = await _handbook(team, ann)
    key = {"agent": "cli", "memory_key": "pricing/capped"}
    await team.call(ann, "memory.set", **key, value="The plan is $10 a month.", char_limit=40)
    fact = await team.call(ann, "memory.get", **key)
    cid = await _opened(team, ann, [f"memory:{fact['memory_id']}"])
    long = "The plan is $12 a month for every seat, billed each year."
    refused = await _submit(
        team, ann, cid, [_revise(fact, value=long, citations=[_cite(document)])]
    )
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"]) == (422, "CHAR_LIMIT_EXCEEDED"), refused.text
    assert detail["item"] == "price"
    await _still_open(team, cid)
    within = await _submit(team, ann, cid, [_revise(fact, citations=[_cite(document)])])
    assert within.status_code == 200, within.text


async def test_an_add_of_an_agents_definition_or_a_procedure_is_refused_with_the_items_name(
    team: _Team,
) -> None:
    """Fails when an `add` of a definition outside the namespace-wide `definition/` row,
    or of a row of type `procedural`, is stored in a plan or refused without its name."""
    ann = team.token("ann", "writer")
    cid, _, document = await _on_a_fact(team, ann)
    for target, reason in (
        ({"memory_key": "terms/seat", "memory_type": "definition"}, "definition_scope"),
        ({"memory_key": "definition/seat"}, "definition_scope"),
        ({"memory_key": "procedure_seat", "memory_type": "procedural"}, "type_not_supported"),
    ):
        add = {"item": "term", "action": "add", "target": {"agent": "cli", **target}}
        refused = await _submit(
            team, ann, cid, [{**add, "value": "A seat is a user.", "citations": [_cite(document)]}]
        )
        assert _refused(refused) == (422, "VALIDATION_FAILED", reason), refused.text
        assert refused.json()["detail"]["item"] == "term"
    await _still_open(team, cid)


async def test_a_plan_over_a_pinned_row_passes_the_dry_run(team: _Team) -> None:
    """Fails when the row's pin makes the dry run refuse: the write an acceptance makes
    carries the pin."""
    ann = team.token("ann", "writer")
    document = await _handbook(team, ann)
    key = {"agent": "cli", "memory_key": "pricing/pinned"}
    await team.call(ann, "memory.pin", **key, value="The plan is $10 a month.", tags=["price"])
    fact = await team.call(ann, "memory.get", **key)
    assert fact["pinned"] is True
    cid = await _opened(team, ann, [f"memory:{fact['memory_id']}"])
    got = await _submit(team, ann, cid, [_revise(fact, citations=[_cite(document)])])
    assert got.status_code == 200, got.text
    assert got.json()["correction"]["plan"][0]["target"]["memory_key"] == "pricing/pinned"
    # The row is as it was: the dry run wrote nothing.
    assert (await team.call(ann, "memory.get", **key))["version_text"] == fact["version_text"]


async def test_a_reference_the_reader_cannot_read_is_served_without_its_name(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    side = await _fact(team, ann, key="pricing/side", value="Seats are billed yearly.")
    run = await _run_ref(team, ann)
    item = _revise(
        fact,
        citations=[_cite(document)],
        supports=[run],
        conflicting=[f"memory:{side['memory_id']}", f"document:{document['uri']}@1"],
    )
    assert (await _submit(team, ann, cid, [item])).status_code == 200
    await team.call(ann, "memory.delete", agent="cli", memory_key="pricing/side")
    (served,) = await _plan_of(team, team.token("bob", "admin"), cid)
    assert served["supports"] == [{"ref": run, "kind": "run", "readable": True}]
    assert served["conflicting"] == [
        {"ref": None, "kind": "memory", "readable": False},
        {"ref": f"document:{document['uri']}@1", "kind": "document", "readable": True},
    ]
    assert side["memory_id"] not in json.dumps(served)


async def test_cancel_rejects_a_plan_and_a_repeat_changes_nothing(team: _Team) -> None:
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, fact, document = await _on_a_fact(team, ann)
    plan = [_revise(fact, citations=[_cite(document)])]
    submitted = (await _submit(team, ann, cid, plan)).json()["correction"]
    stranger = await _cancel(team, team.token("cat", "writer"), cid)
    assert stranger.status_code == 404, stranger.text
    first = await _cancel(team, bob, cid, "  The handbook is out of date.\n")
    assert first.status_code == 200, first.text
    rejected = first.json()["correction"]
    assert (rejected["state"], rejected["result"], rejected["plan_state"]) == (
        "closed",
        "awaiting_review",
        "rejected",
    )
    assert (rejected["version"], rejected["decided_by"]) == (3, team.name("bob"))
    assert rejected["plan_sha256"] == submitted["plan_sha256"] and rejected["actions"] == []
    # The closing reason keeps its field; the rejecter's words are served beside it.
    assert (rejected["reason"], rejected["decision_reason"]) == (
        WORDS,
        "The handbook is out of date.",
    )
    row = (await _heads(team.org, team.ns))[cid]
    assert (row["plan_state"], row["decided_by"], row["decision_reason"], row["actor"]) == (
        "rejected",
        team.name("bob"),
        "The handbook is out of date.",
        f"human:{team.name('bob')}",
    )
    assert row["plan"] and row["state"] == "closed" and row["reason"] == WORDS
    again = await _cancel(team, ann, cid, "Another reason.")
    assert again.status_code == 200 and again.json()["correction"]["version"] == 3
    assert again.json()["correction"]["decision_reason"] == "The handbook is out of date."
    assert (await _heads(team.org, team.ns))[cid]["decision_reason"] == row["decision_reason"]
    read = await team.call(ann, "knowledge.corrections.get", correction_id=cid)
    assert read["correction"]["decision_reason"] == "The handbook is out of date."
    # A rejected plan takes no further plan, and the next open is a new attempt.
    late = await _submit(team, ann, cid, [_revise(fact, value="The plan is $13 a month.")])
    assert _refused(late) == (409, "PRECONDITION_FAILED", "state"), late.text
    assert await _opened(team, ann, [f"memory:{fact['memory_id']}"]) == cid[:-2] + "02"
    # An applied plan is no longer anyone's to reject.
    applied = _stored(team.org, team.ns, 9, opened_by=f"human:{team.name('ann')}")
    applied |= {"state": "closed", "result": "awaiting_review", "plan_state": "applied"}
    await _store([applied])
    refused = await _cancel(team, bob, applied["correction_id"])
    assert _refused(refused) == (409, "PRECONDITION_FAILED", "state"), refused.text
    assert refused.json()["detail"]["plan_state"] == "applied"


async def test_a_repeated_close_with_the_same_plan_answers_the_stored_hash(team: _Team) -> None:
    ann = team.token("ann", "writer")
    cid, fact, document = await _on_a_fact(team, ann)
    plan = [_revise(fact, citations=[_cite(document), _cite(document, ALTERED)])]
    first = (await _submit(team, ann, cid, plan)).json()["correction"]
    again = await _submit(team, ann, cid, plan)
    assert again.status_code == 200, again.text
    assert again.json()["correction"]["plan_sha256"] == first["plan_sha256"]
    assert again.json()["correction"]["version"] == first["version"] == 2
    for other in (
        [_revise(fact, value="The plan is $13 a month.", citations=plan[0]["citations"])],
        [_revise(fact, citations=[_cite(document)], supports=[await _run_ref(team, ann)])],
    ):
        refused = await _submit(team, ann, cid, other)
        assert _refused(refused) == (409, "PRECONDITION_FAILED", "state"), refused.text
        assert refused.json()["detail"]["result"] == "awaiting_review"
    assert _refused(await _close(team, ann, cid, "no_correction_needed"))[2] == "state"
    assert (await _heads(team.org, team.ns))[cid]["version"] == 2
    # A host that stopped opens the same inputs and gets the same correction and hash.
    resumed = await team.call(
        ann, "knowledge.corrections.open", inputs=[f"memory:{fact['memory_id']}"]
    )
    assert resumed["resumed"] is True
    assert (resumed["correction"]["correction_id"], resumed["correction"]["plan_sha256"]) == (
        cid,
        first["plan_sha256"],
    )


async def test_close_and_cancel_at_once_leave_one_final_state(team: _Team) -> None:
    """Fails when the row ends with a plan and `cancelled`, or with two final states."""
    ann, bob = team.token("ann", "writer"), team.token("bob", "admin")
    cid, fact, document = await _on_a_fact(team, ann)
    plan = [_revise(fact, citations=[_cite(document)])]
    closed, cancelled = await asyncio.gather(_submit(team, ann, cid, plan), _cancel(team, bob, cid))
    assert cancelled.status_code == 200, cancelled.text
    versions = [v for v in await _versions(team.org, team.ns) if v["correction_id"] == cid]
    assert len({v["version"] for v in versions}) == len(versions)
    head = versions[-1]
    if closed.status_code == 200:
        # The plan landed first, and the cancel rejected it.
        assert (head["state"], head["result"], head["plan_state"]) == (
            "closed",
            "awaiting_review",
            "rejected",
        )
        assert head["plan"] and head["version"] == 3
    else:
        assert _refused(closed) == (409, "PRECONDITION_FAILED", "state"), closed.text
        assert (head["state"], head["plan"], head["plan_state"], head["version"]) == (
            "cancelled",
            "",
            "",
            2,
        )


def _plan_body(org: str, cid: str, memory: Any, **item: Any) -> KnowledgeCorrectionsCloseInput:
    target = {
        "memory_id": memory.memory_id,
        "version": memory.version,
        "content_sha256": memory.content_sha256,
    }
    change = {"item": "price", "action": "revise", "target": target, **item}
    return KnowledgeCorrectionsCloseInput(
        org=org,
        namespace=NS,
        correction_id=cid,
        result="awaiting_review",
        reason=WORDS,
        plan=[{"value": "The plan is $12 a month.", **change}],
    )


async def _fact_and_report(org: str) -> tuple[Any, str]:
    """A fact and a report on it, in process, as the caller the auth seam names."""
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "pricing/plan"}
    await handle_memory_set(MemorySetInput(**key, value="The plan is $10 a month."))
    memory = await handle_memory_get(MemoryGetInput(**key))
    filed = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org,
            namespace=NS,
            agent="cli",
            kind="incorrect",
            target_kind="memory",
            target_key="pricing/plan",
            problem="The price is wrong.",
        )
    )
    return memory, str(filed.report_id)


@pytest.mark.usefixtures("rolled_out")
async def test_a_cancel_between_the_checks_and_the_claim_stores_no_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan checked against an open correction is written onto the
    correction a cancel ended while the checks ran: the claim re-reads the row."""
    org = unique_org("corrq")
    _as(monkeypatch, org, "alice", Role.WRITER)
    memory, report = await _fact_and_report(org)
    cid = (await _open(org, [f"memory:{memory.memory_id}"])).correction.correction_id
    checked = plans.checked

    async def checked_then_cancelled(*args: Any, **kw: Any) -> Any:
        submitted = await checked(*args, **kw)
        await corrections_app.handle_knowledge_corrections_cancel(
            KnowledgeCorrectionsCancelInput(
                org=org, namespace=NS, correction_id=cid, reason="The host stopped."
            )
        )
        return submitted

    monkeypatch.setattr(plans, "checked", checked_then_cancelled)
    with pytest.raises(PreconditionFailedError) as refused:
        await corrections_app.handle_knowledge_corrections_close(
            _plan_body(org, cid, memory, supports=[f"report:{report}"])
        )
    assert (refused.value.extra["reason"], refused.value.extra["state"]) == ("state", "cancelled")
    head = (await _heads(org, NS))[cid]
    assert (head["version"], head["state"], head["plan"], head["plan_state"]) == (
        2,
        "cancelled",
        "",
        "",
    )


@pytest.mark.usefixtures("rolled_out")
async def test_a_close_whose_reply_is_lost_is_answered_by_its_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retry of a close whose insert landed is refused, writes a second
    version or answers another hash."""
    org = unique_org("corrz")
    _as(monkeypatch, org, "alice", Role.WRITER)
    memory, report = await _fact_and_report(org)
    cid = (await _open(org, [f"memory:{memory.memory_id}"])).correction.correction_id
    body = _plan_body(org, cid, memory, supports=[f"report:{report}"], resolves=[report])
    insert = corrections_store.insert_version

    async def lands_then_fails(row: dict[str, Any]) -> None:
        await insert(row)
        raise ConnectionError("the reply was lost")

    monkeypatch.setattr(corrections_store, "insert_version", lands_then_fails)
    with pytest.raises(ConnectionError):
        await corrections_app.handle_knowledge_corrections_close(body)
    monkeypatch.setattr(corrections_store, "insert_version", insert)
    head = (await _heads(org, NS))[cid]
    retry = (await corrections_app.handle_knowledge_corrections_close(body)).correction
    assert (retry.version, retry.plan_state, retry.plan_sha256) == (
        2,
        "awaiting_review",
        head["plan_sha256"],
    )
    assert [v["version"] for v in await _versions(org, NS)][-1] == 2
    assert retry.plan[0].resolves == [report] and head["report_ids"] == [report]


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_a_filer_or_a_target_user_a_plan_names_removes_the_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan adds a report's filer or a target's user without naming them
    in `people`: the user's erasure would then leave the plan behind."""
    org = unique_org("corre")
    _as(monkeypatch, org, "bob", Role.WRITER)
    memory, report = await _fact_and_report(org)
    key = {"org": org, "namespace": NS, "agent": "cli", "user_id": "carol"}
    await handle_memory_set(MemorySetInput(**key, memory_key="notes/price", value="Carol pays $9."))
    private = await handle_memory_get(MemoryGetInput(**key, memory_key="notes/price"))
    _as(monkeypatch, org, "alice", Role.ADMIN)
    ids = []
    for target, item in (
        (memory, {"supports": [f"report:{report}"]}),
        (private, {"supports": [f"report:{report}"], "value": "Carol pays $12."}),
    ):
        cid = (await _open(org, [await _run(org)])).correction.correction_id
        await corrections_app.handle_knowledge_corrections_close(
            _plan_body(org, cid, target, **item)
        )
        ids.append(cid)
    untouched = (await _open(org, [await _run(org)])).correction.correction_id
    heads = await _heads(org, NS)
    assert heads[ids[0]]["people"] == ["alice", "bob"]
    assert heads[ids[1]]["people"] == ["alice", "bob", "carol"]
    await steps_ledgers.delete_corrections_by_user(org, ["carol"])
    assert set(await _heads(org, NS)) == {ids[0], untouched}
    await steps_ledgers.delete_corrections_by_user(org, ["bob"])
    assert set(await _heads(org, NS)) == {untouched}


async def _document_reads(request_id: str) -> list[str]:
    """The statements one request ran on the documents table."""
    await get_client().execute("SYSTEM FLUSH LOGS query_log")
    logged = await get_client().query_all(
        "SELECT query FROM system.query_log WHERE type = 'QueryFinish'"
        " AND event_date >= yesterday() AND has(tables, 'loom.documents')"
        " AND position(log_comment, {rid:String}) > 0",
        params={"rid": request_id},
    )
    return [str(r["query"]) for r in logged]


async def test_get_of_a_ten_item_plan_makes_one_check_call(team: _Team) -> None:
    """Fails when a get of a plan of 10 items and 50 citations in 4 namespaces, or the
    close that submits it, issues a second check call or reads the text of one document
    twice."""
    spaces = [team.ns, *(f"wide{n}-{team.tag}" for n in range(3))]
    wide = str(
        team.mint(
            org=team.org,
            namespaces=spaces,
            roles=["writer"],
            subject=team.name("ann"),
            is_service_account=False,
        )
    )
    documents = [
        await _handbook(team, wide, uri=f"docs/handbook-{n}.md", namespace=space)
        for n, space in enumerate(spaces)
    ]
    quotes = [f"clause{n:03d} clause{n + 1:03d}" for n in range(0, 10, 2)]
    rules_held = (
        "Invoices are sent on Mondays",
        "Backups run every night",
        "Tickets close after a week",
        "Seats are billed yearly",
        "Logs are kept ninety days",
        "Passwords rotate each quarter",
        "Deploys freeze on Fridays",
        "Reviews need two approvals",
        "Alerts page whoever is on call",
        "Trials last fourteen days",
    )
    for n, text in enumerate(rules_held):
        await team.call(
            wide, "memory.set", agent="cli", user_id="u1", memory_key=f"wide/fact-{n}", value=text
        )
    plan, facts = [], []
    for n, text in enumerate(rules_held):
        # Read once every write has landed: a later write may touch a row it resembles.
        fact = await team.call(
            wide, "memory.get", agent="cli", user_id="u1", memory_key=f"wide/fact-{n}"
        )
        facts.append(fact)
        document, space = documents[n % 4], spaces[n % 4]
        cited = [_cite(document, quote, namespace=space) for quote in quotes]
        plan.append(
            _revise(fact, name=f"item-{n}", value=f"{text}, without exception.", citations=cited)
        )
    cid = await _opened(team, wide, [f"memory:{facts[0]['memory_id']}"])
    submitted = await _submit(team, wide, cid, plan)
    assert submitted.status_code == 200, submitted.text
    got = await team.send(wide, "knowledge.corrections.get", correction_id=cid)
    assert got.status_code == 200, got.text
    served = got.json()["correction"]["plan"]
    assert [item["verdict_counts"] for item in served] == [{**NO_COUNTS, "found": 5}] * 10
    assert all(c["passage"] for item in served for c in item["citations"])
    # The close answers from the check it made: what it serves is what a get serves.
    assert submitted.json()["correction"]["plan"] == served
    for answer in (submitted, got):
        statements = await _document_reads(answer.headers["X-Request-Id"])
        # One check: per namespace, one read of the documents' heads and one of their text.
        assert len(statements) == 2 * len(spaces), statements
        assert sum("content.size" in s for s in statements) == len(spaces)


async def test_a_service_accounts_plan_is_judged_where_review_is_required(team: _Team) -> None:
    """In a namespace whose review rule is on, a service account's own write over a fact
    is refused, and a correction plan is the way through. Fails when the plan's dry run
    meets that refusal, so a service account can submit no plan there, or when the
    submission changes the fact."""
    ann, admin = team.token("ann", "writer"), team.token("ann", "admin")
    bot = team.mint(
        org=team.org,
        namespaces=[team.ns],
        roles=["writer"],
        subject=team.name("bot"),
        is_service_account=True,
    )
    fact, document = await _fact(team, ann), await _handbook(team, ann)
    await team.call(admin, "namespace.register", owner_email="owner@example.com")
    # The rule, as a person's turn-on stores it on a server that requires sign-in.
    await get_client().execute(
        "INSERT INTO loom.namespaces SELECT * REPLACE ('independent' AS review_policy, "
        "updated_at + INTERVAL 1 SECOND AS updated_at) FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": team.org, "ns": team.ns},
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    assert (await team.call(ann, "namespace.get"))["review_policy"] == "independent"

    direct = await team.send(
        bot, "memory.set", agent="cli", memory_key="pricing/plan", value="The plan is $12 a month."
    )
    assert _refused(direct)[:2] == (409, "KEY_HOLDS_FACT"), direct.text
    assert "knowledge.corrections.open" in direct.json()["detail"]["message"]

    cid = await _opened(team, bot, [f"memory:{fact['memory_id']}"])
    got = await _submit(team, bot, cid, [_revise(fact, citations=[_cite(document)])])
    assert got.status_code == 200, got.text
    served = got.json()["correction"]
    state = ("state", "result", "plan_state", "plan_items", "applied_items")
    assert tuple(served[f] for f in state) == ("closed", "awaiting_review", "awaiting_review", 1, 0)
    assert await team.call(ann, "memory.get", agent="cli", memory_key="pricing/plan") == fact
