"""Draft cases against a running server that enforces auth: a writer files one and
reads nothing of the suite back, no revision holds a draft until a maintainer
publishes it, a draft's origin runs are served per reader, the tray stops at its
limit under concurrent drafts, and drafts leave with the namespace."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.knowledge.domain import suites
from tests.integration._resources import unique_org

_DRAFT_ID = re.compile(r"^draft-[0-9a-f]{12}$")
_COLUMNS = ["org", "namespace", "suite", "case_id", "content", "drafted_by", "drafted_at"]
_DRAFT_ROWS = (
    "SELECT count() FROM loom.knowledge_suite_drafts "
    "WHERE org = {org:String} AND namespace = {ns:String}"
)
_REVISIONS = (
    "SELECT revision, case_ids FROM loom.knowledge_suites "
    "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY revision"
)
_DRAFT = {
    "kind": "expect",
    "prompt": "Can a customer ask for a refund after forty days?",
    "expectation": "No: the window is thirty days from delivery.",
}
_KEY = "billing/refunds"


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
        anonymous = c.post("/v1/knowledge.suites.list", json={"org": "o", "namespace": "n"})
    if anonymous.status_code == 200:
        pytest.skip("the server does not enforce auth")
    return control_plane_url


def _case(case_id: str = "refund-window", **fields: Any) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "kind": "expect",
        "prompt": "How long is the refund window?",
        "expectation": "Thirty days from delivery.",
        **fields,
    }


def _document(cases: list[dict[str, Any]], expected: int = 0) -> dict[str, Any]:
    return {
        "suite": "billing",
        "expected_revision": expected,
        "memory_keys": [_KEY],
        "memory_key_prefixes": [],
        "cases": cases,
    }


def _draft_rows(ch_client: Any, org: str, ns: str) -> int:
    rows = ch_client.query(_DRAFT_ROWS, parameters={"org": org, "ns": ns}).result_rows
    return int(rows[0][0])


def _seed(ch_client: Any, org: str, ns: str, count: int) -> None:
    """`count` pending drafts of the suite, written as the server stores one."""
    at = datetime.now(UTC)  # aware: the client reads a naive value as local time
    rows = []
    for n in range(count):
        case_id = f"draft-{n:012x}"
        case = {"case_id": case_id, **_DRAFT, "withdrawn": "", "origin": []}
        rows.append([org, ns, "billing", case_id, suites.canonical_case(case), "agent:seed", at])
    ch_client.insert("loom.knowledge_suite_drafts", rows, column_names=_COLUMNS)


def _pending(url: str, admin: str, base: dict[str, Any]) -> int:
    listed = _ok(url, admin, "knowledge.suites.list", base)["suites"]
    return int(listed[0]["pending_drafts"])


def test_a_writer_drafts_a_case_and_can_neither_publish_nor_read(
    url: str, mint_test_token: Any
) -> None:
    org, ns = unique_org("drafts"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})

    answer = _post(
        url, writer, "knowledge.suites.add_draft", {**base, "memory_key": _KEY, "case": _DRAFT}
    )
    assert answer.status_code == 200, answer.text[:300]
    case_id = answer.json()["case_id"]
    assert _DRAFT_ID.match(case_id), case_id
    # The answer names the draft and nothing of the suite: not its name, a case or a count.
    assert "refund-window" not in answer.text and "Thirty days" not in answer.text
    assert '"suite"' not in answer.text and "pending" not in answer.text

    uncovered = _post(
        url,
        writer,
        "knowledge.suites.add_draft",
        {**base, "memory_key": "hr/leave", "case": _DRAFT},
    )
    assert uncovered.status_code == 404, uncovered.text[:300]
    assert "no regression suite covers this key" in uncovered.text
    assert "billing" not in uncovered.text

    taken = {**_case(case_id), **_DRAFT}
    refused = {
        "knowledge.suites.get": {**base, "suite": "billing"},
        "knowledge.suites.list": base,
        "knowledge.suites.publish": {**base, **_document([_case(), taken], 1)},
        "knowledge.suites.dismiss_drafts": {**base, "suite": "billing", "case_ids": [case_id]},
    }
    for op, body in refused.items():
        r = _post(url, writer, op, body)
        assert r.status_code == 403, (op, r.status_code, r.text[:200])
        assert "refund-window" not in r.text and "forty days" not in r.text, op

    read = _ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"})
    assert [d["case_id"] for d in read["drafts"]] == [case_id]
    draft = read["drafts"][0]
    served = {"case_id": case_id, **_DRAFT, "withdrawn": "", "origin": [], "pins": []}
    assert draft["case"] == served
    assert draft["drafted_by"].endswith(":agent") and draft["drafted_at"]
    assert _pending(url, admin, base) == 1


def test_no_published_revision_holds_a_draft(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns = unique_org("drafts"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent")
    base = {"org": org, "namespace": ns}
    get = {**base, "suite": "billing"}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    drafted = {**base, "memory_key": _KEY, "case": _DRAFT}
    kept = _ok(url, writer, "knowledge.suites.add_draft", drafted)["case_id"]
    dropped = _ok(url, writer, "knowledge.suites.add_draft", drafted)["case_id"]

    def revisions() -> list[tuple[int, list[str]]]:
        rows = ch_client.query(_REVISIONS, parameters={"org": org, "ns": ns}).result_rows
        return [(int(r[0]), sorted(r[1])) for r in rows]

    # A draft is in no revision, and a republish of what `get` served writes none.
    assert revisions() == [(1, ["refund-window"])]
    read = _ok(url, admin, "knowledge.suites.get", get)
    assert [c["case_id"] for c in read["cases"]] == ["refund-window"]
    same = _ok(url, admin, "knowledge.suites.publish", {**base, **_document(read["cases"], 1)})
    assert (same["written"], same["revision"]) == (False, 1)

    # A dismissed draft is no longer one a publish may take, and an id nobody drafted never was.
    gone = _ok(url, admin, "knowledge.suites.dismiss_drafts", {**get, "case_ids": [dropped]})
    assert gone["dismissed"] == 1
    again = _ok(url, admin, "knowledge.suites.dismiss_drafts", {**get, "case_ids": [dropped]})
    assert again["dismissed"] == 0
    for case_id in (dropped, "draft-ffffffffffff"):
        body = _document([_case(), {**_case(case_id), **_DRAFT}], 1)
        r = _post(url, admin, "knowledge.suites.publish", {**base, **body})
        assert r.status_code == 422, (case_id, r.status_code, r.text[:200])
    assert revisions() == [(1, ["refund-window"])]

    # The maintainer's publish is what puts the draft in a revision, under its id.
    body = _document([_case(), {**_case(kept), **_DRAFT}], 1)
    taken = _ok(url, admin, "knowledge.suites.publish", {**base, **body})
    assert (taken["written"], taken["revision"]) == (True, 2)
    assert revisions() == [(1, ["refund-window"]), (2, sorted([kept, "refund-window"]))]
    after = _ok(url, admin, "knowledge.suites.get", get)
    assert after["drafts"] == [] and _pending(url, admin, base) == 0
    assert sorted(c["case_id"] for c in after["cases"]) == sorted([kept, "refund-window"])
    # The suite holds the id now, so the next revision publishes it like any other case.
    reworded = [{**c, "expectation": "Thirty days."} for c in after["cases"]]
    third = _ok(url, admin, "knowledge.suites.publish", {**base, **_document(reworded, 2)})
    assert (third["written"], third["revision"]) == (True, 3)


def test_a_draft_origin_is_served_only_to_a_reader_of_its_run(
    url: str, mint_test_token: Any
) -> None:
    org, ns, runs = unique_org("drafts"), "support", "support-runs"
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    local = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns, runs], roles=["writer"], subject="agent")
    base = {"org": org, "namespace": ns}
    get = {**base, "suite": "billing"}
    begun = _ok(
        url, writer, "run.begin", {"org": org, "namespace": runs, "agent": "bot", "goal": "answer"}
    )
    run_id = str(begun["run_id"])
    origin = [{"namespace": runs, "run_id": run_id}]
    as_served = [{**origin[0], "report_id": ""}]
    _ok(url, local, "knowledge.suites.publish", {**base, **_document([_case()])})
    case_id = _ok(
        url,
        writer,
        "knowledge.suites.add_draft",
        {**base, "memory_key": _KEY, "case": {**_DRAFT, "origin": origin}},
    )["case_id"]

    served = _ok(url, both, "knowledge.suites.get", get)["drafts"]
    assert served[0]["case"]["origin"] == as_served
    unserved = _ok(url, local, "knowledge.suites.get", get)
    assert run_id not in str(unserved)
    assert unserved["drafts"] == [{**served[0], "case": {**served[0]["case"], "origin": []}}]

    # The maintainer who is served no run takes the draft as read: the case keeps the
    # origin its drafter stored, and a reader of the run is served it.
    body = _document([_case(), unserved["drafts"][0]["case"]], 1)
    taken = _ok(url, local, "knowledge.suites.publish", {**base, **body})
    assert (taken["written"], taken["revision"]) == (True, 2)
    cases = {
        c["case_id"]: c["origin"] for c in _ok(url, both, "knowledge.suites.get", get)["cases"]
    }
    assert cases == {case_id: as_served, "refund-window": []}
    assert run_id not in str(_ok(url, local, "knowledge.suites.get", get))


def test_a_narrowed_token_and_a_viewer_cannot_draft(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns = unique_org("drafts"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    tokens = {
        "viewer": mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader"),
        # A writer's token narrowed to one user's rows files no draft: a suite is the
        # namespace's, not that user's.
        "narrowed": mint_test_token(
            org=org,
            namespaces=[ns],
            roles=["writer"],
            subject="agent",
            read_scope="own_user",
            read_user_id="u-1",
        ),
        "elsewhere": mint_test_token(org=org, namespaces=["other"], roles=["admin"], subject="x"),
    }
    for who, token in tokens.items():
        for key in (_KEY, "hr/leave"):
            body = {**base, "memory_key": key, "case": _DRAFT}
            r = _post(url, token, "knowledge.suites.add_draft", body)
            # The same refusal for a covered key and an uncovered one.
            assert r.status_code == 403, (who, key, r.status_code, r.text[:200])
            assert "draft-" not in r.text and "billing" not in r.text, (who, key)
    assert _draft_rows(ch_client, org, ns) == 0
    assert _ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"})["drafts"] == []


def test_namespace_erasure_removes_drafts(url: str, mint_test_token: Any, ch_client: Any) -> None:
    org, ns = unique_org("drafts"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent")
    base = {"org": org, "namespace": ns}
    get = {**base, "suite": "billing"}
    _ok(url, admin, "namespace.register", {**base, "owner_email": "maintainer"})
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    drafted = {**base, "memory_key": _KEY, "case": _DRAFT}
    first = _ok(url, writer, "knowledge.suites.add_draft", drafted)["case_id"]
    _ok(url, writer, "knowledge.suites.add_draft", drafted)
    _ok(url, admin, "knowledge.suites.dismiss_drafts", {**get, "case_ids": [first]})
    # Two drafts and one dismissal: a dismissed draft's text stays stored until now.
    assert _draft_rows(ch_client, org, ns) == 3

    erased = _ok(
        url,
        admin,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased
    steps = {s["step"]: s for s in erased["steps"]}
    assert steps["knowledge_suites.delete"]["rows_affected"] == 4  # one revision, three draft rows
    assert _draft_rows(ch_client, org, ns) == 0
    assert _ok(url, admin, "knowledge.suites.get", get)["found"] is False


def _eight_drafts(url: str, writer: str, base: dict[str, Any]) -> list[httpx.Response]:
    """Eight drafts at once: with the publish before them, inside the bucket's burst of ten."""

    def draft(n: int) -> httpx.Response:
        case = {**_DRAFT, "prompt": f"Can a customer ask for a refund after {40 + n} days?"}
        body = {**base, "memory_key": _KEY, "case": case}
        return _post(url, writer, "knowledge.suites.add_draft", body)

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(draft, range(8)))


def test_a_full_suite_admits_no_draft(url: str, mint_test_token: Any, ch_client: Any) -> None:
    org, ns = unique_org("drafts"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    _seed(ch_client, org, ns, suites.MAX_PENDING_DRAFTS)
    assert _pending(url, admin, base) == suites.MAX_PENDING_DRAFTS

    answers = _eight_drafts(url, writer, base)

    assert [r.status_code for r in answers] == [409] * 8, [r.text[:200] for r in answers]
    for r in answers:
        assert "PRECONDITION_FAILED" in r.text and "draft-" not in r.text, r.text[:300]
        assert "billing" not in r.text
    assert _draft_rows(ch_client, org, ns) == suites.MAX_PENDING_DRAFTS
    assert _pending(url, admin, base) == suites.MAX_PENDING_DRAFTS


def test_concurrent_drafts_stay_near_the_ceiling(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The limit is read before the insert, so drafts filed at once may pass it by as
    many as were in flight: eight here, from five below it."""
    org, ns = unique_org("drafts"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    seeded = suites.MAX_PENDING_DRAFTS - 5
    _seed(ch_client, org, ns, seeded)

    answers = _eight_drafts(url, writer, base)

    ids = []
    for r in answers:
        if r.status_code == 200:
            assert _DRAFT_ID.match(r.json()["case_id"]), r.text[:200]
            ids.append(r.json()["case_id"])
        else:
            assert r.status_code == 409 and "PRECONDITION_FAILED" in r.text, r.text[:300]
    assert len(set(ids)) == len(ids) >= 5, [r.status_code for r in answers]
    pending = _pending(url, admin, base)
    assert pending == seeded + len(ids) <= suites.MAX_PENDING_DRAFTS + 3, pending
