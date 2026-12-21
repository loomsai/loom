"""`memory.proposals` lists the state of each proposal's regression suite checks,
against a running server that enforces auth: the row's state is the one
`knowledge.suites.results` answers for the row's key and hash, a viewer reads it with no
case, and a token narrowed below the namespace reads none.

The runner here is scripted: a table from case id to its outcome with the candidate. No
model is called."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

AGENT = "release-bot"
NS = "support"
# The suite `finance`: one exact key and every key under one prefix.
SELECTION = {"memory_keys": ["billing/refund-window"], "memory_key_prefixes": ["billing/plans/"]}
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
# Every id and text of a case: none of it is in a listing's answer.
CASE_WORDS = [str(case[field]) for case in CASES for field in case if field != "kind"]
CONFIG = {"model": "scripted", "grader": "table", "trials": "1 of 1"}
CHECK_FIELDS = (
    "suite",
    "revision",
    "state",
    "passed",
    "failed",
    "unavailable",
    "drifted",
    "required",
)


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


@pytest.fixture
def url(control_plane_url: str) -> str:
    """The server under test, skipped when it answers a request that carries no token."""
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        anonymous = c.post("/v1/memory.proposals", json={"org": "o", "namespace": "n"})
    if anonymous.status_code == 200:
        pytest.skip("the server does not enforce auth")
    return control_plane_url


def _publish(url: str, admin: str, base: dict[str, str], cases: list[dict[str, Any]]) -> int:
    """Publish `cases` as the next revision of `finance` and return its number."""
    head = _ok(url, admin, "knowledge.suites.get", {**base, "suite": "finance"})
    document = {"suite": "finance", "expected_revision": head["revision"], "cases": cases}
    out = _ok(url, admin, "knowledge.suites.publish", {**base, **SELECTION, **document})
    assert out["written"] is True, out
    return int(out["revision"])


def _setup(url: str, mint_test_token: Any) -> tuple[str, dict[str, str]]:
    """An org with the suite `finance` at revision 1, and the token of an admin who also
    writes: the proposer and the runner of this file."""
    org = unique_org("proposal-checks")
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin", "writer"], subject="runner")
    base = {"org": org, "namespace": NS}
    assert _publish(url, admin, base, CASES) == 1
    return admin, base


def _propose(url: str, token: str, base: dict[str, str], key: str, value: str, **more: Any) -> str:
    """Write `value` as a proposal under `key` and return its memory id."""
    body = {**base, "agent": AGENT, "memory_key": key, "value": value, "proposed": True, **more}
    wrote = _ok(url, token, "memory.set", body)
    assert wrote["status"] == "proposed", wrote
    return str(wrote["memory_id"])


def _record(
    url: str,
    admin: str,
    base: dict[str, str],
    key: str,
    sha: str,
    revision: int = 1,
    **candidate: str,
) -> None:
    """The scripted runner: every case passes with the candidate unless `candidate`
    names its outcome (a case id is passed with `_` for `-`)."""
    sent = {name.replace("_", "-"): outcome for name, outcome in candidate.items()}
    outcomes = [
        {"case_id": case["case_id"], "candidate": sent.get(case["case_id"], "pass")}
        for case in CASES
    ]
    body = {"suite": "finance", "revision": revision, "memory_key": key, "content_sha256": sha}
    _ok(
        url,
        admin,
        "knowledge.suites.submit_results",
        {**base, **body, "outcomes": outcomes, "config": CONFIG},
    )


def _listed(url: str, token: str, base: dict[str, str]) -> dict[str, dict[str, Any]]:
    """The pending proposals of the namespace as `token` lists them, by memory id."""
    out = _ok(url, token, "memory.proposals", base)
    assert "degraded" not in out, out["degraded"]
    return {p["memory_id"]: p for p in out["proposals"]}


def _other_sha(sha: str) -> str:
    """A content hash that is not `sha`: the hash of some other content."""
    return ("0" if sha[0] != "0" else "1") + sha[1:]


def test_the_listing_and_the_results_read_give_one_state(url: str, mint_test_token: Any) -> None:
    """Fails when a row's `checks` and `knowledge.suites.results` disagree on the suite,
    the revision, the state or a count for the row's key and hash, in any of the four
    states."""
    admin, base = _setup(url, mint_test_token)
    wrote = {
        "satisfied": _propose(url, admin, base, "billing/refund-window", "Thirty days."),
        "failed": _propose(url, admin, base, "billing/plans/pro", "Pro costs forty a month."),
        "missing": _propose(url, admin, base, "billing/plans/team", "Team costs ninety."),
        "could not run": _propose(url, admin, base, "billing/plans/free", "Free costs nothing."),
        "outdated": _propose(url, admin, base, "billing/plans/trial", "A trial lasts a week."),
    }
    rows = _listed(url, admin, base)
    assert set(rows) == set(wrote.values())
    # Before any set is recorded every covered row reads `missing`, with no count.
    assert {tuple(p["checks"][f] for f in CHECK_FIELDS) for p in rows.values()} == {
        ("finance", 1, "missing", 0, 0, 0, 0, False)
    }

    def row(name: str) -> dict[str, Any]:
        return rows[wrote[name]]

    def record(name: str, *, other_content: bool = False, **candidate: str) -> None:
        sha = row(name)["content_sha256"]
        key = row(name)["memory_key"]
        _record(url, admin, base, key, _other_sha(sha) if other_content else sha, **candidate)

    record("satisfied")
    record("failed", old_window="fail", card_number="unavailable")
    record("could not run", refund_window="unavailable")
    record("outdated", other_content=True)

    def agree(expected: dict[str, tuple[str, int, int, int, int]]) -> None:
        listed = _listed(url, admin, base)
        for name, (state, revision, passed, failed, unavailable) in expected.items():
            p = listed[wrote[name]]
            asked = {"memory_key": p["memory_key"], "content_sha256": p["content_sha256"]}
            results = _ok(url, admin, "knowledge.suites.results", {**base, **asked})
            assert results["covered"] is True, name
            assert p["checks"] == {field: results[field] for field in CHECK_FIELDS}, name
            assert p["checks"] == {
                "suite": "finance",
                "revision": revision,
                "state": state,
                "passed": passed,
                "failed": failed,
                "unavailable": unavailable,
                "drifted": 0,
                "required": False,
            }, name

    agree(
        {
            "satisfied": ("satisfied", 1, 3, 0, 0),
            "failed": ("failed", 1, 1, 1, 1),
            "missing": ("missing", 1, 0, 0, 0),
            "could not run": ("missing", 1, 2, 0, 1),
            "outdated": ("outdated", 1, 0, 0, 0),
        }
    )

    # A newer failing set for the same content decides in both reads.
    record("satisfied", refund_window="fail")
    agree({"satisfied": ("failed", 1, 2, 1, 0)})

    # A new revision: every recorded set is for an earlier one, in both reads.
    assert _publish(url, admin, base, CASES[:2]) == 2
    agree(
        {
            "satisfied": ("outdated", 2, 0, 0, 0),
            "failed": ("outdated", 2, 0, 0, 0),
            "missing": ("missing", 2, 0, 0, 0),
            "could not run": ("outdated", 2, 0, 0, 0),
            "outdated": ("outdated", 2, 0, 0, 0),
        }
    )


def test_a_viewer_lists_the_state_and_no_case(url: str, mint_test_token: Any) -> None:
    """Fails when a viewer's row is missing `checks`, or the answer carries a case id or
    a case's text."""
    admin, base = _setup(url, mint_test_token)
    # A key and a value that hold no case's id or text, so any in the answer is the
    # suite's.
    key = "billing/plans/pro"
    mid = _propose(url, admin, base, key, "Pro costs forty a month.")
    sha = _listed(url, admin, base)[mid]["content_sha256"]
    _record(url, admin, base, key, sha, old_window="fail")

    viewer = mint_test_token(org=base["org"], namespaces=[NS], roles=["viewer"], subject="reader")
    answer = _post(url, viewer, "memory.proposals", base)
    assert answer.status_code == 200, answer.text[:300]
    [row] = answer.json()["proposals"]
    assert row["memory_id"] == mid
    assert row["checks"] == {
        "suite": "finance",
        "revision": 1,
        "state": "failed",
        "passed": 2,
        "failed": 1,
        "unavailable": 0,
        "drifted": 0,
        "required": False,
    }
    # The whole answer, as sent: the value's own words are in it, a case's are not.
    assert "Pro costs forty a month." in answer.text
    for words in CASE_WORDS:
        assert words not in answer.text, words
    # The listing is the viewer's read of the state: the results and the suite are refused.
    asked = {"memory_key": key, "content_sha256": sha}
    assert _post(url, viewer, "knowledge.suites.results", {**base, **asked}).status_code == 403
    assert _post(url, viewer, "knowledge.suites.list", base).status_code == 403


def test_a_proposal_no_suite_covers_lists_null(url: str, mint_test_token: Any) -> None:
    """Fails when a key outside every suite's selection carries a state, or a covered
    key beside it loses its own."""
    admin, base = _setup(url, mint_test_token)
    free = _propose(url, admin, base, "billing/refund-window-old", "Fourteen days.")
    covered = _propose(url, admin, base, "billing/plans/pro", "Pro costs forty a month.")
    rows = _listed(url, admin, base)
    assert "checks" in rows[free] and rows[free]["checks"] is None
    assert rows[covered]["checks"]["state"] == "missing"

    # A suite retired by a revision that covers nothing: its keys list no checks.
    head = _ok(url, admin, "knowledge.suites.get", {**base, "suite": "finance"})
    retired = {"memory_keys": [], "memory_key_prefixes": [], "cases": []}
    document = {"suite": "finance", "expected_revision": head["revision"], **retired}
    assert _ok(url, admin, "knowledge.suites.publish", {**base, **document})["written"] is True
    rows = _listed(url, admin, base)
    assert rows[free]["checks"] is None and rows[covered]["checks"] is None


def test_a_narrowed_token_lists_no_checks(url: str, mint_test_token: Any) -> None:
    """Fails when a token narrowed to one user lists a state: a result set names no
    user, so the set recorded for another user's proposal of the key, a row outside the
    token's read scope, would show in the caller's row as `outdated`."""
    admin, base = _setup(url, mint_test_token)
    key = "billing/refund-window"
    mine = _propose(url, admin, base, key, "Thirty days from delivery.", user_id="user-u")
    theirs = _propose(url, admin, base, key, "Sixty days from delivery.", user_id="user-v")
    rows = _listed(url, admin, base)
    _record(url, admin, base, key, rows[theirs]["content_sha256"])

    # Control: a reader of the whole namespace lists both rows, each with its own state.
    viewer = mint_test_token(org=base["org"], namespaces=[NS], roles=["viewer"], subject="reader")
    whole = _listed(url, viewer, base)
    assert {mid: p["checks"]["state"] for mid, p in whole.items()} == {
        mine: "outdated",
        theirs: "satisfied",
    }

    narrowed = mint_test_token(
        org=base["org"],
        namespaces=[NS],
        roles=["viewer"],
        subject="reader-u",
        read_scope="own_user",
        read_user_id="user-u",
    )
    own = _listed(url, narrowed, base)
    assert list(own) == [mine]
    assert "checks" in own[mine] and own[mine]["checks"] is None
