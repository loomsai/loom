"""memory.definitions.disputes: each claim's writer and source, and the open correction
requests on it that the caller may read. The requests are read by the report plane's own
reader and statement, run on clickhouse-local over the production table."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.hashing import served_content_sha256
from server.knowledge.app import record_writes
from server.knowledge.app import reports as reports_app
from server.knowledge.app.people import PersonUnresolved
from server.knowledge.store import reports as reports_store
from server.memory.api.models_lifecycle import DefinitionClaimReport
from server.memory.app import definition_disputes as disputes
from server.observability import degradations
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_definition_disputes import NINETY, NOW, THIRTY, _head, _put, _read
from tests.unit.test_definition_disputes import namespace as namespace

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

A, B = "definition/a", "definition/b"
HASH_A, HASH_B = served_content_sha256(THIRTY), served_content_sha256(NINETY)
OLD = "0" * 64
FILED = datetime(2026, 9, 20)
WORDS = "The window is 28 days."


class _Reports:
    """loom.knowledge_reports as the rows a test filed, and each statement sent to it."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.statements: list[str] = []
        self.claims: list[list[str]] = []
        self.fails = False

    def file(self, report_id: str, **over: Any) -> None:
        """One version of a report on claim `definition/a` at its current text, filed by
        alice; `over` changes any column."""
        row: dict[str, Any] = {
            "org": "o",
            "namespace": "n",
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "report_id": report_id,
            "version": 1,
            "kind": "incorrect",
            "state": "open",
            "target_kind": "memory",
            "target_key": A,
            "target_version": 1,
            "target_sha256": HASH_A,
            "problem": WORDS,
            "reporter": "alice",
            "created_at": str(FILED),
            "updated_at": str(FILED),
        }
        row.update(over)
        self.rows.append({k: str(v) if isinstance(v, datetime) else v for k, v in row.items()})

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.statements.append(sql)
        self.claims.append(sorted(key for key, _ in (params or {})["claims"]))
        if self.fails:
            raise RuntimeError("the report table is unreachable")
        # One insert per row: each is its own part, so FINAL picks a report's version.
        inserts = [
            f"INSERT INTO loom.knowledge_reports ({', '.join(r)})"
            f" SELECT {', '.join(r)} FROM format(JSONEachRow, $${json.dumps(r)}$$)"
            for r in self.rows
        ]
        return await LocalCH(ddl("knowledge_reports"), *inserts).query_all(sql, params)


@pytest.fixture
def reports(namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> _Reports:
    """A namespace whose two definitions of one name differ, read by an administrator,
    with the report plane's reader and statement over the rows a test files."""
    _put(namespace, (A, THIRTY), (B, NINETY))
    table = _Reports()
    monkeypatch.setattr(disputes, "open_requests_on_claims", reports_app.open_requests_on_claims)
    monkeypatch.setattr(reports_store, "_default_client", lambda: table)

    async def same(org: str, subject: str) -> str:
        return subject

    async def no_grant(org: str, ns: str, subject: str) -> None:
        """The namespace holds no grant row, so the token's claim decides its role."""

    monkeypatch.setattr(record_writes, "folded_person", same)
    monkeypatch.setattr("server.auth.authz.grant_role_for", no_grant)
    _as(monkeypatch, "maria", Role.ADMIN)
    return table


def _as(monkeypatch: pytest.MonkeyPatch, subject: str, role: Role = Role.VIEWER) -> None:
    auth = AuthInfo(
        subject=subject, org="o", namespaces=("n",), roles=(role,), is_service_account=False
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


def _listed(out: Any, key: str = A) -> list[str]:
    (dispute,) = out.disputes
    (claim,) = [c for c in dispute.claims if c.memory_key == key]
    return [r.report_id for r in claim.reports]


def _flags(out: Any) -> list[bool]:
    return [c.reports_incomplete for d in out.disputes for c in d.claims]


def _without_requests(out: Any) -> dict[str, Any]:
    """The answer without what a request adds to it."""
    dumped: dict[str, Any] = out.model_dump(mode="json")
    dumped.pop("reports_unread")
    for dispute in dumped["disputes"]:
        for claim in dispute["claims"]:
            del claim["reports"], claim["reports_incomplete"]
    return dumped


async def test_a_claim_serves_its_writer_class_and_source(namespace: dict[str, Any]) -> None:
    namespace["heads"][A] = _head(
        A, THIRTY, version=4, actor="human:ana", source_class="user", source_resource_id="doc-7"
    )
    namespace["heads"][B] = _head(B, NINETY, actor="process:sync", source_class="imported")
    claim = disputes.head_claim(namespace["heads"][A], NOW)
    assert claim is not None
    assert (claim.actor, claim.source_class, claim.source_resource_id) == (
        "human:ana",
        "user",
        "doc-7",
    )
    (dispute,) = (await _read()).disputes
    assert [(c.version, c.actor, c.source_class, c.source_resource_id) for c in dispute.claims] == [
        (4, "human:ana", "user", "doc-7"),
        (1, "process:sync", "imported", ""),
    ]


async def test_a_maintainer_is_served_every_open_request_at_the_current_hash(
    reports: _Reports,
) -> None:
    reports.file("r-alice")
    later = FILED + timedelta(hours=1)
    reports.file("r-bob", reporter="bob", kind="outdated", state="taken", updated_at=later)
    reports.file(
        "r-carol", reporter="carol", state="needs_evidence", target_key=B, target_sha256=HASH_B
    )
    out = await _read()
    (dispute,) = out.disputes
    a, b = dispute.claims
    # Newest change first.
    assert [(r.report_id, r.kind, r.state) for r in a.reports] == [
        ("r-bob", "outdated", "taken"),
        ("r-alice", "incorrect", "open"),
    ]
    assert a.reports[1].updated_at == FILED
    assert [(r.report_id, r.state) for r in b.reports] == [("r-carol", "needs_evidence")]
    assert _flags(out) == [False, False] and not out.reports_unread
    assert len(reports.statements) == 1
    assert "reporter = {reporter:String}" not in reports.statements[0]


async def test_a_viewer_who_filed_no_report_sees_none_on_a_claim(
    reports: _Reports, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "carol")
    empty = await _read()
    for n in range(25):
        reports.file(f"r-{n:02}", reporter="alice" if n % 2 else "bob")
    out = await _read()
    assert _listed(out) == [] and _listed(out, B) == []
    assert _flags(out) == [False, False] and not out.reports_unread
    # No field, count or flag differs from a namespace that holds no report.
    assert out.model_dump(mode="json") == empty.model_dump(mode="json")
    assert "reporter = {reporter:String}" in reports.statements[-1]


async def test_a_reporter_is_served_their_own_request_and_no_other(
    reports: _Reports, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports.file("r-alice")
    reports.file("r-bob", reporter="bob")
    _as(monkeypatch, "alice", Role.WRITER)
    assert _listed(await _read()) == ["r-alice"]
    _as(monkeypatch, "bob", Role.WRITER)
    assert _listed(await _read()) == ["r-bob"]

    # The statement's filter is held again on its rows: one that answers another
    # person's report serves it to no one but a maintainer.
    async def everyone(*args: Any, reporter: str | None, **kwargs: Any) -> Any:
        return await reports_store_read(*args, reporter=None, **kwargs)

    reports_store_read = reports_store.open_on_memory_claims
    monkeypatch.setattr(reports_store, "open_on_memory_claims", everyone)
    assert _listed(await _read()) == ["r-bob"]


async def test_a_request_against_an_older_text_is_not_listed(reports: _Reports) -> None:
    reports.file("r-old", target_sha256=OLD)
    reports.file("r-now")
    assert _listed(await _read()) == ["r-now"]


async def test_a_request_on_another_identitys_row_of_the_same_key_is_not_listed(
    reports: _Reports,
) -> None:
    reports.file("r-agent", agent="planner")
    reports.file("r-user", user_id="u-1")
    reports.file("r-session", session_id="s-1")
    reports.file("r-document", target_kind="document")
    reports.file("r-wide")
    assert _listed(await _read()) == ["r-wide"]


async def test_a_resolved_or_dismissed_request_is_not_listed(reports: _Reports) -> None:
    reports.file("r-resolved", state="resolved")
    reports.file("r-dismissed", state="dismissed")
    # Filed open, then resolved: the report's latest version decides.
    reports.file("r-closed-later")
    reports.file("r-closed-later", version=2, state="resolved")
    reports.file("r-open")
    out = await _read()
    assert _listed(out) == ["r-open"] and _flags(out) == [False, False]


async def test_a_twenty_first_request_marks_the_list_as_cut(reports: _Reports) -> None:
    for n in range(20):
        reports.file(f"r-{n:02}", updated_at=FILED + timedelta(minutes=n))
    reports.file("r-b", target_key=B, target_sha256=HASH_B)
    out = await _read()
    assert len(_listed(out)) == 20 and _flags(out) == [False, False]
    reports.file("r-20", updated_at=FILED + timedelta(minutes=20))
    out = await _read()
    # The twenty newest, and the other claim's list is its own.
    assert _listed(out) == [f"r-{n:02}" for n in range(20, 0, -1)]
    assert _flags(out) == [True, False] and _listed(out, B) == ["r-b"]


async def test_requests_against_an_older_text_take_no_place_among_the_twenty(
    reports: _Reports,
) -> None:
    for n in range(21):
        reports.file(f"r-old-{n:02}", target_sha256=OLD, updated_at=FILED + timedelta(days=1))
    reports.file("r-now-1")
    reports.file("r-now-2")
    out = await _read()
    assert _listed(out) == ["r-now-1", "r-now-2"] and _flags(out) == [False, False]


async def test_requests_change_no_state(reports: _Reports, namespace: dict[str, Any]) -> None:
    _put(namespace, ("definition/c", {"term": "Churn", "body": "Left in 30 days."}))
    _put(namespace, ("definition/d", {"term": "churn", "body": "Left in 90 days."}))
    before = await _read()
    assert len(before.disputes) == 2
    at_d = before.disputes[1].claims[1].content_sha256
    for n in range(22):
        reports.file(f"r-{n:02}", target_key="definition/d", target_sha256=at_d)
    reports.file("r-a")
    after = await _read()
    assert _listed_all(after) == {A: 1, B: 0, "definition/c": 0, "definition/d": 20}
    assert _without_requests(after) == _without_requests(before)


def _listed_all(out: Any) -> dict[str, int]:
    return {c.memory_key: len(c.reports) for d in out.disputes for c in d.claims}


@pytest.mark.parametrize("failure", ["statement", "person", "role"])
async def test_a_failed_request_read_sets_reports_unread_and_serves_the_disputes(
    reports: _Reports, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    served = await _read()
    reports.file("r-alice")
    if failure == "statement":
        reports.fails = True
    elif failure == "role":

        async def unverified(org: str, namespace: str, role: Role) -> None:
            """The grant that decides the caller's role could not be read."""

        monkeypatch.setattr("server.auth.authz.row_reach", unverified)
    else:

        async def unread(org: str, subject: str) -> str:
            raise PersonUnresolved("the directory could not be read")

        monkeypatch.setattr(record_writes, "folded_person", unread)
        _as(monkeypatch, "alice", Role.WRITER)
    out = await _read()
    assert out.reports_unread
    assert _listed_all(out) == {A: 0, B: 0} and _flags(out) == [False, False]
    assert _without_requests(out) == _without_requests(served)
    noted = [n.split(" (")[0] for n in degradations.current()]
    assert noted == ["memory.definitions.disputes: reports_unread"]
    # The role and the person are decided before any statement, so none ran when either
    # is unknown.
    assert len(reports.statements) == (2 if failure == "statement" else 1)


async def test_a_read_that_serves_no_dispute_issues_no_report_statement(
    reports: _Reports, namespace: dict[str, Any]
) -> None:
    reports.file("r-alice")
    del namespace["heads"][B]
    out = await _read()
    assert out.disputes == [] and not out.reports_unread
    assert reports.statements == []
    # A served claim is asked once, whatever number of disputes holds it.
    shared = {**THIRTY, "aliases": ["AU"]}
    _put(namespace, (A, shared), (B, {**NINETY, "aliases": ["AU"]}))
    _put(namespace, ("definition/c", {"term": "au", "body": "Gold."}))
    out = await _read()
    assert len(out.disputes) == 2
    assert reports.claims == [[A, B, "definition/c"]]


async def test_a_request_serves_no_words_and_no_reporter(reports: _Reports) -> None:
    reports.file("r-alice", suggested_correction="Say 28 days.", assignee="maria")
    out = await _read()
    (request,) = out.disputes[0].claims[0].reports
    assert set(DefinitionClaimReport.model_fields) == {"report_id", "kind", "state", "updated_at"}
    assert request.model_dump() == {
        "report_id": "r-alice",
        "kind": "incorrect",
        "state": "open",
        "updated_at": FILED,
    }
    served = out.model_dump_json()
    assert WORDS not in served and "Say 28 days." not in served
    assert "alice" not in served.replace("r-alice", "") and "maria" not in served
