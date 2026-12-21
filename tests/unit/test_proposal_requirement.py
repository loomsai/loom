"""A required regression suite: a publish states the requirement and records every
change that lowers it, and an acceptance of a proposal on a key the suite covers needs
satisfied checks for the exact content accepted. A rejection reads no suite, and checks
that cannot be read fail the acceptance instead of letting it through."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances
from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError, OverloadedError
from server.core.hashing import sha256_value
from server.core.paths import MIGRATIONS_DIR
from server.identity.app.reviewers import Reviewer
from server.knowledge.api.models_suites import KnowledgeSuitesPublishInput
from server.knowledge.app import suite_checks
from server.knowledge.app import suites as suites_app
from server.knowledge.app.suite_drafts import DRAFTS_MIGRATION
from server.knowledge.store import suites as suites_store
from server.memory.app import proposals as p
from server.memory.domain import proposal_policy as pp
from server.memory.domain import proposal_triage as triage
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as
from tests.unit.proposal_history import no_text_history
from tests.unit.test_knowledge_suites import _FLEET_AT, ADMIN, _case, _Suites
from tests.unit.test_knowledge_suites import stored as stored  # the fixture
from tests.unit.test_proposal_decide import _Bench, _id, _row
from tests.unit.test_proposal_decide import bench as bench  # the fixture

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_KEY = "billing/refunds"
# A reviewer independent of the proposer `process:author`, and the proposer itself.
_T, _AUTHOR = Reviewer(frozenset({"t"})), Reviewer(frozenset({"author"}))
_TEXT = "Refunds take thirty days"


def _accept_refusal(row: Any, reviewer: Reviewer, sent: str, checks: Any) -> str:
    """The code that leaves `row` pending when `reviewer`, an administrator, accepts it."""
    code, _ = p._refusal(row, "accept", p.Decider(reviewer=reviewer, admin=True), sent, checks)
    return code


# What a refusal for drifted cases tells the reviewer to do, for the suite `finance`.
_REPIN = (
    "the pinned evidence changed or is gone. Pin the current evidence on the Regression "
    "suites page (Pin current evidence), or run `loom suites show finance --namespace "
    "<namespace> --out suite.json`, then `loom suites publish suite.json --namespace "
    "<namespace> --repin --apply`; for evidence that is gone, remove its pin or its case "
    "from suite.json first"
)


def _checks(state: str = "satisfied", *, required: bool = True, **counts: int) -> Any:
    """The checks of one content under the suite `finance` at revision 5."""
    of = {"passed": 0, "failed": 0, "unavailable": 0, "drifted": 0, **counts}
    return suite_checks.Checks(suite="finance", revision=5, state=state, required=required, **of)  # type: ignore[arg-type]


# --- the accept -----------------------------------------------------------------------


class _Seen:
    """A client that keeps the SQL of every statement it passes on."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.sql: list[str] = []

    def __getattr__(self, name: str) -> Any:
        inner = getattr(self._ch, name)
        if name not in ("query_all", "query_one", "execute"):
            return inner

        async def call(sql: str, *args: Any, **kwargs: Any) -> Any:
            self.sql.append(sql)
            return await inner(sql, *args, **kwargs)

        return call

    def suite_reads(self) -> list[str]:
        return [sql for sql in self.sql if "loom.knowledge_suite" in sql]


@needs_clickhouse
async def test_a_reject_reads_no_checks(bench: _Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a rejection, a reviewer's or the owner policy's own, reads a suite
    table. An acceptance through the same client does read one."""
    seen = _Seen(bench.ch)
    bench.ch = seen  # type: ignore[assignment]
    await bench.seed(
        _row(1, "by_hand", "one"), _row(2, "by_policy", "two"), _row(3, "accepted", "three")
    )
    [rejected] = await bench.decide("reject", {"by_hand": sha256_value("one")})
    assert rejected.decided and rejected.status == "rejected"

    policy = pp.ProposalPolicy(mode="auto", min_passes=1, max_fails=0, reject_after_fails=1)

    async def _policy(*_a: Any, **_k: Any) -> pp.ProposalPolicy:
        return policy

    async def _one_fail(*_a: Any, **_k: Any) -> dict[str, p.GradedCounts]:
        return {"by_policy": p.GradedCounts(fails=1)}

    monkeypatch.setattr(p, "policy_for", _policy)
    monkeypatch.setattr(p, "graded_counts", _one_fail)
    no_text_history(monkeypatch)
    assert [key for key, *_ in await p.apply_policy("o", "n", ["by_policy"], ch=seen)] == [
        "by_policy"
    ]
    assert seen.suite_reads() == []

    [accepted] = await bench.decide("accept", {"accepted": sha256_value("three")})
    assert accepted.decided and len(seen.suite_reads()) == 1


@needs_clickhouse
async def test_an_unreadable_checks_read_fails_the_accept(bench: _Bench) -> None:
    """Fails when an acceptance goes through, or is answered as a refusal of its key,
    while the suites cannot be read."""
    before = await bench.landed()
    await bench.seed(_row(1, _KEY, _TEXT))
    table = {**before, (_KEY, _id(1)): ("proposed", 1)}
    await bench.ch.execute("DROP TABLE loom.knowledge_suites")
    with pytest.raises(Exception, match="knowledge_suites"):
        await bench.decide("accept", {_KEY: sha256_value(_TEXT)})
    assert await bench.table() == table
    assert [len(a) for a in bench.audits] == [1] and bench.mirrored == ["sentinel"]


async def test_the_accept_reads_checks_sequentially(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the read of the suites, of their pins or of their result sets runs
    outside `sequential_reads()`: a replica behind another's failing set would accept."""
    seen: dict[str, bool] = {}

    async def _selections(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        seen["suites"] = sequential_reads_active()
        return [
            {
                "suite": "finance",
                "revision": 5,
                "required": 1,
                "memory_keys": [_KEY],
                "memory_key_prefixes": [],
            }
        ]

    async def _counts(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        seen["results"] = sequential_reads_active()
        return []

    async def _pinned(*_a: Any, **_k: Any) -> dict[str, list[str]]:
        seen["pins"] = sequential_reads_active()
        return {}

    monkeypatch.setattr(suite_checks.suite_stores.suites_repo, "selections", _selections)
    monkeypatch.setattr(suite_checks.suite_stores.suites_repo, "pinned_cases", _pinned)
    monkeypatch.setattr(suite_checks.suite_stores.suite_results, "newest_counts", _counts)
    picked = {_KEY: SimpleNamespace(value=_TEXT), "gone": p._undecided("gone", triage.CHANGED)}
    # The listing's read is not: the spies tell the two apart.
    await suite_checks.for_keys("o", "n", [(_KEY, sha256_value(_TEXT))])
    assert seen == {"suites": False, "pins": False, "results": False}
    out = await p._required_checks("o", "n", picked, "accept", ch=None)
    assert seen == {"suites": True, "pins": True, "results": True}
    assert not sequential_reads_active()
    assert out == {_KEY: _checks("missing")}


@pytest.mark.parametrize(
    ("checks", "said"),
    [
        (_checks("failed", passed=2, failed=1), "1 case failed for this content"),
        (_checks("failed", failed=2, unavailable=1), "2 cases failed for this content"),
        (_checks("missing"), "no results for this content"),
        (_checks("missing", passed=2, unavailable=1), "1 case could not run for this content"),
        (_checks("missing", unavailable=3), "3 cases could not run for this content"),
        (_checks("outdated"), "its results are for other content or an earlier revision"),
        (_checks("missing", passed=2, drifted=1), f"1 case drifted: {_REPIN}"),
        # drift is named first: the next refusal names what still needs results
        (_checks("missing", passed=1, unavailable=1, drifted=2), f"2 cases drifted: {_REPIN}"),
        # with no set at the revision, or only sets for other content or an earlier
        # revision, too: a run before the re-pin would be spent on a revision it replaces
        (_checks("missing", drifted=1), f"1 case drifted: {_REPIN}"),
        (_checks("outdated", drifted=2), f"2 cases drifted: {_REPIN}"),
        (_checks("failed", failed=1, drifted=1), "1 case failed for this content"),
    ],
)
def test_each_state_has_its_refusal_text(checks: Any, said: str) -> None:
    """Fails when a state that is not `satisfied` under a required suite accepts, or when
    `missing` does not tell a set with a case that could not run or a drifted case from
    no set."""
    row = SimpleNamespace(
        memory_id=_id(1), actor="process:author", value=_TEXT, value_truncated=False
    )
    sent = sha256_value(_TEXT)
    assert _accept_refusal(row, _T, sent, checks) == triage.CHECKS_REQUIRED
    result = p._undecided(_KEY, triage.CHECKS_REQUIRED, row, checks)
    assert result.reason == f"suite finance (revision 5) is required: {said}"
    assert (result.decided, result.code, result.memory_id) == (False, "checks_required", _id(1))


def test_checks_refuse_last_and_only_when_required() -> None:
    """Fails when satisfied checks accept what another rule refuses, or when checks that
    are not required, or no checks, refuse."""
    row = SimpleNamespace(actor="process:author", value=_TEXT, value_truncated=False)
    sent = sha256_value(_TEXT)
    for allowed in (None, _checks("satisfied", passed=3), _checks("failed", required=False)):
        assert _accept_refusal(row, _T, sent, allowed) == ""
    held = _checks("failed", failed=1)
    passed = _checks("satisfied", passed=3)
    for checks in (held, passed):
        # The proposer, an unknown proposer and a stale hash are refused under either.
        assert _accept_refusal(row, _AUTHOR, sent, checks) == triage.NOT_INDEPENDENT
        nobody = SimpleNamespace(actor="", value=_TEXT, value_truncated=False)
        assert _accept_refusal(nobody, _T, sent, checks) == triage.PROPOSER_UNKNOWN
        assert _accept_refusal(row, _T, sha256_value("old"), checks) == triage.CHANGED
    # A rejection is never held by a suite.
    assert p._refusal(row, "reject", p.Decider(admin=True), None, held) == ("", "")


@needs_clickhouse
async def test_an_accept_records_the_checks_it_read(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the audit row of an accepted key a suite covers lacks the suite, its
    revision and the state, or a key no suite covers gains one."""

    async def _for_keys(*_a: Any, **_k: Any) -> dict[tuple[str, str], Any]:
        return {(_KEY, sha256_value(_TEXT)): _checks("satisfied", passed=3)}

    monkeypatch.setattr(p.suite_checks, "for_keys", _for_keys)
    await bench.seed(_row(1, _KEY, _TEXT), _row(2, "plain", "other"))
    out = await bench.decide("accept", {_KEY: sha256_value(_TEXT), "plain": sha256_value("other")})
    assert [r.decided for r in out] == [True, True]
    [rows] = bench.audits
    by_key = {row["memory_key"]: row for row in rows}
    assert by_key[_KEY]["checks"] == {"suite": "finance", "revision": 5, "state": "satisfied"}
    assert "checks" not in by_key["plain"]


# --- the heads statement --------------------------------------------------------------

_COLUMNS = (
    "org, namespace, suite, revision, memory_keys, memory_key_prefixes, case_ids, "
    "case_kinds, cases, written_by, written_at"
)


def _revision(suite: str, revision: int, required: int | None) -> str:
    """One revision; `required` None is a row a build without the column wrote, which
    names no value for it."""
    named, value = ("", "") if required is None else (", required", f", {required}")
    return (
        f"INSERT INTO loom.knowledge_suites ({_COLUMNS}{named}) VALUES "
        f"('o', 'ns', '{suite}', {revision}, ['k/{suite}'], [], ['c'], ['expect'], '[]', "
        f"'human:lead', '2026-10-21 10:00:00.000'{value})"
    )


@needs_clickhouse
def test_a_row_an_older_build_wrote_keeps_the_requirement() -> None:
    """Fails when a revision that states no requirement reads as not required after a
    required one, when a suite no revision states one for reads as required, or when a
    read of a named revision answers a requirement stated after it."""
    local = LocalCH(
        ddl("knowledge_suites"),
        # Required at 1, then a revision from a build without the column.
        _revision("kept", 1, 1),
        _revision("kept", 2, None),
        # Never stated: only revisions from a build without the column.
        _revision("never", 1, None),
        _revision("never", 2, None),
        # Turned off at 3 after the older build's revision.
        _revision("off", 1, 1),
        _revision("off", 2, None),
        _revision("off", 3, 0),
        # Turned on at 2.
        _revision("on", 1, 0),
        _revision("on", 2, 1),
    )
    want = {"kept": (2, 1), "never": (2, 0), "off": (3, 0), "on": (2, 1)}
    for read in (suites_store.heads, suites_store.selections, suites_store.heads_with_ids):
        rows = asyncio.run(read("o", "ns", ch=local))  # type: ignore[arg-type]
        assert {r["suite"]: (r["revision"], r["required"]) for r in rows} == want, read.__name__

    def at(suite: str, revision: int = 0) -> tuple[int, int] | None:
        row = asyncio.run(suites_store.head("o", "ns", suite, revision, ch=local))  # type: ignore[arg-type]
        return None if row is None else (row["revision"], row["required"])

    assert {suite: at(suite) for suite in want} == want
    assert (at("off", 1), at("off", 2), at("off", 3)) == ((1, 1), (2, 1), (3, 0))
    assert (at("on", 1), at("on", 2)) == ((1, 0), (2, 1))
    assert at("never", 1) == (1, 0)
    assert at("kept", 3) is None and at("absent") is None


# --- the publish ----------------------------------------------------------------------


def _publish(
    expected: int,
    *,
    required: bool | None = None,
    keys: tuple[str, ...] = ("billing/refunds", "billing/fees"),
    prefixes: tuple[str, ...] = ("billing/plans/",),
    cases: tuple[str, ...] = ("refund-window", "fee-waiver"),
) -> Any:
    body = KnowledgeSuitesPublishInput(
        org="o",
        namespace="ns",
        suite="billing",
        expected_revision=expected,
        memory_keys=list(keys),
        memory_key_prefixes=list(prefixes),
        cases=[_case(case_id) for case_id in cases],
        required=required,
    )
    with acting_as(ADMIN):
        return asyncio.run(suites_app.handle_knowledge_suites_publish(body))


@pytest.fixture
def audited(stored: _Suites, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The requirement rows a publish wrote, each with the revisions stored when it was
    written."""
    rows: list[dict[str, Any]] = []

    async def _emit(event: str, *, subject: dict[str, Any], **who: Any) -> str:
        assert event == "knowledge.suites.requirement"
        assert (who["org"], who["namespace"], who["actor"]) == ("o", "ns", "human:lead@example.com")
        rows.append({**subject, "stored": len(stored.rows)})
        return "hash"

    monkeypatch.setattr(suites_app.audit, "emit_strict", _emit)
    return rows


def test_lowering_a_requirement_writes_its_audit_row_first(
    stored: _Suites, audited: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when turning the requirement off, or taking a key, a prefix or a case out of
    a required suite, leaves no `knowledge.suites.requirement` row, when the row follows
    the revision, or when the revision is written though the row was not."""

    def row(before: int, was: bool, now: bool, **removed: Any) -> dict[str, Any]:
        return {
            "suite": "billing",
            "revision_before": before,
            "revision": before + 1,
            "required_before": was,
            "required": now,
            "keys_removed": [],
            "prefixes_removed": [],
            "addresses_removed": [],
            "address_prefixes_removed": [],
            "cases_removed": 0,
            # Written before its revision: the suite still holds `before` rows.
            "stored": before,
            **removed,
        }

    # Not required: a key leaves with no row. Turning it on writes one.
    assert _publish(0).required is False
    assert _publish(1, keys=("billing/refunds",)).written and audited == []
    assert _publish(2, required=True).required is True
    assert audited == [row(2, False, True)]
    # Required: a key, a prefix and a case each leave with a row; an added key does not.
    assert _publish(3, keys=("billing/refunds",)).written
    assert _publish(4, keys=("billing/refunds",), prefixes=()).written
    assert _publish(5, keys=("billing/refunds",), prefixes=(), cases=("refund-window",)).written
    assert _publish(
        6, keys=("billing/refunds", "billing/tax"), prefixes=(), cases=("refund-window",)
    ).written
    assert audited[1:] == [
        row(3, True, True, keys_removed=["billing/fees"]),
        row(4, True, True, prefixes_removed=["billing/plans/"]),
        row(5, True, True, cases_removed=1),
    ]
    # No case id reaches the row: it names keys and prefixes and counts cases.
    assert "fee-waiver" not in str(audited)

    # The row that cannot be written: the publish fails and the suite is as it was.
    async def _down(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("the audit log did not answer")

    monkeypatch.setattr(suites_app.audit, "emit_strict", _down)
    held = [dict(r) for r in stored.rows]
    assert len(held) == 7
    with pytest.raises(BackendUnavailableError):
        _publish(
            7,
            required=False,
            keys=("billing/refunds", "billing/tax"),
            prefixes=(),
            cases=("refund-window",),
        )
    assert stored.rows == held
    # A publish that lowers nothing needs no row, so it lands.
    assert _publish(
        7,
        keys=("billing/refunds", "billing/tax", "billing/vat"),
        prefixes=(),
        cases=("refund-window",),
    ).written


def test_turning_it_off_is_audited(stored: _Suites, audited: list[dict[str, Any]]) -> None:
    assert _publish(0, required=True).required is True
    assert _publish(1, required=False).model_dump() == {
        "written": True,
        "conflict": False,
        "revision": 2,
        "required": False,
    }
    assert [(r["required_before"], r["required"], r["stored"]) for r in audited] == [
        (False, True, 0),
        (True, False, 1),
    ]


def test_omitting_required_keeps_it(stored: _Suites, audited: list[dict[str, Any]]) -> None:
    """Fails when a publish without `required` turns a requirement off or on, when a
    first revision without it is required, or when a revision that states none (one an
    older build wrote) ends the requirement."""
    first = _publish(0)
    assert (first.written, first.required, stored.rows[-1]["required"]) == (True, False, 0)
    assert _publish(1, required=True).required is True
    kept = _publish(2, cases=("refund-window", "fee-waiver", "late-fee"))
    assert (kept.written, kept.required, stored.rows[-1]["required"]) == (True, True, 1)
    # A publish of the current document, with or without the field, writes nothing.
    again = _publish(3, cases=("refund-window", "fee-waiver", "late-fee"))
    stated = _publish(3, required=True, cases=("refund-window", "fee-waiver", "late-fee"))
    assert [(a.written, a.revision, a.required) for a in (again, stated)] == [(False, 3, True)] * 2
    # A revision from a build without the column states nothing.
    stored.rows.append({**stored.rows[-1], "revision": 4, "required": -1})
    after = _publish(4, cases=("refund-window", "fee-waiver"))
    assert (after.written, after.required, stored.rows[-1]["required"]) == (True, True, 1)
    # A stale publish answers the requirement in force and writes nothing.
    stale = _publish(1, required=False, cases=("refund-window",))
    assert (stale.conflict, stale.revision, stale.required) == (True, 5, True)
    assert len(audited) == 2  # turned on at 2, one case removed at 5


@pytest.mark.parametrize("fleet", ["unread", "empty", "one below"])
def test_requiring_waits_for_the_fleet(
    stored: _Suites, audited: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, fleet: str
) -> None:
    """Fails when `required=true` is taken while a live replica is below the migration,
    which accepts a proposal without reading a suite, or when a publish that requires
    nothing waits for it."""

    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments is True
        if fleet == "unread":
            raise RuntimeError("ClickHouse did not answer")
        if fleet == "empty":
            return []
        at = suites_app.REQUIRED_MIGRATION
        return [{"schema_version": at}, {"schema_version": at - 1}]

    monkeypatch.setattr(suites_app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    with pytest.raises(OverloadedError) as refused:
        _publish(0, required=True)
    assert refused.value.extra["retry_after_s"] == 30
    assert stored.rows == [] and audited == []
    if fleet == "one below":
        # The replica below the requirement serves suites: these publishes land.
        assert _publish(0).written and _publish(1, required=False, cases=("refund-window",)).written


def test_a_fleet_at_the_migration_takes_the_requirement(
    stored: _Suites, audited: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return [{"schema_version": suites_app.REQUIRED_MIGRATION}]

    monkeypatch.setattr(suites_app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    assert _publish(0, required=True).required is True and len(audited) == 1


def test_the_required_migration_constant_names_the_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    name = f"{suites_app.REQUIRED_MIGRATION:03d}_knowledge_suite_required.sql"
    assert (MIGRATIONS_DIR / name).exists()
    # a build that serves suites, results and drafts and not the requirement is below it
    assert suites_app.REQUIRED_MIGRATION > DRAFTS_MIGRATION > suites_app.SUITES_MIGRATION


def test_the_requirement_event_is_documented() -> None:
    page = Path(__file__).resolve().parents[2] / "docs/features/observability/audit.md"
    assert f"`{suites_app.REQUIREMENT_EVENT}`" in page.read_text("utf-8")
