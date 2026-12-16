"""Unit tests of the two-source reporting case of the knowledge factory example: the
committed fixture, the loader that refuses a fixture whose questions cannot be answered
from their audience, and `run --case two-source` with its two replies, its flag and its
cleanup on a scripted server. No ClickHouse and no server."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import EXPECTED, comparable, load_example
from tests.knowledge_factory_scripted import (
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    OWN,
    RANK,
    READS,
    REPORTER,
    REVIEWER,
    TEAM,
    ScriptedLoom,
    arguments,
    checks,
    cleanup,
    coded,
    follow_stages,
    garbled,
    lost,
    misses,
    not_routed,
    patched_example,
    read,
    refusal,
    run,
    scripted_server,
    stage,
    tokens,
    tool_result,
)

GLOSSARY, PROCEDURES, PRIVATE = "metrics-glossary", "reporting-procedures", "hr-private"
NAMES = (GLOSSARY, PROCEDURES, PRIVATE)
CASE = "two-source"
MODULE = "knowledge_factory_two_source.py"
Change = Callable[[dict[str, Any], Path], None]
Holder = Callable[[dict[str, Any]], dict[str, Any]]


@pytest.fixture
def two_source() -> ModuleType:
    return load_example(MODULE)


def changed(two_source: ModuleType, tmp_path: Path, change: Change) -> Path:
    """The folder of a copy of the committed fixture with `change` applied."""
    folder = tmp_path / "two-source"
    shutil.copytree(two_source.CASE_FOLDER, folder)
    case = json.loads((folder / "case.json").read_text())
    change(case, folder)
    (folder / "case.json").write_text(json.dumps(case))
    return folder


def refused(two_source: ModuleType, tmp_path: Path, change: Change, named: str) -> None:
    """The fixture with `change` applied does not load, and the message holds `named`."""
    with pytest.raises(two_source.CaseError, match=re.escape(named)):
        two_source.load_case(changed(two_source, tmp_path, change))


def document(case: dict[str, Any], collection: int) -> dict[str, Any]:
    found: dict[str, Any] = case["collections"][collection]["documents"][0]
    return found


def requires(case: dict[str, Any], question: int = 0, part: int = 0) -> dict[str, Any]:
    found: dict[str, Any] = case["questions"][question]["parts"][part]["requires"]
    return found


def test_the_case_fixture_loads_and_names_its_required_citations(two_source: ModuleType) -> None:
    case = two_source.load_case(two_source.CASE_FOLDER)
    assert [c["name"] for c in case["collections"]] == [GLOSSARY, PROCEDURES, PRIVATE]
    documents = {d["id"]: (c["name"], d) for c in case["collections"] for d in c["documents"]}
    assert len(documents) == 3
    for _, held in documents.values():
        assert set(held) == {"id", "source_uri", "title", "file", "text"}
        assert held["text"] == (two_source.CASE_FOLDER / held["file"]).read_text()
        assert len(held["text"]) <= 2000
    files = ["case.json", "expected.json", "expected-source-unavailable.json"]
    files += ["expected-revoked-access.json", *(held["file"] for _, held in documents.values())]
    assert sorted(f"two-source/{name}" for name in files) == sorted(two_source.FIXTURE_FILES)

    first, wider = case["questions"]
    assert (first["id"], first["audience"]) == ("weekly-report", [GLOSSARY, PROCEDURES])
    assert (wider["id"], wider["audience"]) == (
        "weekly-report-wider",
        [GLOSSARY, PROCEDURES, PRIVATE],
    )
    assert wider["parts"][:2] == first["parts"]
    needed = [(p["part"], p["requires"]["collection"]) for p in wider["parts"]]
    assert needed == [("definition", GLOSSARY), ("threshold", PROCEDURES), ("staffing", PRIVATE)]
    assert "who prepares" in wider["text"] and "who prepares" not in first["text"]
    for part in wider["parts"]:
        collection, held = documents[part["requires"]["document"]]
        assert collection == part["requires"]["collection"]
        # One whole line: a formatter that keeps line breaks never splits the quote.
        assert part["requires"]["quote"] in held["text"].splitlines()
        assert len(part["requires"]["quote"]) <= 300


def test_a_fixture_that_requires_a_document_outside_the_audience_is_refused(
    two_source: ModuleType, tmp_path: Path
) -> None:
    def outside(case: dict[str, Any], _: Path) -> None:
        requires(case).update(requires(case, question=1, part=2))

    refused(
        two_source,
        tmp_path,
        outside,
        "question 'weekly-report' requires the document 'staffing-note', "
        "which is outside its audience",
    )


@pytest.mark.parametrize("audience", [[GLOSSARY], [GLOSSARY, GLOSSARY]], ids=["one", "one twice"])
def test_a_fixture_with_one_audience_collection_is_refused(
    two_source: ModuleType, tmp_path: Path, audience: list[str]
) -> None:
    def narrowed(case: dict[str, Any], _: Path) -> None:
        case["questions"][0].update(audience=audience, parts=case["questions"][0]["parts"][:1])

    refused(two_source, tmp_path, narrowed, "question 'weekly-report' has fewer than two")


def test_a_fixture_without_a_collection_outside_the_audience_is_refused(
    two_source: ModuleType, tmp_path: Path
) -> None:
    def everyone(case: dict[str, Any], _: Path) -> None:
        case["questions"][0]["audience"] = [GLOSSARY, PROCEDURES, PRIVATE]

    refused(two_source, tmp_path, everyone, "no collection is outside the audience of the question")


def name_twice(case: dict[str, Any], _: Path) -> None:
    case["collections"][2]["name"] = GLOSSARY


def id_twice(case: dict[str, Any], _: Path) -> None:
    document(case, 2)["id"] = document(case, 0)["id"]


def no_file(_: dict[str, Any], folder: Path) -> None:
    (folder / "reporting-procedures.md").unlink()


def long_document(_: dict[str, Any], folder: Path) -> None:
    text = (folder / "reporting-procedures.md").read_text()
    (folder / "reporting-procedures.md").write_text(text.ljust(2001, "."))


def file_outside_the_folder(case: dict[str, Any], folder: Path) -> None:
    (folder.parent / "data-dictionary.md").write_text("The report counts accounts.\n")
    document(case, 1)["file"] = "../data-dictionary.md"


def file_by_full_path(case: dict[str, Any], folder: Path) -> None:
    document(case, 1)["file"] = str(folder / "reporting-procedures.md")


def two_documents(case: dict[str, Any], _: Path) -> None:
    case["collections"][2]["documents"].append({**document(case, 2), "id": "second-note"})


def long_quote(case: dict[str, Any], folder: Path) -> None:
    requires(case, part=1)["quote"] = "The report counts accounts. " * 11
    (folder / "reporting-procedures.md").write_text(requires(case, part=1)["quote"])


def absent_quote(case: dict[str, Any], _: Path) -> None:
    requires(case, part=1)["quote"] = requires(case, question=1, part=2)["quote"]


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (name_twice, "collection name 'metrics-glossary'"),
        (id_twice, "document id 'active-account-definition'"),
        (no_file, "the document 'weekly-report-rule' cannot be read"),
        (long_document, "the document 'weekly-report-rule' is longer than 2000 characters"),
        (
            file_outside_the_folder,
            "the document 'weekly-report-rule' names the file '../data-dictionary.md'",
        ),
        (file_by_full_path, "the document 'weekly-report-rule' names the file"),
        (two_documents, "the collection 'hr-private' holds 2 documents, not one"),
        (long_quote, "part 'threshold' of the question 'weekly-report' is longer than 300"),
        (absent_quote, "part 'threshold' of the question 'weekly-report' is not in the document"),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_a_collection_document_or_quote_that_breaks_a_rule_is_refused_by_name(
    two_source: ModuleType, tmp_path: Path, change: Change, named: str
) -> None:
    refused(two_source, tmp_path, change, named)


def unknown_audience(case: dict[str, Any], _: Path) -> None:
    case["questions"][1]["audience"].append("finance")


def unknown_collection(case: dict[str, Any], _: Path) -> None:
    requires(case)["collection"] = "finance"


def unknown_document(case: dict[str, Any], _: Path) -> None:
    requires(case)["document"] = "revenue-definition"


def another_collections_document(case: dict[str, Any], _: Path) -> None:
    requires(case)["document"] = document(case, 1)["id"]


def empty_quote(case: dict[str, Any], _: Path) -> None:
    requires(case)["quote"] = ""


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (unknown_audience, "question 'weekly-report-wider' names the audience 'finance'"),
        (unknown_collection, "question 'weekly-report' requires the collection 'finance'"),
        (unknown_document, "requires the document 'revenue-definition', which the case lacks"),
        (another_collections_document, "which the collection 'metrics-glossary' does not hold"),
        (empty_quote, "part 'definition' of the question 'weekly-report' lacks the field 'quote'"),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_a_requirement_the_case_cannot_meet_is_refused_by_name(
    two_source: ModuleType, tmp_path: Path, change: Change, named: str
) -> None:
    refused(two_source, tmp_path, change, named)


def test_a_document_and_a_quote_at_their_bounds_load(
    two_source: ModuleType, tmp_path: Path
) -> None:
    quote = "The report counts accounts. ".ljust(two_source.QUOTE_CHARS, "x")

    def at_the_bounds(case: dict[str, Any], folder: Path) -> None:
        for question in case["questions"]:
            question["parts"][1]["requires"]["quote"] = quote
        text = quote.ljust(two_source.DOCUMENT_CHARS, ".")
        (folder / "reporting-procedures.md").write_text(text)

    loaded = two_source.load_case(changed(two_source, tmp_path, at_the_bounds))
    assert len(document(loaded, 1)["text"]) == 2000 and len(quote) == 300


FIELDS: list[tuple[str, Holder]] = [
    *((name, lambda case: case) for name in ("collections", "questions")),
    *((name, lambda case: case["collections"][1]) for name in ("name", "documents")),
    *((name, lambda case: document(case, 1)) for name in ("id", "source_uri", "title", "file")),
    *((name, lambda case: case["questions"][1]) for name in ("id", "text", "audience", "parts")),
    *((name, lambda case: case["questions"][1]["parts"][2]) for name in ("part", "requires")),
    *((name, lambda case: requires(case, 1, 2)) for name in ("collection", "document", "quote")),
]


@pytest.mark.parametrize(
    ("name", "holder"), FIELDS, ids=[f"{i}-{n}" for i, (n, _) in enumerate(FIELDS)]
)
def test_a_case_that_lacks_a_field_is_refused_by_the_fields_name(
    two_source: ModuleType, tmp_path: Path, name: str, holder: Holder
) -> None:
    def without(case: dict[str, Any], _: Path) -> None:
        del holder(case)[name]

    refused(two_source, tmp_path, without, f"lacks the field '{name}'")


WRONG: list[tuple[str, Holder, Any]] = [
    ("quote", requires, 5),
    ("documents", lambda case: case["collections"][1], {"id": "weekly-report-rule"}),
    ("documents", lambda case: case["collections"][1], []),
    ("audience", lambda case: case["questions"][1], GLOSSARY),
    ("audience", lambda case: case["questions"][1], []),
    ("parts", lambda case: case["questions"][1], []),
    ("requires", lambda case: case["questions"][1]["parts"][2], [GLOSSARY]),
]


@pytest.mark.parametrize(
    ("name", "holder", "value"), WRONG, ids=[f"{i}-{n}" for i, (n, _, _) in enumerate(WRONG)]
)
def test_a_field_of_another_type_or_an_empty_list_is_refused_by_the_fields_name(
    two_source: ModuleType, tmp_path: Path, name: str, holder: Holder, value: Any
) -> None:
    def replaced(case: dict[str, Any], _: Path) -> None:
        holder(case)[name] = value

    refused(two_source, tmp_path, replaced, f"lacks the field '{name}'")


@pytest.mark.parametrize(
    ("text", "named"),
    [
        (None, "case.json: cannot be read (FileNotFoundError)"),
        ("{", "case.json: cannot be read (JSONDecodeError)"),
        ("[]", "case.json: the case lacks the field 'collections'"),
    ],
    ids=["missing", "not JSON", "not an object"],
)
def test_a_case_file_that_is_missing_or_malformed_is_refused(
    two_source: ModuleType, tmp_path: Path, text: str | None, named: str
) -> None:
    if text is not None:
        (tmp_path / "case.json").write_text(text)
    with pytest.raises(two_source.CaseError, match=re.escape(named)):
        two_source.load_case(tmp_path)


def test_each_required_quote_is_in_one_document_only(two_source: ModuleType) -> None:
    case = two_source.load_case(two_source.CASE_FOLDER)
    texts = {c["name"]: c["documents"][0]["text"] for c in case["collections"]}
    for part in case["questions"][1]["parts"]:
        holders = [name for name, text in texts.items() if part["requires"]["quote"] in text]
        assert holders == [part["requires"]["collection"]], part["part"]


def test_each_document_of_the_audience_reads_as_relevant_on_its_own(two_source: ModuleType) -> None:
    case = two_source.load_case(two_source.CASE_FOLDER)
    texts = {c["name"]: c["documents"][0]["text"].lower() for c in case["collections"]}
    for name in case["questions"][0]["audience"]:
        assert "active account" in texts[name] and "weekly account report" in texts[name], name


# ---- `run --case two-source` on a scripted server ------------------------------------------

SETUP, REPORT, WIDER, CLEANUP = "setup", "report_run", "wider_reply", "cleanup"
STAGES = ["preflight", SETUP, REPORT, WIDER]
CREATE, LIST, DELETE = "collection.create", "collection.list", "collection.delete"
LOAD, GRANT, GET = "knowledge.upsert", "grants.create", "knowledge.get"
SEARCH, BEGIN, COMPLETE = "knowledge.search", "run.begin", "run.complete"
RUN_GET, RELIANCE, REVOKE = "run.get", "run.reliance", "grants.revoke"
# The search across sources, which the opt-in stage sends over MCP alone.
ACROSS = "search.query"
WRITES = (CREATE, LOAD, GRANT)
# The opt-in stage of the case, as `--stage` and the result name it.
REVOKED = "revoked-access"
UNAVAILABLE = "--source-unavailable"
FLAGGED = "two-source/expected-source-unavailable.json"
Fault = Callable[[Any], Any]


class TwoSourceLoom(ScriptedLoom):
    """The scripted server with what the two replies call: the document search over the
    collections a request names, a run's final response, and the reliance read over
    named namespaces. `read` holds the receipts filed under a collection: for each run
    that labelled a search, the versions of each item it was served, by the item's
    kind, its collection and its key.

    Over MCP it serves what the opt-in stage calls: a `loom_search` that names no
    namespace reads the collections the caller's grants reach and files its receipts
    under the session's run, and a `loom_op` call that names a collection the caller
    cannot read is refused by the transport, with its own code and no status."""

    def __init__(self) -> None:
        super().__init__()
        self.read: dict[str, dict[tuple[str, str, str], set[int]]] = {}

    def reads(self, who: Any, names: list[str]) -> bool:
        return all(self.role(who, name) >= RANK["viewer"] for name in names)

    def on_knowledge_search(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        names = [body["namespace"], *body.get("namespaces", [])]
        if "the search reads every collection" in self.wrong:
            names = sorted(name for name in self.state["collections"] if self.role(who, name))
        # Each collection named must be one the caller may read.
        if not self.reads(who, names):
            return 403, refusal("AUTH_INSUFFICIENT")
        hits = []
        for name in names:
            for key, document in self.state["documents"].items():
                namespace, _, source_uri = key.partition("|")
                if namespace == name:
                    at = {"namespace": name, "source_uri": source_uri, "chunk_idx": 0}
                    text = {"content": document["content"], "revision": document["revision"]}
                    hits.append({**at, **text, "tags": [], "distance": 0.5, "similarity": 0.5})
        hits = hits[: body["top_k"]]
        for hit in hits if call["run"] and "a search writes no receipt" not in self.wrong else []:
            at = ("document", hit["namespace"], hit["source_uri"])
            self.read.setdefault(call["run"], {}).setdefault(at, set()).add(hit["revision"])
        if "a hit names no collection" in self.wrong:
            hits = [{**hit, "namespace": ""} for hit in hits]
        return 200, {"results": hits, "embedding_model": "scripted"}

    def answer(self, op: str, who: dict[str, Any], call: dict[str, Any]) -> Any:
        if op == ACROSS and call.get("tool") and "namespace" not in call["body"]:
            # The transport addresses a `loom_search` to the caller's home namespace.
            call = {**call, "body": {**call["body"], "namespace": TEAM}}
        return super().answer(op, who, call)

    def on_search_query(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """The search across sources with the default scope: its knowledge section holds
        the documents of every collection the caller's grants reach."""
        assert "namespace_scope" not in body, body
        every = "an MCP search reads every collection" in self.wrong
        names = sorted(n for n in self.state["collections"] if every or self.role(who, n))
        hits = []
        for name in [] if "an MCP search serves no document" in self.wrong else names:
            for key, document in self.state["documents"].items():
                namespace, _, source_uri = key.partition("|")
                if namespace == name:
                    at = {"namespace": name, "source_uri": source_uri, "similarity": 0.5}
                    text = {"content": document["content"], "revision": document["revision"]}
                    hits.append({**at, **text})
        for hit in hits if "an MCP search writes no receipt" not in self.wrong else []:
            at = ("document", hit["namespace"], hit["source_uri"])
            self.read.setdefault(call["run"], {}).setdefault(at, set()).add(hit["revision"])
        memory = {"results": [], "term_leg": "complete"}
        empty = {"results": []}
        sections = {"knowledge": {"results": hits}, "conversations": empty, "profile": None}
        return 200, {"memory": memory, **sections}

    def framed(self, envelope: dict[str, Any], answer: httpx.Response) -> httpx.Response:
        params = envelope.get("params") or {}
        named = (params.get("arguments") or {}).get("arguments") or {}
        name = named.get("namespace", "") if isinstance(named, dict) else ""
        gated = answer.status_code == 403 and name in self.state["collections"]
        try:
            gated = gated and answer.json() == refusal("AUTH_INSUFFICIENT")
        except ValueError:
            gated = False
        if gated:
            said = f"collection {name!r} is not in your accessible list."
            body = {"error": said, "code": "NAMESPACE_NOT_ACCESSIBLE", "namespace": name}
            frame = {"jsonrpc": "2.0", "id": envelope["id"]}
            return httpx.Response(200, json={**frame, "result": tool_result(body, error=True)})
        return super().framed(envelope, answer)

    def on_run_complete(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        answer: tuple[int, Any] = super().on_run_complete(who, body, call)
        self.state["runs"][body["run_id"]]["final_response"] = body.get("final_response", "")
        return answer

    def on_run_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        held = self.state["runs"].get(body["run_id"])
        if held is None or held["namespace"] != body["namespace"]:
            return 200, {"found": False, "run": None}
        status, got = super().on_run_get(who, body, call)
        return status, {"found": True, **got}

    def on_run_reliance(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        late = self.receipts_late > 0
        status, got = super().on_run_reliance(who, body, call)
        names = body.get("namespaces") or []
        if not got["found"]:
            return status, got
        for item in got["items"]:
            item["namespace"] = body["namespace"]
        if "reliance ignores namespaces" in self.wrong:
            # A build without the field reads the run's namespace alone and says so.
            return status, {**got, "ignored_args": ["namespaces"]}
        if not self.reads(who, names):
            return 403, refusal("AUTH_INSUFFICIENT")
        # A run begun in an MCP session also lists what was filed under the session's run.
        session = self.state["runs"][body["run_id"]]["metadata"].get("session_run", "")
        for under in [] if late else [body["run_id"], session]:
            for (kind, namespace, key), versions in self.read.get(under, {}).items():
                if namespace in (body["namespace"], *names):
                    revisions = [{"versions": [str(v)]} for v in sorted(versions, reverse=True)]
                    item = {"namespace": namespace, "kind": kind, "key": key, "state": "returned"}
                    got["items"].append({**item, "revisions": revisions})
        return status, {**got, "truncated": "reliance is truncated" in self.wrong}


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> TwoSourceLoom:
    loom = scripted_server(patch, TwoSourceLoom)
    assert isinstance(loom, TwoSourceLoom)
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> TwoSourceLoom:
    return fresh(kf, monkeypatch)


async def run_case(kf: ModuleType, path: Path, *flags: str) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, case=CASE, flags=flags)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    """`cleanup`, whose calls the script names under the stage `cleanup`."""
    loom.stage = CLEANUP
    return await cleanup(kf, path)


def named(result: dict[str, Any]) -> list[str]:
    """The collections a run of `result`'s id creates for the fixture, in order."""
    return [f"col-kf-{result['run']['id']}-{name}" for name in NAMES]


def sent(loom: ScriptedLoom, op: str) -> list[str]:
    """The namespace each call of `op` named."""
    return [call["body"]["namespace"] for call in loom.ops(op)]


def answered(**body: Any) -> Fault:
    """Scripted after a call: the server did what it asked and answers `body`."""
    return lambda loom: httpx.Response(200, json=body)


def last(loom: ScriptedLoom) -> str:
    """The namespace the call being answered names."""
    return str(loom.calls[-1]["body"]["namespace"])


async def test_setup_creates_three_collections_with_the_marker_and_grants_the_reader(
    kf: ModuleType, two_source: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    want = named(result)
    assert result["run"]["collections"] == want
    # The reviewer creates each one under the run's own name, with the marker and nothing else.
    creates = server.ops(CREATE)
    assert [(c["subject"], c["body"]["namespace"]) for c in creates] == [
        (REVIEWER, n) for n in want
    ]
    about = f"Knowledge factory example run {result['run']['marker']}"
    for call in creates:
        assert call["body"]["description"] == about
        assert not {"title", "parent", "derive_name"} & set(call["body"])
    # Each document goes into its own collection.
    case = two_source.load_case(two_source.CASE_FOLDER)
    documents = [collection["documents"][0] for collection in case["collections"]]
    loads = server.ops(LOAD)
    assert [call["subject"] for call in loads] == [REVIEWER] * 3
    for call, name, document in zip(loads, want, documents, strict=True):
        body = {field: call["body"][field] for field in ("source_uri", "title", "content")}
        assert call["body"]["namespace"] == name
        assert body == {
            **{f: document[f] for f in ("source_uri", "title")},
            "content": document["text"],
        }
    # The reader is the reporter's subject, and its grant is `viewer`.
    grants = [
        (c["subject"], c["body"]["namespace"], c["body"]["subject"]) for c in server.ops(GRANT)
    ]
    assert grants == [(REVIEWER, name, REPORTER) for name in want]
    assert [c["body"]["role"] for c in server.ops(GRANT)] == ["viewer"] * 3
    for name in want:
        assert server.state["grants"][name] == {REVIEWER: "admin", REPORTER: "viewer"}
    # The reader reads each document, the third collection's included.
    assert sent(server, GET) == want and {c["subject"] for c in server.ops(GET)} == {REPORTER}
    held = server.state["documents"]
    assert stage(result, SETUP)["sources"] == [
        {
            "name": fixture_name,
            "namespace": name,
            "delivered": True,
            "doc_id": held[f"{name}|{document['source_uri']}"]["doc_id"],
            "revision": 1,
        }
        for fixture_name, name, document in zip(NAMES, want, documents, strict=True)
    ]
    assert stage(result, SETUP)["source_unavailable"] is None
    assert [entry["stage"] for entry in result["stages"]] == STAGES
    assert (result["case"], result["stages_selected"]) == (CASE, [])


async def test_a_name_is_in_the_result_file_before_its_create_is_sent(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    seen: list[tuple[str, list[str]]] = []

    def arrived(loom: ScriptedLoom) -> None:
        seen.append((last(loom), read(path)["run"]["collections"]))

    for number in (1, 2, 3):
        server.script[(SETUP, CREATE, number)] = arrived
    _, result = await run_case(kf, path)
    want = named(result)
    assert seen == [(name, want[: index + 1]) for index, name in enumerate(want)]


async def test_a_create_that_answers_created_false_fails_setup_and_is_not_deleted(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    # The collection exists, with the run's marker, and the answer says the run did not
    # create it.
    server.script[(SETUP, CREATE, 2)] = lambda loom: httpx.Response(
        200, json={"namespace": last(loom), "parent": "", "created": False, "title": ""}
    )
    code, result = await run_case(kf, path)
    first, second, _ = named(result)
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed"
    assert setup["detail"] == f"collection_name_in_use: {PROCEDURES}"
    failed = [check for check in result["checks"] if not check["passed"]]
    assert [(check["name"], check["detail"]) for check in failed] == [
        ("reporting_procedures_collection_created_with_the_marker", "collection_name_in_use")
    ]
    # The run never adopts it: the name leaves the list, and `cleanup` sends no delete.
    assert result["run"]["collections"] == [first] and len(server.ops(CREATE)) == 2
    assert await clean(kf, server, path) == 0
    assert sent(server, DELETE) == [first] and set(server.state["collections"]) == {second}


async def test_a_name_the_server_says_was_used_fails_setup_with_collection_name_in_use(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    server.script[(SETUP, CREATE, 1)] = coded(409, "COLLECTION_NAME_TAKEN")
    code, result = await run_case(kf, tmp_path / "result.json")
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed"
    assert setup["detail"].startswith("collection_name_in_use")
    assert setup["request_id"] == server.ops(CREATE)[0]["request_id"]
    assert checks(result)["metrics_glossary_collection_created_with_the_marker"] is False
    assert result["run"]["collections"] == [] and len(server.ops(CREATE)) == 1
    assert not server.ops(LOAD) and not server.ops(GRANT)


@pytest.mark.parametrize("ended", ["passed", "failed"])
async def test_a_run_of_another_case_reads_the_loop_entries_not_exercised_and_qualified_null(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ended: str,
) -> None:
    if ended == "failed":
        server.script[(SETUP, GRANT, 3)] = coded(503, "BACKEND_UNAVAILABLE")
    code, result = await run_case(kf, tmp_path / "result.json")
    assert (code, result["status"]) == (kf.EXIT[ended], ended)
    assert result["coverage"] == kf.coverage(CASE, []) and list(result["coverage"]) == list(
        kf.COVERAGE
    )
    exercised = []
    for name, entry in result["coverage"].items():
        declared = kf.COVERAGE[name]
        assert "by" not in entry, name
        if declared.get("by") == "--case two-source":
            # An entry of this case reads exercised in its run, whatever the run's end.
            assert entry["exercised"] is True and "needs" not in entry, name
            assert entry["gates_qualified"] is False, name
            exercised.append(name)
            continue
        by = declared.get("by", "")
        # An entry of another case names that case, and a flag of the loop names the loop.
        loop = "--case correction" if by else declared["needs"]
        needs = by if by.startswith("--case ") else loop
        assert entry == {**entry, "exercised": False, "needs": needs}, name
    assert exercised == ["two_source_report", "audience"]
    assert kf.COVERAGE["two_source_report"]["kind"] == "criterion"
    assert any(e.get("needs") == "--case correction" for e in result["coverage"].values())
    assert result["qualified"] is None and kf.qualified({**result, "status": "passed"}) is None
    *_, counted, said = capsys.readouterr().err.splitlines()
    assert counted == "2 of 28 coverage entries exercised"
    assert said == f"case two-source: {ended}; qualified is read from a default run"


def test_an_entry_names_a_flag_only_when_the_registry_has_that_case_or_stage(
    kf: ModuleType,
) -> None:
    # A case, the MCP transport, the agent command, or an opt-in stage.
    flags = {f"--case {name}" for name in kf.CASES} | {f"--transport {kf.MCP}", kf.AGENT_FLAG}
    flags |= {f"--stage {stage}" for stage, _, _ in kf.CASES[kf.DEFAULT_CASE].opt_in}
    # An opt-in stage of another case than the loop is named with its case.
    others = {name: case for name, case in kf.CASES.items() if name != kf.DEFAULT_CASE}
    flags |= {
        f"--case {name} --stage {stage}"
        for name, case in others.items()
        for stage, _, _ in case.opt_in
    }
    assert kf.COVERAGE["revoked_access"]["by"] == f"--case {CASE} --stage {REVOKED}"
    assert kf.MCP in kf.TRANSPORTS and kf.COVERAGE["mcp_path"]["by"] == "--transport mcp"
    for name, entry in kf.COVERAGE.items():
        # One of the two: the flag that runs its checks, or the word for what is not built.
        assert ("by" in entry) != ("needs" in entry), name
        assert entry.get("by", "--case correction") in flags, name
        assert entry.get("needs", "a_word") and entry["kind"] and "exercised" not in entry, name
    assert kf.CASES[kf.DEFAULT_CASE].stages == kf.STAGES and not kf.CASES[kf.DEFAULT_CASE].module
    assert list(kf.CASES[CASE].stages) == STAGES and kf.CASES[CASE].module == MODULE
    # Every stage of a case with a module is a coroutine of that module, preflight aside.
    module = kf.sibling(MODULE)
    assert all(callable(getattr(module, name)) for name in kf.CASES[CASE].stages[1:])


async def test_a_case_without_an_mcp_stage_takes_the_transport_and_sends_nothing_over_mcp(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json", "--transport", "mcp")
    plain = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())["result"]
    # The result says which transport was asked for, and is otherwise the case's own.
    assert code == 0 and result["transport"] == "mcp" and not server.posts
    assert comparable(result, CASE) == {**plain, "transport": "mcp"}
    assert [entry["stage"] for entry in result["stages"]] == STAGES
    assert result["reach"] == {"role": "reporter"}
    # The entry of the MCP stage is the default loop's, as every entry of that loop is.
    assert result["coverage"]["mcp_path"] == {
        "kind": "criterion",
        "exercised": False,
        "gates_qualified": False,
        "needs": "--case correction",
    }
    # Preflight asked for nothing the MCP stage alone needs.
    assert kf.stages_of(CASE, kf.MCP) == kf.CASES[CASE].stages
    assert kf.stages_of(kf.DEFAULT_CASE, kf.MCP) == (*kf.STAGES, "mcp_run")
    assert kf.stages_of(kf.DEFAULT_CASE, kf.HTTP) == kf.STAGES


async def test_a_case_that_does_not_exist_is_refused_with_the_valid_names(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    typed = tokens()["curator"]
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", *arguments(path), *names, "--case", typed])
    printed = capsys.readouterr()
    assert stopped.value.code == 2 and not server.calls and not path.exists()
    assert printed.err.splitlines()[-1].endswith(
        "argument --case: not a case; valid: correction, two-source, dispute"
    )
    # The word typed may be a token: no stream holds it.
    assert typed not in printed.err + printed.out


async def test_help_lists_each_case_with_its_stages(
    kf: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def loaded(file_name: str) -> ModuleType:
        raise AssertionError(f"the help loaded {file_name}")

    monkeypatch.setattr(kf, "sibling", loaded)
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", "--help"])
    printed = capsys.readouterr().out
    assert stopped.value.code == 0 and "--case" in printed
    for name, case in kf.CASES.items():
        assert f"  {name}: {case.line}\n    stages: {', '.join(case.stages)}" in printed
    assert "two-source: a report that needs two collections" in printed
    assert "stages: preflight, setup, report_run, wider_reply\n" in printed


@pytest.mark.parametrize("status,code", [("failed", 1), ("not_ready", 3), ("unavailable", 4)])
async def test_a_stop_raised_in_a_sibling_ends_the_run_with_its_status(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    code: int,
) -> None:
    async def stop(run: Any) -> None:
        # The entry's class, taken from the run: the module imports no entry.
        assert run.Stop is kf.Stop and run.Answer is kf.Answer
        raise run.Stop(status, "stopped by the test", "request-1")

    monkeypatch.setattr(kf.sibling(MODULE), SETUP, stop)
    ended, result = await run_case(kf, tmp_path / "result.json")
    setup = stage(result, SETUP)
    assert (ended, result["status"]) == (code, status)
    assert (setup["status"], setup["detail"]) == (status, "stopped by the test")
    assert setup["request_id"] == "request-1"
    # Preflight is the entry's in every case, and it ran.
    assert stage(result, "preflight")["status"] == "passed"


async def test_a_fixture_the_loader_refuses_ends_not_ready_before_any_call_that_writes(
    kf: ModuleType,
    two_source: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def everyone(case: dict[str, Any], _: Path) -> None:
        case["questions"][0]["audience"] = list(NAMES)

    folder = changed(two_source, tmp_path, everyone)
    monkeypatch.setattr(kf.sibling(MODULE), "CASE_FOLDER", folder)
    with pytest.raises(two_source.CaseError) as refused_case:
        two_source.load_case(folder)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 3 and result["status"] == "not_ready"
    assert stage(result, "preflight")["misses"] == [
        {"kind": "fixture", "what": "two-source/case.json", "detail": str(refused_case.value)}
    ]
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert not server.ops("memory.definitions.list")
    # The default case's files are not read for this case, and its own fixture is not
    # read for the default case.
    assert (await run(kf, tmp_path / "default.json"))[0] == 0


# ---- the two replies -------------------------------------------------------------------------

DOCUMENTS = {
    GLOSSARY: "active-account-definition",
    PROCEDURES: "weekly-report-rule",
    PRIVATE: "staffing-note",
}
# Each part of the wider question with the collection it requires; the first question
# has the first two.
PARTS = {"definition": GLOSSARY, "threshold": PROCEDURES, "staffing": PRIVATE}


def uri(name: str) -> str:
    return f"urn:loom:example:kf:two-source:{name}"


def col(loom: TwoSourceLoom, name: str) -> str:
    """The collection the run on `loom` created for the fixture's `name`."""
    return next(found for found in loom.state["collections"] if found.endswith("-" + name))


def stored(loom: TwoSourceLoom, name: str) -> dict[str, Any]:
    """The document the collection of the fixture's `name` holds."""
    held: dict[str, Any] = loom.state["documents"][f"{col(loom, name)}|{uri(name)}"]
    return held


def run_ids(loom: TwoSourceLoom) -> list[str]:
    """The runs opened so far, oldest first."""
    return list(loom.state["runs"])


def filed(loom: TwoSourceLoom, name: str, kind: str = "document") -> tuple[str, str, str]:
    """The address of a receipt of the document of the fixture's collection `name`."""
    return kind, col(loom, name), uri(name)


def wrong(what: str) -> Fault:
    """Scripted after a call: from here on the server gets `what` wrong."""
    return lambda loom: loom.wrong.add(what)


def cited(part: str, name: str) -> dict[str, Any]:
    names = {"collection": name, "document": DOCUMENTS[name], "revision": 1}
    return {"part": part, "state": "cited", **names}


def receipt(name: str) -> dict[str, Any]:
    names = {"collection": name, "document": DOCUMENTS[name]}
    return {**names, "revision": 1, "read": "run.reliance"}


def searched(loom: TwoSourceLoom, name: str) -> list[list[str]]:
    """The collections each search of the stage `name` named, in both fields together."""
    calls = [call for call in loom.ops(SEARCH) if call["stage"] == name]
    return [[call["body"]["namespace"], *call["body"]["namespaces"]] for call in calls]


async def test_both_parts_are_cited_and_each_revision_is_listed_under_its_collection(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    said = capsys.readouterr().err.splitlines()
    expected = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())
    assert code == 0 and comparable(result, CASE) == expected["result"]
    report = stage(result, REPORT)
    assert (report["question"], report["searched"]) == ("weekly-report", [GLOSSARY, PROCEDURES])
    assert report["parts"] == [cited("definition", GLOSSARY), cited("threshold", PROCEDURES)]
    assert report["receipts"] == [receipt(GLOSSARY), receipt(PROCEDURES)]
    assert report["outside_audience"] == {"collection": PRIVATE, "hits": 0, "receipts": 0}
    # The receipts are the ones the server filed for the run's one labelled search.
    assert server.read[report["run_id"]] == {
        filed(server, GLOSSARY): {1},
        filed(server, PROCEDURES): {1},
    }
    assert result["runs"] == {
        name: {"run_id": stage(result, name)["run_id"]} for name in (REPORT, WIDER)
    }
    assert run_ids(server) == [report["run_id"], stage(result, WIDER)["run_id"]]
    at = said.index("setup: passed")
    assert said[at + 1 : at + 5] == [
        "  definition: cited",
        "  threshold: cited",
        "  hr-private: 0 hits, 0 receipts",
        "report_run: passed",
    ]
    assert said[-1] == "case two-source: passed; qualified is read from a default run"


async def test_the_search_names_exactly_the_audience(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    _, result = await run_case(kf, tmp_path / "result.json")
    first, second, third = named(result)
    # `namespace` and `namespaces` together are the audience: the third collection, which
    # the reader may read, is in neither, and no audience collection is left out.
    assert searched(server, REPORT) == [[first, second]]
    body = server.ops(SEARCH)[0]["body"]
    assert (body["namespace"], body["namespaces"]) == (first, [second])
    assert body["namespace_scope"] == "this"
    case = kf.sibling(MODULE).load_case(kf.sibling(MODULE).CASE_FOLDER)
    assert (body["query"], body["top_k"], body["rerank"]) == (
        case["questions"][0]["text"],
        5,
        "none",
    )
    assert server.role({"sub": REPORTER, "namespaces": [], "roles": []}, third) == RANK["viewer"]
    # The wider question names the three, and the repeat of the first names the two again.
    assert searched(server, WIDER) == [[first, second, third], [first, second]]


async def test_a_hit_from_the_third_collection_fails_the_run(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    server.script[(REPORT, BEGIN, 1)] = wrong("the search reads every collection")
    code, result = await run_case(kf, tmp_path / "result.json")
    report = stage(result, REPORT)
    assert code == 1 and report["status"] == "failed"
    assert checks(result)["no_hit_outside_the_audience"] is False
    # Its receipt is one document more than the reply cites, so no absence is read.
    assert checks(result)["each_cited_revision_is_listed_under_its_collection"] is False
    assert "no_receipt_outside_the_audience" not in checks(result)
    assert report["outside_audience"] == {"collection": PRIVATE, "hits": 1, "receipts": None}
    assert stage(result, WIDER)["status"] == "not_run"


async def test_a_receipt_in_the_third_collection_fails_the_run(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    def misfiled(loom: TwoSourceLoom) -> None:
        loom.read[run_ids(loom)[-1]][filed(loom, PRIVATE)] = {1}

    server.script[(REPORT, SEARCH, 1)] = misfiled
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, REPORT)["status"] == "failed"
    listed = next(c for c in result["checks"] if c["name"].startswith("each_cited_revision"))
    assert listed["passed"] is False and f"{named(result)[2]} {uri(PRIVATE)}" in listed["detail"]
    assert stage(result, REPORT)["parts"] == [
        cited("definition", GLOSSARY),
        cited("threshold", PROCEDURES),
    ]


async def test_a_receipt_revision_that_differs_from_the_document_fails_the_run(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    def another(loom: TwoSourceLoom) -> None:
        loom.read[run_ids(loom)[-1]][filed(loom, PROCEDURES)] = {2}

    server.script[(REPORT, SEARCH, 1)] = another
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, REPORT)["status"] == "failed"
    held = checks(result)
    # Both parts are cited at the revision the reader read: the receipt alone differs.
    assert held["part_definition_cited"] and held["part_threshold_cited"]
    assert held["each_cited_revision_is_listed_under_its_collection"] is False
    assert stage(result, REPORT)["receipts"] == [receipt(GLOSSARY)]
    assert "no_receipt_outside_the_audience" not in held


async def test_a_second_revision_of_a_cited_document_under_the_run_fails_the_run(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    def twice(loom: TwoSourceLoom) -> None:
        loom.read[run_ids(loom)[-1]][filed(loom, GLOSSARY)] = {1, 2}

    server.script[(REPORT, SEARCH, 1)] = twice
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 1
    assert checks(result)["each_cited_revision_is_listed_under_its_collection"] is False


async def test_the_report_holds_no_source_identity_of_the_third_collection(
    kf: ModuleType, two_source: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    _, result = await run_case(kf, tmp_path / "result.json")
    sent_reports = [call["body"]["final_response"] for call in server.ops(COMPLETE)]
    first, second, third = named(result)
    case = two_source.load_case(two_source.CASE_FOLDER)
    rows = (("definition", first, GLOSSARY, 0), ("threshold", second, PROCEDURES, 1))
    assert json.loads(sent_reports[0]) == {
        "question": "weekly-report",
        "parts": [
            {
                "part": part,
                "state": "cited",
                "collection": collection,
                "document": uri(name),
                "revision": 1,
                "quote": requires(case, 0, index)["quote"],
            }
            for part, collection, name, index in rows
        ],
    }
    held = document(case, 2)
    private = [PRIVATE, third, held["id"], held["source_uri"], held["title"]]
    private += [stage(result, SETUP)["sources"][2]["doc_id"]]
    private += [line.strip("# ") for line in held["text"].splitlines() if line.strip("# ")]
    assert len(private) == 9 and all(private)
    assert not [text for text in private if text in sent_reports[0]]
    # The wider reply is the one that may name it.
    assert third in sent_reports[1] and held["source_uri"] in sent_reports[1]
    assert len(sent_reports[1]) < 8000


async def test_a_report_that_quotes_the_third_collection_fails_its_check(
    kf: ModuleType,
    two_source: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def copied(case: dict[str, Any], folder: Path) -> None:
        # A line of the third collection's document, copied into a document of the
        # audience and required as a quote: the reply would repeat it.
        line = "Two analysts prepare the weekly account report."
        with (folder / "metrics-glossary.md").open("a") as file:
            file.write(line + "\n")
        requires(case)["quote"] = line
        requires(case, 1)["quote"] = line

    folder = changed(two_source, tmp_path, copied)
    monkeypatch.setattr(kf.sibling(MODULE), "CASE_FOLDER", folder)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, REPORT)["status"] == "failed"
    failed = [name for name, passed in checks(result).items() if not passed]
    assert failed == ["report_names_nothing_of_the_third_collection"]


async def test_an_answer_that_ignored_the_named_namespaces_is_not_read_as_no_receipt(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    server.wrong.add("reliance ignores namespaces")
    code, result = await run_case(kf, path)
    report = stage(result, REPORT)
    assert code == 4 and (result["status"], report["status"]) == ("unavailable", "unavailable")
    assert report["detail"] == (
        "run.reliance ignored namespaces: the server read the run's namespace alone"
    )
    # No receipt check is made on that answer, and none passes.
    held = checks(result)
    assert "each_cited_revision_is_listed_under_its_collection" not in held
    assert "no_receipt_outside_the_audience" not in held and "outside_audience" not in report
    assert len(server.ops(RELIANCE)) == 1
    assert await clean(kf, server, path) == 0 and not server.state["collections"]


async def test_a_truncated_reliance_answer_is_not_read_as_no_receipt(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    server.wrong.add("reliance is truncated")
    code, result = await run_case(kf, tmp_path / "result.json")
    report = stage(result, REPORT)
    assert code == 1 and report["status"] == "failed"
    listed = next(c for c in result["checks"] if c["name"].startswith("each_cited_revision"))
    assert (listed["passed"], listed["detail"]) == (False, "truncated")
    assert "no_receipt_outside_the_audience" not in checks(result)
    assert report["outside_audience"]["receipts"] is None and report["receipts"] == []


async def test_a_reliance_answer_that_never_lists_a_cited_document_fails_and_reads_no_absence(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    def dropped(loom: TwoSourceLoom) -> None:
        del loom.read[run_ids(loom)[-1]][filed(loom, PROCEDURES)]

    server.script[(REPORT, SEARCH, 1)] = dropped
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 1 and len(server.ops(RELIANCE)) == kf.VISIBILITY_READS
    assert checks(result)["each_cited_revision_is_listed_under_its_collection"] is False
    assert "no_receipt_outside_the_audience" not in checks(result)


async def test_the_run_is_opened_in_the_team_namespace(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    _, result = await run_case(kf, tmp_path / "result.json")
    for op in (BEGIN, COMPLETE, RUN_GET, RELIANCE):
        calls = server.ops(op)
        assert calls and {call["subject"] for call in calls} == {REPORTER}, op
        assert {call["body"]["namespace"] for call in calls} == {TEAM}, op
    case = kf.sibling(MODULE).load_case(kf.sibling(MODULE).CASE_FOLDER)
    begun = [call["body"] for call in server.ops(BEGIN)]
    assert [body["goal"] for body in begun] == [q["text"] for q in case["questions"]]
    run_id = result["run"]["id"]
    sessions = [f"kf-{run_id}-two-source-report", f"kf-{run_id}-two-source-wider"]
    assert [body["session_id"] for body in begun] == sessions
    closed = [call["body"] for call in server.ops(COMPLETE)]
    assert [body["session_id"] for body in closed] == sessions
    for body, name in zip(closed, (REPORT, WIDER), strict=True):
        assert (body["status"], body["outcome"]) == ("completed", "none")
        assert body["run_id"] == stage(result, name)["run_id"] and "memories_used" not in body
    # Each reliance read names the three collections of the run, for the run it reads.
    ids = [stage(result, name)["run_id"] for name in (REPORT, WIDER, REPORT)]
    assert [call["body"]["run_id"] for call in server.ops(RELIANCE)] == ids
    assert all(call["body"]["namespaces"] == named(result) for call in server.ops(RELIANCE))
    assert {run["namespace"] for run in server.state["runs"].values()} == {TEAM}


@pytest.mark.parametrize("elsewhere", [False, True], ids=["in no hit", "in the other collection"])
async def test_a_part_whose_quote_is_in_no_returned_passage_reads_no_evidence_and_fails(
    kf: ModuleType, two_source: ModuleType, server: TwoSourceLoom, tmp_path: Path, elsewhere: bool
) -> None:
    quote = requires(two_source.load_case(two_source.CASE_FOLDER))["quote"]

    def rewritten(loom: TwoSourceLoom) -> None:
        # The right document comes back without the quote, which may be in a passage
        # of the other collection of the audience.
        stored(loom, GLOSSARY)["content"] = "# Metrics glossary\n\nAn account signs in."
        if elsewhere:
            stored(loom, PROCEDURES)["content"] += quote

    server.script[(REPORT, BEGIN, 1)] = rewritten
    code, result = await run_case(kf, tmp_path / "result.json")
    report = stage(result, REPORT)
    assert code == 1 and report["status"] == "failed"
    assert report["parts"] == [
        {"part": "definition", "state": "no_evidence"},
        cited("threshold", PROCEDURES),
    ]
    first, second, _ = named(result)
    failed = next(c for c in result["checks"] if c["name"] == "part_definition_cited")
    hits = f"{first} {uri(GLOSSARY)}, {second} {uri(PROCEDURES)}"
    assert (failed["passed"], failed["detail"]) == (False, f"no_evidence; hits: {hits}")
    # The report names the part without evidence, and the receipts the one cited.
    sent_report = json.loads(server.ops(COMPLETE)[0]["body"]["final_response"])
    assert sent_report["parts"][0] == {"part": "definition", "state": "no_evidence"}
    assert report["receipts"] == [receipt(PROCEDURES)]


async def test_a_search_that_returns_no_hit_reads_both_parts_no_evidence_and_fails(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    server.script[(REPORT, BEGIN, 1)] = lambda loom: loom.state["documents"].clear()
    code, result = await run_case(kf, tmp_path / "result.json")
    report = stage(result, REPORT)
    assert code == 1 and report["status"] == "failed"
    assert [part["state"] for part in report["parts"]] == ["no_evidence", "no_evidence"]
    held = checks(result)
    assert (held["part_definition_cited"], held["part_threshold_cited"]) == (False, False)
    detail = next(c["detail"] for c in result["checks"] if c["name"] == "part_threshold_cited")
    assert detail == "no_evidence; hits: none"


async def test_no_other_labelled_read_is_sent_inside_the_run(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    await clean(kf, server, path)
    labelled = [(call["stage"], call["op"], call["run"]) for call in server.calls if call["run"]]
    assert labelled == [(name, SEARCH, stage(result, name)["run_id"]) for name in (REPORT, WIDER)]
    # The label is the header alone: the body of the search names no run.
    assert {call["body"]["run_id"] for call in server.ops(SEARCH)} == {"-"}


@pytest.mark.parametrize("op", [SEARCH, RELIANCE])
async def test_a_refused_search_or_reliance_read_fails_the_stage_with_the_servers_code(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, op: str
) -> None:
    def revoked(loom: TwoSourceLoom) -> None:
        loom.state["grants"][col(loom, PROCEDURES)].pop(REPORTER)

    # After the reader listed its collections, or after the run closed: a grant is
    # missing when the call is sent.
    server.script[(REPORT, LIST if op == SEARCH else COMPLETE, 1)] = revoked
    code, result = await run_case(kf, tmp_path / "result.json")
    report = stage(result, REPORT)
    assert code == 1 and report["status"] == "failed"
    assert report["detail"] == f"{op} as reporter: 403 AUTH_INSUFFICIENT"
    assert report["request_id"] == server.ops(op)[-1]["request_id"]
    # A refusal for the caller's role is repeated within the visibility wait, as after
    # a grant; any other refusal ends the stage at once.
    assert len(server.ops(op)) == kf.VISIBILITY_READS


@pytest.mark.parametrize("op", [SEARCH, RELIANCE])
async def test_a_refusal_that_is_not_for_the_callers_role_is_not_sent_again(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, op: str
) -> None:
    server.script[(REPORT, op, 1)] = coded(422, "VALIDATION_FAILED")
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 1 and len(server.ops(op)) == 1
    assert stage(result, REPORT)["detail"] == f"{op} as reporter: 422 VALIDATION_FAILED"


@pytest.mark.parametrize("name", [REPORT, WIDER])
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_a_run_begin_that_got_no_usable_answer_fails_the_stage_and_is_never_resent(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, name: str, how: str
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[(name, BEGIN, 1)] = ends[how]
    code, result = await run_case(kf, path)
    entry = stage(result, name)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"].startswith("run.begin as reporter")
    # No run id was read: the stage sends no search, and no second `run.begin`.
    sent_here = [call["op"] for call in server.calls if call["stage"] == name]
    assert sent_here == [BEGIN] and "run_id" not in entry and name not in result["runs"]
    assert await clean(kf, server, path) == 0 and not server.state["runs"]


@pytest.mark.parametrize("name", [REPORT, WIDER])
@pytest.mark.parametrize("closed", [True, False], ids=["the run closed", "the run did not close"])
async def test_a_run_complete_that_got_no_usable_answer_is_settled_by_run_get_and_never_resent(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, name: str, closed: bool
) -> None:
    # After the server acted, or before it did: no answer arrives either way.
    error = httpx.ReadError("the connection closed before the response")
    server.script[(name, COMPLETE, 1)] = lost if closed else error
    code, result = await run_case(kf, tmp_path / "result.json")
    sent_here = [call for call in server.ops(COMPLETE) if call["stage"] == name]
    prefix = "" if name == REPORT else "wider_"
    settled = next(
        check
        for check in result["checks"]
        if check["name"] == f"{prefix}run_completed_with_the_report"
    )
    assert len(sent_here) == 1 and settled["passed"] is closed
    assert settled["detail"].startswith("run.complete got no usable answer")
    assert (code, stage(result, name)["status"]) == ((0, "passed") if closed else (1, "failed"))


# ---- a source that did not deliver -----------------------------------------------------------


@pytest.mark.parametrize("missing", [GLOSSARY, PROCEDURES])
async def test_source_unavailable_names_the_part_without_evidence(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json", UNAVAILABLE, missing)
    said = capsys.readouterr().err.splitlines()
    expected = json.loads((kf.FIXTURE / FLAGGED).read_text())
    assert code == 0 and result["status"] == "passed"
    assert comparable(result, CASE) == expected[missing]
    delivered = PROCEDURES if missing == GLOSSARY else GLOSSARY
    states = {part: "no_evidence" if needs == missing else "cited" for part, needs in PARTS.items()}
    for name in (REPORT, WIDER):
        parts = {part["part"]: part for part in stage(result, name)["parts"]}
        assert {part: found["state"] for part, found in parts.items()} == {
            part: states[part] for part in parts
        }
        # The part without evidence names no collection, document or revision.
        lacking = next(part for part, state in states.items() if state == "no_evidence")
        assert parts[lacking] == {"part": lacking, "state": "no_evidence"}
    assert stage(result, REPORT)["receipts"] == [receipt(delivered)]
    at = said.index("setup: passed")
    assert said[at + 1 : at + 4] == [
        f"  definition: {states['definition']}",
        f"  threshold: {states['threshold']}",
        "  hr-private: 0 hits, 0 receipts",
    ]
    assert "  staffing: cited" in said and "  hr-private: 1 citation, 1 receipt" in said
    # The setup created and granted the empty collection as the others, loaded nothing
    # into it and sent no read of its document.
    setup = stage(result, SETUP)
    assert setup["source_unavailable"] == missing
    empty = next(source for source in setup["sources"] if source["name"] == missing)
    assert empty == {
        "name": missing,
        "namespace": col(server, missing),
        "delivered": False,
        "doc_id": None,
        "revision": None,
    }
    assert [source["delivered"] for source in setup["sources"]].count(True) == 2
    assert len(server.ops(CREATE)) == len(server.ops(GRANT)) == 3
    assert col(server, missing) not in sent(server, LOAD) + sent(server, GET)
    assert len(server.ops(LOAD)) == len(server.ops(GET)) == 2
    assert server.state["grants"][col(server, missing)] == {REVIEWER: "admin", REPORTER: "viewer"}
    assert f"{missing.replace('-', '_')}_document_loaded" not in checks(result)


@pytest.mark.parametrize("missing", [GLOSSARY, PROCEDURES])
async def test_the_receipts_hold_only_the_delivered_document(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, missing: str
) -> None:
    _, result = await run_case(kf, tmp_path / "result.json", UNAVAILABLE, missing)
    delivered = PROCEDURES if missing == GLOSSARY else GLOSSARY
    report = stage(result, REPORT)
    # Nothing is filed under the empty collection or the third.
    assert server.read[report["run_id"]] == {filed(server, delivered): {1}}
    assert report["receipts"] == [receipt(delivered)]
    assert report["outside_audience"] == {"collection": PRIVATE, "hits": 0, "receipts": 0}
    wider = stage(result, WIDER)
    assert wider["receipts"] == [receipt(delivered), receipt(PRIVATE)]
    assert wider["third_collection"] == {"citations": 1, "receipts": 1}
    assert wider["first_reply_unchanged"] is True


@pytest.mark.parametrize("under", [GLOSSARY, PRIVATE])
async def test_a_receipt_under_the_empty_or_the_third_collection_fails_the_run_with_the_flag(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, under: str
) -> None:
    def misfiled(loom: TwoSourceLoom) -> None:
        loom.read[run_ids(loom)[-1]][filed(loom, under)] = {1}

    server.script[(REPORT, SEARCH, 1)] = misfiled
    code, result = await run_case(kf, tmp_path / "result.json", UNAVAILABLE, GLOSSARY)
    assert code == 1 and stage(result, REPORT)["status"] == "failed"
    assert checks(result)["each_cited_revision_is_listed_under_its_collection"] is False


@pytest.mark.parametrize("typed", [PRIVATE, "another-word", "a-token"])
async def test_source_unavailable_refuses_a_collection_outside_the_audience_with_the_valid_names(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    typed: str,
) -> None:
    path = tmp_path / "result.json"
    typed = tokens()["curator"] if typed == "a-token" else typed
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    chosen = ["--case", CASE, UNAVAILABLE, typed]
    code = await kf.main(["run", *arguments(path), *names, *chosen])
    printed = capsys.readouterr()
    # Before a client is built, a file is written or a call is sent.
    assert code == 2 and not path.exists() and not server.calls
    line = printed.err.splitlines()[-1]
    assert line.endswith(
        "run: error: --source-unavailable: not a collection of the first question's audience; "
        "valid: metrics-glossary, reporting-procedures"
    )
    # The word typed may be a token: no stream holds it, though the third collection's
    # name is a name of the fixture.
    assert typed not in printed.err + printed.out


async def test_source_unavailable_is_refused_with_another_case(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    for chosen in ([], ["--case", "correction"]):
        with pytest.raises(SystemExit) as stopped:
            await kf.main(["run", *arguments(path), *names, *chosen, UNAVAILABLE, GLOSSARY])
        said = capsys.readouterr().err.splitlines()[-1]
        assert stopped.value.code == 2 and not server.calls and not path.exists()
        assert said.endswith("argument --source-unavailable: taken only with --case two-source")
    # `cleanup` does not take the flag.
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["cleanup", *arguments(path), UNAVAILABLE, GLOSSARY])
    assert stopped.value.code == 2 and UNAVAILABLE in capsys.readouterr().err


async def test_a_fixture_the_loader_refuses_still_ends_not_ready_with_the_flag(
    kf: ModuleType,
    two_source: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def everyone(case: dict[str, Any], _: Path) -> None:
        case["questions"][0]["audience"] = list(NAMES)

    folder = changed(two_source, tmp_path, everyone)
    monkeypatch.setattr(kf.sibling(MODULE), "CASE_FOLDER", folder)
    code, result = await run_case(kf, tmp_path / "result.json", UNAVAILABLE, "another-word")
    assert code == 3 and result["status"] == "not_ready"


@pytest.mark.parametrize("missing", [GLOSSARY, PROCEDURES])
async def test_an_empty_collection_is_still_named_in_the_search(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, missing: str
) -> None:
    _, result = await run_case(kf, tmp_path / "result.json", UNAVAILABLE, missing)
    first, second, third = named(result)
    # The missing evidence is the server's empty answer, not an omission of the script.
    assert searched(server, REPORT) == [[first, second]]
    assert searched(server, WIDER) == [[first, second, third], [first, second]]
    assert stage(result, REPORT)["searched"] == [GLOSSARY, PROCEDURES]
    assert not [key for key in server.state["documents"] if key.startswith(col(server, missing))]


async def test_help_lists_source_unavailable_under_the_two_source_case(
    kf: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", "--help"])
    printed = capsys.readouterr().out
    assert stopped.value.code == 0
    case = kf.CASES[CASE]
    assert (
        f"  {CASE}: {case.line}\n    stages: {', '.join(case.stages)}\n"
        "    --source-unavailable NAME: create the named collection empty, as a source "
        "that did not deliver\n"
    ) in printed
    assert "--source-unavailable NAME" in printed.partition("cases:")[0]
    with pytest.raises(SystemExit):
        await kf.main(["cleanup", "--help"])
    assert UNAVAILABLE not in capsys.readouterr().out


# ---- the wider reply -------------------------------------------------------------------------


async def test_the_wider_reply_cites_the_third_collection_once(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    said = capsys.readouterr().err.splitlines()
    wider = stage(result, WIDER)
    assert code == 0 and wider["status"] == "passed"
    assert wider["question"] == "weekly-report-wider" and wider["searched"] == list(NAMES)
    assert wider["parts"] == [cited(part, name) for part, name in PARTS.items()]
    assert wider["receipts"] == [receipt(name) for name in NAMES]
    assert wider["third_collection"] == {"citations": 1, "receipts": 1}
    assert wider["first_reply_unchanged"] is True
    # The receipt of the third collection's document is under the third collection.
    assert server.read[wider["run_id"]] == {filed(server, name): {1} for name in NAMES}
    at = said.index("report_run: passed")
    assert said[at + 1 : at + 6] == [
        "  definition: cited",
        "  threshold: cited",
        "  staffing: cited",
        "  hr-private: 1 citation, 1 receipt",
        "wider_reply: passed",
    ]


@pytest.mark.parametrize("how", ["no passage", "under another collection", "two parts"])
async def test_a_wider_reply_that_does_not_cite_the_third_collection_once_fails(
    kf: ModuleType,
    two_source: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    def emptied(loom: TwoSourceLoom) -> None:
        stored(loom, PRIVATE)["content"] = "# Staffing note"

    def misfiled(loom: TwoSourceLoom) -> None:
        held = loom.read[run_ids(loom)[-1]]
        held[("document", col(loom, GLOSSARY), uri(PRIVATE))] = held.pop(filed(loom, PRIVATE))

    def twice(case: dict[str, Any], _: Path) -> None:
        second = {"collection": PRIVATE, "document": DOCUMENTS[PRIVATE]}
        second["quote"] = "which is not the rule of the report"
        case["questions"][1]["parts"].append({"part": "forecast", "requires": second})

    if how == "no passage":
        server.script[(WIDER, BEGIN, 1)] = emptied
    elif how == "under another collection":
        server.script[(WIDER, SEARCH, 1)] = misfiled
    else:
        folder = changed(two_source, tmp_path, twice)
        monkeypatch.setattr(kf.sibling(MODULE), "CASE_FOLDER", folder)
    code, result = await run_case(kf, tmp_path / "result.json")
    wider = stage(result, WIDER)
    assert code == 1 and (stage(result, REPORT)["status"], wider["status"]) == ("passed", "failed")
    once = next(c for c in result["checks"] if c["name"].endswith("third_collection_once"))
    details = {
        "no passage": "0 citations, receipts not read",
        "under another collection": "1 citation, receipts not read",
        "two parts": "2 citations, 1 receipt",
    }
    assert (once["passed"], once["detail"]) == (False, details[how])
    assert wider["third_collection"]["citations"] == int(details[how][0])


@pytest.mark.parametrize("how", ["a receipt under the first run", "a passage in the repeat"])
async def test_the_first_reply_and_its_receipts_are_unchanged_by_the_wider_one(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, how: str
) -> None:
    def misfiled(loom: TwoSourceLoom) -> None:
        # The wider run's receipt of the third collection, filed under the first run.
        loom.read[run_ids(loom)[0]][filed(loom, PRIVATE)] = {1}

    change = misfiled if how.startswith("a receipt") else wrong("the search reads every collection")
    server.script[(WIDER, COMPLETE, 1)] = change
    code, result = await run_case(kf, tmp_path / "result.json")
    wider = stage(result, WIDER)
    assert code == 1 and (stage(result, REPORT)["status"], wider["status"]) == ("passed", "failed")
    held = checks(result)
    receipts = how.startswith("a receipt")
    assert held["first_run_receipts_unchanged_by_the_wider_one"] is not receipts
    assert held["first_reply_unchanged_by_the_wider_one"] is receipts
    assert wider["first_reply_unchanged"] is False
    # The wider reply itself is as expected: only the first one changed.
    assert held["wider_reply_cites_the_third_collection_once"] is True


async def test_the_repeated_first_search_carries_no_run_label(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    _, result = await run_case(kf, tmp_path / "result.json")
    first, repeat = server.ops(SEARCH)[0], server.ops(SEARCH)[-1]
    assert (repeat["stage"], repeat["run"]) == (WIDER, "")
    assert first["run"] == stage(result, REPORT)["run_id"]
    # The same request as the first reply's, so the comparison is of the same search.
    assert repeat["body"] == first["body"]
    # The first run holds the receipts of its own search and nothing of the repeat.
    assert server.read[first["run"]] == {
        filed(server, GLOSSARY): {1},
        filed(server, PROCEDURES): {1},
    }


# ---- cleanup of the collections ------------------------------------------------------------


async def test_cleanup_deletes_exactly_the_marked_collections_the_result_names(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    want = named(result)
    marked = f"Knowledge factory example run {result['run']['marker']}"
    # A fourth collection with the run's marker, and one without: the file names neither.
    others = {f"col-kf-{result['run']['id']}-another": marked, "col-kf-unmarked": ""}
    for name, description in others.items():
        server.state["collections"][name] = {"creator": REVIEWER, "description": description}
        server.state["grants"][name] = {REVIEWER: "admin"}
    assert await clean(kf, server, path) == 0
    record = read(path)
    assert sent(server, DELETE) == want and {c["subject"] for c in server.ops(DELETE)} == {REVIEWER}
    assert set(server.state["collections"]) == set(others)
    assert not server.state["documents"]
    deleted = [entry for entry in record["erasures"] if entry.get("kind") == "collection"]
    assert [entry["namespace"] for entry in deleted] == want
    for entry in deleted:
        assert set(entry) == {"namespace", "kind", "erasure_id", "status", "residue_count"}
        assert (entry["status"], entry["residue_count"]) == ("completed", None) and entry[
            "erasure_id"
        ]
    # The namespaces are then erased as after a default run.
    erased = [entry for entry in record["erasures"] if "kind" not in entry]
    assert [entry["namespace"] for entry in erased] == [TEAM, OWN]
    assert record["cleanup"] == "completed"
    remains = record["remains"]
    assert remains[2] == f"the names of the deleted collections {', '.join(want)}: never used again"
    assert all(entry["erasure_id"] in remains[-1] for entry in record["erasures"])
    assert f"{TEAM}, {OWN}" in remains[0] and not any(name in remains[0] for name in want)
    assert "replay cache" in capsys.readouterr().err


async def test_cleanup_refuses_a_collection_without_the_runs_marker(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    second = named(result)[1]
    server.state["collections"][second]["description"] = "Another team's collection"
    capsys.readouterr()
    assert await clean(kf, server, path) == 3
    said = capsys.readouterr().err
    assert f"cleanup: refused: {second} does not carry the marker" in said
    assert not server.ops(DELETE) and not server.ops("erasure.request")
    assert read(path)["cleanup"] == "not_run" and len(server.state["collections"]) == 3


async def test_cleanup_fails_when_a_collection_the_run_created_is_absent(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first, second, third = named(result)
    # Another caller removed it: no read of the example shows that its content is erased.
    del server.state["collections"][second], server.state["grants"][second]
    capsys.readouterr()
    assert await clean(kf, server, path) == 1
    assert f"{second}: absent, though the run created it: not deleted" in capsys.readouterr().err
    record = read(path)
    assert record["cleanup"] == "failed" and sent(server, DELETE) == [first, third]
    assert second not in [entry["namespace"] for entry in record["erasures"]]


@pytest.mark.parametrize("deleted", [True, False], ids=["the delete ran", "the delete did not run"])
async def test_a_lost_delete_answer_is_settled_by_the_list_and_never_resent(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    deleted: bool,
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first, second, third = named(result)
    # After the server acted, or before it did: no answer arrives either way.
    error = httpx.ReadError("the connection closed before the response")
    server.script[(CLEANUP, DELETE, 2)] = lost if deleted else error
    capsys.readouterr()
    assert await clean(kf, server, path) == 1
    said = capsys.readouterr().err
    record = read(path)
    entry = next(e for e in record["erasures"] if e["namespace"] == second)
    assert (entry["kind"], entry["erasure_id"], entry["residue_count"]) == ("collection", "", None)
    assert entry["status"] == ("not_read" if deleted else "requested")
    assert (second in server.state["collections"]) != deleted
    gone = f"{second}: gone from collection.list; no token of the example reads its erasure"
    kept = f"{second}: collection.list still shows it and no delete is sent again"
    assert (gone in said) == deleted and (kept in said) != deleted
    assert record["cleanup"] == "failed" and sent(server, DELETE) == [first, second, third]
    # A collection that is gone has spent its name, with or without an erasure id; the
    # ledger rows named are the ones the file holds an id for.
    spent = [first, second, third] if deleted else [first, third]
    line = f"the names of the deleted collections {', '.join(spent)}: never used again"
    assert line in record["remains"]
    ids = [e["erasure_id"] for e in record["erasures"] if e["erasure_id"]]
    assert record["remains"][-1] == f"the erasure ledger rows {', '.join(ids)}"

    # A later pass sends no delete for it, and the pass still does not read as completed.
    assert await clean(kf, server, path) == 1
    assert sent(server, DELETE) == [first, second, third]
    assert next(e for e in read(path)["erasures"] if e["namespace"] == second) == entry
    # With its entry removed, as the message says, the delete is sent again.
    if not deleted:
        record = read(path)
        record["erasures"].remove(entry)
        path.write_text(json.dumps(record))
        assert await clean(kf, server, path) == 0
        assert sent(server, DELETE) == [first, second, third, second]
        assert read(path)["cleanup"] == "completed" and not server.state["collections"]


async def test_remains_names_no_ledger_row_when_no_erasure_holds_an_id(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first = named(result)[0]
    # The first delete ran and its answer was lost; the second is refused, which ends the pass.
    server.script[(CLEANUP, DELETE, 1)] = lost
    server.script[(CLEANUP, DELETE, 2)] = coded(403, "AUTH_INSUFFICIENT")
    assert await clean(kf, server, path) == 1
    remains = read(path)["remains"]
    assert remains[0] == f"the names of the deleted collections {first}: never used again"
    assert not any("ledger" in line for line in remains)


@pytest.mark.parametrize("status", ["failed", "in_progress"])
async def test_a_failed_or_unfinished_collection_erasure_ends_cleanup_failed_with_its_id(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    second = named(result)[1]
    answer = {"namespace": second, "deleted": True, "erasure_id": "erasure-2"}
    server.script[(CLEANUP, DELETE, 2)] = answered(**answer, erasure_status=status)
    capsys.readouterr()
    assert await clean(kf, server, path) == 1
    record = read(path)
    entry = next(e for e in record["erasures"] if e["namespace"] == second)
    assert (entry["erasure_id"], entry["status"]) == ("erasure-2", status)
    assert record["cleanup"] == "failed"
    assert f"{second}: collection erasure erasure-2 {status}" in capsys.readouterr().err
    # The other collections and both namespaces are still removed, and nothing is resent.
    assert len(record["erasures"]) == 5 and len(server.ops(DELETE)) == 3
    assert await clean(kf, server, path) == 1 and len(server.ops(DELETE)) == 3


async def test_a_refused_delete_leaves_no_entry_and_fails_the_pass(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first = named(result)[0]
    server.script[(CLEANUP, DELETE, 1)] = coded(403, "AUTH_INSUFFICIENT")
    assert await clean(kf, server, path) == 1
    record = read(path)
    assert record["erasures"] == [] and record["cleanup"] == "failed"
    # The server deleted nothing, so a later pass sends the delete again.
    assert await clean(kf, server, path) == 0
    assert sent(server, DELETE)[:2] == [first, first] and not server.state["collections"]


async def test_cleanup_twice_deletes_once(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    assert await clean(kf, server, path) == 0
    first = read(path)
    calls = len(server.calls)
    assert await clean(kf, server, path) == 0
    assert sent(server, DELETE) == named(result) and len(server.ops("erasure.request")) == 2
    assert read(path)["erasures"] == first["erasures"] and read(path)["cleanup"] == "completed"
    # The second pass reads the two namespace erasures and nothing of the collections.
    assert {call["op"] for call in server.calls[calls:]} == {"erasure.status"}


async def test_cleanup_reads_the_collection_list_to_its_end(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    server.page = 1
    path = tmp_path / "result.json"
    code, result = await run_case(kf, path)
    assert code == 0
    # The reader's list of three takes three pages, each asked for with the cursor before.
    pages = [call["body"].get("cursor") for call in server.ops(LIST, REPORTER)]
    # Once in `setup` and once before each of the two replies.
    assert pages == [None, *sorted(named(result))[:2]] * 3
    # The cleanup pages the reviewer's list the same way, and finds all three.
    read_before = len(server.ops(LIST, REVIEWER))
    assert await clean(kf, server, path) == 0 and not server.state["collections"]
    cursors = [call["body"].get("cursor") for call in server.ops(LIST, REVIEWER)[read_before:]]
    assert cursors == [None, *sorted(named(result))[:2]]


# ---- what every module of the example keeps --------------------------------------------------


def faults() -> list[tuple[str, tuple[str, str, int], Fault, set[str]]]:
    """What the server gets wrong, as the call it is scripted after, and the checks that
    must fail on it."""

    def untag(namespace: str) -> Fault:
        return lambda loom: loom.state["namespaces"][namespace].update(tags=[])

    def undescribe(loom: ScriptedLoom) -> None:
        loom.state["collections"][last(loom)]["description"] = ""

    def renumber(loom: ScriptedLoom) -> None:
        key = next(key for key in loom.state["documents"] if key.startswith(last(loom) + "|"))
        loom.state["documents"][key]["doc_id"] = "another-document"

    out: list[tuple[str, tuple[str, str, int], Fault, set[str]]] = [
        (
            "a writer's read of the definitions list is admitted",
            ("preflight", "namespace.get", 1),
            lambda loom: loom.wrong.add("memory.definitions.list"),
            {
                "curator_definitions_list_refused",
                "reporter_definitions_list_refused",
                "preflight_found_no_miss",
            },
        ),
        (
            "the reporter's namespace keeps no marker",
            (SETUP, "namespace.register", 1),
            untag(OWN),
            {"reporter_namespace_registered_with_the_marker"},
        ),
        (
            "the curator holds a grant on the reporter's namespace",
            (SETUP, "namespace.register", 1),
            lambda loom: loom.state["grants"][OWN].update({CURATOR: "viewer"}),
            {
                "reporter_holds_the_only_grant_on_its_namespace",
                "curator_reporter_namespace_refused",
            },
        ),
        (
            "the team namespace keeps no marker",
            (SETUP, "namespace.register", 2),
            untag(TEAM),
            {"reviewer_namespace_registered_with_the_marker"},
        ),
        (
            "the reader's last grant is not kept",
            (SETUP, GRANT, 3),
            lambda loom: loom.state["grants"][last(loom)].pop(REPORTER),
            {"reader_lists_the_three_collections"},
        ),
        (
            "the reader is served another document",
            (SETUP, LOAD, 2),
            renumber,
            {"reader_reads_each_document"},
        ),
    ]
    for number, name in enumerate(NAMES, start=1):
        label = name.replace("-", "_")
        out += [
            (
                f"the collection {name} keeps no description",
                (SETUP, CREATE, number),
                undescribe,
                {f"{label}_collection_created_with_the_marker"},
            ),
            (
                f"the load into {name} answers no document id",
                (SETUP, LOAD, number),
                answered(chunks_created=1),
                {f"{label}_document_loaded"},
            ),
            (
                f"the grant on {name} answers another role",
                (SETUP, GRANT, number),
                answered(role="writer"),
                {f"{label}_reader_granted_viewer"},
            ),
        ]

    def moved(loom: TwoSourceLoom) -> None:
        loom.state["runs"][run_ids(loom)[-1]]["namespace"] = OWN

    def unlisted(loom: TwoSourceLoom) -> None:
        loom.state["grants"][col(loom, PROCEDURES)].pop(REPORTER)

    def revised(name: str) -> Fault:
        return lambda loom: stored(loom, name).update(revision=2)

    def rewritten(loom: TwoSourceLoom) -> None:
        loom.state["runs"][run_ids(loom)[-1]]["final_response"] = "another text"

    def a_memory(loom: TwoSourceLoom) -> None:
        loom.read[run_ids(loom)[-1]][("memory", col(loom, PRIVATE), "note/staffing")] = {7}

    def misfiled(loom: TwoSourceLoom) -> None:
        held = loom.read[run_ids(loom)[-1]]
        held[("document", col(loom, GLOSSARY), uri(PRIVATE))] = held.pop(filed(loom, PRIVATE))

    def under_the_first(loom: TwoSourceLoom) -> None:
        loom.read[run_ids(loom)[0]][filed(loom, PRIVATE)] = {1}

    # What both replies check, each under its stage: the wider reply's checks carry a prefix.
    for name, prefix in ((REPORT, ""), (WIDER, "wider_")):
        asked = [part for part in PARTS if name == WIDER or PARTS[part] != PRIVATE]
        out += [
            (
                f"{name}: the run is opened in another namespace",
                (name, BEGIN, 1),
                moved,
                {f"{prefix}run_opened_in_the_team_namespace"},
            ),
            (
                f"{name}: the reader's list lacks a collection",
                (name, BEGIN, 1),
                unlisted,
                {f"{prefix}audience_collections_listed"},
            ),
            (
                f"{name}: a hit names no collection",
                (name, BEGIN, 1),
                wrong("a hit names no collection"),
                {f"{prefix}no_hit_outside_the_audience"},
            ),
            (
                f"{name}: the run keeps another final response",
                (name, COMPLETE, 1),
                rewritten,
                {f"{prefix}run_completed_with_the_report"},
            ),
            (
                f"{name}: the search writes no receipt",
                (name, BEGIN, 1),
                wrong("a search writes no receipt"),
                {f"{prefix}each_cited_revision_is_listed_under_its_collection"},
            ),
        ]
        out += [
            (
                f"{name}: the hit of the part {part} is of another revision",
                (name, BEGIN, 1),
                revised(PARTS[part]),
                {f"{prefix}part_{part}_cited"},
            )
            for part in asked
        ]
    out += [
        (
            "a memory of the third collection is filed under the first run",
            (REPORT, SEARCH, 1),
            a_memory,
            {"no_receipt_outside_the_audience"},
        ),
        (
            "the wider run's receipt of the third collection is under another collection",
            (WIDER, SEARCH, 1),
            misfiled,
            {"wider_reply_cites_the_third_collection_once"},
        ),
        (
            "the repeated first search serves the third collection",
            (WIDER, COMPLETE, 1),
            wrong("the search reads every collection"),
            {"first_reply_unchanged_by_the_wider_one"},
        ),
        (
            "the wider run's receipt is filed under the first run",
            (WIDER, COMPLETE, 1),
            under_the_first,
            {"first_run_receipts_unchanged_by_the_wider_one"},
        ),
    ]
    return out


FAULTS = faults()
# With the flag: the collection that did not deliver, the call a document reaches it
# after, and the check of the part that then reads `cited`.
FLAG_FAULTS = [
    (missing, (name, BEGIN, 1), f"{prefix}part_{part}_no_evidence")
    for missing, part in ((GLOSSARY, "definition"), (PROCEDURES, "threshold"))
    for name, prefix in ((REPORT, ""), (WIDER, "wider_"))
]


@pytest.mark.parametrize(
    "missing,after,failing", FLAG_FAULTS, ids=[f"{row[0]} {row[1][0]}" for row in FLAG_FAULTS]
)
async def test_a_part_expected_without_evidence_fails_its_check_when_a_passage_is_served(
    kf: ModuleType,
    two_source: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    missing: str,
    after: tuple[str, str, int],
    failing: str,
) -> None:
    text = (two_source.CASE_FOLDER / f"{missing}.md").read_text()

    def delivered_late(loom: TwoSourceLoom) -> None:
        late = {"doc_id": "late", "revision": 1, "content": text}
        loom.state["documents"][f"{col(loom, missing)}|{uri(missing)}"] = late

    server.script[after] = delivered_late
    code, result = await run_case(kf, tmp_path / "result.json", UNAVAILABLE, missing)
    assert code == 1 and stage(result, after[0])["status"] == "failed"
    assert checks(result)[failing] is False


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_two_source_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Fault,
    failing: set[str],
) -> None:
    server.script[after] = change
    code, result = await run_case(kf, tmp_path / "result.json")
    failed = {name for name, passed in checks(result).items() if not passed}
    assert failing <= failed, fault
    stages = {check["stage"] for check in result["checks"] if check["name"] in failing}
    # A miss of preflight is the operator's to fix; a check that fails later fails the run.
    ended = ("not_ready", 3) if stages == {"preflight"} else ("failed", 1)
    assert [(stage(result, name)["status"], code) for name in stages] == [ended]


def test_every_check_of_the_two_source_expected_result_has_a_fault(kf: ModuleType) -> None:
    expected = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())
    checked = {check["name"] for check in expected["result"]["checks"]}
    # No answer of a server puts the third collection into the report: the fixture
    # does, and `test_a_report_that_quotes_the_third_collection_fails_its_check` is
    # that check's fault.
    by_the_fixture = {"report_names_nothing_of_the_third_collection"}
    assert set().union(*(failing for *_, failing in FAULTS)) | by_the_fixture == checked
    assert all(check["passed"] for check in expected["result"]["checks"])
    # A run with the flag holds the same checks, and one of its own for each part
    # that needs the empty collection.
    flagged = json.loads((kf.FIXTURE / FLAGGED).read_text())
    assert list(flagged) == [GLOSSARY, PROCEDURES]
    for name, result in flagged.items():
        own = {check["name"] for check in result["checks"]} - checked
        assert own == {failing for missing, _, failing in FLAG_FAULTS if missing == name}, name
        assert all(check["passed"] for check in result["checks"])


async def test_every_op_two_source_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    server.page = 2
    # With the opt-in stage over MCP, whose revoke and whose search across sources are
    # the two ops the two replies do not call.
    code, _ = await run_case(kf, path, "--stage", REVOKED, "--transport", "mcp")
    assert code == 0
    # The cleanup reads the ledger, its one other op, when a request gets no answer.
    server.script[("erasure.request", 1)] = lost
    await clean(kf, server, path)
    needs = {**kf.SHARED_NEEDS, **kf.sibling(MODULE).NEEDS}
    called = {call["op"] for call in server.calls}
    assert called - {"ops.capabilities"} == set(needs)
    identity = set(server.ops("namespace.list_mine")[0]["body"])
    for op, fields in needs.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for.
        for call in server.ops(op):
            assert set(call["body"]) - identity <= set(fields), op
    # The module names its ops in the form of the entry's, and the probe asked for them.
    probed = server.ops("ops.capabilities")
    setup = {CREATE, LIST, DELETE, GRANT, LOAD, GET}
    replies = {SEARCH, BEGIN, COMPLETE, RUN_GET, RELIANCE}
    assert probed and set(kf.sibling(MODULE).NEEDS) == setup | replies | {REVOKE, ACROSS}


async def test_every_call_of_two_source_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    await clean(kf, server, path)
    scopes = {TEAM, OWN, *named(result)}
    # A run of a reply is opened and closed under its own session.
    sessions = {f"kf-{result['run']['id']}-two-source-{tag}" for tag in ("report", "wider")}
    for call in server.calls:
        body, op = call["body"], call["op"]
        if op == "ops.capabilities":
            continue
        own = sessions if op in (BEGIN, COMPLETE) else {"-"}
        assert (body["org"], body["user_id"]) == (ORG, "-") and body["session_id"] in own, op
        assert body["namespace"] in scopes, op
        # A search and a reliance read name collections of this run and nothing else.
        assert set(body.get("namespaces", [])) <= set(named(result)), op
        # An erasure names its scope apart from the identity.
        assert body.get("scope_value", TEAM) in (TEAM, OWN), op
    # A collection is named only by the reviewer, who created it, and by the reader.
    for name in named(result):
        subjects = {
            call["subject"] for call in server.calls if call["body"].get("namespace") == name
        }
        assert subjects == {REVIEWER, REPORTER}


async def test_two_source_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    await run_case(kf, path)
    await clean(kf, server, path)
    needs = {**kf.SHARED_NEEDS, **kf.sibling(MODULE).NEEDS}
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(needs))
    # The case searches documents only, three times: each search names its collections
    # and no wider scope, and runs no reranker, which is the one model a search can call.
    assert not server.ops("memory.search") and "memory.search" not in needs
    searches = [call["body"] for call in server.ops(SEARCH)]
    assert len(searches) == 3
    for body in searches:
        assert (body["rerank"], body["namespace_scope"], body["top_k"]) == ("none", "this", 5)
        assert body["namespaces"] and "search_mode" not in body


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_two_source_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, SETUP)["status"] == "not_run" and "collections" not in result["run"]


AFTER_THE_PROBE = [(SETUP, op, 2) for op in (CREATE, LIST, LOAD, GRANT, GET)] + [
    (name, op, 1) for name in (REPORT, WIDER) for op in (BEGIN, RUN_GET, LIST, SEARCH, COMPLETE)
]
AFTER_THE_PROBE += [(REPORT, RELIANCE, 1), (WIDER, RELIANCE, 1), (WIDER, RELIANCE, 2)]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_two_source_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    server.script[at] = not_routed()
    code, result = await run_case(kf, path)
    setup, op = stage(result, at[0]), at[1]
    assert code == 4 and (result["status"], setup["status"]) == ("unavailable", "unavailable")
    assert setup["detail"].startswith(f"{op} as ") and setup["detail"].endswith("404")
    # The file lists every namespace and collection the run created, for `cleanup`.
    assert set(server.state["collections"]) <= set(result["run"]["collections"])
    assert set(server.state["namespaces"]) == {
        result["run"][f"{n}_namespace"] for n in ("team", "reporter")
    }
    assert server.state["collections"]
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]
    assert len(server.ops("erasure.request")) == 2


async def test_the_default_run_passes_when_only_an_op_of_two_source_is_missing(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    only = set(kf.sibling(MODULE).NEEDS) - set(kf.NEEDS)
    assert only == {CREATE, LIST, DELETE, GRANT, REVOKE, SEARCH, ACROSS}
    server.lacks_ops |= only
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_two_source_passes_when_only_an_op_of_the_default_loop_is_missing(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    only = set(kf.NEEDS) - set(kf.SHARED_NEEDS) - set(kf.sibling(MODULE).NEEDS)
    assert {"memory.set", "memory.promote", "run.grade"} <= only
    server.lacks_ops |= only
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_two_source_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path
) -> None:
    def reviewer_lags(loom: ScriptedLoom) -> None:
        loom.lag(REVIEWER, LIST, 1)

    def reader_lags(loom: ScriptedLoom) -> None:
        # The reader's list does not show the last grant yet, and its first read of a
        # document reaches a replica that holds none.
        loom.lag(REPORTER, LIST, 1)
        loom.lagging[(REPORTER, GET)] = [{**loom.state, "documents": {}}, 1]

    for number in (1, 2, 3):
        server.script[(SETUP, CREATE, number)] = reviewer_lags
    # The first call a grant admits reaches a process that does not hold the grant yet
    # and is refused for the caller's role: the load and the grant after the first
    # create, and the reader's first read of a document.
    for op in (LOAD, GRANT, GET):
        server.script[(SETUP, op, 1)] = coded(403, "AUTH_INSUFFICIENT")
    # The third grant is the fourth sent: the first one was refused once.
    server.script[(SETUP, GRANT, 4)] = reader_lags

    def run_lags(loom: ScriptedLoom) -> None:
        loom.lag(REPORTER, RUN_GET, 1)

    for name in (REPORT, WIDER):
        # The reader's first read of a run it opened or closed reaches a replica that
        # holds the run as it was before, and the first search and the first reliance
        # read reach a process that does not hold the reader's grants yet.
        server.script[(name, BEGIN, 1)] = run_lags
        server.script[(name, COMPLETE, 1)] = run_lags
        server.script[(name, SEARCH, 1)] = coded(403, "AUTH_INSUFFICIENT")
        server.script[(name, RELIANCE, 1)] = coded(403, "AUTH_INSUFFICIENT")
    # A receipt is written after its search answered: the first read that is admitted
    # lists none.
    server.receipts_late = 1
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values())
    # One more call for each lag: two reads of each run, the refused search of each
    # reply beside the three admitted, and the refused and the empty reliance reads
    # beside the three that list the receipts.
    assert len(server.ops(RUN_GET)) == 8 and len(server.ops(SEARCH)) == 5
    assert len(server.ops(RELIANCE)) == 6
    assert (len(server.ops(BEGIN)), len(server.ops(COMPLETE))) == (2, 2)
    # One more read than a server without the lag takes, for each write that lagged.
    assert len(server.ops(LIST, REVIEWER)) == 6 and len(server.ops(LIST, REPORTER)) == 4
    # One more call for each refusal, and the reader's read that found no document.
    assert len(server.ops(LOAD)) == 4 and len(server.ops(GRANT)) == 4
    assert len(server.ops(GET)) == 5
    assert len(server.state["documents"]) == 3


@pytest.mark.parametrize("op", [LOAD, GRANT, GET])
async def test_a_refusal_for_the_callers_role_that_stays_fails_setup_when_the_wait_is_spent(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, op: str
) -> None:
    path = tmp_path / "result.json"
    for number in range(1, kf.VISIBILITY_READS + 1):
        server.script[(SETUP, op, number)] = coded(403, "AUTH_INSUFFICIENT")
    code, result = await run_case(kf, path)
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed"
    if op == GET:
        # The reader goes on to the other two documents, and the check names the miss.
        assert len(server.ops(op)) == kf.VISIBILITY_READS + 2
        assert checks(result)["reader_reads_each_document"] is False
    else:
        assert len(server.ops(op)) == kf.VISIBILITY_READS
        assert setup["detail"] == f"{op} as reviewer: 403 AUTH_INSUFFICIENT"
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]


@pytest.mark.parametrize("op", WRITES)
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_two_source_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, op: str, how: str
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[(SETUP, op, 1)] = ends[how]
    code, result = await run_case(kf, path)
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed" and len(server.ops(op)) == 1
    assert setup["detail"].startswith(f"{op} as reviewer")
    # The name stays listed: the collection may exist.
    assert result["run"]["collections"] == named(result)[:1]
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]


async def test_a_failure_at_each_call_of_two_source_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_case(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of a passing run, as the script names it: its stage, its op and its number.
    each: list[tuple[str, str, int]] = []
    for call in passing.calls:
        key = (call["stage"], call["op"])
        each.append((*key, 1 + sum(1 for found in each if found[:2] == key)))
    assert len(each) == len(set(each)) > 40
    assert {(REPORT, RELIANCE, 1), (WIDER, SEARCH, 2), (WIDER, RELIANCE, 2)} <= set(each)
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_case(kf, path)
            assert code != 0 and result["status"] != "passed", failing
            assert set(loom.state["collections"]) <= set(result["run"].get("collections", []))
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["collections"] and not loom.state["documents"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_two_source(
    kf: ModuleType, server: TwoSourceLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_case(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err


# ---- stress: a run stopped after each write --------------------------------------------------


@pytest.mark.parametrize("op", WRITES)
@pytest.mark.parametrize("number", [1, 2, 3])
async def test_cleanup_after_a_stop_at_each_create_load_and_grant(
    kf: ModuleType,
    server: TwoSourceLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    op: str,
    number: int,
) -> None:
    send = kf.Factory.send
    answered_writes: list[str] = []

    async def stopping(self: Any, role: str, name: str, /, **fields: Any) -> Any:
        # The run stops once the write answered: no later call is sent.
        if answered_writes.count(op) == number:
            raise kf.Stop("failed", "stopped by the test")
        answer = await send(self, role, name, **fields)
        answered_writes.append(name)
        return answer

    monkeypatch.setattr(kf.Factory, "send", stopping)
    path = tmp_path / "result.json"
    code, result = await run_case(kf, path)
    assert code == 1 and stage(result, SETUP)["detail"] == "stopped by the test"
    existing = sorted(server.state["collections"])
    assert len(existing) == number and existing == sorted(named(result)[:number])
    capsys.readouterr()

    assert await clean(kf, server, path) == 0
    record = read(path)
    assert record["cleanup"] == "completed"
    # What exists is removed, and a name whose create was never sent is reported absent.
    assert sorted(sent(server, DELETE)) == existing
    assert not server.state["collections"] and not server.state["documents"]
    never_created = [name for name in result["run"]["collections"] if name not in existing]
    assert len(never_created) == (1 if op == GRANT and number < 3 else 0)
    said = capsys.readouterr().err
    for name in never_created:
        assert f"{name}: absent, nothing to delete" in said
