"""Knowledge reports: filing one (the reporter from the token, the target read check, the
id a retry repeats), who reads it, the maintainers' actions, the reporter's evidence, the
queue without anyone's words, and the rollout gate."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError

from server.auth import bearer
from server.auth.jwt import AuthInfo
from server.core import grant_cache, idempotency, pg, request_tail
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256, sha256_document_text
from server.identity.domain.read_scope import honours_read_scope
from server.knowledge.api.models_reports import (
    KnowledgeReport,
    KnowledgeReportsEvidenceInput,
    KnowledgeReportsGetInput,
    KnowledgeReportsListInput,
    KnowledgeReportsSubmitInput,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.app import document_reads, record_writes, source_access, source_documents
from server.knowledge.app import reports as reports_app
from server.knowledge.app.people import PersonUnresolved
from server.knowledge.domain import reports as rules
from server.knowledge.domain.reports import ReportPage
from server.knowledge.store import documents, pg_reports
from server.knowledge.store import reports as reports_store
from server.memory.app.handlers import ReadableRow
from server.memory.domain.promotion_source import promotion_source
from server.memory.store import shared as shared_repo
from server.operations.base import Role, grant_rank

_EVERY_REPLICA = reports_app.every_replica_stores_reports
_REQUIRE_FLEET = reports_app.require_fleet

ORG, NS = "o", "ns"


def _auth(subject: str, role: Role = Role.WRITER) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(NS,), roles=(role,), is_service_account=False
    )


class _Store:
    """loom.knowledge_reports as its latest versions."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.inserts: list[dict[str, Any]] = []
        self.fences: list[list[str]] = []
        # References nothing points at; a gap is read only by an admin.
        self.missing: set[str] = set()
        self.marks: list[bool] = []
        # loom.shared by key (a row, or the error its read raises) and the keys read.
        self.shared: dict[str, Any] = {}
        self.shared_reads: list[str] = []
        self.shared_strong: list[bool] = []

    async def latest(self, org: str, namespace: str, report_id: str, **_: Any) -> Any:
        row = self.rows.get(report_id)
        return dict(row) if row else None

    async def latest_many(self, org: str, namespace: str, ids: list[str], **_: Any) -> Any:
        return [dict(self.rows[i]) for i in ids if i in self.rows]

    async def insert_version(self, row: dict[str, Any], **_: Any) -> None:
        self.inserts.append(dict(row))
        current = self.rows.get(row["report_id"])
        if current is None or row["version"] >= current["version"]:
            self.rows[row["report_id"]] = dict(row)

    async def list_reports(
        self,
        org: str,
        namespace: str,
        *,
        target_kind: str = "",
        target_key: str = "",
        copies: list[str] | None = None,
        limit: int = 50,
        **_: Any,
    ) -> Any:
        """Filtered as the statement filters, `copies` included, then cut to `limit`; a row
        holds every column but `search`, as the statement selects."""
        rows = [r for r in self.rows.values() if not target_key or r["target_key"] == target_key]
        rows = [r for r in rows if not target_kind or r["target_kind"] == target_kind]
        if copies is not None:
            rows = [r for r in rows if r["target_kind"] != "document" or r["target_copy"] in copies]
        page = sorted(rows, key=lambda r: r["updated_at"], reverse=True)[:limit]
        return ReportPage([{c: v for c, v in r.items() if c != "search"} for r in page])

    async def copies_at(self, org: str, namespace: str, target_key: str, **_: Any) -> Any:
        docs = (r for r in self.rows.values() if r["target_kind"] == "document")
        return sorted({r["target_copy"] for r in docs if r["target_key"] == target_key})

    async def fetch_shared(
        self, org: str, namespace: str, memory_key: str, *, strong: bool = False, **_: Any
    ) -> Any:
        self.shared_reads.append(memory_key)
        self.shared_strong.append(strong)
        found = self.shared.get(memory_key)
        if isinstance(found, Exception):
            raise found
        return found


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    s = _Store()
    for name in ("latest", "latest_many", "insert_version", "list_reports", "copies_at"):
        monkeypatch.setattr(reports_store, name, getattr(s, name))
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    monkeypatch.setattr(shared_repo, "fetch_shared", s.fetch_shared)

    @asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(record_writes.leases, "holding", holding)

    @asynccontextmanager
    async def fenced(names: list[str], **_: Any) -> AsyncIterator[Any]:
        s.fences.append(names)
        yield s.marks.append

    monkeypatch.setattr(record_writes.lease_writes, "fenced_many", fenced)

    async def readable(row: dict[str, Any], refs: list[str], *, admin: bool) -> list[str]:
        return [r for r in refs if r not in s.missing and (admin or not r.startswith("gap:"))]

    monkeypatch.setattr(reports_app.report_refs, "readable", readable)

    async def same(org: str, subject: str) -> str:
        return subject

    monkeypatch.setattr(record_writes, "folded_person", same)

    async def no_grant(org: str, namespace: str, subject: str) -> None:
        """The namespace holds no grant row, so a token's claim decides its role: with no
        ClickHouse the read would fail and leave every role below admin undecided."""

    monkeypatch.setattr("server.auth.authz.grant_role_for", no_grant)
    _erasures(monkeypatch, [])
    return s


def _erasures(monkeypatch: pytest.MonkeyPatch, answers: list[bool]) -> list[set[str] | None]:
    """Answer the fence's erasure reads in order (False once they run out); returns the
    people each read asked about."""
    asked: list[set[str] | None] = []

    async def since(org: str, namespace: str, since_s: int, people: set[str] | None) -> bool:
        asked.append(people)
        return answers.pop(0) if answers else False

    monkeypatch.setattr("server.knowledge.app.gaps.erasure_since", since)
    return asked


def _as(monkeypatch: pytest.MonkeyPatch, subject: str, role: Role = Role.WRITER) -> None:
    auth = _auth(subject, role)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


# The doc_id `_target` serves for a document.
DOC_ID = "5f0c8b52-7d4e-4c55-9a51-0d1c2b3a4f5e"


def _target(
    monkeypatch: pytest.MonkeyPatch,
    state: tuple[int, str] | None,
    *,
    status: str = "active",
    requires_review: bool = False,
) -> None:
    """The target reads as `state`; a memory key is found in the row the report names,
    with `status` and `requires_review`, a document as `DOC_ID`."""

    async def now(row: dict[str, Any], *, exact: bool = True, publish: bool = False) -> Any:
        if not row["target_kind"]:
            return reports_app._Target(0, "")
        if state is None:
            return None
        if row["target_kind"] == "document":
            return reports_app._Target(*state, doc_id=DOC_ID)
        identity = (row["agent"], row["user_id"], row["session_id"])
        head = ReadableRow(*state, *identity, status, requires_review, "")
        return reports_app._Target(*state, identity, row=head)

    monkeypatch.setattr(reports_app, "_target_now", now)


def _stored_row(**columns: Any) -> SimpleNamespace:
    """A memory row as the point lookup returns it: served, awaiting no review."""
    return SimpleNamespace(
        **{"status": "active", "requires_review": False, "source_trace": "", **columns}
    )


def _submit(**kw: Any) -> Any:
    body = {
        "org": ORG,
        "namespace": NS,
        "agent": "claude-code",
        "kind": "incorrect",
        "target_kind": "memory",
        "target_key": "pricing/plan",
        "problem": "The plan price changed in March.",
        **kw,
    }
    return asyncio.run(
        reports_app.handle_knowledge_reports_submit(KnowledgeReportsSubmitInput(**body))
    )


def _update(**kw: Any) -> Any:
    return asyncio.run(
        reports_app.handle_knowledge_reports_update(
            KnowledgeReportsUpdateInput(org=ORG, namespace=NS, **kw)
        )
    )


def _get(report_id: str) -> Any:
    return asyncio.run(
        reports_app.handle_knowledge_reports_get(
            KnowledgeReportsGetInput(org=ORG, namespace=NS, report_id=report_id)
        )
    )


def _list(**kw: Any) -> list[Any]:
    return asyncio.run(
        reports_app.handle_knowledge_reports_list(
            KnowledgeReportsListInput(org=ORG, namespace=NS, **kw)
        )
    ).reports


def _known(monkeypatch: pytest.MonkeyPatch, known: set[str]) -> None:
    """The document addresses the caller may know of are those in `known`."""

    async def known_documents(
        org: str, namespace: str, targets: list[tuple[str, str]], **_: Any
    ) -> set[tuple[str, str]]:
        return {t for t in targets if t[0] in known}

    monkeypatch.setattr(document_reads, "known_documents", known_documents)


def test_the_migration_constant_names_the_table_s_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    assert (migrations / f"{reports_app.REPORTS_MIGRATION:03d}_knowledge_reports.sql").exists()


class _Fleet:
    """Live beats as `instances.read_live` reads them: this deployment kind, or every kind."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        return [
            r
            for r in self.rows
            if params.get("all_deployments") or r["deployment"] == params["dep"]
        ]


@pytest.mark.parametrize("deployment", [False, True])
def test_submit_waits_for_an_older_replica_of_the_other_deployment_kind(
    store: _Store, monkeypatch: pytest.MonkeyPatch, deployment: bool
) -> None:
    from server.core import ch, instances
    from server.settings import settings

    at = reports_app.REPORTS_MIGRATION
    fleet = _Fleet(
        [
            {"deployment": int(deployment), "schema_version": at},
            {"deployment": int(not deployment), "schema_version": at - 1},
        ]
    )
    monkeypatch.setattr(settings, "deployment", deployment)
    monkeypatch.setattr(ch, "get_client", lambda: fleet)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": at}])
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", _EVERY_REPLICA)
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    with pytest.raises(OverloadedError):
        _submit()
    assert store.inserts == []
    fleet.rows[1]["schema_version"] = at
    assert _submit().state == "open"


async def test_writes_wait_while_the_fleet_is_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import ch

    monkeypatch.setattr(ch, "get_client", lambda: _Fleet([]))
    assert not await _EVERY_REPLICA()


def test_a_serving_replica_at_schema_version_135_holds_report_writes(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import ch

    # Migration 135 is the newest before the reports table; a replica there has no report
    # erasure step.
    at = reports_app.REPORTS_MIGRATION
    fleet = _Fleet([{"deployment": 0, "schema_version": v} for v in (135, at)])
    monkeypatch.setattr(ch, "get_client", lambda: fleet)
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", _EVERY_REPLICA)
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    with pytest.raises(OverloadedError):
        _submit()
    assert store.inserts == []
    fleet.rows[0]["schema_version"] = at
    assert _submit().state == "open"


def test_submit_refuses_while_an_older_replica_serves(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=False))
    with pytest.raises(OverloadedError):
        _submit()
    assert store.inserts == []


def test_a_narrowed_token_cannot_reach_reports() -> None:
    for op in ("submit", "get", "list", "update", "evidence"):
        assert not honours_read_scope(f"knowledge.reports.{op}")


def test_submit_files_an_open_report_under_the_token_s_person(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    out = _submit(user_id="bob", evidence=["run:r1", "reflection:r1", "run:r1"])
    assert (out.state, out.version) == ("open", 1)
    row = store.rows[out.report_id]
    # The reporter is the token's person, never a body field.
    assert row["reporter"] == "alice" and row["user_id"] == "bob"
    # What the reporter did not say it read is stamped from the target now.
    assert (row["target_version"], row["target_sha256"]) == (3, "a" * 64)
    assert row["evidence"] == ["run:r1", "reflection:r1"]
    assert row["assignee"] == "" and row["reason"] == ""


def test_a_retry_files_the_same_report_once(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    first = _submit()
    again = _submit(problem="  The plan price   changed in March. ")
    assert again.report_id == first.report_id and len(store.inserts) == 1
    other = _submit(problem="The plan was renamed.")
    assert other.report_id != first.report_id
    _as(monkeypatch, "carol")
    assert _submit().report_id != first.report_id


def test_the_same_key_in_two_rows_is_two_reports(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    bob = _submit(user_id="bob")
    assert _submit(user_id="bob").report_id == bob.report_id
    others = {
        _submit(user_id="carl").report_id,
        _submit(user_id="bob", agent="other-agent").report_id,
        _submit(user_id="bob", session_id="s2").report_id,
    }
    assert bob.report_id not in others and len(others) == 3
    assert {r["user_id"] for r in store.rows.values()} == {"bob", "carl"}
    # A document is read by its URI alone, so the tuple does not split its reports.
    doc = {"target_kind": "document", "target_key": "gdrive://doc", "target_doc_id": DOC_ID}
    assert _submit(**doc, user_id="bob").report_id == _submit(**doc, user_id="carl").report_id


def test_two_agents_that_read_one_row_file_one_report_bound_to_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import handlers

    # bob's only row at the key, written by the mcp agent in session s1.
    stored = _stored_row(
        version=4, value={"text": "x"}, agent="mcp", user_id="bob", session_id="s1"
    )
    lookups: list[tuple[str, str, bool]] = []

    async def lookup(identity: Any, input: Any, *, usage: bool, wide: bool = True) -> Any:
        lookups.append((identity.agent, identity.session_id, wide))
        if (identity.agent, identity.user_id, identity.session_id) == ("mcp", "bob", "s1"):
            return stored
        # memory.get falls back to the same user's row under any agent and session.
        return stored if wide and identity.user_id == "bob" else None

    monkeypatch.setattr(handlers, "_point_lookup", lookup)
    _as(monkeypatch, "alice")
    first = _submit(agent="claude-code", user_id="bob")
    again = _submit(agent="cursor", user_id="bob")
    assert again.report_id == first.report_id and len(store.inserts) == 1
    row = store.rows[first.report_id]
    assert (row["agent"], row["user_id"], row["session_id"]) == ("mcp", "bob", "s1")
    # Later reads look in that row only, never another row of bob's the fallback finds.
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _get(first.report_id).report.target_readable
    assert lookups[-1] == ("mcp", "s1", False)


def test_a_version_read_in_another_row_files_no_report_on_the_row_there_now(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import handlers

    # bob's row under the mcp agent, which memory.get falls back to for claude-code.
    mcp = _stored_row(version=100, value={"t": "$10"}, agent="mcp", user_id="bob", session_id="-")
    rows = {"mcp": mcp}

    async def lookup(identity: Any, input: Any, *, usage: bool, wide: bool = True) -> Any:
        found = rows.get(identity.agent)
        return found if found is not None or not wide else mcp

    monkeypatch.setattr(handlers, "_point_lookup", lookup)
    _as(monkeypatch, "alice")
    body = {"agent": "claude-code", "user_id": "bob", "target_version": 100}
    first = _submit(**body)
    # claude-code then writes its own row at the key, which memory.get now finds first.
    rows["claude-code"] = _stored_row(
        version=200, value={"t": "$12"}, agent="claude-code", user_id="bob", session_id="-"
    )
    for problem in ("The plan price changed in March.", "The $10 is wrong."):
        with pytest.raises(PreconditionFailedError, match="read it again"):
            _submit(**body, problem=problem)
    assert [(r["agent"], r["target_version"]) for r in store.inserts] == [("mcp", 100)]
    # Read again, the report is about the row read.
    again = _submit(agent="claude-code", user_id="bob", target_version=200)
    assert again.report_id != first.report_id
    assert store.rows[again.report_id]["agent"] == "claude-code"


def test_a_wildcard_agent_binds_the_report_to_a_row_of_its_own_user(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import handlers

    carol = _stored_row(version=6, value={"t": "c"}, agent="mcp", user_id="carol", session_id="s9")
    bob = _stored_row(version=4, value={"t": "b"}, agent="cli", user_id="bob", session_id="s1")
    newest = [carol]

    async def lookup(identity: Any, input: Any, *, usage: bool, wide: bool = True) -> Any:
        # agent "*" drops every identity filter: the newest row at the key, any user's.
        return newest[0] if identity.agent == "*" else None

    monkeypatch.setattr(handlers, "_point_lookup", lookup)
    _as(monkeypatch, "alice")
    with pytest.raises(NotFoundError):
        _submit(agent="*", user_id="bob")
    assert store.inserts == []
    newest[0] = bob
    row = store.rows[_submit(agent="*", user_id="bob").report_id]
    assert (row["agent"], row["user_id"], row["session_id"]) == ("cli", "bob", "s1")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"target_kind": "", "target_key": ""}, "names the memory or document"),
        ({"target_kind": "", "target_key": "k"}, "needs target_kind"),
        ({"evidence": ["note:hello"]}, "is not gap:<id>"),
    ],
)
def test_submit_refuses_a_broken_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], message: str
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    with pytest.raises(ValidationError, match=message):
        _submit(**body)
    assert store.inserts == []


def test_a_target_version_above_uint64_is_refused_before_any_write() -> None:
    body = {"org": ORG, "namespace": NS, "kind": "incorrect", "problem": "Wrong."}
    target = {"target_kind": "memory", "target_key": "pricing/plan"}
    top = 2**64 - 1  # loom.knowledge_reports.target_version is UInt64
    for sent in (top, str(top)):
        submitted = KnowledgeReportsSubmitInput(**body, **target, target_version=sent)
        assert submitted.target_version == top
    for bad in (top + 1, str(top + 1), -1, "-1", "1e3", " 7", "١٢", ""):
        with pytest.raises(PydanticValidationError, match="target_version"):
            KnowledgeReportsSubmitInput(**body, **target, target_version=bad)


def test_a_memory_version_above_2_53_stays_exact_from_submit_to_get(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A nanosecond memory version: a JavaScript number would read it as ...000.
    exact = 1_800_000_000_000_000_001
    _as(monkeypatch, "alice")
    _target(monkeypatch, (exact, "a" * 64))
    body = {
        "org": ORG,
        "namespace": NS,
        "agent": "claude-code",
        "kind": "outdated",
        "target_kind": "memory",
        "target_key": "pricing/plan",
        "target_version": str(exact),
        "problem": "The plan price changed in March.",
    }
    submitted = KnowledgeReportsSubmitInput.model_validate_json(json.dumps(body))
    rid = asyncio.run(reports_app.handle_knowledge_reports_submit(submitted)).report_id
    assert store.rows[rid]["target_version"] == exact
    _as(monkeypatch, "maria", Role.ADMIN)
    report = json.loads(_get(rid).model_dump_json())["report"]
    assert report["target_version_text"] == str(exact)
    assert report["target_changed"] is False
    listed = asyncio.run(
        reports_app.handle_knowledge_reports_list(KnowledgeReportsListInput(org=ORG, namespace=NS))
    )
    assert json.loads(listed.model_dump_json())["reports"][0]["target_version_text"] == str(exact)


def test_a_missing_knowledge_report_names_no_target(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, None)
    out = _submit(kind="missing", target_kind="", target_key="", problem="No refund policy.")
    assert store.rows[out.report_id]["target_kind"] == ""


def test_a_target_the_reporter_cannot_read_is_not_found(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, None)
    with pytest.raises(NotFoundError):
        _submit()
    assert store.inserts == []


def test_related_reports_must_exist_and_not_be_the_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    with pytest.raises(ValidationError, match="was not found"):
        _submit(related=["nope"])
    first = _submit()
    second = _submit(problem="Also the currency.", related=[first.report_id])
    assert store.rows[second.report_id]["related"] == [first.report_id]
    with pytest.raises(ValidationError, match="itself"):
        _update(report_id=first.report_id, related=[first.report_id])


def test_a_report_links_only_reports_its_caller_can_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    alices = _submit().report_id
    _as(monkeypatch, "carol")
    # Another reporter's report is refused as a missing one is, so a link cannot probe ids.
    refusals = []
    for rid in (alices, "nope"):
        with pytest.raises(ValidationError, match="was not found") as refused:
            _submit(problem="Also the currency.", related=[rid])
        refusals.append(str(refused.value).replace(rid, "<id>"))
    assert refusals[0] == refusals[1]
    assert store.inserts and all(r["reporter"] == "alice" for r in store.inserts)
    carols = _submit(problem="Also the currency.").report_id
    linked = _submit(problem="And the tax.", related=[carols]).report_id
    assert store.rows[linked]["related"] == [carols]
    # A maintainer reads every report, so links any.
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=carols, related=[alices])
    assert store.rows[carols]["related"] == [alices]


def test_a_report_serves_only_the_related_reports_its_caller_can_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    alices = _submit().report_id
    _as(monkeypatch, "carol")
    carols = _submit(problem="Also the currency.").report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=carols, related=[alices])
    assert _get(carols).report.related == [alices]
    # Carol reads her report but not alice's, so its link does not say alice's exists.
    _as(monkeypatch, "carol")
    assert _get(carols).report.related == []
    assert store.rows[carols]["related"] == [alices]


def test_only_the_reporter_and_maintainers_read_a_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit(suggested_correction="It is $20 now.").report_id
    mine = _get(rid)
    assert mine.found and mine.report.problem.startswith("The plan price")
    assert mine.report.suggested_correction == "It is $20 now."
    _as(monkeypatch, "carol")
    assert _get(rid).found is False
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _get(rid).report.reporter == "alice"
    assert _get("missing").found is False


def test_a_lowered_grant_ends_an_admin_token_s_reading(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    ranks = {NS: grant_rank("admin")}

    async def grants(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks=ranks if subject == "maria" else {})

    monkeypatch.setattr(grant_cache, "_read", grants)
    grant_cache.clear()
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _get(rid).found
    # The token still claims admin; the live grant fell to viewer.
    ranks[NS] = grant_rank("viewer")
    grant_cache.clear()
    assert _get(rid).found is False


def test_a_changed_or_unreadable_target_shows_as_such(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _get(rid).report.target_changed is False
    _target(monkeypatch, (4, "b" * 64))
    assert _get(rid).report.target_changed is True
    _update(report_id=rid, action="request_evidence", reason="Section 3 still says $10.")
    assert _get(rid).report.reason == "Section 3 still says $10."
    # A maintainer who cannot read the target now sees the report without its words, a
    # maintainer's reason included: it may quote the target as the problem may.
    _target(monkeypatch, None)
    hidden = _get(rid).report
    assert hidden.target_changed and not hidden.target_readable
    assert hidden.problem == "" and hidden.suggested_correction == "" and hidden.reason == ""
    # The reporter keeps reading their own words, and only those.
    _as(monkeypatch, "alice")
    own = _get(rid).report
    assert own.problem != "" and own.reason == ""


def test_a_document_s_address_is_served_only_to_whoever_may_know_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "drive://plans/q3.md"
    _as(monkeypatch, "alice")
    _target(monkeypatch, (7, "a" * 64))
    rid = _submit(
        target_kind="document", target_key=uri, target_version=7, target_doc_id=DOC_ID
    ).report_id
    # A mirrored document whose access list leaves maria out: neither get nor the queue
    # names it or its revision, and a filter on its address finds nothing.
    _target(monkeypatch, None)
    _known(monkeypatch, set())
    _as(monkeypatch, "maria", Role.ADMIN)
    hidden = _get(rid).report
    assert (hidden.target_key, hidden.target_version, hidden.target_version_text) == ("", 0, "0")
    assert [(r.report_id, r.target_key, r.target_version) for r in _list()] == [(rid, "", 0)]
    assert _list(target_key=uri) == []
    # A maintainer who may know the document sees its address.
    _known(monkeypatch, {uri})
    assert _get(rid).report.target_key == uri
    assert [r.target_key for r in _list(target_key=uri)] == [uri]
    # Its reporter wrote the address, so always reads it.
    _known(monkeypatch, set())
    _as(monkeypatch, "alice")
    assert _get(rid).report.target_key == uri


def test_get_and_the_evidence_entry_share_one_found_and_known_rule(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run.revision_runs` entered by a report reads it under the rule of
    `knowledge.reports.get`. Fails when the two disagree, for any caller, on whether the
    report is found or on the address of what it is about: the entry opens a report
    exactly when the get serves its address, and answers as for a missing id otherwise."""
    from server.tasks.api.models_revision import RunRevisionRunsInput
    from server.tasks.app import revision_runs

    async def namespaces(org: str, namespace: str, named: list[str]) -> list[str]:
        return [namespace]

    async def never_served(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(revision_runs, "readable_namespaces", namespaces)
    monkeypatch.setattr(revision_runs, "get_client", lambda: None)
    monkeypatch.setattr(revision_runs, "_now", lambda: datetime(2026, 6, 1, 9, 30, 15))
    monkeypatch.setattr(revision_runs.receipt_reads, "revision_pairs", never_served)
    monkeypatch.setattr(reports_store, "item_report_refs", AsyncMock(return_value=[]))

    def entry(report_id: str) -> Any:
        asked = RunRevisionRunsInput(org=ORG, namespace=NS, report_id=report_id)
        return asyncio.run(revision_runs.handle_run_revision_runs(asked))

    def both(report_id: str) -> tuple[bool, str, str]:
        """Whether the get finds the report, the address it serves, and the entry's
        reason, once the two agree."""
        got, opened = _get(report_id), entry(report_id)
        address = got.report.target_key if got.found else ""
        assert (opened.report is None) == (not address)
        assert (opened.reason == "report_not_found") == (not address)
        assert opened.key == (address if not opened.reason else "")
        return got.found, address, opened.reason

    uri = "drive://plans/q3.md"
    _as(monkeypatch, "alice")
    _target(monkeypatch, (7, "a" * 64))
    rid = _submit(
        target_kind="document", target_key=uri, target_version=7, target_doc_id=DOC_ID
    ).report_id
    # The reporter, whose document is gone: they wrote its address.
    _target(monkeypatch, None)
    _known(monkeypatch, set())
    assert both(rid) == (True, uri, "")
    # An administrator who reads the target.
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, "a" * 64))
    assert both(rid) == (True, uri, "")
    # An administrator who cannot read the document and may know of it.
    _target(monkeypatch, None)
    _known(monkeypatch, {uri})
    assert both(rid) == (True, uri, "")
    # An administrator who may not know of a mirrored copy: the get serves the report
    # with no address, and the entry answers as for an id that does not exist.
    store.rows[rid]["target_copy"] = MIRROR
    _known(monkeypatch, set())
    assert both(rid) == (True, "", "report_not_found")
    assert entry(rid) == entry("missing")
    # One who may know of the copy is told that the report is about one.
    _known(monkeypatch, {uri})
    assert both(rid) == (True, uri, "report_names_a_mirrored_copy")
    store.rows[rid]["target_copy"] = ""
    # Another member, and an id that does not exist.
    _as(monkeypatch, "carol")
    assert both(rid) == (False, "", "report_not_found")
    assert both("missing") == (False, "", "report_not_found")

    async def unfolded(org: str, subject: str) -> str:
        raise PersonUnresolved("the directory could not be read")

    # A person the directory cannot resolve: an administrator still reads the report,
    # and anyone else is refused before it is read.
    monkeypatch.setattr(record_writes, "folded_person", unfolded)
    _as(monkeypatch, "maria", Role.ADMIN)
    assert both(rid) == (True, uri, "")
    _as(monkeypatch, "alice")
    reads = store.latest
    monkeypatch.setattr(reports_store, "latest", AsyncMock(side_effect=AssertionError("read")))
    for read in (_get, entry):
        with pytest.raises(BackendUnavailableError):
            read(rid)
    monkeypatch.setattr(reports_store, "latest", reads)


MIRROR = "acl-" + "1" * 24
SID_A, SID_B = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


class _Copies:
    """The documents at an address as the document reads find them: the namespace's own
    and mirrored copies, each admitted to the readers its access list names."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reader = ""
        self.ordinary: dict[str, documents.DocumentRow] = {}
        self.mirrored: dict[tuple[str, str], tuple[documents.DocumentRow, set[str]]] = {}
        self.plan = source_access.ReadPlan(ORG, marked=True)
        self.plan._bindings = ((MIRROR, SID_A, NS), (MIRROR, SID_B, NS))
        monkeypatch.setattr(self.plan, "check", self.check)
        monkeypatch.setattr(self.plan, "current", lambda item: True)
        monkeypatch.setattr(self.plan, "current_evidence", lambda item: True)
        monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=self.plan))
        monkeypatch.setattr(source_documents, "_discover", self.discover)
        monkeypatch.setattr(source_documents.store, "contents", self.contents)
        monkeypatch.setattr(documents, "get_one", self.get_one)
        monkeypatch.setattr(documents, "known_uris", self.known)

    def _row(self, namespace: str, uri: str, content: str, revision: int, title: str = "") -> Any:
        return documents.DocumentRow(
            org=ORG,
            namespace=namespace,
            source_uri=uri,
            doc_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{uri}@{revision}")),
            title=title,
            content=content,
            tags=[f"source-id:{uri.rpartition('#')[2]}"] if namespace == MIRROR else [],
            version=10,
            revision=revision,
            ingested_at=datetime(2026, 1, max(revision, 1), tzinfo=UTC),
            content_sha256=sha256_document_text(f"{title}\n{content}"),
        )

    def mirror(self, uri: str, sid: str, content: str, revision: int, readers: set[str]) -> None:
        copy = f"{uri}#{sid}"
        self.mirrored[(MIRROR, copy)] = (self._row(MIRROR, copy, content, revision), readers)

    def own(self, uri: str, content: str, revision: int, title: str = "") -> None:
        self.ordinary[uri] = self._row(NS, uri, content, revision, title)

    def read(self, uri: str) -> dict[str, Any]:
        """What `knowledge.get` serves the reader at `uri`, as a report names it."""
        found = asyncio.run(document_reads.document_copy(ORG, NS, uri, publish=False))
        assert found is not None
        return {"target_doc_id": found[0].doc_id, "target_version": found[0].revision}

    async def discover(self, plan: Any, pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
        return [{"namespace": m, "source_uri": u} for m, u in pairs if (m, u) in self.mirrored]

    async def check(self, candidates: list[dict[str, Any]], *, chunks: bool = False) -> Any:
        out = []
        for c in candidates:
            row, readers = self.mirrored.get((c["namespace"], c["source_uri"]), (None, set()))
            if row is not None and self.reader in readers:
                doc = {**row.model_dump(), "namespace": row.namespace}
                out.append(source_access.Admitted(namespace=NS, candidate=c, document=doc))
        return out

    async def contents(self, org: str, ns: str, uri: str, version: int, revision: int) -> Any:
        row = self.mirrored.get((ns, uri), (None, set()))[0]
        return row if row is not None and row.revision == revision else None

    async def get_one(self, org: str, ns: str, uri: str, **_: Any) -> Any:
        return self.ordinary.get(uri)

    async def known(self, org: str, ns: str, uris: list[str], **_: Any) -> Any:
        return {u for u in uris if u in self.ordinary}


def test_a_document_is_known_by_its_namespace_or_its_access_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = source_access.ReadPlan(ORG)
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=plan))
    reads: list[list[str]] = []

    async def documents(org: str, ns: str, uris: list[str]) -> Any:
        reads.append(uris)
        return set(uris)

    monkeypatch.setattr("server.knowledge.store.documents.known_uris", documents)

    asked: list[list[tuple[str, str]]] = []

    async def mirrored(plan: Any, namespace: str, pairs: list[tuple[str, str]]) -> Any:
        asked.append(pairs)
        doc = {"version": 10, "revision": 2, "ingested_at": datetime(2026, 1, 2, tzinfo=UTC)}
        return [
            source_access.Admitted(NS, {"namespace": m, "source_uri": u}, doc)
            for m, u in pairs
            if u.startswith("drive://mine")
        ]

    monkeypatch.setattr(source_documents, "admitted_copies", mirrored)
    mine, theirs = (f"{MIRROR}/{SID_A}", f"{MIRROR}/{SID_B}")
    targets = [("kb://deleted", ""), ("drive://mine", mine), ("drive://theirs", theirs)]
    # The namespace's own document, deleted ones included, is known to its every reader.
    assert asyncio.run(document_reads.known_documents(ORG, NS, targets, publish=False)) == {
        ("kb://deleted", "")
    }
    assert reads == [["kb://deleted"]] and asked == []
    # A mirrored copy is known only where the caller's access list admits that copy, asked
    # once for every copy on the page.
    plan.marked = True
    assert asyncio.run(
        document_reads.known_documents(ORG, NS, [*targets, targets[1]], publish=False)
    ) == {
        ("kb://deleted", ""),
        ("drive://mine", mine),
    }
    assert asked == [[(MIRROR, f"drive://mine#{SID_A}"), (MIRROR, f"drive://theirs#{SID_B}")]]


def test_a_mirrored_copy_is_admitted_from_metadata_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = source_access.ReadPlan(ORG)
    plan._bindings = ((MIRROR, SID_A, NS), ("acl-" + "2" * 24, SID_A, "elsewhere"))
    discovered: list[list[tuple[str, str]]] = []

    async def discover(plan: Any, pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
        discovered.append(pairs)
        return [{"namespace": m, "source_uri": s} for m, s in pairs]

    monkeypatch.setattr(source_documents, "_discover", discover)
    listed = {f"drive://mine#{SID_A}", f"drive://stale#{SID_A}"}

    async def check(candidates: list[dict[str, str]], *, chunks: bool = False) -> Any:
        return [
            source_access.Admitted(namespace=NS, candidate=c, document={})
            for c in candidates
            if c["source_uri"] in listed
        ]

    monkeypatch.setattr(plan, "check", check)
    monkeypatch.setattr(plan, "current", lambda item: "stale" not in item.candidate["source_uri"])

    async def no_text(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an address check reads no document text")

    monkeypatch.setattr(source_documents.store, "contents", no_text)
    pairs = [(MIRROR, f"drive://{name}#{SID_A}") for name in ("mine", "stale", "theirs")]
    # Admitted, with a current proof, and only in this namespace's mirrors: one read for
    # the whole page, however many copies it holds.
    other = ("acl-" + "2" * 24, f"drive://mine#{SID_A}")
    admitted = asyncio.run(source_documents.admitted_copies(plan, NS, [*pairs, other]))
    assert [item.candidate["source_uri"] for item in admitted] == [f"drive://mine#{SID_A}"]
    assert discovered == [pairs]
    # A failed check admits nothing, as every mirror leg fails closed.
    plan.failed = True
    assert asyncio.run(source_documents.admitted_copies(plan, NS, pairs)) == []


def test_a_document_report_stays_bound_to_the_copy_it_was_filed_about(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    rid = _submit(
        target_kind="document", target_key=uri, problem="The $10 is wrong.", **copies.read(uri)
    ).report_id
    # Other documents appear at the same address, which maria reads: another mirrored copy,
    # then the namespace's own document. Neither stands in for the copy alice reported.
    for replace in (
        lambda: copies.mirror(uri, SID_B, "x", 5, {"maria"}),
        lambda: copies.own(uri, "y", 5),
    ):
        replace()
        copies.reader = "maria"
        _as(monkeypatch, "maria", Role.ADMIN)
        hidden = _get(rid).report
        assert not hidden.target_readable
        assert (hidden.problem, hidden.target_key, hidden.target_version) == ("", "", 0)
        assert [r.target_key for r in _list()] == [""] and _list(target_key=uri) == []
        with pytest.raises(ValidationError, match="target is gone"):
            _update(report_id=rid, action="resolve", resolution_revision="5")
        # The reporter still reads the copy they reported, unchanged.
        copies.reader = "alice"
        _as(monkeypatch, "alice")
        own = _get(rid).report
        assert own.target_readable and not own.target_changed and own.problem != ""
    # Once maria's access list admits alice's copy, she reads the report.
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice", "maria"})
    copies.reader = "maria"
    _as(monkeypatch, "maria", Role.ADMIN)
    report = _get(rid).report
    assert report.target_readable and report.problem != "" and report.target_key == uri


def test_a_document_report_holds_the_document_s_stored_content_sha256(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "kb:plan"
    copies = _Copies(monkeypatch)
    copies.own(uri, "Q3 price: $10", 2, title="Q3 plan")
    stored = copies.ordinary[uri].content_sha256
    _as(monkeypatch, "alice")
    body = {"target_kind": "document", "target_key": uri, **copies.read(uri)}
    # A hash of the text is not the document's content_sha256: a client hashes nothing.
    with pytest.raises(PreconditionFailedError, match="read it again"):
        _submit(**body, target_sha256=hashlib.sha256(b"Q3 price: $10").hexdigest())
    rid = _submit(**body, target_sha256=stored).report_id
    unsent = _submit(**body, problem="The $10 is the Q2 price.").report_id
    assert store.rows[rid]["target_sha256"] == store.rows[unsent]["target_sha256"] == stored
    # The stored hash covers the title: an edit of the title alone keeps the doc_id and the
    # revision, and the target reads as changed.
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _get(rid).report.target_changed is False
    copies.own(uri, "Q3 price: $10", 2, title="Q3 plan (draft)")
    edited = _get(rid).report
    # The namespace's own document has the same readers at every version: words stay.
    assert edited.target_changed is True and edited.problem != ""


def test_a_document_row_with_no_stored_hash_is_followed_by_its_revision(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "kb:plan"
    copies = _Copies(monkeypatch)
    copies.own(uri, "Q3 price: $10", 2)
    copies.ordinary[uri] = copies.ordinary[uri].model_copy(update={"content_sha256": ""})
    _as(monkeypatch, "alice")
    body = {"target_kind": "document", "target_key": uri, **copies.read(uri)}
    with pytest.raises(PreconditionFailedError, match="read it again"):
        _submit(**body, target_sha256="a" * 64)
    rid = _submit(**body).report_id
    assert store.rows[rid]["target_sha256"] == ""
    assert _get(rid).report.target_changed is False
    copies.own(uri, "Q3 price: $12", 3)
    assert _get(rid).report.target_changed is True


def test_a_legacy_document_with_no_revision_is_followed_into_its_first_revision(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "kb:plan"
    copies = _Copies(monkeypatch)
    copies.own(uri, "Q3 price: $10", 0)
    copies.ordinary[uri] = copies.ordinary[uri].model_copy(update={"content_sha256": ""})
    _as(monkeypatch, "alice")
    rid = _submit(target_kind="document", target_key=uri, **copies.read(uri)).report_id
    assert (store.rows[rid]["target_version"], store.rows[rid]["target_sha256"]) == (0, "")
    assert _get(rid).report.target_changed is False
    copies.own(uri, "Q3 price: $12", 1)
    assert _get(rid).report.target_changed is True


def test_a_mirrored_copy_s_words_are_served_only_while_it_holds_the_reported_revision(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice", "mark"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    rid = _submit(
        target_kind="document",
        target_key=uri,
        problem="It says $10.",
        suggested_correction="Q3 price: $12",
        **copies.read(uri),
    ).report_id
    copies.reader = "mark"
    _as(monkeypatch, "mark", Role.ADMIN)
    _update(report_id=rid, action="request_evidence", reason="Where is $10 from?")
    words = ("It says $10.", "Q3 price: $12", "Where is $10 from?")
    # The access list admits maria to the same revision: she reads the text they quote.
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice", "mark", "maria"})
    copies.reader = "maria"
    _as(monkeypatch, "maria", Role.ADMIN)
    report = _get(rid).report
    assert (report.problem, report.suggested_correction, report.reason) == words
    # The source replaces the copy with revision 3 under another access list. maria reads
    # revision 3 and never read revision 2, which the words may quote.
    copies.mirror(uri, SID_A, "Q3 price: $12", 3, readers={"alice", "maria"})
    hidden = _get(rid).report
    assert hidden.target_readable and hidden.target_changed and hidden.target_key == uri
    assert (hidden.problem, hidden.suggested_correction, hidden.reason) == ("", "", "")
    # The reporter keeps her own words; the reason may quote a revision she never read.
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    own = _get(rid).report
    assert (own.problem, own.suggested_correction, own.reason) == (*words[:2], "")


@pytest.mark.parametrize(
    ("text", "revision"),
    [("Q3 price: $10", 2), ("Q3 price: $12", 2), ("Q3 price: $12", 5)],
    ids=["same revision and text", "same revision", "another revision"],
)
def test_a_first_filing_names_the_copy_it_read_by_its_doc_id(
    store: _Store, monkeypatch: pytest.MonkeyPatch, text: str, revision: int
) -> None:
    """Between alice's read of her private copy and her first submit, the namespace's own
    document appears at the address. Copies can share a revision and text, so only the
    doc_id knowledge.get served says which copy she read."""
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    read = copies.read(uri)
    copies.own(uri, text, revision)
    body = {"target_kind": "document", "target_key": uri, "problem": "The $10 is wrong."}
    with pytest.raises(PreconditionFailedError, match="read it again"):
        _submit(**body, **read)
    unnamed = {k: v for k, v in read.items() if k != "target_doc_id"}
    with pytest.raises(ValidationError, match="target_doc_id"):
        _submit(**body, **unnamed)
    assert store.inserts == []
    # Read again, the report is about the copy she read.
    rid = _submit(**body, **copies.read(uri)).report_id
    assert store.rows[rid]["target_copy"] == ""


def test_a_filter_on_an_address_keeps_the_copies_the_caller_knows_before_the_limit(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"bob"})
    copies.reader = "bob"
    _as(monkeypatch, "bob")
    private = _submit(target_kind="document", target_key=uri, **copies.read(uri)).report_id
    copies.own(uri, "Q3 price: $12", 3)
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    visible = _submit(target_kind="document", target_key=uri, **copies.read(uri)).report_id
    # The report on the private mirror is the newer change.
    store.rows[private]["updated_at"] = store.rows[visible]["updated_at"] + timedelta(minutes=1)
    copies.reader = "maria"
    _as(monkeypatch, "maria", Role.ADMIN)
    assert [r.report_id for r in _list(target_key=uri, limit=1)] == [visible]
    assert [r.target_key for r in _list(limit=1)] == [""]


@pytest.mark.parametrize("read", ["list", "get"])
def test_a_mirrored_address_is_rechecked_before_the_response_is_sent(
    store: _Store, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice", "maria"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    rid = _submit(target_kind="document", target_key=uri, **copies.read(uri)).report_id
    copies.reader = "maria"
    _as(monkeypatch, "maria", Role.ADMIN)
    # With the copy's text missing, get serves its address alone, as list does.
    monkeypatch.setattr(source_documents.store, "contents", AsyncMock(return_value=None))
    sent: list[dict[str, Any]] = []

    async def respond(revoke: bool) -> None:
        async def app(scope: Any, receive: Any, send: Any) -> None:
            if read == "list":
                out: Any = await reports_app.handle_knowledge_reports_list(
                    KnowledgeReportsListInput(org=ORG, namespace=NS)
                )
            else:
                out = await reports_app.handle_knowledge_reports_get(
                    KnowledgeReportsGetInput(org=ORG, namespace=NS, report_id=rid)
                )
            if revoke:
                copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice"})
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": out.model_dump_json().encode()})

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await request_tail.RequestTailMiddleware(app)({"type": "http"}, None, send)

    asyncio.run(respond(revoke=False))
    assert uri.encode() in sent[-1]["body"]
    # The access list drops maria after the handler returns: the response is refused unsent.
    sent.clear()
    with pytest.raises(request_tail.RequiredTailError):
        asyncio.run(respond(revoke=True))
    assert sent == []


@pytest.mark.parametrize("left_out", ["by the limit", "by a memory filter"])
def test_a_mirrored_copy_left_off_the_page_never_holds_the_response(
    store: _Store, monkeypatch: pytest.MonkeyPatch, left_out: str
) -> None:
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice", "maria"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    mirrored = _submit(target_kind="document", target_key=uri, **copies.read(uri)).report_id
    # A newer report at the same address about the namespace's own document, or about a
    # memory key spelled like the address: only it is on the page.
    if left_out == "by the limit":
        copies.own(uri, "Q3 price: $12", 3)
        shown = _submit(
            target_kind="document", target_key=uri, problem="It is $12.", **copies.read(uri)
        ).report_id
        filters: dict[str, Any] = {"target_key": uri, "limit": 1}
    else:
        shown = "m" * 32
        store.rows[shown] = {
            **store.rows[mirrored],
            "report_id": shown,
            "target_kind": "memory",
            "target_copy": "",
        }
        filters = {"target_kind": "memory", "target_key": uri}
    store.rows[shown]["updated_at"] = store.rows[mirrored]["updated_at"] + timedelta(minutes=1)
    copies.reader = "maria"
    _as(monkeypatch, "maria", Role.ADMIN)
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        out = await reports_app.handle_knowledge_reports_list(
            KnowledgeReportsListInput(org=ORG, namespace=NS, **filters)
        )
        # The access list drops maria before the response goes out; the page never named
        # the copy she lost.
        copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice"})
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": out.model_dump_json().encode()})

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(request_tail.RequestTailMiddleware(app)({"type": "http"}, None, send))
    page = json.loads(sent[-1]["body"])["reports"]
    assert [(r["report_id"], r["target_key"]) for r in page] == [(shown, uri)]


def test_a_filtered_page_drops_a_copy_its_caller_stopped_knowing(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "drive://plans/q3.md"
    _as(monkeypatch, "alice")
    _target(monkeypatch, (7, "a" * 64))
    _submit(target_kind="document", target_key=uri, target_doc_id=DOC_ID)
    _as(monkeypatch, "maria", Role.ADMIN)

    async def known_documents(
        org: str, namespace: str, targets: list[tuple[str, str]], *, publish: bool
    ) -> set[tuple[str, str]]:
        # Access ends between the filter and the check of the page's own rows.
        return set() if publish else set(targets)

    monkeypatch.setattr(document_reads, "known_documents", known_documents)
    assert _list(target_key=uri) == []


def test_a_queue_retried_with_its_key_reads_source_access_again(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.operations.registry import ALL_OPERATIONS
    from server.settings import settings
    from server.transport import gates
    from server.transport import http as http_mod

    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice", "maria"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    _submit(target_kind="document", target_key=uri, **copies.read(uri))
    copies.reader = "maria"
    _as(monkeypatch, "maria", Role.ADMIN)
    # The replay cache, as loom.idempotency answers it.
    replays: dict[str, Any] = {}

    async def check(key: str, body_hash: str) -> idempotency.CacheResult:
        hit = replays.get(key)
        if hit is None:
            return idempotency.CacheResult(hit=None, conflict=False)
        return idempotency.CacheResult(
            hit=idempotency.CacheHit(status_code=200, body=hit, headers={}), conflict=False
        )

    async def keep(*, idempotency_key: str, response_body: Any, **_: Any) -> None:
        replays[idempotency_key] = response_body

    async def admit(_op: Any, _response: Any, call: Any, _payload: Any) -> gates.Target:
        call.identity.update(org=ORG, namespace=NS)  # as `http._authorize` fills them
        return gates.Target(org=ORG, namespace=NS, named_namespace=NS, register_namespace=NS)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    op = next(o for o in ALL_OPERATIONS if o.name == "knowledge.reports.list")
    monkeypatch.setattr(idempotency, "check", check)
    monkeypatch.setattr(idempotency, "store", keep)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(
        bearer, "authenticate_token", AsyncMock(return_value=_auth("maria", Role.ADMIN))
    )
    monkeypatch.setattr(http_mod, "_authorize", admit)
    monkeypatch.setattr(http_mod, "_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr("server.transport._common.emit_budget_violation", nothing)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    app.add_middleware(request_tail.RequestTailMiddleware)
    client = TestClient(app)

    def queue() -> Any:
        headers = {"Authorization": "Bearer maria", "Idempotency-Key": "k1"}
        answer = client.post(f"/v1/{op.name}", json={"org": ORG, "namespace": NS}, headers=headers)
        assert answer.status_code == 200, answer.text
        return [r["target_key"] for r in answer.json()["reports"]]

    assert queue() == [uri]
    # The access list drops maria: a retry with the same key reads the queue again rather
    # than replaying an address she no longer reads.
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice"})
    assert queue() == [""]


@pytest.mark.parametrize("write", ["submit", "resolve"])
def test_a_write_that_landed_is_answered_after_access_to_its_target_ends(
    store: _Store, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice", "maria"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    read = copies.read(uri)
    if write == "resolve":
        rid = _submit(target_kind="document", target_key=uri, **read).report_id
        copies.mirror(uri, SID_A, "Q3 price: $20", 5, readers={"alice", "maria"})
        copies.reader = "maria"
        _as(monkeypatch, "maria", Role.ADMIN)
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if write == "submit":
            out: Any = await reports_app.handle_knowledge_reports_submit(
                KnowledgeReportsSubmitInput(
                    org=ORG,
                    namespace=NS,
                    agent="claude-code",
                    kind="incorrect",
                    target_kind="document",
                    target_key=uri,
                    problem="The $10 is wrong.",
                    **read,
                )
            )
        else:
            out = await reports_app.handle_knowledge_reports_update(
                KnowledgeReportsUpdateInput(
                    org=ORG, namespace=NS, report_id=rid, action="resolve", resolution_revision="5"
                )
            )
        # Access to the target ends once the version is written: the write's answer serves
        # nothing of the document, so it still goes out.
        row = copies.mirrored[(MIRROR, f"{uri}#{SID_A}")][0]
        copies.mirrored[(MIRROR, f"{uri}#{SID_A}")] = (row, set())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": out.model_dump_json().encode()})

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(request_tail.RequestTailMiddleware(app)({"type": "http"}, None, send))
    state = "open" if write == "submit" else "resolved"
    assert store.inserts[-1]["state"] == state
    assert json.loads(sent[-1]["body"])["state"] == state


def test_the_queue_carries_no_one_s_words(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    _submit(suggested_correction="It is $20 now.")
    out = asyncio.run(
        reports_app.handle_knowledge_reports_list(KnowledgeReportsListInput(org=ORG, namespace=NS))
    )
    assert len(out.reports) == 1
    assert (
        set(KnowledgeReport.model_fields) & {"problem", "suggested_correction", "reason"} == set()
    )
    assert "price" not in out.model_dump_json()
    # A row reads no target, so it says nothing of whether the target changed.
    assert "target_changed" not in out.reports[0].model_dump()


def test_a_maintainer_takes_asks_and_resolves(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _update(report_id=rid, action="take").state == "taken"
    assert store.rows[rid]["assignee"] == "maria"
    with pytest.raises(ValidationError, match="needs a reason"):
        _update(report_id=rid, action="request_evidence")
    out = _update(report_id=rid, action="request_evidence", reason="Which invoice?")
    assert (out.state, out.version) == ("needs_evidence", 3)
    with pytest.raises(ValidationError, match="published revision"):
        _update(report_id=rid, action="resolve")
    _target(monkeypatch, (7, "b" * 64))
    out = _update(report_id=rid, action="resolve", resolution_revision="7")
    assert out.state == "resolved" and store.rows[rid]["resolution_revision"] == "7"
    with pytest.raises(ValidationError, match="only by reopen"):
        _update(report_id=rid, action="take")
    assert _update(report_id=rid, action="reopen", reason="Still wrong.").state == "open"
    assert store.rows[rid]["assignee"] == ""


def test_each_version_is_stamped_with_the_token_that_wrote_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=rid, action="request_evidence", reason="Which invoice?")
    _as(monkeypatch, "alice")
    asyncio.run(
        reports_app.handle_knowledge_reports_evidence(
            KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"])
        )
    )
    assert [(r["version"], r["actor"], r["source_class"]) for r in store.inserts] == [
        (1, "human:alice", "asserted"),
        (2, "human:maria", "asserted"),
        (3, "human:alice", "asserted"),
    ]


def test_a_service_account_s_version_names_the_person_behind_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    linked = _submit(problem="Also the currency.").report_id
    bot = AuthInfo(
        subject="sa:maria-bot",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.ADMIN,),
        is_service_account=True,
        creator="maria",
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: bot)
    # The bot links alice's report as a maintainer; its live grant is the gate's to check.
    monkeypatch.setattr(record_writes, "maintainer", AsyncMock(return_value=True))
    # A link names maria nowhere else: the version's writer is what a user erasure matches.
    _update(report_id=rid, related=[linked])
    row = store.rows[rid]
    assert (row["actor"], row.get("written_by")) == ("process:sa:maria-bot", "maria")
    assert [r.get("written_by") for r in store.inserts] == ["alice", "alice", "maria"]


@pytest.mark.parametrize(
    ("served", "revision", "reason", "message"),
    [
        # The target is unchanged.
        ((3, "a" * 64), "3", "not_newer", "no revision newer than reported revision 3"),
        ((7, "b" * 64), "draft-8", "not_a_revision", "revision number"),
        # A digit to isdigit(), not to int().
        ((7, "b" * 64), "²", "not_a_revision", "revision number"),
        ((7, "b" * 64), "8", "not_served_revision", "readers are served revision 7, not 8"),
        # Memory versions come from the clock, so one between the two may never have existed.
        ((7, "b" * 64), "5", "not_served_revision", "readers are served revision 7, not 5"),
        # A target the caller cannot read is answered as a deleted one.
        (None, "7", "target_gone", "target is gone"),
    ],
)
def test_a_resolution_names_a_published_correcting_revision(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    served: tuple[int, str] | None,
    revision: str,
    reason: str,
    message: str,
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, served)
    with pytest.raises(ValidationError, match=message) as refused:
        _update(report_id=rid, action="resolve", resolution_revision=revision)
    assert refused.value.to_detail()["reason"] == reason
    # Refused before anything is asked about the head: no version, no shared read.
    assert (store.rows[rid]["state"], len(store.inserts), store.shared_reads) == ("open", 1, [])
    _target(monkeypatch, (9, "c" * 64))
    assert _update(report_id=rid, action="resolve", resolution_revision="9").state == "resolved"


def _unread(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("read before the refusal")


def test_a_resolve_with_no_revision_is_refused_once_the_report_is_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a resolve must name depends on whether the report has a target, so the rule
    runs after the report is read and before its target is. A report that does not exist
    is not found, whatever the request lacks."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    monkeypatch.setattr(reports_app, "_target_now", _unread)
    for revision in ("", "  "):
        with pytest.raises(ValidationError, match="published revision") as refused:
            _update(report_id=rid, action="resolve", resolution_revision=revision)
        assert refused.value.extra == {"reason": "revision_missing"}
        with pytest.raises(NotFoundError):
            _update(report_id="no-such-report", action="resolve", resolution_revision=revision)
    assert (store.rows[rid]["state"], len(store.inserts)) == ("open", 1)


def test_a_closed_report_refuses_a_resolve_with_no_reason(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report's state is checked before its target is read, and its refusal is not one
    of the resolution: a caller that reads `reason` must not take it for one."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=rid, action="dismiss", reason="Not a problem.")
    monkeypatch.setattr(reports_app, "_target_now", _unread)
    with pytest.raises(ValidationError, match="only by reopen") as refused:
        _update(report_id=rid, action="resolve", resolution_revision="7")
    assert "reason" not in refused.value.to_detail()
    assert (store.rows[rid]["state"], store.rows[rid]["version"]) == ("dismissed", 2)


def _unaccepted(store: _Store, monkeypatch: pytest.MonkeyPatch, **head: Any) -> str:
    """File a report on revision 3 and resolve it with revision 7, a head read as `head`;
    returns the report after the refusal, which wrote nothing."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, "b" * 64), **head)
    with pytest.raises(ValidationError, match="not accepted: it awaits review") as refused:
        _update(report_id=rid, action="resolve", resolution_revision="7")
    assert refused.value.extra == {"reason": "not_accepted"}
    assert (store.rows[rid]["state"], len(store.inserts), store.shared_reads) == ("open", 1, [])
    return rid


def test_a_proposed_revision_resolves_no_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proposal is in no search result: readers are still served what was reported."""
    rid = _unaccepted(store, monkeypatch, status="proposed", requires_review=True)
    # Accepted, the same revision resolves the report.
    _target(monkeypatch, (7, "b" * 64))
    assert _update(report_id=rid, action="resolve", resolution_revision="7").state == "resolved"


def test_an_active_revision_awaiting_review_resolves_no_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review flag alone holds a head back, whatever its status says."""
    _unaccepted(store, monkeypatch, status="active", requires_review=True)


@pytest.mark.parametrize("status", ["duplicate", "superseded", "rejected"])
def test_a_revision_that_is_not_served_resolves_no_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    _unaccepted(store, monkeypatch, status=status)


def test_a_conflicted_revision_resolves_a_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conflicted row is what readers are served; its dispute has its own queue."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, "b" * 64), status="conflicted")
    assert _update(report_id=rid, action="resolve", resolution_revision="7").state == "resolved"


REPORTED, CORRECTED = "The plan is $20 a month.", "The plan is $25 a month."


def _shared_copy(value: Any, *, agent: str = "claude-code", **kw: Any) -> dict[str, Any]:
    """The shared row at the report's key as `fetch_shared` returns it, promoted from
    `agent`'s row."""
    source = promotion_source(ORG, NS, agent, "-", "-", "pricing/plan")
    return {
        "value": json.dumps(value),
        "promoted_from": [source],
        "tombstoned_at": None,
        "version": 4,
        **kw,
    }


def test_a_revision_awaiting_promotion_resolves_no_report(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source row is corrected and the shared copy promoted from it still holds the
    reported text: the report stays open until the copy holds the correction."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, served_content_sha256(REPORTED)))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, served_content_sha256(CORRECTED)))
    store.shared["pricing/plan"] = _shared_copy(REPORTED)
    with pytest.raises(ValidationError, match="not promoted: the shared copy") as refused:
        _update(report_id=rid, action="resolve", resolution_revision="7")
    assert refused.value.extra == {"reason": "awaits_promotion"}
    assert (store.rows[rid]["state"], len(store.inserts)) == ("open", 1)
    assert store.shared_reads == ["pricing/plan"]
    # The copy holds the corrected text at a version of its own: text decides, no version.
    store.shared["pricing/plan"] = _shared_copy(CORRECTED, version=11)
    out = _update(report_id=rid, action="resolve", resolution_revision="7")
    assert (out.state, store.rows[rid]["resolution_revision"]) == ("resolved", "7")


@pytest.mark.parametrize(
    "copy",
    [
        None,
        _shared_copy(REPORTED, agent="another-agent"),
        _shared_copy(REPORTED, tombstoned_at=datetime(2026, 1, 5)),
    ],
    ids=["no copy", "another row's copy", "a demoted copy"],
)
def test_an_unpromoted_private_row_needs_no_shared_copy(
    store: _Store, monkeypatch: pytest.MonkeyPatch, copy: dict[str, Any] | None
) -> None:
    """A row that was never promoted is corrected by its own new revision."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, served_content_sha256(REPORTED)))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, served_content_sha256(CORRECTED)))
    if copy is not None:
        store.shared["pricing/plan"] = copy
    assert _update(report_id=rid, action="resolve", resolution_revision="7").state == "resolved"
    assert store.shared_reads == ["pricing/plan"]


def test_a_document_resolve_reads_no_shared_copy(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document's served revision is the one `document_copy` answers: no memory check."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit(target_kind="document", target_key="docs/plan.md", target_doc_id=DOC_ID).report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (5, "b" * 64))
    store.shared["docs/plan.md"] = RuntimeError("loom.shared was read")
    out = _update(report_id=rid, action="resolve", resolution_revision="5")
    assert (out.state, store.shared_reads) == ("resolved", [])


def test_a_resolve_fails_when_the_shared_copy_cannot_be_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read of the shared copy is never agreement and never a refusal of the
    resolution: the call fails and the report keeps its state and version."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, served_content_sha256(REPORTED)))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, served_content_sha256(CORRECTED)))
    store.shared["pricing/plan"] = BackendUnavailableError("loom.shared could not be read")
    with pytest.raises(BackendUnavailableError, match="could not be read"):
        _update(report_id=rid, action="resolve", resolution_revision="7")
    store.shared["pricing/plan"] = {**_shared_copy(CORRECTED), "value": "{not json"}
    with pytest.raises(json.JSONDecodeError):
        _update(report_id=rid, action="resolve", resolution_revision="7")
    assert (store.rows[rid]["state"], store.rows[rid]["version"]) == ("open", 1)
    assert len(store.inserts) == 1


def test_a_reason_names_the_maintainer_who_wrote_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    # Asked without taking the report: no assignee, but the reason is maria's.
    _update(report_id=rid, action="request_evidence", reason="Which invoice?")
    assert (store.rows[rid]["assignee"], store.rows[rid]["reason_by"]) == ("", "maria")
    _as(monkeypatch, "alice")
    asyncio.run(
        reports_app.handle_knowledge_reports_evidence(
            KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"])
        )
    )
    # The reporter's version carries the reason forward and still names who wrote it.
    row = store.rows[rid]
    assert (row["reason"], row["reason_by"]) == ("Which invoice?", "maria")
    assert row["actor"] == "human:alice"


def test_an_action_without_words_keeps_the_reason_the_report_holds(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=rid, action="take")
    _update(report_id=rid, action="request_evidence", reason="Which invoice?")
    _as(monkeypatch, "alice")
    asyncio.run(
        reports_app.handle_knowledge_reports_evidence(
            KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"])
        )
    )
    # Release, take and a resolution with a target bring no words of their own.
    _as(monkeypatch, "mark", Role.ADMIN)
    _update(report_id=rid, action="release")
    _update(report_id=rid, action="take")
    _target(monkeypatch, (7, "b" * 64))
    _update(report_id=rid, action="resolve", resolution_revision="7")
    row = store.rows[rid]
    assert (row["reason"], row["reason_by"], row["resolution_revision"]) == (
        "Which invoice?",
        "maria",
        "7",
    )
    assert _get(rid).report.reason == "Which invoice?"
    # Reopening says why, and the report is no longer resolved.
    _update(report_id=rid, action="reopen", reason="Section 3 still says $10.")
    row = store.rows[rid]
    assert (row["reason"], row["reason_by"], row["resolution_revision"]) == (
        "Section 3 still says $10.",
        "mark",
        "",
    )


def test_a_stored_worded_resolution_is_served_and_carried_forward(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report resolved with words before a reference was required keeps them: it reads
    with an empty kind, a link carries the words forward under their author, whose
    erasure the write waits for, and no row is rewritten."""
    rid = _missing(monkeypatch)
    linked = _missing(monkeypatch, "No returns page.")
    store.rows[rid].update(
        state="resolved", version=2, resolution_revision="See the billing FAQ.", reason_by="maria"
    )
    _as(monkeypatch, "mark", Role.ADMIN)
    asked = _erasures(monkeypatch, [])
    _update(report_id=rid, related=[linked])
    row = store.rows[rid]
    assert (_reference(row), row["reason_by"]) == (("", "", "", "See the billing FAQ."), "maria")
    assert row["actor"] == "human:mark" and "maria" in (asked[-1] or set())
    report = _get(rid).report
    assert (report.resolution_kind, report.resolution_revision) == ("", "See the billing FAQ.")


def test_a_write_carrying_a_reason_stops_at_its_author_s_erasure(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    linked = _submit(problem="Also the currency.").report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=rid, action="request_evidence", reason="Which invoice?")

    async def maria_erased(org: str, ns: str, since_s: int, people: set[str] | None) -> bool:
        return people is None or "maria" in people

    monkeypatch.setattr("server.knowledge.app.gaps.erasure_since", maria_erased)
    before = len(store.inserts)
    # Both writes copy maria's reason forward: landing after her erasure would restore it.
    _as(monkeypatch, "alice")
    with pytest.raises(ErasureRunningError):
        asyncio.run(
            reports_app.handle_knowledge_reports_evidence(
                KnowledgeReportsEvidenceInput(
                    org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"]
                )
            )
        )
    _as(monkeypatch, "mark", Role.ADMIN)
    with pytest.raises(ErasureRunningError):
        _update(report_id=rid, related=[linked])
    assert len(store.inserts) == before


def test_a_reference_is_checked_on_write_and_on_every_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    store.missing = {"run:gone"}
    for body in ({"evidence": ["run:gone"]}, {"run_id": "gone"}, {"evidence": ["gap:g1"]}):
        # Missing, or a gap only admins read: refused alike, and nothing is filed.
        with pytest.raises(ValidationError, match="was not found"):
            _submit(**body)
    assert store.inserts == []
    rid = _submit(run_id="r1", evidence=["run:r1", "reflection:r1"]).report_id

    def add(refs: list[str]) -> Any:
        return asyncio.run(
            reports_app.handle_knowledge_reports_evidence(
                KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=refs)
            )
        )

    with pytest.raises(ValidationError, match="'run:gone' was not found"):
        add(["run:gone"])
    # What the report already cites is not checked again on a write.
    store.missing = {"reflection:r1", "run:r1"}
    add(["run:r2", "reflection:r1"])
    # A read serves only what the caller can read now.
    report = _get(rid).report
    assert (report.evidence, report.run_id) == (["run:r2"], "")
    assert store.rows[rid]["evidence"] == ["run:r1", "reflection:r1", "run:r2"]


def test_a_report_with_the_sentinel_run_cites_no_run(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SDKs send `run_id` "-" on a call that names no run. Read as a run's id it is
    looked up, not found, and the report is refused with a 422."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    # No run has the id "-": a lookup of one finds nothing.
    store.missing = {"run:-", "run:gone"}
    checked: list[str] = []
    readable = reports_app.report_refs.readable

    async def recorded(row: dict[str, Any], refs: list[str], *, admin: bool) -> list[str]:
        checked.extend(refs)
        return await readable(row, refs, admin=admin)

    monkeypatch.setattr(reports_app.report_refs, "readable", recorded)
    rid = _submit(run_id="-", evidence=["reflection:r1"]).report_id
    assert store.rows[rid]["run_id"] == ""
    assert checked == ["reflection:r1"]
    report = _get(rid).report
    assert (report.run_id, report.evidence) == ("", ["reflection:r1"])
    assert not [ref for ref in checked if ref.startswith("run:")]
    # A run that is named and does not exist is still refused.
    with pytest.raises(ValidationError, match="'run:gone' was not found"):
        _submit(run_id="gone", problem="The plan has no annual price.")
    assert len(store.inserts) == 1


def test_an_update_names_something_to_change(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    with pytest.raises(ValidationError, match="name an action"):
        _update(report_id=rid)
    _as(monkeypatch, "alice")
    other = _submit(problem="Also the currency.").report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    with pytest.raises(ValidationError, match="go with an action"):
        _update(report_id=rid, related=[other], reason="why")
    with pytest.raises(NotFoundError):
        _update(report_id="missing", action="take")


def test_an_update_from_a_stale_version_is_refused(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=rid, action="take")
    with pytest.raises(PreconditionFailedError):
        _update(report_id=rid, action="dismiss", reason="Duplicate.", expected_version=1)
    assert _update(
        report_id=rid, action="dismiss", reason="Duplicate.", expected_version=2
    ).state == ("dismissed")


def test_a_second_writer_is_told_to_retry(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id

    @asynccontextmanager
    async def held_elsewhere(name: str, **_: Any) -> AsyncIterator[bool]:
        assert name == f"knowledge-report:{ORG}:{NS}:{rid}"
        yield False

    monkeypatch.setattr(record_writes.leases, "holding", held_elsewhere)
    _as(monkeypatch, "maria", Role.ADMIN)
    with pytest.raises(OverloadedError):
        _update(report_id=rid, action="take")
    assert len(store.inserts) == 1


def test_only_the_reporter_adds_evidence(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit(evidence=["run:r1"]).report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=rid, action="take")
    _update(report_id=rid, action="request_evidence", reason="Which run?")

    def add(refs: list[str]) -> Any:
        return asyncio.run(
            reports_app.handle_knowledge_reports_evidence(
                KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=refs)
            )
        )

    with pytest.raises(NotFoundError):
        add(["run:r2"])
    _as(monkeypatch, "alice")
    out = add(["run:r2", "run:r1"])
    # Back to the maintainer who took it.
    assert out.state == "taken"
    assert store.rows[rid]["evidence"] == ["run:r1", "run:r2"]
    with pytest.raises(ValidationError):
        add(["bad"])


def test_evidence_on_a_busy_report_says_nothing_to_another_caller(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id

    @asynccontextmanager
    async def held_elsewhere(name: str, **_: Any) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(record_writes.leases, "holding", held_elsewhere)
    # A report another writer holds answers carol as a missing one does, never 503.
    _as(monkeypatch, "carol")
    for report_id in (rid, "f" * 32):
        with pytest.raises(NotFoundError):
            asyncio.run(
                reports_app.handle_knowledge_reports_evidence(
                    KnowledgeReportsEvidenceInput(
                        org=ORG, namespace=NS, report_id=report_id, evidence=["run:r2"]
                    )
                )
            )
    assert len(store.inserts) == 1


def test_the_memory_check_serves_nothing_and_skips_chunk_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers

    class _Row:
        version = 4
        value = {"text": "x"}
        agent, user_id, session_id = "mcp", "-", "-"
        status, requires_review = "proposed", True
        source_trace = ""

    seen: list[str] = []

    async def lookup(
        identity: Any, input: MemoryGetInput, *, usage: bool, wide: bool = True
    ) -> Any:
        seen.append(input.memory_key)
        return _Row()

    monkeypatch.setattr(handlers, "_point_lookup", lookup)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: None)
    body = {"org": ORG, "namespace": NS, "agent": "a"}
    got = asyncio.run(handlers.readable_version(MemoryGetInput(memory_key="k", **body)))
    assert got is not None and got.version == 4 and len(got.content_sha256) == 64
    # The identity of the row found, which may be another agent's than the one asked under.
    assert (got.agent, got.user_id, got.session_id) == ("mcp", "-", "-")
    # What a resolve reads to tell an accepted head from one that awaits review.
    assert (got.status, got.requires_review) == ("proposed", True)
    chunk = MemoryGetInput(memory_key="chunk:1", **body)
    assert asyncio.run(handlers.readable_version(chunk)) is None
    assert seen == ["k"]


def test_a_running_erasure_refuses_a_report(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    asked = _erasures(monkeypatch, [True])
    with pytest.raises(ErasureRunningError):
        _submit(user_id="bob")
    assert store.inserts == [] and asked == [{"alice", "bob"}]


def test_a_write_holds_the_erasers_fence_until_its_send_settles(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    assert store.fences == [[rules.writer_lease_name(ORG)]] and store.marks == [True, False]
    _as(monkeypatch, "maria", Role.ADMIN)
    asked = _erasures(monkeypatch, [])
    landed = store.insert_version

    async def interrupted(row: dict[str, Any], **_: Any) -> None:
        await landed(row)
        raise asyncio.CancelledError

    monkeypatch.setattr(reports_store, "insert_version", interrupted)
    with pytest.raises(asyncio.CancelledError):
        _update(report_id=rid, action="take")
    # Left uncertain: the fence keeps its holder until the send's bound, so an eraser
    # taking it runs after the version lands.
    assert store.marks[-1] is True
    # The maintainer and the reporter are both people a user erasure may name.
    assert asked[0] == {"alice", "maria"}


def test_a_link_to_an_erased_report_does_not_block_new_links(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    first = _submit(problem="One.").report_id
    second = _submit(problem="Two.", related=[first]).report_id
    third = _submit(problem="Three.").report_id
    del store.rows[first]  # erased since it was linked
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=second, related=[third, third])
    assert store.rows[second]["related"] == [first, third]


def test_a_retry_returns_the_report_after_its_target_or_link_is_gone(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    first = _submit(problem="One.").report_id
    second = _submit(problem="Two.", related=[first])
    del store.rows[first]  # the related report was erased
    _target(monkeypatch, None)  # and the target is gone
    again = _submit(problem="Two.", related=[first])
    assert (again.report_id, again.version) == (second.report_id, 1)


@pytest.mark.parametrize("change", ["own copy appears", "mirrored copy is gone"])
def test_a_document_retry_returns_the_report_whichever_copy_is_there_now(
    store: _Store, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    uri = "gdrive:plan"
    copies = _Copies(monkeypatch)
    copies.mirror(uri, SID_A, "Q3 price: $10", 2, readers={"alice"})
    copies.reader = "alice"
    _as(monkeypatch, "alice")
    body = {
        "target_kind": "document",
        "target_key": uri,
        "problem": "The $10 is wrong.",
        **copies.read(uri),
    }
    first = _submit(**body)
    assert store.rows[first.report_id]["target_copy"] == f"{MIRROR}/{SID_A}"
    if change == "own copy appears":
        copies.own(uri, "Q3 price: $12", 5)
    else:
        copies.mirrored.clear()
    again = _submit(**body)
    assert (again.report_id, again.version) == (first.report_id, 1)
    # Nothing is filed against the other copy, and the report keeps the one it was about.
    assert len(store.inserts) == 1
    assert store.rows[first.report_id]["target_copy"] == f"{MIRROR}/{SID_A}"


def test_a_whitespace_only_problem_is_refused(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    with pytest.raises(ValidationError, match="what is wrong or missing"):
        _submit(problem=" \n\t ")
    assert store.inserts == []


@pytest.mark.parametrize(
    ("failure", "refusal"),
    [
        (PersonUnresolved("the directory could not be read"), BackendUnavailableError),
        (PersonUnresolved("tied", tied=True), AuthInsufficientError),
    ],
)
def test_a_reporter_the_directory_cannot_fold_is_refused(
    store: _Store, monkeypatch: pytest.MonkeyPatch, failure: Exception, refusal: type
) -> None:
    _as(monkeypatch, "Alice@Example.test")
    _target(monkeypatch, (3, "a" * 64))

    async def folded(org: str, subject: str) -> str:
        return subject.lower()

    monkeypatch.setattr(record_writes, "folded_person", folded)
    rid = _submit().report_id

    async def unfolded(org: str, subject: str) -> str:
        raise failure

    monkeypatch.setattr(record_writes, "folded_person", unfolded)
    # Never filed or matched under the token's raw spelling.
    with pytest.raises(refusal):
        _submit(problem="Another problem.")
    assert len(store.inserts) == 1
    # A report that exists and one that does not are refused alike.
    for report_id in (rid, "0" * 32):
        with pytest.raises(refusal):
            _get(report_id)
        with pytest.raises(refusal):
            asyncio.run(
                reports_app.handle_knowledge_reports_evidence(
                    KnowledgeReportsEvidenceInput(
                        org=ORG, namespace=NS, report_id=report_id, evidence=["run:r2"]
                    )
                )
            )
    # A maintainer reads every report, so a failed fold costs them only the reporter match.
    _as(monkeypatch, "maria", Role.ADMIN)
    assert _get(rid).found and _get("0" * 32).found is False
    _as(monkeypatch, "Alice@Example.test")
    monkeypatch.setattr(record_writes, "folded_person", folded)
    out = _get(rid)
    assert out.found and out.report.reporter == "alice@example.test"
    assert _submit().report_id == rid and len(store.inserts) == 1


def test_a_service_account_registry_that_cannot_be_read_files_nothing(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import service_accounts
    from server.knowledge.app import people

    async def same(org: str, subject: str) -> str:
        return subject

    monkeypatch.setattr(record_writes, "folded_person", people.folded_person)
    monkeypatch.setattr("server.auth.aliases.login_handle", same)
    service_accounts._creators.clear()
    owners = {"sa:bot": ("alice", "service_account"), "sa:agent-x": ("agent-x", "agent")}
    down = [True]

    async def registry_row(org: str, subject: str, **_: Any) -> dict[str, Any] | None:
        if down[0]:
            raise ConnectionError("registry down")
        creator, kind = owners[subject]
        return {
            "created_by": creator,
            "kind": kind,
            "inherit_creator_grants": True,
            "revoked_at": None,
        }

    monkeypatch.setattr(service_accounts, "_creator_row", registry_row)
    _target(monkeypatch, (3, "a" * 64))
    # A token minted without the creator claim: only the registry names its person.
    _as(monkeypatch, "sa:bot")
    with pytest.raises(BackendUnavailableError):
        _submit()
    assert store.inserts == []
    down[0] = False
    row = store.rows[_submit().report_id]
    assert (row["reporter"], row["written_by"]) == ("alice", "alice")
    # An account the registry confirms has no person behind it reports as itself.
    _as(monkeypatch, "sa:agent-x")
    row = store.rows[_submit().report_id]
    assert (row["reporter"], row["written_by"]) == ("sa:agent-x", "sa:agent-x")
    assert len(store.inserts) == 2


def test_evidence_repeated_from_the_report_does_not_count_toward_the_cap(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    cited = [f"run:r{i}" for i in range(rules.MAX_EVIDENCE)]
    rid = _submit(evidence=cited).report_id
    out = asyncio.run(
        reports_app.handle_knowledge_reports_evidence(
            KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=cited[:3])
        )
    )
    assert out.version == 2 and store.rows[rid]["evidence"] == cited


# ---- a report with no target is resolved by a reference ------------------------------

MISSING = {"kind": "missing", "target_kind": "", "target_key": ""}


class _Readers:
    """The item readers a reference is checked with, each recording what it was asked."""

    def __init__(self) -> None:
        self.memory: list[tuple[str, str, str, str, bool]] = []
        self.documents: list[tuple[str, str, str | None, bool]] = []
        # What each read answers: a row, None, or the error it raises.
        self.row: Any = None
        self.document: Any = None

    async def readable_version(self, input: Any, *, exact: bool = False) -> Any:
        assert (input.org, input.namespace) == (ORG, NS)
        self.memory.append((input.agent, input.user_id, input.session_id, input.memory_key, exact))
        if isinstance(self.row, Exception):
            raise self.row
        return self.row

    async def document_copy(
        self, org: str, namespace: str, source_uri: str, copy: str | None = None, *, publish: bool
    ) -> Any:
        assert (org, namespace) == (ORG, NS)
        self.documents.append((namespace, source_uri, copy, publish))
        return self.document


@pytest.fixture
def readers(monkeypatch: pytest.MonkeyPatch) -> _Readers:
    from server.memory.app import handlers

    r = _Readers()
    monkeypatch.setattr(handlers, "readable_version", r.readable_version)
    monkeypatch.setattr(document_reads, "document_copy", r.document_copy)
    return r


def _head(version: int, agent: str = "docs-bot", user_id: str = "-", **kw: Any) -> ReadableRow:
    """A memory head as `readable_version` answers it: served, awaiting no review."""
    row = {"status": "active", "requires_review": False, "source_trace": "", **kw}
    return ReadableRow(version, served_content_sha256(CORRECTED), agent, user_id, "-", **row)


def _missing(monkeypatch: pytest.MonkeyPatch, problem: str = "No refund policy.") -> str:
    """A missing-knowledge report alice filed, with maria as the admin acting next."""
    _as(monkeypatch, "alice")
    rid = _submit(**MISSING, problem=problem).report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    return str(rid)


def _reference(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        row["resolution_kind"],
        row["resolution_key"],
        row["resolution_agent"],
        row["resolution_revision"],
    )


def _refused_reference(code: str, /, **kw: Any) -> ValidationError:
    """The 422 an update answers, whose detail carries `code` as its `reason`."""
    with pytest.raises(ValidationError) as refused:
        _update(**kw)
    assert refused.value.extra == {"reason": code}, str(refused.value)
    return refused.value


def test_the_reference_migration_constant_names_its_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    name = f"{reports_app.REFERENCE_MIGRATION:03d}_knowledge_report_resolution.sql"
    assert (migrations / name).exists()
    assert [p.name for p in migrations.glob("*_knowledge_report_resolution.sql")] == [name]


def test_a_build_without_the_reference_fields_does_not_refuse_them() -> None:
    """A replica one release behind has none of the three fields. It refuses an unknown
    key of a state-changing op only when the key is close to a field it has, so a name
    close to one would answer `UNKNOWN_ARGUMENT` there, not that build's own rule."""
    from server.transport import arg_check

    new = ("resolution_kind", "resolution_key", "resolution_agent")
    # That build had no `resolution_action` either: it came later.
    later = ("resolution_action",)
    older = sorted(f for f in KnowledgeReportsUpdateInput.model_fields if f not in new + later)
    assert "resolution_revision" in older
    assert [arg_check.closest_field(name, older) for name in new] == [None, None, None]


def test_a_build_without_resolution_action_refuses_it_and_writes_nothing() -> None:
    """A replica one release behind has no `resolution_action`. The name is close to
    `resolution_kind`, so that replica answers `UNKNOWN_ARGUMENT` and writes nothing: a
    removal request is never resolved there without the action it records."""
    from server.transport import arg_check

    older = sorted(f for f in KnowledgeReportsUpdateInput.model_fields if f != "resolution_action")
    assert arg_check.closest_field("resolution_action", older) == "resolution_kind"


@pytest.mark.parametrize("kind", ["memory", "shared", "document"])
def test_a_targetless_resolution_names_a_served_item(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The item is read where every reader of the namespace is served it, and the stored
    and served revision is the one that read found."""
    rid = _missing(monkeypatch)
    key = "docs/refunds.md" if kind == "document" else "policy/refunds"
    agent = "docs-bot" if kind == "memory" else ""
    readers.row = _head(41)
    store.shared[key] = _shared_copy(CORRECTED, agent="another-agent", version=12)
    readers.document = (SimpleNamespace(revision=5), "")
    out = _update(
        report_id=rid,
        action="resolve",
        resolution_kind=kind,
        resolution_key=key,
        resolution_agent=agent,
    )
    assert (out.state, out.version) == ("resolved", 2)
    revision = {"memory": "41", "shared": "12", "document": "5"}[kind]
    assert _reference(store.rows[rid]) == (kind, key, agent, revision)
    # A memory row under the named agent and no user or session, that row alone; the
    # shared copy at the key, read strongly; the namespace's own document, no proof kept.
    assert readers.memory == ([("docs-bot", "-", "-", key, True)] if kind == "memory" else [])
    assert store.shared_reads == ([] if kind == "document" else [key])
    assert store.shared_strong == ([] if kind == "document" else [True])
    assert readers.documents == ([(NS, key, "", False)] if kind == "document" else [])
    report = _get(rid).report
    assert (
        report.resolution_kind,
        report.resolution_key,
        report.resolution_agent,
        report.resolution_revision,
    ) == (kind, key, agent, revision)
    # The queue's rows carry no reference.
    assert "resolution_kind" not in _list()[0].model_dump()


def test_a_shared_reference_stores_the_copy_s_version(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _missing(monkeypatch)
    readers.row = _head(41)
    store.shared["policy/refunds"] = _shared_copy(CORRECTED, version=12)
    _update(
        report_id=rid, action="resolve", resolution_kind="shared", resolution_key="policy/refunds"
    )
    assert _reference(store.rows[rid]) == ("shared", "policy/refunds", "", "12")
    assert readers.memory == []
    # A demoted copy is no copy, and neither is a key the shared layer does not hold.
    other = _missing(monkeypatch, "No returns page.")
    store.shared["policy/returns"] = _shared_copy(CORRECTED, tombstoned_at=datetime(2026, 1, 5))
    for key in ("policy/returns", "policy/none"):
        _refused_reference(
            "reference_gone",
            report_id=other,
            action="resolve",
            resolution_kind="shared",
            resolution_key=key,
        )
    assert (store.rows[other]["state"], store.rows[other]["version"]) == ("open", 1)


@pytest.mark.parametrize(
    "sent",
    [
        {"resolution_revision": "See the billing FAQ."},
        {},
        {"resolution_key": "policy/refunds"},
        {"resolution_agent": "docs-bot", "resolution_revision": "41"},
    ],
    ids=["words", "nothing", "a key with no kind", "an agent and a revision with no kind"],
)
def test_a_targetless_resolution_refuses_words(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch, sent: dict[str, str]
) -> None:
    rid = _missing(monkeypatch)
    said = _refused_reference("reference_missing", report_id=rid, action="resolve", **sent)
    assert "words go in reason" in str(said)
    assert (store.rows[rid]["state"], len(store.inserts)) == ("open", 1)
    assert (readers.memory, readers.documents, store.shared_reads) == ([], [], [])


def test_a_revision_sent_with_a_reference_is_refused(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _missing(monkeypatch)
    readers.row = _head(41)
    _refused_reference(
        "revision_with_reference",
        report_id=rid,
        action="resolve",
        resolution_kind="memory",
        resolution_key="policy/refunds",
        resolution_agent="docs-bot",
        resolution_revision="40",
    )
    assert (store.rows[rid]["resolution_revision"], len(store.inserts)) == ("", 1)
    assert (readers.memory, store.shared_reads) == ([], [])


@pytest.mark.parametrize(
    "sent",
    [
        {"resolution_kind": "memory", "resolution_agent": "docs-bot"},
        {"resolution_kind": "document", "resolution_key": "  "},
        {"resolution_kind": "memory", "resolution_key": "policy/refunds"},
        {"resolution_kind": "memory", "resolution_key": "policy/refunds", "resolution_agent": "*"},
        {"resolution_kind": "shared", "resolution_key": "policy/refunds", "resolution_agent": "a"},
    ],
    ids=["no key", "a blank key", "no agent", "every agent", "an agent beside shared"],
)
def test_a_malformed_reference_is_refused_before_the_gate_and_any_read(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch, sent: dict[str, str]
) -> None:
    rid = _missing(monkeypatch)
    monkeypatch.setattr(reports_app, "require_fleet", _unread)
    _refused_reference("reference_incomplete", report_id=rid, action="resolve", **sent)
    assert (store.rows[rid]["state"], len(store.inserts)) == ("open", 1)
    assert (readers.memory, readers.documents, store.shared_reads) == ([], [], [])


def test_an_agent_of_a_dash_is_an_agent(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _missing(monkeypatch)
    readers.row = _head(41, agent="-")
    named = {"resolution_kind": "memory", "resolution_key": "policy/refunds"}
    _update(report_id=rid, action="resolve", resolution_agent="-", **named)
    assert _reference(store.rows[rid]) == ("memory", "policy/refunds", "-", "41")
    assert readers.memory == [("-", "-", "-", "policy/refunds", True)]


def test_a_key_only_a_user_s_row_holds_names_nothing(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read names no user and no session, and a row a reader answers under a user,
    another agent or a session is refused exactly as an absent key is."""
    rid = _missing(monkeypatch)
    named = {
        "report_id": rid,
        "action": "resolve",
        "resolution_kind": "memory",
        "resolution_key": "policy/refunds",
        "resolution_agent": "docs-bot",
    }
    said = set()
    for found in (
        None,
        _head(41, user_id="bob"),
        _head(41, agent="another-agent"),
        _head(41)._replace(session_id="s1"),
    ):
        readers.row = found
        said.add(str(_refused_reference("reference_gone", **named)))
    assert len(said) == 1 and "served to the whole namespace" in said.pop()
    assert readers.memory == [("docs-bot", "-", "-", "policy/refunds", True)] * 4
    # Refused before the shared copy is read, so nothing is said about that row's head.
    assert (store.shared_reads, store.rows[rid]["state"], len(store.inserts)) == ([], "open", 1)


def test_the_memory_read_of_a_reference_skips_chunk_keys(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real reader: a `chunk:` key names nothing, with no statement."""
    from server.memory.app import handlers

    monkeypatch.setattr(handlers, "_point_lookup", _unread)
    rid = _missing(monkeypatch)
    _refused_reference(
        "reference_gone",
        report_id=rid,
        action="resolve",
        resolution_kind="memory",
        resolution_key="chunk:s1:0",
        resolution_agent="docs-bot",
    )


def test_a_mirrored_copy_names_nothing(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the namespace's own document is read: with any other `copy` the read would
    answer the newest mirrored copy the caller may see, which not every reader is served."""
    rid = _missing(monkeypatch)
    readers.document = None
    said = _refused_reference(
        "reference_gone",
        report_id=rid,
        action="resolve",
        resolution_kind="document",
        resolution_key="gdrive:refunds",
    )
    assert "a mirrored document cannot be named" in str(said)
    assert readers.documents == [(NS, "gdrive:refunds", "", False)]
    assert (store.rows[rid]["state"], len(store.inserts)) == ("open", 1)


def test_a_document_with_no_numbered_revision_stores_zero(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _missing(monkeypatch)
    readers.document = (SimpleNamespace(revision=0), "")
    _update(
        report_id=rid, action="resolve", resolution_kind="document", resolution_key="docs/old.md"
    )
    assert _reference(store.rows[rid]) == ("document", "docs/old.md", "", "0")


def test_a_memory_reference_must_be_accepted_and_promoted(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _missing(monkeypatch)
    named = {
        "report_id": rid,
        "action": "resolve",
        "resolution_kind": "memory",
        "resolution_key": "pricing/plan",
        "resolution_agent": "claude-code",
    }
    for head in (
        _head(41, agent="claude-code", requires_review=True),
        _head(41, agent="claude-code", status="proposed"),
    ):
        readers.row = head
        _refused_reference("not_accepted", **named)
    # The row is served, and the shared copy promoted from it still holds other text.
    readers.row = _head(41, agent="claude-code")
    store.shared["pricing/plan"] = _shared_copy(REPORTED)
    _refused_reference("awaits_promotion", **named)
    assert (store.rows[rid]["state"], len(store.inserts)) == ("open", 1)
    store.shared["pricing/plan"] = _shared_copy(CORRECTED)
    assert _update(**named).state == "resolved"
    assert _reference(store.rows[rid]) == ("memory", "pricing/plan", "claude-code", "41")


def test_a_report_with_a_target_takes_no_reference(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, "b" * 64))
    said = _refused_reference(
        "reference_misplaced",
        report_id=rid,
        action="resolve",
        resolution_revision="7",
        resolution_kind="shared",
        resolution_key="pricing/plan",
    )
    assert "only by a resolve of a report with no target" in str(said)
    assert (store.rows[rid]["state"], len(store.inserts), store.shared_reads) == ("open", 1, [])
    # Without the reference the same resolve is applied, and stores no reference.
    assert _update(report_id=rid, action="resolve", resolution_revision="7").state == "resolved"
    assert _reference(store.rows[rid]) == ("", "", "", "7")


@pytest.mark.parametrize("action", ["take", "dismiss", None])
def test_another_action_takes_no_reference(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch, action: str | None
) -> None:
    """A field dropped silently would apply the action and leave the caller believing the
    report names what it sent. A link with no action is refused the same way."""
    rid = _missing(monkeypatch)
    other = _missing(monkeypatch, "No returns page.")
    _refused_reference(
        "reference_misplaced",
        report_id=rid,
        action=action,
        reason="Covered elsewhere." if action else "",
        related=[] if action else [other],
        resolution_kind="shared",
        resolution_key="policy/refunds",
    )
    row = store.rows[rid]
    assert (row["state"], row["version"], row["related"]) == ("open", 1, [])
    assert store.shared_reads == []


def test_reopen_clears_the_reference(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _missing(monkeypatch)
    readers.row = _head(41)
    _update(
        report_id=rid,
        action="resolve",
        resolution_kind="memory",
        resolution_key="policy/refunds",
        resolution_agent="docs-bot",
    )
    assert _reference(store.rows[rid]) == ("memory", "policy/refunds", "docs-bot", "41")
    _update(report_id=rid, action="reopen", reason="The policy changed again.")
    assert _reference(store.rows[rid]) == ("", "", "", "")
    assert store.rows[rid]["state"] == "open"


def test_a_later_write_carries_the_reference_forward(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _missing(monkeypatch)
    other = _missing(monkeypatch, "No returns page.")
    store.shared["policy/refunds"] = _shared_copy(CORRECTED, version=12)
    _update(
        report_id=rid, action="resolve", resolution_kind="shared", resolution_key="policy/refunds"
    )
    held = ("shared", "policy/refunds", "", "12")
    _update(report_id=rid, related=[other])
    assert (_reference(store.rows[rid]), store.rows[rid]["related"]) == (held, [other])
    # Evidence is added to an open report: the write builds on the stored row all the same.
    store.rows[rid]["state"] = "taken"
    _as(monkeypatch, "alice")
    asyncio.run(
        reports_app.handle_knowledge_reports_evidence(
            KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"])
        )
    )
    assert (_reference(store.rows[rid]), store.rows[rid]["version"]) == (held, 4)


def test_a_reference_without_a_reason_keeps_the_reason_s_author(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reference is a checked address, no one's words: it names no author, so the
    question mark asked stays his until an action brings words of its own."""
    rid = _missing(monkeypatch)
    again = _missing(monkeypatch, "No returns page.")
    _as(monkeypatch, "mark", Role.ADMIN)
    _update(report_id=rid, action="request_evidence", reason="Which page did you expect?")
    _as(monkeypatch, "maria", Role.ADMIN)
    store.shared["policy/refunds"] = _shared_copy(CORRECTED, version=12)
    named = {"resolution_kind": "shared", "resolution_key": "policy/refunds"}
    _update(report_id=rid, action="resolve", **named)
    row = store.rows[rid]
    assert (row["reason"], row["reason_by"], row["actor"]) == (
        "Which page did you expect?",
        "mark",
        "human:maria",
    )
    # A resolve that says why is maria's words.
    _update(report_id=again, action="resolve", reason="Published last week.", **named)
    row = store.rows[again]
    assert (row["reason"], row["reason_by"]) == ("Published last week.", "maria")
    # One that says nothing on a report with no reason names no author at all.
    third = _missing(monkeypatch, "No shipping page.")
    _update(report_id=third, action="resolve", **named)
    assert (store.rows[third]["reason"], store.rows[third]["reason_by"]) == ("", "")


@pytest.mark.parametrize("kind", ["memory", "shared"])
def test_a_reference_read_that_fails_fails_the_resolve(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A failed read is never a found item and never a refusal of the reference."""
    rid = _missing(monkeypatch)
    failure = BackendUnavailableError("the read failed")
    readers.row = failure
    store.shared["policy/refunds"] = failure
    with pytest.raises(BackendUnavailableError, match="the read failed"):
        _update(
            report_id=rid,
            action="resolve",
            resolution_kind=kind,
            resolution_key="policy/refunds",
            resolution_agent="docs-bot" if kind == "memory" else "",
        )
    assert (store.rows[rid]["state"], store.rows[rid]["version"]) == ("open", 1)
    assert len(store.inserts) == 1


def test_a_closed_report_refuses_a_reference_for_its_state(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The state is checked before the gate and the item read, during a rollout too."""
    rid = _missing(monkeypatch)
    _update(report_id=rid, action="dismiss", reason="Out of scope.")
    monkeypatch.setattr(reports_app, "require_fleet", _unread)
    with pytest.raises(ValidationError, match="only by reopen") as refused:
        _update(
            report_id=rid,
            action="resolve",
            resolution_kind="shared",
            resolution_key="policy/refunds",
        )
    assert refused.value.extra == {} and store.shared_reads == []


def test_an_older_replica_blocks_a_reference(
    store: _Store, readers: _Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica below the migration replaces a report's row without the reference's
    columns, so none is written while one is live or the fleet is unread. Nothing else
    waits for it."""
    from server.core import ch

    at = reports_app.REFERENCE_MIGRATION
    fleet = _Fleet([{"deployment": 0, "schema_version": v} for v in (at - 1, at)])
    monkeypatch.setattr(ch, "get_client", lambda: fleet)
    monkeypatch.setattr(reports_app, "require_fleet", _REQUIRE_FLEET)
    rid = _missing(monkeypatch)
    store.shared["policy/refunds"] = _shared_copy(CORRECTED, version=12)
    named = {
        "report_id": rid,
        "action": "resolve",
        "resolution_kind": "shared",
        "resolution_key": "policy/refunds",
    }
    older, unread = list(fleet.rows), []
    for rows in (older, unread):
        fleet.rows = rows
        with pytest.raises(OverloadedError, match=f"runs migration {at} yet") as held:
            _update(**named)
        assert held.value.extra["retry_after_s"] == 30
    # Refused before the item is read, and nothing is written.
    assert (store.shared_reads, len(store.inserts), store.rows[rid]["state"]) == ([], 1, "open")
    # A resolve of a report about an item, and any other action, pass with the same fleet.
    fleet.rows = older
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    about = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    _target(monkeypatch, (7, "b" * 64))
    assert _update(report_id=about, action="resolve", resolution_revision="7").state == "resolved"
    assert _update(report_id=rid, action="take").state == "taken"
    older[0]["schema_version"] = at
    assert _update(**named).state == "resolved"
    assert _reference(store.rows[rid]) == ("shared", "policy/refunds", "", "12")


# ---- a report with no target names the search that found nothing usable --------------

RID = "0b6c1f0e-5d0f-4a39-9f7b-6d1a2c3e4f50"


def _search(**kw: Any) -> dict[str, Any]:
    """A search reference as a caller sends it."""
    return {"request_id": RID, "op": "memory.search", "abstain_code": "below_threshold", **kw}


def _hit(kind: str, key: str, version: int | str = 0) -> dict[str, Any]:
    return {"kind": kind, "key": key, "version": version}


class _Record:
    """loom.read_receipts as the request match reads it: `rows` are receipts of the last
    day as (namespace, kind, item_key, request_id, actor); `calls` what each match asked."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, str, str]] = []
        self.calls: list[tuple[str, str, str, str, list[tuple[str, str]]]] = []
        self.failure: Exception | None = None

    async def request_items(
        self, org: str, namespace: str, request_id: str, actor: str, items: Any, **_: Any
    ) -> set[tuple[str, str]]:
        self.calls.append((org, namespace, request_id, actor, list(items)))
        if self.failure is not None:
            raise self.failure
        asked = (namespace, request_id, actor)
        held = {(kind, key) for ns, kind, key, rid, who in self.rows if (ns, rid, who) == asked}
        return {item for item in items if item in held}


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch) -> _Record:
    from server.memory.store import read_receipts as receipts_store
    from server.settings import settings

    r = _Record()
    monkeypatch.setattr(receipts_store, "request_items", r.request_items)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    return r


def _holders(
    monkeypatch: pytest.MonkeyPatch, live: set[str], deleted: tuple[str, ...] = ()
) -> list[list[str]]:
    """The report's namespace holds a live row at each key of `live` and only deleted rows
    at each of `deleted`; returns the keys each holder read asked about."""
    import server.memory.store as memory_repo

    asked: list[list[str]] = []

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        assert (org, namespace) == (ORG, NS)
        asked.append(list(keys))
        gone = datetime(2026, 1, 1, tzinfo=UTC)
        return [
            {"memory_key": k, "tombstoned_at": None if k in live else gone}
            for k in keys
            if k in live or k in deleted
        ]

    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    return asked


def _filed(
    monkeypatch: pytest.MonkeyPatch, problem: str = "No refund policy.", **search: Any
) -> str:
    """A missing-knowledge report alice filed with a search reference."""
    _as(monkeypatch, "alice")
    return str(_submit(**MISSING, problem=problem, search=_search(**search)).report_id)


def _marks(report: Any) -> dict[str, bool]:
    return {hit.key: hit.recorded for hit in report.search.hits}


def test_a_report_holds_its_search_and_no_query(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every verdict field a caller sends is served back as sent, and the reference takes
    no query text, no digest and no other field."""
    version = 1765400000123456789  # above 2^53
    sent = _search(
        term_leg="timed_out",
        retrieval_risk="abstain",
        degraded=["rerank: input_order_kept (ReadTimeout)"],
        hits=[_hit("memory", "policy/refunds", str(version)), _hit("document", "kb://refunds", 4)],
    )
    _as(monkeypatch, "alice")
    rid = _submit(**MISSING, problem="No refund policy.", search=sent).report_id
    served = _get(rid).report.search.model_dump()
    hits = served.pop("hits")
    assert served == {
        "client_reported": True,
        "request_id": RID,
        "op": "memory.search",
        "abstain_code": "below_threshold",
        "term_leg": "timed_out",
        "retrieval_risk": "abstain",
        "degraded": ["rerank: input_order_kept (ReadTimeout)"],
    }
    memory = {"kind": "memory", "key": "policy/refunds", "version": version}
    document = {"kind": "document", "key": "kb://refunds", "version": 4}
    assert hits == [
        {**memory, "version_text": str(version), "recorded": False},
        {**document, "version_text": "4", "recorded": False},
    ]
    stored = json.loads(store.rows[rid]["search"])
    assert list(stored) == [
        "request_id",
        "op",
        "abstain_code",
        "term_leg",
        "retrieval_risk",
        "degraded",
        "hits",
    ]
    # A report filed with no search holds none and serves none.
    plain = _submit(**MISSING, problem="No returns page.").report_id
    assert store.rows[plain]["search"] == "" and _get(plain).report.search is None
    for extra in (
        {"query": "refund policy"},
        {"query_sha256": "a" * 64},
        {"hits": [{**_hit("memory", "k"), "value": "text"}]},
        {"hits": [_hit("memory", "\ud800")]},
        {"degraded": ["\ud800"]},
        {"hits": [_hit("memory", "k", 2**64)]},
        {"hits": [_hit("memory", f"k{i}") for i in range(21)]},
        {"degraded": ["x"] * 9},
        {"degraded": ["x" * 201]},
    ):
        with pytest.raises(PydanticValidationError):
            _submit(**MISSING, problem="No shipping page.", search=_search(**extra))
    assert len(store.inserts) == 2


def test_a_search_goes_with_a_report_that_names_nothing(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    with pytest.raises(ValidationError, match="goes with a report that names no target") as refused:
        _submit(search=_search(hits=[_hit("memory", "pricing/plan")]))
    assert refused.value.extra == {}
    assert (store.inserts, record.calls) == ([], [])


def test_a_verdict_is_client_reported_with_or_without_a_read_record(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`client_reported` is true whether or not the read record holds the hits: the mark
    is on the hit, and the verdict is the caller's statement either way."""
    hits = [_hit("memory", "policy/refunds"), _hit("document", "kb://refunds")]
    unmatched = _filed(monkeypatch, hits=hits)
    record.rows = [(NS, "memory", "policy/refunds", RID, "alice")]
    matched = _filed(monkeypatch, "No returns page.", hits=hits)
    reports = [_get(unmatched).report, _get(matched).report]
    assert [r.search.client_reported for r in reports] == [True, True]
    assert _marks(reports[0]) == {"policy/refunds": False, "kb://refunds": False}
    assert _marks(reports[1]) == {"policy/refunds": True, "kb://refunds": False}
    # One match for each filing, of its hits, under the report's namespace and request id.
    pairs = [("memory", "policy/refunds"), ("document", "kb://refunds")]
    assert record.calls == [(ORG, NS, RID, "alice", pairs)] * 2
    # A reference with no hit reads nothing and is stored.
    bare = _filed(monkeypatch, "No shipping page.")
    assert len(record.calls) == 2 and _get(bare).report.search.hits == []


def test_a_newer_build_s_abstain_code_is_kept(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes = {
        "abstain_code": "scope_unreadable",
        "term_leg": "deferred",
        "retrieval_risk": "unknown",
    }
    served = _get(_filed(monkeypatch, **codes)).report.search
    assert {name: getattr(served, name) for name in codes} == codes
    for bad in ("Below-Threshold", "x" * 41, "no match"):
        with pytest.raises(PydanticValidationError):
            _submit(**MISSING, problem="No returns page.", search=_search(abstain_code=bad))


def test_a_search_op_outside_the_three_is_refused(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i, op in enumerate(("search.query", "memory.search", "knowledge.search")):
        assert _get(_filed(monkeypatch, f"Gap {i}.", op=op)).report.search.op == op
    for op in ("memory.get", "memory.ask", "", "MEMORY.SEARCH"):
        with pytest.raises(PydanticValidationError):
            _submit(**MISSING, problem="No returns page.", search=_search(op=op))
    assert len(store.inserts) == 3


def test_a_request_id_the_transport_accepts_is_accepted_in_a_report() -> None:
    """The wire model accepts exactly the ids the transport keeps, the one the transport
    makes up included."""
    from server.core.request_ids import CALLER_REQUEST_ID, request_id_from
    from server.knowledge.api.models_reports import KnowledgeReportSearch

    def accepted(request_id: str) -> bool:
        try:
            KnowledgeReportSearch(request_id=request_id, op="memory.search")
        except PydanticValidationError:
            return False
        return True

    made_up = request_id_from("not an id")
    samples = ["a", "A.b_c-9", "x" * 64, made_up, "", "x" * 65, "a b", "a\n", "é", "a/b"]
    in_transport = [bool(CALLER_REQUEST_ID.fullmatch(s)) for s in samples]
    assert [accepted(s) for s in samples] == in_transport
    assert in_transport == [True] * 4 + [False] * 6


def test_a_hit_on_a_mirrored_copy_is_served_to_its_reporter_alone(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document hit is served to a maintainer only as the namespace's own document:
    one that is a mirrored copy is left out, also for a maintainer its access list
    admits, and nothing counts it."""
    copies = _Copies(monkeypatch)
    copies.own("kb://refunds", "Refunds take 14 days.", 2)
    copies.mirror("drive://plan", SID_A, "The plan.", 1, {"alice", "maria"})
    _holders(monkeypatch, set())
    hits = [_hit("document", "drive://plan", 1), _hit("document", "kb://refunds", 2)]
    rid = _filed(monkeypatch, hits=hits)
    assert list(_marks(_get(rid).report)) == ["drive://plan", "kb://refunds"]
    _as(monkeypatch, "maria", Role.ADMIN)
    copies.reader = "maria"
    served = _get(rid).report
    assert [hit.key for hit in served.search.hits] == ["kb://refunds"]
    assert "drive://plan" not in served.model_dump_json()
    # No count and no marker of what was left out.
    assert set(served.search.model_dump()) == {
        "client_reported",
        "request_id",
        "op",
        "abstain_code",
        "term_leg",
        "retrieval_risk",
        "degraded",
        "hits",
    }


def test_a_hit_from_another_namespace_is_served_to_its_reporter_alone(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory hit is served to a maintainer only while the report's namespace holds a
    row at its key that is not deleted: a key of another namespace and one the namespace
    held and deleted are left out on every read."""
    _known(monkeypatch, set())
    keys = ["team-b/secret-plan", "policy/retired", "policy/refunds"]
    rid = _filed(monkeypatch, hits=[_hit("memory", k) for k in keys])
    asked = _holders(monkeypatch, {"policy/refunds"}, deleted=("policy/retired",))
    assert list(_marks(_get(rid).report)) == keys and asked == []
    _as(monkeypatch, "maria", Role.ADMIN)
    served = _get(rid).report
    assert [hit.key for hit in served.search.hits] == ["policy/refunds"]
    assert "team-b/secret-plan" not in served.model_dump_json()
    assert "policy/retired" not in served.model_dump_json()
    assert asked == [sorted(keys)]
    # Checked on every read: a key the namespace stops holding leaves the next answer.
    _holders(monkeypatch, set(), deleted=("policy/refunds",))
    assert _get(rid).report.search.hits == []


def test_a_reader_who_is_neither_reporter_nor_administrator_reads_no_search(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _filed(monkeypatch, hits=[_hit("memory", "policy/refunds")])
    asked = _holders(monkeypatch, {"policy/refunds"})
    _as(monkeypatch, "carol")
    answer = _get(rid)
    assert (answer.found, answer.report, asked) == (False, None, [])
    assert RID not in answer.model_dump_json()
    # The queue serves no search to anyone.
    _as(monkeypatch, "maria", Role.ADMIN)
    [row] = _list()
    assert "search" not in row.model_dump()


def test_another_caller_s_request_id_matches_nothing(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The match is made for the filing token's subject: receipts another caller's read
    left under the same request id mark nothing."""
    hits = [_hit("memory", "policy/refunds"), _hit("document", "kb://refunds")]
    record.rows = [
        (NS, "memory", "policy/refunds", RID, "bob"),
        (NS, "document", "kb://refunds", RID, "bob"),
        # alice's own reads of the item: in another namespace, and under another request.
        ("other-ns", "memory", "policy/refunds", RID, "alice"),
        (NS, "memory", "policy/refunds", "another-request", "alice"),
    ]
    rid = _filed(monkeypatch, hits=hits)
    assert _marks(_get(rid).report) == {"policy/refunds": False, "kb://refunds": False}
    assert [call[3] for call in record.calls] == ["alice"]
    _as(monkeypatch, "bob")
    own = _submit(**MISSING, problem="No refund policy.", search=_search(hits=hits)).report_id
    assert _marks(_get(own).report) == {"policy/refunds": True, "kb://refunds": True}


def test_with_the_read_record_off_no_match_is_read(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    record.rows = [(NS, "memory", "policy/refunds", RID, "alice")]
    rid = _filed(monkeypatch, hits=[_hit("memory", "policy/refunds")])
    assert record.calls == []
    assert _marks(_get(rid).report) == {"policy/refunds": False}


def test_a_repeated_filing_keeps_the_first_search(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same words filed again answer with the report as it stands: the stored
    reference is not replaced, no read record is read, and the answer is not held by the
    gate a first filing with a reference waits for."""
    first = _filed(monkeypatch, hits=[_hit("memory", "policy/refunds")])
    held = store.rows[first]["search"]
    monkeypatch.setattr(reports_app, "require_fleet", _unread)
    record.failure = AssertionError("a repeat read the read record")
    other = _search(request_id="another-request", op="search.query", hits=[_hit("memory", "k2")])
    for search in (other, None):
        again = _submit(**MISSING, problem="No refund policy.", search=search)
        assert (again.report_id, again.version) == (first, 1)
    assert store.rows[first]["search"] == held and len(store.inserts) == 1
    assert len(record.calls) == 1


def test_an_update_carries_the_search_over(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    record.rows = [(NS, "memory", "policy/refunds", RID, "alice")]
    rid = _filed(monkeypatch, hits=[_hit("memory", "policy/refunds")])
    other = _filed(monkeypatch, "No returns page.")
    held = store.rows[rid]["search"]
    assert '"recorded":true' in held
    _as(monkeypatch, "maria", Role.ADMIN)
    _update(report_id=rid, action="take")
    _update(report_id=rid, related=[other])
    assert (store.rows[rid]["version"], store.rows[rid]["search"]) == (3, held)
    # The reporter's evidence builds on the stored row all the same.
    _as(monkeypatch, "alice")
    asyncio.run(
        reports_app.handle_knowledge_reports_evidence(
            KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"])
        )
    )
    assert (store.rows[rid]["version"], store.rows[rid]["search"]) == (4, held)
    # Nothing marks a hit later, and no later write takes a reference.
    assert len(record.calls) == 1
    assert "search" not in KnowledgeReportsUpdateInput.model_fields
    assert "search" not in KnowledgeReportsEvidenceInput.model_fields


def test_the_search_migration_constant_names_its_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    name = f"{reports_app.SEARCH_MIGRATION:03d}_knowledge_report_search.sql"
    assert (migrations / name).exists()
    assert [p.name for p in migrations.glob("*_knowledge_report_search.sql")] == [name]


@pytest.mark.parametrize("failing", ["memory", "document"])
def test_a_failed_holder_read_fails_the_report_read(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A maintainer's read whose holder check cannot be made fails: the hits are never
    served unfiltered, and never dropped as if the namespace held none."""
    import server.memory.store as memory_repo

    hits = [_hit("memory", "policy/refunds"), _hit("document", "kb://refunds")]
    rid = _filed(monkeypatch, hits=hits)
    _holders(monkeypatch, {"policy/refunds"})
    _known(monkeypatch, {"kb://refunds"})
    failure = AsyncMock(side_effect=BackendUnavailableError("the read failed"))
    if failing == "memory":
        monkeypatch.setattr(memory_repo, "rows_at_keys", failure)
    else:
        monkeypatch.setattr(document_reads, "known_documents", failure)
    _as(monkeypatch, "maria", Role.ADMIN)
    with pytest.raises(BackendUnavailableError, match="the read failed"):
        _get(rid)
    # The reporter's own read makes neither check.
    _as(monkeypatch, "alice")
    assert len(_get(rid).report.search.hits) == 2


def test_a_failed_read_record_read_files_the_report_unrecorded(
    store: _Store,
    record: _Record,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The report is the person's act and the mark a hint: a read record that cannot be
    read files the report with every hit unmarked, and says so in one log line and in the
    answer's `degraded`."""
    from server.observability import degradations

    record.rows = [(NS, "memory", "policy/refunds", RID, "alice")]
    record.failure = RuntimeError("the read failed at ch-1:8123")
    with degradations.scoped() as notes, caplog.at_level("WARNING", logger=reports_app.__name__):
        rid = _filed(monkeypatch, hits=[_hit("memory", "policy/refunds")])
    assert (store.rows[rid]["state"], len(store.inserts)) == ("open", 1)
    assert _marks(_get(rid).report) == {"policy/refunds": False}
    assert [r.getMessage().count("no hit marked") for r in caplog.records] == [1]
    # The note names the error's kind, never its text.
    assert notes == ["knowledge: search_hits_unmarked (RuntimeError)"]
    # Nothing marks the hit once the read record answers again.
    record.failure = None
    assert _marks(_get(rid).report) == {"policy/refunds": False} and len(record.calls) == 1


def test_an_older_replica_blocks_a_search_reference(
    store: _Store, record: _Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica below the migration writes a report's next version without the column,
    which drops the reference, so none is stored while one is live or the fleet is
    unread. The same report with no reference is not held."""
    from server.core import ch
    from server.transport import arg_check

    at = reports_app.SEARCH_MIGRATION
    fleet = _Fleet([{"deployment": 0, "schema_version": v} for v in (at - 1, at)])
    monkeypatch.setattr(ch, "get_client", lambda: fleet)
    monkeypatch.setattr(reports_app, "require_fleet", _REQUIRE_FLEET)
    _as(monkeypatch, "alice")
    filing = {**MISSING, "problem": "No refund policy."}
    sent = _search(hits=[_hit("memory", "policy/refunds")])
    older: list[dict[str, Any]] = list(fleet.rows)
    unread: list[dict[str, Any]] = []
    for rows in (older, unread):
        fleet.rows = rows
        with pytest.raises(OverloadedError, match=f"runs migration {at} yet") as held:
            _submit(**filing, search=sent)
        assert held.value.extra["retry_after_s"] == 30
    # Refused before the read record is read, and nothing is stored.
    assert (record.calls, store.inserts) == ([], [])
    fleet.rows = older
    plain = _submit(**filing)
    assert (plain.state, store.rows[plain.report_id]["search"]) == ("open", "")
    older[0]["schema_version"] = at
    with_search = _submit(**{**filing, "problem": "No returns page."}, search=sent)
    assert json.loads(store.rows[with_search.report_id]["search"])["request_id"] == RID
    # A build without the field names it in `ignored_args`: no field it has is close
    # enough for it to answer UNKNOWN_ARGUMENT.
    fields = sorted(f for f in KnowledgeReportsSubmitInput.model_fields if f != "search")
    assert arg_check.closest_field("search", fields) is None


# ---- removal requests: the domain rule ----------------------------------------------

ERASURE_ID = "3f1c2f0e-7b0a-4c59-9d0e-2a4c8f1e5b77"


def test_the_removal_request_migration_constant_names_its_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    name = f"{rules.REMOVAL_REQUEST_MIGRATION:03d}_report_resolution_action.sql"
    assert [p.name for p in migrations.glob("*_report_resolution_action.sql")] == [name]


@pytest.mark.parametrize(
    ("action", "kind", "ref", "reason"),
    [
        ("resolve", "excluded", "", ""),
        ("resolve", "deleted_for_good", "", ""),
        ("resolve", "deleted_for_good", "r_7", ""),
        ("resolve", "rule_added", "r_1", ""),
        ("resolve", "rule_added", "r_4294967295", ""),
        ("resolve", "speaker_erasure", ERASURE_ID, ""),
        ("dismiss", "declined", "", "kept for the audit"),
        ("dismiss", "declined", "", "x" * rules.DECLINE_REASON_CHARS),
    ],
)
def test_each_resolution_action_that_fits_is_accepted(
    action: str, kind: str, ref: str, reason: str
) -> None:
    rules.check_resolution_action(action, resolution_kind=kind, ref=ref, reason=reason)


@pytest.mark.parametrize(
    ("action", "kind", "ref", "reason"),
    [
        # A rule id is r_<n>, n a UInt32 above 0.
        ("resolve", "rule_added", "r_abc123", ""),
        ("resolve", "rule_added", "r_0", ""),
        ("resolve", "rule_added", "r_", ""),
        ("resolve", "rule_added", "r_4294967296", ""),
        ("resolve", "rule_added", "", ""),
        ("resolve", "excluded", "r_1", ""),
        ("resolve", "excluded", "anything", ""),
        ("resolve", "deleted_for_good", ERASURE_ID, ""),
        ("resolve", "speaker_erasure", "r_1", ""),
        ("resolve", "speaker_erasure", "", ""),
        ("dismiss", "declined", "", ""),
        ("dismiss", "declined", "", "   "),
        ("dismiss", "declined", "r_1", "why"),
        # The wrong action for the kind.
        ("dismiss", "excluded", "", ""),
        ("resolve", "declined", "", "why"),
        ("take", "excluded", "", ""),
        # A reason goes with declined alone.
        ("resolve", "excluded", "", "a note"),
    ],
)
def test_a_resolution_action_that_does_not_fit_is_refused(
    action: str, kind: str, ref: str, reason: str
) -> None:
    with pytest.raises(rules.ReportRefused) as refused:
        rules.check_resolution_action(action, resolution_kind=kind, ref=ref, reason=reason)
    assert refused.value.reason == "resolution_action_mismatch"


def test_a_stored_action_keeps_its_address_and_reads_without_it() -> None:
    stored = rules.resolution_action_text("deleted_for_good", "r_7", "", "zoom://acme/abc")
    assert json.loads(stored) == {
        "kind": "deleted_for_good",
        "ref": "r_7",
        "reason": "",
        "address": "zoom://acme/abc",
    }
    assert rules.parse_resolution_action(stored) == {
        "kind": "deleted_for_good",
        "ref": "r_7",
        "reason": "",
        "address": "zoom://acme/abc",
        "saga": "",
    }
    assert rules.parse_resolution_action("") is None
    assert rules.parse_resolution_action("not json") is None
    served = reports_app.served_action(stored)
    assert served is not None and served.model_dump() == {
        "kind": "deleted_for_good",
        "ref": "r_7",
        "reason": "",
    }


def test_submit_files_no_removal_request() -> None:
    """`knowledge.reports.submit` keeps the writer's three kinds: a removal request is
    asked with `knowledge.reports.request_removal`, a viewer's op."""
    body = {"org": ORG, "namespace": NS, "kind": "remove", "problem": "Take it out."}
    with pytest.raises(PydanticValidationError, match="kind"):
        KnowledgeReportsSubmitInput(**body)


# ---- under the Postgres authority ------------------------------------------------------


class _Heads:
    """The store's reports as Postgres heads: a first version is an insert a filing of the
    same report meets, a later one lands only while the head is at the version it read.
    `moves` are changes another writer makes to a head just before a write lands."""

    def __init__(self, store: _Store) -> None:
        self.store = store
        self.moves: list[dict[str, Any]] = []
        self.people: list[set[str]] = []

    async def committed(
        self, org: str, namespace: str, started_s: int, people: set[str], **kw: Any
    ) -> Any:
        assert (kw["lock_key"], kw["busy"]) == (pg.REPORTS_LOCK_KEY, pg_reports.ReportsBusy)
        self.people.append(set(people))
        return await kw["write"](None)

    def _move(self, report_id: str) -> None:
        if self.moves:
            head = self.store.rows[report_id]
            head.update(self.moves.pop(0), version=head["version"] + 1)

    async def insert_new(self, conn: Any, row: dict[str, Any]) -> int | None:
        if row["report_id"] in self.store.rows:
            return None
        await self.store.insert_version(row)
        return 1

    async def update_at_version(self, conn: Any, row: dict[str, Any], read_version: int) -> bool:
        self._move(row["report_id"])
        if self.store.rows[row["report_id"]]["version"] != read_version:
            return False
        await self.store.insert_version(row)
        return True


@pytest.fixture
def heads(store: _Store, monkeypatch: pytest.MonkeyPatch) -> _Heads:
    """The Postgres authority over `store`: no claim, no write fence."""
    h = _Heads(store)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(record_writes, "committed", h.committed)
    monkeypatch.setattr(pg_reports, "insert_new", h.insert_new)
    monkeypatch.setattr(pg_reports, "update_at_version", h.update_at_version)
    monkeypatch.setattr(pg_reports, "copied", AsyncMock(return_value=False))

    def no_claim(name: str) -> Any:
        raise AssertionError(f"a claim under the Postgres authority: {name}")

    monkeypatch.setattr(record_writes, "claim", no_claim)
    return h


def test_a_postgres_filing_inserts_the_head_with_no_claim_or_fence(
    store: _Store, heads: _Heads, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    out = _submit()
    assert (out.state, out.version) == ("open", 1)
    [row] = store.inserts
    assert (row["report_id"], row["reporter"], row["actor"]) == (
        out.report_id,
        "alice",
        "human:alice",
    )
    assert heads.people == [{"alice", "-"}] and store.fences == []


def test_a_postgres_filing_that_meets_the_same_filing_answers_its_head(
    store: _Store, heads: _Heads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a filing whose insert met the report's head answers 'open' at version 1:
    the head another filing left, maybe taken since, is the answer."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    taken = {**store.rows[rid], "state": "taken", "version": 2}
    calls = iter([None, dict(taken)])

    async def latest(org: str, namespace: str, report_id: str, **_: Any) -> Any:
        # The early read finds nothing: the other filing lands between it and the insert.
        return next(calls)

    monkeypatch.setattr(reports_store, "latest", latest)
    out = _submit()
    assert (out.report_id, out.state, out.version) == (rid, "taken", 2)
    assert len(store.inserts) == 1


def test_a_postgres_update_that_finds_the_head_moved_decides_again_from_it(
    store: _Store, heads: _Heads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an update writes over a head another write moved, losing that write, or
    answers busy at the first move instead of reading the head again."""
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    heads.moves.append({"evidence": ["run:r9"]})
    out = _update(report_id=rid, action="take")
    assert (out.state, out.version) == ("taken", 3)
    row = store.rows[rid]
    assert (row["assignee"], row["evidence"]) == ("maria", ["run:r9"])
    assert [r["version"] for r in store.inserts] == [1, 3] and store.fences == []


def test_a_postgres_update_keeps_its_expected_version_across_a_moved_head(
    store: _Store, heads: _Heads, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    _as(monkeypatch, "maria", Role.ADMIN)
    heads.moves.append({"state": "taken", "assignee": "bob"})
    with pytest.raises(PreconditionFailedError, match="at version 2"):
        _update(report_id=rid, action="dismiss", reason="Duplicate.", expected_version=1)
    assert len(store.inserts) == 1


def test_a_postgres_change_whose_head_keeps_moving_answers_busy(
    store: _Store, heads: _Heads, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit().report_id
    heads.moves.extend({"related": []} for _ in range(2))
    # No wait: the first moved head is the last one read.
    monkeypatch.setattr(record_writes, "CLAIM_WAIT_S", 0.0)
    _as(monkeypatch, "maria", Role.ADMIN)
    with pytest.raises(OverloadedError):
        _update(report_id=rid, action="take")
    _as(monkeypatch, "alice")
    with pytest.raises(OverloadedError):
        asyncio.run(
            reports_app.handle_knowledge_reports_evidence(
                KnowledgeReportsEvidenceInput(
                    org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"]
                )
            )
        )
    assert len(store.inserts) == 1


def test_postgres_evidence_reads_the_head_again_and_tells_no_one_else_it_exists(
    store: _Store, heads: _Heads, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _target(monkeypatch, (3, "a" * 64))
    rid = _submit(evidence=["run:r1"]).report_id
    heads.moves.append({"evidence": ["run:r1", "run:r3"]})
    out = asyncio.run(
        reports_app.handle_knowledge_reports_evidence(
            KnowledgeReportsEvidenceInput(org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"])
        )
    )
    assert out.version == 3 and store.rows[rid]["evidence"] == ["run:r1", "run:r3", "run:r2"]
    _as(monkeypatch, "carol")
    with pytest.raises(NotFoundError):
        asyncio.run(
            reports_app.handle_knowledge_reports_evidence(
                KnowledgeReportsEvidenceInput(
                    org=ORG, namespace=NS, report_id=rid, evidence=["run:r2"]
                )
            )
        )
