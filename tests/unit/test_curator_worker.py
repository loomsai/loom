"""The curator's scheduled pass: which namespaces a tick takes and in what order, what
stops a pass before it reads, and what the pass row holds.

The tick runs over a run ledger kept in a list, with the registry, the lease, the
classification, the erasure ledger, the namespace's four reports, the table of the
finding counts and the clock answered by the test. The rule that lives in SQL, the
version floor of `pass_rows`, is run on clickhouse-local against the real
`loom.agent_runs`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import authz
from server.auth.directory import ClassificationUnavailable
from server.core import org_registry
from server.core.errors import NotFoundError
from server.core.leases import LeaseBusy
from server.identity.api.models_namespace_catalog import (
    NamespaceAuditInput,
    NamespaceValidateInput,
)
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import check_rules
from server.knowledge.domain.assigned_source import assigned_uri
from server.memory.api.models_curator import CuratorReportedDocument, CuratorReports
from server.memory.app import curator_gates as gates
from server.memory.app import curator_opinions, curator_status, finding_counts
from server.memory.domain import curator as codes
from server.memory.domain.curator_prompts import REASON_TITLES, VERDICT_TITLES
from server.memory.domain.worklist import Caller, Waiting
from server.memory.store import curator as store
from server.memory.store import finding_counts as counts_store
from server.memory.workers import curator as worker
from server.settings import Settings, settings
from server.tasks.api.models_run import (
    RunBeginInput,
    RunCompleteInput,
    RunGetInput,
    RunGradeInput,
    RunRelianceInput,
    RunRetractCreditInput,
)
from server.tasks.app import run
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_VERSION_BASE,
    is_curator_run_id,
    is_pass_run_id,
    is_request_run_id,
    pass_run_id,
    request_filed_s,
    request_run_id,
)
from server.tasks.store import runs as runs_store
from server.workers import pass_context, registry
from server.workers.registry import enabled_worker_names
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock
from tests.unit.test_finding_counts import (
    audit_answer,
    knowledge_answer,
    validate_answer,
    waiting_answer,
)
from tests.unit.withheld_copies import SOURCE_ID

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The run ledger's own statements, which the `world` fixture replaces with a list.
_INSERT_RUNS, _PASS_ROWS = runs_store.insert_runs, runs_store.pass_rows
_REQUEST_ROWS = runs_store.request_rows

ORG = "o"
NOW = 1_800_000_000
DAY = 86_400
COUNTS = {"proposals": 3, "flagged": 2, "stale": 1, "pin": 4, "primer": 0, "unpin": 5}
# What the four reports of the `world` fixture count: the row a pass stores of them.
FOUND = finding_counts.fold(audit_answer(), validate_answer(), waiting_answer(), knowledge_answer())
REPORTS = ("audit", "validate", "worklist", "knowledge")
ADMIN = Caller("admin", "")
# A copy of an assigned source past the withhold bound in every namespace the fixture asks.
WITHHELD_COPY = assigned_uri(SOURCE_ID, "doc-1")


class _Ledger:
    """`loom.agent_runs` as the pass statements see it: every version written, read as
    `pass_rows` reads it (the newest version of a row, the id range, the version floor)."""

    def __init__(self) -> None:
        self.versions: list[dict[str, Any]] = []
        # What each read of requests asked for: (namespaces, lower bound, rows of each).
        self.request_reads: list[tuple[list[str], int, int]] = []

    async def insert_runs(self, ch: Any, rows: list[Any]) -> None:
        self.versions += [dict(r) for r in rows]

    def final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for v in self.versions:
            key = (v["org"], v["namespace"], v["run_id"])
            if key not in newest or v["version"] >= newest[key]["version"]:
                newest[key] = v
        return list(newest.values())

    async def pass_rows(
        self, ch: Any, org: str, namespaces: list[str], lower: int, limit: int
    ) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self.final()
            if r["org"] == org
            and r["namespace"] in namespaces
            and pass_run_id(max(lower, 0)) <= r["run_id"] < "cur."
            and r["version"] >= PASS_VERSION_BASE
        ]
        return sorted(rows, key=lambda r: r["run_id"], reverse=True)[:limit]

    async def request_rows(
        self, ch: Any, org: str, namespaces: list[str], lower: int, each: int
    ) -> list[dict[str, Any]]:
        """As `request_rows` reads: the id range from `lower`, the version floor, the
        newest `each` of each namespace."""
        rows = [
            r
            for r in self.final()
            if r["org"] == org
            and r["namespace"] in namespaces
            and request_run_id(max(lower, 0)) <= r["run_id"] < "curq."
            and r["version"] >= PASS_VERSION_BASE
        ]
        self.request_reads.append((list(namespaces), lower, each))
        kept: dict[str, int] = {}
        out = []
        for r in sorted(rows, key=lambda r: r["run_id"], reverse=True):
            kept[r["namespace"]] = kept.get(r["namespace"], 0) + 1
            if kept[r["namespace"]] <= each:
                out.append(r)
        return out

    def requests(self, namespace: str) -> list[dict[str, Any]]:
        """The namespace's request rows, oldest first, each with its metadata parsed."""
        rows = [
            r
            for r in self.final()
            if r["namespace"] == namespace and is_request_run_id(r["run_id"])
        ]
        return [
            {**r, "metadata": json.loads(r["metadata"])}
            for r in sorted(rows, key=lambda r: r["run_id"])
        ]

    def plant(self, namespace: str, age_s: int, status: str = "completed") -> str:
        """A pass row that started `age_s` seconds ago, at the version floor."""
        run_id = pass_run_id(NOW - age_s)
        self.versions.append(
            {
                "org": ORG,
                "namespace": namespace,
                "run_id": run_id,
                "status": status,
                "started_at": run.UNIX_EPOCH,
                "metadata": "{}",
                "version": PASS_VERSION_BASE,
            }
        )
        return run_id

    def passes(self, namespace: str) -> list[dict[str, Any]]:
        """The namespace's pass rows, oldest first, each with its metadata parsed."""
        rows = [
            r for r in self.final() if r["namespace"] == namespace and is_pass_run_id(r["run_id"])
        ]
        return [
            {**r, "metadata": json.loads(r["metadata"])}
            for r in sorted(rows, key=lambda r: r["run_id"])
        ]


class _World:
    """What a tick reads besides the ledger, set by the test."""

    def __init__(self) -> None:
        # The worker's clock: wall and monotonic time move together, by hand.
        self.clock = ManualClock(float(NOW))
        self.ledger = _Ledger()
        self.fleet = True
        # The refused orgs each selection read was given, in order.
        self.selections: list[list[str]] = []
        # namespace -> the mode its registry row holds
        self.modes: dict[str, str] = {}
        self.unreadable: set[str] = set()
        self.restricted: set[str] = set()
        self.busy: set[str] = set()
        self.erasing: set[str] = set()
        self.failing: set[str] = set()
        # section -> the code it answers in place of a count
        self.unavailable: dict[str, str] = {}
        # Seconds one step of a pass takes on the clock.
        self.step_s = 0.0
        # Called before each step of a pass with its namespace.
        self.before_step: Any = lambda namespace: None
        # In order: ("lease" | "audit" | "step", namespace).
        self.events: list[tuple[str, str]] = []
        # Whether every replica has the migration of the finding counts' table.
        self.counts_fleet = True
        # The migrations the fleet was asked about, in order.
        self.fleet_reads: list[int] = []
        # report -> "raise" for one that fails, "hang" for one that never answers.
        self.reports: dict[str, str] = {}
        # Seconds a report takes on the clock; the reports of a pass run side by side.
        self.report_s = 0.0
        # In order: (report, namespace) of each report a pass started.
        self.reported: list[tuple[str, str]] = []
        # Called when a report starts, with its namespace.
        self.in_report: Any = lambda namespace: None
        # What each worklist read was given: (caller, kinds, window_days, limit).
        self.worklist_reads: list[tuple[Any, ...]] = []
        # The namespaces each read barrier was opened for.
        self.barriers: list[tuple[str, list[str]]] = []
        # The namespaces of each read of the withheld copies, in order.
        self.withheld_reads: list[list[str]] = []
        # The rows of `loom.namespace_finding_counts`, as inserted.
        self.stored: list[dict[str, Any]] = []
        self.insert_fails = False

    def started(self) -> list[str]:
        """The namespaces whose pass took the lease, in order."""
        return [ns for what, ns in self.events if what == "lease"]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def fleet_at(ch: Any, migration: int) -> bool:
        w.fleet_reads.append(migration)
        return {
            codes.CURATOR_MODE_MIGRATION: w.fleet,
            codes.FINDING_COUNTS_MIGRATION: w.counts_fleet,
        }[migration]

    async def report(name: str, namespace: str, answer: Any) -> Any:
        w.reported.append((name, namespace))
        w.in_report(namespace)
        started = w.clock.t
        await asyncio.sleep(0)  # the other reports of the pass start before this one ends
        if w.reports.get(name) == "hang":
            await asyncio.Event().wait()
        w.clock.advance(max(0.0, started + w.report_s - w.clock.t))
        if w.reports.get(name) == "raise":
            raise RuntimeError(f"the {name} report failed")
        return answer

    async def audit_report(input: NamespaceAuditInput) -> Any:
        # The op's default inputs, so a stored count is the number the op answers.
        assert input == NamespaceAuditInput(org=ORG, namespace=input.namespace)
        return await report("audit", input.namespace, audit_answer(input.namespace))

    async def validate_report(input: NamespaceValidateInput) -> Any:
        assert input == NamespaceValidateInput(org=ORG, namespace=input.namespace)
        return await report("validate", input.namespace, validate_answer(input.namespace))

    async def knowledge_report(
        org: str,
        namespace: str,
        *,
        codes: Any,
        sample_limit: int,
        hides: Any,
        mark_namespaces: Any,
        full: bool,
    ) -> Any:
        # Every code, counted and not listed, over the whole namespace.
        assert (org, codes, sample_limit, full) == (ORG, check_rules.CODES, 0, True)
        answer = await report("knowledge", namespace, knowledge_answer())
        assert mark_namespaces.org == ORG
        # A withheld copy is left out as for every reader, read once for the pass.
        before = len(w.withheld_reads)
        assert await hides(WITHHELD_COPY) and not await hides("docs/a.md")
        assert w.withheld_reads[before:] == [[namespace]]
        return answer

    async def withheld(org: str, namespaces: list[str]) -> Withheld:
        assert org == ORG
        w.withheld_reads.append(list(namespaces))
        return Withheld(pairs=frozenset((ns, SOURCE_ID) for ns in namespaces))

    async def waiting(
        org: str,
        namespace: str,
        window_days: int,
        limit: int,
        scope: Any,
        *,
        caller: Caller,
        kinds: list[str] | None,
    ) -> Waiting:
        w.worklist_reads.append((caller, kinds, window_days, limit))
        # As the read answers it: a kind above the caller's role is not counted, and a
        # read that names no empty list of kinds lists rows.
        found = waiting_answer(listed=kinds != [])
        if caller.role != "admin":
            found.kinds.pop()
        return await report("worklist", namespace, found)

    @asynccontextmanager
    async def published_reads(org: str, namespaces: list[str], *_: Any, **__: Any) -> Any:
        w.barriers.append((org, list(namespaces)))
        yield

    class _CountsTable:
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            assert table == "loom.namespace_finding_counts"
            if w.insert_fails:
                raise RuntimeError("the insert failed")
            w.stored += [dict(r) for r in rows]

    async def opted_in(*, limit: int, refused: list[str], **_: Any) -> list[dict[str, str]]:
        assert w.fleet, "a namespace was read before the fleet was ready"
        # Off a cell nothing is refused, so the selection binds no list.
        assert settings.cell or refused == []
        w.selections.append(list(refused))
        rows = [
            {"org": ORG, "namespace": ns, "mode": mode}
            for ns, mode in sorted(w.modes.items())
            if mode != codes.MODE_OFF and ORG not in refused
        ]
        return rows[:limit]

    async def pass_mode(org: str, namespace: str, **_: Any) -> str:
        return w.modes.get(namespace, codes.MODE_OFF)

    @asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float) -> Any:
        prefix, org, namespace = name.split(":")
        assert (prefix, org, ttl_s) == ("curator", ORG, 120)
        if namespace in w.busy:
            raise LeaseBusy(name)
        w.events.append(("lease", namespace))
        yield None

    async def is_restricted(org: str, namespace: str) -> bool:
        if namespace in w.unreadable:
            raise ClassificationUnavailable("no snapshot")
        return namespace in w.restricted

    async def emit_strict(event_type: str, *, namespace: str, actor: str, **_: Any) -> str:
        assert (event_type, actor) == ("namespace.restricted_access", "worker:curator")
        w.events.append(("audit", namespace))
        return "hash"

    async def erasure_since(org: str, namespace: str, since_s: int, askers: Any) -> bool:
        assert askers == set()
        return namespace in w.erasing

    async def count_sections(
        org: str, namespace: str, sections: tuple[str, ...], limit: int
    ) -> dict[str, tuple[int, str]]:
        assert limit == codes.PASS_SECTION_LIMIT
        w.before_step(namespace)
        w.events.append(("step", namespace))
        w.clock.advance(w.step_s)
        if namespace in w.failing:
            raise RuntimeError("a section read failed")
        return {
            s: (0, w.unavailable[s]) if s in w.unavailable else (COUNTS[s], "") for s in sections
        }

    async def no_walk(org: str, namespace: str, began: float) -> None:
        # The question walk of an `assist` pass has its own tests
        # (tests/unit/test_curator_questions.py), which put it back.
        return None

    from server.observability import audit

    monkeypatch.setattr(worker.curator_questions, "walk", no_walk)
    monkeypatch.setattr(worker, "time", w.clock)
    monkeypatch.setattr(gates, "get_client", lambda: None)
    monkeypatch.setattr(run, "get_client", lambda: None)
    monkeypatch.setattr(gates, "fleet_at", fleet_at)
    monkeypatch.setattr(finding_counts, "handle_namespace_audit", audit_report)
    monkeypatch.setattr(finding_counts, "handle_namespace_validate", validate_report)
    monkeypatch.setattr(finding_counts.document_checks, "run_checks", knowledge_report)
    monkeypatch.setattr(finding_counts.copy_freshness, "withheld", withheld)
    monkeypatch.setattr(finding_counts.worklist, "waiting", waiting)
    monkeypatch.setattr(finding_counts.pg_validation, "published_reads", published_reads)
    monkeypatch.setattr(counts_store, "get_client", _CountsTable)
    monkeypatch.setattr(worker.store, "opted_in", opted_in)
    monkeypatch.setattr(worker.store, "pass_mode", pass_mode)
    monkeypatch.setattr(worker, "cluster_lease", cluster_lease)
    monkeypatch.setattr(gates.namespace_classification, "is_restricted", is_restricted)
    monkeypatch.setattr(audit, "emit_strict", emit_strict)
    monkeypatch.setattr(worker.gaps, "erasure_since", erasure_since)
    monkeypatch.setattr(curator_status, "count_sections", count_sections)
    monkeypatch.setattr(runs_store, "insert_runs", w.ledger.insert_runs)
    monkeypatch.setattr(runs_store, "pass_rows", w.ledger.pass_rows)
    monkeypatch.setattr(runs_store, "request_rows", w.ledger.request_rows)
    monkeypatch.setattr(settings, "curator_cadence_seconds", DAY)
    monkeypatch.setattr(settings, "restricted_serve", True)
    return w


def test_the_worker_runs_only_with_the_deployments_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace's mode is its admin's choice and the switch is the operator's: a
    worker on without it would read namespaces on a deployment whose operator never
    chose to run passes."""
    assert Settings.model_fields["curator_enabled"].default is False
    monkeypatch.setattr(settings, "curator_enabled", False)
    assert worker.WORKER not in enabled_worker_names()
    monkeypatch.setattr(settings, "curator_enabled", True)
    assert worker.WORKER in enabled_worker_names()


@pytest.mark.asyncio
async def test_no_pass_before_the_fleet_is_ready(world: _World) -> None:
    """A replica without the mode's migration cannot read the column and does not
    reserve the pass id: a tick that read a namespace then would fail or forge a row."""
    world.modes = {"team": "findings"}
    world.fleet = False
    assert await worker.run_pass() == {
        "due": 0,
        "passes": 0,
        "skipped": 0,
        "busy": 0,
        "failed": 0,
        "requests": 0,
        "requests_closed": 0,
    }
    assert world.ledger.versions == []
    # The same namespace gets its pass once the fleet is ready.
    world.fleet = True
    assert (await worker.run_pass())["passes"] == 1
    assert [p["status"] for p in world.ledger.passes("team")] == ["completed"]


@pytest.mark.asyncio
async def test_a_tick_with_no_namespace_opted_in_reads_no_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment where nobody set a mode pays one read a tick, not one a namespace."""

    async def no_read(*_: Any, **__: Any) -> Any:
        raise AssertionError("the ledger was read with no namespace opted in")

    world.modes = {"quiet": "off"}
    monkeypatch.setattr(runs_store, "pass_rows", no_read)
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_the_selection_leaves_out_the_refused_orgs_before_its_limit() -> None:
    """Off a cell the list is empty and the statement has no term for refused orgs."""
    ch = RecordingCH(strict=False)
    await store.opted_in(limit=5001, refused=["x", "held"], ch=ch)
    await store.opted_in(limit=5001, refused=[], ch=ch)
    cut, plain = ch.calls
    assert cut.params == {"lim": 5001, "refused": ["held", "x"]}
    assert "AND org NOT IN {refused:Array(String)} ORDER BY org" in " ".join(cut.sql.split())
    assert plain.params == {"lim": 5001}
    assert " ".join(plain.sql.split()) == (
        "SELECT org, namespace, toString(curator_mode) AS mode FROM loom.namespaces FINAL"
        " WHERE active AND kind = 'memory' AND curator_mode NOT IN ('', 'off')"
        " ORDER BY org, namespace LIMIT {lim:UInt32}"
    )


@pytest.mark.asyncio
async def test_due_namespaces_run_oldest_first_and_none_starts_after_the_bound(
    world: _World,
) -> None:
    """Order by name would starve the namespaces late in the alphabet of a backlog, and
    a pass started past 720 s would be cut by the supervisor's 900 s deadline."""
    world.modes = {n: "findings" for n in ("a", "b", "c", "d", "e")}
    world.ledger.plant("a", DAY + 60)  # due, the newest of the due
    world.ledger.plant("c", DAY + 3600)  # due, older
    world.ledger.plant("d", DAY - 60)  # inside the cadence: not due
    world.ledger.plant("e", 3 * DAY)  # outside the lookback: sorts as never
    done = await worker.run_pass()
    assert world.started() == ["b", "e", "c", "a"]
    assert (done["due"], done["passes"]) == (4, 4)
    assert len(world.ledger.passes("d")) == 1

    # Each pass now runs to its own bound, 120 s: the tick starts one at 0, 120, ...
    # 720 s and none after.
    world.clock.advance(DAY + 1)
    world.modes = {f"n{i:02d}": "findings" for i in range(10)}
    world.step_s = 60.0
    world.events.clear()
    began = world.clock.t
    done = await worker.run_pass()
    assert world.started() == [f"n{i:02d}" for i in range(7)]
    assert (done["due"], done["passes"]) == (10, 7)
    assert world.clock.t - began == 7 * 120


@pytest.mark.asyncio
async def test_a_second_tick_inside_the_cadence_writes_nothing(world: _World) -> None:
    """Dueness is read from the ledger: a tick that forgot the pass it just wrote would
    write one every 300 s."""
    world.modes = {"team": "findings"}
    await worker.run_pass()
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0
    world.clock.advance(DAY)
    assert (await worker.run_pass())["passes"] == 1
    assert len(world.ledger.passes("team")) == 2


@pytest.mark.asyncio
async def test_a_namespace_set_to_assist_is_due_at_the_next_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its newest pass ran as `findings` and asked no model: left to the cadence, a
    namespace set to `assist` would show no opinion for up to a day while its state
    reads `ok`."""
    steps: list[str] = []

    async def run_step(org: str, namespace: str, began: float) -> Any:
        steps.append(namespace)
        # A step that got no answer: the pass still ran as `assist`.
        return curator_opinions.ModelWork(code=codes.MODEL_UNAVAILABLE)

    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    # A pass that still runs is its writer's, whatever mode the namespace holds now.
    world.modes = {"running": "assist"}
    world.ledger.plant("running", 60, "active")
    assert (await worker.run_pass())["due"] == 0

    world.modes = {"switched": "findings", "kept": "findings"}
    assert (await worker.run_pass())["passes"] == 2
    world.clock.advance(300)
    world.modes["switched"] = "assist"
    done = await worker.run_pass()
    assert (done["due"], done["passes"], steps) == (1, 1, ["switched"])
    ran_as = [p["metadata"]["mode"] for p in world.ledger.passes("switched")]
    assert ran_as == ["findings", "assist"]
    assert len(world.ledger.passes("kept")) == 1
    # The pass that ran as `assist` is the namespace's pass of the cadence, however its
    # model step ended, and a mode set back to `findings` makes none due.
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0
    world.modes["switched"] = "findings"
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0
    assert steps == ["switched"]


@pytest.mark.asyncio
async def test_a_busy_lease_skips_the_namespace(world: _World) -> None:
    """Another replica's tick is in the namespace: failing the tick would stop the other
    namespaces, and running the pass would count the namespace twice."""
    world.modes = {"held": "findings", "free": "findings"}
    world.busy = {"held"}
    done = await worker.run_pass()
    assert (done["busy"], done["passes"], done["failed"]) == (1, 1, 0)
    assert world.ledger.passes("held") == []
    assert len(world.ledger.passes("free")) == 1


@pytest.mark.asyncio
async def test_a_namespace_that_changed_under_the_lease_is_skipped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the selection and the lease another replica can finish the namespace's
    pass, or its admin can turn the mode off: either leaves nothing to do."""
    world.modes = {"closed": "findings", "turned-off": "findings", "same": "findings"}

    @asynccontextmanager
    async def lease(name: str, *, ttl_s: float) -> Any:
        namespace = name.rsplit(":", 1)[1]
        if namespace == "closed":
            world.ledger.plant("closed", 1)
        if namespace == "turned-off":
            world.modes["turned-off"] = "off"
        yield None

    monkeypatch.setattr(worker, "cluster_lease", lease)
    done = await worker.run_pass()
    assert (done["passes"], done["skipped"]) == (1, 2)
    assert len(world.ledger.passes("closed")) == 1
    assert world.ledger.passes("turned-off") == []
    assert [p["status"] for p in world.ledger.passes("same")] == ["completed"]


@pytest.mark.asyncio
async def test_the_pass_row_is_the_servers_own(world: _World) -> None:
    """The row is what `run.list` serves of a pass and what every later read finds it
    by: a caller's identity, an id off the shape or a version under the floor would hide
    it from `pass_rows` or file it under somebody."""
    world.modes = {"team": "findings"}
    world.step_s = 0.25
    await worker.run_pass()
    opened, closed = world.ledger.versions
    assert (opened["status"], json.loads(opened["metadata"])["outcome"]) == ("active", "")
    assert opened["version"] >= PASS_VERSION_BASE and closed["version"] > opened["version"]
    assert closed["run_id"] == opened["run_id"] == pass_run_id(NOW)
    assert is_pass_run_id(closed["run_id"])
    assert {k: closed[k] for k in ("org", "namespace", "agent", "user_id", "session_id")} == {
        "org": ORG,
        "namespace": "team",
        "agent": PASS_AGENT,
        "user_id": "-",
        "session_id": "-",
    }
    assert (closed["environment"], closed["goal"]) == ("worker", "Curator pass (scheduled)")
    assert (closed["status"], closed["memories_used"], closed["memories_written"]) == (
        "completed",
        [],
        [],
    )
    assert json.loads(closed["metadata"]) == {
        "mode": "findings",
        "outcome": "ok",
        "counts": COUNTS,
        "unavailable": {},
        "duration_ms": 1250,
        "findings_stored": True,
    }


@pytest.mark.asyncio
async def test_a_section_that_cannot_be_computed_stores_its_code_and_no_count(
    world: _World,
) -> None:
    """A 0 under `counts` reads as nothing to find: stored for a section over its scan
    cap, it would report a namespace with too many findings to list as clean."""
    world.modes = {"team": "findings"}
    world.unavailable = {"flagged": codes.TOO_LARGE}
    await worker.run_pass()
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert row["metadata"]["unavailable"] == {"flagged": codes.TOO_LARGE}
    assert row["metadata"]["counts"] == {k: v for k, v in COUNTS.items() if k != "flagged"}


@pytest.mark.asyncio
async def test_the_pass_row_holds_no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """The row is readable by every viewer of the namespace through `run.get`: a key,
    an id or a link of a finding in it would show a viewer what the admin's report
    holds, and a count of the open problem reports would show what the worklist lists
    to an admin only. It stays small, counts and codes of its sections only, however
    many findings and open reports there are."""
    limit = 50  # the most a section lists
    secret = "customer-key-1"
    listed = tuple(
        curator_status._Listed(f"00000000-0000-0000-0000-{n:012d}", "code", n, f"{secret}/{n}")
        for n in range(limit)
    )

    async def section(org: str, ns: str, limit: int) -> curator_status._Section:
        return curator_status._Section(listed)

    async def too_large(org: str, ns: str, limit: int) -> curator_status._Section:
        return curator_status._Section(unavailable=codes.TOO_LARGE)

    async def proposals(org: str, ns: str) -> Any:
        return curator_status.CuratorProposals(pending=2**32, oldest_days=9999)

    async def pinned(org: str, ns: str, limit: int, *, primer: bool, unpin: bool) -> Any:
        over = curator_status.CuratorPrimer(
            guide_tokens=2**32,
            guide_budget_tokens=200,
            pinned=2**32,
            pinned_tokens=2**32,
            pinned_budget_tokens=500,
            over=True,
        )
        return (over if primer else None), (curator_status._Section(listed) if unpin else None)

    async def flagged(org: str, ns: str, limit: int) -> curator_status._Section:
        # Every fact it lists is a reported one, and the open reports are at their most.
        reported = tuple(replace(f, code=codes.PROBLEM_REPORTED) for f in listed)
        document = CuratorReportedDocument(source_uri=f"kb://{secret}", count=2**32, ref=secret)
        reports = CuratorReports(
            missing=2**32,
            incorrect=2**32,
            outdated=2**32,
            oldest_at="2026-01-05T09:30:00.123Z",
            documents=[document] * limit,
            not_listed=2**32,
        )
        return curator_status._Section(reported, reports=reports)

    monkeypatch.setattr(curator_status, "_proposals", proposals)
    monkeypatch.setattr(curator_status, "_flagged", flagged)
    monkeypatch.setattr(curator_status, "_pin", section)
    monkeypatch.setattr(curator_status, "_stale", too_large)
    monkeypatch.setattr(curator_status, "_pinned", pinned)

    counted: dict[str, tuple[int, str]] = {}
    for sections in codes.PASS_STEPS:
        counted |= await curator_status.count_sections(ORG, "team", sections, limit)
    assert counted == {
        "proposals": (2**32, ""),
        # The reported facts are findings of the section, and nothing says how many of
        # its findings they are or how many reports are open.
        "flagged": (limit, ""),
        # A section that cannot be computed answers its code, which the pass stores.
        "stale": (0, codes.TOO_LARGE),
        "pin": (limit, ""),
        "primer": (1, ""),
        "unpin": (limit, ""),
    }
    # The largest row: every count at its most, and every section unavailable under
    # the longest code a section answers.
    counts = {name: count for name, (count, _) in counted.items()} | {"stale": limit}
    longest = max((codes.TOO_LARGE, codes.NO_USAGE_LABELS), key=len)
    unavailable = dict.fromkeys(codes.SECTIONS, longest)
    for outcome in (
        codes.OUTCOME_OK,
        codes.OUTCOME_TIME_BOUND,
        codes.OUTCOME_ERASURE,
        codes.OUTCOME_MODE_CHANGED,
        codes.OUTCOME_ABANDONED,
        codes.OUTCOME_ERROR,
    ):
        text = run._dumps(worker._metadata(outcome, counts, unavailable, 0.0, findings_stored=True))
        assert len(text) < codes.PASS_METADATA_MAX
        assert secret not in text and "00000000-0000" not in text
        assert set(json.loads(text)) == {
            "mode",
            "outcome",
            "counts",
            "unavailable",
            "duration_ms",
            "findings_stored",
        }
    assert set(counts) == set(codes.SECTIONS) == {s for step in codes.PASS_STEPS for s in step}


@pytest.mark.asyncio
async def test_an_unavailable_classification_skips_and_a_restricted_namespace_is_audited_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass over a restricted namespace is a read of it: without the audit row nobody
    can tell it happened, and with an unreadable classification nobody can tell whether
    the namespace is restricted at all."""
    world.modes = {"plain": "findings", "secret": "findings", "unknown": "findings"}
    world.restricted = {"secret"}
    world.unreadable = {"unknown"}
    done = await worker.run_pass()
    assert (done["passes"], done["skipped"]) == (2, 1)
    assert world.ledger.passes("unknown") == []
    assert ("lease", "unknown") not in world.events
    assert [e for e in world.events if e[0] == "audit"] == [("audit", "secret")]
    # The audit row comes before the pass reads anything of the namespace.
    of_secret = [what for what, ns in world.events if ns == "secret"]
    assert of_secret[:3] == ["lease", "audit", "step"]
    assert len(world.ledger.passes("secret")) == len(world.ledger.passes("plain")) == 1

    # With restricted namespaces not served, the restricted one is not read or audited.
    world.clock.advance(DAY + 1)
    world.events.clear()
    monkeypatch.setattr(settings, "restricted_serve", False)
    done = await worker.run_pass()
    assert (done["passes"], done["skipped"]) == (1, 2)
    assert world.started() == ["plain"]
    assert len(world.ledger.passes("secret")) == 1


@pytest.mark.asyncio
async def test_the_scheduled_pass_counts_the_day_candidates_under_breadth_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read record that cannot be counted fails the pass's count of `pin`,
    or leaves it at 0: the facts served on enough days are known and are counted. The
    pass runs outside a request, where the note of the failed read has no answer to
    join and must not raise."""
    ids = [f"00000000-0000-0000-0000-{n:012d}" for n in (1, 2)]

    async def served_days(org: str, ns: str, **_: Any) -> list[dict[str, Any]]:
        return [{"id": i, "days": 3} for i in ids]

    async def unpinned_ids(org: str, ns: str, asked: list[str], **_: Any) -> set[str]:
        return set(asked)

    async def served_days_of(org: str, ns: str, asked: list[str], **_: Any) -> dict[str, int]:
        return {}

    async def refused(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the read record is over its row bound")

    monkeypatch.setattr(store, "served_days", served_days)
    monkeypatch.setattr(store, "unpinned_ids", unpinned_ids)
    monkeypatch.setattr(store, "served_days_of", served_days_of)
    monkeypatch.setattr(curator_status, "broad_readers", refused)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)

    counted = await curator_status.count_sections(ORG, "team", ("pin",), 20)
    assert counted == {"pin": (2, "")}


@pytest.mark.asyncio
async def test_an_erasure_during_the_pass_stores_no_counts(world: _World) -> None:
    """A count taken while an erasure of the namespace ran can count facts the erasure
    has since deleted: the closing row must not keep it."""
    world.modes = {"erased": "findings", "kept": "findings"}
    world.erasing = {"erased"}
    await worker.run_pass()
    (erased,), (kept,) = world.ledger.passes("erased"), world.ledger.passes("kept")
    assert (erased["status"], erased["metadata"]["outcome"]) == ("completed", "erasure")
    assert (erased["metadata"]["counts"], erased["metadata"]["unavailable"]) == ({}, {})
    # The counts are there to lose: the other namespace's pass kept its own.
    assert (kept["metadata"]["outcome"], kept["metadata"]["counts"]) == ("ok", COUNTS)


@pytest.mark.asyncio
async def test_a_pass_past_its_time_closes_with_what_it_counted(world: _World) -> None:
    """A pass that ran on would hold its lease past the age at which another tick
    closes it as abandoned."""
    world.modes = {"slow": "findings"}
    world.step_s = 50.0
    await worker.run_pass()
    (row,) = world.ledger.passes("slow")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "time_bound")
    # Three steps fit in 120 s: proposals, flagged, stale.
    assert row["metadata"]["counts"] == {k: COUNTS[k] for k in ("proposals", "flagged", "stale")}


@pytest.mark.asyncio
async def test_a_mode_set_to_off_during_the_pass_closes_it(world: _World) -> None:
    """An admin who turns the curator off expects the namespace not to be read further."""
    world.modes = {"team": "findings"}
    steps: list[str] = []

    def turn_off_after_two(namespace: str) -> None:
        steps.append(namespace)
        if len(steps) == 2:
            world.modes[namespace] = "off"

    world.before_step = turn_off_after_two
    await worker.run_pass()
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "mode_changed")
    assert len(steps) == 2 and set(row["metadata"]["counts"]) == {"proposals", "flagged"}


@pytest.mark.asyncio
async def test_a_failed_read_closes_the_pass_as_failed_and_the_tick_goes_on(
    world: _World,
) -> None:
    """A row left active would be closed as abandoned and the pass repeated every tick;
    a raised error would leave the namespaces after it without their pass."""
    world.modes = {"broken": "findings", "fine": "findings"}
    world.failing = {"broken"}
    done = await worker.run_pass()
    assert (done["failed"], done["passes"]) == (1, 1)
    (broken,) = world.ledger.passes("broken")
    assert (broken["status"], broken["metadata"]["outcome"]) == ("failed", "error")
    assert broken["metadata"]["counts"] == {}
    assert world.ledger.passes("fine")[0]["metadata"]["outcome"] == "ok"
    # The failed pass is the namespace's pass of this cadence.
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_a_stopped_pass_writes_nothing_more(world: _World) -> None:
    """The supervisor stops a pass, or its replica's lease went stale and another
    replica may hold the namespace by now: a closing row from the stopped pass would be
    written beside the new holder's."""
    world.modes = {"team": "findings"}

    def stop(namespace: str) -> None:
        raise pass_context.PassStopped

    world.before_step = stop
    with pytest.raises(pass_context.PassStopped):
        await worker.run_pass()
    (opened,) = world.ledger.versions
    assert (opened["status"], json.loads(opened["metadata"])["outcome"]) == ("active", "")

    # The row is closed as any dead pass's is, by a later tick.
    world.before_step = lambda namespace: None
    world.clock.advance(codes.PASS_ABANDONED_SECONDS + 1)
    assert (await worker.run_pass())["passes"] == 1
    closed, again = world.ledger.passes("team")
    assert (closed["status"], closed["metadata"]["outcome"]) == ("failed", "abandoned")
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")


@pytest.mark.asyncio
async def test_an_abandoned_pass_is_closed_and_the_namespace_is_due(world: _World) -> None:
    """A pass whose process died leaves its row active. Read as a pass in progress it
    would block the namespace for good; left active it would read as running for ever."""
    world.modes = {"dead": "findings", "running": "findings"}
    dead = world.ledger.plant("dead", codes.PASS_ABANDONED_SECONDS + 1, status="active")
    running = world.ledger.plant("running", codes.PASS_ABANDONED_SECONDS - 1, status="active")
    done = await worker.run_pass()
    assert (done["due"], done["passes"]) == (1, 1)
    closed, again = world.ledger.passes("dead")
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")
    assert again["run_id"] == pass_run_id(NOW)
    # A pass young enough to be alive is left alone.
    (alive,) = world.ledger.passes("running")
    assert (alive["run_id"], alive["status"]) == (running, "active")


@pytest.mark.asyncio
async def test_a_dead_pass_older_than_the_lookback_is_closed(world: _World) -> None:
    """The dueness read looks two cadences back. A pass that died before a longer time
    without a tick over its namespace (the switch off, the mode `off`) is outside it:
    the namespace reads as never passed, and the dead row would stay active for good."""
    world.modes = {"dead": "findings", "done": "findings"}
    dead = world.ledger.plant("dead", 3 * DAY, status="active")
    done = world.ledger.plant("done", 3 * DAY)
    assert (await worker.run_pass())["passes"] == 2
    closed, again = world.ledger.passes("dead")
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")
    # A closed pass of that age is left as it is.
    old, _ = world.ledger.passes("done")
    assert (old["run_id"], old["status"], old["metadata"]) == (done, "completed", {})


@pytest.mark.asyncio
async def test_a_rerun_that_opens_no_row_leaves_the_namespace_due(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the dead row and opening the next pass's are two writes. When the second
    fails, the closed row is the namespace's newest: held to the cadence, it would keep
    the namespace without a pass for a cadence after one that counted nothing."""
    world.modes = {"dead": "findings"}
    dead = world.ledger.plant("dead", codes.PASS_ABANDONED_SECONDS + 1, status="active")

    async def no_insert(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the insert failed")

    with monkeypatch.context() as m:
        m.setattr(run, "open_pass", no_insert)
        done = await worker.run_pass()
    assert (done["passes"], done["failed"]) == (0, 1)
    (closed,) = world.ledger.passes("dead")
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"

    world.clock.advance(300)
    done = await worker.run_pass()
    assert (done["due"], done["passes"]) == (1, 1)
    _, again = world.ledger.passes("dead")
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")
    # The pass that ran is the namespace's pass of this cadence.
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_a_cut_read_does_not_make_a_namespace_due(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dueness read asks for a few rows a namespace. A namespace with many abandoned
    passes fills it, and one the cut hides would then run a pass every tick."""
    world.modes = {"crashing": "findings", "steady": "findings"}
    monkeypatch.setattr(worker, "_ROWS_A_NAMESPACE", 1)
    world.ledger.plant("steady", 3600)
    for age in (60, 120):  # two rows, newer than the other namespace's pass
        world.ledger.plant("crashing", age, status="failed")
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_a_mode_this_build_does_not_know_runs_a_findings_pass(world: _World) -> None:
    """A later build's mode stored on the row: this build cannot do more than count,
    and must neither skip the namespace nor fail the tick over the word."""
    world.modes = {"newer": "later"}
    done = await worker.run_pass()
    assert (done["passes"], done["failed"]) == (1, 0)
    (row,) = world.ledger.passes("newer")
    assert (row["status"], row["metadata"]["mode"], row["metadata"]["outcome"]) == (
        "completed",
        "findings",
        "ok",
    )


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_planted_pass_shaped_row_changes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A build that does not reserve the id shape lets a writer open a run under
    `cur-<a second far ahead>`. Read as the newest pass it would keep the namespace from
    ever being due, and every later reader of passes would take its metadata for a
    pass's. Its version is a request path's, under the floor `pass_rows` applies."""
    ch = KeptCH(tmp_path, ddl("agent_runs"))
    monkeypatch.setattr(runs_store, "insert_runs", _INSERT_RUNS)
    monkeypatch.setattr(runs_store, "pass_rows", _PASS_ROWS)
    monkeypatch.setattr(run, "get_client", lambda: ch)
    planted = pass_run_id(NOW + 400 * DAY)
    request_path_version = NOW * 1_000_000_000
    await ch.insert(
        "loom.agent_runs",
        [
            {
                "org": ORG,
                "namespace": "team",
                "agent": PASS_AGENT,
                "run_id": planted,
                "goal": "forged",
                "status": "completed",
                "metadata": '{"outcome":"ok","counts":{"proposals":999}}',
                "version": request_path_version,
            }
        ],
    )
    assert request_path_version < PASS_VERSION_BASE
    assert await run.pass_rows(ORG, ["team"], 0, 10) == []

    world.modes = {"team": "findings"}
    assert (await worker.run_pass())["passes"] == 1
    (newest,) = await run.pass_rows(ORG, ["team"], 0, 10)
    assert newest["run_id"] == pass_run_id(NOW) != planted
    assert json.loads(newest["metadata"])["counts"] == COUNTS
    # The pass is the namespace's newest: the next tick finds nothing due.
    assert (await worker.run_pass())["due"] == 0


# ---- the finding counts of a pass -------------------------------------------------------


def _row(namespace: str, at_s: int = NOW, **changed: Any) -> dict[str, Any]:
    """The row a pass of `namespace` that started at `at_s` stores when every report
    answered, with `changed` in place of its values. `computed_at` is the wall clock."""
    return {
        "org": ORG,
        "namespace": namespace,
        "day": datetime.fromtimestamp(at_s, UTC).date(),
        "counts": FOUND.counts,
        "severity": FOUND.severity,
        "rule_versions": FOUND.rule_versions,
        "rules_run": FOUND.rules_run,
        "rules_skipped": [],
        "complete": 1,
        "version": at_s,
    } | changed


def _stored(world: _World) -> list[dict[str, Any]]:
    """The stored rows without `computed_at`, which is the wall clock of the pass."""
    assert all(isinstance(r["computed_at"], datetime) for r in world.stored)
    return [{k: v for k, v in r.items() if k != "computed_at"} for r in world.stored]


# A row whose pass ran no report: every source skipped, no count.
_NOTHING_RAN = {
    "counts": {},
    "severity": {},
    "rule_versions": {},
    "rules_run": [],
    "rules_skipped": list(REPORTS),
    "complete": 0,
}


@pytest.mark.asyncio
async def test_a_pass_stores_one_row_of_counts_for_its_namespace_and_day(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row a namespace and UTC day, under the org and namespace the pass holds its
    lease for: a row filed under another namespace, or two rows for one pass, would give
    a namespace somebody else's counts or count its findings twice."""
    world.modes = {"alpha": "findings", "beta": "assist"}
    assert (await worker.run_pass())["passes"] == 2
    assert _stored(world) == [_row("alpha"), _row("beta", NOW)]
    # Each report ran once a pass, after the sections were counted.
    assert sorted(world.reported) == sorted(
        (name, ns) for ns in ("alpha", "beta") for name in REPORTS
    )
    of_alpha = [what for what, ns in world.events if ns == "alpha"]
    assert of_alpha == ["lease"] + ["step"] * len(codes.PASS_STEPS)

    # A later pass of the same UTC day stores the day's row again under a higher
    # version, so the newest pass is the one a read of the day finds.
    monkeypatch.setattr(settings, "curator_cadence_seconds", 60)
    world.clock.advance(300)
    assert (await worker.run_pass())["passes"] == 2
    again = _stored(world)[2:]
    assert again == [_row("alpha", NOW + 300), _row("beta", NOW + 300)]
    assert again[0]["day"] == _row("alpha")["day"]


@pytest.mark.asyncio
async def test_the_stored_row_counts_every_kind_including_an_admin_kind(world: _World) -> None:
    """A worklist read below admin leaves out the kinds only an admin lists, and one
    that names no kinds lists rows the pass has no use for: the stored count of an admin
    kind would be absent, or the pass would read rows to count them."""
    world.modes = {"team": "findings"}
    await worker.run_pass()
    defaults = finding_counts.NamespaceWorklistInput.model_fields
    assert world.worklist_reads == [
        (ADMIN, [], defaults["window_days"].default, defaults["limit"].default)
    ]
    assert (defaults["window_days"].default, defaults["limit"].default) == (30, 10)
    (row,) = world.stored
    # The admin kind's total, which is a floor: its read stopped at a scan cap.
    assert row["counts"]["worklist.open_report"] == 1000
    assert row["rule_versions"]["worklist.open_report"] == 4
    assert "worklist.open_report" not in row["severity"]
    # The worklist is read inside its own barrier.
    assert world.barriers == [(ORG, ["team"])]


@pytest.mark.asyncio
async def test_a_report_that_failed_or_ran_out_of_time_is_in_rules_skipped_and_the_row_is_incomplete(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed report stored as zeros reads as a clean namespace, and one failure that
    ended the step would lose the reports that answered."""
    monkeypatch.setattr(codes, "REPORT_SECONDS", 0.05)
    world.modes = {"team": "findings"}
    world.reports = {"audit": "raise", "validate": "hang"}
    ctx = pass_context.begin(worker.WORKER)
    try:
        assert (await worker.run_pass())["failed"] == 0
    finally:
        pass_context.clear()
    (row,) = _stored(world)
    kept = {k: v for k, v in FOUND.counts.items() if k.startswith(("worklist.", "knowledge."))}
    assert row == _row(
        "team",
        counts=kept,
        severity={k: v for k, v in FOUND.severity.items() if k in kept},
        rule_versions={k: FOUND.rule_versions[k] for k in kept},
        rules_run=list(kept),
        rules_skipped=["audit", "validate"],
        complete=0,
    )
    # Each failure is noted on the tick, which the supervisor counts.
    assert [(what, cls) for what, cls, _ in ctx.failures] == [
        ("findings", "RuntimeError"),
        ("findings", "TimeoutError"),
    ]
    (closed,) = world.ledger.passes("team")
    assert (closed["status"], closed["metadata"]["outcome"]) == ("completed", "ok")
    assert closed["metadata"]["findings_stored"] is True

    # All of them failing still stores the day, with every source skipped.
    world.reports = {name: "raise" for name in REPORTS}
    world.clock.advance(DAY + 1)
    await worker.run_pass()
    assert _stored(world)[1] == _row("team", NOW + DAY + 1, **_NOTHING_RAN)


@pytest.mark.asyncio
async def test_a_pass_that_ended_as_erasure_mode_change_or_error_stores_no_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts taken while an erasure ran can count what it deleted since; a namespace
    whose admin turned the curator off is not read further; a pass that failed counted
    an unknown part. A row of any of them would be read as the day's findings."""

    async def run_step(org: str, namespace: str, began: float) -> Any:
        # The mode left `assist` before the first model call.
        return curator_opinions.ModelWork(mode_changed=True)

    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    world.modes = {"erased": "findings", "left-assist": "assist", "broken": "findings"}
    world.erasing = {"erased"}
    world.failing = {"broken"}
    done = await worker.run_pass()
    assert (done["passes"], done["failed"]) == (2, 1)
    outcomes = {ns: world.ledger.passes(ns)[0]["metadata"]["outcome"] for ns in sorted(world.modes)}
    assert outcomes == {"broken": "error", "erased": "erasure", "left-assist": "mode_changed"}
    assert world.stored == []
    for ns in world.modes:
        assert world.ledger.passes(ns)[0]["metadata"]["findings_stored"] is False
    # The reports ran in the two passes that reached them: their counts were there to
    # store, and were discarded.
    assert {ns for _, ns in world.reported} == {"erased", "left-assist"}

    # The same store keeps the row of a pass that ended `ok`.
    world.modes = {"fine": "findings"}
    await worker.run_pass()
    assert _stored(world) == [_row("fine")]


@pytest.mark.asyncio
async def test_a_mode_turned_off_before_the_reports_runs_none_and_stores_no_row(
    world: _World,
) -> None:
    """An admin who turns the curator off after the last section was counted expects no
    further read: the reports read the whole namespace."""
    world.modes = {"team": "findings"}
    steps: list[str] = []

    def turn_off_in_the_last_step(namespace: str) -> None:
        steps.append(namespace)
        if len(steps) == len(codes.PASS_STEPS):
            world.modes[namespace] = "off"

    world.before_step = turn_off_in_the_last_step
    await worker.run_pass()
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "mode_changed")
    # Every section was counted: the mode was read again before the reports.
    assert row["metadata"]["counts"] == COUNTS
    assert (world.reported, world.stored) == ([], [])
    assert row["metadata"]["findings_stored"] is False


@pytest.mark.asyncio
async def test_a_mode_turned_off_while_the_reports_ran_stores_no_row(world: _World) -> None:
    """The reports take up to ten seconds, and a namespace whose mode is `off` has no
    later pass: a row stored after the admin turned the curator off would stay the
    day's counts."""
    world.modes = {"team": "findings"}
    world.in_report = lambda namespace: world.modes.update({namespace: "off"})
    await worker.run_pass()
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "mode_changed")
    # All of them ran: the mode was `findings` when they started.
    assert sorted(name for name, _ in world.reported) == sorted(REPORTS)
    assert world.stored == []
    assert row["metadata"]["findings_stored"] is False


@pytest.mark.asyncio
async def test_the_reports_start_only_inside_their_start_bound(world: _World) -> None:
    """Reports started later would end past the model step's own start bound, and an
    `assist` pass would give no opinion on a slow day."""
    steps = len(codes.PASS_STEPS)
    world.modes = {"late": "findings"}
    world.step_s = codes.FINDINGS_START_SECONDS / steps  # 30 s old after counting
    await worker.run_pass()
    assert world.reported == []
    assert world.ledger.passes("late")[0]["metadata"]["outcome"] == "ok"

    # A pass a second younger runs all four.
    world.modes = {"in-time": "findings"}
    world.step_s = (codes.FINDINGS_START_SECONDS - 1) / steps
    await worker.run_pass()
    assert sorted(world.reported) == [
        ("audit", "in-time"),
        ("knowledge", "in-time"),
        ("validate", "in-time"),
        ("worklist", "in-time"),
    ]


@pytest.mark.asyncio
async def test_a_pass_that_did_not_reach_the_reports_stores_a_row_with_all_skipped(
    world: _World,
) -> None:
    """With no row, a day whose pass was too slow to run the reports reads the same as
    a day the worker was off: the row says the day is known and incomplete."""
    world.modes = {"late": "findings", "slow": "findings"}
    began = world.clock.t
    # `late` is 30 s old after counting; `slow` reaches the pass's time bound in it.
    slow_s = {"late": codes.FINDINGS_START_SECONDS / len(codes.PASS_STEPS), "slow": 50.0}

    def pace(namespace: str) -> None:
        world.step_s = slow_s[namespace]

    world.before_step = pace
    assert (await worker.run_pass())["passes"] == 2
    outcomes = [world.ledger.passes(ns)[0]["metadata"]["outcome"] for ns in ("late", "slow")]
    assert outcomes == ["ok", "time_bound"]
    assert world.reported == []
    slow_started = int(began) + codes.FINDINGS_START_SECONDS
    assert _stored(world) == [
        _row("late", **_NOTHING_RAN),
        _row("slow", slow_started, **_NOTHING_RAN),
    ]
    for ns in ("late", "slow"):
        assert world.ledger.passes(ns)[0]["metadata"]["findings_stored"] is True


@pytest.mark.asyncio
async def test_no_counts_before_the_fleet_is_at_the_tables_migration(world: _World) -> None:
    """A replica without the table's migration cannot serve or erase around it: a pass
    writes the table only on a fleet that has it, and still runs as it did."""
    world.modes = {"team": "findings"}
    world.counts_fleet = False
    assert (await worker.run_pass())["passes"] == 1
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert (row["metadata"]["counts"], row["metadata"]["findings_stored"]) == (COUNTS, False)
    assert (world.reported, world.stored) == ([], [])

    # The next pass on a fleet that has the migration stores its own.
    world.counts_fleet = True
    world.clock.advance(DAY + 1)
    await worker.run_pass()
    assert _stored(world) == [_row("team", NOW + DAY + 1)]


@pytest.mark.asyncio
async def test_the_fleet_gate_of_the_counts_is_read_once_a_tick(world: _World) -> None:
    """The gate reads every live replica: read a pass, a tick over many namespaces
    would repeat it for each."""
    world.modes = {n: "findings" for n in ("a", "b", "c")}
    assert (await worker.run_pass())["passes"] == 3
    # After the mode's gate, which decides whether the tick reads anything.
    assert world.fleet_reads == [codes.CURATOR_MODE_MIGRATION, codes.FINDING_COUNTS_MIGRATION]
    assert len(world.stored) == 3

    # A tick with no pass due does not read it.
    world.fleet_reads.clear()
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0
    assert world.fleet_reads == [codes.CURATOR_MODE_MIGRATION]


@pytest.mark.asyncio
async def test_the_reports_write_no_usage_audit_or_receipt_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reports run as the ops' handlers and not through a transport: a scheduled
    read that wrote usage, audit or receipt rows would bill and log a namespace for
    calls nobody made, once a pass."""
    from server.memory.app import worklist
    from server.observability import audit, events

    async def ready() -> bool:
        return True

    # Every replica reads decision reviews, so the meeting and chat decisions are counted.
    monkeypatch.setattr(worklist, "review_fleet_ready", ready)
    # The open-report count is an aggregate with no GROUP BY: ClickHouse answers it one
    # row over a namespace that holds no report.
    no_report = {"missing": 0, "incorrect": 0, "outdated": 0, "remove": 0, "oldest_at": None}
    ch = (
        RecordingCH(strict=False)
        .on("countIf(kind = 'missing') AS missing", [no_report])
        .install(
            monkeypatch,
            "server.identity.app.namespace_audit",
            "server.identity.app.namespace_validate",
        )
    )
    emitted: list[str] = []

    async def emit(*args: Any, **_: Any) -> str:
        emitted.append(str(args[0]) if args else "audit")
        return ""

    for name in ("emit", "emit_strict"):
        monkeypatch.setattr(audit, name, emit)
    monkeypatch.setattr(events.get_emitter(), "emit", lambda *a, **k: emitted.append("usage"))
    # A write through the same client is recorded: the list below is not empty by
    # construction.
    await ch.insert("loom.sentinel", [{"n": 1}])

    found = await finding_counts.reports(ORG, "team")
    # The reports answered over the empty namespace: each rule that ran is 0. The org
    # indexes no repository, so `event_stale` does not apply: no rule was skipped.
    assert found.rules_skipped == [] and found.complete
    assert {key.split(".")[0] for key in found.counts} == set(REPORTS)
    assert set(found.counts.values()) == {0}
    assert len(ch.statements()) > 10
    writes = [s for s in ch.calls if s.kind in ("insert", "execute")]
    assert [s.table for s in writes] == ["loom.sentinel"]
    assert emitted == []


@pytest.mark.asyncio
async def test_a_failed_insert_of_the_counts_does_not_fail_the_pass(world: _World) -> None:
    """The pass row is what `curator.status` and the next tick read: a failed insert
    that failed the pass would close it as `error` over counts it did take."""
    world.modes = {"team": "findings"}
    world.insert_fails = True
    ctx = pass_context.begin(worker.WORKER)
    try:
        done = await worker.run_pass()
    finally:
        pass_context.clear()
    assert (done["passes"], done["failed"]) == (1, 0)
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert (row["metadata"]["counts"], row["metadata"]["findings_stored"]) == (COUNTS, False)
    assert [(what, cls) for what, cls, _ in ctx.failures] == [("findings", "RuntimeError")]

    # The next pass stores its own.
    world.insert_fails = False
    world.clock.advance(DAY + 1)
    await worker.run_pass()
    assert _stored(world) == [_row("team", NOW + DAY + 1)]
    assert world.ledger.passes("team")[1]["metadata"]["findings_stored"] is True


@pytest.mark.asyncio
async def test_the_pass_row_says_whether_the_counts_were_stored(world: _World) -> None:
    """Every viewer of the namespace reads the pass row, and the stored counts include
    kinds only an admin lists: the row says that they were stored and holds none."""
    world.modes = {"team": "findings"}
    await worker.run_pass()
    opened, closed = world.ledger.versions
    # Only the closing row: while the pass runs nothing is stored yet.
    assert json.loads(opened["metadata"])["findings_stored"] is False
    assert json.loads(closed["metadata"])["findings_stored"] is True
    (row,) = world.stored
    assert row["counts"]
    for key in (*row["counts"], *row["rules_run"]):
        source, code = key.split(".", 1)
        assert key not in closed["metadata"] and code not in closed["metadata"]
    assert set(json.loads(closed["metadata"])["counts"]) == set(COUNTS)


@pytest.mark.asyncio
async def test_the_reports_at_their_bound_leave_the_model_step_its_start(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reports run side by side: run one after the other, three that each use their
    bound would end 59 s into the pass, and one slow statement more would cost the
    `assist` pass its model step."""
    ages: list[float] = []

    async def run_step(org: str, namespace: str, began: float) -> Any:
        ages.append(world.clock.t - began)
        return curator_opinions.ModelWork()

    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    world.modes = {"team": "assist"}
    # The last moment the reports start: a second inside their start bound.
    world.step_s = (codes.FINDINGS_START_SECONDS - 1) / len(codes.PASS_STEPS)
    world.report_s = codes.REPORT_SECONDS
    await worker.run_pass()
    assert len(world.reported) == len(REPORTS)
    assert ages == [pytest.approx(codes.FINDINGS_START_SECONDS - 1 + codes.REPORT_SECONDS)]
    assert ages[0] < codes.OPINION_START_SECONDS
    assert _stored(world) == [_row("team")]


# ---------------------------------------------------------------- requests for opinions


def _chosen(*numbers: int) -> list[tuple[str, str]]:
    """The proposals a request names: an id and a keyed hash prefix each."""
    return [(f"00000000-0000-0000-0000-{n:012d}", f"{n:016x}") for n in numbers]


def _passed(world: _World, namespace: str) -> None:
    """The namespace's pass of this cadence, run in `assist` mode ten minutes ago: no
    pass of it is due, whatever its mode."""
    world.ledger.plant(namespace, 600)
    world.ledger.versions[-1]["metadata"] = '{"mode":"assist","outcome":"ok"}'


async def _file(world: _World, namespace: str, *numbers: int, age_s: int = 0) -> dict[str, Any]:
    """A request filed `age_s` seconds ago for the proposals `numbers`, as the row the
    filing writes."""
    filed_s = int(world.clock.time()) - age_s
    metadata = codes.request_open_metadata(_chosen(*(numbers or (1, 2, 3))))
    return dict(await run.open_request(ORG, namespace, filed_s, metadata))


def _state(world: _World, row: dict[str, Any]) -> str:
    """What a request row reads as now, as `curator.status` derives it."""
    facts = codes.request_facts(row["metadata"])
    return codes.request_state(
        status=row["status"],
        outcome=facts.outcome,
        filed_s=request_filed_s(row["run_id"]),
        taken_s=facts.taken_s,
        now_s=int(world.clock.time()),
    )


class _Step:
    """The model step in place of `curator_opinions.run_step`: one opinion for each
    proposal a request names, and nothing for a pass."""

    def __init__(self) -> None:
        # In order: (namespace, the proposals named), None for a pass's step.
        self.calls: list[tuple[str, list[tuple[str, str]] | None]] = []
        # Called before the step answers, with its namespace.
        self.before: Any = lambda namespace: None
        self.work: Any = lambda work: None

    async def __call__(
        self, org: str, namespace: str, began: float, *, chosen: Any = None
    ) -> curator_opinions.ModelWork:
        self.calls.append((namespace, None if chosen is None else list(chosen)))
        self.before(namespace)
        if chosen is None:
            return curator_opinions.ModelWork()
        work = curator_opinions.ModelWork(
            code=codes.MODEL_OK, llm_calls=len(chosen), spend_usd=0.01 * len(chosen)
        )
        work.opinions = [
            {
                "memory_id": memory_id,
                "hash_prefix": prefix,
                "verdict": "fits",
                "reason": "in_scope",
                "guide_revision": 3,
            }
            for memory_id, prefix in chosen
        ]
        self.work(work)
        return work

    def asked(self) -> list[tuple[str, list[tuple[str, str]]]]:
        """The steps run for a request, in order."""
        return [(ns, chosen) for ns, chosen in self.calls if chosen is not None]


@pytest.fixture
def step(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Step:
    s = _Step()
    monkeypatch.setattr(curator_opinions, "run_step", s)
    return s


@pytest.mark.asyncio
async def test_an_open_request_is_taken_before_a_scheduled_pass(world: _World, step: _Step) -> None:
    """A request served after the passes of a tick would wait behind every due
    namespace, and one a tick never read would expire unserved."""
    world.modes = {"asked": "assist", "due": "findings"}
    filed = await _file(world, "asked", 1, 2, 3)
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"], done["passes"]) == (1, 0, 2)
    # The request's lease and step come first, then the two passes.
    assert world.started() == ["asked", "asked", "due"]
    assert step.calls[0] == ("asked", _chosen(1, 2, 3))
    assert step.asked() == [("asked", _chosen(1, 2, 3))]
    # Three versions of one row: filed, taken, closed. The row is the server's own.
    versions = [v for v in world.ledger.versions if is_request_run_id(v["run_id"])]
    assert [v["status"] for v in versions] == ["active", "active", "completed"]
    assert {v["run_id"] for v in versions} == {filed["run_id"]} == {request_run_id(NOW)}
    assert all(v["version"] >= PASS_VERSION_BASE for v in versions)
    assert versions[0]["version"] < versions[1]["version"] < versions[2]["version"]
    opened, taken, closed = (json.loads(v["metadata"]) for v in versions)
    ids = [{"memory_id": i, "hash_prefix": p} for i, p in _chosen(1, 2, 3)]
    assert opened == {"asked": 3, "ids": ids, "taken_s": 0, "outcome": ""}
    assert taken == {**opened, "taken_s": NOW}
    assert closed == {
        "asked": 3,
        "taken_s": NOW,
        "outcome": "done",
        "priced": True,
        "prompt_version": 1,
        "model": "ok",
        "llm_calls": 3,
        "spend_usd": 0.03,
        "opinions": [
            {**entry, "verdict": "fits", "reason": "in_scope", "guide_revision": 3} for entry in ids
        ],
        "unanswered": [],
    }
    row = versions[2]
    assert {k: row[k] for k in ("org", "namespace", "agent", "user_id", "session_id")} == {
        "org": ORG,
        "namespace": "asked",
        "agent": PASS_AGENT,
        "user_id": "-",
        "session_id": "-",
    }
    assert (row["environment"], row["goal"]) == ("worker", "Curator opinions (on demand)")
    assert (row["memories_used"], row["memories_written"]) == ([], [])
    assert row["started_at"] == datetime.fromtimestamp(NOW, UTC)
    # A closed request is served once: the next tick takes nothing.
    world.clock.advance(300)
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"], len(step.asked())) == (0, 0, 1)


@pytest.fixture
def served(world: _World, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The requests the tick serves, by (org, namespace), in a cell of two orgs where
    org `held` also opted namespace `kept` in; `_request` records them in place of
    serving."""
    served: list[tuple[str, str]] = []
    opted_in = worker.store.opted_in

    async def both(*, limit: int, refused: list[str], **_: Any) -> list[dict[str, str]]:
        # As the statement answers: the refused orgs left out, then the limit.
        held = [] if "held" in refused else [{"org": "held", "namespace": "kept", "mode": "assist"}]
        return [*held, *await opted_in(limit=limit, refused=refused)][:limit]

    async def request(org: str, namespace: str) -> tuple[int, int]:
        served.append((org, namespace))
        return 1, 0

    monkeypatch.setattr(worker.store, "opted_in", both)
    monkeypatch.setattr(worker, "_request", request)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "_holds", False)
    return served


@pytest.mark.asyncio
async def test_a_suspended_orgs_request_and_pass_wait_while_an_active_orgs_run(
    world: _World, served: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request is a model call: one served for a suspended org spends on its behalf."""

    async def refused() -> list[str]:
        return ["held"]

    monkeypatch.setattr(org_registry, "work_refused", refused)
    world.modes = {"asked": "assist"}
    await _file(world, "asked", 1)
    await run.open_request("held", "kept", NOW, codes.request_open_metadata(_chosen(2)))
    done = await worker.run_pass()
    assert served == [(ORG, "asked")]
    # The cluster lease takes only ORG's namespaces: a pass in `held` counts as failed.
    assert (done["requests"], done["passes"], done["failed"]) == (1, 1, 0)
    assert world.started() == ["asked"]


@pytest.mark.asyncio
async def test_a_shut_cell_gate_serves_no_request_and_runs_no_pass(
    world: _World, served: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", shut)
    world.modes = {"asked": "assist"}
    await _file(world, "asked", 1)
    done = await worker.run_pass()
    assert served == []
    assert (done["requests"], done["passes"], done["due"]) == (0, 0, 0)
    assert world.started() == []
    # The gate is read before the selection, which a shut gate does not send.
    assert world.selections == []


@pytest.mark.asyncio
async def test_a_suspended_orgs_namespaces_take_no_slot_under_the_selection_cap(
    world: _World, served: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`held/kept` sorts before every namespace of ORG: read under the cap and dropped
    after it, it would fill the slots and leave the active org's namespaces unpassed."""
    noted: list[str] = []

    async def refused() -> list[str]:
        return ["held"]

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    monkeypatch.setattr(worker, "_OPTED_IN_CAP", 1)
    world.modes = {"asked": "assist"}
    done = await worker.run_pass()
    assert world.selections == [["held"]]
    assert world.started() == ["asked"]
    assert (done["passes"], done["failed"], noted) == (1, 0, [])


@pytest.mark.asyncio
async def test_a_request_does_not_move_the_scheduled_cadence(world: _World, step: _Step) -> None:
    """A request read as a pass would make its namespace's pass not due for a cadence,
    or date the next pass's id by the request's."""
    world.modes = {"team": "assist", "fresh": "assist"}
    _passed(world, "team")
    # Filed ahead of the clock: a due rule that read it would see a pass in the future.
    await run.open_request(ORG, "fresh", NOW + 50, codes.request_open_metadata(_chosen(9)))
    await _file(world, "team", 1)
    done = await worker.run_pass()
    # `team` had its pass of the cadence; `fresh` never had one and is due at once.
    assert (done["requests"], done["due"], done["passes"]) == (2, 1, 1)
    assert [p["run_id"] for p in world.ledger.passes("fresh")] == [pass_run_id(NOW)]
    assert len(world.ledger.passes("team")) == 1
    # A cadence after its last pass `team` is due, whatever its request's time.
    world.clock.advance(DAY - 600 + 1)
    done = await worker.run_pass()
    assert (done["due"], done["passes"]) == (1, 1)
    assert world.ledger.passes("team")[-1]["run_id"] == pass_run_id(NOW + DAY - 599)


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_pass_statement_never_reads_a_request_row(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The two ranges are apart in the statements themselves: a request the pass
    statement answered would be the namespace's newest pass, and a pass the request
    statement answered would be served as a request."""
    ch = KeptCH(tmp_path, ddl("agent_runs"))
    monkeypatch.setattr(runs_store, "insert_runs", _INSERT_RUNS)
    monkeypatch.setattr(runs_store, "pass_rows", _PASS_ROWS)
    monkeypatch.setattr(runs_store, "request_rows", _REQUEST_ROWS)
    monkeypatch.setattr(run, "get_client", lambda: ch)
    await run.open_pass(ORG, "team", NOW - 30, {})
    for age in (20, 10, 0):
        await run.open_request(ORG, "team", NOW - age, codes.request_open_metadata(_chosen(1)))
    await run.open_request(ORG, "other", NOW - 5, codes.request_open_metadata(_chosen(2)))
    # A caller's row under a request-shaped id, at a request path's version.
    forged = {"org": ORG, "namespace": "team", "agent": PASS_AGENT, "goal": "forged"}
    await ch.insert(
        "loom.agent_runs",
        [{**forged, "run_id": request_run_id(NOW + 400 * DAY), "version": NOW * 1_000_000_000}],
    )
    passes = await run.pass_rows(ORG, ["team", "other"], 0, 10)
    assert [r["run_id"] for r in passes] == [pass_run_id(NOW - 30)]
    requests = await run.request_rows(ORG, ["team", "other"], 0, 2)
    # The newest two of each namespace, newest first, and no row under the floor.
    assert [(r["namespace"], r["run_id"]) for r in requests] == [
        ("team", request_run_id(NOW)),
        ("other", request_run_id(NOW - 5)),
        ("team", request_run_id(NOW - 10)),
    ]
    assert [r["run_id"] for r in await run.request_rows(ORG, ["other"], 0, 5)] == [
        request_run_id(NOW - 5)
    ]
    # From a second on: the rows filed at it or later, and none before it.
    since = await run.request_rows(ORG, ["team", "other"], NOW - 10, 5)
    assert [(r["namespace"], r["run_id"]) for r in since] == [
        ("team", request_run_id(NOW)),
        ("other", request_run_id(NOW - 5)),
        ("team", request_run_id(NOW - 10)),
    ]
    assert await run.request_rows(ORG, ["team", "other"], NOW + 1, 5) == []


@pytest.mark.asyncio
async def test_a_request_filed_just_after_a_tick_is_served_at_the_next(
    world: _World, step: _Step
) -> None:
    """A tick may start up to its interval and its deadline after the last one read
    the ledger: a queued age under that sum would expire a request no tick could have
    taken."""
    world.modes = {"team": "assist"}
    _passed(world, "team")
    assert (await worker.run_pass())["requests"] == 0
    world.clock.advance(1)
    filed = await _file(world, "team", 1, 2)
    world.clock.advance(1019)
    (row,) = world.ledger.requests("team")
    assert _state(world, row) == "queued"
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"]) == (1, 0)
    (row,) = world.ledger.requests("team")
    assert (row["run_id"], row["status"], _state(world, row)) == (
        filed["run_id"],
        "completed",
        "done",
    )
    assert row["metadata"]["taken_s"] == NOW + 1020


@pytest.mark.asyncio
async def test_a_request_reads_expired_only_after_the_queued_age(
    world: _World, step: _Step
) -> None:
    """A request that stayed `queued` for good would block the namespace's next one,
    and one served long after it was filed would spend on proposals its reviewer has
    decided since."""
    queued = {"status": "active", "outcome": "", "filed_s": NOW, "taken_s": 0}
    assert codes.request_state(**queued, now_s=NOW + 1200) == "queued"
    assert codes.request_state(**queued, now_s=NOW + 1201) == "expired"
    world.modes = {"team": "assist"}
    _passed(world, "team")
    await _file(world, "team", 1, 2)
    world.clock.advance(1201)
    (row,) = world.ledger.requests("team")
    assert _state(world, row) == "expired"
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"], step.asked()) == (0, 1, [])
    (row,) = world.ledger.requests("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("failed", "expired")
    assert (row["metadata"]["asked"], row["metadata"]["llm_calls"]) == (2, 0)
    assert "ids" not in row["metadata"] and _state(world, row) == "expired"


@pytest.mark.asyncio
async def test_a_taken_request_reads_running_and_a_dead_one_is_closed_after_the_pass_age(
    world: _World, step: _Step
) -> None:
    """A taken row closed while its taker may be alive would be closed twice, and one
    never closed would read `running` for good."""
    world.modes = {"team": "assist"}
    _passed(world, "team")
    await run.take_request(await _file(world, "team", 1), NOW)
    world.clock.advance(codes.PASS_ABANDONED_SECONDS)
    (row,) = world.ledger.requests("team")
    assert _state(world, row) == "running"
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"]) == (0, 0)
    assert len(world.ledger.versions) == 3  # the pass row, the filed and the taken version
    world.clock.advance(1)
    (row,) = world.ledger.requests("team")
    assert _state(world, row) == "abandoned"
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"], step.asked()) == (0, 1, [])
    (row,) = world.ledger.requests("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("failed", "abandoned")
    assert (row["metadata"]["taken_s"], row["metadata"]["opinions"]) == (NOW, [])


@pytest.mark.asyncio
async def test_a_request_under_a_lost_lease_writes_nothing_more(world: _World, step: _Step) -> None:
    """A lost lease cancels its block and the supervisor stops a pass: another replica
    may hold the namespace by now, and a closing row from the stopped worker would be
    written beside the new holder's."""
    world.modes = {"team": "assist"}
    _passed(world, "team")
    for stopped in (asyncio.CancelledError, pass_context.PassStopped):
        world.ledger.versions = [v for v in world.ledger.versions if v["run_id"][:4] == "cur-"]

        def stop(namespace: str, stopped: type[BaseException] = stopped) -> None:
            raise stopped

        step.before = stop
        await _file(world, "team", 1, 2)
        with pytest.raises(stopped):
            await worker.run_pass()
        (row,) = world.ledger.requests("team")
        assert (row["status"], row["metadata"]["taken_s"]) == ("active", NOW)
        assert (row["metadata"]["outcome"], _state(world, row)) == ("", "running")
        assert "opinions" not in row["metadata"]
        assert len([v for v in world.ledger.versions if is_request_run_id(v["run_id"])]) == 2


@pytest.mark.asyncio
async def test_a_request_in_a_namespace_that_left_assist_closes_with_no_call(
    world: _World, step: _Step
) -> None:
    """The mode is the namespace's consent to model calls: a request filed under
    `assist` and served after the mode changed would send text the admin withdrew."""
    world.modes = {"team": "findings", "later": "assist"}
    for name in world.modes:
        _passed(world, name)
        await _file(world, name, 1, 2)
    # `later` leaves `assist` before its first call: the step says so.
    step.work = lambda work: (
        setattr(work, "mode_changed", True),
        setattr(work, "opinions", []),
        setattr(work, "llm_calls", 0),
        setattr(work, "code", codes.MODEL_NOT_CALLED),
    )
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"]) == (1, 1)
    assert step.asked() == [("later", _chosen(1, 2))]
    for name in world.modes:
        (row,) = world.ledger.requests(name)
        assert (row["status"], row["metadata"]["outcome"]) == ("completed", "mode_changed"), name
        assert (row["metadata"]["llm_calls"], row["metadata"]["opinions"]) == (0, []), name
        assert _state(world, row) == "mode_changed", name


@pytest.mark.asyncio
async def test_a_request_in_a_namespace_that_may_not_be_read_is_left_alone(
    world: _World, step: _Step
) -> None:
    """A namespace whose classification cannot be read is not served: its request
    stays as filed and reads `expired` in time. A restricted namespace that is served
    gets its audit row before the model step."""
    world.modes = {"unread": "assist", "secret": "assist"}
    world.unreadable, world.restricted = {"unread"}, {"secret"}
    for name in world.modes:
        _passed(world, name)
        await _file(world, name, 1)
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"], done["failed"]) == (1, 0, 0)
    assert world.events == [("lease", "secret"), ("audit", "secret")]
    (row,) = world.ledger.requests("unread")
    assert (row["status"], row["metadata"]["taken_s"]) == ("active", 0)
    assert step.asked() == [("secret", _chosen(1))]
    # A busy lease leaves the row for its holder, or the next tick.
    world.busy = {"secret"}
    await _file(world, "secret", 2, age_s=-1)
    done = await worker.run_pass()
    assert (done["requests"], done["busy"]) == (0, 1)
    assert world.ledger.requests("secret")[-1]["metadata"]["taken_s"] == 0


def test_the_largest_request_row_fits_the_metadata_cap() -> None:
    """Every version of a request row is a run ledger row: one over the bound would be
    cut by a reader that trusts it, and the lookback's size rests on it."""
    longest = [
        (str(uuid.UUID(int=2**128 - 1 - n)), curator_opinions.hash_prefix(f"{n:064x}"))
        for n in range(codes.OPINIONS_A_PASS)
    ]
    opened = codes.request_open_metadata(longest)
    taken = {**opened, "taken_s": 9_999_999_999}
    facts = codes.request_facts(taken)
    assert (facts.asked, facts.ids) == (codes.OPINIONS_A_PASS, tuple(longest))
    work = curator_opinions.ModelWork(
        code=codes.MODEL_UNAVAILABLE, llm_calls=10**6, spend_usd=123456.123456, unpriced=True
    )
    work.opinions = [
        {
            "memory_id": memory_id,
            "hash_prefix": prefix,
            "verdict": max(VERDICT_TITLES, key=len),
            "reason": max(REASON_TITLES, key=len),
            "guide_revision": 2**63 - 1,
        }
        for memory_id, prefix in longest
    ]
    closed = worker._closed(facts, codes.REQUEST_MODE_CHANGED, work)
    assert "ids" not in closed and closed["priced"] is False
    sizes = [len(run._dumps(m)) for m in (opened, taken, closed)]
    assert max(sizes) < codes.PASS_METADATA_MAX, sizes
    # The row with the most entries is the closed one, as a pass row's.
    assert sizes[2] == max(sizes)


@pytest.mark.asyncio
async def test_a_request_shaped_id_is_refused_to_a_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row holds the ids and hash prefixes of chosen proposals and is the worker's
    alone: a caller that opened, closed or graded a run under its id would forge or end
    a request, and one that read it would see what `curator.status` shows an admin."""
    request_id = request_run_id(NOW)
    held = {
        "org": ORG,
        "namespace": "team",
        "agent": PASS_AGENT,
        "user_id": "-",
        "session_id": "-",
        "run_id": request_id,
        "status": "active",
        "metadata": "{}",
    }
    opened: list[str] = []
    looked_up: list[list[Any]] = []

    async def fetch_run(ch: Any, org: str, ns: str, run_id: str, **_: Any) -> Any:
        return dict(held) if run_id == request_id else None

    async def open_run(ch: Any, input: Any, run_id: str, existing: Any) -> Any:
        opened.append(run_id)
        return run_id

    async def runs_to_grade(ch: Any, org: str, ns: str, **_: Any) -> list[Any]:
        return [dict(held)]

    async def readable(org: str, namespace: str, namespaces: list[str]) -> list[str]:
        return [namespace]

    async def existing_run_ids(ch: Any, org: str, pairs: list[Any]) -> set[Any]:
        looked_up.append(list(pairs))
        return set(pairs)  # the ledger holds a row under every id it is asked for

    async def not_an_admin(org: str, namespace: str, role: Any) -> bool:
        return False

    def no_read() -> Any:
        raise AssertionError("the ledger was read for a request-shaped id")

    scope = {"org": ORG, "namespace": "team"}
    monkeypatch.setattr(run, "get_client", lambda: None)
    monkeypatch.setattr(runs_store, "fetch_run", fetch_run)
    monkeypatch.setattr(runs_store, "runs_to_grade", runs_to_grade)
    monkeypatch.setattr(runs_store, "existing_run_ids", existing_run_ids)
    monkeypatch.setattr(run, "_open_run", open_run)
    monkeypatch.setattr(run, "readable_namespaces", readable)
    # run.begin remaps the id to the caller's own, and the same one on a retry.
    begin = RunBeginInput(**scope, agent="a", goal="forged", run_id=request_id)
    assert await run.handle_run_begin(begin) == await run.handle_run_begin(begin)
    assert len(set(opened)) == 1 and not is_curator_run_id(opened[0])
    # run.complete answers as for a missing run, with the row there.
    with pytest.raises(NotFoundError):
        await run.handle_run_complete(
            RunCompleteInput(**scope, run_id=request_id, status="completed")
        )
    # run.grade takes no such row, by its id or by its session.
    graded = RunGradeInput(**scope, run_id=request_id, grade="pass")
    assert await run._runs_to_grade(None, graded) == []
    # Of the pairs a reader outside the ledger names, the request's is never held.
    asked = {("team", request_id), ("team", "r1")}
    assert await run.existing_run_ids(ORG, asked) == {("team", "r1")}
    assert looked_up == [[("team", "r1")]]
    # run.get and run.reliance answer `found: false` before any read of the ledger.
    monkeypatch.setattr(run, "get_client", no_read)
    assert (await run.handle_run_get(RunGetInput(**scope, run_id=request_id))).found is False
    reliance = await run.handle_run_reliance(RunRelianceInput(**scope, run_id=request_id))
    assert reliance.found is False
    # A reader outside the ledger that names a run is told the same, before any read.
    assert await run.run_exists(ORG, "team", request_id) is False
    # run.retract_credit answers a caller who is no admin as for a missing run.
    monkeypatch.setattr(authz, "row_reach", not_an_admin)
    with pytest.raises(NotFoundError):
        await run.handle_run_retract_credit(RunRetractCreditInput(**scope, run_id=request_id))


def test_the_queued_age_is_the_tick_plus_the_supervisors_bound() -> None:
    """The constant is derived from the worker's registry row: a tick or a deadline
    changed there without it would expire requests a tick was still to reach, or keep
    one `queued` after every tick that could take it has ended."""
    (tick,) = [w.cadence_seconds() for w in registry._WORKERS if w.name == worker.WORKER]
    deadline = registry.pass_deadline_seconds(worker.WORKER)
    assert deadline == registry.DEADLINE_CAP_SECONDS
    assert codes.REQUEST_QUEUED_SECONDS == tick + deadline == 1200
    # A request taken at the last second a tick may start one still closes in the tick.
    assert codes.TICK_START_SECONDS + codes.PASS_SECONDS < deadline


@pytest.mark.asyncio
async def test_a_step_that_raises_closes_the_request_abandoned_and_the_tick_goes_on(
    world: _World, step: _Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row left active after a failed step would read `running` for four minutes
    and block the namespace's next request; a raised error would leave the requests and
    the passes after it unserved."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": noted.append((what, str(e)))
    )
    world.modes = {"broken": "assist", "fine": "assist"}
    for name in world.modes:
        await _file(world, name, 1, 2)

    def fail(namespace: str) -> None:
        if namespace == "broken" and len(step.calls) == 1:
            raise RuntimeError("the opinion rows could not be read")

    step.before = fail
    done = await worker.run_pass()
    assert (done["requests"], done["failed"], done["passes"]) == (1, 1, 2)
    assert noted == [("request", "the opinion rows could not be read")]
    (broken,) = world.ledger.requests("broken")
    assert (broken["status"], broken["metadata"]["outcome"]) == ("failed", "abandoned")
    assert (broken["metadata"]["opinions"], broken["metadata"]["taken_s"]) == ([], NOW)
    (fine,) = world.ledger.requests("fine")
    assert (fine["status"], fine["metadata"]["outcome"]) == ("completed", "done")
    assert len(fine["metadata"]["opinions"]) == 2


@pytest.mark.asyncio
async def test_an_erasure_since_the_request_was_filed_closes_it_with_no_opinion(
    world: _World, step: _Step
) -> None:
    """An erasure that reached the namespace may have deleted a proposal the request
    names: an opinion stored after it would keep the id and hash prefix of erased
    content in a row every later status reads."""
    world.modes = {"team": "assist"}
    _passed(world, "team")
    world.erasing = {"team"}
    await _file(world, "team", 1, 2)
    assert (await worker.run_pass())["requests"] == 1
    (row,) = world.ledger.requests("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "done")
    assert (row["metadata"]["opinions"], row["metadata"]["unanswered"]) == ([], [])
    assert (row["metadata"]["asked"], row["metadata"]["llm_calls"]) == (2, 2)


@pytest.mark.asyncio
async def test_the_worker_reads_requests_two_hundred_namespaces_a_statement(
    world: _World, step: _Step
) -> None:
    """One statement a namespace would be thousands of reads a tick on a deployment
    with many namespaces, and one statement for all would bind them in one parameter."""
    world.modes = {f"n{i:03d}": "findings" for i in range(450)}
    for name in world.modes:
        _passed(world, name)
    await worker.run_pass()
    assert [(len(names), each) for names, _, each in world.ledger.request_reads] == [
        (200, codes.REQUEST_ROWS_A_TICK),
        (200, codes.REQUEST_ROWS_A_TICK),
        (50, codes.REQUEST_ROWS_A_TICK),
    ]


@pytest.mark.asyncio
async def test_a_tick_reads_the_requests_of_the_last_day_alone(world: _World, step: _Step) -> None:
    """The ledger keeps every request ever filed: a tick that read the whole range of
    each namespace would read more at every tick, in thousands of namespaces, to find
    the one request that waits."""
    assert codes.REQUEST_TICK_BACK_SECONDS == DAY > codes.REQUEST_QUEUED_SECONDS
    world.modes = {"team": "assist", "idle": "assist"}
    for name in world.modes:
        _passed(world, name)
    # One no tick reached for more than a day, and one filed now.
    stale = await _file(world, "idle", 1, age_s=DAY + 1)
    await _file(world, "team", 2)
    done = await worker.run_pass()
    assert (done["requests"], done["requests_closed"]) == (1, 0)
    assert step.asked() == [("team", _chosen(2))]
    # The selection, then the read under the lease of the namespace that has one.
    assert world.ledger.request_reads == [
        (["idle", "team"], NOW - DAY, codes.REQUEST_ROWS_A_TICK),
        (["team"], NOW - DAY, codes.REQUEST_ROWS_A_TICK),
    ]
    # The row the tick did not read stays as filed, and reads as a closed one would.
    (row,) = world.ledger.requests("idle")
    assert (row["run_id"], row["status"]) == (stale["run_id"], "active")
    assert _state(world, row) == "expired"


@pytest.mark.asyncio
async def test_the_pass_row_holds_no_report_id_or_text(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every viewer of the namespace reads the pass row, and it outlives the report: a
    report's id, a word of it, its source id or its draft key in the row would show a
    reporter's question to people the report is not served to, and keep it after the
    reporter's erasure."""
    from server.knowledge.app.report_questions import ReportQuestion
    from server.memory.app import curator_questions

    reports = [
        ReportQuestion(f"REPORT-ID-{n}", f"REPORT-WORDS-{n} how do refunds work", datetime.now(UTC))
        for n in range(codes.REPORT_QUESTIONS_A_PASS)
    ]
    asked = [curator_questions.of_report(report) for report in reports]

    async def walk(org: str, namespace: str, began: float) -> curator_questions.Walk:
        # A walk that found every report draftable, and a draft step that decided each.
        walked = curator_questions.Walk(
            decided=[(question.hash, codes.QUESTION_DRAFTABLE) for question in asked],
            draftable=[(question, []) for question in asked],
        )
        for question in asked[:5]:
            walked.record(question.hash, codes.QUESTION_DRAFTED, "f" * 12)
        walked.record(asked[5].hash, codes.QUESTION_REPORT_CLOSED)
        walked.record(asked[6].hash, codes.QUESTION_SENSITIVE_REPORT)
        return walked

    async def run_step(org: str, namespace: str, began: float) -> Any:
        return curator_opinions.ModelWork()

    monkeypatch.setattr(worker.curator_questions, "walk", walk)
    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    world.modes = {"team": "assist"}
    assert (await worker.run_pass())["passes"] == 1
    (row,) = world.ledger.passes("team")

    stored = row["metadata"]["questions"]
    assert stored["counts"] == {
        "draftable": 3,
        "drafted": 5,
        "report_closed": 1,
        "sensitive_report": 1,
    }
    assert list(stored["by_hash"]) == [question.hash for question in asked]
    assert set(stored) == {"counts", "by_hash", "shown"}
    text = json.dumps(row["metadata"])
    assert "REPORT-" not in text and "report:" not in text and "curator/report" not in text
    for question in asked:
        assert question.key.rsplit("/", 1)[-1] not in text
    # The codes of a report are served with their titles, as every other code is.
    served = curator_status._last_pass(
        {**row, "started_at": run.UNIX_EPOCH, "metadata": run._dumps(row["metadata"])}
    ).model_dump()["questions"]
    titles = {question["code"]: (question["title"], question["count"]) for question in served}
    assert titles["sensitive_report"] == ("The report's text reads as sensitive", 1)
    assert titles["report_closed"] == ("The report is no longer open", 1)


@pytest.mark.asyncio
async def test_the_pass_row_counts_the_correction_step_in_codes_only(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an `assist` pass does not store the correction step's count per code,
    when a `findings` pass runs the step, when a pass an erasure reached keeps the
    counts, when a step that raised loses the pass's row, or when the status serves a
    code without its title."""
    from server.memory.app import curator_corrections

    stepped: list[tuple[str, int]] = []
    counted = {"prepared": 1, "waiting": 3, "target_changed": 1}

    async def run_step(org: str, namespace: str, began: float) -> Any:
        return curator_opinions.ModelWork()

    async def corrected(
        org: str, namespace: str, began: float, started_s: int, work: Any
    ) -> curator_corrections.CorrectionWork:
        stepped.append((namespace, started_s))
        if namespace == "raising":
            raise RuntimeError("the reports were not read")
        return curator_corrections.CorrectionWork(dict(counted))

    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    monkeypatch.setattr(curator_corrections, "run_step", corrected)
    world.modes = {"team": "assist", "counted": "findings", "erased": "assist", "raising": "assist"}
    world.erasing = {"erased"}
    done = await worker.run_pass()
    assert (done["passes"], done["failed"]) == (4, 0)
    rows = {name: world.ledger.passes(name)[0] for name in world.modes}

    assert rows["team"]["metadata"]["corrections"] == {"counts": counted}
    for name in ("counted", "erased", "raising"):
        assert "corrections" not in rows[name]["metadata"], name
    assert rows["raising"]["metadata"]["outcome"] == "ok"
    assert sorted(name for name, _ in stepped) == ["erased", "raising", "team"]
    # The step is given the second the pass row was opened at: its corrections name it.
    assert all(started_s > 0 for _, started_s in stepped)
    served = curator_status._last_pass(
        {
            **rows["team"],
            "started_at": run.UNIX_EPOCH,
            "metadata": run._dumps(rows["team"]["metadata"]),
        }
    ).model_dump()["corrections"]
    assert served == [
        {"code": "prepared", "title": "A correction was prepared", "count": 1},
        {"code": "waiting", "title": codes.CORRECTION_TITLES["waiting"], "count": 3},
        {"code": "target_changed", "title": "target_changed", "count": 1},
    ]
