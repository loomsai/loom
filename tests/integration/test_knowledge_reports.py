"""Knowledge reports against a real ClickHouse: a report version stored and read back with
every column, the latest version winning, the queue's filters, the handlers' submit,
update and evidence under the per-report claim, a report with no target resolved by a
reference to the fact that answers it, a report that names the search that found nothing
usable, and both erasure steps. The handlers run in-process with auth off, where the
reporter is the identity's agent; the reports filed after a search over HTTP, and one
more, go through the Python SDK against the server."""

from __future__ import annotations

import asyncio
import sys
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core import pg  # noqa: E402
from server.core.ch import CHClient, get_client  # noqa: E402
from server.core.errors import LoomServerError, ValidationError  # noqa: E402
from server.erasure.store import steps_ledgers  # noqa: E402
from server.erasure.store.predicates import REPORT_PERSON  # noqa: E402
from server.knowledge.api.models_reports import (  # noqa: E402
    KnowledgeReportSearch,
    KnowledgeReportsEvidenceInput,
    KnowledgeReportsGetInput,
    KnowledgeReportsListInput,
    KnowledgeReportsSubmitInput,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.app import reports as reports_app  # noqa: E402
from server.knowledge.domain import reports as rules  # noqa: E402
from server.knowledge.store import reports as reports_store  # noqa: E402
from server.memory.api.models_crud import MemoryGetInput, MemorySetInput  # noqa: E402
from server.memory.api.models_lifecycle import MemoryPromoteInput  # noqa: E402
from server.memory.app.handlers import handle_memory_get  # noqa: E402
from server.memory.app.promote import handle_memory_promote  # noqa: E402
from server.memory.app.write import handle_memory_set  # noqa: E402
from server.tasks.api.models_run import RunBeginInput  # noqa: E402
from server.tasks.app.run import handle_run_begin  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.usefixtures("ch_target_required")
# Cases that seed or count ClickHouse report versions or statements, which the Postgres
# authority neither reads nor sends; tests/integration/test_pg_reports_writes.py covers its
# reads.
_CLICKHOUSE_VERSIONS = pytest.mark.skipif(pg.enabled(), reason="ClickHouse report versions")

NS = "reports"
T0 = datetime(2026, 1, 5, 9, 30, 0, 123000)


@pytest.fixture(autouse=True)
async def _ch_connected():
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _row(org: str, report_id: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "agent": "claude-code",
        "user_id": "bob",
        "session_id": "s1",
        "report_id": report_id,
        "version": 1,
        "kind": "outdated",
        "state": "open",
        "target_kind": "document",
        "target_key": "docs/pricing.md",
        "target_version": 3,
        "target_sha256": "a" * 64,
        "target_copy": "acl-0123456789abcdef01234567/11111111-1111-4111-8111-111111111111",
        "problem": "The price changed.",
        "suggested_correction": "It is $20.",
        "run_id": "r1",
        "evidence": ["run:r1", "gap:g1"],
        "related": ["other"],
        "reporter": "alice",
        "assignee": "",
        "reason": "",
        "reason_by": "",
        "resolution_revision": "",
        "resolution_kind": "",
        "resolution_key": "",
        "resolution_agent": "",
        "search": "",
        "resolution_action": "",
        "remove_what": "",
        "actor": "human:alice",
        "written_by": "alice",
        "source_class": "asserted",
        "created_at": T0,
        "updated_at": T0,
        **kw,
    }


@_CLICKHOUSE_VERSIONS
async def test_a_version_stores_every_column_and_the_latest_wins() -> None:
    org = unique_org("reportsi")
    first = _row(org, "r-1")
    await reports_store.insert_version(first)
    got = await reports_store.latest(org, NS, "r-1")
    assert got == first

    taken = _row(
        org,
        "r-1",
        version=2,
        state="taken",
        assignee="maria",
        actor="human:maria",
        written_by="maria",
        updated_at=T0 + timedelta(minutes=1),
    )
    await reports_store.insert_version(taken)
    assert await reports_store.latest(org, NS, "r-1") == taken
    # A reference's columns are stored and read back beside the revision read at it, and
    # the search the report was filed with as its text.
    named = _row(
        org,
        "r-2",
        kind="missing",
        state="resolved",
        target_kind="",
        target_key="",
        target_version=0,
        target_sha256="",
        target_copy="",
        resolution_revision="1765000000000000456",
        resolution_kind="memory",
        resolution_key="policy/refunds",
        resolution_agent="docs-bot",
        search=rules.search_text(
            rules.check_search(
                "", KnowledgeReportSearch(request_id="req-1", op="memory.search").model_dump()
            )
        ),
    )
    await reports_store.insert_version(named)
    assert await reports_store.latest(org, NS, "r-2") == named
    assert [r["report_id"] for r in await reports_store.latest_many(org, NS, ["r-1", "x"])] == [
        "r-1"
    ]
    assert await reports_store.latest(org, "other", "r-1") is None


@_CLICKHOUSE_VERSIONS
async def test_the_queue_filters_and_orders_by_the_latest_change() -> None:
    org = unique_org("reportsq")
    await reports_store.insert_version(
        _row(org, "a", kind="missing", target_kind="", target_key="")
    )
    await reports_store.insert_version(
        _row(org, "b", state="taken", assignee="maria", updated_at=T0 + timedelta(minutes=5))
    )

    async def ids(**kw: Any) -> list[str]:
        base: dict[str, Any] = {
            "states": [],
            "kinds": [],
            "target_kind": "",
            "target_key": "",
            "assignee": "",
            "reporter": "",
            "limit": 50,
        }
        page = await reports_store.list_reports(org, NS, **{**base, **kw})
        return [r["report_id"] for r in page.rows]

    assert await ids() == ["b", "a"]
    assert await ids(states=["open"]) == ["a"]
    assert await ids(kinds=["missing"]) == ["a"]
    assert await ids(target_kind="document", target_key="docs/pricing.md") == ["b"]
    assert await ids(assignee="maria") == ["b"]
    assert await ids(reporter="nobody") == []
    # An older report on the namespace's own copy of b's address: a copy filter applies
    # before the limit, and keeps every report that is not about a document.
    mirrored = _row(org, "b")["target_copy"]
    await reports_store.insert_version(
        _row(org, "c", target_copy="", updated_at=T0 + timedelta(minutes=1))
    )
    assert sorted(await reports_store.copies_at(org, NS, "docs/pricing.md")) == ["", mirrored]
    assert await ids(target_key="docs/pricing.md", limit=1) == ["b"]
    assert await ids(target_key="docs/pricing.md", copies=[""], limit=1) == ["c"]
    assert await ids(copies=[]) == ["a"]


async def test_handlers_file_take_and_add_evidence_under_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("reportsh")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    body = {"org": org, "namespace": NS, "agent": "cli"}
    out = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(**body, kind="missing", problem="No refund policy.")
    )
    again = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(**body, kind="missing", problem="No  refund policy.")
    )
    assert again.report_id == out.report_id and again.version == 1

    async def writer() -> tuple[str, str, str]:
        row = await reports_store.latest(org, NS, out.report_id)
        assert row is not None
        return row["actor"], row["written_by"], row["source_class"]

    # Each version names its own writer; with auth off, the identity's agent or "-".
    assert await writer() == ("cli", "cli", "asserted")

    upd = {"org": org, "namespace": NS, "report_id": out.report_id}
    taken = await reports_app.handle_knowledge_reports_update(
        KnowledgeReportsUpdateInput(**upd, action="take")
    )
    asked = await reports_app.handle_knowledge_reports_update(
        KnowledgeReportsUpdateInput(**upd, action="request_evidence", reason="Which runs?")
    )
    assert (taken.version, asked.state, asked.version) == (2, "needs_evidence", 3)
    assert await writer() == ("-", "-", "asserted")
    # A run the report cites must exist in the namespace.
    await handle_run_begin(RunBeginInput(**body, run_id="r9", goal="Find the refund policy."))
    added = await reports_app.handle_knowledge_reports_evidence(
        KnowledgeReportsEvidenceInput(**upd, evidence=["run:r9"])
    )
    assert (added.state, added.version) == ("taken", 4)
    assert await writer() == ("cli", "cli", "asserted")

    got = await reports_app.handle_knowledge_reports_get(KnowledgeReportsGetInput(**upd))
    assert got.found and got.report is not None
    report = got.report
    # With auth off no person stands behind the maintainer: the identity's sentinel.
    assert (report.reporter, report.assignee, report.evidence) == ("cli", "-", ["run:r9"])
    assert report.problem == "No refund policy." and report.target_readable


async def test_a_report_filed_through_the_sdk_without_a_run_is_stored(agent: Any) -> None:
    """`Agent.call` sends `run_id` "-" when its caller names no run. Read as a run's id it
    is looked up, not found, and the report is refused with a 422."""
    from loom.errors import ValidationError

    filed = await agent.call(
        "knowledge.reports.submit", kind="missing", problem="No refund policy."
    )
    assert (filed["state"], filed["version"]) == ("open", 1)
    row = await reports_store.latest(agent.org, agent.namespace, filed["report_id"])
    assert row is not None and row["run_id"] == ""
    got = await agent.call("knowledge.reports.get", report_id=filed["report_id"])
    assert got["found"] and (got["report"]["run_id"], got["report"]["evidence"]) == ("", [])
    # A run that is named and does not exist is still refused, and nothing is filed.
    with pytest.raises(ValidationError, match="'run:no-such-run' was not found"):
        await agent.call(
            "knowledge.reports.submit",
            run_id="no-such-run",
            kind="missing",
            problem="No returns policy.",
        )
    stored = await reports_store.list_reports(
        agent.org,
        agent.namespace,
        states=[],
        kinds=[],
        target_kind="",
        target_key="",
        assignee="",
        reporter="",
        limit=50,
    )
    assert [r["report_id"] for r in stored.rows] == [filed["report_id"]]


async def test_a_memory_version_above_2_53_is_filed_and_read_back_exactly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("reportsv")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "pricing/plan"}
    await handle_memory_set(MemorySetInput(**key, value="The plan is $20 a month."))
    read = await handle_memory_get(MemoryGetInput(**key))
    # A nanosecond version, which a JavaScript number rounds: the client sends the text.
    assert read.version_text is not None and int(read.version_text) > 2**53
    out = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org,
            namespace=NS,
            agent="cli",
            kind="outdated",
            target_kind="memory",
            target_key="pricing/plan",
            target_version=read.version_text,
            problem="The plan is $25 a month now.",
        )
    )
    row = await reports_store.latest(org, NS, out.report_id)
    assert row is not None and row["target_version"] == int(read.version_text)
    got = await reports_app.handle_knowledge_reports_get(
        KnowledgeReportsGetInput(org=org, namespace=NS, report_id=out.report_id)
    )
    assert got.report is not None
    report = got.report
    assert (report.target_version_text, report.target_changed) == (read.version_text, False)


@_CLICKHOUSE_VERSIONS
async def test_a_user_erasure_deletes_filed_reports_and_clears_the_taker() -> None:
    org = unique_org("reportse")
    await reports_store.insert_version(_row(org, "filed", reporter="alice"))
    await reports_store.insert_version(_row(org, "as-user", reporter="carol", user_id="Alice"))
    await reports_store.insert_version(_row(org, "taken", reporter="carol", assignee="alice"))
    await steps_ledgers.delete_knowledge_reports_by_user(org, ["alice"])
    assert await reports_store.latest(org, NS, "filed") is None
    assert await reports_store.latest(org, NS, "as-user") is None
    kept = await reports_store.latest(org, NS, "taken")
    assert kept is not None and kept["assignee"] == "" and kept["reporter"] == "carol"


@_CLICKHOUSE_VERSIONS
async def test_a_user_erasure_clears_what_a_maintainer_wrote_in_every_version() -> None:
    org = unique_org("reportsm")
    asked = {"reporter": "carol", "reason": "Which run?", "reason_by": "alice"}
    carol = {"actor": "human:carol", "written_by": "carol"}
    await reports_store.insert_version(_row(org, "asked", **carol))
    # alice asked for evidence without taking the report; carol's evidence carried it on.
    await reports_store.insert_version(
        _row(org, "asked", version=2, state="needs_evidence", actor="human:Alice", **asked)
    )
    await reports_store.insert_version(
        _row(org, "asked", version=3, evidence=["run:r1", "run:r2"], **carol, **asked)
    )
    # alice resolved a missing-knowledge report in her own words; mark's link carried them.
    missing = {
        "reporter": "carol",
        "kind": "missing",
        "target_kind": "",
        "target_key": "",
        "target_version": 0,
        "target_sha256": "",
    }
    resolved = {**missing, "state": "resolved", "resolution_revision": "See the FAQ."}
    await reports_store.insert_version(_row(org, "missing", **carol, **missing))
    await reports_store.insert_version(
        _row(org, "missing", version=2, actor="human:Alice", reason_by="alice", **resolved)
    )
    await reports_store.insert_version(
        _row(
            org,
            "missing",
            version=3,
            related=["other", "asked"],
            actor="human:mark",
            written_by="mark",
            reason_by="alice",
            **resolved,
        )
    )
    census = (
        "SELECT count() AS n FROM loom.knowledge_reports FINAL"
        f" WHERE org = {{org:String}} AND {REPORT_PERSON}"
    )
    params = {"org": org, "spellings": ["alice"]}
    assert (await get_client().query_one(census, params))["n"] == 2
    await steps_ledgers.delete_knowledge_reports_by_user(org, ["alice"])
    assert (await get_client().query_one(census, params))["n"] == 0
    # No version, merged or not, still names alice or holds her words.
    left = await get_client().query_one(
        "SELECT count() AS n FROM loom.knowledge_reports WHERE org = {org:String}"
        " AND (reason_by != '' OR reason != '' OR resolution_revision != ''"
        " OR lowerUTF8(actor) = 'human:alice' OR written_by = 'alice')",
        {"org": org},
    )
    assert left["n"] == 0
    kept = await reports_store.latest(org, NS, "asked")
    assert kept is not None
    assert (kept["reporter"], kept["problem"], kept["actor"]) == (
        "carol",
        "The price changed.",
        "human:carol",
    )
    assert kept["evidence"] == ["run:r1", "run:r2"]
    linked = await reports_store.latest(org, NS, "missing")
    assert linked is not None
    assert (linked["state"], linked["actor"], linked["related"]) == (
        "resolved",
        "human:mark",
        ["other", "asked"],
    )


@_CLICKHOUSE_VERSIONS
async def test_a_user_erasure_finds_the_versions_their_service_account_wrote() -> None:
    org = unique_org("reportss")
    carol = {"reporter": "carol", "actor": "human:carol", "written_by": "carol"}
    await reports_store.insert_version(_row(org, "linked", **carol))
    # alice linked a related report through her service account, whose principal is not her
    # name: the version's writer is all that ties it to her.
    await reports_store.insert_version(
        _row(
            org,
            "linked",
            version=2,
            reporter="carol",
            related=["other", "x"],
            actor="process:sa:alice-bot",
            written_by="alice",
        )
    )
    census = (
        "SELECT count() AS n FROM loom.knowledge_reports FINAL"
        f" WHERE org = {{org:String}} AND {REPORT_PERSON}"
    )
    params = {"org": org, "spellings": ["alice"]}
    assert (await get_client().query_one(census, params))["n"] == 1
    await steps_ledgers.delete_knowledge_reports_by_user(org, ["alice"])
    assert (await get_client().query_one(census, params))["n"] == 0
    kept = await reports_store.latest(org, NS, "linked")
    assert kept is not None
    assert (kept["actor"], kept["written_by"], kept["reporter"], kept["related"]) == (
        "",
        "",
        "carol",
        ["other", "x"],
    )


@_CLICKHOUSE_VERSIONS
async def test_a_namespace_erasure_deletes_the_namespace_s_reports() -> None:
    org = unique_org("reportsn")
    await reports_store.insert_version(_row(org, "r"))
    await reports_store.insert_version({**_row(org, "kept"), "namespace": "other"})
    await steps_ledgers.delete_knowledge_reports_by_namespace(org, NS)
    assert await reports_store.latest(org, NS, "r") is None
    assert await reports_store.latest(org, "other", "kept") is not None
    rows = await get_client().query_all(
        "SELECT count() AS n FROM loom.knowledge_reports WHERE org = {org:String}"
        " AND namespace = {ns:String}",
        {"org": org, "ns": NS},
    )
    assert rows[0]["n"] == 0


async def _served(key: dict[str, str]) -> str:
    """The version `memory.get` serves at `key` now, as the decimal text a resolve names."""
    read = await handle_memory_get(MemoryGetInput(**key))
    assert read.version_text is not None
    return read.version_text


async def _report_on(key: dict[str, str], revision: str) -> str:
    out = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=key["org"],
            namespace=key["namespace"],
            agent=key["agent"],
            kind="outdated",
            target_kind="memory",
            target_key=key["memory_key"],
            target_version=revision,
            problem="The plan is $25 a month now.",
        )
    )
    return out.report_id


@_CLICKHOUSE_VERSIONS
async def test_a_report_is_resolved_only_after_its_correction_is_promoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A corrected source row closes no report while the shared copy promoted from it
    still holds the reported text; the promotion of the correction does."""
    org = unique_org("reportsp")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "pricing/plan"}
    await handle_memory_set(MemorySetInput(**key, value="The plan is $20 a month."))
    await handle_memory_promote(MemoryPromoteInput(**key))
    report_id = await _report_on(key, await _served(key))
    await handle_memory_set(MemorySetInput(**key, value="The plan is $25 a month."))
    head = await _served(key)
    upd = {"org": org, "namespace": NS, "report_id": report_id, "action": "resolve"}

    with pytest.raises(ValidationError) as refused:
        await reports_app.handle_knowledge_reports_update(
            KnowledgeReportsUpdateInput(**upd, resolution_revision=head)
        )
    assert refused.value.extra["reason"] == "awaits_promotion"
    # A refused resolve writes no version.
    row = await reports_store.latest(org, NS, report_id)
    assert row is not None
    assert (row["state"], row["version"], row["resolution_revision"]) == ("open", 1, "")

    await handle_memory_promote(MemoryPromoteInput(**key))
    # The reads of the target one resolve sends: the head, and the shared copy at its key.
    reads: list[str] = []
    send = CHClient._select

    async def counted(self: Any, op_name: str, sql: str, *args: Any, **kwargs: Any) -> Any:
        reads.append(sql)
        return await send(self, op_name, sql, *args, **kwargs)

    monkeypatch.setattr(CHClient, "_select", counted)
    out = await reports_app.handle_knowledge_reports_update(
        KnowledgeReportsUpdateInput(**upd, resolution_revision=head)
    )
    monkeypatch.setattr(CHClient, "_select", send)
    assert (out.state, out.version) == ("resolved", 2)
    assert len([sql for sql in reads if "FROM loom.shared " in sql]) == 1
    assert len([sql for sql in reads if "FROM loom.memory " in sql]) == 1
    row = await reports_store.latest(org, NS, report_id)
    assert row is not None
    assert (row["state"], row["resolution_revision"]) == ("resolved", head)


def _record_versions(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Each report version whose insert returns from now on, including one whose resolve
    then answers 503. An insert that raises is not recorded, though ClickHouse may have
    stored it before the reply was lost; a test then fails with one resolve stored. Not a
    row count: merges fold a report's versions into one."""
    stored: list[dict[str, Any]] = []
    insert = reports_store.insert_version

    async def recorded(row: dict[str, Any]) -> None:
        await insert(row)
        stored.append(row)

    monkeypatch.setattr(reports_store, "insert_version", recorded)
    return stored


@_CLICKHOUSE_VERSIONS
async def test_concurrent_resolves_during_revisions_store_one_served_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolves race new revisions of the reported row. One resolve is stored, and it
    names a revision that was the head: two stored resolves would mean the checks or the
    write left the report's claim, and a revision no write acknowledged that the head was
    not read under it."""
    org = unique_org("reportsc")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "pricing/plan"}
    await handle_memory_set(MemorySetInput(**key, value="The plan is $20 a month."))
    report_id = await _report_on(key, await _served(key))
    upd = {"org": org, "namespace": NS, "report_id": report_id, "action": "resolve"}
    written: set[str] = set()
    lost: list[str] = []
    stored = _record_versions(monkeypatch)

    async def write() -> None:
        try:
            out = await handle_memory_set(
                MemorySetInput(**key, value=f"The plan is {uuid.uuid4().hex} a month.")
            )
        except LoomServerError as e:
            # Refused under contention, so no revision of this write was acknowledged.
            assert e.status_code == 503, e
            return
        written.add(str(out.version))

    async def resolve() -> int:
        head = await _served(key)
        try:
            await reports_app.handle_knowledge_reports_update(
                KnowledgeReportsUpdateInput(**upd, resolution_revision=head)
            )
        except ValidationError as e:
            # The head moved on, or was the reported one; no reason: the report is closed.
            lost.append(e.extra.get("reason", "closed"))
            return 0
        except LoomServerError as e:
            # Busy, ClickHouse failed, or the claim's time ran out; one whose time ran out
            # after its insert returned stored its version.
            assert e.status_code == 503, e
            lost.append("busy")
            return 0
        return 1

    won = 0
    for _ in range(20):
        tasks = [*(write() for _ in range(16)), *(resolve() for _ in range(16))]
        won += sum(n or 0 for n in await asyncio.gather(*tasks))
        if stored:
            break
    # A second success that wrote nothing leaves no entry in `stored`; only this catches it.
    # The stored resolve can answer 503, so `won` can be 0.
    assert won <= 1
    assert set(lost) <= {"not_newer", "not_served_revision", "closed", "busy"}
    row = await reports_store.latest(org, NS, report_id)
    assert row is not None
    assert (row["state"], row["version"]) == ("resolved", 2)
    assert row["resolution_revision"] in written
    assert [v["resolution_revision"] for v in stored] == [row["resolution_revision"]]


async def _missing_report(org: str, problem: str) -> dict[str, str]:
    """A missing-knowledge report, as the body of an update of it."""
    out = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org, namespace=NS, agent="cli", kind="missing", problem=problem
        )
    )
    return {"org": org, "namespace": NS, "report_id": out.report_id}


async def _reference(upd: dict[str, str]) -> tuple[str, str, str, str]:
    """The reference `knowledge.reports.get` serves for a report."""
    got = await reports_app.handle_knowledge_reports_get(KnowledgeReportsGetInput(**upd))
    assert got.report is not None and got.report.state == "resolved"
    report = got.report
    return (
        report.resolution_kind,
        report.resolution_key,
        report.resolution_agent,
        report.resolution_revision,
    )


@_CLICKHOUSE_VERSIONS
async def test_a_missing_report_is_resolved_by_the_fact_that_answers_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report with no target is resolved by naming the namespace-wide fact, and after
    its promotion the shared copy; each stores the revision the server read there."""
    org = unique_org("reportsf")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    key = {"org": org, "namespace": NS, "agent": "cli", "memory_key": "policy/refunds"}
    first = await _missing_report(org, "No refund policy.")
    second = await _missing_report(org, "No returns policy.")
    named = {"action": "resolve", "resolution_key": "policy/refunds"}

    # Nothing holds the key yet, and words are not a reference: both write no version.
    for sent, reason in (
        ({**named, "resolution_kind": "memory", "resolution_agent": "cli"}, "reference_gone"),
        ({**named, "resolution_kind": "shared"}, "reference_gone"),
        ({"action": "resolve", "resolution_revision": "See the FAQ."}, "reference_missing"),
    ):
        with pytest.raises(ValidationError) as refused:
            await reports_app.handle_knowledge_reports_update(
                KnowledgeReportsUpdateInput(**first, **sent)
            )
        assert refused.value.extra["reason"] == reason
    row = await reports_store.latest(org, NS, first["report_id"])
    assert row is not None and (row["state"], row["version"]) == ("open", 1)

    await handle_memory_set(MemorySetInput(**key, value="Refunds are paid within 14 days."))
    fact = await _served(key)
    # The statements of the resolve alone: work an earlier write left running was started
    # before the mark is set, so its statements are not counted.
    reads: list[str] = []
    resolving: ContextVar[bool] = ContextVar("resolving", default=False)
    send = CHClient._select

    async def counted(self: Any, op_name: str, sql: str, *args: Any, **kwargs: Any) -> Any:
        if resolving.get():
            reads.append(sql)
        return await send(self, op_name, sql, *args, **kwargs)

    async def resolve(body: dict[str, str], **reference: str) -> Any:
        reads.clear()
        mark = resolving.set(True)
        try:
            return await reports_app.handle_knowledge_reports_update(
                KnowledgeReportsUpdateInput(**body, **named, **reference)
            )
        finally:
            resolving.reset(mark)

    def read_from(table: str) -> int:
        return len([sql for sql in reads if f"FROM {table} " in sql])

    monkeypatch.setattr(CHClient, "_select", counted)
    out = await resolve(first, resolution_kind="memory", resolution_agent="cli")
    assert (out.state, out.version) == ("resolved", 2)
    # The reads one resolve by reference sends: the report's head, the memory row at its
    # key and the shared copy at that key, each once.
    tables = ("loom.knowledge_reports", "loom.memory", "loom.shared", "loom.documents")
    assert [read_from(t) for t in tables] == [1, 1, 1, 0], reads
    assert await _reference(first) == ("memory", "policy/refunds", "cli", fact)

    promoted = await handle_memory_promote(MemoryPromoteInput(**key))
    assert promoted.shared_memory_key == "policy/refunds"
    out = await resolve(second, resolution_kind="shared")
    assert out.state == "resolved"
    # The shared copy alone is read: no memory row stands in for it.
    assert [read_from(t) for t in tables] == [1, 0, 1, 0], reads
    monkeypatch.setattr(CHClient, "_select", send)
    copy = await get_client().query_one(
        "SELECT version FROM loom.shared FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {k:String}",
        {"org": org, "ns": NS, "k": "policy/refunds"},
    )
    assert copy is not None
    kind, at, agent, revision = await _reference(second)
    assert (kind, at, agent, revision) == ("shared", "policy/refunds", "", str(copy["version"]))
    # The copy has a version of its own: the reference never borrows the source row's.
    assert revision != fact
    # Reopening clears the whole reference in the stored row.
    await reports_app.handle_knowledge_reports_update(
        KnowledgeReportsUpdateInput(**first, action="reopen", reason="The policy changed.")
    )
    row = await reports_store.latest(org, NS, first["report_id"])
    assert row is not None
    assert [row[c] for c in reports_app._RESOLUTION] == ["", "", "", "", ""]


async def test_a_reference_names_no_private_row_and_no_other_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key that only a user's row, a session's row or another namespace holds is
    refused with the words and code of a key nothing holds, and writes no version."""
    org = unique_org("reportsx")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    base = {"org": org, "agent": "cli"}
    await handle_memory_set(
        MemorySetInput(**base, namespace=NS, user_id="bob", memory_key="private", value="Bob's.")
    )
    await handle_memory_set(
        MemorySetInput(**base, namespace=NS, session_id="s1", memory_key="session", value="S1's.")
    )
    await handle_memory_set(
        MemorySetInput(**base, namespace="other", memory_key="elsewhere", value="Theirs.")
    )
    upd = await _missing_report(org, "No refund policy.")
    said: set[tuple[str, str]] = set()
    for memory_key in ("private", "session", "elsewhere", "absent"):
        with pytest.raises(ValidationError) as refused:
            await reports_app.handle_knowledge_reports_update(
                KnowledgeReportsUpdateInput(
                    **upd,
                    action="resolve",
                    resolution_kind="memory",
                    resolution_key=memory_key,
                    resolution_agent="cli",
                )
            )
        said.add((refused.value.extra["reason"], str(refused.value)))
    assert len(said) == 1 and {reason for reason, _ in said} == {"reference_gone"}
    row = await reports_store.latest(org, NS, upd["report_id"])
    assert row is not None and (row["state"], row["version"]) == ("open", 1)


@_CLICKHOUSE_VERSIONS
async def test_concurrent_references_store_one_whole_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sixteen resolves of one report at once, each naming another fact. One is stored,
    whole: two stored resolves would mean the checks or the write left the report's
    claim, and columns of two callers that a resolution is not written in one row."""
    org = unique_org("reportsk")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    upd = await _missing_report(org, "No refund policy.")
    facts = [(f"fact/{i}", f"agent-{i % 4}") for i in range(16)]
    for memory_key, agent in facts:
        key = {"org": org, "namespace": NS, "agent": agent, "memory_key": memory_key}
        await handle_memory_set(MemorySetInput(**key, value=f"{uuid.uuid4().hex} is its code."))
    lost: list[str] = []
    stored = _record_versions(monkeypatch)

    async def resolve(memory_key: str, agent: str) -> int:
        try:
            await reports_app.handle_knowledge_reports_update(
                KnowledgeReportsUpdateInput(
                    **upd,
                    action="resolve",
                    resolution_kind="memory",
                    resolution_key=memory_key,
                    resolution_agent=agent,
                )
            )
        except ValidationError as e:
            assert "only by reopen" in str(e), e  # already resolved: no reason code
            lost.append(e.extra.get("reason", "closed"))
            return 0
        except LoomServerError as e:
            # Busy, ClickHouse failed, or the claim's time ran out; one whose time ran out
            # after its insert returned stored its version.
            assert e.status_code == 503, e
            lost.append("busy")
            return 0
        return 1

    won = sum(await asyncio.gather(*(resolve(k, a) for k, a in facts)))
    # A second success that wrote nothing leaves no entry in `stored`; only this catches it.
    # The stored resolve can answer 503, so `won` can be 0.
    assert won <= 1 and set(lost) <= {"closed", "busy"}
    row = await reports_store.latest(org, NS, upd["report_id"])
    assert row is not None
    assert (row["state"], row["version"], row["resolution_kind"]) == ("resolved", 2, "memory")
    assert [[v[c] for c in reports_app._RESOLUTION] for v in stored] == [
        [row[c] for c in reports_app._RESOLUTION]
    ]
    # Kind, key, agent and revision are one caller's: the revision is a version of the
    # row at the stored key and agent, and of no other fact. A later write to a similar
    # fact can give a row a new version, so the history is asked, not the head.
    held = await get_client().query_all(
        "SELECT DISTINCT memory_key, agent FROM loom.memory_versions"
        " WHERE org = {org:String} AND namespace = {ns:String} AND version = {v:UInt64}",
        {"org": org, "ns": NS, "v": int(row["resolution_revision"])},
    )
    assert [(r["memory_key"], r["agent"]) for r in held] == [
        (row["resolution_key"], row["resolution_agent"])
    ]
    assert (row["resolution_key"], row["resolution_agent"]) in facts


@_CLICKHOUSE_VERSIONS
async def test_a_user_erasure_keeps_a_reference_and_clears_the_words_beside_it() -> None:
    """A reference is an address the server checked, no one's words: the erasure of the
    maintainer who resolved the report clears their name and reason and keeps it."""
    org = unique_org("reportsa")
    missing = {
        "reporter": "carol",
        "kind": "missing",
        "target_kind": "",
        "target_key": "",
        "target_version": 0,
        "target_sha256": "",
        "target_copy": "",
    }
    carol = {"actor": "human:carol", "written_by": "carol"}
    await reports_store.insert_version(_row(org, "named", **carol, **missing))
    await reports_store.insert_version(
        _row(
            org,
            "named",
            version=2,
            state="resolved",
            reason="Published last week.",
            reason_by="alice",
            resolution_revision="12",
            resolution_kind="shared",
            resolution_key="policy/refunds",
            **missing,
        )
    )
    await steps_ledgers.delete_knowledge_reports_by_user(org, ["alice"])
    kept = await reports_store.latest(org, NS, "named")
    assert kept is not None
    assert [kept[c] for c in reports_app._RESOLUTION] == ["12", "shared", "policy/refunds", "", ""]
    assert (
        kept["state"],
        kept["reason"],
        kept["reason_by"],
        kept["actor"],
        kept["written_by"],
    ) == (
        "resolved",
        "",
        "",
        "",
        "",
    )
    # The reporter's own erasure deletes the report, reference included.
    await steps_ledgers.delete_knowledge_reports_by_user(org, ["carol"])
    assert await reports_store.latest(org, NS, "named") is None


async def _misses(org: str) -> int:
    row = await get_client().query_one(
        "SELECT count() AS n FROM loom.search_misses WHERE org = {org:String}", {"org": org}
    )
    assert row is not None
    return int(row["n"])


async def test_filing_a_report_writes_no_miss_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A report that names a search holds the search's verdict and no query, and adds no
    miss to the ones searches record. The count is read once the report's own row is
    stored and the work the filing left running has ended."""
    from server.memory.app import after_write
    from server.settings import settings

    org = unique_org("reportsg")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", False)
    miss = {"org": org, "namespace": NS, "asker": "u1", "normalized": "refund policy"}
    await get_client().insert("loom.search_misses", [miss])
    before = await _misses(org)
    assert before == 1

    out = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org,
            namespace=NS,
            agent="cli",
            kind="missing",
            problem="No refund policy.",
            search={"request_id": "req-1", "op": "memory.search", "abstain_code": "no_match"},
        )
    )
    await after_write.drain()
    row = await reports_store.latest(org, NS, out.report_id)
    assert row is not None
    stored = rules.parse_search(row["search"])
    assert stored is not None and stored["abstain_code"] == "no_match"
    assert "refund" not in row["search"]
    assert await _misses(org) == before


async def test_a_report_after_an_abstained_search_reads_back_its_verdict(agent: Any) -> None:
    """A search that finds nothing answers a request id and a verdict over HTTP; the
    report filed with them reads both back, as the caller's account of the search."""
    searched = await agent.call_with_meta("memory.search", query="zebra migration in Kenya")
    answer = searched.data
    assert answer["abstain"] is True and answer["abstain_code"] and searched.request_id
    verdict = {
        "request_id": searched.request_id,
        "op": "memory.search",
        "abstain_code": answer["abstain_code"],
        "term_leg": answer["term_leg"],
        "retrieval_risk": answer["retrieval_risk"],
        "degraded": answer.get("degraded", []),
    }
    filed = await agent.call(
        "knowledge.reports.submit",
        kind="missing",
        problem="No page on zebra migration.",
        search=verdict,
    )
    got = await agent.call("knowledge.reports.get", report_id=filed["report_id"])
    assert got["found"] and got["report"]["target_kind"] == ""
    assert got["report"]["search"] == {"client_reported": True, **verdict, "hits": []}
    # The queue serves the report and no search.
    listed = await agent.call("knowledge.reports.list")
    assert [r["report_id"] for r in listed["reports"]] == [filed["report_id"]]
    assert "search" not in listed["reports"][0]


async def test_a_served_hit_is_recorded_once_its_receipt_lands(agent: Any, ch_client: Any) -> None:
    """A hit the search served is marked once the read record holds it under the search's
    request id; a key the search never served is stored beside it, unmarked."""
    from tests.integration._eventually import eventually

    await agent.memory.set(
        "backup_window",
        "the nightly backup of the orders cluster runs at 02:00 UTC",
        memory_type="semantic",
    )

    async def served() -> Any:
        out = await agent.call_with_meta(
            "memory.search", query="when does the nightly backup of the orders cluster run"
        )
        return out if any(h["memory_key"] == "backup_window" for h in out.data["results"]) else None

    searched = await eventually(served, description="the search returns the fact")
    hit = next(h for h in searched.data["results"] if h["memory_key"] == "backup_window")

    async def receipt() -> list[Any]:
        return list(
            ch_client.query(
                "SELECT item_key FROM loom.read_receipts WHERE org = {org:String}"
                " AND namespace = {ns:String} AND kind = 'memory'"
                " AND item_key = 'backup_window' AND request_id = {rid:String}",
                parameters={"org": agent.org, "ns": agent.namespace, "rid": searched.request_id},
            ).result_rows
        )

    await eventually(receipt, description="the search's read record lands")
    filed = await agent.call(
        "knowledge.reports.submit",
        kind="missing",
        problem="No backup window for the billing cluster.",
        search={
            "request_id": searched.request_id,
            "op": "memory.search",
            "retrieval_risk": searched.data["retrieval_risk"],
            "hits": [
                {"kind": "memory", "key": "backup_window", "version": str(hit["version"])},
                {"kind": "memory", "key": "never_served"},
            ],
        },
    )
    got = await agent.call("knowledge.reports.get", report_id=filed["report_id"])
    assert got["report"]["search"]["hits"] == [
        {
            "kind": "memory",
            "key": "backup_window",
            "version": hit["version"],
            "version_text": str(hit["version"]),
            "recorded": True,
        },
        {
            "kind": "memory",
            "key": "never_served",
            "version": 0,
            "version_text": "0",
            "recorded": False,
        },
    ]


async def test_many_reports_with_hits_each_make_one_bounded_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thirty-two reports filed at once, each naming twenty hits of its own search. Each
    filing reads the read record with one statement over at most twenty pairs, and every
    report is stored with the one hit its own request was served marked: a second
    statement, a longer list, a lost report or another request's mark fails."""
    org = unique_org("reportsb")
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    tag = uuid.uuid4().hex[:8]
    reports = range(32)

    def request_id(i: int) -> str:
        return f"req-{tag}-{i}"

    def keys(i: int) -> list[str]:
        return [f"plan-{i}/fact-{j}" for j in range(20)]

    # What the record holds: each request was served its first key, and the next request
    # (not this one) its second.
    receipt = {"org": org, "namespace": NS, "kind": "memory", "operation": "memory.search"}
    await get_client().insert(
        "loom.read_receipts",
        [
            {**receipt, "item_key": keys(i)[j], "request_id": request_id(i + j)}
            for i in reports
            for j in (0, 1)
        ],
    )
    # The pairs of each match statement one call of the handler sent.
    sending: ContextVar[list[int] | None] = ContextVar("sending", default=None)
    calls: dict[int, list[list[int]]] = {i: [] for i in reports}
    send = CHClient._select

    async def counted(self: Any, op_name: str, sql: str, params: Any, *a: Any, **kw: Any) -> Any:
        sent = sending.get()
        if sent is not None and "FROM loom.read_receipts" in sql:
            assert params["rid"] in {request_id(i) for i in reports}
            sent.append(len(params["items"]))
        return await send(self, op_name, sql, params, *a, **kw)

    monkeypatch.setattr(CHClient, "_select", counted)

    async def file(i: int) -> str:
        """One report, sent again while the org's report writers are busy, as a client
        answered 503 does."""
        body = KnowledgeReportsSubmitInput(
            org=org,
            namespace=NS,
            agent="cli",
            kind="missing",
            problem=f"No policy for plan {i}.",
            search={
                "request_id": request_id(i),
                "op": "memory.search",
                "hits": [{"kind": "memory", "key": key} for key in keys(i)],
            },
        )
        for _ in range(20):
            sent: list[int] = []
            calls[i].append(sent)
            mark = sending.set(sent)
            try:
                return (await reports_app.handle_knowledge_reports_submit(body)).report_id
            except LoomServerError as e:
                assert e.status_code == 503, e
            finally:
                sending.reset(mark)
        raise AssertionError(f"report {i} was not filed")

    filed = await asyncio.gather(*(file(i) for i in reports))
    monkeypatch.setattr(CHClient, "_select", send)
    assert len(set(filed)) == 32
    for sent_by_call in calls.values():
        # One statement of twenty pairs for a call that reached the mark; none for a call
        # that found the report an earlier one stored.
        assert [20] in sent_by_call
        assert all(sent in ([20], []) for sent in sent_by_call), sent_by_call
    rows = await reports_store.latest_many(org, NS, filed)
    assert len(rows) == 32
    for row in rows:
        stored = rules.parse_search(row["search"])
        assert stored is not None
        i = int(stored["request_id"].rsplit("-", 1)[1])
        assert [h["key"] for h in stored["hits"]] == keys(i)
        assert [h["key"] for h in stored["hits"] if h["recorded"]] == [keys(i)[0]]


REPORTS, REVISIONS, PAGE = 5000, 600, 200


@_CLICKHOUSE_VERSIONS
async def test_a_fold_over_many_reports_is_one_bounded_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five thousand reports about six hundred revisions, folded with the largest limit.
    The fold is one statement on the reports table, answers `limit` rows, the revisions
    reported last, each with the counts of its own reports, and says it was cut: a
    second statement, a row over the limit, a count made of a cut list or a silent cut
    fails."""
    org = unique_org("reportsf")

    def report(i: int) -> dict[str, Any]:
        revision = i % REVISIONS
        return _row(
            org,
            f"r-{i:04d}",
            target_kind="memory",
            target_key=f"plan/{revision % 200:03d}",
            target_version=1 + revision // 200,
            target_copy="",
            reporter=f"person-{i % 7}",
            run_id="" if i % 2 else f"run-{i % 5}",
            created_at=T0 + timedelta(seconds=i),
            updated_at=T0 + timedelta(seconds=i),
        )

    await get_client().insert(reports_store.TABLE, [report(i) for i in range(REPORTS)])
    sent: list[str] = []
    send = CHClient._select

    async def counted(self: Any, op_name: str, sql: str, params: Any, *a: Any, **kw: Any) -> Any:
        if f"FROM {reports_store.TABLE}" in sql and params.get("org") == org:
            sent.append(sql)
        return await send(self, op_name, sql, params, *a, **kw)

    monkeypatch.setattr(CHClient, "_select", counted)
    out = await reports_app.handle_knowledge_reports_list(
        KnowledgeReportsListInput(org=org, namespace=NS, group_by=["target"], limit=PAGE)
    )
    monkeypatch.setattr(CHClient, "_select", send)

    assert len(sent) == 1, sent
    assert " GROUP BY " in sent[0] and " LIMIT {n:UInt32}" in sent[0]
    assert (out.reports, out.truncated, len(out.targets)) == ([], True, PAGE)
    # Report i is about revision i % 600 and filed i seconds in, so the revisions reported
    # last are those of the last 200 reports, newest first, each named by nine reports.
    last = range(REPORTS - 1, REPORTS - 1 - PAGE, -1)
    assert [(t.target_key, t.target_version) for t in out.targets] == [
        (f"plan/{(i % REVISIONS) % 200:03d}", 1 + (i % REVISIONS) // 200) for i in last
    ]
    assert [t.last_reported_at for t in out.targets] == [T0 + timedelta(seconds=i) for i in last]
    for i, row in zip(last, out.targets, strict=True):
        named = [n for n in range(REPORTS) if n % REVISIONS == i % REVISIONS]
        assert row.report_count == len(named) == 9
        assert row.reporter_count == len({n % 7 for n in named}) == 7
        assert row.run_count == len({n % 5 for n in named if n % 2 == 0})
        assert (row.target_agent, row.target_user_id, row.target_session_id) == (
            "claude-code",
            "bob",
            "s1",
        )
    # Every report is in exactly one row of the whole fold.
    whole = await reports_store.fold_by_target(
        org,
        NS,
        states=[],
        kinds=[],
        target_kind="",
        target_key="",
        assignee="",
        reporter="",
        limit=REVISIONS + 1,
    )
    assert len(whole.rows) == REVISIONS
    assert sum(int(r["report_count"]) for r in whole.rows) == REPORTS
