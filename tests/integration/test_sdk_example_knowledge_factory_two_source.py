"""`knowledge_factory.py run --case two-source` against a live server, with the three
tokens of the default case: the result document, the reader's reach through its grants
alone, the two replies and their receipts, a source that did not deliver, and the
cleanup of the collections the run created.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration._eventually import acl_change_adopted_async, eventually
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration.test_sdk_example_knowledge_factory import (
    OWN,
    TEAM,
    Setup,
    token,
)
from tests.knowledge_factory_example import EXPECTED, comparable, load_example

pytestmark = pytest.mark.slow

CASE = "two-source"
UNAVAILABLE = "--source-unavailable"
REPORT, WIDER = 2, 3
RUN_HEADER = "X-Loom-Run-Id"
# How long `post` sends a call again while the server answers that it is busy.
BUSY_S = 60.0


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def case(example: ModuleType) -> dict[str, Any]:
    """The fixture's case, as the run loads it."""
    module = example.sibling(example.CASES[CASE].module)
    return dict(module.load_case(module.CASE_FOLDER))


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory-two-source")


@pytest_asyncio.fixture(scope="module")
async def first_run(
    example: ModuleType, control_plane_url: str, results: Path
) -> tuple[Setup, list[str]]:
    """A whole run whose collections stay, for the reads, and what it printed."""
    made = Setup(control_plane_url, results / "first.json", case=CASE)
    printed = io.StringIO()
    with contextlib.redirect_stderr(printed):
        await made.run(example)
    return made, printed.getvalue().splitlines()


@pytest.fixture(scope="module")
def first(first_run: tuple[Setup, list[str]]) -> Setup:
    return first_run[0]


@pytest_asyncio.fixture(scope="module")
async def second(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run in another org, which the cleanup test then removes."""
    return await Setup(control_plane_url, results / "second.json", case=CASE).run(example)


async def post(made: Setup, op: str, run_id: str = "", /, **body: Any) -> dict[str, Any]:
    """One op with the reader's token in the team namespace, labelled with `run_id`
    when one is given, which must succeed. A refusal for the pace of the calls is
    waited out, and so is a 503 that says the call did nothing and may be sent again,
    for up to `BUSY_S`: these tests are about what a call returns."""
    identity = {"org": made.org, "namespace": made.team, "agent": "kf-reporter"}
    headers = {"Authorization": f"Bearer {made.keys['reporter']}"}
    headers.update({RUN_HEADER: run_id} if run_id else {})

    async def once() -> httpx.Response:
        async with httpx.AsyncClient(base_url=made.base, timeout=120, headers=headers) as client:
            return await client.post(f"/v1/{op}", json={**identity, **body})

    loop = asyncio.get_running_loop()
    end = loop.time() + BUSY_S
    while True:
        got = await past_rate_limit(once)
        detail = got.json().get("detail") if got.status_code == 503 else None
        if not isinstance(detail, dict) or loop.time() >= end:
            break
        if detail.get("retryable") is not True or detail.get("outcome_unknown") is not False:
            break
        await asyncio.sleep(float(detail.get("retry_after_s") or 1))
    assert got.status_code == 200, f"{op}: {got.status_code} {got.text}"
    return dict(got.json())


def documents(got: dict[str, Any]) -> dict[tuple[str, str], list[str]]:
    """The documents a `run.reliance` answer lists: the versions of each, by its
    collection and source URI. An answer that is cut, or lists one twice, fails."""
    assert got["found"] is True and got["truncated"] is False and "ignored_args" not in got
    items = [item for item in got["items"] if item["kind"] == "document"]
    listed = {
        (item["namespace"], item["key"]): [v for r in item["revisions"] for v in r["versions"]]
        for item in items
    }
    assert len(listed) == len(items)
    return listed


async def relied(made: Setup, run_id: str, names: list[str], count: int) -> dict[str, Any]:
    """The reader's `run.reliance` of `run_id` over the collections `names`, once it
    lists `count` documents: a receipt is written after its search answered."""

    async def read() -> dict[str, Any] | None:
        got = await post(made, "run.reliance", run_id=run_id, namespaces=names)
        listed = sum(1 for item in got["items"] if item["kind"] == "document")
        return got if listed >= count else None

    got = await eventually(read, max_wait=30.0, description=f"{count} documents of {run_id}")
    assert got is not None
    return got


def uris(case: dict[str, Any]) -> list[str]:
    return [collection["documents"][0]["source_uri"] for collection in case["collections"]]


async def test_the_two_source_case_passes_against_a_live_server(
    example: ModuleType, case: dict[str, Any], first_run: tuple[Setup, list[str]]
) -> None:
    first, said = first_run
    result = first.result
    assert first.code == 0, [check for check in result["checks"] if not check["passed"]]
    expected = json.loads((example.FIXTURE / EXPECTED[CASE]).read_text())
    assert comparable(result, CASE) == expected["result"]
    assert result["qualified"] is None and result["case"] == CASE
    run_id = result["run"]["id"]
    names = [collection["name"] for collection in case["collections"]]
    assert result["run"]["collections"] == [f"col-kf-{run_id}-{name}" for name in names]
    sources = result["stages"][1]["sources"]
    assert [source["namespace"] for source in sources] == result["run"]["collections"]
    # The run printed the two cited parts and what it found of the third collection.
    at = said.index("setup: passed")
    assert said[at + 1 : at + 5] == [
        "  definition: cited",
        "  threshold: cited",
        "  hr-private: 0 hits, 0 receipts",
        "report_run: passed",
    ]
    assert said[-1] == "case two-source: passed; qualified is read from a default run"

    # Each cited part names the revision the reader's own read of the document gave,
    # and the run's receipts list that revision under the document's collection.
    report = result["stages"][REPORT]
    revisions = {source["name"]: source["revision"] for source in sources}
    assert [part["revision"] for part in report["parts"]] == [revisions[n] for n in names[:2]]
    got = await relied(first, report["run_id"], result["run"]["collections"], 2)
    assert documents(got) == {
        (source["namespace"], uri): [str(source["revision"])]
        for source, uri in zip(sources[:2], uris(case), strict=False)
    }
    # The report is the run's final response, in the team namespace.
    closed = (await post(first, "run.get", run_id=report["run_id"]))["run"]
    assert (closed["status"], closed["session_id"]) == (
        "completed",
        f"kf-{run_id}-two-source-report",
    )
    said_parts = json.loads(closed["final_response"])["parts"]
    assert [(part["part"], part["state"]) for part in said_parts] == [
        ("definition", "cited"),
        ("threshold", "cited"),
    ]
    assert [part["collection"] for part in said_parts] == result["run"]["collections"][:2]

    # The third collection is outside the first question's audience, and the requester
    # reads its document.
    third, held = sources[2], case["collections"][2]
    assert third["name"] == held["name"] not in case["questions"][0]["audience"]
    named = {"namespace": third["namespace"], "source_uri": held["documents"][0]["source_uri"]}
    got = await first.call("reporter", "knowledge.get", **named)
    assert (got["found"], got["doc_id"]) == (True, third["doc_id"])
    assert got["content"] == held["documents"][0]["text"]

    # The reader reaches a collection through its grant alone: its token names none,
    # and the curator, whose token is as flat and holds no grant, is refused.
    grants = (await first.call("reviewer", "grants.list", namespace=third["namespace"]))["rows"]
    held_by = {(grant["subject"], grant["role"]) for grant in grants}
    assert held_by == {("kf-reviewer", "admin"), ("sa:kf-reporter", "viewer")}
    refused = await first.send("curator", "knowledge.get", **named)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT")
    # Every collection the reader lists is one of the run's, with the role its grant gives.
    listed = (await first.call("reporter", "collection.list"))["collections"]
    roles = {entry["namespace"]: entry["role"] for entry in listed if not entry["personal"]}
    assert roles == dict.fromkeys(result["run"]["collections"], "viewer")


async def test_two_orgs_give_the_same_two_source_result(first: Setup, second: Setup) -> None:
    assert (first.code, second.code) == (0, 0)
    assert first.org != second.org and first.result["run"]["id"] != second.result["run"]["id"]
    assert not set(first.result["run"]["collections"]) & set(second.result["run"]["collections"])
    assert comparable(first.result, CASE) == comparable(second.result, CASE)


async def test_the_wider_reply_against_a_live_server(
    example: ModuleType, case: dict[str, Any], first_run: tuple[Setup, list[str]]
) -> None:
    first, said = first_run
    result = first.result
    expected = json.loads((example.FIXTURE / EXPECTED[CASE]).read_text())
    assert comparable(result, CASE) == expected["result"]
    wider, sources = result["stages"][WIDER], result["stages"][1]["sources"]
    assert wider["status"] == "passed" and wider["first_reply_unchanged"] is True
    assert wider["third_collection"] == {"citations": 1, "receipts": 1}
    at = said.index("report_run: passed")
    assert said[at + 1 : at + 6] == [
        "  definition: cited",
        "  threshold: cited",
        "  staffing: cited",
        "  hr-private: 1 citation, 1 receipt",
        "wider_reply: passed",
    ]
    # The wider run's receipts list the three documents, the third collection's under
    # the third collection at the revision its own read gave.
    names = result["run"]["collections"]
    got = await relied(first, wider["run_id"], names, 3)
    assert documents(got) == {
        (source["namespace"], uri): [str(source["revision"])]
        for source, uri in zip(sources, uris(case), strict=True)
    }
    # The same reader with the same grants: the first run still lists its two documents
    # and nothing under the third collection, after the wider reply and the repeat.
    again = await relied(first, result["stages"][REPORT]["run_id"], names, 2)
    assert set(documents(again)) == {
        (s["namespace"], u) for s, u in zip(sources[:2], uris(case), strict=False)
    }
    assert not [item for item in again["items"] if item["namespace"] == names[2]]


@pytest.mark.parametrize("missing", ["metrics-glossary", "reporting-procedures"])
async def test_the_two_source_case_with_one_source_missing_against_a_live_server(
    example: ModuleType, control_plane_url: str, results: Path, missing: str
) -> None:
    path = results / f"missing-{missing}.json"
    made = Setup(control_plane_url, path, case=CASE, options=(UNAVAILABLE, missing))
    await made.run(example)
    result = made.result
    assert made.code == 0, [check for check in result["checks"] if not check["passed"]]
    expected = json.loads(
        (example.FIXTURE / "two-source/expected-source-unavailable.json").read_text()
    )
    assert comparable(result, CASE) == expected[missing]
    # The collection exists, the reader lists it, and it holds nothing to find.
    empty = next(s for s in result["stages"][1]["sources"] if s["name"] == missing)
    assert (empty["delivered"], empty["doc_id"], empty["revision"]) == (False, None, None)
    listed = (await made.call("reporter", "collection.list"))["collections"]
    assert empty["namespace"] in {entry["namespace"] for entry in listed}
    alone = {"namespace": empty["namespace"], "namespace_scope": "this", "rerank": "none"}
    found = await made.call("reporter", "knowledge.search", query="active account", **alone)
    assert found["results"] == []
    lacking = "definition" if missing == "metrics-glossary" else "threshold"
    for index in (REPORT, WIDER):
        states = {part["part"]: part["state"] for part in result["stages"][index]["parts"]}
        assert states.pop(lacking) == "no_evidence" and set(states.values()) == {"cited"}

    # The cleanup deletes the empty collection with the others.
    code, record = await made.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    deleted = [entry for entry in record["erasures"] if entry.get("kind") == "collection"]
    assert [entry["namespace"] for entry in deleted] == result["run"]["collections"]
    after = (await made.call("reviewer", "collection.list", limit=10_000))["collections"]
    assert not {entry["namespace"] for entry in after} & set(result["run"]["collections"])


async def test_cleanup_after_two_source_leaves_nothing(
    example: ModuleType, case: dict[str, Any], second: Setup
) -> None:
    assert second.code == 0, [check for check in second.result["checks"] if not check["passed"]]
    names = second.result["run"]["collections"]
    sources = second.result["stages"][1]["sources"]
    code, record = await second.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    deleted = [entry for entry in record["erasures"] if entry.get("kind") == "collection"]
    assert [entry["namespace"] for entry in deleted] == names
    # The example's tokens do not read a collection's erasure: its residue stays unread.
    assert all((e["status"], e["residue_count"]) == ("completed", None) for e in deleted)
    erased = [entry for entry in record["erasures"] if "kind" not in entry]
    assert [entry["namespace"] for entry in erased] == [TEAM, OWN]
    assert all((e["status"], e["residue_count"]) == ("completed", 0) for e in erased)

    # The reviewer's list holds none of the run's names, and neither does the reader's.
    for role in ("reviewer", "reporter"):
        listed = (await second.call(role, "collection.list", limit=10_000))["collections"]
        assert not {entry["namespace"] for entry in listed} & set(names), role
    # An org administrator reads each collection's erasure: completed, with no residue.
    admin = token(second.org, "kf-org-admin", [TEAM], "org_admin", human=True)
    second.keys["org_admin"] = admin
    for entry in deleted:
        status = await second.call("org_admin", "erasure.status", erasure_id=entry["erasure_id"])
        # The scope of a collection's erasure names the collection among its namespaces.
        assert status["found"] is True and entry["namespace"] in status["scope_value"]
        assert (status["status"], status["residue_count"]) == ("completed", 0)
    # A deleted collection is reached by nobody: its creator's grant went with it.
    for source, held in zip(sources, case["collections"], strict=True):
        named = {"namespace": source["namespace"], "source_uri": held["documents"][0]["source_uri"]}
        for role in ("reviewer", "reporter"):
            gone = await second.send(role, "knowledge.get", **named)
            assert (gone.status_code, gone.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT")
    # The two runs of the replies went with the team namespace.
    for index in (REPORT, WIDER):
        run_id = second.result["stages"][index]["run_id"]
        assert (await second.call("reviewer", "run.get", run_id=run_id))["found"] is False
    # No collection of the org carries the run's marker.
    every = (await second.call("org_admin", "collection.list", limit=10_000))["collections"]
    marker = second.result["run"]["marker"]
    assert not [entry["namespace"] for entry in every if marker in entry["description"]]

    remains = record["remains"]
    assert any(
        all(name in line for name in names) and "never used again" in line for line in remains
    )
    assert all(entry["erasure_id"] in remains[-1] for entry in record["erasures"])
    # A second cleanup sends no delete, and a deleted name is never created again.
    again, after = await second.cleanup(example)
    assert (again, after["erasures"]) == (0, record["erasures"])
    taken = await second.send("reviewer", "collection.create", namespace=names[0])
    assert (taken.status_code, taken.json()["detail"]["code"]) == (409, "COLLECTION_NAME_TAKEN")


# ---- stress ------------------------------------------------------------------------------


async def test_eight_two_source_runs_at_once_each_list_their_own_two_revisions(
    example: ModuleType,
    case: dict[str, Any],
    control_plane_url: str,
    results: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A `collection.create` holds the org's collection tree and a second one waits for
    # it for ten seconds, then answers 503 GRANT_BUSY. The example sends a call once,
    # so the eight commands send their creates one after another. Every other call of
    # a command runs beside the other seven's.
    send, creating = example.Factory.send, asyncio.Lock()

    async def queued(self: Any, role: str, op: str, /, **fields: Any) -> Any:
        if op != "collection.create":
            return await send(self, role, op, **fields)
        async with creating:
            return await send(self, role, op, **fields)

    monkeypatch.setattr(example.Factory, "send", queued)
    # Eight commands of the case in one org, each with its own two namespaces and its
    # own tokens. The reader is one subject: it may read the collections of all eight.
    org = unique_org("kf")
    made = [
        Setup(
            control_plane_url,
            results / f"at-once-{number}.json",
            org=org,
            case=CASE,
            team=f"{TEAM}-{number}",
            own=f"{OWN}-{number}",
        )
        for number in range(8)
    ]
    await asyncio.gather(*(one.run(example) for one in made))
    failed = {
        one.path.name: [check for check in one.result["checks"] if not check["passed"]]
        for one in made
        if one.code != 0
    }
    assert [one.code for one in made] == [0] * 8, failed
    every = [name for one in made for name in one.result["run"]["collections"]]
    assert len(set(every)) == 8 * len(case["collections"])
    for number, one in enumerate(made):
        own, sources = one.result["run"]["collections"], one.result["stages"][1]["sources"]
        # The first reply's receipts, read over the collections of all eight runs: the
        # run's own two documents, each once at the revision of its own collection.
        got = await relied(one, one.result["stages"][REPORT]["run_id"], every, 2)
        assert documents(got) == {
            (source["namespace"], uri): [str(source["revision"])]
            for source, uri in zip(sources[:2], uris(case), strict=False)
        }, number
        # No receipt is filed under a collection of a run beside it.
        assert {item["namespace"] for item in got["items"]} <= {one.team, *own}, number


async def test_eight_searches_at_once_each_file_their_receipts_under_their_own_run(
    case: dict[str, Any], first: Setup
) -> None:
    names = first.result["run"]["collections"]
    sources = first.result["stages"][1]["sources"]
    revisions = {
        (source["namespace"], uri): [str(source["revision"])]
        for source, uri in zip(sources, uris(case), strict=True)
    }
    asked, wider = case["questions"][:2]
    shape = {"namespace_scope": "this", "top_k": 5, "rerank": "none"}
    # Each run searches two of the three collections, and a run beside it another two:
    # a receipt filed under the wrong run names a collection its run never searched.
    plans = []
    for number in range(8):
        pair = [names[index] for index in ((0, 1), (0, 2), (1, 2))[number % 3]]
        question = asked if number % 3 == 0 else wider
        session = f"kf-at-once-{number}"
        opened = await post(first, "run.begin", goal=question["text"], session_id=session)
        plans.append((str(opened["run_id"]), pair, question["text"]))
    assert len({run_id for run_id, _, _ in plans}) == 8
    found = await asyncio.gather(
        *(
            post(
                first,
                "knowledge.search",
                run_id,
                namespace=pair[0],
                namespaces=pair[1:],
                query=text,
                **shape,
            )
            for run_id, pair, text in plans
        )
    )
    for number, ((run_id, pair, _), answer) in enumerate(zip(plans, found, strict=True)):
        served = {(hit["namespace"], hit["source_uri"]) for hit in answer["results"]}
        assert {at[0] for at in served} == set(pair), number
        # The server's own answer for the run: the two documents it was served, each
        # once at the revision of its collection, and nothing of the third collection,
        # which the runs beside it searched at the same time.
        got = await relied(first, run_id, names, 2)
        assert documents(got) == {at: revisions[at] for at in served}, number
        assert {item["namespace"] for item in got["items"]} <= set(pair), number


async def test_the_two_replies_asked_at_once_keep_their_citations_apart(
    case: dict[str, Any], first: Setup
) -> None:
    names = first.result["run"]["collections"]
    asked, wider = case["questions"][:2]
    shape = {"namespace_scope": "this", "top_k": 5, "rerank": "none"}

    async def pair(number: int) -> None:
        opened = [
            await post(
                first, "run.begin", goal=question["text"], session_id=f"kf-pair-{number}-{i}"
            )
            for i, question in enumerate((asked, wider))
        ]
        narrow, wide = (str(run["run_id"]) for run in opened)
        two, three = await asyncio.gather(
            post(
                first,
                "knowledge.search",
                narrow,
                namespace=names[0],
                namespaces=names[1:2],
                query=asked["text"],
                **shape,
            ),
            post(
                first,
                "knowledge.search",
                wide,
                namespace=names[0],
                namespaces=names[1:],
                query=wider["text"],
                **shape,
            ),
        )
        # The first reply holds a passage of each collection of its audience and none
        # of the third, which the search beside it reads at the same time.
        assert {hit["namespace"] for hit in two["results"]} == set(names[:2]), number
        assert {hit["namespace"] for hit in three["results"]} == set(names), number
        for run_id in (narrow, wide):
            closing = {"run_id": run_id, "status": "completed", "outcome": "none"}
            await post(first, "run.complete", **closing)
        got = await relied(first, narrow, names, 2)
        assert {at[0] for at in documents(got)} == set(names[:2]), number
        assert not [item for item in got["items"] if item["namespace"] == names[2]], number
        beside = await relied(first, wide, names, 3)
        assert {at[0] for at in documents(beside)} == set(names), number

    for number in range(20):
        await pair(number)


async def test_a_grant_written_while_the_search_runs_changes_no_first_reply(
    example: ModuleType, case: dict[str, Any], first: Setup
) -> None:
    names = first.result["run"]["collections"]
    asked = case["questions"][0]
    module = example.sibling(example.CASES[CASE].module)
    sources = {
        source["name"]: {**source, "document": collection["documents"][0]}
        for source, collection in zip(
            first.result["stages"][1]["sources"], case["collections"], strict=True
        )
    }
    recorded = first.result["stages"][REPORT]["parts"]
    # A fourth collection that no question names, created and deleted here by its name.
    unrelated = f"col-kf-{first.result['run']['id']}-unrelated"
    await first.call("reviewer", "collection.create", namespace=unrelated)
    # The reviewer is its admin on every server process within one watermark poll of the
    # create, and any of them may take a grant below.
    await acl_change_adopted_async()
    searching = True
    written = 0

    async def grants() -> None:
        nonlocal written
        while searching:
            grant = {"namespace": unrelated, "subject": f"sa:kf-other-{written % 4}"}
            got = await past_rate_limit(
                lambda grant=grant: first.send("reviewer", "grants.create", role="viewer", **grant)
            )
            assert got.status_code == 200, got.text
            written += 1

    writer = asyncio.create_task(grants())
    number = 0
    try:
        # Twenty searches, and as many more as two grants take to be written beside them.
        while (number < 20 or written < 2) and not writer.done():
            found = await post(
                first,
                "knowledge.search",
                namespace=names[0],
                namespaces=names[1:2],
                query=asked["text"],
                **module.SEARCH,
            )
            # A refused search fails in `post`; a reply that changed fails here.
            assert module.cite(asked, found["results"], sources) == recorded, number
            assert {hit["namespace"] for hit in found["results"]} == set(names[:2]), number
            number += 1
    finally:
        searching = False
        await writer
        deleted = await first.call("reviewer", "collection.delete", namespace=unrelated)
        assert deleted["deleted"] is True
    # The grants were written while the searches ran, not before or after them.
    assert written >= 2
