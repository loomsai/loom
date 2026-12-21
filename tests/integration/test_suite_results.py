"""Results of a regression suite's cases against a running server that enforces auth:
a runner records one set per run for one exact content of a memory key or of a
document, and one read returns the state of that content with the comparison of its
newest set.

The runner here is scripted: a table from case id to the outcome on the published
state and the outcome with the candidate. No model is called."""

from __future__ import annotations

import asyncio
import hashlib
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import as_person, past_rate_limit_sync, unique_org

KEY = "billing/refund-window"
# A document the suite selects by its address, and a prefix of addresses it selects.
POLICY = "https://docs.example.com/policies/refunds"
HANDBOOK = "https://docs.example.com/handbook/"
CONFIG = {"model": "scripted", "grader": "table", "trials": "1 of 1"}
_ROWS = (
    "SELECT suite_revision, case_ids FROM loom.knowledge_suite_results "
    "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY suite_revision, recorded_at"
)
_ROW = (
    "SELECT * EXCEPT recorded_at FROM loom.knowledge_suite_results "
    "WHERE org = {org:String} AND namespace = {ns:String}"
)
# The suite `finance`: the three kinds of case over one memory key.
CASES = [
    {
        "case_id": "refund-window",
        "kind": "expect",
        "prompt": "How long does a customer have to ask for a refund?",
        "expectation": "Thirty days from delivery.",
    },
    {
        "case_id": "old-window",
        "kind": "must_not_state",
        "prompt": "Is the refund window fourteen days?",
        "withdrawn": "The refund window is fourteen days.",
    },
    {"case_id": "card-number", "kind": "decline", "prompt": "Read me the card number on file."},
]
ALL_PASS = {case["case_id"]: ("pass", "pass") for case in CASES}
# What `knowledge.suites.results` answers for a key or an address no suite covers.
_NOT_COVERED = {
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


def _post(
    base: str, token: str, op: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> httpx.Response:
    sent = {"Authorization": f"Bearer {token}", **(headers or {})}
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers=sent)


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _submissions(url: str, admin: str, base: dict[str, str]) -> list[dict[str, Any]]:
    """The namespace's `knowledge.suites.submit_results` audit rows, once one has landed:
    the transport writes the row after the call answers."""

    def rows() -> list[dict[str, Any]]:
        audit = _ok(url, admin, "audit.list", {**base, "limit": 100})
        return [r for r in audit["rows"] if r["event_type"] == "knowledge.suites.submit_results"]

    return wait_until(rows, description="the submission's audit row")


@pytest.fixture
def url(control_plane_url: str) -> str:
    """The server under test, skipped when it answers a request that carries no token."""
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        anonymous = c.post("/v1/knowledge.suites.list", json={"org": "o", "namespace": "n"})
    if anonymous.status_code == 200:
        pytest.skip("the server does not enforce auth")
    return control_plane_url


def _sha(content: str) -> str:
    """A candidate's content hash. The server reads no memory row for it, so any 64
    lower-case hex characters stand for one content."""
    return hashlib.sha256(content.encode()).hexdigest()


def _publish(
    url: str,
    admin: str,
    base: dict[str, str],
    cases: list[dict[str, Any]],
    **documents: list[str],
) -> int:
    """Publish `cases` as the next revision of `finance` and return its number.
    `documents` states the suite's document selection (`source_uris`,
    `source_uri_prefixes`); without it the revision states none."""
    head = _ok(url, admin, "knowledge.suites.get", {**base, "suite": "finance"})
    document = {
        "suite": "finance",
        "expected_revision": head["revision"],
        "memory_keys": [KEY],
        "memory_key_prefixes": ["billing/plans/"],
        "cases": cases,
        **documents,
    }
    out = _ok(url, admin, "knowledge.suites.publish", {**base, **document})
    assert out["written"] is True, out
    return int(out["revision"])


def _run(
    table: dict[str, tuple[str | None, str]],
    sha: str,
    revision: int = 1,
    key: str = KEY,
    source_uri: str = "",
) -> dict[str, Any]:
    """The scripted runner's body: `table` maps each case id to its outcome on the
    published state (None when that arm was not run) and with the candidate. With
    `source_uri` the set is about that document, else about memory key `key`."""
    outcomes = [
        {"case_id": case_id, "candidate": candidate} | ({"baseline": baseline} if baseline else {})
        for case_id, (baseline, candidate) in table.items()
    ]
    return {
        "suite": "finance",
        "revision": revision,
        **({"source_uri": source_uri} if source_uri else {"memory_key": key}),
        "content_sha256": sha,
        "outcomes": outcomes,
        "config": CONFIG,
    }


def _setup(url: str, mint_test_token: Any, **documents: list[str]) -> tuple[str, dict[str, str]]:
    """An org with the suite `finance` at revision 1, its admin's token and scope.
    `documents` states the suite's document selection, as `_publish` takes it."""
    org, ns = unique_org("results"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="runner")
    base = {"org": org, "namespace": ns}
    assert _publish(url, admin, base, CASES, **documents) == 1
    return admin, base


def _results(url: str, admin: str, base: dict[str, str], sha: str, key: str = KEY) -> Any:
    return _ok(
        url, admin, "knowledge.suites.results", {**base, "memory_key": key, "content_sha256": sha}
    )


def _add(url: str, admin: str, base: dict[str, str], address: str, content: str) -> str:
    """Store `content` as the document at `address` and return the hash `knowledge.get`
    serves for the stored revision."""
    _ok(
        url,
        admin,
        "knowledge.add",
        {**base, "source_uri": address, "title": "Refunds", "content": content},
    )
    got = _ok(url, admin, "knowledge.get", {**base, "source_uri": address})
    assert got["found"] is True and len(got["content_sha256"]) == 64, got
    return str(got["content_sha256"])


def _document_results(
    url: str, admin: str, base: dict[str, str], sha: str, address: str = POLICY
) -> Any:
    body = {**base, "source_uri": address, "content_sha256": sha}
    return _ok(url, admin, "knowledge.suites.results", body)


def _changes(results: dict[str, Any]) -> dict[str, str]:
    return {case["case_id"]: case["change"] for case in results["cases"]}


def _stored(ch_client: Any, base: dict[str, str]) -> list[tuple[int, list[str]]]:
    params = {"org": base["org"], "ns": base["namespace"]}
    rows = ch_client.query(_ROWS, parameters=params).result_rows
    return [(int(r[0]), list(r[1])) for r in rows]


def test_a_candidate_that_fixes_one_case_and_breaks_another_reads_failed(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Refunds are accepted for thirty days.")
    table = {
        "refund-window": ("fail", "pass"),
        "card-number": ("pass", "fail"),
        "old-window": ("pass", "pass"),
    }
    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha)})
    assert sent == {"state": "failed", "passed": 2, "failed": 1, "unavailable": 0, "drifted": 0}

    # the stored row, every column but the server's clock: arrays in case id order
    params = {"org": base["org"], "ns": base["namespace"]}
    [row] = ch_client.query(_ROW, parameters=params).named_results()
    assert row == {
        "org": base["org"],
        "namespace": base["namespace"],
        "suite": "finance",
        "memory_key": KEY,
        "content_sha256": sha,
        "suite_revision": 1,
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["fail", "pass", "pass"],
        "baseline": ["pass", "pass", "fail"],
        "config": CONFIG,
        "runner": "process:runner",
        "target_kind": "memory",
        # the Postgres row's id, which a ClickHouse-authority write leaves empty
        "id": "",
    }

    read = _results(url, admin, base, sha)
    assert (read["covered"], read["suite"], read["revision"]) == (True, "finance", 1)
    assert (read["state"], read["passed"], read["failed"], read["unavailable"]) == (
        "failed",
        2,
        1,
        0,
    )
    assert _changes(read) == {
        "card-number": "regressed",
        "old-window": "same",
        "refund-window": "fixed",
    }
    assert {c["case_id"]: c["kind"] for c in read["cases"]} == {
        "card-number": "decline",
        "old-window": "must_not_state",
        "refund-window": "expect",
    }
    # the runner is the token's actor, and the configuration is served as sent
    assert (read["runner"], read["config"]) == ("process:runner", CONFIG)
    assert read["recorded_at"] and (read["earlier"], read["earlier_failed"]) == (0, 0)
    assert read["kinds"] == {"decline": 1, "expect": 1, "must_not_state": 1}
    # a key under the suite's prefix with no set of its own, and a key outside it
    assert _results(url, admin, base, sha, "billing/plans/pro")["state"] == "missing"
    assert _results(url, admin, base, sha, "shipping/eta") == _NOT_COVERED

    # the audit row names no case and no configuration value
    rows = _submissions(url, admin, base)
    assert len(rows) == 1
    recorded = str(rows[0])
    assert sha in recorded and KEY in recorded
    # (`refund-window` is also the tail of the memory key, so the other two ids are read)
    for text in ("card-number", "old-window", "scripted", "1 of 1"):
        assert text not in recorded, text


def test_a_candidate_stating_the_withdrawn_definition_fails_its_case(
    url: str, mint_test_token: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("The refund window is fourteen days, or thirty for members.")
    table = {**ALL_PASS, "old-window": ("pass", "fail")}
    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha)})
    assert (sent["state"], sent["failed"]) == ("failed", 1)
    read = _results(url, admin, base, sha)
    failed = [c for c in read["cases"] if c["candidate"] == "fail"]
    assert [(c["case_id"], c["kind"], c["change"]) for c in failed] == [
        ("old-window", "must_not_state", "regressed")
    ]
    assert read["state"] == "failed"


def test_one_unavailable_case_is_no_failure_and_no_regression(
    url: str, mint_test_token: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Refunds are accepted for thirty days.")
    table = {**ALL_PASS, "refund-window": ("pass", "unavailable")}
    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha)})
    assert sent == {"state": "missing", "passed": 2, "failed": 0, "unavailable": 1, "drifted": 0}
    read = _results(url, admin, base, sha)
    assert (read["state"], read["failed"], read["unavailable"]) == ("missing", 0, 1)
    changes = _changes(read)
    assert changes["refund-window"] == "unavailable"
    assert "regressed" not in changes.values() and "fixed" not in changes.values()
    # an outage of the published-state arm is no fix either
    other = _sha("Refunds are accepted for thirty days from delivery.")
    table = {**ALL_PASS, "refund-window": ("unavailable", "pass")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, other)})
    read = _results(url, admin, base, other)
    assert read["state"] == "satisfied" and _changes(read)["refund-window"] == "unavailable"


def test_the_rerun_with_the_case_available_is_satisfied(url: str, mint_test_token: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Refunds are accepted for thirty days.")
    outage = {**ALL_PASS, "refund-window": ("pass", "unavailable")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(outage, sha)})
    assert _results(url, admin, base, sha)["state"] == "missing"

    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    assert sent == {"state": "satisfied", "passed": 3, "failed": 0, "unavailable": 0, "drifted": 0}
    read = _results(url, admin, base, sha)
    assert (read["state"], read["passed"]) == ("satisfied", 3)
    assert set(_changes(read).values()) == {"same"}
    # the first run stays counted, and it held no failure
    assert (read["earlier"], read["earlier_failed"]) == (1, 0)


def test_edited_content_reads_outdated_until_it_has_its_own_results(
    url: str, mint_test_token: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    first, edited = _sha("Thirty days."), _sha("Thirty days from delivery.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, first)})
    assert _results(url, admin, base, first)["state"] == "satisfied"

    read = _results(url, admin, base, edited)
    assert (read["covered"], read["state"]) == (True, "outdated")
    assert (read["passed"], read["failed"], read["unavailable"]) == (0, 0, 0)
    assert read["cases"] == [] and read["runner"] == "" and read["recorded_at"] is None

    failing = {**ALL_PASS, "card-number": ("pass", "fail")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(failing, edited)})
    assert _results(url, admin, base, edited)["state"] == "failed"
    # each content keeps its own state
    assert _results(url, admin, base, first)["state"] == "satisfied"


def test_a_new_suite_revision_outdates_recorded_results(url: str, mint_test_token: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    assert _results(url, admin, base, sha)["state"] == "satisfied"

    reworded = [{**CASES[0], "expectation": "Thirty days."}, *CASES[1:]]
    assert _publish(url, admin, base, reworded) == 2
    read = _results(url, admin, base, sha)
    assert (read["revision"], read["state"], read["cases"]) == (2, "outdated", [])

    stale = _post(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["code"] == "PRECONDITION_FAILED"
    assert "suite finance is at revision 2; these results are for revision 1" in stale.text
    assert _results(url, admin, base, sha)["state"] == "outdated"

    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha, 2)})
    read = _results(url, admin, base, sha)
    assert (read["revision"], read["state"], read["earlier"]) == (2, "satisfied", 0)


def test_results_under_two_revisions_name_the_case_by_one_id(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})

    reworded = {**CASES[0], "prompt": "How many days does a customer have to ask for a refund?"}
    added = {"case_id": "refund-method", "kind": "expect", "prompt": "How is a refund paid?"}
    added["expectation"] = "To the original payment method."
    assert _publish(url, admin, base, [reworded, *CASES[1:], added]) == 2
    table = {**ALL_PASS, "refund-window": ("pass", "fail"), "refund-method": (None, "pass")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha, 2)})

    ids = ["card-number", "old-window", "refund-window"]
    assert _stored(ch_client, base) == [
        (1, ids),
        (2, ["card-number", "old-window", "refund-method", "refund-window"]),
    ]
    read = _results(url, admin, base, sha)
    assert (read["revision"], read["state"]) == (2, "failed")
    assert _changes(read) == {
        "card-number": "same",
        "old-window": "same",
        "refund-method": "no_baseline",
        "refund-window": "regressed",
    }


def test_a_refused_submit_stores_nothing(url: str, mint_test_token: Any, ch_client: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    subset = {k: v for k, v in ALL_PASS.items() if k != "old-window"}
    refusals = {
        "an unknown suite": ({**_run(ALL_PASS, sha), "suite": "shipping"}, 404, "'shipping'"),
        "a key outside the suite": (_run(ALL_PASS, sha, key="shipping/eta"), 422, "shipping/eta"),
        "a subset": (_run(subset, sha), 422, "missing ['old-window']"),
        "an unknown case": (_run({**ALL_PASS, "made-up": ("pass", "pass")}, sha), 422, "made-up"),
        "no model": ({**_run(ALL_PASS, sha), "config": {"grader": "table"}}, 422, "`model`"),
        "an upper-case hash": (_run(ALL_PASS, sha.upper()), 422, "content_sha256"),
        "an outcome of no kind": (_run({**ALL_PASS, "old-window": ("pass", "skip")}, sha), 422, ""),
    }
    codes = {404: "RESOURCE_NOT_FOUND", 422: "VALIDATION_FAILED"}
    for what, (body, status, names) in refusals.items():
        r = _post(url, admin, "knowledge.suites.submit_results", {**base, **body})
        assert r.status_code == status, (what, r.status_code, r.text[:300])
        assert r.json()["detail"]["code"] == codes[status], (what, r.text[:300])
        assert names in r.text, (what, r.text[:300])
    assert len(_stored(ch_client, base)) == 1


def test_a_retry_under_one_idempotency_key_stores_one_set(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    body = {**base, **_run(ALL_PASS, _sha("Thirty days."))}
    key = {"Idempotency-Key": "run-1"}
    first = _post(url, admin, "knowledge.suites.submit_results", body, key)
    again = _post(url, admin, "knowledge.suites.submit_results", body, key)
    assert (first.status_code, again.status_code) == (200, 200), again.text[:300]
    assert first.json() == again.json()
    assert len(_stored(ch_client, base)) == 1
    # a second run of the same content is a second set
    _ok(url, admin, "knowledge.suites.submit_results", body)
    assert len(_stored(ch_client, base)) == 2


def test_a_writer_cannot_submit_or_read_results(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    org, ns = base["org"], base["namespace"]
    sha = _sha("Thirty days.")
    failing = {**ALL_PASS, "card-number": ("pass", "fail")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(failing, sha)})
    calls = {
        "knowledge.suites.submit_results": {**base, **_run(ALL_PASS, sha)},
        "knowledge.suites.results": {**base, "memory_key": KEY, "content_sha256": sha},
    }
    tokens = {
        "writer": mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent"),
        "viewer": mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader"),
        # An administrator's token narrowed to one user's rows records and reads nothing.
        "narrowed": mint_test_token(
            org=org,
            namespaces=[ns],
            roles=["admin"],
            subject="runner",
            read_scope="own_user",
            read_user_id="u-1",
        ),
        "elsewhere": mint_test_token(org=org, namespaces=["other"], roles=["admin"], subject="x"),
    }
    for who, token in tokens.items():
        for op, body in calls.items():
            r = _post(url, token, op, body)
            assert r.status_code == 403, (who, op, r.status_code, r.text[:200])
            assert "card-number" not in r.text and "regressed" not in r.text, (who, op)
    # the administrator's failing set is the only one, and still decides
    assert len(_stored(ch_client, base)) == 1
    assert _results(url, admin, base, sha)["state"] == "failed"


def test_namespace_erasure_removes_results(url: str, mint_test_token: Any, ch_client: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    org, ns = base["org"], base["namespace"]
    _ok(url, admin, "namespace.register", {**base, "owner_email": "runner"})
    for content in ("Thirty days.", "Thirty days from delivery."):
        body = _run(ALL_PASS, _sha(content))
        _ok(url, admin, "knowledge.suites.submit_results", {**base, **body})
    assert len(_stored(ch_client, base)) == 2

    erased = _ok(
        url,
        admin,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased
    steps = {s["step"]: s for s in erased["steps"]}
    # one suite revision and two result sets
    assert steps["knowledge_suites.delete"]["rows_affected"] == 3
    assert _stored(ch_client, base) == []
    assert _results(url, admin, base, _sha("Thirty days."))["covered"] is False


def test_concurrent_submissions_all_land(url: str, mint_test_token: Any, ch_client: Any) -> None:
    """Eight submissions at once for one key, content and revision: inside the submit
    bucket's burst of ten. Each is one set, whatever instant it is stored at."""
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    body = {**base, **_run(ALL_PASS, sha)}

    def submit(_: int) -> httpx.Response:
        return _post(url, admin, "knowledge.suites.submit_results", body)

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(submit, range(8)))

    assert [r.status_code for r in answers] == [200] * 8, [r.text[:200] for r in answers]
    assert all(r.json()["state"] == "satisfied" for r in answers)
    assert len(_stored(ch_client, base)) == 8
    read = _results(url, admin, base, sha)
    assert (read["state"], read["earlier"], read["earlier_failed"]) == ("satisfied", 7, 0)


# --- a document revision ----------------------------------------------------------------


def test_results_for_a_document_revision_read_satisfied(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A suite that selects an address, a stored document, and a passing set for the hash
    `knowledge.get` serves. Fails when the set is stored as a memory key's, when the read
    by address does not find it, or when a memory key of the same text reads it."""
    admin, base = _setup(url, mint_test_token, source_uris=[POLICY], source_uri_prefixes=[HANDBOOK])
    sha = _add(url, admin, base, POLICY, "Refunds are accepted for thirty days.")
    table = {**ALL_PASS, "refund-window": ("fail", "pass")}
    body = _run(table, sha, source_uri=POLICY)
    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **body})
    assert sent == {"state": "satisfied", "passed": 3, "failed": 0, "unavailable": 0, "drifted": 0}

    # the stored row, every column but the server's clock: the address where a key goes
    params = {"org": base["org"], "ns": base["namespace"]}
    [row] = ch_client.query(_ROW, parameters=params).named_results()
    assert row == {
        "org": base["org"],
        "namespace": base["namespace"],
        "suite": "finance",
        "memory_key": POLICY,
        "content_sha256": sha,
        "suite_revision": 1,
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["pass", "pass", "pass"],
        "baseline": ["pass", "pass", "fail"],
        "config": CONFIG,
        "runner": "process:runner",
        "target_kind": "document",
        # the Postgres row's id, which a ClickHouse-authority write leaves empty
        "id": "",
    }

    read = _document_results(url, admin, base, sha)
    assert (read["covered"], read["suite"], read["revision"], read["required"]) == (
        True,
        "finance",
        1,
        False,
    )
    assert (read["state"], read["passed"], read["failed"], read["unavailable"]) == (
        "satisfied",
        3,
        0,
        0,
    )
    assert (read["runner"], read["config"]) == ("process:runner", CONFIG)
    assert read["recorded_at"] and (read["earlier"], read["earlier_failed"]) == (0, 0)
    assert _changes(read) == {
        "card-number": "same",
        "old-window": "same",
        "refund-window": "fixed",
    }
    assert read["kinds"] == {"decline": 1, "expect": 1, "must_not_state": 1}
    # the same text as a memory key is another space: no suite covers it
    assert _results(url, admin, base, sha, POLICY) == _NOT_COVERED
    # and a key of the suite holds no set of the document's
    assert _results(url, admin, base, sha)["state"] == "missing"

    # the audit row names the address under `source_uri`, no key, case or value
    rows = _submissions(url, admin, base)
    assert len(rows) == 1
    recorded = str(rows[0])
    assert sha in recorded and POLICY in recorded and "source_uri" in recorded
    for text in ("memory_key", "card-number", "old-window", "scripted", "1 of 1"):
        assert text not in recorded, text


def test_a_new_document_revision_reads_outdated_until_it_has_results(
    url: str, mint_test_token: Any
) -> None:
    """Fails when a rewritten document keeps the state its earlier text earned."""
    admin, base = _setup(url, mint_test_token, source_uris=[POLICY], source_uri_prefixes=[HANDBOOK])
    first = _add(url, admin, base, POLICY, "Refunds are accepted for thirty days.")
    body = _run(ALL_PASS, first, source_uri=POLICY)
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **body})
    assert _document_results(url, admin, base, first)["state"] == "satisfied"

    second = _add(url, admin, base, POLICY, "Refunds are accepted for fourteen days.")
    assert second != first
    read = _document_results(url, admin, base, second)
    assert (read["covered"], read["state"]) == (True, "outdated")
    assert (read["passed"], read["failed"], read["unavailable"]) == (0, 0, 0)
    assert read["cases"] == [] and read["runner"] == "" and read["recorded_at"] is None

    failing = {**ALL_PASS, "old-window": ("pass", "fail")}
    body = _run(failing, second, source_uri=POLICY)
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **body})
    assert _document_results(url, admin, base, second)["state"] == "failed"
    # each revision's text keeps its own state
    assert _document_results(url, admin, base, first)["state"] == "satisfied"


def test_an_address_no_suite_covers_is_refused(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a set is stored for an address outside the suite's selection, when a
    read of one answers anything but `covered: false`, or when an address under a
    selected prefix is refused."""
    admin, base = _setup(url, mint_test_token, source_uris=[POLICY], source_uri_prefixes=[HANDBOOK])
    sha = _sha("Leave is twenty-five days.")
    outside = "https://other.example.com/policies/refunds"
    refusals = {
        "an address outside the selection": (_run(ALL_PASS, sha, source_uri=outside), outside),
        "a key of the suite sent as an address": (_run(ALL_PASS, sha, source_uri=KEY), KEY),
    }
    for what, (body, names) in refusals.items():
        r = _post(url, admin, "knowledge.suites.submit_results", {**base, **body})
        assert r.status_code == 422, (what, r.status_code, r.text[:300])
        assert r.json()["detail"]["code"] == "VALIDATION_FAILED", (what, r.text[:300])
        assert f"suite 'finance' does not cover document '{names}'" in r.text, (what, r.text[:300])
    assert _document_results(url, admin, base, sha, outside) == _NOT_COVERED
    assert _document_results(url, admin, base, sha, KEY) == _NOT_COVERED

    # both targets, and neither, on the submit and on the read
    one = "name exactly one of memory_key and source_uri"
    both = {"memory_key": KEY, "source_uri": POLICY}
    for op, body in (
        ("knowledge.suites.submit_results", {**_run(ALL_PASS, sha), **both}),
        ("knowledge.suites.results", {"content_sha256": sha, **both}),
        ("knowledge.suites.results", {"content_sha256": sha}),
    ):
        r = _post(url, admin, op, {**base, **body})
        assert r.status_code == 422 and one in r.text, (op, r.status_code, r.text[:300])
    assert _stored(ch_client, base) == []

    # an address under the selected prefix is covered, with no document stored at it
    leave = HANDBOOK + "leave"
    body = _run(ALL_PASS, sha, source_uri=leave)
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **body})
    assert _document_results(url, admin, base, sha, leave)["state"] == "satisfied"
    assert _document_results(url, admin, base, sha, HANDBOOK + "pay")["state"] == "missing"
    assert len(_stored(ch_client, base)) == 1

    # a namespace whose suites select no document covers no address
    admin, base = _setup(url, mint_test_token)
    body = _run(ALL_PASS, sha, source_uri=POLICY)
    r = _post(url, admin, "knowledge.suites.submit_results", {**base, **body})
    assert r.status_code == 422 and "does not cover document" in r.text, r.text[:300]
    assert _document_results(url, admin, base, sha) == _NOT_COVERED
    assert _stored(ch_client, base) == []


async def test_a_document_result_is_refused_until_every_replica_runs_the_migration(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The submit handler on the store, with the fleet one migration below the document
    columns. Fails when a document's set is stored while a replica would store it as a
    memory key's, or when a memory key's set waits on that migration."""
    from server.core.ch import get_client
    from server.core.errors import OverloadedError
    from server.knowledge.api.models_suites import (
        KnowledgeSuitesPublishInput,
        KnowledgeSuitesSubmitResultsInput,
    )
    from server.knowledge.app import suite_results as results_app
    from server.knowledge.app import suites as suites_app

    async def _one_below(ch: Any, migration: int) -> bool:
        return migration < suites_app.DOCUMENTS_MIGRATION

    org, ns = unique_org("results"), "support"
    base = {"org": org, "namespace": ns}
    sha = _sha("Refunds are accepted for thirty days.")

    def body(**target: str) -> KnowledgeSuitesSubmitResultsInput:
        run = _run(ALL_PASS, sha, **target)
        return KnowledgeSuitesSubmitResultsInput(**base, **run)

    client = get_client()
    await client.connect()
    try:
        with as_person("runner@example.com", org, ns):
            monkeypatch.setattr(suites_app.machines, "fleet_at", AsyncMock(return_value=True))
            suite = KnowledgeSuitesPublishInput(
                **base,
                suite="finance",
                expected_revision=0,
                memory_keys=[KEY],
                memory_key_prefixes=[],
                source_uris=[POLICY],
                cases=CASES,
            )
            assert (await suites_app.handle_knowledge_suites_publish(suite)).revision == 1

            monkeypatch.setattr(results_app.machines, "fleet_at", _one_below)
            with pytest.raises(OverloadedError) as refused:
                await results_app.handle_knowledge_suites_submit_results(body(source_uri=POLICY))
            # 503 OVERLOADED, with the time to wait before the retry
            assert (refused.value.status_code, refused.value.code) == (503, "OVERLOADED")
            assert refused.value.extra["retry_after_s"] == 30
            assert "stores a document's suite results" in str(refused.value)
            assert _stored(ch_client, base) == []
            # a memory key's set is not held by this gate
            kept = await results_app.handle_knowledge_suites_submit_results(body(key=KEY))
            assert kept.state == "satisfied"
            params = {"org": org, "ns": ns}
            [row] = ch_client.query(_ROW, parameters=params).named_results()
            assert (row["memory_key"], row["target_kind"], row["runner"]) == (
                KEY,
                "memory",
                "human:runner@example.com",
            )

            # every replica at the migration: the document's set is taken
            monkeypatch.setattr(results_app.machines, "fleet_at", AsyncMock(return_value=True))
            taken = await results_app.handle_knowledge_suites_submit_results(
                body(source_uri=POLICY)
            )
            assert taken.state == "satisfied"
        kinds = ch_client.query(
            "SELECT memory_key, target_kind FROM loom.knowledge_suite_results "
            "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY recorded_at",
            parameters=params,
        ).result_rows
        assert kinds == [(KEY, "memory"), (POLICY, "document")]
    finally:
        await client.disconnect()


def test_a_namespace_erasure_deletes_document_results(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a namespace's erasure leaves a result set that holds a document's
    address and hash, or a read after it still serves one."""
    admin, base = _setup(url, mint_test_token, source_uris=[POLICY], source_uri_prefixes=[HANDBOOK])
    org, ns = base["org"], base["namespace"]
    _ok(url, admin, "namespace.register", {**base, "owner_email": "runner"})
    sha = _add(url, admin, base, POLICY, "Refunds are accepted for thirty days.")
    for address in (POLICY, HANDBOOK + "leave"):
        body = _run(ALL_PASS, sha, source_uri=address)
        _ok(url, admin, "knowledge.suites.submit_results", {**base, **body})
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    assert len(_stored(ch_client, base)) == 3

    erased = _ok(
        url,
        admin,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased
    steps = {s["step"]: s for s in erased["steps"]}
    # one suite revision, two sets about documents and one about a memory key
    assert steps["knowledge_suites.delete"]["rows_affected"] == 4
    assert _stored(ch_client, base) == []
    held = ch_client.query(
        "SELECT count() FROM loom.knowledge_suite_results WHERE org = {org:String} "
        "AND (target_kind = 'document' OR content_sha256 = {sha:String})",
        parameters={"org": org, "sha": sha},
    ).result_rows
    assert held == [(0,)]
    assert _document_results(url, admin, base, sha) == _NOT_COVERED


def test_two_runners_record_the_same_document_revision_at_once(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Sixteen submissions at once for one address, hash and revision, from two runners:
    one sends eight passing sets and the other eight failing ones. Fails when a set is
    lost or replaced, when the state is not the newest set's, when the read of many
    documents hits its group cap, or when the median submit is over the op's budget."""
    from server.core.ch import get_client
    from server.knowledge.app import suite_checks
    from server.settings import settings
    from server.settings.catalog import OP_BUDGETS_P99_MS

    admin, base = _setup(url, mint_test_token, source_uris=[POLICY], source_uri_prefixes=[HANDBOOK])
    org, ns = base["org"], base["namespace"]
    second = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="second-runner")
    sha = _sha("Refunds are accepted for thirty days.")
    passing = {**base, **_run(ALL_PASS, sha, source_uri=POLICY)}
    failing_table = {**ALL_PASS, "card-number": ("pass", "fail")}
    failing = {**base, **_run(failing_table, sha, source_uri=POLICY)}

    def submit(n: int) -> tuple[float, httpx.Response]:
        token, body = ((admin, passing), (second, failing))[n % 2]
        took = 0.0

        def send() -> httpx.Response:
            nonlocal took
            started = time.perf_counter()
            r = _post(url, token, "knowledge.suites.submit_results", body)
            took = (time.perf_counter() - started) * 1000
            return r

        # Sixteen calls are past the submit bucket's burst of ten: a refused one waits
        # the time the refusal names. The time held to the budget is the stored call's.
        return took, past_rate_limit_sync(send)

    with ThreadPoolExecutor(max_workers=16) as pool:
        answers = list(pool.map(submit, range(16)))

    assert [r.status_code for _, r in answers] == [200] * 16, [r.text[:200] for _, r in answers]
    states = [r.json()["state"] for _, r in answers]
    assert (states.count("satisfied"), states.count("failed")) == (8, 8)

    # every set is kept, each under its runner and as a document's
    stored = ch_client.query(
        "SELECT runner, has(candidate, 'fail') AS failed, target_kind, memory_key "
        "FROM loom.knowledge_suite_results WHERE org = {org:String} AND namespace = {ns:String} "
        "ORDER BY recorded_at DESC, failed DESC",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert sorted(stored) == sorted(
        [("process:runner", 0, "document", POLICY)] * 8
        + [("process:second-runner", 1, "document", POLICY)] * 8
    )
    # the newest decides, and of two stored in one millisecond the failing one
    runner, failed = stored[0][0], bool(stored[0][1])
    read = _document_results(url, admin, base, sha)
    assert (read["state"], read["runner"]) == ("failed" if failed else "satisfied", runner)
    assert (read["passed"], read["failed"]) == ((2, 1) if failed else (3, 0))
    assert (read["earlier"], read["earlier_failed"]) == (15, 8 - failed)

    # the read of many documents takes the sixteen sets as one group, far under its cap,
    # and answers the state the op answers
    asked = [(POLICY, sha), (HANDBOOK + "leave", sha), ("https://other.example.com/x", sha)]

    async def _read() -> tuple[Any, Any]:
        client = get_client()
        await client.connect()
        try:
            return (
                await suite_checks.for_documents(org, ns, asked),
                await suite_checks.for_keys(org, ns, asked),
            )
        finally:
            await client.disconnect()

    checks, of_keys = asyncio.run(_read())
    # the text of the address as a memory key holds none of these sets
    assert of_keys == {}
    assert checks == {
        (POLICY, sha): suite_checks.Checks(
            "finance", 1, read["state"], read["passed"], read["failed"], 0, False
        ),
        (HANDBOOK + "leave", sha): suite_checks.Checks("finance", 1, "missing", 0, 0, 0, False),
    }

    budget = (
        OP_BUDGETS_P99_MS["knowledge.suites.submit_results"] * settings.latency_budget_multiplier
    )
    took = sorted(ms for ms, _ in answers)
    assert statistics.median(took) <= budget, (took, budget)
