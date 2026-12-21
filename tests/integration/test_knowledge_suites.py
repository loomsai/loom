"""Regression suites against a running server that enforces auth: who reads a
suite, which origin runs and reports a reader is served, what a publish writes, and
that case text is served by `knowledge.suites.get` alone and leaves with the
namespace. A suite's document selection is stored with its revision, kept by a
revision that states none, covered by one suite and read by administrators only."""

from __future__ import annotations

import json
import statistics
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import past_rate_limit_sync, unique_org

_ROWS = (
    "SELECT revision, count() FROM loom.knowledge_suites "
    "WHERE org = {org:String} AND namespace = {ns:String} AND suite = {suite:String} "
    "GROUP BY revision ORDER BY revision"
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


def _document(cases: list[dict[str, Any]], expected: int = 0, **fields: Any) -> dict[str, Any]:
    return {
        "suite": "billing",
        "expected_revision": expected,
        "memory_keys": ["billing/refunds"],
        "memory_key_prefixes": [],
        "cases": cases,
        **fields,
    }


def _rows(ch_client: Any, org: str, ns: str, suite: str = "billing") -> list[tuple[int, int]]:
    params = {"org": org, "ns": ns, "suite": suite}
    return [(int(r[0]), int(r[1])) for r in ch_client.query(_ROWS, parameters=params).result_rows]


def _run(url: str, mint_test_token: Any, org: str, ns: str) -> str:
    """A run begun in `ns` by a writer of it."""
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="runner")
    begun = _ok(
        url, writer, "run.begin", {"org": org, "namespace": ns, "agent": "bot", "goal": "answer"}
    )
    return str(begun["run_id"])


def _as_served(origin: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Origin entries as `get` serves them: both ids, one of them empty."""
    return [{"run_id": "", "report_id": "", **entry} for entry in origin]


class _Desk:
    """One org with a suite namespace and the namespace its reports are filed in. Each
    person administers the suite namespace by their token and holds the role on the
    report namespace that a grant gives them, so the two roles differ."""

    def __init__(self, url: str, mint: Any, ch_client: Any) -> None:
        self.url, self.mint, self.ch = url, mint, ch_client
        self.org, self.ns, self.desk = unique_org("suites"), "support", "support-desk"
        self.tag = uuid.uuid4().hex[:6]
        self.base = {"org": self.org, "namespace": self.ns}
        self.get = {**self.base, "suite": "billing"}
        self.boss = mint(org=self.org, namespaces=["*"], roles=["org_admin"], subject="boss")
        registered = {"org": self.org, "namespace": self.desk, "owner_email": "boss"}
        _ok(url, self.boss, "namespace.register", {**registered, "visibility": "public"})

    def name(self, who: str) -> str:
        return f"{who}-{self.tag}"

    def person(self, who: str, **grants: str) -> str:
        """A token of the person `who`, an administrator of the suite namespace, after
        the grants named as `desk="<role>"` were given."""
        for role in grants.values():
            grant = {"org": self.org, "namespace": self.desk, "subject": self.name(who)}
            _ok(self.url, self.boss, "grants.create", {**grant, "role": role})
        return str(
            self.mint(
                org=self.org,
                namespaces=[self.ns],
                roles=["admin"],
                subject=self.name(who),
                is_service_account=False,
            )
        )

    def revoke(self, who: str) -> None:
        grant = {"org": self.org, "namespace": self.desk, "subject": self.name(who)}
        assert _ok(self.url, self.boss, "grants.revoke", grant)["revoked"]

    def file(self, token: str) -> str:
        """A report with no target, filed in the report namespace by the token's person."""
        body = {"agent": "bot", "kind": "missing", "problem": "No page says how refunds work."}
        filed = _ok(
            self.url,
            token,
            "knowledge.reports.submit",
            {"org": self.org, "namespace": self.desk, **body},
        )
        return str(filed["report_id"])

    def publish(self, token: str, cases: list[dict[str, Any]], expected: int = 0) -> dict[str, Any]:
        body = {**self.base, **_document(cases, expected)}
        return _ok(self.url, token, "knowledge.suites.publish", body)

    def read(self, token: str) -> dict[str, Any]:
        return _ok(self.url, token, "knowledge.suites.get", self.get)

    def origins(self, token: str) -> dict[str, list[dict[str, Any]]]:
        return {c["case_id"]: c["origin"] for c in self.read(token)["cases"]}

    def stored(self) -> list[str]:
        """The `cases` column of every revision of the suite, oldest first."""
        rows = self.ch.query(
            "SELECT cases FROM loom.knowledge_suites WHERE org = {org:String} "
            "AND namespace = {ns:String} AND suite = 'billing' ORDER BY revision",
            parameters={"org": self.org, "ns": self.ns},
        ).result_rows
        return [str(r[0]) for r in rows]


@pytest.fixture
def desk(url: str, mint_test_token: Any, ch_client: Any) -> _Desk:
    return _Desk(url, mint_test_token, ch_client)


def test_the_reporter_and_a_maintainer_get_the_report_id(desk: _Desk) -> None:
    """Fails when a report entry is stored anywhere but the run id's place, or is not
    served to its reporter or to an administrator of the report's namespace."""
    rita, mia = desk.person("rita", desk="writer"), desk.person("mia", desk="admin")
    acl_change_adopted()
    report_id = desk.file(rita)
    origin = [{"namespace": desk.desk, "report_id": report_id}]
    first = desk.publish(rita, [_case(origin=origin)])
    assert (first["written"], first["revision"]) == (True, 1)

    [document] = desk.stored()
    assert f'"origin":[{{"namespace":"{desk.desk}","run_id":"report:{report_id}"}}]' in document
    assert "report_id" not in document
    for who, token in (("reporter", rita), ("maintainer", mia)):
        assert desk.origins(token) == {"refund-window": _as_served(origin)}, who
    # the report's own read answers the same two callers
    for token in (rita, mia):
        report = {"org": desk.org, "namespace": desk.desk, "report_id": report_id}
        assert _ok(desk.url, token, "knowledge.reports.get", report)["found"] is True


def test_a_reader_the_report_read_refuses_gets_no_report_id(
    desk: _Desk, mint_test_token: Any
) -> None:
    """An administrator of the suite's namespace who holds `viewer` on the report's
    namespace and did not file the report. Fails when the namespace grant alone serves
    the report id."""
    rita, lead = desk.person("rita", desk="writer"), desk.person("lead", desk="viewer")
    acl_change_adopted()
    report_id = desk.file(rita)
    run = {"namespace": desk.desk, "run_id": _run(desk.url, mint_test_token, desk.org, desk.desk)}
    origin = [{"namespace": desk.desk, "report_id": report_id}, run]
    desk.publish(rita, [_case(origin=origin)])

    # A stored origin is sorted, and a run id sorts before `report:`.
    assert desk.origins(rita) == {"refund-window": _as_served(origin[::-1])}
    # The grant is in force: the run of the same namespace is served. The report is not.
    read = desk.read(lead)
    assert read["cases"][0]["origin"] == _as_served([run])
    assert report_id not in str(read)
    report = {"org": desk.org, "namespace": desk.desk, "report_id": report_id}
    assert _ok(desk.url, lead, "knowledge.reports.get", report)["found"] is False


def test_a_reporter_without_a_grant_on_the_namespace_gets_no_report_id(desk: _Desk) -> None:
    """Fails when having filed the report serves its id to a person who no longer holds
    a grant on the report's namespace."""
    rita = desk.person("rita", desk="writer")
    acl_change_adopted()
    report_id = desk.file(rita)
    origin = [{"namespace": desk.desk, "report_id": report_id}]
    desk.publish(rita, [_case(origin=origin)])
    assert desk.origins(rita) == {"refund-window": _as_served(origin)}

    desk.revoke("rita")
    acl_change_adopted()  # every server process, not only the one that took the revoke
    read = desk.read(rita)
    assert read["found"] is True and report_id not in str(read)
    assert read["cases"] == [{**_case(), "withdrawn": "", "origin": [], "pins": []}]


def test_republishing_what_get_served_keeps_a_report_origin_and_writes_nothing(
    desk: _Desk, ch_client: Any
) -> None:
    """By the reader who is served the report entry and by the one who is not. Fails
    when either publish writes a revision, or drops or doubles the stored entry."""
    rita, local = desk.person("rita", desk="writer"), desk.person("maintainer")
    acl_change_adopted()
    report_id = desk.file(rita)
    origin = [{"namespace": desk.desk, "report_id": report_id}]
    desk.publish(rita, [_case(origin=origin)])

    def file(read: dict[str, Any]) -> dict[str, Any]:
        return {
            "suite": "billing",
            "expected_revision": read["revision"],
            "memory_keys": read["memory_keys"],
            "memory_key_prefixes": read["memory_key_prefixes"],
            "cases": read["cases"],
        }

    served, unserved = desk.read(rita), desk.read(local)
    assert served["cases"][0]["origin"] == _as_served(origin)
    assert unserved["cases"][0]["origin"] == [] and report_id not in str(unserved)
    for who, read in (("served", served), ("unserved", unserved)):
        again = _ok(
            desk.url,
            rita if who == "served" else local,
            "knowledge.suites.publish",
            {**desk.base, **file(read)},
        )
        assert (again["written"], again["conflict"], again["revision"]) == (False, False, 1), who

    # An edit by the reader who is served nothing lands as the next revision: the two
    # publishes above wrote none, and the edit keeps the stored entry.
    edit = file(unserved)
    edit["cases"] = [*unserved["cases"], _case("refund-method", prompt="How is a refund paid?")]
    edited = _ok(desk.url, local, "knowledge.suites.publish", {**desk.base, **edit})
    assert (edited["written"], edited["revision"]) == (True, 2)
    assert _rows(ch_client, desk.org, desk.ns) == [(1, 1), (2, 1)]
    assert desk.origins(rita) == {"refund-method": [], "refund-window": _as_served(origin)}
    assert desk.stored()[1].count(f"report:{report_id}") == 1


def test_a_user_erasure_deletes_the_origin_run_and_the_case_loads(
    url: str, mint_test_token: Any
) -> None:
    """A user's erasure, not a namespace's. Fails when a case that names a run the
    erasure deleted stops loading, or still serves the run id."""
    org, ns, runs = unique_org("suites"), "support", "support-runs"
    user = f"u-{uuid.uuid4().hex[:8]}"
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    writer = mint_test_token(org=org, namespaces=[runs], roles=["writer"], subject="runner")
    begin = {"org": org, "namespace": runs, "agent": "bot", "goal": "answer"}
    erased_run = str(_ok(url, writer, "run.begin", {**begin, "user_id": user})["run_id"])
    kept_run = str(_ok(url, writer, "run.begin", begin)["run_id"])
    origin = [{"namespace": runs, "run_id": r} for r in sorted((erased_run, kept_run))]
    base = {"org": org, "namespace": ns}
    _ok(url, both, "knowledge.suites.publish", {**base, **_document([_case(origin=origin)])})
    get = {**base, "suite": "billing"}
    assert _ok(url, both, "knowledge.suites.get", get)["cases"][0]["origin"] == _as_served(origin)

    boss = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="boss")
    erased = _ok(
        url,
        boss,
        "erasure.request",
        {"org": org, "scope_type": "user_id", "scope_value": user, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased

    after = _ok(url, both, "knowledge.suites.get", get)
    assert erased_run not in str(after)
    kept = _as_served([{"namespace": runs, "run_id": kept_run}])
    assert after["cases"] == [{**_case(), "withdrawn": "", "origin": kept, "pins": []}]


def test_an_erased_report_is_not_served_and_the_case_loads(
    desk: _Desk, mint_test_token: Any, ch_client: Any
) -> None:
    """The reporter is erased while a case names their report. Fails when the next read
    fails or serves the report's id, or when a publish of what was read writes a
    revision or loses another entry."""
    rita, mia = desk.person("rita", desk="writer"), desk.person("mia", desk="admin")
    acl_change_adopted()
    report_id = desk.file(rita)
    run = {"namespace": desk.desk, "run_id": _run(desk.url, mint_test_token, desk.org, desk.desk)}
    report = {"namespace": desk.desk, "report_id": report_id}
    cases = [
        _case(origin=[report, run]),
        _case("refund-method", prompt="How is a refund paid?"),
        _case("refund-fee", prompt="Is there a refund fee?", origin=[run]),
    ]
    desk.publish(mia, cases)
    # A stored origin is sorted, and a run id sorts before `report:`.
    assert desk.origins(mia)["refund-window"] == _as_served([run, report])

    erased = _ok(
        desk.url,
        desk.boss,
        "erasure.request",
        {
            "org": desk.org,
            "scope_type": "user_id",
            "scope_value": desk.name("rita"),
            "requester": "ops",
        },
    )
    assert erased["status"] == "completed", erased
    gone = {"org": desk.org, "namespace": desk.desk, "report_id": report_id}
    assert _ok(desk.url, mia, "knowledge.reports.get", gone)["found"] is False

    read = desk.read(mia)
    assert report_id not in str(read)
    assert {c["case_id"]: c["origin"] for c in read["cases"]} == {
        "refund-fee": _as_served([run]),
        "refund-method": [],
        "refund-window": _as_served([run]),
    }
    file = {
        "suite": "billing",
        "expected_revision": read["revision"],
        "memory_keys": read["memory_keys"],
        "memory_key_prefixes": read["memory_key_prefixes"],
        "cases": read["cases"],
    }
    again = _ok(desk.url, mia, "knowledge.suites.publish", {**desk.base, **file})
    assert (again["written"], again["conflict"], again["revision"]) == (False, False, 1)
    # An edit lands as the next revision, so the publish above wrote none; the case
    # keeps both stored entries, the id of the erased report included.
    file["cases"] = [c | {"prompt": c["prompt"] + " Answer in days."} for c in read["cases"]]
    edited = _ok(desk.url, mia, "knowledge.suites.publish", {**desk.base, **file})
    assert (edited["written"], edited["revision"]) == (True, 2)
    assert _rows(ch_client, desk.org, desk.ns) == [(1, 1), (2, 1)]
    [kept] = [c for c in json.loads(desk.stored()[1]) if c["case_id"] == "refund-window"]
    assert kept["origin"] == [run, {"namespace": desk.desk, "run_id": f"report:{report_id}"}]
    assert desk.origins(mia)["refund-window"] == _as_served([run])


def test_a_reader_with_no_role_on_the_run_namespace_gets_no_run_id(
    url: str, mint_test_token: Any
) -> None:
    org, ns, runs = unique_org("suites"), "support", "support-runs"
    run_id = _run(url, mint_test_token, org, runs)
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    local = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    origin = [{"namespace": runs, "run_id": run_id}]

    first = _ok(
        url, both, "knowledge.suites.publish", {**base, **_document([_case(origin=origin)])}
    )
    assert (first["written"], first["revision"]) == (True, 1)

    served = _ok(url, both, "knowledge.suites.get", {**base, "suite": "billing"})
    assert served["cases"][0]["origin"] == _as_served(origin)
    unserved = _ok(url, local, "knowledge.suites.get", {**base, "suite": "billing"})
    assert unserved["found"] is True and run_id not in str(unserved)
    assert unserved["cases"] == [{**served["cases"][0], "origin": []}]


def test_an_erased_run_id_is_not_served_and_the_case_loads(url: str, mint_test_token: Any) -> None:
    org, ns, runs = unique_org("suites"), "support", "support-runs"
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    base = {"org": org, "namespace": ns}
    _ok(url, both, "namespace.register", {"org": org, "namespace": runs, "owner_email": "lead"})
    run_id = _run(url, mint_test_token, org, runs)
    origin = [{"namespace": runs, "run_id": run_id}]
    _ok(url, both, "knowledge.suites.publish", {**base, **_document([_case(origin=origin)])})
    get = {**base, "suite": "billing"}
    assert _ok(url, both, "knowledge.suites.get", get)["cases"][0]["origin"] == _as_served(origin)

    erased = _ok(
        url,
        both,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": runs, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased

    after = _ok(url, both, "knowledge.suites.get", get)
    assert run_id not in str(after)
    assert after["cases"] == [{**_case(), "withdrawn": "", "origin": [], "pins": []}]


def test_a_case_keeps_its_id_across_revisions(url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    decline = {"case_id": "card-number", "kind": "decline", "prompt": "Read me the card number."}
    reworded = _case(prompt="How many days does a customer have to ask for a refund?")
    second = _ok(
        url, admin, "knowledge.suites.publish", {**base, **_document([reworded, decline], 1)}
    )
    assert (second["written"], second["revision"]) == (True, 2)

    get = {**base, "suite": "billing"}
    head = _ok(url, admin, "knowledge.suites.get", get)
    assert head["revision"] == 2
    assert [c["case_id"] for c in head["cases"]] == ["card-number", "refund-window"]
    assert head["cases"][1]["prompt"] == reworded["prompt"]
    first = _ok(url, admin, "knowledge.suites.get", {**get, "revision": 1})
    assert first["revision"] == 1
    assert [(c["case_id"], c["prompt"]) for c in first["cases"]] == [
        ("refund-window", _case()["prompt"])
    ]
    assert _ok(url, admin, "knowledge.suites.get", {**get, "revision": 3})["found"] is False

    listed = _ok(url, admin, "knowledge.suites.list", base)["suites"]
    assert [(s["suite"], s["revision"], s["case_counts"]) for s in listed] == [
        ("billing", 2, {"decline": 1, "expect": 1})
    ]
    assert listed[0]["memory_keys"] == ["billing/refunds"]
    assert listed[0]["written_by"] == "process:maintainer"


def test_republishing_what_get_served_writes_nothing(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns, runs = unique_org("suites"), "support", "support-runs"
    run_id = _run(url, mint_test_token, org, runs)
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    local = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    origin = [{"namespace": runs, "run_id": run_id}]
    _ok(url, both, "knowledge.suites.publish", {**base, **_document([_case(origin=origin)])})

    # The maintainer is served no origin and publishes the file as read.
    get = {**base, "suite": "billing"}
    read = _ok(url, local, "knowledge.suites.get", get)
    assert read["cases"][0]["origin"] == []
    file = {
        "suite": "billing",
        "expected_revision": read["revision"],
        "memory_keys": read["memory_keys"],
        "memory_key_prefixes": read["memory_key_prefixes"],
        "cases": read["cases"],
    }
    again = _ok(url, local, "knowledge.suites.publish", {**base, **file})
    assert (again["written"], again["conflict"], again["revision"]) == (False, False, 1)
    assert _rows(ch_client, org, ns) == [(1, 1)]
    assert _ok(url, both, "knowledge.suites.get", get)["cases"][0]["origin"] == _as_served(origin)

    # An edit by the same maintainer is the next revision and keeps the stored origin.
    file["cases"] = [*read["cases"], _case("refund-method", prompt="How is a refund paid?")]
    edited = _ok(url, local, "knowledge.suites.publish", {**base, **file})
    assert (edited["written"], edited["revision"]) == (True, 2)
    assert _rows(ch_client, org, ns) == [(1, 1), (2, 1)]
    kept = {c["case_id"]: c["origin"] for c in _ok(url, both, "knowledge.suites.get", get)["cases"]}
    assert kept == {"refund-method": [], "refund-window": _as_served(origin)}


def test_a_writer_and_a_viewer_read_no_suite(url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    calls = {
        "knowledge.suites.get": {**base, "suite": "billing"},
        "knowledge.suites.list": base,
        "knowledge.suites.publish": {**base, **_document([_case()], 1)},
    }
    tokens = {
        "writer": mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent"),
        "viewer": mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader"),
        # An administrator's token narrowed to one user's rows reads no suite either.
        "narrowed": mint_test_token(
            org=org,
            namespaces=[ns],
            roles=["admin"],
            subject="maintainer",
            read_scope="own_user",
            read_user_id="u-1",
        ),
        "elsewhere": mint_test_token(org=org, namespaces=["other"], roles=["admin"], subject="x"),
    }
    for who, token in tokens.items():
        for op, body in calls.items():
            r = _post(url, token, op, body)
            assert r.status_code == 403, (who, op, r.status_code, r.text[:200])
            assert "refund" not in r.text, (who, op)
    assert _ok(url, admin, "knowledge.suites.get", calls["knowledge.suites.get"])["revision"] == 1


def test_search_recall_and_export_return_no_case_text(url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    # Each field holds the word the reads ask for beside the nonce: a read that
    # reached the case would return both, and a read may echo its own query.
    word, nonce = f"zqfind{uuid.uuid4().hex[:10]}", f"zqsuite{uuid.uuid4().hex[:10]}"
    cases = [
        _case(prompt=f"What is {word} {nonce}?", expectation=f"{word} is {nonce}."),
        {
            "case_id": "old-window",
            "kind": "must_not_state",
            "prompt": f"Is {word} {nonce} still fourteen days?",
            "withdrawn": f"{word} {nonce} is fourteen days.",
        },
    ]
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document(cases)})
    assert nonce in str(_ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"}))

    scope = {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"}
    reads = {
        "knowledge.suites.list": base,
        "memory.search": {**base, "query": word},
        "search.query": {**base, "query": word},
        "knowledge.search": {**base, "query": word},
        "memory.recall": {**base, "agent": "bot", "query": word},
        "context.pack": {**base, "agent": "bot", "query": word},
        "memory.list": {**base, "agent": "bot"},
        "memory.export_evidence": base,
        "erasure.export": scope,
        "audit.list": {**base, "limit": 100},
    }
    for op, body in reads.items():
        out = _ok(url, admin, op, body)
        assert nonce not in str(out), op
    audit = _ok(url, admin, "audit.list", {**base, "limit": 100})
    published = [r for r in audit["rows"] if r["event_type"] == "knowledge.suites.publish"]
    assert len(published) == 1
    assert "old-window" not in str(published) and "refund-window" not in str(published)


def test_namespace_erasure_removes_suites(url: str, mint_test_token: Any, ch_client: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "namespace.register", {**base, "owner_email": "maintainer"})
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    reworded = _case(expectation="Thirty days.")
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([reworded], 1)})
    other = _document([_case()], suite="shipping", memory_keys=[], memory_key_prefixes=["ship/"])
    _ok(url, admin, "knowledge.suites.publish", {**base, **other})

    erased = _ok(
        url,
        admin,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased
    steps = {s["step"]: s for s in erased["steps"]}
    assert steps["knowledge_suites.delete"]["rows_affected"] == 3
    assert _rows(ch_client, org, ns) == [] and _rows(ch_client, org, ns, "shipping") == []
    assert _ok(url, admin, "knowledge.suites.list", base)["suites"] == []
    assert _ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"})["found"] is False


def test_concurrent_publishes_write_one_revision(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Eight publishes from one revision at once: inside the publish bucket's burst of ten."""
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})

    def publish(n: int) -> httpx.Response:
        body = _document([_case(expectation=f"Answer {n}.")], 1)
        return _post(url, admin, "knowledge.suites.publish", {**base, **body})

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(publish, range(8)))

    assert [r.status_code for r in answers] == [200] * 8, [r.text[:200] for r in answers]
    outcomes = [r.json() for r in answers]
    written = [o for o in outcomes if o["written"]]
    assert len(written) == 1 and written[0]["revision"] == 2, outcomes
    refused = [o for o in outcomes if not o["written"]]
    assert all(o["conflict"] and o["revision"] == 2 for o in refused), outcomes
    assert _rows(ch_client, org, ns) == [(1, 1), (2, 1)]


# --- the document selection -----------------------------------------------------------

POLICY, RUNBOOK = "https://docs.example.com/policy/refunds", "https://docs.example.com/runbook"
PAGES = "https://docs.example.com/pages/"
_STORED = (
    "SELECT revision, memory_keys, memory_key_prefixes, source_uris, source_uri_prefixes, "
    "documents_stated, case_ids, case_kinds, required, written_by FROM loom.knowledge_suites "
    "WHERE org = {org:String} AND namespace = {ns:String} AND suite = {suite:String} "
    "ORDER BY revision"
)
# A revision as a build without the document columns writes it: it names none of them.
_OLDER_BUILD = (
    "INSERT INTO loom.knowledge_suites (org, namespace, suite, revision, memory_keys, "
    "memory_key_prefixes, case_ids, case_kinds, cases, written_by) VALUES"
)


def _stored(ch_client: Any, org: str, ns: str, suite: str = "billing") -> list[tuple[Any, ...]]:
    params = {"org": org, "ns": ns, "suite": suite}
    rows = ch_client.query(_STORED, parameters=params).result_rows
    return [tuple(list(v) if isinstance(v, (list, tuple)) else v for v in row) for row in rows]


def test_publish_get_and_list_carry_documents(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a stated selection is not stored as sent (sorted, each once) and
    served by `get` and `list`, when a publish that omits it or a revision an older
    build wrote drops it, or when an address reaches the audit log."""
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    get = {**base, "suite": "billing"}
    stated = _document(
        [_case()], source_uris=[RUNBOOK, POLICY, RUNBOOK], source_uri_prefixes=[PAGES]
    )
    first = _ok(url, admin, "knowledge.suites.publish", {**base, **stated})
    assert (first["written"], first["revision"]) == (True, 1)
    assert "ignored_args" not in first
    actor = "process:maintainer"
    assert _stored(ch_client, org, ns) == [
        (
            1,
            ["billing/refunds"],
            [],
            [POLICY, RUNBOOK],
            [PAGES],
            1,
            ["refund-window"],
            ["expect"],
            0,
            actor,
        )
    ]

    # A publish that omits both fields keeps the selection and stores the defaults.
    cases = [_case(), _case("refund-method", prompt="How is a refund paid?")]
    assert _ok(url, admin, "knowledge.suites.publish", {**base, **_document(cases, 1)})["written"]
    # A revision a build without the columns wrote, as its own insert names them.
    held = _ok(url, admin, "knowledge.suites.get", get)
    document = json.dumps(held["cases"], sort_keys=True, separators=(",", ":"))
    ch_client.command(
        _OLDER_BUILD + " ({org:String}, {ns:String}, 'billing', 3, ['billing/refunds'], [], "
        "['refund-method', 'refund-window'], ['expect', 'expect'], {doc:String}, 'process:old')",
        parameters={"org": org, "ns": ns, "doc": document},
    )
    assert [row[3:6] for row in _stored(ch_client, org, ns)] == [
        ([POLICY, RUNBOOK], [PAGES], 1),
        ([], [], -1),
        ([], [], -1),
    ]
    for revision in (0, 1, 2, 3):
        out = _ok(url, admin, "knowledge.suites.get", {**get, "revision": revision})
        assert (out["source_uris"], out["source_uri_prefixes"]) == ([POLICY, RUNBOOK], [PAGES])
    [listed] = _ok(url, admin, "knowledge.suites.list", base)["suites"]
    assert (listed["revision"], listed["source_uris"], listed["source_uri_prefixes"]) == (
        3,
        [POLICY, RUNBOOK],
        [PAGES],
    )

    # Another suite cannot take the address, and one list sent alone keeps the other.
    other = _document([_case()], suite="policies", memory_keys=[], source_uris=[POLICY])
    refused = _post(url, admin, "knowledge.suites.publish", {**base, **other})
    assert (
        refused.status_code == 409 and "a document address is covered by one suite" in refused.text
    )
    one = _document(cases, 3, source_uris=[RUNBOOK])
    assert _ok(url, admin, "knowledge.suites.publish", {**base, **one})["revision"] == 4
    assert _stored(ch_client, org, ns)[-1][3:6] == ([RUNBOOK], [PAGES], 1)
    assert _ok(url, admin, "knowledge.suites.publish", {**base, **other})["written"]

    # A required suite keeps its document selection.
    required = _document(cases, 4, required=True)
    assert _ok(url, admin, "knowledge.suites.publish", {**base, **required})["revision"] == 5
    assert _stored(ch_client, org, ns)[-1][3:6] == ([], [], -1)
    kept = _ok(url, admin, "knowledge.suites.get", get)
    assert (kept["source_uris"], kept["source_uri_prefixes"]) == ([RUNBOOK], [PAGES])

    def published() -> list[dict[str, Any]] | None:
        rows = _ok(url, admin, "audit.list", {**base, "limit": 100})["rows"]
        mine = [r for r in rows if r["event_type"] == "knowledge.suites.publish"]
        return rows if len(mine) >= 5 else None

    # The transport's row lands after the call answers.
    rows = wait_until(published, description="the publishes' audit rows")
    assert "docs.example.com" not in str(rows)
    subjects = [
        json.loads(r["subject"]) if isinstance(r["subject"], str) else r["subject"]
        for r in rows
        if r["event_type"] == "knowledge.suites.publish"
    ]
    counted = [
        (s["suite"], s["revision"], s.get("source_uris"), s.get("source_uri_prefixes"))
        for s in subjects
        if s["written"]
    ]
    assert sorted(counted, key=lambda c: (c[0], c[1])) == [
        ("billing", 1, 2, 1),
        ("billing", 2, None, None),
        ("billing", 4, 1, None),
        ("billing", 5, None, None),
        ("policies", 1, 1, None),
    ]


async def test_a_document_selection_is_refused_until_every_replica_runs_the_migration(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The publish handler on the store, with the fleet one migration below the document
    columns. Fails when a selection that is not empty writes a row while a replica
    cannot keep it, or when a publish without one waits."""
    from server.core.ch import get_client
    from server.core.errors import OverloadedError
    from server.knowledge.api.models_suites import KnowledgeSuitesPublishInput
    from server.knowledge.app import suites as suites_app

    async def _one_below(ch: Any, migration: int) -> bool:
        return migration < suites_app.DOCUMENTS_MIGRATION

    monkeypatch.setattr(suites_app.machines, "fleet_at", _one_below)
    org, ns = unique_org("suites"), "support"

    def body(expected: int, **fields: Any) -> KnowledgeSuitesPublishInput:
        document = _document([_case()], expected, **fields)
        return KnowledgeSuitesPublishInput(org=org, namespace=ns, **document)

    client = get_client()
    await client.connect()
    try:
        for stated in ({"source_uris": [POLICY]}, {"source_uri_prefixes": [PAGES]}):
            with pytest.raises(OverloadedError) as refused:
                await suites_app.handle_knowledge_suites_publish(body(0, **stated))
            assert refused.value.extra["retry_after_s"] == 30
        assert _stored(ch_client, org, ns) == []
        # No selection, and an empty stated one, are not held.
        first = await suites_app.handle_knowledge_suites_publish(body(0))
        second = await suites_app.handle_knowledge_suites_publish(
            body(1, source_uris=[], memory_keys=["billing/refunds", "billing/fees"])
        )
        assert (first.written, second.written, second.revision) == (True, True, 2)
        assert [row[3:6] for row in _stored(ch_client, org, ns)] == [([], [], -1), ([], [], 1)]

        # Every replica at the migration: the selection is taken.
        monkeypatch.setattr(suites_app.machines, "fleet_at", AsyncMock(return_value=True))
        third = await suites_app.handle_knowledge_suites_publish(body(2, source_uris=[POLICY]))
        assert (third.written, third.revision) == (True, 3)
        assert _stored(ch_client, org, ns)[-1][:6] == (3, ["billing/refunds"], [], [POLICY], [], 1)
    finally:
        await client.disconnect()


def test_a_namespace_erasure_deletes_the_document_selection(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a namespace's erasure leaves a revision that holds an address, or a
    read after it still serves one."""
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "namespace.register", {**base, "owner_email": "maintainer"})
    stated = _document([_case()], memory_keys=[], source_uris=[POLICY], source_uri_prefixes=[PAGES])
    _ok(url, admin, "knowledge.suites.publish", {**base, **stated})
    kept = _document([_case(expectation="Thirty days.")], 1, memory_keys=[])
    _ok(url, admin, "knowledge.suites.publish", {**base, **kept})
    assert [row[3:6] for row in _stored(ch_client, org, ns)] == [
        ([POLICY], [PAGES], 1),
        ([], [], -1),
    ]

    erased = _ok(
        url,
        admin,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased
    steps = {s["step"]: s for s in erased["steps"]}
    assert steps["knowledge_suites.delete"]["rows_affected"] == 2
    assert _stored(ch_client, org, ns) == []
    held = ch_client.query(
        "SELECT count() FROM loom.knowledge_suites WHERE org = {org:String} "
        "AND (has(source_uris, {uri:String}) OR has(source_uri_prefixes, {prefix:String}))",
        parameters={"org": org, "uri": POLICY, "prefix": PAGES},
    ).result_rows
    assert held == [(0,)]
    assert _ok(url, admin, "knowledge.suites.list", base)["suites"] == []
    assert _ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"})["found"] is False


def test_a_writer_and_a_viewer_read_no_document_selection(url: str, mint_test_token: Any) -> None:
    """Fails when a role below admin, a narrowed administrator or an administrator of
    another namespace is served a suite's addresses, or is told one overlaps."""
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    stated = _document([_case()], source_uris=[POLICY], source_uri_prefixes=[PAGES])
    _ok(url, admin, "knowledge.suites.publish", {**base, **stated})
    taking = _document([_case()], suite="other", memory_keys=[], source_uris=[POLICY])
    calls = {
        "knowledge.suites.get": {**base, "suite": "billing"},
        "knowledge.suites.list": base,
        # A publish that would learn, from the overlap refusal, that the address is covered.
        "knowledge.suites.publish": {**base, **taking},
    }
    tokens = {
        "writer": mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent"),
        "viewer": mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader"),
        "narrowed": mint_test_token(
            org=org,
            namespaces=[ns],
            roles=["admin"],
            subject="maintainer",
            read_scope="own_user",
            read_user_id="u-1",
        ),
        "elsewhere": mint_test_token(org=org, namespaces=["other"], roles=["admin"], subject="x"),
    }
    for who, token in tokens.items():
        for op, body in calls.items():
            r = _post(url, token, op, body)
            assert r.status_code == 403, (who, op, r.status_code, r.text[:200])
            assert "pages/" not in r.text and "overlaps" not in r.text, (who, op)
    # Another namespace of the org holds its own space of addresses.
    elsewhere = {"org": org, "namespace": "other"}
    theirs = _ok(url, tokens["elsewhere"], "knowledge.suites.publish", {**elsewhere, **stated})
    assert theirs["written"] is True
    assert _ok(url, tokens["elsewhere"], "knowledge.suites.list", elsewhere)["suites"][0][
        "source_uris"
    ] == [POLICY]


def test_two_suites_racing_for_one_address_cover_it_once(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Eight publishes at once, four of each of two new suites that state one address:
    inside the publish bucket's burst of ten. Fails when both suites hold the address,
    or a revision number is written twice."""
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    names = ("left", "right")

    def publish(n: int) -> httpx.Response:
        body = _document([_case()], suite=names[n % 2], memory_keys=[], source_uris=[POLICY])
        # A publish that waited out the claim (503) is sent again after the time it names.
        deadline = time.monotonic() + 120
        while True:
            r = _post(url, admin, "knowledge.suites.publish", {**base, **body})
            if r.status_code != 503 or time.monotonic() > deadline:
                return r
            time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(publish, range(8)))

    codes = {name: [r.status_code for r in answers[n::2]] for n, name in enumerate(names)}
    [winner] = [name for name in names if codes[name] == [200] * 4]
    [loser] = [name for name in names if name != winner]
    assert codes[loser] == [409] * 4, [r.text[:200] for r in answers]
    for r in answers[names.index(loser) :: 2]:
        assert f"overlaps suite {winner!r}" in r.text
    outcomes = [r.json() for r in answers[names.index(winner) :: 2]]
    # One publish wrote revision 1; the same document sent again is that revision.
    assert sorted(o["written"] for o in outcomes) == [False, False, False, True], outcomes
    assert all((o["revision"], o["conflict"]) == (1, False) for o in outcomes), outcomes
    assert _rows(ch_client, org, ns, winner) == [(1, 1)]
    assert _rows(ch_client, org, ns, loser) == []
    [listed] = _ok(url, admin, "knowledge.suites.list", base)["suites"]
    assert (listed["suite"], listed["source_uris"]) == (winner, [POLICY])


def test_a_publish_at_the_selection_caps_stays_inside_its_budget(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A suite of 200 keys, 50 key prefixes, 200 addresses and 50 address prefixes
    beside 20 other suites. Fails when the median of five publishes, reads or listings
    is over the op's budget."""
    from server.settings import settings
    from server.settings.catalog import OP_BUDGETS_P99_MS

    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    document = json.dumps([{**_case(), "withdrawn": "", "origin": []}])
    others = [
        [
            org,
            ns,
            f"other-{n:02d}",
            1,
            [f"other/{n:02d}/key-{k:03d}" for k in range(100)],
            [f"other/{n:02d}/prefix-{k:02d}/" for k in range(25)],
            [f"https://other.example.com/{n:02d}/page-{k:03d}" for k in range(100)],
            [f"https://other.example.com/{n:02d}/tree-{k:02d}/" for k in range(25)],
            1,
            ["refund-window"],
            ["expect"],
            document,
            "process:seed",
        ]
        for n in range(20)
    ]
    ch_client.insert(
        "loom.knowledge_suites",
        others,
        column_names=[
            "org",
            "namespace",
            "suite",
            "revision",
            "memory_keys",
            "memory_key_prefixes",
            "source_uris",
            "source_uri_prefixes",
            "documents_stated",
            "case_ids",
            "case_kinds",
            "cases",
            "written_by",
        ],
    )
    caps = {
        "memory_keys": [f"billing/key-{k:03d}" for k in range(200)],
        "memory_key_prefixes": [f"billing/prefix-{k:02d}/" for k in range(50)],
        "source_uris": [f"https://docs.example.com/page-{k:03d}" for k in range(200)],
        "source_uri_prefixes": [f"https://docs.example.com/tree-{k:02d}/" for k in range(50)],
    }

    def timed(op: str, body: dict[str, Any]) -> tuple[float, dict[str, Any]]:
        started = time.perf_counter()
        r = past_rate_limit_sync(lambda: _post(url, admin, op, body))
        took = (time.perf_counter() - started) * 1000
        assert r.status_code == 200, (op, r.status_code, r.text[:300])
        return took, dict(r.json())

    took: dict[str, list[float]] = {"publish": [], "get": [], "list": []}
    for revision in range(5):
        body = _document([_case(expectation=f"Answer {revision}.")], revision, **caps)
        ms, out = timed("knowledge.suites.publish", {**base, **body})
        assert (out["written"], out["revision"]) == (True, revision + 1)
        took["publish"].append(ms)
        ms, got = timed("knowledge.suites.get", {**base, "suite": "billing"})
        assert [len(got[name]) for name in caps] == [200, 50, 200, 50]
        took["get"].append(ms)
        ms, listed = timed("knowledge.suites.list", base)
        assert len(listed["suites"]) == 21
        took["list"].append(ms)
    for name, samples in took.items():
        budget = OP_BUDGETS_P99_MS[f"knowledge.suites.{name}"] * settings.latency_budget_multiplier
        assert statistics.median(samples) <= budget, (name, sorted(samples), budget)


# --- evidence pins -------------------------------------------------------------------


def _drifted(url: str, admin: str, base: dict[str, str], want: list[str]) -> dict[str, Any]:
    """The suite's current revision once `get` answers `want` as its drifted cases: a
    write reaches the item reads after it answers."""

    def read() -> dict[str, Any] | None:
        got = _ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"})
        return got if got["drifted"] == want else None

    return wait_until(read, max_wait=15, description=f"drifted to read {want}")


def test_a_memory_pin_drifts_when_the_key_changes_until_a_publish_pins_it_again(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a pin is stored without the item's version and digest, when a changed
    or deleted key does not drift the case, when a drifted outcome still counts, when a
    republish of what `get` served clears the drift without pinning again, or when a
    re-pin of a deleted key is stored."""
    org, ns = unique_org("suite-pins"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer-bot")
    base = {"org": org, "namespace": ns}
    key = "policy/refund-window"
    wrote = {**base, "agent": "bot", "memory_key": key}
    first = _ok(url, writer, "memory.set", {**wrote, "value": "Refunds within thirty days."})
    pin = {"kind": "memory_version", "key": key}
    published = _ok(
        url, admin, "knowledge.suites.publish", {**base, **_document([_case(pins=[pin])])}
    )
    assert (published["written"], published["revision"]) == (True, 1)
    read = _drifted(url, admin, base, [])
    assert read["cases"][0]["pins"] == [
        {
            "kind": "memory_version",
            "namespace": "",
            "key": key,
            "path": "",
            "revision": str(first["version"]),
            "digest": first["content_sha256"],
        }
    ]

    _ok(url, writer, "memory.set", {**wrote, "value": "Refunds within fourteen days."})
    read = _drifted(url, admin, base, ["refund-window"])
    # A passing outcome of a drifted case is no evidence.
    sha = "ab" * 32
    outcomes = [{"case_id": "refund-window", "candidate": "pass"}]
    target = {"memory_key": "billing/refunds", "content_sha256": sha}
    sent = _ok(
        url,
        admin,
        "knowledge.suites.submit_results",
        {
            **base,
            **target,
            "suite": "billing",
            "revision": 1,
            "outcomes": outcomes,
            "config": {"model": "scripted"},
        },
    )
    results = _ok(url, admin, "knowledge.suites.results", {**base, **target})
    counts = ("state", "passed", "failed", "unavailable", "drifted")
    # the submit answers what the results read: a job that gates on it agrees
    assert [sent[name] for name in counts] == ["missing", 0, 0, 0, 1]
    assert [results[name] for name in counts] == ["missing", 0, 0, 0, 1]
    assert [(c["case_id"], c["drifted"]) for c in results["cases"]] == [("refund-window", True)]

    # What `get` served keeps the stored pin: nothing is written and the case stays drifted.
    file = {
        "suite": "billing",
        "expected_revision": 1,
        "memory_keys": read["memory_keys"],
        "memory_key_prefixes": read["memory_key_prefixes"],
        "cases": read["cases"],
    }
    again = _ok(url, admin, "knowledge.suites.publish", {**base, **file})
    assert (again["written"], again["revision"]) == (False, 1)
    # An empty revision pins the current version.
    file["cases"] = [
        {**case, "pins": [{**p, "revision": "", "digest": ""} for p in case["pins"]]}
        for case in read["cases"]
    ]
    repinned = _ok(url, admin, "knowledge.suites.publish", {**base, **file})
    assert (repinned["written"], repinned["revision"]) == (True, 2)
    assert _drifted(url, admin, base, [])["revision"] == 2
    assert _rows(ch_client, org, ns) == [(1, 1), (2, 1)]

    # A deleted key drifts the case as a changed one does. A re-pin cannot clear it: the
    # key is gone, so the publish names the pin, and one without the pin clears it.
    _ok(url, writer, "memory.delete", wrote)
    _drifted(url, admin, base, ["refund-window"])
    file["expected_revision"] = 2
    r = _post(url, admin, "knowledge.suites.publish", {**base, **file})
    assert r.status_code == 422, r.text[:300]
    assert (r.json()["detail"]["reason"], r.json()["detail"]["field"]) == (
        "pin_not_found",
        "pins[0].key",
    )
    file["cases"] = [{**case, "pins": []} for case in file["cases"]]
    assert _ok(url, admin, "knowledge.suites.publish", {**base, **file})["revision"] == 3
    assert _drifted(url, admin, base, [])["revision"] == 3


def test_a_document_pin_drifts_when_the_document_is_rewritten(
    url: str, mint_test_token: Any
) -> None:
    org, ns = unique_org("suite-pins"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer-bot")
    base = {"org": org, "namespace": ns}
    address = "https://docs.example.com/policies/refunds"
    page = {**base, "source_uri": address}
    _ok(url, writer, "knowledge.upsert", {**page, "content": "Refunds within thirty days."})
    pin = {"kind": "document_revision", "key": address}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case(pins=[pin])])})
    (stored,) = _drifted(url, admin, base, [])["cases"][0]["pins"]
    assert stored["revision"] and len(stored["digest"]) == 64
    _ok(url, writer, "knowledge.upsert", {**page, "content": "Refunds within fourteen days."})
    _drifted(url, admin, base, ["refund-window"])


def test_a_pin_of_another_namespace_or_of_no_item_is_refused_alike(
    url: str, mint_test_token: Any
) -> None:
    """Fails when a refusal tells a key another namespace holds, or a key the suite's
    namespace holds only for a user, from a key nobody holds, or names the other
    namespace."""
    org, ns, other = unique_org("suite-pins"), "support", "finance-desk"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    elsewhere = mint_test_token(org=org, namespaces=[other], roles=["writer"], subject="writer-bot")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer-bot")
    key, users_key = "policy/payroll-dates", "policy/my-refund-window"
    held = {"org": org, "namespace": other, "agent": "bot", "memory_key": key}
    _ok(url, elsewhere, "memory.set", {**held, "value": "Payroll runs on the 25th."})
    base = {"org": org, "namespace": ns}
    users = {**base, "agent": "bot", "user_id": "u-7", "memory_key": users_key}
    _ok(url, writer, "memory.set", {**users, "value": "My refund window is sixty days."})

    def refused(pin: dict[str, str]) -> dict[str, Any]:
        r = _post(
            url, admin, "knowledge.suites.publish", {**base, **_document([_case(pins=[pin])])}
        )
        assert r.status_code == 422, r.text[:300]
        detail: dict[str, Any] = r.json()["detail"]
        return detail

    outside = refused({"kind": "memory_version", "namespace": other, "key": key})
    assert (outside["reason"], outside["field"]) == ("pin_outside_namespace", "pins[0].namespace")
    assert other not in json.dumps(outside)
    held_there = refused({"kind": "memory_version", "key": key})
    nowhere = refused({"kind": "memory_version", "key": "policy/no-such-key"})
    assert held_there == nowhere
    assert refused({"kind": "memory_version", "key": users_key}) == nowhere
    assert (nowhere["reason"], nowhere["field"], nowhere["case_id"]) == (
        "pin_not_found",
        "pins[0].key",
        "refund-window",
    )
    assert _ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"})["found"] is False
    # A writer may not publish, pins or not.
    body = {**base, **_document([_case(pins=[{"kind": "memory_version", "key": key}])])}
    assert _post(url, writer, "knowledge.suites.publish", body).status_code == 403
