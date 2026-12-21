"""Results of a regression suite's cases for one content of a memory key or of a
document: a submit stores one complete set for the suite's current revision under the
token's actor, and one read returns the state of that content with the comparison of
its newest set. A key and a document's address are two spaces, told apart by the set's
kind."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import pydantic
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
    KnowledgeSuitesResultsInput,
    KnowledgeSuitesSubmitResultsInput,
)
from server.knowledge.app import suite_checks
from server.knowledge.app import suite_results as app
from server.knowledge.app.suites import DOCUMENTS_MIGRATION
from server.knowledge.domain.suite_pins import Current
from server.knowledge.store import suite_results as store
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

RUNNER = principal("admin", namespaces=("ns",), subject="suite-runner")
SHA = "a" * 64
OTHER_SHA = "b" * 64
KEY = "billing/refunds"
ADDRESS = "https://docs.example.com/policies/refunds"
HANDBOOK = "https://docs.example.com/handbook/"
ONE_TARGET = "name exactly one of memory_key and source_uri"
OPS = ("knowledge.suites.submit_results", "knowledge.suites.results")
# The suite `billing` at revision 5: it covers one key and one key prefix, one document
# address and one address prefix, and holds three cases, as `heads_with_ids` reads it.
HEAD = {
    "suite": "billing",
    "revision": 5,
    "required": 0,
    "memory_keys": [KEY],
    "memory_key_prefixes": ["billing/plans/"],
    "source_uris": [ADDRESS],
    "source_uri_prefixes": [HANDBOOK],
    "case_ids": ["card-number", "old-window", "refund-window"],
    "case_kinds": ["decline", "must_not_state", "expect"],
    "written_by": "human:lead@example.com",
    "written_at": datetime(2026, 10, 21, 12, 0, 0),
    # The revision's pinned cases as `pinned_cases` reads them: none.
    "pinned": [],
}
# The gate itself: the `ch` fixture replaces it on the module the handler reads.
_FLEET_AT = machines.fleet_at


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """A ClickHouse that holds the suite `billing` and no result set, behind a fleet
    that runs the results migration."""
    fake = RecordingCH().on(
        "FROM loom.knowledge_suites",
        lambda sql, params: [HEAD] if params.get("suite", "billing") == "billing" else [],
    )
    fake.on("FROM loom.knowledge_suite_results", [])
    fake.install(monkeypatch, "server.knowledge.app.suite_results")

    async def _fleet(client: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(app.machines, "fleet_at", _fleet)
    return fake


def _outcomes(**candidate: str) -> list[dict[str, Any]]:
    """One outcome a case of `HEAD`, a pass unless `candidate` says otherwise (a case id
    with `-` is passed with `_`)."""
    sent = {name.replace("_", "-"): outcome for name, outcome in candidate.items()}
    return [{"case_id": c, "candidate": sent.get(c, "pass")} for c in HEAD["case_ids"]]


def _body(**fields: Any) -> KnowledgeSuitesSubmitResultsInput:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "revision": 5,
        "memory_key": KEY,
        "content_sha256": SHA,
        "outcomes": _outcomes(),
        "config": {"model": "m-1", "grader": "exact", "trials": "3 of 3"},
    }
    return KnowledgeSuitesSubmitResultsInput(**{**base, **fields})


def _submit(**fields: Any) -> Any:
    with acting_as(RUNNER):
        return asyncio.run(app.handle_knowledge_suites_submit_results(_body(**fields)))


def _results(key: str | None = KEY, sha: str = SHA, *, source_uri: str | None = None) -> Any:
    body = KnowledgeSuitesResultsInput(
        org="o", namespace="ns", memory_key=key, source_uri=source_uri, content_sha256=sha
    )
    with acting_as(RUNNER):
        return asyncio.run(app.handle_knowledge_suites_results(body))


def _stored(ch: RecordingCH) -> list[dict[str, Any]]:
    return ch.inserted("loom.knowledge_suite_results")


# --- submit ---------------------------------------------------------------------------


def test_a_complete_set_for_the_head_is_stored_once(ch: RecordingCH) -> None:
    sent = [
        {"case_id": "refund-window", "candidate": "pass", "baseline": "fail"},
        {"case_id": "card-number", "candidate": "pass", "baseline": "pass"},
        {"case_id": "old-window", "candidate": "pass"},
    ]
    out = _submit(outcomes=sent, memory_key="billing/plans/pro")
    assert (out.state, out.passed, out.failed, out.unavailable) == ("satisfied", 3, 0, 0)
    [row] = _stored(ch)
    recorded_at = row.pop("recorded_at")
    assert isinstance(recorded_at, datetime) and recorded_at.tzinfo is None
    assert row == {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "memory_key": "billing/plans/pro",
        "target_kind": "memory",
        "content_sha256": SHA,
        "suite_revision": 5,
        # the three arrays are parallel, in case id order, whatever order was sent
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["pass", "pass", "pass"],
        "baseline": ["pass", "", "fail"],
        "config": {"model": "m-1", "grader": "exact", "trials": "3 of 3"},
        "runner": "process:suite-runner",
    }


@pytest.mark.parametrize(
    ("outcomes", "want"),
    [
        ({"refund_window": "fail"}, ("failed", 2, 1, 0)),
        ({"refund_window": "unavailable"}, ("missing", 2, 0, 1)),
        ({"refund_window": "fail", "card_number": "unavailable"}, ("failed", 1, 1, 1)),
    ],
)
def test_the_answer_is_the_state_and_counts_of_the_set(
    ch: RecordingCH, outcomes: dict[str, str], want: tuple[str, int, int, int]
) -> None:
    out = _submit(outcomes=_outcomes(**outcomes))
    assert (out.state, out.passed, out.failed, out.unavailable) == want
    assert len(_stored(ch)) == 1


def test_a_subset_or_an_unknown_case_is_refused(ch: RecordingCH) -> None:
    with pytest.raises(ValidationError, match=r"revision 5.*missing \['refund-window'\]"):
        _submit(outcomes=_outcomes()[:2])
    extra = [*_outcomes(), {"case_id": "made-up", "candidate": "pass"}]
    with pytest.raises(ValidationError, match=r"unknown \['made-up'\]"):
        _submit(outcomes=extra)
    with pytest.raises(ValidationError, match="'card-number'.*twice"):
        _submit(outcomes=[*_outcomes(), _outcomes()[0]])
    assert _stored(ch) == []


def test_a_set_for_a_revision_that_is_not_the_head_is_refused(ch: RecordingCH) -> None:
    for revision in (4, 6):
        with pytest.raises(PreconditionFailedError) as refused:
            _submit(revision=revision)
        assert str(refused.value) == (
            f"suite billing is at revision 5; these results are for revision {revision}"
        )
    assert _stored(ch) == []


def test_a_suite_with_no_revision_is_not_found(ch: RecordingCH) -> None:
    with pytest.raises(NotFoundError, match="'shipping'"):
        _submit(suite="shipping")
    assert _stored(ch) == []


def test_a_key_the_suite_does_not_cover_is_refused(ch: RecordingCH) -> None:
    with pytest.raises(ValidationError, match="does not cover memory key 'shipping/eta'"):
        _submit(memory_key="shipping/eta")
    assert _stored(ch) == []


def test_exactly_one_target_is_named() -> None:
    """Fails when a submit or a read that names a memory key and a document, or neither,
    is taken: the handler would store or read one of the two without saying which."""
    both = {"memory_key": KEY, "source_uri": ADDRESS}
    neither = {"memory_key": None, "source_uri": None}
    for named in (both, neither):
        with pytest.raises(pydantic.ValidationError, match=ONE_TARGET):
            _body(**named)
        with pytest.raises(pydantic.ValidationError, match=ONE_TARGET):
            KnowledgeSuitesResultsInput(org="o", namespace="ns", content_sha256=SHA, **named)
    # a body that leaves both out, as one written for neither field does
    with pytest.raises(pydantic.ValidationError, match=ONE_TARGET):
        KnowledgeSuitesResultsInput(org="o", namespace="ns", content_sha256=SHA)
    # each alone is taken, and an address is kept exactly as sent
    spaced = "https://docs.example.com/Policies/Refunds%20and%20fees/ "
    assert _body(memory_key=None, source_uri=spaced).source_uri == spaced
    read = KnowledgeSuitesResultsInput(
        org="o", namespace="ns", source_uri=spaced, content_sha256=SHA
    )
    assert (read.memory_key, read.source_uri) == (None, spaced)
    assert _body().source_uri is None
    for address in ("", "x" * 1025):
        with pytest.raises(pydantic.ValidationError):
            _body(memory_key=None, source_uri=address)
    assert len(_body(memory_key=None, source_uri="x" * 1024).source_uri or "") == 1024


def test_a_document_result_names_its_kind(ch: RecordingCH) -> None:
    """Fails when a document's set is stored as one about a memory key, when a memory
    key's row names no kind, or when the audit row of a document's set names a key."""
    body = _body(memory_key=None, source_uri=ADDRESS)
    with acting_as(RUNNER):
        answer = asyncio.run(app.handle_knowledge_suites_submit_results(body))
    assert (answer.state, answer.passed) == ("satisfied", 3)
    _submit()
    document, memory = _stored(ch)
    assert (document["memory_key"], document["target_kind"]) == (ADDRESS, "document")
    assert (memory["memory_key"], memory["target_kind"]) == (KEY, "memory")
    # the row a memory key's set writes, but for the two columns that name the target
    target = {"memory_key", "target_kind", "recorded_at"}
    rest = [{k: v for k, v in row.items() if k not in target} for row in (document, memory)]
    assert rest[0] == rest[1] and document["runner"] == "process:suite-runner"

    subject = app.submit_audit_subject(body, answer.model_dump())
    assert subject == {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "revision": 5,
        "source_uri": ADDRESS,
        "content_sha256": SHA,
        "passed": 3,
        "failed": 0,
        "unavailable": 0,
        "drifted": 0,
        "config_keys": ["grader", "model", "trials"],
    }

    # an address under a prefix of the suite is covered; one outside it is refused
    assert _submit(memory_key=None, source_uri=HANDBOOK + "leave").state == "satisfied"
    with pytest.raises(ValidationError) as refused:
        _submit(memory_key=None, source_uri="https://other.example.com/refunds")
    assert str(refused.value) == (
        "suite 'billing' does not cover document 'https://other.example.com/refunds'"
    )
    # a key the suite covers is no address of it, and an address is no key
    with pytest.raises(ValidationError, match=f"does not cover document {KEY!r}"):
        _submit(memory_key=None, source_uri=KEY)
    with pytest.raises(ValidationError, match=f"does not cover memory key {ADDRESS!r}"):
        _submit(memory_key=ADDRESS)
    assert [row["memory_key"] for row in _stored(ch)] == [ADDRESS, KEY, HANDBOOK + "leave"]


def test_a_document_result_waits_on_the_documents_migration(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document's set is stored while a replica below the document columns
    would store it as a memory key's, or when a memory key's set waits on that
    migration."""
    asked: list[int] = []

    async def _one_below(client: Any, migration: int) -> bool:
        asked.append(migration)
        return migration < DOCUMENTS_MIGRATION

    monkeypatch.setattr(app.machines, "fleet_at", _one_below)
    with pytest.raises(OverloadedError) as refused:
        _submit(memory_key=None, source_uri=ADDRESS)
    assert str(refused.value) == (
        "not every replica stores a document's suite results yet; retry once the rollout is done"
    )
    assert refused.value.extra["retry_after_s"] == 30
    # refused before any read
    assert ch.calls == []
    assert _submit().state == "satisfied"
    assert asked == [DOCUMENTS_MIGRATION, app.RESULTS_MIGRATION]
    assert app.RESULTS_MIGRATION < DOCUMENTS_MIGRATION
    assert [row["target_kind"] for row in _stored(ch)] == ["memory"]

    async def _unread(client: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        raise RuntimeError("ClickHouse did not answer")

    monkeypatch.setattr(app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _unread)
    with pytest.raises(OverloadedError):
        _submit(memory_key=None, source_uri=ADDRESS)
    assert len(_stored(ch)) == 1


def test_a_set_names_its_model(ch: RecordingCH) -> None:
    for config in ({}, {"grader": "exact"}, {"model": " "}):
        with pytest.raises(ValidationError, match="`model`"):
            _submit(config=config)
    with pytest.raises(ValidationError, match="'Model'"):
        _submit(config={"model": "m-1", "Model": "m-2"})
    with pytest.raises(pydantic.ValidationError):
        _body(config={"model": "m-1", **{f"k{i}": "v" for i in range(16)}})
    # refused before any read
    assert ch.calls == []


def test_the_hash_is_lower_case_hex() -> None:
    for sha in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, "", f" {'a' * 63}"):
        with pytest.raises(pydantic.ValidationError):
            _body(content_sha256=sha)
        with pytest.raises(pydantic.ValidationError):
            KnowledgeSuitesResultsInput(org="o", namespace="ns", memory_key=KEY, content_sha256=sha)


def test_the_body_takes_at_most_200_outcomes_of_three_values() -> None:
    with pytest.raises(pydantic.ValidationError):
        _body(outcomes=[])
    with pytest.raises(pydantic.ValidationError):
        _body(outcomes=[{"case_id": f"c{i}", "candidate": "pass"} for i in range(201)])
    with pytest.raises(pydantic.ValidationError):
        _body(outcomes=[{"case_id": "refund-window", "candidate": "skipped"}])
    with pytest.raises(pydantic.ValidationError):
        _body(revision=0)


def test_the_runner_comes_from_the_token(ch: RecordingCH) -> None:
    fields = set(KnowledgeSuitesSubmitResultsInput.model_fields)
    assert not fields & {"runner", "actor", "written_by", "recorded_at"}
    person = principal(
        "admin", namespaces=("ns",), subject="lead@example.com", service_account=False
    )
    with acting_as(person):
        asyncio.run(app.handle_knowledge_suites_submit_results(_body()))
    _submit()
    assert [row["runner"] for row in _stored(ch)] == [
        "human:lead@example.com",
        "process:suite-runner",
    ]


def test_submit_reads_no_memory_row(ch: RecordingCH) -> None:
    """A set is stored for a hash no proposal holds: the submit reads the pins of the
    revision it names, then the suite's current revision, and no item when no case
    holds a pin."""
    _submit(content_sha256="c" * 64)
    assert len(_stored(ch)) == 1
    pins, read = ch.statements()
    assert pins.params["revisions"] == [("billing", 5)] and "AS pinned" in pins.sql
    sql = " ".join(read.sql.split())
    assert "FROM loom.knowledge_suites WHERE org = {org:String} AND namespace = {ns:String}" in sql
    assert "suite = {suite:String}" in sql and "case_ids" in sql
    assert "cases" not in sql.replace("case_ids", "")  # no case text
    assert read.params == {"org": "o", "ns": "ns", "suite": "billing", "lim": 200}
    assert not ch.statements("loom.memory")


@pytest.mark.parametrize("fleet", ["behind", "empty", "unread"])
def test_submit_waits_for_the_fleet(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch, fleet: str
) -> None:
    async def _read_live(client: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments is True  # every deployment, not only this one
        if fleet == "unread":
            raise RuntimeError("ClickHouse did not answer")
        if fleet == "empty":
            return []
        at = app.RESULTS_MIGRATION
        return [{"schema_version": at}, {"schema_version": at - 1}]

    monkeypatch.setattr(app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    with pytest.raises(OverloadedError) as refused:
        _submit()
    assert refused.value.extra["retry_after_s"] == 30
    assert ch.calls == []


def test_a_fleet_at_the_migration_stores_the_set(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _read_live(client: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return [{"schema_version": app.RESULTS_MIGRATION}]

    monkeypatch.setattr(app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    assert _submit().state == "satisfied" and len(_stored(ch)) == 1


def test_the_results_migration_constant_names_the_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    from server.core.paths import MIGRATIONS_DIR
    from server.knowledge.app.suites import SUITES_MIGRATION

    assert (MIGRATIONS_DIR / f"{app.RESULTS_MIGRATION:03d}_knowledge_suite_results.sql").exists()
    # a build that serves suites and not results is below the gate
    assert app.RESULTS_MIGRATION > SUITES_MIGRATION


def test_the_audit_subject_holds_counts_and_no_case_id(ch: RecordingCH) -> None:
    body = _body(
        outcomes=_outcomes(refund_window="fail", card_number="unavailable"),
        config={"model": "secret-model-name", "grader": "rubric v2", "candidate_read": "added"},
    )
    with acting_as(RUNNER):
        answer = asyncio.run(app.handle_knowledge_suites_submit_results(body))
    subject = app.submit_audit_subject(body, answer.model_dump())
    assert subject == {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "revision": 5,
        "memory_key": KEY,
        "content_sha256": SHA,
        "passed": 1,
        "failed": 1,
        "unavailable": 1,
        "drifted": 0,
        "config_keys": ["candidate_read", "grader", "model"],
    }
    recorded = json.dumps(subject)
    for case_id in HEAD["case_ids"]:
        assert case_id not in recorded
    for value in body.config.values():
        assert value not in recorded
    op = OPERATIONS_BY_NAME["knowledge.suites.submit_results"]
    assert op.audit is True and op.audit_subject is app.submit_audit_subject
    assert OPERATIONS_BY_NAME["knowledge.suites.results"].audit is False


# --- results --------------------------------------------------------------------------


def test_a_key_no_suite_covers_reads_not_covered(ch: RecordingCH) -> None:
    out = _results("shipping/eta")
    assert out.model_dump() == {
        "covered": False,
        "suite": "",
        "revision": 0,
        "required": False,
        "state": "",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "drifted": 0,
        "runner": "",
        "config": {},
        "recorded_at": None,
        "earlier": 0,
        "earlier_failed": 0,
        "cases": [],
        "kinds": {},
    }
    # one read of the namespace's suites and none of the results
    assert len(ch.statements()) == 1 and not ch.statements("loom.knowledge_suite_results")


def test_a_covered_key_with_no_set_reads_missing(ch: RecordingCH) -> None:
    out = _results("billing/plans/pro")
    assert (out.covered, out.suite, out.revision, out.state) == (True, "billing", 5, "missing")
    assert (out.passed, out.failed, out.unavailable, out.cases) == (0, 0, 0, [])
    assert (out.runner, out.config, out.recorded_at) == ("", {}, None)
    assert out.kinds == {"decline": 1, "expect": 1, "must_not_state": 1}
    heads, sets, pins = ch.statements()
    assert "suite = {suite:String}" not in heads.sql and "case_ids" in heads.sql
    # the pins of the covering revision, by its name and number
    assert pins.params["revisions"] == [("billing", 5)] and "AS pinned" in pins.sql
    assert sets.params == {
        "org": "o",
        "ns": "ns",
        "key": "billing/plans/pro",
        "kind": "memory",
        "suite": "billing",
        "sha": SHA,
        "rev": 5,
    }
    scope = "WHERE org = {org:String} AND namespace = {ns:String}"
    assert scope in " ".join(heads.sql.split()) and scope in " ".join(sets.sql.split())


def test_the_deciding_set_is_served_with_each_case_and_its_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = datetime(2026, 10, 22, 9, 30, 0)
    deciding = {
        "content_sha256": SHA,
        "suite_revision": 5,
        "sets": 3,
        "failed_sets": 2,
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["fail", "unavailable", "pass"],
        "baseline": ["pass", "pass", "fail"],
        "config": {"model": "m-1"},
        "runner": "process:suite-runner",
        "recorded_at": at,
        "passed": 1,
        "failed": 1,
        "unavailable": 1,
    }
    other = {**deciding, "content_sha256": OTHER_SHA, "sets": 1, "failed_sets": 0}
    fake = RecordingCH().on("FROM loom.knowledge_suites", [{**HEAD, "case_kinds": ["decline"] * 3}])
    fake.on("FROM loom.knowledge_suite_results", [deciding, other])
    fake.install(monkeypatch, "server.knowledge.app.suite_results")
    out = _results()
    assert (out.state, out.passed, out.failed, out.unavailable) == ("failed", 1, 1, 1)
    assert (out.runner, out.config, out.recorded_at) == (
        "process:suite-runner",
        {"model": "m-1"},
        at,
    )
    # two older sets, of which one failed: the deciding set's own failure is not earlier
    assert (out.earlier, out.earlier_failed) == (2, 1)
    assert [c.model_dump() for c in out.cases] == [
        {
            "case_id": "card-number",
            "kind": "decline",
            "baseline": "pass",
            "candidate": "fail",
            "change": "regressed",
            "drifted": False,
        },
        {
            "case_id": "old-window",
            "kind": "decline",
            "baseline": "pass",
            "candidate": "unavailable",
            "change": "unavailable",
            "drifted": False,
        },
        {
            "case_id": "refund-window",
            "kind": "decline",
            "baseline": "fail",
            "candidate": "pass",
            "change": "fixed",
            "drifted": False,
        },
    ]
    # a kind the revision has no case of is named with 0
    assert out.kinds == {"decline": 3, "expect": 0, "must_not_state": 0}


def test_a_drifted_case_leaves_the_counts_and_the_set_reads_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a case whose pinned evidence changed counts as a failure or a pass:
    its outcome is no evidence until a publish pins the current item."""
    pin = {
        "kind": "memory_version",
        "namespace": "",
        "key": KEY,
        "path": "",
        "revision": "7",
        "digest": "1" * 64,
    }
    pinned = json.dumps({"case_id": "card-number", "pins": [pin]})
    deciding = {
        "content_sha256": SHA,
        "suite_revision": 5,
        "sets": 1,
        "failed_sets": 1,
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["fail", "pass", "pass"],
        "baseline": ["pass", "pass", "pass"],
        "config": {"model": "m-1"},
        "runner": "process:suite-runner",
        "recorded_at": datetime(2026, 10, 22, 9, 30, 0),
        "passed": 2,
        "failed": 1,
        "unavailable": 0,
    }
    fake = RecordingCH().on("FROM loom.knowledge_suites", [{**HEAD, "pinned": [pinned]}])
    fake.on("FROM loom.knowledge_suite_results", [deciding])
    fake.install(monkeypatch, "server.knowledge.app.suite_results")

    async def _changed(org: str, namespace: str, keys: list[str]) -> dict[str, Current]:
        return {KEY: Current("8", "2" * 64)}

    monkeypatch.setattr(app.suite_pins, "_READS", {"memory_version": _changed})
    out = _results()
    assert (out.state, out.passed, out.failed, out.unavailable, out.drifted) == (
        "missing",
        2,
        0,
        0,
        1,
    )
    assert [(c.case_id, c.candidate, c.drifted) for c in out.cases] == [
        ("card-number", "fail", True),
        ("old-window", "pass", False),
        ("refund-window", "pass", False),
    ]


# The case `card-number` of `HEAD` pins a memory value, stored at revision 7.
_PINNED_CASE = json.dumps(
    {
        "case_id": "card-number",
        "pins": [
            {
                "kind": "memory_version",
                "namespace": "",
                "key": "policy/cards",
                "path": "",
                "revision": "7",
                "digest": "1" * 64,
            }
        ],
    }
)
# The newest set of each content and revision recorded for `KEY` and for `ADDRESS`, its
# outcomes in the order of `HEAD["case_ids"]`.
_GROUPS = [
    (SHA, 5, ["fail", "pass", "pass"]),
    (OTHER_SHA, 5, ["pass", "unavailable", "pass"]),
    (SHA, 4, ["fail", "fail", "fail"]),
]


def _group_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """`_GROUPS` as the result table's statements answer them: one row a group for each
    asked key, with the case ids only when the statement selects them, or the asked
    group first and one other."""
    rows = [
        {
            "content_sha256": sha,
            "suite_revision": revision,
            "sets": 1,
            "case_ids": HEAD["case_ids"],
            "candidate": candidate,
            "passed": candidate.count("pass"),
            "failed": candidate.count("fail"),
            "unavailable": candidate.count("unavailable"),
        }
        for sha, revision, candidate in _GROUPS
    ]
    if "{keys:Array(String)}" in sql:
        cut = () if "AS case_ids" in sql else ("case_ids", "candidate")
        return [
            {"memory_key": key, "suite": "billing"}
            | {name: value for name, value in row.items() if name not in cut}
            for key in params["keys"]
            for row in rows
        ]
    asked = (params["sha"], params["rev"])
    rows.sort(key=lambda r: (r["content_sha256"], r["suite_revision"]) != asked)
    deciding = {
        "failed_sets": 0,
        "baseline": ["", "", ""],
        "config": {"model": "m-1"},
        "runner": "process:suite-runner",
        "recorded_at": datetime(2026, 10, 22, 9, 30, 0),
    }
    return [{**deciding, **row} for row in rows[:2]]


@pytest.mark.suite_gate
@pytest.mark.parametrize("pinned", [[_PINNED_CASE], []], ids=["drifted", "no pins"])
def test_the_checks_count_a_drifted_case_as_the_results_read_does(
    monkeypatch: pytest.MonkeyPatch, pinned: list[str]
) -> None:
    """Fails when the listing, a held write or an acceptance (`for_keys`,
    `for_documents`) answers another state or other counts than `knowledge.suites.results`
    for the same rows, or when a set at an earlier revision is counted again without the
    case that drifted at the current one."""
    fake = RecordingCH().on("FROM loom.knowledge_suites", [{**HEAD, "pinned": pinned}])
    fake.on("FROM loom.knowledge_suite_results", _group_rows)
    fake.install(monkeypatch, "server.knowledge.app.suite_results")

    async def _changed(org: str, namespace: str, keys: list[str]) -> dict[str, Current]:
        return {"policy/cards": Current("8", "2" * 64)}

    monkeypatch.setattr(app.suite_pins, "_READS", {"memory_version": _changed})
    recounted: list[list[str]] = []
    excluding = suite_checks.suite_state.counts_excluding

    def _recount(case_ids: Any, candidate: Any, drifted: Any) -> Any:
        recounted.append(list(candidate))
        return excluding(case_ids, candidate, drifted)

    monkeypatch.setattr(suite_checks.suite_state, "counts_excluding", _recount)
    # (state, passed, failed, unavailable, drifted) of each content at the revision; a
    # content with no set counts the revision's drifted cases too, so a refusal names the
    # re-pin before a run is spent
    no_set = "c" * 64
    expected = {
        SHA: ("missing", 2, 0, 0, 1) if pinned else ("failed", 2, 1, 0, 0),
        OTHER_SHA: ("missing", 1, 0, 1, 1) if pinned else ("missing", 2, 0, 1, 0),
        no_set: ("outdated", 0, 0, 0, 1) if pinned else ("outdated", 0, 0, 0, 0),
    }
    for target, read in ((KEY, suite_checks.for_keys), (ADDRESS, suite_checks.for_documents)):
        checks = asyncio.run(read("o", "ns", [(target, sha) for sha in expected]))
        for sha, answer in expected.items():
            out = _results(None, sha, source_uri=target) if target == ADDRESS else _results(sha=sha)
            got = checks[(target, sha)]
            assert (got.state, got.passed, got.failed, got.unavailable, got.drifted) == answer
            assert (out.state, out.passed, out.failed, out.unavailable, out.drifted) == answer
            rows = 0 if sha == no_set else answer[4]
            assert [c.case_id for c in out.cases if c.drifted] == ["card-number"] * rows
    # Only the sets at the current revision are counted again, and none without a pin:
    # the counts statement then selects no case id.
    assert ["fail", "fail", "fail"] not in recounted
    assert bool(recounted) == bool(pinned)
    counted = [c.sql for c in fake.statements("{keys:Array(String)}")]
    assert counted and all(("AS case_ids" in sql) == bool(pinned) for sql in counted)


def test_a_submit_counts_a_drifted_case_as_the_results_read_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a submit answers `satisfied` for a set whose case drifted while
    `knowledge.suites.results`, the accept and a held write read `missing`: a job that
    gates on the submit's state would pass a suite whose required check refuses."""
    fake = RecordingCH().on("FROM loom.knowledge_suites", [{**HEAD, "pinned": [_PINNED_CASE]}])
    fake.on("FROM loom.knowledge_suite_results", [])
    fake.install(monkeypatch, "server.knowledge.app.suite_results")

    async def _fleet(client: Any, migration: int) -> bool:
        return True

    async def _changed(org: str, namespace: str, keys: list[str]) -> dict[str, Current]:
        return {"policy/cards": Current("8", "2" * 64)}

    monkeypatch.setattr(app.machines, "fleet_at", _fleet)
    monkeypatch.setattr(app.suite_pins, "_READS", {"memory_version": _changed})
    out = _submit()
    assert (out.state, out.passed, out.failed, out.unavailable, out.drifted) == (
        "missing",
        2,
        0,
        0,
        1,
    )
    # the set is stored as sent: drift is read again on every read of it
    assert _stored(fake)[0]["candidate"] == ["pass", "pass", "pass"]
    assert app.submit_audit_subject(_body(), out.model_dump())["drifted"] == 1


def test_a_set_for_other_content_alone_reads_outdated(monkeypatch: pytest.MonkeyPatch) -> None:
    other = {"content_sha256": OTHER_SHA, "suite_revision": 5, "sets": 1, "failed_sets": 0}
    earlier = {"content_sha256": SHA, "suite_revision": 4, "sets": 1, "failed_sets": 0}
    for rows in ([other], [earlier], [other, earlier]):
        fake = RecordingCH().on("FROM loom.knowledge_suites", [HEAD])
        fake.on("FROM loom.knowledge_suite_results", rows)
        fake.install(monkeypatch, "server.knowledge.app.suite_results")
        out = _results()
        assert (out.state, out.passed, out.failed, out.unavailable) == ("outdated", 0, 0, 0)
        assert out.cases == [] and out.runner == "" and out.recorded_at is None


# --- keys and addresses -----------------------------------------------------------------


@pytest.mark.suite_gate
def test_a_memory_key_equal_to_an_address_reads_only_its_own_kind(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of result sets names no kind, or the other one: a memory key
    whose text is a document's address would then read the document's sets."""
    kind = "AND target_kind = {kind:String}"
    assert kind in store._SETS and kind in store._COUNTS
    # every statement of the table is one of the two
    assert all(kind in call.sql for call in _reads(ch, lambda: _results()))

    def kinds(read: Any) -> list[tuple[Any, str]]:
        return [
            (call.params.get("key") or call.params["keys"], call.params["kind"])
            for call in _reads(ch, read)
        ]

    assert kinds(lambda: _results()) == [(KEY, "memory")]
    assert kinds(lambda: _results(None, source_uri=ADDRESS)) == [(ADDRESS, "document")]
    assert kinds(lambda: _results(None, source_uri=HANDBOOK + "leave")) == [
        (HANDBOOK + "leave", "document")
    ]
    # the suite covers `KEY` as a key and `ADDRESS` as an address, never the reverse
    assert _results(ADDRESS).covered is False
    assert _results(None, source_uri=KEY).covered is False

    monkeypatch.setattr(app.authz, "row_in_scope", _admin)
    assert kinds(lambda: asyncio.run(app.sets_for_contents("o", "ns", KEY, {SHA}, ch=ch))) == [
        ([KEY], "memory")
    ]
    pairs = [(KEY, SHA), (ADDRESS, SHA)]
    assert kinds(lambda: asyncio.run(suite_checks.for_keys("o", "ns", pairs, ch=ch))) == [
        ([KEY], "memory")
    ]
    assert kinds(lambda: asyncio.run(suite_checks.for_documents("o", "ns", pairs, ch=ch))) == [
        ([ADDRESS], "document")
    ]


async def _admin(*_a: Any, **_k: Any) -> bool:
    return True


def _reads(ch: RecordingCH, read: Any) -> list[Any]:
    """The statements `read()` sends to the result table."""
    before = len(ch.statements("FROM loom.knowledge_suite_results"))
    read()
    return ch.statements("FROM loom.knowledge_suite_results")[before:]


@needs_clickhouse
def test_a_key_and_an_address_of_one_text_keep_their_own_sets() -> None:
    """One text names a memory key and a document. Fails when the key's read returns the
    document's failing set, or the document's read the key's passing ones; a row that
    names no kind, as a build without the column writes it, is a memory key's."""
    at = "2026-10-22 09:30:00.000"
    sets = [
        _set(["pass", "pass", "pass"], at, runner="unnamed", key=ADDRESS),
        _set(["pass", "pass", "pass"], at, runner="key", key=ADDRESS, kind="memory"),
        _set(["fail", "pass", "pass"], at, runner="address", key=ADDRESS, kind="document"),
        _set(["fail", "fail", "pass"], at, runner="x", key=ADDRESS, kind="document", sha=OTHER_SHA),
    ]
    local = LocalCH(ddl("knowledge_suite_results"), *sets)

    def read(kind: str) -> tuple[dict[str, Any] | None, bool]:
        return asyncio.run(
            store.sets_for("o", "ns", ADDRESS, "billing", SHA, 5, target_kind=kind, ch=local)
        )

    of_key, other = read("memory")
    assert of_key is not None and other is False
    assert (int(of_key["sets"]), int(of_key["failed_sets"]), int(of_key["failed"])) == (2, 0, 0)
    of_document, other = read("document")
    assert of_document is not None and other is True
    assert (of_document["runner"], int(of_document["sets"]), int(of_document["failed"])) == (
        "address",
        1,
        1,
    )

    def counts(kind: str) -> list[tuple[str, int, int]]:
        rows = asyncio.run(store.newest_counts("o", "ns", [ADDRESS], target_kind=kind, ch=local))
        return sorted((r["content_sha256"], int(r["sets"]), int(r["failed"])) for r in rows)

    assert counts("memory") == [(SHA, 2, 0)]
    assert counts("document") == [(SHA, 1, 1), (OTHER_SHA, 1, 2)]


@pytest.mark.suite_gate
async def test_for_documents_reads_the_address_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a document's checks are read from the suites' key selections, when an
    address no suite covers gets checks, or when `required_only` pays the counts read
    for an address whose suite is not required."""
    policies = "https://docs.example.com/policies/"
    counted: list[tuple[list[str], str]] = []

    async def _selections(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [
            {
                "suite": "handbook",
                "revision": 3,
                "required": 0,
                # the address text as a key of this suite, and a key of the other
                "memory_keys": [policies + "leave"],
                "memory_key_prefixes": [],
                "source_uris": [ADDRESS],
                "source_uri_prefixes": [HANDBOOK],
            },
            {
                "suite": "policies",
                "revision": 7,
                "required": 1,
                "memory_keys": [KEY],
                "memory_key_prefixes": [],
                "source_uris": [],
                "source_uri_prefixes": [policies + "le"],
            },
        ]

    def group(address: str, suite: str, sha: str, revision: int, failed: int) -> dict[str, Any]:
        return {
            "memory_key": address,
            "suite": suite,
            "content_sha256": sha,
            "suite_revision": revision,
            "sets": 1,
            "passed": 3 - failed,
            "failed": failed,
            "unavailable": 0,
        }

    async def _counts(
        _org: str, _ns: str, keys: Any, *, target_kind: str, cases: bool, ch: Any = None
    ) -> list[dict[str, Any]]:
        assert cases is False  # no case of either suite pins its evidence
        counted.append((sorted(keys), target_kind))
        stored = [
            group(ADDRESS, "handbook", SHA, 3, 0),
            # recorded under a suite that no longer covers the address: not its checks
            group(ADDRESS, "policies", SHA, 7, 2),
            group(policies + "leave", "policies", OTHER_SHA, 7, 1),
        ]
        return [row for row in stored if row["memory_key"] in keys]

    async def _no_pins(*_a: Any, **_k: Any) -> dict[str, list[str]]:
        return {}

    monkeypatch.setattr(suite_checks.suite_stores.suites_repo, "selections", _selections)
    monkeypatch.setattr(suite_checks.suite_stores.suites_repo, "pinned_cases", _no_pins)
    monkeypatch.setattr(suite_checks.suite_stores.suite_results, "newest_counts", _counts)
    leave = policies + "leave"
    asked = [
        (ADDRESS, SHA),
        (leave, SHA),
        (leave, OTHER_SHA),
        (HANDBOOK + "holidays", SHA),
        ("https://elsewhere.example.com/page", SHA),
        (KEY, SHA),  # a memory key of `policies` is no address
    ]
    read = await suite_checks.for_documents("o", "ns", asked)
    checks = suite_checks.Checks
    assert read == {
        (ADDRESS, SHA): checks("handbook", 3, "satisfied", 3, 0, 0, False),
        (leave, SHA): checks("policies", 7, "outdated", 0, 0, 0, True),
        (leave, OTHER_SHA): checks("policies", 7, "failed", 2, 1, 0, True),
        (HANDBOOK + "holidays", SHA): checks("handbook", 3, "missing", 0, 0, 0, False),
    }
    assert counted == [(sorted([ADDRESS, leave, HANDBOOK + "holidays"]), "document")]

    # Only what a required suite covers, and no counts read for the rest.
    counted.clear()
    advisory = [(ADDRESS, SHA), (HANDBOOK + "holidays", SHA), (KEY, SHA)]
    assert await suite_checks.for_documents("o", "ns", advisory, required_only=True) == {}
    assert counted == []
    required = await suite_checks.for_documents("o", "ns", asked, required_only=True)
    assert set(required) == {(leave, SHA), (leave, OTHER_SHA)}
    assert counted == [([leave], "document")]
    assert await suite_checks.for_documents("o", "ns", []) == {}

    # The same text as a memory key is read from the key selections and the key's sets.
    counted.clear()
    of_keys = await suite_checks.for_keys("o", "ns", [(leave, SHA), (ADDRESS, SHA)])
    assert set(of_keys) == {(leave, SHA)} and of_keys[(leave, SHA)].suite == "handbook"
    assert counted == [([leave], "memory")]


# --- the statement, on clickhouse-local ---------------------------------------------


def _set(
    candidate: list[str],
    at: str,
    *,
    runner: str,
    sha: str = SHA,
    revision: int = 5,
    key: str = KEY,
    namespace: str = "ns",
    kind: str | None = None,
) -> str:
    ids = ["card-number", "old-window", "refund-window"]
    # The columns a result set names. Without `kind` the row names no `target_kind`,
    # which takes its default: the row a build without the column writes.
    column, value = (", target_kind", f", '{kind}'") if kind else ("", "")
    return (
        "INSERT INTO loom.knowledge_suite_results (org, namespace, suite, memory_key, "
        "content_sha256, suite_revision, case_ids, candidate, baseline, config, runner, "
        f"recorded_at{column}) VALUES "
        f"('o', '{namespace}', 'billing', '{key}', '{sha}', {revision}, {ids}, {candidate}, "
        f"['pass', '', 'fail'], {{'model': 'm-1'}}, '{runner}', '{at}'{value})"
    )


def _read(*sets: str, sha: str = SHA, revision: int = 5) -> tuple[dict[str, Any] | None, bool]:
    local = LocalCH(ddl("knowledge_suite_results"), *sets)
    return asyncio.run(
        store.sets_for("o", "ns", KEY, "billing", sha, revision, target_kind="memory", ch=local)
    )


@needs_clickhouse
def test_a_tie_on_the_time_takes_the_worse_set() -> None:
    """A passing set does not hide a failing one recorded at the same instant, and a
    set with a case that could not run is taken before a clean one."""
    at = "2026-10-22 09:30:00.000"
    clean = _set(["pass", "pass", "pass"], at, runner="clean")
    outage = _set(["pass", "unavailable", "pass"], at, runner="outage")
    failing = _set(["pass", "pass", "fail"], at, runner="failing")
    for order in ([clean, outage, failing], [failing, outage, clean], [outage, failing, clean]):
        deciding, other = _read(*order)
        assert deciding is not None and other is False
        assert deciding["runner"] == "failing" and int(deciding["failed"]) == 1
        assert (int(deciding["sets"]), int(deciding["failed_sets"])) == (3, 1)
    for order in ([clean, outage], [outage, clean]):
        deciding, _ = _read(*order)
        assert deciding is not None and deciding["runner"] == "outage"
        assert (int(deciding["passed"]), int(deciding["unavailable"])) == (2, 1)


@needs_clickhouse
def test_the_newest_set_decides_and_earlier_failures_are_counted() -> None:
    """A retry until green reads `satisfied` and leaves its failed attempts counted."""
    sets = [
        _set(["fail", "pass", "pass"], "2026-10-22 09:00:00.000", runner="first"),
        _set(["pass", "fail", "pass"], "2026-10-22 09:10:00.000", runner="second"),
        _set(["pass", "pass", "pass"], "2026-10-22 09:20:00.000", runner="third"),
        # other content, an earlier revision, another key and another namespace
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", sha=OTHER_SHA),
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", revision=4),
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", key="billing/vat"),
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", namespace="other"),
    ]
    deciding, other = _read(*sets)
    assert deciding is not None and other is True
    assert deciding["runner"] == "third" and deciding["recorded_at"].startswith("2026-10-22 09:20")
    assert deciding["case_ids"] == ["card-number", "old-window", "refund-window"]
    assert deciding["candidate"] == ["pass", "pass", "pass"]
    assert deciding["baseline"] == ["pass", "", "fail"] and deciding["config"] == {"model": "m-1"}
    assert [int(deciding[k]) for k in ("passed", "failed", "unavailable")] == [3, 0, 0]
    assert (int(deciding["sets"]), int(deciding["failed_sets"])) == (3, 2)
    # content with no set of its own, beside sets for other content: none decides
    assert _read(*sets, sha="c" * 64) == (None, True)
    assert _read(*sets[:3], revision=6) == (None, True)
    assert _read() == (None, False)


# --- the surface ------------------------------------------------------------------------


def test_the_result_ops_are_admin_only_and_kept_off_mcp() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.transport import mcp_op

    for name in OPS:
        op = OPERATIONS_BY_NAME[name]
        assert name in _MCP_HIDDEN_OPS and op.maturity == "experimental"
        assert op.required_role is Role.ADMIN and op.idempotent
        refusal = mcp_op.hidden_refusal(name, None)
        assert refusal is not None and refusal["code"] == "OP_NOT_ON_MCP"
        # a token narrowed below the namespace is refused at the gate
        assert not honours_read_scope(name)
    refusal = mcp_op.hidden_refusal("knowledge.suites.submit_results", None)
    assert refusal is not None and refusal["instead"] == "a runner records results; nothing to call"


def test_a_submit_and_a_read_take_their_rate_classes() -> None:
    from server.core.ratelimit import op_class_for

    assert op_class_for("knowledge.suites.submit_results") == "knowledge.add"
    assert op_class_for("knowledge.suites.results") == "knowledge.read"
