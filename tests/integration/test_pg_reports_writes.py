"""Knowledge reports written and read under the Postgres authority, against Postgres on a
database of the test's own (LOOM_PG_DSN) and the ClickHouse the run names (LOOM_CH_HOST):
concurrent filings of one report write one head and concurrent changes lose none; a write
beside an erasure page answers the reports' busy error and writes nothing; no report op, nor
another op's read of the reports, sends a ClickHouse statement naming their table; while a
user erasure is open a write reads the directory on its transaction's connection, and the
writer's own erasure refuses it; every read answers what the ClickHouse read answers on one
seed, a walk says when it stopped at its scan cap and reads its index under a generic plan;
the first boot's step copies each report's newest version, resuming after a stop and leaving
what Postgres cannot store; and a change that removes a copied report's note rewrites its
frozen ClickHouse versions (server/knowledge/store/pg_reports.py,
server/knowledge/app/reports_boot.py)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from server.core import ch as ch_module
from server.core import mode_steps, pg
from server.core.errors import ErasureRunningError
from server.erasure.domain.scopes import Unfinished
from server.identity.api.models_worklist import NamespaceWorklistInput
from server.identity.app.namespace_worklist import handle_namespace_worklist
from server.knowledge.api.models_reports import (
    KnowledgeReportsEvidenceInput,
    KnowledgeReportsGetInput,
    KnowledgeReportsListInput,
    KnowledgeReportsRequestRemovalInput,
    KnowledgeReportsSubmitInput,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.api.models_suites import KnowledgeSuitesListInput
from server.knowledge.app import record_writes, removal_requests, reports_boot
from server.knowledge.app import reports as app
from server.knowledge.app.suites import handle_knowledge_suites_list
from server.knowledge.domain import reports as rules
from server.knowledge.store import pg_reports, reports
from server.memory.api.models_curator import CuratorStatusInput
from server.memory.api.models_lifecycle import MemoryDefinitionsDisputesInput
from server.memory.app.curator_status import handle_curator_status
from server.memory.app.definition_disputes import handle_memory_definitions_disputes
from server.settings import settings
from server.tasks.api.models_revision import RunRevisionRunsInput
from server.tasks.app.revision_runs import handle_run_revision_runs
from tests.integration._in_process import stores
from tests.integration._pg_database import own_database
from tests.integration._pg_plans import plan_nodes, record_statements
from tests.integration._resources import unique_org
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

NS = "team"
STEP = "heads_copied:knowledge_reports"
NOW = datetime(2026, 3, 4, 5, 6, 7, 123_000)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg, "_expected", None)
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def ch(dsn: str) -> AsyncIterator[Any]:
    async with stores() as client:
        yield client


@pytest.fixture
def org(ch: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A filing's reads outside the reports: every replica stores them, a person is their
    own spelling and a token's claim decides its role (the grants ClickHouse holds name no
    one of the test's org)."""
    monkeypatch.setattr(app, "every_replica_stores_reports", AsyncMock(return_value=True))
    monkeypatch.setattr(app, "require_fleet", AsyncMock())

    async def same(org: str, subject: str) -> str:
        return subject

    async def no_grant(*_: Any) -> None:
        return None

    monkeypatch.setattr(record_writes, "folded_person", same)
    monkeypatch.setattr("server.auth.authz.grant_role_for", no_grant)
    return unique_org("pg-report-writes")


def _as(org: str, subject: str, role: str = "writer") -> Any:
    return acting_as(
        principal(role, org=org, subject=subject, service_account=False, namespaces=(NS,))
    )


async def _file(org: str, subject: str = "ana", problem: str = "Nothing on refunds.") -> Any:
    with _as(org, subject):
        return await app.handle_knowledge_reports_submit(
            KnowledgeReportsSubmitInput(
                org=org, namespace=NS, agent="a", kind="missing", problem=problem
            )
        )


async def _change(org: str, subject: str, report_id: str, **kw: Any) -> Any:
    with _as(org, subject, "admin"):
        return await app.handle_knowledge_reports_update(
            KnowledgeReportsUpdateInput(org=org, namespace=NS, report_id=report_id, **kw)
        )


async def _head(org: str, report_id: str) -> dict[str, Any] | None:
    return await pg_reports.latest(org, NS, report_id)


# ---- writes ----------------------------------------------------------------------------


async def test_concurrent_filings_of_one_report_write_one_head(org: str) -> None:
    out = await asyncio.gather(*(_file(org) for _ in range(8)))
    assert {(o.report_id, o.state, o.version) for o in out} == {(out[0].report_id, "open", 1)}
    rows = await pg.fetch("SELECT version FROM loom.knowledge_reports WHERE org = $1", org)
    assert [r["version"] for r in rows] == [1]
    head = await _head(org, out[0].report_id)
    assert head is not None
    expected = {
        **app.blank_version(org, NS, "ana"),
        "agent": "a",
        "kind": "missing",
        "problem": "Nothing on refunds.",
        "report_id": out[0].report_id,
        "actor": "human:ana",
        "written_by": "ana",
        "source_class": "asserted",
    }
    assert {c: head[c] for c in head if c not in ("created_at", "updated_at")} == {
        c: expected[c] for c in head if c not in ("created_at", "updated_at")
    }


async def test_concurrent_changes_of_one_report_lose_none(org: str) -> None:
    """Six maintainers link six reports at once: each write lands over the head it read,
    so the head holds every link, one version a write."""
    rid = (await _file(org)).report_id
    linked = [(await _file(org, problem=f"Nothing on item {i}.")).report_id for i in range(6)]
    out = await asyncio.gather(
        *(_change(org, f"admin-{i}", rid, related=[r]) for i, r in enumerate(linked))
    )
    head = await _head(org, rid)
    assert head is not None and sorted(head["related"]) == sorted(linked)
    assert head["version"] == 7 and sorted(o.version for o in out) == list(range(2, 8))


async def test_a_write_beside_an_erasure_page_answers_busy_and_writes_nothing(
    org: str, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lock wait reaches the caller as 503 POSTGRES_UNAVAILABLE: the
    reports' busy error carries its retry."""
    rid = (await _file(org)).report_id
    monkeypatch.setattr(settings, "pg_commit_lock_timeout_ms", 200)
    eraser = await asyncpg.connect(dsn)
    try:
        async with eraser.transaction():
            await eraser.execute(f"SELECT pg_advisory_xact_lock({pg.REPORTS_LOCK_KEY})", org)
            with pytest.raises(pg_reports.ReportsBusy) as busy:
                await _change(org, "maria", rid, action="take")
            with pytest.raises(pg_reports.ReportsBusy):
                await _file(org, problem="Another one.")
    finally:
        await eraser.close()
    assert busy.value.extra["retry_after_s"] == 1
    head = await _head(org, rid)
    assert head is not None and (head["version"], head["state"]) == (1, "open")
    assert await pg.fetchval("SELECT count(*) FROM loom.knowledge_reports WHERE org = $1", org) == 1


async def test_no_report_op_sends_a_clickhouse_statement_naming_the_table(
    org: str, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report ops, and the reads of other ops that list reports, under one query tag:
    no ClickHouse statement they send names loom.knowledge_reports, and none takes a
    report's claim or the org's write fence. The control is a statement the test sends
    under the tag. The reads outside the reports (a removal request's item, a cited
    reference) are stubbed: they read no report."""

    def no_claim(name: str) -> Any:
        raise AssertionError(f"a claim under the Postgres authority: {name}")

    async def no_fence(*args: Any, **kw: Any) -> None:
        raise AssertionError("a write fence under the Postgres authority")

    async def document(_: Any) -> dict[str, Any]:
        return {"target_kind": "document", "target_key": ADDRESS, "target_version": 1}

    monkeypatch.setattr(record_writes, "claim", no_claim)
    monkeypatch.setattr(record_writes, "fenced_insert", no_fence)
    monkeypatch.setattr(removal_requests, "_removal_target", document)
    monkeypatch.setattr(app, "_check_cited", AsyncMock())
    tag = f"report-ops-{uuid.uuid4().hex}"
    scope = {"org": org, "namespace": NS}
    with ch_module.query_tag(tag):
        await ch.query_one("SELECT 'report-ops control' AS control")
        rid = (await _file(org)).report_id
        with _as(org, "ana"):
            await app.handle_knowledge_reports_get(KnowledgeReportsGetInput(**scope, report_id=rid))
            await app.handle_knowledge_reports_evidence(
                KnowledgeReportsEvidenceInput(**scope, report_id=rid, evidence=["gap:g1"])
            )
            asked = await removal_requests.handle_knowledge_reports_request_removal(
                KnowledgeReportsRequestRemovalInput(
                    **scope, target={"source_uri": ADDRESS}, remove_what="item"
                )
            )
        await _change(org, "olga", rid, action="take")
        with _as(org, "olga", "admin"):
            await app.handle_knowledge_reports_list(KnowledgeReportsListInput(**scope))
            await app.handle_knowledge_reports_list(
                KnowledgeReportsListInput(**scope, group_by=["target"])
            )
            started_s = int(time.time())
            request = await removal_requests.report_for_erasure(org, [NS], asked.report_id)
            await removal_requests.take_for_erasure(request, ERASURE)
            await removal_requests.release_for_erasure(request, ERASURE, started_s)
            await handle_namespace_worklist(NamespaceWorklistInput(**scope))
            await handle_curator_status(CuratorStatusInput(**scope))
            await handle_memory_definitions_disputes(MemoryDefinitionsDisputesInput(**scope))
            await handle_run_revision_runs(RunRevisionRunsInput(**scope, report_id=rid))
            await handle_knowledge_suites_list(KnowledgeSuitesListInput(**scope))
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    logged = await ch.query_all(
        "SELECT query, has(tables, 'loom.knowledge_reports') AS reports FROM system.query_log"
        " WHERE type != 'QueryStart' AND startsWith(log_comment, {tag:String})",
        params={"tag": tag},
    )
    assert any("report-ops control" in r["query"] for r in logged)
    assert [r["query"] for r in logged if r["reports"]] == []
    head = await _head(org, asked.report_id)
    assert head is not None and head["state"] == "open" and head["version"] == 3


async def _open_user_erasure(org: str, user: str) -> None:
    await pg.execute(
        "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at, "
        "requester) VALUES ($1, $2, 'user_id', $3, now(), 'ops')",
        org,
        uuid.uuid4(),
        user,
    )


class _Watched:
    """Each transaction a write opens and each directory read, in order: `begin`, then
    `commit` or `rollback`, and `directory` with whether it came on the open transaction's
    connection."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, down: bool = False) -> None:
        self.events: list[Any] = []
        self.conn: Any = None
        transaction = pg.transaction

        @contextlib.asynccontextmanager
        async def watched() -> AsyncIterator[Any]:
            self.events.append("begin")
            try:
                async with transaction() as conn:
                    self.conn = conn
                    yield conn
            except BaseException:
                self.events.append("rollback")
                raise
            finally:
                self.conn = None
            self.events.append("commit")

        async def spellings(org: str, asker: str, *, conn: Any = None) -> list[str]:
            self.events.append(("directory", conn is not None and conn is self.conn))
            if down:
                raise ConnectionError("the directory did not answer")
            return [asker]

        monkeypatch.setattr(pg, "transaction", watched)
        monkeypatch.setattr("server.auth.aliases.spellings", spellings)


async def test_an_open_user_erasure_reads_the_directory_on_the_write_s_transaction(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _open_user_erasure(org, "olga")
    watched = _Watched(monkeypatch)
    out = await _file(org)
    assert watched.events == ["begin", ("directory", True), "commit"]
    assert await _head(org, out.report_id) is not None


async def test_the_writer_s_own_erasure_or_an_unreadable_directory_refuses_the_write(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _open_user_erasure(org, "ana")
    _Watched(monkeypatch)
    with pytest.raises(ErasureRunningError):
        await _file(org)
    _Watched(monkeypatch, down=True)
    with pytest.raises(ErasureRunningError):
        await _file(org, "bo")
    assert await pg.fetchval("SELECT count(*) FROM loom.knowledge_reports WHERE org = $1", org) == 0


# ---- reads -----------------------------------------------------------------------------

ERASURE, OTHER_ERASURE = str(uuid.uuid4()), str(uuid.uuid4())
ADDRESS = "zoom://acme/weekly"


def _row(org: str, n: int, **cols: Any) -> dict[str, Any]:
    """Report `n`: kinds, states, targets, copies, people and times varied by `n`."""
    kind = ("missing", "incorrect", "outdated", "remove")[n % 4]
    state = ("open", "taken", "needs_evidence", "resolved", "dismissed")[n % 5]
    target_kind = "" if kind == "missing" else ("memory", "document")[n % 2]
    row = {
        **app.blank_version(org, NS, f"rep-{n % 3}"),
        "report_id": f"r{n:03d}",
        "version": 1 + n % 3,
        "kind": kind,
        "state": state,
        "target_kind": target_kind,
        "target_key": "" if not target_kind else f"k{n % 4}",
        "target_version": 0 if not target_kind else 1 + n % 2,
        "target_sha256": "" if not target_kind else ("a" * 64 if n % 3 else "b" * 64),
        "target_copy": "c1" if target_kind == "document" and n % 3 == 0 else "",
        "problem": f"words of {n}",
        "run_id": f"run-{n % 2}" if n % 5 else "",
        "assignee": f"adm-{n % 2}" if state == "taken" else "",
        "remove_what": "item" if kind == "remove" else "",
        "actor": "human:x",
        "written_by": "x",
        "source_class": "asserted",
        "created_at": NOW + timedelta(seconds=n),
        "updated_at": NOW + timedelta(seconds=(n * 7) % 41),
    }
    return {**row, **cols}


def _seed(org: str) -> list[dict[str, Any]]:
    rows = [_row(org, n) for n in range(40)]
    speaker = rules.resolution_action_text("speaker_erasure", ERASURE, "")
    completed = rules.resolution_action_text(
        "speaker_erasure", OTHER_ERASURE, "", saga_completed=True
    )
    rule = rules.resolution_action_text("rule_added", "", "", ADDRESS)
    for n, action in ((3, speaker), (23, completed), (7, rule)):
        rows[n] |= {"kind": "remove", "state": "taken", "resolution_action": action}
    rows.append(_row(org, 40, namespace="other"))
    return rows


async def _seeded(org: str, ch: Any) -> list[dict[str, Any]]:
    rows = _seed(org)
    async with pg.transaction() as conn:
        for row in rows:
            assert await pg_reports.insert_new(conn, row) is not None
    for row in rows:
        await reports.insert_version(row, ch=ch)
    return rows


class _Both:
    """A read answered by each authority, on the same seed."""

    def __init__(self, ch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch, self.monkeypatch = ch, monkeypatch

    async def __call__(self, read: Any, *args: Any, **kw: Any) -> tuple[Any, Any]:
        from_pg = await read(*args, **kw)
        with self.monkeypatch.context() as patch:
            patch.setattr(pg, "enabled", lambda: False)
            from_ch = await read(*args, ch=self.ch, **kw)
        return _plain(from_pg), _plain(from_ch)


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, bool):
        return int(value)
    return value


_FILTERS: list[dict[str, Any]] = [
    {},
    {"states": list(rules.OPEN_STATES)},
    {"states": ["taken"], "oldest_first": True},
    {"states": ["resolved", "open"], "kinds": ["incorrect"]},
    {"reporter": "rep-1"},
    {"reporter": "rep-2", "states": ["open"]},
    {"assignee": "adm-1"},
    {"target_key": "k1"},
    {"target_kind": "memory", "target_key": "k2", "target_version": 1},
    {"target_key": "k3", "copies": [""]},
    {"kinds": ["remove"], "copies": ["c1"]},
]


async def test_every_read_answers_what_the_clickhouse_read_answers(
    org: str, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seeded(org, ch)
    both = _Both(ch, monkeypatch)
    base = {"states": [], "kinds": [], "target_kind": "", "target_key": ""}
    for f in _FILTERS:
        for limit in (3, 50):
            kw = {**base, "assignee": "", "reporter": "", "limit": limit, **f}
            from_pg, from_ch = await both(reports.list_reports, org, NS, **kw)
            assert from_pg == from_ch and len(from_ch.rows) > 0, f
            if "oldest_first" in kw:
                continue
            from_pg, from_ch = await both(reports.fold_by_target, org, NS, **kw)
            assert from_pg == from_ch, f
    ids = ["r001", "r002", "missing"]
    pairs = [(NS, "r001"), ("other", "r040"), (NS, "nothing")]
    for read, args, kw in [
        (reports.latest, (org, NS, "r005"), {}),
        (reports.latest_many, (org, NS, ids), {}),
        (reports.latest_in, (org, ["x", "other"], "r040"), {}),
        (reports.reporters, (org, pairs), {}),
        (reports.item_report_refs, (org, NS, "memory", "k1"), {"limit": 5}),
        (reports.open_counts, (org, NS), {}),
        (reports.open_missing, (org, NS, date(2026, 3, 4), 50), {}),
        (reports.open_on_targets, (org, NS, 50), {}),
        (reports.open_on_targets, (org, NS, 2), {}),
        (
            reports.open_on_memory_claims,
            (org, NS, [("k1", "a" * 64), ("k3", "b" * 64)]),
            {"reporter": None, "per_claim": 2},
        ),
        (reports.taken_by_erasure, (org, ERASURE), {}),
        (reports.completed_taking, (org, [ERASURE, OTHER_ERASURE]), {}),
        (reports.taken_by_document, (org, NS, [ADDRESS]), {}),
    ]:
        from_pg, from_ch = await both(read, *args, **kw)
        assert from_pg == from_ch, read.__name__
    from_pg, from_ch = await both(reports.copies_at, org, NS, "k0")
    assert sorted(from_pg) == sorted(from_ch)


async def test_a_walk_says_when_it_stopped_at_its_scan_cap(
    org: str, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seeded(org, ch)
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 5)
    kw = {"states": [], "target_kind": "", "target_key": "", "assignee": "", "reporter": ""}
    # A filter the walk does not hold drops walked rows: past the cap, more may match.
    page = await reports.list_reports(org, NS, kinds=["outdated"], limit=10, **kw)
    assert page.capped and len(page.rows) < 5
    # A walk whose index holds the filter reads only matching rows: stopped at the cap, it
    # says so; ended before it, it needs no probe.
    mine = {**kw, "reporter": "rep-0"}
    page = await reports.list_reports(org, NS, kinds=[], limit=10, **mine)
    assert page.capped and len(page.rows) == 5
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 50)
    page = await reports.list_reports(org, NS, kinds=[], limit=20, **mine)
    assert not page.capped and len(page.rows) == 14
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 5)
    folded = await reports.fold_by_target(org, NS, kinds=[], limit=10, **kw)
    assert folded.capped
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 1000)
    assert not (await reports.list_reports(org, NS, kinds=["outdated"], limit=10, **kw)).capped


async def test_a_page_at_an_address_past_the_cap_serves_the_newest_changes(
    org: str, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve reports at one address, the kinds in turn and the first filed changed last:
    under a cap of 5 a page of 3 serves what the uncapped ClickHouse list serves, for each
    kind and for the address without its kind, whose page merges the two kinds' reads."""
    rows = [
        _row(
            org,
            n,
            kind="incorrect",
            state="open",
            target_kind=("memory", "document")[n % 2],
            target_key="kx",
            remove_what="",
            updated_at=NOW + timedelta(seconds=n),
        )
        for n in range(12)
    ]
    rows[0]["updated_at"] = NOW + timedelta(minutes=5)
    async with pg.transaction() as conn:
        for row in rows:
            assert await pg_reports.insert_new(conn, row) is not None
    for row in rows:
        await reports.insert_version(row, ch=ch)
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 5)
    both = _Both(ch, monkeypatch)
    kw = {"states": [], "kinds": [], "assignee": "", "reporter": "", "limit": 3}
    for kind, newest in (
        ("memory", ["r000", "r010", "r008"]),
        ("document", ["r011", "r009", "r007"]),
        ("", ["r000", "r011", "r010"]),
    ):
        from_pg, from_ch = await both(
            reports.list_reports, org, NS, target_kind=kind, target_key="kx", **kw
        )
        assert [r["report_id"] for r in from_pg.rows] == newest, kind
        assert from_pg == from_ch, kind


async def test_the_reported_targets_count_the_newest_open_reports_up_to_the_cap(
    org: str, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seed holds 12 open `incorrect` or `outdated` targeted reports: under a cap of 5
    the counts read the 5 newest filed and say more are open; under a cap of 12 they read
    all 12 and answer what the uncapped read answers."""
    await _seeded(org, ch)
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 5)
    page = await reports.open_on_targets(org, NS, 50)
    assert page.capped and sum(r["reports"] for r in page.rows) == 5
    assert {r["newest"] for r in page.rows} <= {"r037", "r030", "r026", "r025", "r022"}
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 12)
    page = await reports.open_on_targets(org, NS, 50)
    assert not page.capped and sum(r["reports"] for r in page.rows) == 12
    monkeypatch.setattr(settings, "knowledge_reports_scan_cap", 1000)
    assert page == await reports.open_on_targets(org, NS, 50)


# Reports of one namespace ($1 the org): kinds, states, targets and people varied by i.
_SEED_MANY = """
INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, state,
    target_kind, target_key, problem, reporter, assignee, created_at, updated_at)
SELECT $1, $2, 'r' || lpad(i::text, 6, '0'), 1,
    (ARRAY['missing', 'incorrect', 'outdated', 'remove'])[1 + i % 4],
    CASE WHEN i % 50 = 0 THEN 'open' WHEN i % 50 = 1 THEN 'taken' ELSE 'resolved' END,
    CASE WHEN i % 4 = 0 THEN '' ELSE 'memory' END,
    CASE WHEN i % 4 = 0 THEN '' ELSE 'k' || (i % 500) END,
    '"w"', 'p' || (i % 1000), CASE WHEN i % 50 = 1 THEN 'a' || (i % 7) ELSE '' END,
    $3::timestamptz + make_interval(secs => i), $3::timestamptz + make_interval(secs => i)
FROM generate_series(1, $4) AS i
"""

# The seed holds 200 reports at the address k7, above the cap the walks run under.
_WALK_CAP = 150
_WALKS: list[tuple[str, dict[str, Any], str]] = [
    ("list", {"reporter": "p7"}, "knowledge_reports_by_reporter"),
    ("list", {"assignee": "a3"}, "knowledge_reports_by_assignee"),
    (
        "list",
        {"target_kind": "memory", "target_key": "k7"},
        "knowledge_reports_by_target_changed",
    ),
    ("list", {"target_key": "k7"}, "knowledge_reports_by_target_changed"),
    ("list", {"states": list(rules.OPEN_STATES)}, "knowledge_reports_open_queue"),
    ("list", {"states": ["open"], "oldest_first": True}, "knowledge_reports_open"),
    ("list", {"kinds": ["missing"]}, "knowledge_reports_queue"),
    ("fold", {"reporter": "p7"}, "knowledge_reports_reporter_targeted"),
    ("fold", {"target_key": "k7"}, "knowledge_reports_by_target"),
    ("fold", {"states": ["open"]}, "knowledge_reports_open_targeted"),
    ("fold", {}, "knowledge_reports_targeted"),
]


@pytest.mark.parametrize(("read", "filters", "index"), _WALKS)
async def test_each_walk_reads_its_index_under_a_generic_plan(
    dsn: str, monkeypatch: pytest.MonkeyPatch, read: str, filters: dict[str, Any], index: str
) -> None:
    """A cached statement may move to its generic plan: under it each walk still reads
    its own index, at most the scan cap's entries of it, a kind at a time for an address
    named without its kind."""
    org = unique_org("pg-report-walks")
    admin = await asyncpg.connect(dsn)
    try:
        at = NOW.replace(tzinfo=UTC)
        await admin.execute(_SEED_MANY, org, NS, at, 100_000)
        await admin.execute(_SEED_MANY, org, "elsewhere", at, 20_000)
        await admin.execute("ANALYZE loom.knowledge_reports")
        sent = record_statements(admin, monkeypatch)
        monkeypatch.setattr(settings, "knowledge_reports_scan_cap", _WALK_CAP)
        kw = {
            "states": [],
            "kinds": [],
            "target_kind": "",
            "target_key": "",
            "assignee": "",
            "reporter": "",
            "limit": 50,
            **filters,
        }
        fn = reports.list_reports if read == "list" else reports.fold_by_target
        await fn(org, NS, **kw)
        async with pg.dedicated() as conn:  # a session of its own: the plan sets session state
            nodes = await plan_nodes(conn, sent[0], "force_generic_plan")
    finally:
        await admin.close()
    scans = [n for n in nodes if "Index Name" in n]
    assert {n["Index Name"] for n in scans} == {index}, [n["Node Type"] for n in nodes]
    assert all(n["Actual Rows"] <= _WALK_CAP for n in scans)


_OPEN_READS: list[tuple[str, tuple[Any, ...], set[str]]] = [
    (pg_reports._OPEN_COUNTS, (), {"knowledge_reports_open"}),
    (
        pg_reports._OPEN_MISSING,
        ("2026-03-04", 50),
        {"knowledge_reports_open", "knowledge_reports_pkey"},
    ),
    (pg_reports._OPEN_ON_TARGETS, (50, 20_000), {"knowledge_reports_open_targeted"}),
    (pg_reports._TAKEN_IN_NAMESPACE, ("", 500), {"knowledge_reports_taken_removals"}),
]


@pytest.mark.parametrize(("sql", "args", "indexes"), _OPEN_READS)
async def test_each_open_read_reads_the_open_rows_alone_under_a_generic_plan(
    dsn: str, sql: str, args: tuple[Any, ...], indexes: set[str]
) -> None:
    """The open reads are O(open reports): under the generic plan each reads a partial
    index of the open or taken rows, never the namespace's closed reports."""
    org = unique_org("pg-report-open")
    admin = await asyncpg.connect(dsn)
    try:
        await admin.execute(_SEED_MANY, org, NS, NOW.replace(tzinfo=UTC), 100_000)
        await admin.execute("ANALYZE loom.knowledge_reports")
    finally:
        await admin.close()
    async with pg.dedicated() as conn:
        nodes = await plan_nodes(conn, (sql, (org, NS, *args)), "force_generic_plan")
    assert {n["Index Name"] for n in nodes if "Index Name" in n} == indexes
    assert not [n for n in nodes if n["Node Type"] == "Seq Scan"]
    # 4,000 of the 100,000 reports are open or taken.
    assert all(n["Actual Rows"] <= 4_000 for n in nodes if "Index Name" in n)


# ---- the first boot's copy ---------------------------------------------------------------


async def test_the_first_boot_copies_each_report_s_newest_version_and_resumes(
    org: str, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reports with several versions, one whose key Postgres cannot store and one whose
    newest version holds a count past bigint, in pages of two keys, the walk stopped after
    its first page and resumed: each storable report's newest version is its head, read
    back as ClickHouse answers it, and every ClickHouse row stays."""
    rows = [
        _row(org, 1, version=1, state="open"),
        _row(org, 1, version=2, state="taken", assignee="adm-0"),
        _row(org, 2),
        _row(org, 3, target_key="k\x00"),
        _row(org, 4, version=1),
        _row(org, 4, version=2, target_version=2**63),
        _row(org, 5, version=1),
        _row(org, 5, version=3, problem="nul \x00 words"),
        _row(org, 6),
    ]
    for row in rows:
        await reports.insert_version(row, ch=ch)
    monkeypatch.setattr(mode_steps, "COPY_PAGE_VERSIONS", 2)
    afters: list[Any] = []
    keys = mode_steps.head_keys

    async def stopped_after_one_page(ch: Any, frozen: Any, after: Any) -> list[Any]:
        afters.append(after)
        if len(afters) == 2:
            raise ConnectionError("stopped")
        return await keys(ch, frozen, after)

    monkeypatch.setattr(mode_steps, "head_keys", stopped_after_one_page)
    with pytest.raises(ConnectionError):
        await mode_steps.run_once(STEP, reports_boot.mode_step(ch, Unfinished()))
    assert await mode_steps.open_steps([STEP]) == [STEP]
    await mode_steps.run_once(STEP, reports_boot.mode_step(ch, Unfinished(orgs=frozenset({org}))))
    assert await mode_steps.open_steps([STEP]) == []
    assert afters[2] == afters[1]  # the resumed walk starts past the recorded cursor

    copied = await pg.fetch(
        "SELECT report_id, copied_at IS NOT NULL AS copied FROM loom.knowledge_reports"
        " WHERE org = $1 ORDER BY report_id",
        org,
    )
    assert [(r["report_id"], r["copied"]) for r in copied] == [
        (f"r{n:03d}", True) for n in (1, 2, 5, 6)
    ]
    for n in (1, 2, 5, 6):
        head = await pg_reports.latest(org, NS, f"r{n:03d}")
        with monkeypatch.context() as patch:
            patch.setattr(pg, "enabled", lambda: False)
            frozen = await reports.latest(org, NS, f"r{n:03d}", ch=ch)
        assert _plain(head) == _plain(frozen)
    # Merges may fold older versions; every report stays, at its newest version.
    left = await ch.query_all(
        "SELECT report_id, version FROM loom.knowledge_reports FINAL WHERE org = {o:String}"
        " ORDER BY report_id",
        params={"o": org},
    )
    assert [(r["report_id"], r["version"]) for r in left] == [
        ("r001", 2),
        ("r002", 3),
        ("r003", 1),
        ("r004", 2),
        ("r005", 3),
        ("r006", 1),
    ]


async def test_a_change_that_removes_a_copied_note_rewrites_its_frozen_versions(
    org: str, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker erasure's finish replaces the note of a copied request in its head and,
    first, in every frozen ClickHouse version; a report Postgres wrote itself sends no
    mutation."""
    copied = _row(org, 1, kind="remove", state="taken", problem="I said my salary.")
    await reports.insert_version({**copied, "version": 1, "state": "open"}, ch=ch)
    await reports.insert_version(copied, ch=ch)
    await mode_steps.run_once(STEP, reports_boot.mode_step(ch, Unfinished()))
    own = _row(org, 2, kind="remove", state="taken", problem="My address.")
    async with pg.transaction() as conn:
        await pg_reports.insert_new(conn, own)
    sent: list[str] = []
    rewrite = reports.rewrite_frozen_note

    async def recorded(*args: Any, **kw: Any) -> None:
        sent.append(args[2])
        await rewrite(*args, **kw)

    monkeypatch.setattr(reports, "rewrite_frozen_note", recorded)
    with _as(org, "olga", "admin"):
        for head in (copied, own):
            read = await pg_reports.latest(org, NS, head["report_id"])
            assert read is not None
            done = {
                **read,
                "state": "resolved",
                "problem": rules.NOTE_REMOVED,
                "version": read["version"] + 1,
            }
            await app.write_version(done, "olga", 0, app.people_named(read), read=read)
    assert sent == [copied["report_id"]]
    frozen = await ch.query_all(
        "SELECT problem FROM loom.knowledge_reports WHERE org = {o:String}"
        " AND report_id = {r:String}",
        params={"o": org, "r": copied["report_id"]},
    )
    # A merge may have folded the two versions into one: whichever remain hold the note.
    assert frozen and {r["problem"] for r in frozen} == {rules.NOTE_REMOVED}
    for head in (copied, own):
        stored = await pg_reports.latest(org, NS, head["report_id"])
        assert stored is not None and stored["problem"] == rules.NOTE_REMOVED


async def test_the_seed_names_every_open_state() -> None:
    assert {r["state"] for r in _seed("o")} == set(rules.OPEN_STATES) | rules.FINAL_STATES
    assert json.loads(_seed("o")[23]["resolution_action"])["saga"] == rules.SAGA_COMPLETED
