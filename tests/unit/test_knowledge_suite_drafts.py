"""Draft cases of a regression suite: a writer files a case for the suite that covers a
memory key and is answered its id alone, a draft is pending until a maintainer publishes
a case under its id or dismisses it, a taken draft keeps the origin its drafter stored,
and no draft text reaches a listing, a count or the audit log."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import machines
from server.core import instances
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_suites import (
    KnowledgeSuitesAddDraftInput,
    KnowledgeSuitesAddDraftOutput,
    KnowledgeSuitesDismissDraftsInput,
    KnowledgeSuitesGetInput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesPublishInput,
    SuiteCase,
    SuiteCaseDraft,
)
from server.knowledge.app import suite_drafts as drafts_app
from server.knowledge.app import suites as suites_app
from server.knowledge.domain import suites as domain
from server.knowledge.store import suite_drafts as store
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS, op_toolsets
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ADMIN = principal("admin", namespaces=("ns",), subject="lead@example.com", service_account=False)
WRITER = principal("writer", namespaces=("ns",), subject="sa:agent")
AT = datetime(2026, 10, 21, 12, 0, 0)
DRAFT_ID = re.compile(r"draft-[0-9a-f]{12}")
_FLEET_AT = machines.fleet_at  # the gate itself: `tables` replaces it on the handlers


class _Tables:
    """loom.knowledge_suites and loom.knowledge_suite_drafts for one namespace, as the
    store functions read them. The pending rule of the real statements is checked on
    clickhouse-local below."""

    def __init__(self) -> None:
        self.revisions: list[dict[str, Any]] = []
        self.drafts: list[dict[str, Any]] = []
        # each call of `pending`, the read that selects draft text, with the ids it named
        self.text_reads: list[list[str] | None] = []

    def _newest(self, suite: str) -> dict[str, Any] | None:
        rows = [r for r in self.revisions if r["suite"] == suite]
        return max(rows, key=lambda r: r["revision"]) if rows else None

    async def heads(self, org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        newest = [self._newest(s) for s in sorted({r["suite"] for r in self.revisions})]
        return [r for r in newest if r]

    selections = heads

    async def head(
        self, org: str, namespace: str, suite: str, revision: int = 0
    ) -> dict[str, Any] | None:
        if not revision:
            return self._newest(suite)
        rows = [r for r in self.revisions if (r["suite"], r["revision"]) == (suite, revision)]
        return rows[0] if rows else None

    async def insert_revisions(self, rows: list[dict[str, Any]]) -> None:
        self.revisions.extend({**row, "written_at": AT} for row in rows)

    async def insert_rows(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            at = AT + timedelta(seconds=len(self.drafts))
            self.drafts.append({**row, "drafted_at": at})

    def _pending(self, suite: str) -> list[dict[str, Any]]:
        rows = [r for r in self.drafts if r["suite"] == suite]
        gone = {i for r in self.revisions if r["suite"] == suite for i in r["case_ids"]}
        gone |= {r["case_id"] for r in rows if not r["content"]}  # dismissed
        return [r for r in rows if r["content"] and r["case_id"] not in gone]

    async def pending(
        self, org: str, namespace: str, suite: str, case_ids: Any = None
    ) -> list[dict[str, Any]]:
        self.text_reads.append(None if case_ids is None else list(case_ids))
        return [r for r in self._pending(suite) if case_ids is None or r["case_id"] in case_ids]

    async def pending_counts(self, org: str, namespace: str, suite: str = "") -> dict[str, int]:
        names = {r["suite"] for r in self.drafts if not suite or r["suite"] == suite}
        return {s: len(self._pending(s)) for s in sorted(names) if self._pending(s)}

    async def pending_ids(self, org: str, namespace: str, suite: str, case_ids: Any) -> list[str]:
        return sorted(r["case_id"] for r in self._pending(suite) if r["case_id"] in case_ids)


@pytest.fixture
def tables(monkeypatch: pytest.MonkeyPatch) -> _Tables:
    held = _Tables()
    for name in ("heads", "head"):
        monkeypatch.setattr(suites_app.suite_stores.suites_repo, name, getattr(held, name))
    monkeypatch.setattr(suites_app.suite_stores.suites_repo, "insert_rows", held.insert_revisions)
    monkeypatch.setattr(drafts_app.suite_stores.suites_repo, "selections", held.selections)
    for name in ("insert_rows", "pending", "pending_counts", "pending_ids"):
        monkeypatch.setattr(store, name, getattr(held, name))

    @asynccontextmanager
    async def _held(*a: Any, **k: Any) -> AsyncIterator[bool]:
        yield True

    async def _fleet(ch: Any, migration: int) -> bool:
        return True

    async def _every_run(org: str, pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
        return set(pairs)

    monkeypatch.setattr(suites_app.leases, "holding", _held)
    monkeypatch.setattr(machines, "fleet_at", _fleet)
    monkeypatch.setattr(suites_app, "get_client", lambda: object())
    monkeypatch.setattr(drafts_app, "get_client", lambda: object())
    monkeypatch.setattr(suites_app, "existing_run_ids", _every_run)
    return held


def _draft(kind: str = "expect", **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"kind": kind, "prompt": "How long is the refund window?"}
    if kind == "expect":
        base["expectation"] = "Thirty days from delivery."
    if kind == "must_not_state":
        base["withdrawn"] = "Refunds take ninety days."
    return {**base, **fields}


def _case(case_id: str = "refund-window", **fields: Any) -> dict[str, Any]:
    return {"case_id": case_id, **_draft(**fields)}


def _add(
    case: dict[str, Any] | None = None, *, key: str = "billing/refunds", auth: Any = WRITER
) -> Any:
    body = KnowledgeSuitesAddDraftInput(
        org="o", namespace="ns", memory_key=key, case=_draft() if case is None else case
    )
    with acting_as(auth):
        return asyncio.run(drafts_app.handle_knowledge_suites_add_draft(body))


def _dismiss(*case_ids: str, suite: str = "billing") -> int:
    body = KnowledgeSuitesDismissDraftsInput(
        org="o", namespace="ns", suite=suite, case_ids=list(case_ids)
    )
    with acting_as(ADMIN):
        out = asyncio.run(drafts_app.handle_knowledge_suites_dismiss_drafts(body))
    return int(out.dismissed)


def _publish(
    expected: int,
    cases: list[dict[str, Any]] | None = None,
    *,
    suite: str = "billing",
    keys: tuple[str, ...] = ("billing/refunds",),
    prefixes: tuple[str, ...] = (),
) -> Any:
    body = KnowledgeSuitesPublishInput(
        org="o",
        namespace="ns",
        suite=suite,
        expected_revision=expected,
        memory_keys=list(keys),
        memory_key_prefixes=list(prefixes),
        cases=[_case()] if cases is None else cases,
    )
    with acting_as(ADMIN):
        return asyncio.run(suites_app.handle_knowledge_suites_publish(body))


def _get(suite: str = "billing", revision: int = 0) -> Any:
    body = KnowledgeSuitesGetInput(org="o", namespace="ns", suite=suite, revision=revision)
    with acting_as(ADMIN):
        return asyncio.run(suites_app.handle_knowledge_suites_get(body))


def _list() -> Any:
    with acting_as(ADMIN):
        return asyncio.run(
            suites_app.handle_knowledge_suites_list(
                KnowledgeSuitesListInput(org="o", namespace="ns")
            )
        )


def test_add_draft_answers_the_id_alone(tables: _Tables) -> None:
    _publish(0)
    out = _add()
    # the id and nothing else: no suite name, no case, no count
    assert set(KnowledgeSuitesAddDraftOutput.model_fields) == {"case_id"}
    assert out.model_dump() == {"case_id": out.case_id} and DRAFT_ID.fullmatch(out.case_id)
    assert "billing" not in out.model_dump_json()
    [row] = tables.drafts
    assert (row["suite"], row["case_id"], row["drafted_by"]) == (
        "billing",
        out.case_id,
        "process:sa:agent",
    )
    stored = json.loads(row["content"])
    assert stored == {**_draft(), "case_id": out.case_id, "withdrawn": "", "origin": []}
    # a second draft of the same case is another draft under another id
    assert _add().case_id != out.case_id and len(tables.drafts) == 2


@pytest.mark.parametrize(
    ("case", "names"),
    [
        (_draft(expectation=""), "'expect' needs `expectation`"),
        (_draft(expectation="  "), "'expect' needs `expectation`"),
        (_draft("must_not_state", withdrawn=""), "'must_not_state' needs `withdrawn`"),
        (_draft(withdrawn="Refunds take ninety days."), "`withdrawn` belongs"),
        (_draft("decline", withdrawn="Refunds take ninety days."), "`withdrawn` belongs"),
    ],
)
def test_a_draft_is_checked_as_a_case(tables: _Tables, case: dict[str, Any], names: str) -> None:
    _publish(0)
    with pytest.raises(ValidationError, match=names) as refused:
        _add(case)
    assert "ninety days" not in str(refused.value)  # the message names the field, not its text
    assert tables.drafts == []
    # the rule a publish applies to the same case
    with pytest.raises(ValidationError, match=names):
        _publish(1, [_case(), {"case_id": "new", **case}])
    # each kind with its field is stored
    for kind in ("expect", "decline", "must_not_state"):
        _add(_draft(kind))
    assert [json.loads(r["content"])["kind"] for r in tables.drafts] == [
        "expect",
        "decline",
        "must_not_state",
    ]


def test_a_draft_holds_the_fields_of_a_case_without_its_id() -> None:
    """A bound changed on one model alone stores drafts a publish refuses, or drafts
    `get` cannot serve as cases. A draft pins no evidence: a maintainer pins a case
    when publishing it."""
    case, draft = SuiteCase.model_json_schema(), SuiteCaseDraft.model_json_schema()
    del case["properties"]["case_id"], case["properties"]["pins"]
    del case["$defs"]["SuitePin"]
    case["required"].remove("case_id")
    for part in ("properties", "required", "$defs"):
        assert draft[part] == case[part], part
    assert list(draft["properties"]) == ["kind", "prompt", "expectation", "withdrawn", "origin"]


def test_a_key_no_suite_covers_is_not_found(tables: _Tables) -> None:
    for key in ("billing/refunds", "anything"):  # a namespace with no suite
        with pytest.raises(NotFoundError, match="no regression suite covers this key"):
            _add(key=key)
    _publish(0, prefixes=("plans/",))
    for key in ("billing/refund", "plans", "shipping/eta"):  # beside what the suite covers
        with pytest.raises(NotFoundError, match="no regression suite covers this key") as refused:
            _add(key=key)
        assert "billing" not in str(refused.value).replace(key, "")
    assert DRAFT_ID.fullmatch(_add(key="plans/annual").case_id)
    # a retired suite covers nothing
    _publish(1, keys=())
    with pytest.raises(NotFoundError):
        _add()
    assert len(tables.drafts) == 1


# --- the pending rule, on clickhouse-local -------------------------------------------


def _row(
    case_id: str, at: str, *, content: str = "{}", suite: str = "billing", ns: str = "ns"
) -> str:
    return (
        "INSERT INTO loom.knowledge_suite_drafts (org, namespace, suite, case_id, content, "
        "drafted_by, drafted_at) VALUES "
        f"('o', '{ns}', '{suite}', '{case_id}', '{content}', 'process:sa:agent', '{at}')"
    )


def _revision(revision: int, case_ids: list[str], *, suite: str = "billing") -> str:
    return (
        "INSERT INTO loom.knowledge_suites (org, namespace, suite, revision, memory_keys, "
        "memory_key_prefixes, case_ids, case_kinds, cases, written_by, written_at) VALUES "
        f"('o', 'ns', '{suite}', {revision}, ['k'], [], {case_ids}, "
        f"{['expect'] * len(case_ids)}, '[]', 'human:lead', '2026-10-21 10:00:00.000')"
    )


_DAY = "2026-10-22 09:0{}:00.000"


def _seeded(*more: str) -> LocalCH:
    """Two suites of `ns`, each with one pending draft, beside drafts that were
    dismissed or taken and a draft of another namespace; then `more`."""
    day = _DAY
    return LocalCH(
        ddl("knowledge_suites"),
        ddl("knowledge_suite_drafts"),
        _row("draft-aaaaaaaaaaa1", day.format(1), content='{"p":"first"}'),
        _row("draft-aaaaaaaaaaa2", day.format(2)),
        _row("draft-aaaaaaaaaaa3", day.format(3)),
        _row("draft-aaaaaaaaaaa4", day.format(4)),
        _row("draft-aaaaaaaaaaa5", day.format(5)),
        _row("draft-aaaaaaaaaaa6", day.format(6)),
        # 2: dismissed later. 3: dismissed in the millisecond it was filed. 6: dismissed
        # through a replica whose clock is behind the one that filed it.
        _row("draft-aaaaaaaaaaa2", day.format(8), content=""),
        _row("draft-aaaaaaaaaaa3", day.format(3), content=""),
        _row("draft-aaaaaaaaaaa6", day.format(0), content=""),
        # 4: taken by revision 1 and removed by revision 2. 5: held by the head.
        _revision(1, ["draft-aaaaaaaaaaa4", "refund-window"]),
        _revision(2, ["draft-aaaaaaaaaaa5", "refund-window"]),
        # another suite holds draft 1's id and has a draft of its own; another namespace
        _revision(1, ["draft-aaaaaaaaaaa1"], suite="shipping"),
        _row("draft-bbbbbbbbbbb1", day.format(1), suite="shipping"),
        _row("draft-cccccccccccc", day.format(1), ns="other"),
        *more,
    )


@needs_clickhouse
def test_a_draft_is_pending_until_taken_or_dismissed() -> None:
    local = _seeded()
    pending = asyncio.run(store.pending("o", "ns", "billing", ch=local))
    assert [(r["case_id"], r["content"], r["drafted_by"]) for r in pending] == [
        ("draft-aaaaaaaaaaa1", '{"p":"first"}', "process:sa:agent")
    ]
    assert pending[0]["drafted_at"].startswith("2026-10-22 09:01:00")
    assert asyncio.run(store.pending_counts("o", "ns", ch=local)) == {"billing": 1, "shipping": 1}
    assert asyncio.run(store.pending_counts("o", "ns", "shipping", ch=local)) == {"shipping": 1}
    every = [f"draft-aaaaaaaaaaa{n}" for n in range(1, 7)] + ["draft-bbbbbbbbbbb1", "unknown"]
    assert asyncio.run(store.pending_ids("o", "ns", "billing", every, ch=local)) == [
        "draft-aaaaaaaaaaa1"
    ]
    named = asyncio.run(store.pending("o", "ns", "billing", every[1:], ch=local))
    assert named == []


@needs_clickhouse
def test_the_suites_with_pending_drafts_come_oldest_draft_first_with_the_whole_count() -> None:
    """Fails when a dismissed or a taken draft counts for its suite, when the suites
    leave the order of their oldest pending draft, when the total is the page's and not
    the namespace's, or when another namespace's suite is read."""
    # A second pending draft of `shipping`, filed before every other draft.
    local = _seeded(_row("draft-bbbbbbbbbbb2", _DAY.format(0), suite="shipping"))
    rows = asyncio.run(store.pending_suites("o", "ns", limit=10, ch=local))
    assert [(r["suite"], int(r["pending"]), int(r["total"])) for r in rows] == [
        ("shipping", 2, 2),
        # Of its six drafts one is pending: three are dismissed and two were taken.
        ("billing", 1, 2),
    ]
    assert [str(r["oldest_at"])[:19] for r in rows] == [
        "2026-10-22 09:00:00",
        "2026-10-22 09:01:00",
    ]
    assert [set(r) for r in rows] == [{"suite", "pending", "oldest_at", "total"}] * 2
    # The total is the namespace's, whatever the page holds.
    first = asyncio.run(store.pending_suites("o", "ns", limit=1, ch=local))
    assert [(r["suite"], int(r["total"])) for r in first] == [("shipping", 2)]
    # Two suites whose oldest drafts were filed together are ordered by name.
    tied = _seeded()
    assert [
        r["suite"] for r in asyncio.run(store.pending_suites("o", "ns", limit=10, ch=tied))
    ] == [
        "billing",
        "shipping",
    ]
    other = asyncio.run(store.pending_suites("o", "other", limit=10, ch=local))
    # The other namespace's draft is of the suite its row names, and none of `ns`.
    assert [(r["suite"], int(r["pending"]), int(r["total"])) for r in other] == [("billing", 1, 1)]
    assert asyncio.run(store.pending_suites("o", "none", limit=10, ch=local)) == []


def test_the_read_of_suites_with_pending_drafts_selects_no_draft_text() -> None:
    """Fails when the statement selects `content`, the column that holds a draft's
    text, or binds the scope or the limit into its text."""
    ch = RecordingCH().on("FROM loom.knowledge_suite_drafts", [])
    assert asyncio.run(store.pending_suites("o", "ns", limit=7, ch=ch)) == []
    (sent,) = ch.statements("FROM loom.knowledge_suite_drafts")
    assert sent.params == {"org": "o", "ns": "ns", "lim": 7}
    assert "content" not in sent.sql.replace("empty(content)", "")
    assert sent.sql.count("empty(content)") == 1
    assert sent.sql.endswith("ORDER BY oldest_at, suite LIMIT {lim:UInt32}")


def test_a_full_draft_tray_refuses_a_draft(tables: _Tables) -> None:
    _publish(0)
    ids = [_add().case_id for _ in range(domain.MAX_PENDING_DRAFTS)]
    with pytest.raises(PreconditionFailedError, match="a maintainer adds or dismisses") as refused:
        _add()
    assert "billing" not in str(refused.value).replace("billing/refunds", "")
    assert len(tables.drafts) == domain.MAX_PENDING_DRAFTS
    # a dismissal makes room, and so does a publish that takes a draft
    assert _dismiss(ids[0]) == 1
    _add()
    with pytest.raises(PreconditionFailedError):
        _add()
    assert _publish(1, [_case(), _case(ids[1])]).written is True
    assert DRAFT_ID.fullmatch(_add().case_id)
    assert _list().suites[0].pending_drafts == domain.MAX_PENDING_DRAFTS


def test_a_draft_stores_a_report_origin_in_the_run_position(tables: _Tables) -> None:
    """Fails when a draft stores a report under a key of its own, which a publish by a
    build that knows only runs would drop, or stores an entry that names no run and no
    report."""
    report = "0123456789abcdef0123456789abcdef"
    in_run_position = [
        {"namespace": "team", "run_id": "report:" + report},
        {"namespace": "team", "run_id": "run-1"},
    ]
    _publish(0)
    sent = [{"namespace": "team", "report_id": report}, {"namespace": "team", "run_id": "run-1"}]
    draft_id = _add(_draft(origin=[*sent, sent[0]])).case_id
    assert json.loads(tables.drafts[0]["content"])["origin"] == in_run_position
    assert "report_id" not in tables.drafts[0]["content"]
    # the rules of a published case's entry, naming the draft
    one = r"`case`: an `origin` entry names a run .* exactly one"
    for entry, names in (
        ({"namespace": "team"}, one),
        ({**sent[0], "run_id": "run-1"}, one),
        (
            {"namespace": "team", "run_id": "report:" + report},
            r"`case`: a `run_id` cannot start with `report:`",
        ),
    ):
        with pytest.raises(ValidationError, match=names):
            _add(_draft(origin=[entry]))
    assert len(tables.drafts) == 1
    # a publish that takes the draft keeps the report where the drafter stored it
    assert _publish(1, [_case(), _case(draft_id)]).written is True
    by_id = {c["case_id"]: c for c in json.loads(tables.revisions[-1]["cases"])}
    assert by_id[draft_id]["origin"] == in_run_position


def test_a_taken_draft_keeps_the_origin_its_drafter_stored(
    tables: _Tables, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Gate:  # the maintainer reads `team` and not `private`
        def __init__(self, auth: Any, org: str) -> None:
            pass

        async def admits(self, namespace: str, role: Any) -> bool:
            return namespace == "team"

    monkeypatch.setattr(suites_app, "CachedGate", _Gate)
    origin = [{"namespace": "team", "run_id": "run-1"}, {"namespace": "private", "run_id": "run-3"}]
    _publish(0)
    draft_id = _add(_draft(origin=[*origin[::-1], origin[0]])).case_id
    stored = [{"namespace": "private", "run_id": "run-3"}, {"namespace": "team", "run_id": "run-1"}]
    assert json.loads(tables.drafts[0]["content"])["origin"] == stored

    out = _get()
    [draft] = out.drafts
    assert (draft.case_id, draft.case.case_id) == (draft_id, draft_id)
    assert (draft.drafted_by, draft.drafted_at) == ("process:sa:agent", AT)
    assert [o.model_dump() for o in draft.case.origin] == [{**origin[0], "report_id": ""}]
    assert "private" not in out.model_dump_json() and "run-3" not in out.model_dump_json()
    assert [s.pending_drafts for s in _list().suites] == [1]
    # no revision holds a draft, and a read that names a revision serves none
    assert [c.case_id for c in out.cases] == ["refund-window"]
    assert _get(revision=1).drafts == []

    # an entry the stored origin lacks is refused, as for a published case
    added = draft.case.model_dump() | {"origin": [{"namespace": "team", "run_id": "run-9"}]}
    with pytest.raises(ValidationError, match=r"`origin`.*no new entry"):
        _publish(1, [_case(), added])
    # the maintainer publishes the draft as served, reworded: one read of its text
    tables.text_reads.clear()
    taken = draft.case.model_dump() | {"prompt": "How many days to ask for a refund?"}
    assert _publish(1, [_case(), taken]).written is True
    assert tables.text_reads == [[draft_id]]
    by_id = {c["case_id"]: c for c in json.loads(tables.revisions[-1]["cases"])}
    assert by_id[draft_id]["origin"] == stored
    assert by_id[draft_id]["prompt"] == "How many days to ask for a refund?"
    # taken: no longer a draft, and the tray counts none
    assert _get().drafts == [] and [s.pending_drafts for s in _list().suites] == [0]
    assert _dismiss(draft_id) == 0


def test_a_new_case_cannot_take_the_draft_prefix(tables: _Tables) -> None:
    _publish(0)
    _publish(0, suite="shipping", keys=("shipping/eta",))
    dismissed = _add().case_id
    elsewhere = _add(key="shipping/eta").case_id
    assert _dismiss(dismissed) == 1
    # an id no draft holds, a dismissed draft's, and a draft pending under another suite
    for case_id in ("draft-000000000000", "draft-7", dismissed, elsewhere):
        with pytest.raises(ValidationError, match="cannot start with 'draft-'"):
            _publish(1, [_case(), _case(case_id, kind="decline")])
    assert [r["revision"] for r in tables.revisions] == [1, 1]
    # a publish with no new draft id reads no draft text
    tables.text_reads.clear()
    assert _publish(1, [_case(), _case("drafted", kind="decline")]).written is True
    assert tables.text_reads == []


def test_a_head_case_with_the_draft_prefix_publishes_again(tables: _Tables) -> None:
    origin = [{"namespace": "team", "run_id": "run-1"}]
    _publish(0)
    draft_id = _add(_draft(origin=origin)).case_id
    assert _publish(1, [_case(), _case(draft_id, origin=origin)]).written is True
    # the head holds the id: an edit of it and a retirement read no draft and publish
    tables.text_reads.clear()
    edited = _publish(2, [_case(), _case(draft_id, prompt="How long is a refund window?")])
    assert (edited.written, edited.revision) == (True, 3)
    retired = _publish(3, [c.model_dump() for c in _get().cases], keys=())
    assert (retired.written, retired.revision) == (True, 4)
    assert tables.text_reads == [None]  # the `get` alone
    by_id = {c["case_id"]: c for c in json.loads(tables.revisions[-1]["cases"])}
    assert by_id[draft_id]["origin"] == origin
    # removed from the suite, its id is no draft's again
    assert _publish(4, [_case()], keys=()).written is True
    with pytest.raises(ValidationError, match="cannot start with 'draft-'"):
        _publish(5, [_case(), _case(draft_id)], keys=())


def test_dismissing_skips_ids_that_are_not_pending(tables: _Tables) -> None:
    _publish(0)
    first, second, gone, taken = (_add().case_id for _ in range(4))
    assert _dismiss(gone) == 1
    assert _publish(1, [_case(), _case(taken)]).written is True
    rows = len(tables.drafts)
    # two pending, one named twice; one dismissed, one taken, one unknown
    assert _dismiss(first, second, first, gone, taken, "draft-000000000000") == 2
    written = tables.drafts[rows:]
    assert [(r["case_id"], r["content"], r["drafted_by"]) for r in written] == [
        (case_id, "", "human:lead@example.com") for case_id in sorted([first, second])
    ]
    assert _get().drafts == []
    # a repeat dismisses nothing and writes nothing
    assert _dismiss(first, second) == 0 and len(tables.drafts) == rows + 2
    # an id that is not one the server issues is refused before any read
    with pytest.raises(ValueError, match="case_ids"):
        _dismiss("refund-window")
    with pytest.raises(ValueError, match="case_ids"):
        KnowledgeSuitesDismissDraftsInput(org="o", namespace="ns", suite="billing", case_ids=[])


@pytest.mark.parametrize("fleet", ["behind", "empty", "unread"])
def test_both_writes_wait_for_the_fleet(
    tables: _Tables, monkeypatch: pytest.MonkeyPatch, fleet: str
) -> None:
    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments is True  # every deployment, not only this one
        if fleet == "unread":
            raise RuntimeError("ClickHouse did not answer")
        if fleet == "empty":
            return []
        at = drafts_app.DRAFTS_MIGRATION
        return [{"schema_version": at}, {"schema_version": at - 1}]

    _publish(0)
    draft_id = _add().case_id
    monkeypatch.setattr(machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    for call in (_add, lambda: _dismiss(draft_id)):
        with pytest.raises(OverloadedError) as refused:
            call()
        assert refused.value.extra["retry_after_s"] == 30
    assert len(tables.drafts) == 1
    # a case no publish would take is refused as such, whatever the fleet runs
    with pytest.raises(ValidationError):
        _add(_draft(expectation=""))


def test_a_fleet_at_the_migration_takes_both_writes(
    tables: _Tables, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return [{"schema_version": drafts_app.DRAFTS_MIGRATION}]

    _publish(0)
    monkeypatch.setattr(machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    assert _dismiss(_add().case_id) == 1


def test_the_drafts_migration_constant_names_the_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    from server.core.paths import MIGRATIONS_DIR

    name = f"{drafts_app.DRAFTS_MIGRATION:03d}_knowledge_suite_drafts.sql"
    assert (MIGRATIONS_DIR / name).exists()


def test_audit_subjects_hold_no_draft_text() -> None:
    origin = [{"namespace": "team", "run_id": "run-1"}] * 2
    body = KnowledgeSuitesAddDraftInput(
        org="o", namespace="ns", memory_key="billing/refunds", case=_draft(origin=origin)
    )
    subject = drafts_app.add_draft_audit_subject(body, {"case_id": "draft-0123456789ab"})
    content = domain.canonical_case(
        {**_draft(), "case_id": "draft-0123456789ab", "withdrawn": "", "origin": origin[:1]}
    )
    assert subject == {
        "org": "o",
        "namespace": "ns",
        "memory_key": "billing/refunds",
        "case_id": "draft-0123456789ab",
        "kind": "expect",
        "chars": len(content),
        "content_hmac": suites_app.keyed_hash(content),
        "origin": 1,
    }
    recorded = json.dumps(subject)
    for text in ("refund window", "Thirty days", "run-1", "team"):
        assert text not in recorded
    # keyed, as a publish's: no plain hash a reader could test a guessed case against
    assert re.fullmatch(r"[0-9a-f]{16}", subject["content_hmac"])
    assert not hashlib.sha256(content.encode()).hexdigest().startswith(subject["content_hmac"])

    ids = ["draft-0123456789ab", "draft-ba9876543210", "draft-0123456789ab"]
    dismissal = KnowledgeSuitesDismissDraftsInput(
        org="o", namespace="ns", suite="billing", case_ids=ids
    )
    assert drafts_app.dismiss_drafts_audit_subject(dismissal, {"dismissed": 1}) == {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "case_ids": ["draft-0123456789ab", "draft-ba9876543210"],
        "dismissed": 1,
    }
    for name, subject_of in (
        ("knowledge.suites.add_draft", drafts_app.add_draft_audit_subject),
        ("knowledge.suites.dismiss_drafts", drafts_app.dismiss_drafts_audit_subject),
    ):
        op = OPERATIONS_BY_NAME[name]
        assert op.audit is True and op.audit_subject is subject_of


def test_add_draft_is_called_by_name_and_listed_nowhere() -> None:
    from server.core.ratelimit import op_class_for
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.transport import mcp_op
    from server.transport.mcp_descriptions import TOOL_DESCRIPTIONS

    add = OPERATIONS_BY_NAME["knowledge.suites.add_draft"]
    dismiss = OPERATIONS_BY_NAME["knowledge.suites.dismiss_drafts"]
    assert (add.maturity, add.required_role, add.idempotent) == ("experimental", Role.WRITER, True)
    assert (dismiss.maturity, dismiss.required_role, dismiss.idempotent) == (
        "experimental",
        Role.ADMIN,
        True,
    )
    # an agent calls it by name through loom_op; no toolset lists it
    assert add.name not in _MCP_HIDDEN_OPS and op_toolsets(add.name) == []
    assert mcp_op.hidden_refusal(add.name, None) is None and mcp_op.reachable(add, None)
    told = TOOL_DESCRIPTIONS[add.name]
    for words in ("memory_key", "id alone", "your own words", "maintainer"):
        assert words in told
    # the maintainer's two writes stay off MCP, and a publish is sent to the draft op
    assert dismiss.name in _MCP_HIDDEN_OPS and op_toolsets(dismiss.name) == []
    assert mcp_op.hidden_refusal(dismiss.name, None)["instead"] == (
        "a maintainer dismisses drafts in the dashboard"
    )
    assert "add_draft" in mcp_op.hidden_refusal("knowledge.suites.publish", None)["instead"]
    for op in (add, dismiss):
        # a token narrowed below the namespace is refused at the gate
        assert not honours_read_scope(op.name)
        assert op_class_for(op.name) == "knowledge.add"


def test_only_get_and_the_origin_read_of_a_publish_select_draft_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = {
        "suite": "billing",
        "revision": 1,
        "required": 0,
        "memory_keys": ["billing/refunds"],
        "memory_key_prefixes": [],
        "source_uris": [],
        "source_uri_prefixes": [],
        "case_kinds": ["expect"],
        "cases": domain.canonical([{**_case(), "withdrawn": "", "origin": []}]),
        "written_by": "human:lead@example.com",
        "written_at": AT,
    }
    ch = (
        RecordingCH()
        .on("FROM loom.knowledge_suite_drafts", [])
        .on("FROM loom.knowledge_suites", [head])
    )
    ch.install(monkeypatch, "server.knowledge.app.suites", "server.knowledge.app.suite_drafts")

    @asynccontextmanager
    async def _held(*a: Any, **k: Any) -> AsyncIterator[bool]:
        yield True

    async def _fleet(client: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(suites_app.leases, "holding", _held)
    monkeypatch.setattr(machines, "fleet_at", _fleet)

    def reads(call: Any) -> list[str]:
        ch.calls.clear()
        try:
            call()
        except ValidationError:  # the publish of an id no draft holds
            pass
        return [" ".join(s.sql.split()) for s in ch.statements("FROM loom.knowledge_suite_drafts")]

    text = re.compile(r"\bcontent\b(?!\))")  # the column, outside `empty(content)`
    by_call = {
        "list": reads(_list),
        "add_draft": reads(_add),
        "dismiss_drafts": reads(lambda: _dismiss("draft-0123456789ab")),
        "get": reads(_get),
        "publish": reads(lambda: _publish(1, [_case(), _case("draft-0123456789ab")])),
        "publish, no draft id": reads(lambda: _publish(1, [_case(), _case("late-fee")])),
    }
    assert {name: len(sql) for name, sql in by_call.items()} == {
        "list": 1,
        "add_draft": 1,
        "dismiss_drafts": 1,
        "get": 1,
        "publish": 1,
        "publish, no draft id": 0,
    }
    selects_text = {name for name, sql in by_call.items() if sql and text.search(sql[0])}
    assert selects_text == {"get", "publish"}
    for sql in (s for statements in by_call.values() for s in statements):
        assert sql.count("WHERE org = {org:String} AND namespace = {ns:String}") == 2
        assert "empty(content)" in sql and "arrayJoin(case_ids)" in sql
    # one suite's drafts, and only the ids the publish names
    assert "suite = {suite:String}" in by_call["publish"][0]
    assert "case_id IN {ids:Array(String)}" in by_call["publish"][0]
    assert "case_id IN" not in by_call["get"][0] and "suite = " not in by_call["list"][0]
    # what covers a key is read with no case kind, id or text
    ch.calls.clear()
    _add()
    [covers] = [s.sql for s in ch.statements() if "knowledge_suite_drafts" not in s.sql]
    assert not re.search(r"\bcases\b|\bcase_ids\b|\bcase_kinds\b", covers)
    [row] = ch.inserted("loom.knowledge_suite_drafts")
    assert row["suite"] == "billing" and json.loads(row["content"])["case_id"] == row["case_id"]
