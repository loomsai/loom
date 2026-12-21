"""A namespace's regression suites: a publish names the revision it was made from and
writes one frozen revision, a key is covered by one suite and so is a document address,
a case keeps the origin it was first published with, a read serves an origin only to a
caller who can read its run or its report, and no case text or id leaves the suite's
own table. A suite's document selection is the one its newest stating revision holds,
so a revision that states none drops no document."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core import instances
from server.core.ch import sequential_reads_active
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_suites import (
    KnowledgeSuitesGetInput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesPublishInput,
    SuiteOrigin,
)
from server.knowledge.app import reports as reports_app
from server.knowledge.app import suites as suites_app
from server.knowledge.domain import suites as domain
from server.knowledge.domain.suite_pins import Current
from server.knowledge.store import suites as suites_store
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ROOT = Path(__file__).resolve().parents[2]
ADMIN = principal("admin", namespaces=("ns",), subject="lead@example.com", service_account=False)
AT = datetime(2026, 10, 21, 12, 0, 0)
OPS = ("knowledge.suites.publish", "knowledge.suites.get", "knowledge.suites.list")
_HEAD = ("memory_keys", "memory_key_prefixes", "case_kinds", "written_by", "written_at")
# The gate itself: the `stored` fixture replaces it on the module the handler reads.
_FLEET_AT = machines.fleet_at


class _Suites:
    """loom.knowledge_suites for one namespace, as the store functions read it."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def _at(self, suite: str, revision: int = 0) -> dict[str, Any] | None:
        """The suite's row at `revision`, its newest by default, with the requirement
        and the document selection in force there: the newest of each a revision at or
        below it states."""
        rows = sorted(
            (
                r
                for r in self.rows
                if r["suite"] == suite and (not revision or r["revision"] <= revision)
            ),
            key=lambda r: r["revision"],
        )
        if not rows or (revision and rows[-1]["revision"] != revision):
            return None
        stated = [r["required"] for r in rows if r.get("required", -1) >= 0]
        selected = [r for r in rows if r.get("documents_stated", -1) >= 0]
        return {
            **rows[-1],
            "required": stated[-1] if stated else 0,
            "source_uris": selected[-1]["source_uris"] if selected else [],
            "source_uri_prefixes": selected[-1]["source_uri_prefixes"] if selected else [],
        }

    async def heads(self, org: str, namespace: str) -> list[dict[str, Any]]:
        newest = [self._at(s) for s in sorted({r["suite"] for r in self.rows})]
        served = ("suite", "revision", "required", "source_uris", "source_uri_prefixes", *_HEAD)
        return [{k: r[k] for k in served} for r in newest if r]

    async def head(
        self, org: str, namespace: str, suite: str, revision: int = 0
    ) -> dict[str, Any] | None:
        return self._at(suite, revision)

    async def insert_rows(self, rows: list[dict[str, Any]]) -> None:
        self.rows.extend({**row, "written_at": AT} for row in rows)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> _Suites:
    store = _Suites()
    for name in ("heads", "head", "insert_rows"):
        monkeypatch.setattr(suites_app.suite_stores.suites_repo, name, getattr(store, name))
    _seams(monkeypatch)
    return store


def _seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a publish and a read reach beside the suites' table: the claim is free, the
    fleet runs every migration, every run exists and no draft is pending."""

    @asynccontextmanager
    async def _held(*a: Any, **k: Any) -> AsyncIterator[bool]:
        yield True

    async def _fleet(ch: Any, migration: int) -> bool:
        return True

    async def _every_run(org: str, pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
        return set(pairs)

    # No draft is filed in these tests (tests/unit/test_knowledge_suite_drafts.py holds
    # the ones with drafts): the suite has none pending.
    async def _no_drafts(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return []

    async def _no_counts(*a: Any, **k: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(suites_app.suite_stores.suite_drafts, "pending", _no_drafts)
    monkeypatch.setattr(suites_app.suite_stores.suite_drafts, "pending_counts", _no_counts)
    monkeypatch.setattr(suites_app.leases, "holding", _held)
    monkeypatch.setattr(suites_app.machines, "fleet_at", _fleet)
    monkeypatch.setattr(suites_app, "get_client", lambda: object())
    monkeypatch.setattr(suites_app, "existing_run_ids", _every_run)


def _case(case_id: str = "refund-window", kind: str = "expect", **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"case_id": case_id, "kind": kind, "prompt": "How long is a refund?"}
    if kind == "expect":
        base["expectation"] = "Thirty days from delivery."
    if kind == "must_not_state":
        base["withdrawn"] = "Refunds take ninety days."
    return {**base, **fields}


def _publish(
    expected: int,
    cases: list[dict[str, Any]] | None = None,
    *,
    suite: str = "billing",
    keys: tuple[str, ...] = ("billing/refunds",),
    prefixes: tuple[str, ...] = (),
    namespace: str = "ns",
    addresses: tuple[str, ...] | None = None,
    address_prefixes: tuple[str, ...] | None = None,
    required: bool | None = None,
) -> Any:
    body = KnowledgeSuitesPublishInput(
        org="o",
        namespace=namespace,
        suite=suite,
        expected_revision=expected,
        memory_keys=list(keys),
        memory_key_prefixes=list(prefixes),
        cases=[_case()] if cases is None else cases,
        source_uris=None if addresses is None else list(addresses),
        source_uri_prefixes=None if address_prefixes is None else list(address_prefixes),
        required=required,
    )
    with acting_as(ADMIN):
        return asyncio.run(suites_app.handle_knowledge_suites_publish(body))


def _get(suite: str = "billing", revision: int = 0, *, auth: Any = ADMIN) -> Any:
    body = KnowledgeSuitesGetInput(org="o", namespace="ns", suite=suite, revision=revision)
    with acting_as(auth):
        return asyncio.run(suites_app.handle_knowledge_suites_get(body))


def _list() -> Any:
    body = KnowledgeSuitesListInput(org="o", namespace="ns")
    with acting_as(ADMIN):
        return asyncio.run(suites_app.handle_knowledge_suites_list(body))


def test_each_publish_from_the_current_revision_writes_the_next(stored: _Suites) -> None:
    first = _publish(0)
    second = _publish(1, [_case(), _case("no-legal-advice", "decline")])
    assert (first.written, first.revision) == (True, 1)
    assert (second.written, second.revision) == (True, 2)
    out = _get()
    assert (out.found, out.revision, out.memory_keys) == (True, 2, ["billing/refunds"])
    assert [c.case_id for c in out.cases] == ["no-legal-advice", "refund-window"]
    assert out.written_by == "human:lead@example.com" and out.written_at == AT
    # an earlier revision stays readable as it was published
    assert [c.case_id for c in _get(revision=1).cases] == ["refund-window"]
    assert _get(revision=3).found is False and _get("unknown").found is False


def test_publish_refuses_a_stale_expected_revision(stored: _Suites) -> None:
    _publish(0)
    _publish(1, [_case(expectation="Thirty days from delivery, sixty for members.")])
    out = _publish(1, [_case(expectation="Fourteen days.")])
    assert (out.written, out.conflict, out.revision) == (False, True, 2)
    assert len(stored.rows) == 2
    assert "sixty for members" in _get().cases[0].expectation
    # a first publish against a suite that exists is stale too
    again = _publish(0, [_case(expectation="Fourteen days.")])
    assert (again.written, again.conflict, again.revision) == (False, True, 2)
    assert len(stored.rows) == 2


def test_publishing_the_head_document_again_writes_nothing(stored: _Suites) -> None:
    cases = [_case(), _case("no-legal-advice", "decline")]
    assert _publish(0, cases, keys=("b", "a"), prefixes=("billing/",)).written is True
    assert len(stored.rows) == 1
    # the same document, its keys and cases in another order, from either revision
    for expected in (1, 0):
        again = _publish(expected, cases[::-1], keys=("a", "b", "a"), prefixes=("billing/",))
        assert (again.written, again.conflict, again.revision) == (False, False, 1)
    assert len(stored.rows) == 1


def test_two_cases_with_one_id_are_refused(stored: _Suites) -> None:
    with pytest.raises(ValidationError, match=r"'refund-window'.*`case_id` appears twice"):
        _publish(0, [_case(), _case(kind="decline")])
    assert stored.rows == []


@pytest.mark.parametrize(
    ("case", "names"),
    [
        (_case(expectation=""), r"'refund-window'.*'expect' needs `expectation`"),
        (_case(expectation="  "), r"'refund-window'.*'expect' needs `expectation`"),
        (
            _case(kind="must_not_state", withdrawn=""),
            r"'refund-window'.*'must_not_state' needs `withdrawn`",
        ),
        (_case(withdrawn="Refunds take ninety days."), r"'refund-window'.*`withdrawn` belongs"),
        (
            _case(kind="decline", withdrawn="Refunds take ninety days."),
            r"'refund-window'.*`withdrawn` belongs",
        ),
    ],
)
def test_each_kind_needs_its_field(stored: _Suites, case: dict[str, Any], names: str) -> None:
    with pytest.raises(ValidationError, match=names) as refused:
        _publish(0, [case])
    assert "ninety days" not in str(refused.value)  # the message names the field, not its text
    assert stored.rows == []


def test_each_kind_with_its_field_is_stored(stored: _Suites) -> None:
    cases = [_case("a"), _case("b", "decline"), _case("c", "must_not_state")]
    assert _publish(0, cases).written is True
    assert _list().suites[0].case_counts == {"decline": 1, "expect": 1, "must_not_state": 1}


def test_a_suite_that_covers_a_key_holds_a_case(stored: _Suites) -> None:
    for selection in ({"keys": ("billing/refunds",)}, {"keys": (), "prefixes": ("billing/",)}):
        with pytest.raises(ValidationError, match="`cases` is empty"):
            _publish(0, [], **selection)
    _publish(0)
    with pytest.raises(ValidationError, match="`cases` is empty"):
        _publish(1, [])
    assert len(stored.rows) == 1


def test_an_empty_selection_retires_a_suite_but_not_revision_one(stored: _Suites) -> None:
    with pytest.raises(ValidationError, match="every selection is empty"):
        _publish(0, keys=())
    assert stored.rows == []
    _publish(0)
    retired = _publish(1, keys=())
    assert (retired.written, retired.revision) == (True, 2)
    [head] = _list().suites
    assert (head.memory_keys, head.memory_key_prefixes, head.case_counts) == ([], [], {"expect": 1})
    # a retired suite may drop its cases, and its key is free for another suite
    assert _publish(2, [], keys=()).written is True
    assert _publish(0, suite="refunds").written is True


def test_suite_for_matches_an_exact_key_and_a_prefix() -> None:
    cover = domain.coverage(
        [
            ("billing", ["billing/refunds"], ["billing/plans/"]),
            ("support", [], ["support/", "s/"]),
            ("retired", [], []),
        ]
    )
    assert cover.suite_for("billing/refunds") == "billing"
    assert cover.suite_for("billing/plans/annual") == "billing"
    assert cover.suite_for("support/") == "support"
    assert cover.suite_for("s/x") == "support"
    # a key that only resembles a covered one is not covered
    assert cover.suite_for("billing/refunds/eu") is None
    assert cover.suite_for("billing/plans") is None
    assert cover.suite_for("") is None
    assert cover.lengths == (2, 8, 14)


@pytest.mark.parametrize(
    ("selection", "names"),
    [
        ({"keys": ("billing/refunds",)}, "'billing/refunds' overlaps suite 'billing'"),
        ({"keys": ("plans/annual",)}, "'plans/annual' overlaps suite 'billing'"),
        ({"keys": (), "prefixes": ("billing/",)}, "'billing/' overlaps suite 'billing'"),
        ({"keys": (), "prefixes": ("plans/annual/",)}, "'plans/annual/' overlaps suite 'billing'"),
        ({"keys": (), "prefixes": ("pl",)}, "'pl' overlaps suite 'billing'"),
        ({"keys": (), "prefixes": ("plans/",)}, "'plans/' overlaps suite 'billing'"),
    ],
)
def test_an_overlapping_selection_names_the_other_suite(
    stored: _Suites, selection: dict[str, Any], names: str
) -> None:
    _publish(0, keys=("billing/refunds",), prefixes=("plans/",))
    with pytest.raises(PreconditionFailedError, match=names):
        _publish(0, suite="other", **selection)
    assert len(stored.rows) == 1
    # a selection beside it, and the suite's own next revision, are not an overlap
    assert _publish(0, suite="other", keys=("billing/refund",), prefixes=("plan/",)).written
    assert _publish(1, keys=("billing/refunds", "plans/annual"), prefixes=("plans/",)).written


def test_a_namespace_holds_at_most_200_suites(stored: _Suites) -> None:
    for n in range(domain.MAX_SUITES):
        stored.rows.append(
            {
                "suite": f"s{n:03d}",
                "revision": 1,
                "memory_keys": [f"k{n:03d}"] if n else [],  # s000 is retired and still counts
                "memory_key_prefixes": [],
                "case_kinds": ["expect"],
                "cases": domain.canonical([_case() | {"expectation": "x", "origin": []}]),
                "written_by": "human:lead@example.com",
                "written_at": AT,
            }
        )
    with pytest.raises(PreconditionFailedError, match="holds 200 suites"):
        _publish(0, suite="one-more")
    assert len(stored.rows) == domain.MAX_SUITES
    # a suite the namespace already holds still takes a revision
    assert _publish(1, suite="s001", keys=("k001", "k-new")).written is True


def test_an_origin_is_set_once(stored: _Suites) -> None:
    origin = [{"namespace": "team", "run_id": "run-1"}, {"namespace": "me", "run_id": "run-2"}]
    _publish(0, [_case(origin=origin)])
    # the body leaves an entry out, as a caller who was not served it does
    kept = _publish(1, [_case(origin=origin[:1], prompt="How long is a refund window?")])
    assert kept.written is True
    stored_origin = json.loads(stored.rows[-1]["cases"])[0]["origin"]
    assert stored_origin == sorted(origin, key=lambda o: o["namespace"])
    # an entry the stored origin lacks is refused, and so is a changed one
    for added in ({"namespace": "team", "run_id": "run-9"}, {"namespace": "other", "run_id": "x"}):
        with pytest.raises(ValidationError, match=r"'refund-window'.*`origin`.*no new entry"):
            _publish(2, [_case(origin=[added])])
    assert len(stored.rows) == 2
    # a new case takes the origin it is published with
    fresh = _case("late-fee", origin=[{"namespace": "team", "run_id": "run-9"}])
    assert _publish(2, [_case(), fresh]).written is True
    by_id = {c["case_id"]: c["origin"] for c in json.loads(stored.rows[-1]["cases"])}
    assert by_id["late-fee"] == [{"namespace": "team", "run_id": "run-9"}]
    assert by_id["refund-window"] == stored_origin


def test_a_revision_names_at_most_16_origin_namespaces(stored: _Suites) -> None:
    def cases(namespaces: int) -> list[dict[str, Any]]:
        origins = [{"namespace": f"team-{n}", "run_id": "r"} for n in range(namespaces)]
        return [_case(f"c{n}", origin=origins[n * 8 : n * 8 + 8]) for n in range(3)]

    with pytest.raises(ValidationError, match="`origin` names 17 namespaces"):
        _publish(0, cases(17))
    assert stored.rows == []
    assert _publish(0, cases(16)).written is True


def test_an_origin_the_caller_cannot_read_is_left_out(
    stored: _Suites, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Gate:
        def __init__(self, auth: Any, org: str) -> None:
            assert (auth, org) == (ADMIN, "o")

        async def admits(self, namespace: str, role: Any) -> bool:
            assert role.name == "VIEWER"
            return namespace == "team"

    async def _one_run(org: str, pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
        asked.append(pairs)
        return pairs & {("team", "run-1"), ("private", "run-3")}

    asked: list[set[tuple[str, str]]] = []
    origin = [
        {"namespace": "team", "run_id": "run-1"},
        {"namespace": "team", "run_id": "run-erased"},
        {"namespace": "private", "run_id": "run-3"},
    ]
    _publish(0, [_case(origin=origin), _case("no-origin", "decline")])
    monkeypatch.setattr(suites_app, "CachedGate", _Gate)
    monkeypatch.setattr(suites_app, "existing_run_ids", _one_run)
    out = _get()
    served = {c.case_id: [o.model_dump() for o in c.origin] for c in out.cases}
    # neither the namespace the caller holds no role on nor the run that is gone
    assert served == {"refund-window": [{**origin[0], "report_id": ""}], "no-origin": []}
    assert "private" not in out.model_dump_json() and "run-erased" not in out.model_dump_json()
    # the ledger is asked only about namespaces the caller can read
    assert asked == [{("team", "run-1"), ("team", "run-erased")}]
    # with no auth context every namespace is readable, as for a row read by id
    assert [o.run_id for o in _get(auth=None).cases[1].origin] == ["run-3", "run-1"]


# --- an origin that names a report -----------------------------------------------------

REPORT, OTHER_REPORT = "0123456789abcdef0123456789abcdef", "f" * 32
LEAD = "lead@example.com"
# The statement itself: the `reports` fixture replaces it on the module the read uses.
_REPORTERS = reports_app.reports_store.reporters


def _report(namespace: str, report_id: str = REPORT) -> dict[str, str]:
    return {"namespace": namespace, "report_id": report_id}


def _as_report(namespace: str, report_id: str = REPORT) -> dict[str, str]:
    """A report entry as `get` serves it."""
    return {"namespace": namespace, "run_id": "", "report_id": report_id}


def _stored_report(namespace: str, report_id: str = REPORT) -> dict[str, str]:
    """A report entry as a revision stores it: in the run id's place."""
    return {"namespace": namespace, "run_id": "report:" + report_id}


def _origins(out: Any) -> dict[str, list[dict[str, str]]]:
    return {c.case_id: [o.model_dump() for o in c.origin] for c in out.cases}


class _Reports:
    """What the report read of `get` asks: loom.knowledge_reports as `(namespace, report
    id) -> reporter`, the person the caller's token stands for, the namespaces the caller
    holds `viewer` on (every one but `ungranted`) and those the caller administers."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], str] = {}
        self.person: str | Exception = LEAD
        self.ungranted: set[str] = set()
        self.administers: set[str] = set()
        self.reads: list[list[tuple[str, str]]] = []
        self.admin_asks: list[str] = []

    async def reporters(self, org: str, pairs: list[tuple[str, str]], **_: Any) -> Any:
        self.reads.append(list(pairs))
        return {pair: self.rows[pair] for pair in pairs if pair in self.rows}

    async def who(self, org: str) -> str:
        if isinstance(self.person, Exception):
            raise self.person
        return self.person

    async def maintainer(self, org: str, namespace: str) -> bool:
        self.admin_asks.append(namespace)
        return namespace in self.administers


@pytest.fixture
def reports(stored: _Suites, monkeypatch: pytest.MonkeyPatch) -> _Reports:
    held = _Reports()

    class _Gate:
        def __init__(self, auth: Any, org: str) -> None:
            pass

        async def admits(self, namespace: str, role: Any) -> bool:
            assert role.name == "VIEWER"
            return namespace not in held.ungranted

    monkeypatch.setattr(suites_app, "CachedGate", _Gate)
    monkeypatch.setattr(reports_app.reports_store, "reporters", held.reporters)
    monkeypatch.setattr(reports_app.record_writes, "person", held.who)
    monkeypatch.setattr(reports_app.record_writes, "maintainer", held.maintainer)
    return held


def test_a_report_origin_is_stored_in_the_run_position(stored: _Suites) -> None:
    """Fails when a report is stored under a key of its own: a build that rebuilds each
    entry from its namespace and run id would drop it on its next publish."""
    origin = [_report("team"), {"namespace": "team", "run_id": "run-1"}, _report("team")]
    assert _publish(0, [_case(origin=origin)]).written is True
    assert json.loads(stored.rows[-1]["cases"])[0]["origin"] == [
        _stored_report("team"),
        {"namespace": "team", "run_id": "run-1"},
    ]
    assert "report_id" not in stored.rows[-1]["cases"]
    assert domain.served_entry(("team", "report:" + REPORT)) == _as_report("team")
    assert domain.served_entry(("team", "run-1")) == {
        "namespace": "team",
        "run_id": "run-1",
        "report_id": "",
    }


def test_a_run_id_shaped_like_a_report_entry_is_refused(stored: _Suites) -> None:
    """Fails when a caller can store, as a run, the text a read takes for a report."""
    for run_id in ("report:" + REPORT, "report:"):
        with pytest.raises(
            ValidationError, match=r"'refund-window'.*`run_id` cannot start with `report:`"
        ):
            _publish(0, [_case(origin=[{"namespace": "team", "run_id": run_id}])])
    assert stored.rows == []
    # a run id that only holds the word is a run
    held = [{"namespace": "team", "run_id": "my-report:1"}]
    assert _publish(0, [_case(origin=held)]).written is True
    assert json.loads(stored.rows[-1]["cases"])[0]["origin"] == held


def test_a_report_origin_is_set_once(stored: _Suites) -> None:
    """Fails when a later publish can attach a report to a case, or when a body that
    leaves the entry out loses it."""
    _publish(0, [_case(origin=[_report("team")])])
    # the body leaves the entry out, as a caller who was not served it does
    assert _publish(1, [_case(prompt="How long is a refund window?")]).written is True
    assert json.loads(stored.rows[-1]["cases"])[0]["origin"] == [_stored_report("team")]
    # the entry as `get` serves it goes back unchanged
    served = _case(origin=[_as_report("team")], prompt="How many days for a refund?")
    assert _publish(2, [served]).written is True
    assert json.loads(stored.rows[-1]["cases"])[0]["origin"] == [_stored_report("team")]
    # another report, the same id in another namespace, and a run are new entries
    for added in (
        _report("team", OTHER_REPORT),
        _report("other"),
        {"namespace": "team", "run_id": REPORT},
    ):
        with pytest.raises(ValidationError, match=r"'refund-window'.*`origin`.*no new entry"):
            _publish(3, [_case(origin=[added])])
    assert len(stored.rows) == 3
    # a new case takes the report it is published with
    fresh = _case("late-fee", origin=[_report("team", OTHER_REPORT)])
    assert _publish(3, [served, fresh]).written is True
    by_id = {c["case_id"]: c["origin"] for c in json.loads(stored.rows[-1]["cases"])}
    assert by_id == {
        "late-fee": [_stored_report("team", OTHER_REPORT)],
        "refund-window": [_stored_report("team")],
    }


def test_an_entry_names_exactly_one_of_run_and_report(stored: _Suites) -> None:
    """Fails when an entry with neither id, or with both, is stored or guessed at."""
    names = (
        r"'refund-window': an `origin` entry names a run \(`run_id`\) or a report "
        r"\(`report_id`\), exactly one; leave an entry out to keep the stored one"
    )
    neither = {"namespace": "team"}
    both = {"namespace": "team", "run_id": "run-1", "report_id": REPORT}
    for entry in (neither, {**neither, "run_id": "", "report_id": ""}, both):
        with pytest.raises(ValidationError, match=names):
            _publish(0, [_case(origin=[entry])])
    assert stored.rows == []
    # a case the head holds: the entry is refused, not read as "keep the stored one"
    _publish(0, [_case(origin=[_report("team")])])
    for entry in (neither, both):
        with pytest.raises(ValidationError, match=names):
            _publish(1, [_case(origin=[entry], prompt="How long is a refund window?")])
    assert len(stored.rows) == 1
    # the wire model takes a report id of one shape: 32 lower-case hex characters
    for shaped in (REPORT.upper(), REPORT[:31], REPORT + "0", "report:" + REPORT):
        with pytest.raises(ValueError, match="report_id"):
            SuiteOrigin(namespace="team", report_id=shaped)


def test_a_report_pair_is_never_asked_of_the_run_ledger(
    stored: _Suites, reports: _Reports, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `existing_run_ids` receives a `report:` id: the ledger would answer
    for a run a client named so, and the report's own read rule would be skipped."""

    async def _ledger(org: str, pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
        asked.append(set(pairs))
        return set(pairs)

    asked: list[set[tuple[str, str]]] = []
    run = {"namespace": "team", "run_id": "run-1"}
    _publish(0, [_case(origin=[_report("team"), run]), _case("no-origin", "decline")])
    monkeypatch.setattr(suites_app, "existing_run_ids", _ledger)
    # the ledger answers every pair it is sent, and no report of that id exists
    assert _origins(_get()) == {"no-origin": [], "refund-window": [{**run, "report_id": ""}]}
    reports.rows["team", REPORT] = LEAD
    assert _origins(_get()) == {
        "no-origin": [],
        "refund-window": [_as_report("team"), {**run, "report_id": ""}],
    }
    assert asked == [{("team", "run-1")}] * 2
    assert reports.reads == [[("team", REPORT)]] * 2


def test_report_origins_are_read_in_one_statement(
    stored: _Suites, reports: _Reports, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read asks once a case, once a report or once a namespace, or reads
    a namespace the caller holds no grant on."""
    ch = RecordingCH().on("FROM loom.knowledge_reports", []).install(monkeypatch)
    monkeypatch.setattr(reports_app.reports_store, "reporters", _REPORTERS)
    ids = [f"{n:032x}" for n in range(12)]
    cases = [
        _case("a", origin=[_report("team", i) for i in ids[:8]]),
        _case("b", origin=[*(_report("team", i) for i in ids[5:]), _report("desk", ids[0])]),
        _case(
            "c", "decline", origin=[_report("closed", ids[1]), {"namespace": "x", "run_id": "r"}]
        ),
    ]
    _publish(0, cases)
    reports.ungranted = {"closed"}
    out = _get()
    [statement] = ch.statements("loom.knowledge_reports")
    assert statement.params == {
        "org": "o",
        "pairs": [("desk", ids[0]), *(("team", i) for i in ids)],
    }
    sql = " ".join(statement.sql.split())
    # the columns the read rule needs, and none of a report's words
    assert sql.startswith("SELECT namespace, report_id, reporter FROM loom.knowledge_reports FINAL")
    assert "WHERE org = {org:String}" in sql
    assert "AND (namespace, report_id) IN {pairs:Array(Tuple(String, String))}" in sql
    assert sql.endswith("SETTINGS select_sequential_consistency = 1")
    # no report exists: every case loads with its run entries only, and no grant is read
    assert _origins(out) == {
        "a": [],
        "b": [],
        "c": [{"namespace": "x", "run_id": "r", "report_id": ""}],
    }
    assert reports.admin_asks == []
    # a caller with no grant on any origin namespace reads no report
    ch.calls.clear()
    reports.ungranted = {"closed", "team", "desk"}
    assert _origins(_get())["a"] == [] and ch.statements("loom.knowledge_reports") == []
    # and neither does a read of a suite whose cases name no report
    reports.ungranted = set()
    run = {"namespace": "team", "run_id": "r"}
    _publish(0, [_case("d", origin=[run])], suite="runs", keys=("runs/key",))
    assert _origins(_get("runs")) == {"d": [{**run, "report_id": ""}]}
    assert ch.statements("loom.knowledge_reports") == []


@pytest.mark.parametrize("unresolved", [AuthInsufficientError, BackendUnavailableError])
def test_an_unresolved_person_is_served_only_as_a_maintainer(
    stored: _Suites, reports: _Reports, unresolved: Any
) -> None:
    """Fails when a caller whose person the directory cannot name is matched to a
    reporter, or when that failure fails the read."""
    reports.rows = {("team", REPORT): LEAD, ("desk", OTHER_REPORT): LEAD}
    both = [_as_report("desk", OTHER_REPORT), _as_report("team")]
    _publish(0, [_case(origin=[_report("team"), _report("desk", OTHER_REPORT)])])
    # the reporter is served both, and no grant is asked for an answer it cannot change
    assert _origins(_get()) == {"refund-window": both}
    assert reports.admin_asks == []
    # someone else is served the reports of the namespace they administer
    reports.person, reports.administers = "other@example.com", {"desk"}
    assert _origins(_get()) == {"refund-window": both[:1]}
    assert reports.admin_asks == ["desk", "team"]
    # the reporter, unresolved, is someone else
    reports.person = unresolved("the directory did not name one person")
    out = _get()
    assert _origins(out) == {"refund-window": both[:1]}
    assert REPORT not in out.model_dump_json()
    reports.administers = set()
    assert _origins(_get()) == {"refund-window": []}


def test_the_admin_grant_is_asked_once_for_a_namespace_that_holds_another_person_report(
    stored: _Suites, reports: _Reports
) -> None:
    """Fails when the grant is read once a report, or for a namespace whose reports are
    all the caller's or do not exist."""
    mine = "a" * 32
    reports.rows = {
        ("team", REPORT): LEAD,
        ("desk", REPORT): "other@example.com",
        ("desk", OTHER_REPORT): "third@example.com",
        ("desk", mine): LEAD,
    }
    origin = [
        _report("team"),
        _report("team", OTHER_REPORT),
        _report("gone"),
        *(_report("desk", i) for i in (REPORT, OTHER_REPORT, mine)),
    ]
    _publish(0, [_case(origin=origin)])
    assert _origins(_get()) == {"refund-window": [_as_report("desk", mine), _as_report("team")]}
    assert reports.admin_asks == ["desk"]
    reports.administers = {"desk"}
    assert _origins(_get()) == {
        "refund-window": [
            *(_as_report("desk", i) for i in (REPORT, mine, OTHER_REPORT)),
            _as_report("team"),
        ]
    }
    assert reports.admin_asks == ["desk"] * 2 and len(reports.reads) == 2


def test_a_stored_entry_as_an_older_build_republished_it_is_served_as_a_report(
    stored: _Suites, reports: _Reports
) -> None:
    """A head whose cases a build that knows only runs wrote back unchanged. Fails when
    the read takes the entry for a run, or when a publish of what was served writes a
    revision."""
    held = _case(origin=[_stored_report("team"), {"namespace": "team", "run_id": "run-1"}])
    named_so = _case("old-run", origin=[{"namespace": "team", "run_id": "report:nightly"}])
    stored.rows.append(
        {
            "suite": "billing",
            "revision": 2,
            "memory_keys": ["billing/refunds"],
            "memory_key_prefixes": [],
            "case_kinds": ["expect", "expect"],
            "cases": domain.canonical([c | {"withdrawn": ""} for c in (held, named_so)]),
            "written_by": "process:sa:curator",
            "written_at": AT,
        }
    )
    reports.rows["team", REPORT] = LEAD
    out = _get()
    # a run a client named `report:…` is read as a report nobody filed: not served
    assert _origins(out) == {
        "old-run": [],
        "refund-window": [
            _as_report("team"),
            {"namespace": "team", "run_id": "run-1", "report_id": ""},
        ],
    }
    assert reports.reads == [[("team", REPORT), ("team", "nightly")]]
    again = _publish(2, [c.model_dump() for c in out.cases])
    assert (again.written, again.conflict, again.revision) == (False, False, 2)
    assert len(stored.rows) == 1


def test_the_rolling_upgrade_rule_for_report_origins_is_on_the_page() -> None:
    """Fails when the rule leaves the page, stops stating what a build that knows only
    runs does with a report entry, or the architecture page cites another number."""
    page = (ROOT / "docs/architecture/rolling-upgrades.md").read_text()
    rule = re.search(
        r"^(\d+)\. \*\*A report in the origin of a suite's case\*\*(.*?)(?=^\d+\. \*\*|^## )",
        page,
        re.S | re.M,
    )
    assert rule is not None
    number, text = rule.group(1), " ".join(rule.group(2).split())
    assert "no migration" in text
    assert '`{"namespace": ..., "run_id": "report:<id>"}`' in text
    assert "keeps a report entry through its own publish" in text
    assert "finds no run of that id and serves nothing of it" in text
    assert "answers 422 to a publish or a draft whose entry names only a report" in text
    assert "ignores `report_id` beside a `run_id`" in text
    assert "A stored run id that starts with `report:` is read as a report entry" in text
    architecture = " ".join((ROOT / "docs/architecture/regression-suites.md").read_text().split())
    assert f"[rule {number}](rolling-upgrades.md#the-rules)" in architecture


def test_a_new_case_id_cannot_take_the_draft_prefix(stored: _Suites) -> None:
    with pytest.raises(ValidationError, match=r"'draft-7'.*cannot start with 'draft-'"):
        _publish(0, [_case("draft-7")])
    _publish(0)
    with pytest.raises(ValidationError, match=r"'draft-7'.*cannot start with 'draft-'"):
        _publish(1, [_case(), _case("draft-7", "decline")])
    assert len(stored.rows) == 1
    assert _publish(1, [_case(), _case("drafted", "decline")]).written is True


def test_a_head_case_with_the_draft_prefix_publishes_again(stored: _Suites) -> None:
    held = _case("draft-7", origin=[{"namespace": "team", "run_id": "run-1"}])
    stored.rows.append(
        {
            "suite": "billing",
            "revision": 1,
            "memory_keys": ["billing/refunds"],
            "memory_key_prefixes": [],
            "case_kinds": ["expect"],
            "cases": domain.canonical([held | {"withdrawn": ""}]),
            "written_by": "process:sa:curator",
            "written_at": AT,
        }
    )
    edited = _publish(1, [_case("draft-7", prompt="How long is the refund window?")])
    assert (edited.written, edited.revision) == (True, 2)
    # retiring publishes the head's cases with an empty selection
    retired = _publish(2, [c.model_dump() for c in _get().cases], keys=())
    assert (retired.written, retired.revision) == (True, 3)
    assert json.loads(stored.rows[-1]["cases"])[0]["origin"] == held["origin"]


def test_the_audit_subject_holds_no_case_text_or_id(stored: _Suites) -> None:
    cases = [_case(), _case("no-legal-advice", "decline"), _case("old-claim", "must_not_state")]
    body = KnowledgeSuitesPublishInput(
        org="o",
        namespace="ns",
        suite="billing",
        expected_revision=3,
        memory_keys=["billing/refunds", "billing/refunds"],
        memory_key_prefixes=["plans/"],
        cases=cases,
    )
    answer = {"written": True, "conflict": False, "revision": 4}
    subject = suites_app.publish_audit_subject(body, answer)
    # the text a build without pins records: a case with none is hashed without the field
    document = domain.canonical(
        [{k: v for k, v in c.model_dump().items() if k != "pins"} for c in body.cases]
    )
    assert subject == {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "expected_revision": 3,
        "revision": 4,
        "written": True,
        "conflict": False,
        "memory_keys": 1,
        "memory_key_prefixes": 1,
        "cases": {"decline": 1, "expect": 1, "must_not_state": 1},
        "chars": len(document),
        "content_hmac": subject["content_hmac"],
    }
    recorded = json.dumps(subject)
    for case in cases:
        for text in (case["case_id"], case["prompt"], *case.get("expectation", "").split(". ")):
            assert not text or text not in recorded
    assert "ninety days" not in recorded and "billing/refunds" not in recorded
    # keyed: the same document records the same mark, and no plain hash of it
    assert re.fullmatch(r"[0-9a-f]{16}", subject["content_hmac"])
    assert subject["content_hmac"] == suites_app.publish_audit_subject(body, answer)["content_hmac"]
    assert not hashlib.sha256(document.encode()).hexdigest().startswith(subject["content_hmac"])
    assert OPERATIONS_BY_NAME["knowledge.suites.publish"].audit_subject is (
        suites_app.publish_audit_subject
    )


@pytest.mark.parametrize("fleet", ["behind", "empty", "unread"])
def test_publish_waits_for_the_fleet(
    stored: _Suites, monkeypatch: pytest.MonkeyPatch, fleet: str
) -> None:
    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments is True  # every deployment, not only this one
        if fleet == "unread":
            raise RuntimeError("ClickHouse did not answer")
        if fleet == "empty":
            return []
        at = suites_app.SUITES_MIGRATION
        return [{"schema_version": at}, {"schema_version": at - 1}]

    monkeypatch.setattr(suites_app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    with pytest.raises(OverloadedError) as refused:
        _publish(0)
    assert refused.value.extra["retry_after_s"] == 30
    assert stored.rows == []


def test_a_fleet_at_the_migration_publishes(
    stored: _Suites, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return [{"schema_version": suites_app.SUITES_MIGRATION}]

    monkeypatch.setattr(suites_app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    assert _publish(0).written is True


def test_a_held_claim_refuses_the_publish(stored: _Suites, monkeypatch: pytest.MonkeyPatch) -> None:
    claims: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def _busy(name: str, **kwargs: Any) -> AsyncIterator[bool]:
        claims.append((name, kwargs))
        yield False

    monkeypatch.setattr(suites_app.leases, "holding", _busy)
    with pytest.raises(OverloadedError):
        _publish(0)
    assert stored.rows == []
    # one claim a namespace, and its key stays held until a lost insert can no longer land
    assert claims == [
        ('knowledge-suites:["o", "ns"]', {"ttl_s": 30, "wait_s": 5.0, "settle_writes": True})
    ]


def test_the_migration_constant_names_the_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    from server.core.paths import MIGRATIONS_DIR

    assert (MIGRATIONS_DIR / f"{suites_app.SUITES_MIGRATION:03d}_knowledge_suites.sql").exists()


def test_only_get_publish_and_the_pins_read_touch_the_cases_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when another read selects the column that holds case text, or when the read
    of a revision's pins answers more of a case than its id and its pins."""
    ch = RecordingCH().on("FROM loom.knowledge_suites", []).on("FROM loom.agent_runs", [])
    ch.install(monkeypatch, "server.knowledge.app.suites")

    @asynccontextmanager
    async def _held(*a: Any, **k: Any) -> AsyncIterator[bool]:
        yield True

    async def _fleet(client: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(suites_app.leases, "holding", _held)
    monkeypatch.setattr(suites_app.machines, "fleet_at", _fleet)

    def reads(call: Any) -> list[str]:
        ch.calls.clear()
        call()
        return [" ".join(s.sql.split()) for s in ch.statements("loom.knowledge_suites")]

    text = re.compile(r"\bcases\b|\bcase_ids\b")
    [listing] = reads(_list)
    assert not text.search(listing) and "case_kinds" in listing
    [one] = reads(_get)
    assert "cases" in one and "case_ids" not in one
    namespace_heads, own_head = reads(lambda: _publish(0))
    assert not text.search(namespace_heads) and "cases" in own_head
    assert "suite = {suite:String}" in own_head and "suite = " not in namespace_heads
    for sql in (listing, one, namespace_heads, own_head):
        assert "WHERE org = {org:String} AND namespace = {ns:String}" in sql
    [row] = ch.inserted("loom.knowledge_suites")
    assert row["revision"] == 1 and json.loads(row["cases"])[0]["case_id"] == "refund-window"
    assert (row["case_ids"], row["case_kinds"]) == (["refund-window"], ["expect"])
    # The store's own text: `head` alone selects the column, and the pins read extracts
    # each pinned case's id and pins from it inside the statement.
    source = (ROOT / "server/knowledge/store/suites.py").read_text()
    assert source.count('"cases"') == 1
    pinned = RecordingCH().on("FROM loom.knowledge_suites", [])
    asyncio.run(suites_store.pinned_cases("o", "ns", {"billing": 3}, ch=pinned))
    [pins] = [" ".join(s.sql.split()) for s in pinned.statements("loom.knowledge_suites")]
    assert "JSONExtractArrayRaw(cases)" in pins and not re.search(r"SELECT[^(]*\bcases\b", pins)
    assert "JSONExtractRaw(c, 'case_id')" in pins and "JSONExtractRaw(c, 'pins')" in pins
    for field in ("prompt", "expectation", "withdrawn", "origin"):
        assert field not in pins


def test_a_read_of_one_revision_filters_on_it() -> None:
    ch = RecordingCH().on("FROM loom.knowledge_suites", [])
    assert asyncio.run(suites_store.head("o", "ns", "billing", 3, ch=ch)) is None
    [statement] = ch.statements("loom.knowledge_suites")
    # The revisions up to the named one are read, so one below it can state the
    # requirement; only the named one is answered.
    assert "AND revision <= {rev:UInt32}" in statement.sql
    assert "HAVING head_revision = {rev:UInt32}" in statement.sql
    assert statement.params == {"org": "o", "ns": "ns", "suite": "billing", "rev": 3}


def test_suite_modules_import_no_model_client() -> None:
    """A suite's cases and its drafts are never sent to a model or an embedder."""
    for layer in (
        "api/models_suites",
        "api/ops_suites",
        "app/suites",
        "app/suite_drafts",
        "domain/suites",
    ):
        tree = ast.parse((ROOT / f"server/knowledge/{layer}.py").read_text())
        imported = {
            node.module if isinstance(node, ast.ImportFrom) else alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for alias in node.names
        }
        banned = ("server.llm", "server.embedding", "server.clients", "server.memory.app.write")
        assert not [name for name in imported if name and name.startswith(banned)], layer
    allowed = {"__future__", "typing", "server.core.repo_base", "server.knowledge.domain.suites"}
    stores = {"suites": set[str](), "suite_drafts": {"collections.abc"}}
    for store, more in stores.items():
        tree = ast.parse((ROOT / f"server/knowledge/store/{store}.py").read_text())
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert names <= allowed | more, store


def test_a_personal_collection_has_no_suite(stored: _Suites) -> None:
    with pytest.raises(ValidationError, match="personal collection"):
        _publish(0, namespace="col-me-0123456789abcdef")
    assert stored.rows == []


def test_the_suite_ops_are_kept_off_mcp() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.transport import mcp_op

    for name in OPS:
        op = OPERATIONS_BY_NAME[name]
        assert name in _MCP_HIDDEN_OPS and op.maturity == "experimental"
        assert op.required_role is Role.ADMIN and op.idempotent
        refusal = mcp_op.hidden_refusal(name, None)
        assert refusal is not None and refusal["code"] == "OP_NOT_ON_MCP"
        # a publish is sent to the draft op; the two reads have nothing to call
        assert ("add_draft" in refusal["instead"]) == (name == "knowledge.suites.publish")
        assert refusal["instead"].endswith(
            "a maintainer publishes it" if name.endswith("publish") else "nothing to call"
        )
        # a token narrowed below the namespace is refused at the gate
        assert not honours_read_scope(name)
    assert OPERATIONS_BY_NAME["knowledge.suites.publish"].audit is True


def test_reads_and_publishes_take_their_rate_classes() -> None:
    from server.core.ratelimit import op_class_for

    assert op_class_for("knowledge.suites.get") == "knowledge.read"
    assert op_class_for("knowledge.suites.list") == "knowledge.read"
    assert op_class_for("knowledge.suites.publish") == "knowledge.add"


def test_existing_run_ids_reads_the_named_pairs_in_one_statement() -> None:
    from server.tasks.store import runs as runs_store

    ch = RecordingCH().on("FROM loom.agent_runs", [{"namespace": "team", "run_id": "run-1"}] * 2)
    pairs = [("team", "run-1"), ("team", "run-2")]
    assert asyncio.run(runs_store.existing_run_ids(ch, "o", pairs)) == {("team", "run-1")}
    [statement] = ch.statements("loom.agent_runs")
    assert "org = {org:String}" in statement.sql and " FINAL" not in statement.sql
    assert "(namespace, run_id) IN {pairs:Array(Tuple(String, String))}" in statement.sql
    assert statement.params == {"org": "o", "pairs": pairs}
    # no pair, no read
    assert asyncio.run(runs_store.existing_run_ids(RecordingCH(), "o", [])) == set()


# --- the document selection -----------------------------------------------------------

POLICY, RUNBOOK = "https://docs.example.com/policy/refunds", "https://docs.example.com/runbook"
PAGES = "https://docs.example.com/pages/"


def _documents(out: Any) -> tuple[list[str], list[str]]:
    return list(out.source_uris), list(out.source_uri_prefixes)


@pytest.fixture
def requirement_rows(stored: _Suites, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The requirement rows a publish wrote."""
    rows: list[dict[str, Any]] = []

    async def _emit(event: str, *, subject: dict[str, Any], **who: Any) -> str:
        rows.append(subject)
        return "hash"

    monkeypatch.setattr(suites_app.audit, "emit_strict", _emit)
    return rows


def test_a_document_selection_is_stored_and_served(stored: _Suites) -> None:
    """Fails when a stated selection is not stored sorted, each entry once, with
    `documents_stated` 1, or when `get` or `list` leaves it out."""
    out = _publish(0, addresses=(RUNBOOK, POLICY, RUNBOOK), address_prefixes=(PAGES, PAGES))
    assert (out.written, out.revision) == (True, 1)
    [row] = stored.rows
    assert (row["source_uris"], row["source_uri_prefixes"]) == ([POLICY, RUNBOOK], [PAGES])
    assert row["documents_stated"] == 1
    assert _documents(_get()) == ([POLICY, RUNBOOK], [PAGES])
    [head] = _list().suites
    assert _documents(head) == ([POLICY, RUNBOOK], [PAGES])
    assert head.memory_keys == ["billing/refunds"]


@pytest.mark.parametrize(
    ("selection", "names"),
    [
        ({"addresses": (POLICY,)}, f"'{POLICY}' overlaps suite 'billing'"),
        # a prefix that covers the other suite's address
        (
            {"address_prefixes": ("https://docs.example.com/policy/",)},
            "'https://docs.example.com/policy/' overlaps suite 'billing'",
        ),
        # a prefix inside the other suite's prefix
        (
            {"address_prefixes": (PAGES + "billing/",)},
            f"'{PAGES}billing/' overlaps suite 'billing'",
        ),
        # an address under the other suite's prefix
        ({"addresses": (PAGES + "fees",)}, f"'{PAGES}fees' overlaps suite 'billing'"),
    ],
)
def test_two_suites_cannot_cover_one_address(
    stored: _Suites, selection: dict[str, Any], names: str
) -> None:
    """Fails when a second suite takes an address, or an address prefix, that another
    suite's selection in force covers or is covered by."""
    _publish(0, addresses=(POLICY,), address_prefixes=(PAGES,))
    with pytest.raises(PreconditionFailedError, match=re.escape(names)) as refused:
        _publish(0, suite="other", keys=(), **selection)
    assert "a document address is covered by one suite" in str(refused.value)
    assert len(stored.rows) == 1
    # an address beside them, and the suite's own next revision, are not an overlap
    assert _publish(0, suite="other", keys=(), addresses=(RUNBOOK,)).written
    assert _publish(1, addresses=(POLICY, PAGES + "fees"), address_prefixes=(PAGES,)).written


def test_a_memory_key_equal_to_an_address_overlaps_nothing(stored: _Suites) -> None:
    """Fails when keys and addresses are matched in one space."""
    _publish(0, keys=("shared/name",), prefixes=("billing/",), addresses=(POLICY,))
    out = _publish(
        0,
        suite="other",
        keys=(POLICY,),
        prefixes=("https://",),
        addresses=("shared/name", "billing/refunds"),
        address_prefixes=("shared/",),
    )
    assert out.written is True and len(stored.rows) == 2


def test_an_omitted_selection_keeps_the_stored_one(stored: _Suites) -> None:
    """Fails when a publish that omits both fields drops the selection, or stores a
    row other than the one a build without the columns writes."""
    _publish(0, addresses=(POLICY,), address_prefixes=(PAGES,))
    out = _publish(1, [_case(), _case("no-legal-advice", "decline")])
    assert (out.written, out.revision) == (True, 2)
    row = stored.rows[-1]
    assert (row["source_uris"], row["source_uri_prefixes"], row["documents_stated"]) == ([], [], -1)
    assert _documents(_get()) == ([POLICY], [PAGES])
    assert _documents(_list().suites[0]) == ([POLICY], [PAGES])


def test_an_explicit_empty_list_states_an_empty_selection(stored: _Suites) -> None:
    """Fails when an empty list is read as an omitted field."""
    _publish(0, addresses=(POLICY,), address_prefixes=(PAGES,))
    out = _publish(1, addresses=(), address_prefixes=())
    assert (out.written, out.revision) == (True, 2)
    row = stored.rows[-1]
    assert (row["source_uris"], row["source_uri_prefixes"], row["documents_stated"]) == ([], [], 1)
    assert _documents(_get()) == ([], [])
    # the address is free for another suite
    assert _publish(0, suite="other", keys=(), addresses=(POLICY,)).written


def test_one_stated_list_keeps_the_other_part(stored: _Suites) -> None:
    """Fails when a publish that sends one of the two fields empties the other, or
    stores a stating row that holds only the part it sent."""
    _publish(0, addresses=(POLICY,), address_prefixes=(PAGES,))
    assert _publish(1, addresses=(RUNBOOK,)).written
    row = stored.rows[-1]
    assert (row["source_uris"], row["source_uri_prefixes"]) == ([RUNBOOK], [PAGES])
    assert row["documents_stated"] == 1
    assert _publish(2, address_prefixes=()).written
    assert _documents(_get()) == ([RUNBOOK], [])
    assert _documents(_get(revision=2)) == ([RUNBOOK], [PAGES])


_OLD_COLUMNS = (
    "org, namespace, suite, revision, memory_keys, memory_key_prefixes, case_ids, case_kinds, "
    "cases, written_by, written_at"
)


def _old_revision(suite: str, revision: int, keys: tuple[str, ...] = ()) -> str:
    """A revision as a build without the document columns writes it: it names none of
    them, so the row holds their defaults."""
    case = domain.canonical([{**_case(), "withdrawn": "", "origin": []}])
    return (
        f"INSERT INTO loom.knowledge_suites ({_OLD_COLUMNS}) VALUES "
        f"('o', 'ns', '{suite}', {revision}, {list(keys)!r}, [], ['refund-window'], ['expect'], "
        f"'{case}', 'human:lead', '2026-10-21 10:00:00.000')"
    )


def _stating(suite: str, revision: int, addresses: list[str], prefixes: list[str]) -> str:
    case = domain.canonical([{**_case(), "withdrawn": "", "origin": []}])
    return (
        f"INSERT INTO loom.knowledge_suites ({_OLD_COLUMNS}, source_uris, source_uri_prefixes, "
        f"documents_stated) VALUES ('o', 'ns', '{suite}', {revision}, [], [], ['refund-window'], "
        f"['expect'], '{case}', 'human:lead', '2026-10-21 10:00:00.000', {addresses!r}, "
        f"{prefixes!r}, 1)"
    )


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """loom.knowledge_suites on clickhouse-local behind the store's own statements."""
    kept = KeptCH(tmp_path, ddl("knowledge_suites"))
    monkeypatch.setattr(suites_store, "_default_client", lambda: kept)
    _seams(monkeypatch)
    return kept


def _read_all(ch: KeptCH) -> dict[str, dict[str, tuple[int, list[str], list[str]]]]:
    """What each of the four head reads answers for every suite: the revision and the
    document selection."""
    out: dict[str, dict[str, tuple[int, list[str], list[str]]]] = {}
    for read in (suites_store.heads, suites_store.selections, suites_store.heads_with_ids):
        rows = asyncio.run(read("o", "ns", ch=ch))  # type: ignore[arg-type]
        out[read.__name__] = {
            r["suite"]: (r["revision"], r["source_uris"], r["source_uri_prefixes"]) for r in rows
        }
    out["head"] = {}
    for suite in out["heads"]:
        row = asyncio.run(suites_store.head("o", "ns", suite, ch=ch))  # type: ignore[arg-type]
        out["head"][suite] = (row["revision"], row["source_uris"], row["source_uri_prefixes"])
    return out


@needs_clickhouse
def test_a_revision_that_states_no_documents_keeps_the_last_stated_selection(
    local: KeptCH,
) -> None:
    """Fails when a row written with the defaults, as a build without the columns
    writes it, empties the selection a read serves, when a suite no revision states a
    selection for reads as selecting a document, or when an empty stated selection
    after it is not served."""
    for statement in (
        _stating("kept", 1, [POLICY], [PAGES]),
        _old_revision("kept", 2),
        _old_revision("never", 1, ("k/never",)),
        _old_revision("never", 2, ("k/never",)),
        _stating("emptied", 1, [RUNBOOK], []),
        _old_revision("emptied", 2),
        _stating("emptied", 3, [], []),
    ):
        asyncio.run(local.execute(statement))
    want = {"emptied": (3, [], []), "kept": (2, [POLICY], [PAGES]), "never": (2, [], [])}
    assert _read_all(local) == dict.fromkeys(
        ("heads", "selections", "heads_with_ids", "head"), want
    )


@needs_clickhouse
def test_a_past_revision_answers_the_selection_in_force_at_it(local: KeptCH) -> None:
    """Fails when a read of a named revision serves a selection stated after it, or
    the named revision's own empty arrays in place of the one stated before it."""
    for statement in (
        _old_revision("billing", 1, ("billing/refunds",)),
        _stating("billing", 2, [POLICY], []),
        _old_revision("billing", 3, ("billing/refunds",)),
        _stating("billing", 4, [POLICY, RUNBOOK], [PAGES]),
        _old_revision("billing", 5, ("billing/refunds",)),
    ):
        asyncio.run(local.execute(statement))
    served = [_documents(_get(revision=n)) for n in range(1, 6)]
    assert served == [
        ([], []),
        ([POLICY], []),
        ([POLICY], []),
        ([POLICY, RUNBOOK], [PAGES]),
        ([POLICY, RUNBOOK], [PAGES]),
    ]
    assert _get(revision=6).found is False
    assert _documents(_get()) == ([POLICY, RUNBOOK], [PAGES])


@needs_clickhouse
def test_an_older_builds_publish_between_two_revisions_drops_no_document(local: KeptCH) -> None:
    """A revision that states a selection, then a row with the defaults (a publish
    through a build without the columns), then a publish that omits the fields. Fails
    when any read stops serving the selection on the way, or when another suite takes
    the address after the older build's revision."""
    want = dict.fromkeys(("heads", "selections", "heads_with_ids", "head"))

    def served(revision: int) -> bool:
        return _read_all(local) == {
            name: {"billing": (revision, [POLICY], [PAGES])} for name in want
        }

    assert _publish(0, addresses=(POLICY,), address_prefixes=(PAGES,)).written
    assert served(1)
    asyncio.run(local.execute(_old_revision("billing", 2, ("billing/refunds",))))
    assert served(2)
    for claim in ({"addresses": (POLICY,)}, {"address_prefixes": (PAGES + "billing/",)}):
        with pytest.raises(PreconditionFailedError, match="overlaps suite 'billing'"):
            _publish(0, suite="other", keys=(), **claim)
    out = _publish(2, [_case(), _case("no-legal-advice", "decline")])
    assert (out.written, out.revision) == (True, 3)
    assert served(3)
    with pytest.raises(PreconditionFailedError, match="overlaps suite 'billing'"):
        _publish(0, suite="other", keys=(), addresses=(POLICY,))
    rows = asyncio.run(
        local.query_all(
            "SELECT revision, source_uris, documents_stated FROM loom.knowledge_suites "
            "ORDER BY revision"
        )
    )
    assert [(r["revision"], r["source_uris"], r["documents_stated"]) for r in rows] == [
        (1, [POLICY], 1),
        (2, [], -1),
        (3, [], -1),
    ]


def test_a_suite_of_documents_only_is_published(stored: _Suites) -> None:
    """Fails when a suite needs a memory key, or when a suite that covers only a
    document may hold no case."""
    with pytest.raises(ValidationError, match="holds a case: `cases` is empty"):
        _publish(0, [], keys=(), addresses=(POLICY,))
    with pytest.raises(ValidationError, match="every selection is empty"):
        _publish(0, keys=(), addresses=(), address_prefixes=())
    assert stored.rows == []
    for selection in ({"addresses": (POLICY,)}, {"address_prefixes": (PAGES,)}):
        name = "by-" + next(iter(selection)).replace("_", "-")
        assert _publish(0, suite=name, keys=(), **selection).written
        out = _get(name)
        assert (out.memory_keys, out.memory_key_prefixes) == ([], [])
        assert any(_documents(out))


def test_retirement_needs_all_four_selections_empty(stored: _Suites) -> None:
    """Fails when a suite whose key lists are empty is retired while it selects a
    document: it must still hold a case and keep its address."""
    _publish(0, addresses=(POLICY,))
    # the keys go, the omitted selection stays: the suite still covers the document
    with pytest.raises(ValidationError, match="holds a case: `cases` is empty"):
        _publish(1, [], keys=())
    assert _publish(1, keys=()).written
    with pytest.raises(PreconditionFailedError, match="a document address is covered by one"):
        _publish(0, suite="other", keys=(), addresses=(POLICY,))
    # all four empty: retired, with no case, and the address is free
    retired = _publish(2, [], keys=(), addresses=(), address_prefixes=())
    assert (retired.written, retired.revision) == (True, 3)
    [head] = _list().suites
    assert (head.memory_keys, head.memory_key_prefixes, *_documents(head)) == ([], [], [], [])
    assert _publish(0, suite="other", keys=(), addresses=(POLICY,)).written


def test_publishing_what_get_served_writes_nothing_with_a_document_selection(
    stored: _Suites,
) -> None:
    """Fails when the comparison with the head reads a revision's own arrays: the head
    below states no selection, so a file `get` served would write a revision."""
    _publish(0, addresses=(POLICY,), address_prefixes=(PAGES,))
    _publish(1, [_case(), _case("no-legal-advice", "decline")])  # states none
    out = _get()
    cases = [c.model_dump() for c in out.cases]
    for sent in (
        {"addresses": tuple(out.source_uris), "address_prefixes": tuple(out.source_uri_prefixes)},
        {"addresses": tuple(out.source_uris)},
        {},
    ):
        again = _publish(2, cases, keys=tuple(out.memory_keys), **sent)
        assert (again.written, again.conflict, again.revision) == (False, False, 2)
    assert len(stored.rows) == 2
    # a stale file with another selection is a conflict, not a write
    stale = _publish(1, cases, addresses=(RUNBOOK,))
    assert (stale.written, stale.conflict, stale.revision) == (False, True, 2)
    assert len(stored.rows) == 2


def test_removing_an_address_from_a_required_suite_changes_the_requirement(
    stored: _Suites, requirement_rows: list[dict[str, Any]]
) -> None:
    """Fails when a required suite with a document selection is refused, or when a
    publish that takes an address or an address prefix out of a required suite writes
    no requirement record: new text under it would pass with no trace of who let it."""
    out = _publish(0, addresses=(POLICY, RUNBOOK), address_prefixes=(PAGES,), required=True)
    assert (out.written, out.required) == (True, True)
    [row] = stored.rows
    assert (row["required"], row["source_uris"]) == (1, [POLICY, RUNBOOK])
    [on] = requirement_rows
    assert (on["required_before"], on["required"]) == (False, True)
    assert (on["addresses_removed"], on["address_prefixes_removed"]) == ([], [])

    # A publish that keeps the selection, stated or not, records nothing.
    both = ("billing/refunds", "billing/tax")
    assert _publish(1, keys=both).written
    assert len(requirement_rows) == 1
    # An address leaves, then the prefix: one record each, naming what left.
    assert _publish(2, keys=both, addresses=(POLICY,)).written
    assert _publish(3, keys=both, addresses=(POLICY,), address_prefixes=()).written
    assert [
        (r["revision"], r["addresses_removed"], r["address_prefixes_removed"])
        for r in requirement_rows[1:]
    ] == [(3, [RUNBOOK], []), (4, [], [PAGES])]
    assert all(
        r["required"] and (r["keys_removed"], r["cases_removed"]) == ([], 0)
        for r in requirement_rows[1:]
    )
    # A suite that is not required loses an address with no record.
    assert _publish(4, keys=both, required=False).written
    assert _publish(5, keys=both, addresses=()).written
    assert len(requirement_rows) == 4


@pytest.mark.parametrize("fleet", ["unread", "empty", "one below"])
def test_a_stated_selection_waits_for_the_fleet_and_an_empty_one_does_not(
    stored: _Suites,
    requirement_rows: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    fleet: str,
) -> None:
    """Fails when a selection that is not empty is taken while a live replica is below
    the migration, which would publish over it without the columns, or when a publish
    that omits the fields or states both empty waits for that migration."""

    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments is True
        if fleet == "unread":
            raise RuntimeError("ClickHouse did not answer")
        if fleet == "empty":
            return []
        at = suites_app.DOCUMENTS_MIGRATION
        return [{"schema_version": at}, {"schema_version": at - 1}]

    monkeypatch.setattr(suites_app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    for sent in (
        {"addresses": (POLICY,)},
        {"address_prefixes": (PAGES,)},
        {"addresses": (), "address_prefixes": (PAGES,)},
    ):
        with pytest.raises(OverloadedError) as refused:
            _publish(0, **sent)
        assert refused.value.extra["retry_after_s"] == 30
        assert "stores a suite's document selection" in str(refused.value)
    assert stored.rows == []
    if fleet == "one below":
        # The replica below serves suites and the requirement: these publishes land.
        assert _publish(0).written
        assert _publish(1, [_case(), _case("b", "decline")], addresses=()).written
        assert _publish(2, required=True, addresses=(), address_prefixes=()).written
        assert stored.rows[1]["documents_stated"] == 1


def test_the_gate_constant_names_the_migration_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    from server.core.paths import MIGRATIONS_DIR

    name = f"{suites_app.DOCUMENTS_MIGRATION:03d}_knowledge_suite_documents.sql"
    assert (MIGRATIONS_DIR / name).exists()
    # a build that holds the requirement and no document selection is below it
    assert suites_app.DOCUMENTS_MIGRATION > suites_app.REQUIRED_MIGRATION


def test_every_head_read_answers_the_selection_in_force() -> None:
    """Fails when a head read serves a revision's own arrays, which are empty on a
    revision that states no selection."""
    ch = RecordingCH().on("FROM loom.knowledge_suites", [])
    for read in (suites_store.heads, suites_store.selections, suites_store.heads_with_ids):
        asyncio.run(read("o", "ns", ch=ch))
    asyncio.run(suites_store.head("o", "ns", "billing", ch=ch))
    asyncio.run(suites_store.head("o", "ns", "billing", 3, ch=ch))
    statements = [" ".join(s.sql.split()) for s in ch.statements("loom.knowledge_suites")]
    assert len(statements) == 5
    for sql in statements:
        assert (
            "argMaxIf((source_uris, source_uri_prefixes), revision, documents_stated >= 0) "
            "AS documents"
        ) in sql
        assert "documents.1 AS source_uris, documents.2 AS source_uri_prefixes" in sql
        # the arrays are read through the aggregate only, never from the head row
        assert sql.count("source_uris") == 2 and sql.count("source_uri_prefixes") == 2


def test_the_audit_subject_counts_addresses_and_holds_none(stored: _Suites) -> None:
    """Fails when a publish's audit row holds an address, counts one twice, or names a
    document list the request left out."""

    def subject(**documents: Any) -> dict[str, Any]:
        body = KnowledgeSuitesPublishInput(
            org="o",
            namespace="ns",
            suite="billing",
            expected_revision=0,
            memory_keys=[],
            memory_key_prefixes=[],
            cases=[_case()],
            **documents,
        )
        answer = {"written": True, "conflict": False, "revision": 1}
        return suites_app.publish_audit_subject(body, answer)

    both = subject(source_uris=[POLICY, RUNBOOK, POLICY], source_uri_prefixes=[PAGES])
    assert (both["source_uris"], both["source_uri_prefixes"]) == (2, 1)
    recorded = json.dumps(both)
    assert "docs.example.com" not in recorded
    one = subject(source_uris=[])
    assert one["source_uris"] == 0 and "source_uri_prefixes" not in one
    none = subject()
    assert "source_uris" not in none and "source_uri_prefixes" not in none


def test_the_rolling_upgrade_rule_names_the_migration_and_the_page_cites_its_number() -> None:
    """Fails when the rule leaves the page, names another migration file or constant
    than the gate reads, or the architecture page cites another number."""
    page = (ROOT / "docs/architecture/rolling-upgrades.md").read_text()
    rule = re.search(
        r"^(\d+)\. \*\*A suite's document selection\*\*(.*?)(?=^\d+\. \*\*|^## )",
        page,
        re.S | re.M,
    )
    assert rule is not None
    number, text = rule.group(1), " ".join(rule.group(2).split())
    assert f"`{suites_app.DOCUMENTS_MIGRATION:03d}_knowledge_suite_documents.sql`" in text
    assert "`DOCUMENTS_MIGRATION`" in text
    assert "`documents_stated`" in text and "`target_kind`" in text
    assert "keeps the selection of the newest revision that states one" in text
    assert "reads a suite of documents only as covering nothing" in text
    assert len(re.findall(rf"^{number}\. \*\*", page, re.M)) == 1
    architecture = " ".join((ROOT / "docs/architecture/regression-suites.md").read_text().split())
    assert f"[rule {number}](rolling-upgrades.md#the-rules)" in architecture


# The evidence a case pins: the memory key the suite covers, at its version and the
# digest of its value.
_PIN_KEY = "billing/refunds"
_PINNED_SHA, _CHANGED_SHA = "1" * 64, "2" * 64


class _Items:
    """The current revision and digest of each item a pin may name, by kind and name, as
    the pin reads find them; `asked` records each read, and `sequential` whether it ran
    with sequential consistency."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, Current]] = {
            "memory_version": {_PIN_KEY: Current("7", _PINNED_SHA)}
        }
        self.asked: list[tuple[str, list[str]]] = []
        self.sequential: list[bool] = []

    def reads(self) -> dict[str, Any]:
        def read(kind: str) -> Any:
            async def answer(org: str, namespace: str, names: list[str]) -> dict[str, Current]:
                self.asked.append((kind, sorted(names)))
                self.sequential.append(sequential_reads_active())
                return {
                    n: self.held.get(kind, {})[n] for n in names if n in self.held.get(kind, {})
                }

            return answer

        return {kind: read(kind) for kind in suites_app.suite_pins._READS}


@pytest.fixture
def items(stored: _Suites, monkeypatch: pytest.MonkeyPatch) -> _Items:
    found = _Items()
    monkeypatch.setattr(suites_app.suite_pins, "_READS", found.reads())
    return found


def _pin(**fields: str) -> dict[str, str]:
    return {"kind": "memory_version", "key": _PIN_KEY, **fields}


def _served(out: Any) -> list[dict[str, Any]]:
    """The cases `get` served, as a publish takes them back."""
    return [case.model_dump() for case in out.cases]


def test_a_pin_is_stored_at_its_items_current_revision_and_digest(
    stored: _Suites, items: _Items
) -> None:
    assert _publish(0, [_case(pins=[_pin(namespace="ns")]), _case("b", "decline")]).written
    plain, pinned = json.loads(stored.rows[0]["cases"])  # sorted by id
    stored_pin = {
        "kind": "memory_version",
        "namespace": "",
        "key": _PIN_KEY,
        "path": "",
        "revision": "7",
        "digest": _PINNED_SHA,
    }
    assert pinned["pins"] == [stored_pin]
    # a case without pins stores no `pins` key
    assert plain["case_id"] == "b" and "pins" not in plain
    out = _get()
    assert out.drifted == []
    assert [[p.model_dump() for p in c.pins] for c in out.cases] == [[], [stored_pin]]


def test_republishing_what_get_served_reads_no_item_and_writes_nothing(
    stored: _Suites, items: _Items
) -> None:
    _publish(0, [_case(pins=[_pin()])])
    items.asked.clear()
    again = _publish(1, _served(_get()))
    assert (again.written, again.revision) == (False, 1)
    assert len(stored.rows) == 1
    # `get` read the item once to answer `drifted`; the publish read none
    assert items.asked == [("memory_version", [_PIN_KEY])]


def test_a_file_that_only_reorders_a_cases_pins_writes_nothing(
    stored: _Suites, items: _Items
) -> None:
    items.held["document_revision"] = {"a.md": Current("3", _CHANGED_SHA)}
    document = _pin(kind="document_revision", key="a.md")
    _publish(0, [_case(pins=[_pin(), document])])
    (served,) = _served(_get())
    again = _publish(1, [{**served, "pins": served["pins"][::-1]}])
    assert (again.written, again.revision) == (False, 1)
    assert len(stored.rows) == 1


def test_a_changed_item_reads_drifted_until_a_publish_pins_it_again(
    stored: _Suites, items: _Items
) -> None:
    _publish(0, [_case(pins=[_pin()]), _case("b", "decline")])
    items.held["memory_version"][_PIN_KEY] = Current("8", _CHANGED_SHA)
    assert _get().drifted == ["refund-window"]
    # what `get` served keeps the stored pin: still drifted, nothing written
    assert _publish(1, _served(_get())).written is False
    assert _get().drifted == ["refund-window"]
    # an empty revision pins the current item
    repinned = [
        {**case, "pins": [{**pin, "revision": "", "digest": ""} for pin in case["pins"]]}
        for case in _served(_get())
    ]
    assert (_publish(1, repinned).revision, _get().drifted) == (2, [])
    (pin,) = json.loads(stored.rows[-1]["cases"])[1]["pins"]
    assert (pin["revision"], pin["digest"]) == ("8", _CHANGED_SHA)
    # an item that is gone drifts too
    items.held["memory_version"].clear()
    assert _get().drifted == ["refund-window"]
    # an earlier revision reads its own pins
    assert _get(revision=1).drifted == ["refund-window"]


def test_a_publish_reads_the_items_it_pins_sequentially(stored: _Suites, items: _Items) -> None:
    """Fails when a pin is resolved outside `own_write_reads()`: on a replica behind the
    item's last write, the publish would store the previous version and digest, or
    refuse a key written just before."""
    _publish(0, [_case(pins=[_pin()])])
    items.held["memory_version"][_PIN_KEY] = Current("8", _CHANGED_SHA)
    # from a head: the head read and the pin reads share the scope
    assert _publish(1, [_case(pins=[_pin()])]).revision == 2
    assert items.sequential == [True, True]
    assert not sequential_reads_active()


def test_a_pin_of_no_item_or_of_a_past_revision_is_refused(stored: _Suites, items: _Items) -> None:
    with pytest.raises(ValidationError) as missing:
        _publish(0, [_case(pins=[_pin(key="billing/other")])])
    assert missing.value.extra["reason"] == "pin_not_found"
    with pytest.raises(ValidationError) as past:
        _publish(0, [_case(pins=[_pin(revision="6")])])
    assert past.value.extra["reason"] == "pin_not_current"
    assert stored.rows == []


def test_a_pin_of_another_namespace_is_refused_before_any_read(
    stored: _Suites, items: _Items, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_fleet(ch: Any, migration: int) -> bool:
        raise AssertionError("the fleet was read")

    monkeypatch.setattr(suites_app.machines, "fleet_at", _no_fleet)
    with pytest.raises(ValidationError) as refused:
        _publish(0, [_case(pins=[_pin(namespace="other")])])
    assert refused.value.extra["reason"] == "pin_outside_namespace"
    assert (items.asked, stored.rows) == ([], [])


@pytest.mark.parametrize("fleet", ["unread", "empty", "one below"])
def test_a_case_with_a_pin_waits_for_the_fleet_and_one_without_does_not(
    stored: _Suites, items: _Items, monkeypatch: pytest.MonkeyPatch, fleet: str
) -> None:
    """Fails when a pin is taken while a live replica is below the migration, whose
    republish of the suite would drop the pin, or when a suite without pins waits."""

    async def _read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments is True
        if fleet == "unread":
            raise RuntimeError("ClickHouse did not answer")
        if fleet == "empty":
            return []
        at = suites_app.PINS_MIGRATION
        return [{"schema_version": at}, {"schema_version": at - 1}]

    monkeypatch.setattr(suites_app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    with pytest.raises(OverloadedError) as refused:
        _publish(0, [_case(pins=[_pin()])])
    assert refused.value.extra["retry_after_s"] == 30
    assert "stores a case's evidence pins" in str(refused.value)
    assert (stored.rows, items.asked) == ([], [])
    if fleet == "one below":
        assert _publish(0).written


def test_the_pins_gate_constant_names_the_migration_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    from server.core.paths import MIGRATIONS_DIR

    name = f"{suites_app.PINS_MIGRATION:03d}_suite_case_pins_gate.sql"
    assert (MIGRATIONS_DIR / name).exists()
    assert suites_app.PINS_MIGRATION > suites_app.DOCUMENTS_MIGRATION


def test_the_audit_subject_counts_pins_and_names_none(stored: _Suites) -> None:
    def subject(*cases: dict[str, Any]) -> dict[str, Any]:
        body = KnowledgeSuitesPublishInput(
            org="o",
            namespace="ns",
            suite="billing",
            expected_revision=0,
            memory_keys=[],
            memory_key_prefixes=[],
            cases=list(cases),
        )
        answer = {"written": True, "conflict": False, "revision": 1}
        return suites_app.publish_audit_subject(body, answer)

    pinned = subject(_case(pins=[_pin(), _pin(kind="document_revision", key="a.md")]))
    assert pinned["pins"] == 2
    assert _PIN_KEY not in json.dumps(pinned) and "a.md" not in json.dumps(pinned)
    assert "pins" not in subject(_case())


def test_the_rolling_upgrade_rule_for_pins_names_the_migration_and_the_page_cites_it() -> None:
    page = (ROOT / "docs/architecture/rolling-upgrades.md").read_text()
    rule = re.search(
        r"^(\d+)\. \*\*A case's evidence pins\*\*(.*?)(?=^\d+\. \*\*|^## )", page, re.S | re.M
    )
    assert rule is not None
    number, text = rule.group(1), " ".join(rule.group(2).split())
    assert f"`{suites_app.PINS_MIGRATION:03d}_suite_case_pins_gate.sql`" in text
    assert "`PINS_MIGRATION`" in text and "`machines.fleet_at`" in text
    assert len(re.findall(rf"^{number}\. \*\*", page, re.M)) == 1
    architecture = " ".join((ROOT / "docs/architecture/regression-suites.md").read_text().split())
    assert f"[rule {number}](rolling-upgrades.md#the-rules)" in architecture
