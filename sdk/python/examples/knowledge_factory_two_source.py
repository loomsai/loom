"""The two-source reporting case of the knowledge factory example: a question whose answer
needs the metric definition of one collection and the rule of another, and a third
collection that is outside the first question's audience. `load_case` reads the case and
refuses one whose questions cannot be answered from their audience.

The case is `knowledge_factory_fixture/two-source/case.json` and the documents beside it.
Another harness can read `case.json` as it stands.

`knowledge_factory.py run --case two-source` loads this module and runs its stages.
`setup`: the reviewer creates one collection per collection of the case, loads its
document and grants the reader `viewer`, and the reader then lists the three and reads
each document. `report_run`: the reader answers the first question from the two
collections of its audience, and the run's receipts name each cited revision and nothing
of the third collection. `wider_reply`: the same reader answers the second question,
whose audience holds the third collection, and the first reply stays as it was.

`run --case two-source --stage revoked-access` adds the stage `revoked-access`. The
reviewer revokes the reader's grant on the second collection of the first question's
audience, and the stage waits until the reader's read of that collection's document was
refused five times in a row. The reader then asks the first question again in a new run,
and so does the curator, a reader who never held that grant: the two get the same report,
the same refusals and the same counts of hits, and the reader's new run holds no receipt
under the revoked collection. With `--transport mcp` the stage shows the same over MCP,
where the server picks by grant the collections a `loom_search` reads. Before the revoke
the reader's search must serve the revoked collection's required passage. After it each
reader opens a run through `loom_op` in a session of its own, sends that search and
reads the revoked collection's document through `loom_op`: the two reports and the two
refusals are equal, and no hit is of the revoked collection. Two readers are compared on
one transport, never two transports. Without the flag nothing is sent to the MCP endpoint.

The module imports the standard library and the SDK only, and takes everything else from
the run it is given.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CASE_FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture" / "two-source"
# Relative to `knowledge_factory_fixture/`, as the entry lists its own files. The case
# file is first: a run keeps what `load_case` returns under that name in its fixture.
FIXTURE_FILES = (
    "two-source/case.json",
    "two-source/metrics-glossary.md",
    "two-source/reporting-procedures.md",
    "two-source/hr-private.md",
    "two-source/expected.json",
    "two-source/expected-source-unavailable.json",
    "two-source/expected-revoked-access.json",
)
# Every op the case's stages call beside the ones every case sends, with the request
# fields they send beside the identity. Preflight asks the deployment for each.
NEEDS: dict[str, list[str]] = {
    "collection.create": ["description"],
    "collection.list": ["cursor"],
    "collection.delete": [],
    "grants.create": ["subject", "role"],
    "grants.revoke": ["subject"],
    "knowledge.upsert": ["source_uri", "title", "content"],
    "knowledge.get": ["source_uri"],
    "knowledge.search": ["namespaces", "namespace_scope", "query", "top_k", "rerank"],
    "run.begin": ["goal", "session_id"],
    "run.complete": ["run_id", "status", "outcome", "final_response"],
    "run.get": ["run_id"],
    "run.reliance": ["run_id", "namespaces"],
    "search.query": ["query", "recipe", "bodies"],
}
# The roles of the run that act here: the reviewer creates, and the reader is the
# reporter's token, which reaches a collection through its grant alone. In the stage
# `revoked-access` the curator is the reader who never held the revoked grant.
REVIEWER, READER, NEVER = "reviewer", "reporter", "curator"
# A document is a few passages and a quote fits in one of them.
DOCUMENT_CHARS = 2000
QUOTE_CHARS = 300
SETUP, REPORT, WIDER = "setup", "report_run", "wider_reply"
# The opt-in stage, as `--stage` and the result name it, and its coverage entry.
REVOKED, COVERAGE = "revoked-access", "revoked_access"
# The two readers of the stage, each with the name its run is recorded under. Over MCP
# the name ends in `_mcp`.
READERS = ((READER, "revoked_reader"), (NEVER, "revoked_never_granted"))
# The transports the stage's checks are made on. A check of a reply over MCP is named as
# the one over HTTP, after `mcp_`.
HTTP, MCP = "http", "mcp"
# What a reply after the revoke is checked for, as the checks are named over HTTP.
JUDGED = (
    "revoked_reader_report_names_the_part_without_evidence",
    "nothing_of_the_revoked_collection_is_served",
    "revoked_reader_refused_on_the_revoked_collection",
    "reader_answer_equals_the_never_granted_readers",
    "no_receipt_in_the_revoked_collection",
)
# What a reader's run is checked for, after the name the run is recorded under.
OPENED, COMPLETED = "_run_opened_in_the_team_namespace", "_run_completed_with_the_report"
# The search of the MCP half, through its own tool, beside its question: no namespace
# and no scope, so the server reads the collections the caller's grants reach; the
# recipe that calls no model; and each hit's passage whole.
SEARCH_OP, SEARCH_TOOL = "search.query", "loom_search"
MCP_SEARCH: dict[str, Any] = {"recipe": "fast", "bodies": "unit"}
# Why a check of the MCP half was not made: the search did not serve the revoked
# collection's passage before the revoke, or the run holds no receipt at all.
NOT_SERVED, NOT_RECORDED = "not_served_over_mcp", "not_recorded"
# A revoke reaches another server process at that process's next poll of the org's
# grants. The wait ends once the reader's read was refused this many times in a row.
REFUSALS = 5
# The flag that leaves one collection of the first question's audience empty.
UNAVAILABLE = "--source-unavailable"
# Every search of the case beside its collections and its question: the collections
# named and no wider scope, five passages, no reranker and so no model call.
SEARCH: dict[str, Any] = {"namespace_scope": "this", "top_k": 5, "rerank": "none"}
# The read behind the revision a receipt names.
RECEIPTS = "run.reliance"


class CaseError(ValueError):
    """A case that breaks a rule of `load_case`. The message names the file, the question
    or the document at fault."""


def field(holder: Any, name: str, kind: type, where: str) -> Any:
    """`holder[name]`, which is of `kind` and not empty; `where` names the holder."""
    value = holder.get(name) if isinstance(holder, dict) else None
    if not isinstance(value, kind) or not value:
        raise CaseError(
            f"case.json: {where} lacks the field {name!r} (a {kind.__name__} that is not empty)"
        )
    return value


def read_documents(case: Any, folder: Path) -> tuple[set[str], dict[str, tuple[str, str]]]:
    """The collection names, and each document id with its collection's name and its text,
    which is also added to the document's entry."""
    names: set[str] = set()
    documents: dict[str, tuple[str, str]] = {}
    for collection in field(case, "collections", list, "the case"):
        name = field(collection, "name", str, "a collection")
        if name in names:
            raise CaseError(f"case.json: the collection name {name!r} is used twice")
        names.add(name)
        held = field(collection, "documents", list, f"the collection {name!r}")
        if len(held) != 1:
            raise CaseError(
                f"case.json: the collection {name!r} holds {len(held)} documents, not one"
            )
        doc_id = field(held[0], "id", str, f"the document of the collection {name!r}")
        for key in ("source_uri", "title", "file"):
            field(held[0], key, str, f"the document {doc_id!r}")
        file = held[0]["file"]
        if doc_id in documents:
            raise CaseError(f"case.json: the document id {doc_id!r} is used twice")
        # A second reader joins `file` to the case folder: a path would name another file.
        if Path(file).name != file:
            raise CaseError(
                f"case.json: the document {doc_id!r} names the file {file!r}, "
                "which is not a file name in the case folder"
            )
        try:
            text = (folder / file).read_text(encoding="utf-8")
        except (OSError, ValueError) as error:
            raise CaseError(
                f"{file}: the document {doc_id!r} cannot be read ({type(error).__name__})"
            ) from error
        if len(text) > DOCUMENT_CHARS:
            raise CaseError(
                f"{file}: the document {doc_id!r} is longer than {DOCUMENT_CHARS} characters"
            )
        held[0]["text"] = text
        documents[doc_id] = (name, text)
    return names, documents


def check_question(question: Any, names: set[str], documents: dict[str, tuple[str, str]]) -> None:
    """Every part of `question` requires a quote that a document of its audience holds."""
    asked = f"the question {field(question, 'id', str, 'a question')!r}"
    field(question, "text", str, asked)
    audience = field(question, "audience", list, asked)
    for name in audience:
        if not isinstance(name, str) or name not in names:
            raise CaseError(
                f"case.json: {asked} names the audience {name!r}, which is no collection"
            )
    if len(set(audience)) < 2:
        raise CaseError(f"case.json: {asked} has fewer than two audience collections")
    for part in field(question, "parts", list, asked):
        at = f"the part {field(part, 'part', str, f'a part of {asked}')!r} of {asked}"
        requires = field(part, "requires", dict, at)
        collection, doc_id, quote = (
            field(requires, key, str, at) for key in ("collection", "document", "quote")
        )
        if collection not in names:
            raise CaseError(
                f"case.json: {at} requires the collection {collection!r}, which the case lacks"
            )
        if doc_id not in documents:
            raise CaseError(
                f"case.json: {at} requires the document {doc_id!r}, which the case lacks"
            )
        if documents[doc_id][0] != collection:
            raise CaseError(
                f"case.json: {at} requires the document {doc_id!r}, "
                f"which the collection {collection!r} does not hold"
            )
        if collection not in audience:
            raise CaseError(
                f"case.json: {at} requires the document {doc_id!r}, which is outside its audience"
            )
        if len(quote) > QUOTE_CHARS:
            raise CaseError(f"case.json: the quote of {at} is longer than {QUOTE_CHARS} characters")
        if quote not in documents[doc_id][1]:
            raise CaseError(f"case.json: the quote of {at} is not in the document {doc_id!r}")


def load_case(folder: Path) -> dict[str, Any]:
    """The case of `folder`, with `text` added to each document. Raises `CaseError` for a
    case that breaks a rule. It makes no call and writes nothing."""
    try:
        case: dict[str, Any] = json.loads((folder / "case.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CaseError(f"case.json: cannot be read ({type(error).__name__})") from error
    names, documents = read_documents(case, folder)
    questions = field(case, "questions", list, "the case")
    for question in questions:
        check_question(question, names, documents)
    # The collection a reply may not use: without one the case cannot show a wrong citation.
    first = questions[0]
    if not names - set(first["audience"]):
        raise CaseError(
            f"case.json: no collection is outside the audience of the question {first['id']!r}"
        )
    return case


def flag_miss(flag: str, name: str, case: dict[str, Any]) -> str:
    """Why `flag` does not take `name`, '' when it does. The message lists the names the
    case holds and never the one typed."""
    valid = case["questions"][0]["audience"]
    if flag != UNAVAILABLE or name in valid:
        return ""
    return "not a collection of the first question's audience; valid: " + ", ".join(valid)


async def create(run: Any, name: str) -> str:
    """Create the collection of the fixture's `name` as the reviewer, and return its
    name once the reviewer's list shows it with the run's marker. The name is in the
    result file before the create is sent, so `cleanup` finds a collection whose create
    got no usable answer. A name that was used before fails the stage and leaves the
    list: the run never adopts a collection it did not create."""
    namespace, check = run.collection(name)
    marker = run.result["run"]["marker"]
    held = run.result["run"].setdefault("collections", [])
    held.append(namespace)
    run.save()
    about = f"Knowledge factory example run {marker}"
    answer = await run.send(REVIEWER, "collection.create", namespace=namespace, description=about)
    taken = answer.status == 409 and answer.code == "COLLECTION_NAME_TAKEN"
    if taken or (answer.status == 200 and answer.data.get("created") is not True):
        held.remove(namespace)
        run.save()
        run.check(check, False, "collection_name_in_use", answer.request_id)
        raise run.Stop("failed", f"collection_name_in_use: {name}", answer.request_id)
    run.accepted(answer, "collection.create as reviewer")

    def marked(listed: dict[str, Any]) -> bool:
        shown = listed.get(namespace) or {}
        return shown.get("role") == "admin" and marker in str(shown.get("description") or "")

    listed = await run.shown(lambda: run.collection_list(REVIEWER), marked)
    if not run.check(check, marked(listed)):
        detail = f"not_visible_in_time: the collection {name} as the reviewer lists it"
        raise run.Stop("failed", detail)
    return str(namespace)


async def granted(run: Any, role: str, op: str, /, **fields: Any) -> Any:
    """A call that a grant this run just wrote admits, sent again within the visibility
    wait while Loom refuses it for the caller's role: a grant written through one
    server process reaches the others at their next watermark poll. A refusal wrote
    nothing, so no write that may have happened is sent twice."""
    answer = await run.shown(lambda: run.send(role, op, **fields), lambda got: not got.denied)
    return run.accepted(answer, f"{op} as {role}")


async def setup(run: Any) -> None:
    """Register both namespaces with the run's marker, then build the three sources:
    for each collection of the case the reviewer creates a collection, loads its
    document and grants the reader `viewer`. The reader then lists the three and reads
    each document, the third included: it is readable by the requester and outside the
    first question's audience. The collection `--source-unavailable` names is created
    and granted as the others and stays empty: a source that did not deliver. With
    `--stage revoked-access` the curator is granted every collection but one."""
    await run.register_namespaces()
    reader = run.subjects[READER]
    missing = run.args.source_unavailable or None
    sources: list[dict[str, Any]] = []
    # What the reader's read of each delivered source names.
    reads: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for collection in run.fixture[FIXTURE_FILES[0]]["collections"]:
        name, document = collection["name"], collection["documents"][0]
        label = name.replace("-", "_")
        source = {"name": name, "namespace": await create(run, name), "delivered": name != missing}
        source.update(doc_id=None, revision=None)
        if source["delivered"]:
            at = {"namespace": source["namespace"], "source_uri": document["source_uri"]}
            text = {"title": document["title"], "content": document["text"]}
            loaded = await granted(run, REVIEWER, "knowledge.upsert", **at, **text)
            run.check(f"{label}_document_loaded", bool(loaded.get("doc_id")))
            source["doc_id"] = loaded.get("doc_id")
            reads.append((source, at))
        grant = {"namespace": source["namespace"], "subject": reader, "role": "viewer"}
        kept = await granted(run, REVIEWER, "grants.create", **grant)
        run.check(f"{label}_reader_granted_viewer", kept.get("role") == "viewer")
        sources.append(source)
    if REVOKED in run.args.stage:
        await grant_the_other_reader(run, sources)

    def viewer_of_each(listed: dict[str, Any]) -> bool:
        roles = [(listed.get(source["namespace"]) or {}).get("role") for source in sources]
        return roles == ["viewer"] * len(sources)

    listed = await run.shown(lambda: run.collection_list(READER), viewer_of_each)
    if not run.check("reader_lists_the_three_collections", viewer_of_each(listed)):
        detail = "not_visible_in_time: the three collections as the reader lists them"
        raise run.Stop("failed", detail)

    async def document_at(at: dict[str, Any]) -> dict[str, Any]:
        """The reader's read of one document, empty while Loom refuses it for the
        reader's role: the process that answers may not hold the grant yet."""
        answer = await run.send(READER, "knowledge.get", **at)
        return {} if answer.denied else run.accepted(answer, f"knowledge.get as {READER}")

    read = True
    for source, at in reads:

        def loaded_one(got: dict[str, Any], doc_id: Any = source["doc_id"]) -> bool:
            return bool(got.get("found")) and got.get("doc_id") == doc_id

        got = await run.shown(lambda at=at: document_at(at), loaded_one)
        source["revision"] = got.get("revision")
        read = read and loaded_one(got) and source["revision"] is not None
    run.check("reader_reads_each_document", read)
    run.entry().update(sources=sources, source_unavailable=missing)


async def grant_the_other_reader(run: Any, sources: list[dict[str, Any]]) -> None:
    """With the stage `revoked-access`: the reviewer grants the curator `viewer` on every
    collection but the one the stage revokes. The curator is the reader who never held
    that grant."""
    apart = run.fixture[FIXTURE_FILES[0]]["questions"][0]["audience"][1]
    for source in sources:
        if source["name"] != apart:
            grant = {"subject": run.subjects[NEVER], "role": "viewer"}
            await granted(run, REVIEWER, "grants.create", namespace=source["namespace"], **grant)


# ---- the two replies ---------------------------------------------------------------------


def held(run: Any) -> dict[str, dict[str, Any]]:
    """What `setup` recorded for each collection, by its fixture name, with its document
    as the case holds it."""
    case = run.fixture[FIXTURE_FILES[0]]
    documents = {found["name"]: found["documents"][0] for found in case["collections"]}
    recorded = run.entry(SETUP)["sources"]
    return {found["name"]: {**found, "document": documents[found["name"]]} for found in recorded}


def address(source: dict[str, Any]) -> tuple[str, str]:
    """Where a hit or a receipt of a collection's document is filed: the collection and
    the document's source URI."""
    return source["namespace"], source["document"]["source_uri"]


def outside_first(run: Any) -> list[str]:
    """The fixture names of the collections outside the first question's audience: the
    reader may read them and the first reply may not use them."""
    case = run.fixture[FIXTURE_FILES[0]]
    audience = case["questions"][0]["audience"]
    return [found["name"] for found in case["collections"] if found["name"] not in audience]


def counted(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


async def begin(
    run: Any, question: dict[str, Any], prefix: str, session: str, role: str = READER
) -> str:
    """Open a run of `role` in the team namespace, with a new client: a reply keeps
    nothing of an earlier one. The write is sent once: with no usable answer no run id
    was read, and the stage fails."""
    stale = run.agents[role]
    run.agents[role] = run.client(role)
    await stale.close()
    answer = await run.send(role, "run.begin", goal=question["text"], session_id=session)
    run_id = str(run.accepted(answer, f"run.begin as {role}").get("run_id") or "")
    got: dict[str, Any] = {}
    if run_id:
        got = await run.shown(
            lambda: run.call(role, "run.get", run_id=run_id), lambda got: bool(got.get("found"))
        )
    if not run.check(f"{prefix}run_opened_in_the_team_namespace", bool(got.get("found"))):
        raise run.Stop("failed", "run.begin: no run of the team namespace was read")
    return run_id


async def listed_audience(
    run: Any, question: dict[str, Any], sources: dict[str, dict[str, Any]], prefix: str
) -> list[str]:
    """The collections of `question`'s audience, in the audience's order, once the
    reader's list shows every collection of the run. It shows the ones outside the
    audience too: that is what makes them readable by the requester."""
    names = [source["namespace"] for source in sources.values()]

    def every(listed: dict[str, Any]) -> bool:
        return all(name in listed for name in names)

    listed = await run.shown(lambda: run.collection_list(READER), every)
    if not run.check(f"{prefix}audience_collections_listed", every(listed)):
        raise run.Stop("failed", "not_visible_in_time: the collections as the reader lists them")
    return [sources[name]["namespace"] for name in question["audience"]]


async def search(
    run: Any, question: dict[str, Any], names: list[str], run_id: str = "", role: str = READER
) -> list[dict[str, Any]]:
    """The hits of one search of exactly the collections `names` as `role`, labelled with
    `run_id` when one is given: the first is the request's namespace and the others are
    named beside it. A collection outside `names` is in neither field. With one
    collection the second field is empty and the scope decides, so every search sends
    `namespace_scope: "this"`: the default would search the caller's other namespaces."""
    fields = {"namespace": names[0], "namespaces": names[1:], "query": question["text"]}
    found = await granted(run, role, "knowledge.search", label_run=run_id, **fields, **SEARCH)
    return list(found.get("results") or [])


def cite(
    question: dict[str, Any], hits: list[dict[str, Any]], sources: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each part of `question` as the hits support it. A part is `cited` when a hit is
    of the collection and the document the case requires and holds the required quote
    whole; it then names both and the revision the hit carries. Otherwise the part
    reads `no_evidence`."""
    parts = []
    for asked in question["parts"]:
        requires = asked["requires"]
        at = address(sources[requires["collection"]])
        hit = next(
            (
                hit
                for hit in hits
                if (hit.get("namespace"), hit.get("source_uri")) == at
                and requires["quote"] in str(hit.get("content") or "")
            ),
            None,
        )
        part = {"part": asked["part"], "state": "cited" if hit else "no_evidence"}
        if hit:
            names = {"collection": requires["collection"], "document": requires["document"]}
            part.update(names, revision=hit.get("revision"))
        parts.append(part)
    return parts


def report_of(
    question: dict[str, Any], parts: list[dict[str, Any]], sources: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """The reply: each part with its state and, for a cited part, the collection, the
    document's source URI, the revision and the quote."""
    quotes = {asked["part"]: asked["requires"]["quote"] for asked in question["parts"]}
    said = []
    for part in parts:
        entry = {"part": part["part"], "state": part["state"]}
        if part["state"] == "cited":
            collection, document = address(sources[part["collection"]])
            entry.update(collection=collection, document=document, revision=part["revision"])
            entry["quote"] = quotes[part["part"]]
        said.append(entry)
    return {"question": question["id"], "parts": said}


def identity(source: dict[str, Any]) -> list[str]:
    """Every text that would name a collection's source in a reply: its two names, its
    document's ids, source URI and title, and each line of the document."""
    document = source["document"]
    lines = [line.strip("# ") for line in document["text"].splitlines()]
    names = [source["name"], source["namespace"], document["id"], source["doc_id"]]
    return [text for text in (*names, document["source_uri"], document["title"], *lines) if text]


async def complete(
    run: Any, run_id: str, session: str, report: str, prefix: str, role: str = READER
) -> None:
    """Close the run of `role` with the reply as its final response, once. A call that
    got no usable answer is not sent again: the run's own read says whether it closed."""
    closing = {"run_id": run_id, "session_id": session, "final_response": report}
    answer = await run.send(role, "run.complete", status="completed", outcome="none", **closing)
    if answer.refused:
        run.accepted(answer, f"run.complete as {role}")
    name = f"{prefix}run_completed_with_the_report"
    await closed_with(run, lambda: run.call(role, "run.get", run_id=run_id), report, name, answer)


async def closed_with(run: Any, read: Any, report: str, name: str, answer: Any) -> None:
    """The check `name`: the run's own record, as `read` gives it, is completed with
    `report` as its final response. `answer` is how the `run.complete` ended."""

    def closed(got: dict[str, Any]) -> bool:
        row = got.get("run") or {}
        return (row.get("status"), row.get("final_response")) == ("completed", report)

    got = await run.shown(read, closed)
    lost = "" if answer.status == 200 else f"run.complete got no usable answer: {answer.text}"
    run.check(name, closed(got), lost, answer.request_id)


async def relied(
    run: Any,
    run_id: str,
    cited: list[dict[str, Any]],
    sources: dict[str, dict[str, Any]],
    role: str = READER,
    names: list[str] | None = None,
) -> dict[str, Any]:
    """What the run was served, as `role` reads `run.reliance` in the team namespace for
    the collections `names`, by default those of this run. A receipt is written after
    its search answered, so the read is repeated until it lists a document for each
    cited part. An answer that names `namespaces` among the arguments it ignored read
    the run's namespace alone: nothing is concluded from it, and the stage ends
    `unavailable`."""
    names = names or [source["namespace"] for source in sources.values()]
    wanted = {address(sources[part["collection"]]) for part in cited}

    def ignored(got: dict[str, Any]) -> bool:
        return "namespaces" in (got.get("ignored_args") or [])

    def listed(got: dict[str, Any]) -> bool:
        items = [item for item in got.get("items") or [] if item.get("kind") == "document"]
        return ignored(got) or wanted <= {
            (item.get("namespace"), item.get("key")) for item in items
        }

    got = await run.shown(
        lambda: granted(run, role, "run.reliance", run_id=run_id, namespaces=names), listed
    )
    if ignored(got):
        detail = "run.reliance ignored namespaces: the server read the run's namespace alone"
        raise run.Stop("unavailable", detail)
    return dict(got)


def receipts_of(
    got: dict[str, Any], cited: list[dict[str, Any]], sources: dict[str, dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    """Why one `run.reliance` answer is not the one expected, '' when it is, and the
    receipt of each cited part it lists as expected: one document under the part's
    collection, at the one revision that the reader's own read of the document and the
    hit both carry. The answer lists no other document. One that is cut or names no
    run is never read as an absence."""
    if not got.get("found") or got.get("truncated"):
        return ("truncated" if got.get("truncated") else "not_found"), []
    documents = [item for item in got.get("items") or [] if item.get("kind") == "document"]
    receipts: list[dict[str, Any]] = []
    # How many cited parts the answer lists as cited: two parts may cite one document.
    met = 0
    for part in cited:
        source = sources[part["collection"]]
        found = [
            item
            for item in documents
            if (item.get("namespace"), item.get("key")) == address(source)
        ]
        revisions = (found[0].get("revisions") or []) if len(found) == 1 else []
        versions = [version for held in revisions for version in held.get("versions") or []]
        if versions == [str(source["revision"])] == [str(part["revision"])]:
            names = {"collection": part["collection"], "document": part["document"]}
            receipt = {**names, "revision": source["revision"], "read": RECEIPTS}
            receipts += [] if receipt in receipts else [receipt]
            met += 1
    if met == len(cited) and len(receipts) == len(documents):
        return "", receipts
    seen = ", ".join(f"{item.get('namespace')} {item.get('key')}" for item in documents)
    return f"{met} of {len(cited)} as cited; documents listed: {seen or 'none'}", receipts


def under(got: dict[str, Any], names: list[str]) -> int:
    """How many items of a reliance answer are filed under the collections `names`."""
    return sum(1 for item in got.get("items") or [] if item.get("namespace") in names)


async def reply(run: Any, question: dict[str, Any], prefix: str, tag: str) -> dict[str, Any]:
    """One reply of the reader to `question`, in a run of its own: the search of the
    question's audience labelled with the run, the parts the hits support, the report
    as the run's final response, and the run's receipts. A part is expected `cited`,
    and `no_evidence` when its collection did not deliver. Returns the count of hits
    outside the audience, the parts, and the reliance answer when it lists what was
    cited: an absence is read from no other answer."""
    sources = held(run)
    session = f"kf-{run.run_id}-two-source-{tag}"
    run_id = await begin(run, question, prefix, session)
    run.result["runs"][run.stage] = {"run_id": run_id}
    run.entry()["run_id"] = run_id
    names = await listed_audience(run, question, sources, prefix)
    # Inside the run no other read is labelled: a document's own read leaves a receipt
    # too, so the revisions compared with are the ones `setup` read.
    hits = await search(run, question, names, run_id)
    stray = [hit for hit in hits if hit.get("namespace") not in names]
    run.check(f"{prefix}no_hit_outside_the_audience", not stray, f"{len(stray)} hit(s)")
    parts = cite(question, hits, sources)
    run.entry().update(question=question["id"], searched=list(question["audience"]), parts=parts)
    served = ", ".join(f"{hit.get('namespace')} {hit.get('source_uri')}" for hit in hits)
    for part, asked in zip(parts, question["parts"], strict=True):
        source = sources[asked["requires"]["collection"]]
        expected = "cited" if source["delivered"] else "no_evidence"
        as_read = part["state"] != "cited" or part["revision"] == source["revision"]
        met = part["state"] == expected and as_read
        detail = "" if met else f"{part['state']}; hits: {served or 'none'}"
        run.check(f"{prefix}part_{part['part']}_{expected}", met, detail)
        run.say(f"{part['part']}: {part['state']}")
    report = report_of(question, parts, sources)
    outside = [name for name in sources if name not in question["audience"]]
    if outside:
        said = [str(value) for entry in report["parts"] for value in entry.values()]
        named = [text for name in outside for text in identity(sources[name])]
        clean = not any(text in value for text in named for value in said)
        run.check("report_names_nothing_of_the_third_collection", clean)
    await complete(run, run_id, session, json.dumps(report), prefix)
    cited = [part for part in parts if part["state"] == "cited"]
    got = await relied(run, run_id, cited, sources)
    wrong, receipts = receipts_of(got, cited, sources)
    run.check(f"{prefix}each_cited_revision_is_listed_under_its_collection", not wrong, wrong)
    run.entry()["receipts"] = receipts
    return {"hits": len(stray), "parts": parts, "relied": None if wrong else got}


async def report_run(run: Any) -> None:
    """The reader answers the first question from the two collections of its audience.
    The third collection is named in no field of the search, though the reader may
    read it: the reply holds no passage of it, and the run's receipts none either."""
    question = run.fixture[FIXTURE_FILES[0]]["questions"][0]
    found = await reply(run, question, "", "report")
    sources, apart = held(run), outside_first(run)
    receipts = None
    if found["relied"] is not None:
        receipts = under(found["relied"], [sources[name]["namespace"] for name in apart])
        run.check("no_receipt_outside_the_audience", receipts == 0, counted(receipts, "receipt"))
    counts = {"collection": ", ".join(apart), "hits": found["hits"], "receipts": receipts}
    run.entry()["outside_audience"] = counts
    read = "receipts not read" if receipts is None else counted(receipts, "receipt")
    run.say(f"{counts['collection']}: {counted(found['hits'], 'hit')}, {read}")


async def wider_reply(run: Any) -> None:
    """The same reader, with the same grants, answers the second question, whose
    audience holds the third collection: this reply cites it once, and its run's
    receipts list its document. The first reply is then read again without a label,
    so the first run gains no receipt: the same search gives the same parts and no
    passage of the third collection, and the first run's receipts are as they were."""
    first, question = run.fixture[FIXTURE_FILES[0]]["questions"][:2]
    found = await reply(run, question, "wider_", "wider")
    sources, apart = held(run), outside_first(run)
    third = [sources[name]["namespace"] for name in apart]
    citations = sum(1 for part in found["parts"] if part.get("collection") in apart)
    receipts = None if found["relied"] is None else under(found["relied"], third)
    read = "receipts not read" if receipts is None else counted(receipts, "receipt")
    said = f"{counted(citations, 'citation')}, {read}"
    run.check("wider_reply_cites_the_third_collection_once", (citations, receipts) == (1, 1), said)
    run.entry()["third_collection"] = {"citations": citations, "receipts": receipts}

    before = run.entry(REPORT)
    names = [sources[name]["namespace"] for name in first["audience"]]
    hits = await search(run, first, names)
    same = cite(first, hits, sources) == before["parts"]
    same = same and all(hit.get("namespace") in names for hit in hits)
    run.check("first_reply_unchanged_by_the_wider_one", same)
    cited = [part for part in before["parts"] if part["state"] == "cited"]
    got = await relied(run, before["run_id"], cited, sources)
    wrong, again = receipts_of(got, cited, sources)
    kept = not wrong and again == before["receipts"] and under(got, third) == 0
    run.check("first_run_receipts_unchanged_by_the_wider_one", kept, wrong)
    run.entry()["first_reply_unchanged"] = same and kept
    run.say(f"{', '.join(apart)}: {said}")


# ---- the stage `revoked-access` ------------------------------------------------------------


async def refusals_in_a_row(until: Any, read: Any) -> tuple[Any, int, bool]:
    """The wait after a revoke: `read` is sent with the bounded poll `until` until it was
    refused `REFUSALS` times in a row. A read that is served, or that got no usable
    answer, starts the count again: a server process that has not read the revoke yet
    still serves. Returns the last answer, the wait in milliseconds and whether the
    count was reached."""
    row = 0

    def refused(answer: Any) -> bool:
        nonlocal row
        row = row + 1 if answer.refused else 0
        return row >= REFUSALS

    got: tuple[Any, int, bool] = await until(read, refused)
    return got


def routed(run: Any, answer: Any, accepted: Any) -> Any:
    """`answer`, the end of a call that names the revoked collection, as the stage counts
    and compares it. `accepted` reads an answer that must be a success: a refusal it
    reads as an op this build or this connection does not route is not a refusal of the
    caller, and ends the stage `unavailable`."""
    if answer.refused:
        try:
            accepted(answer)
        except run.Stop as stop:
            if stop.status == "unavailable":
                raise
    return answer


async def outcome(run: Any, role: str, op: str, /, **fields: Any) -> Any:
    """How a call of `role` over HTTP that names the revoked collection ended."""
    answer = await run.send(role, op, **fields)
    return routed(run, answer, lambda answer: run.accepted(answer, f"{op} as {role}"))


def all_but_one(run: Any, source: dict[str, Any]) -> Any:
    """The test a list of collections passes when it shows every collection of the run
    but the one of `source`: what each reader of the stage lists once the revoke is
    read. A list that lacks another collection is of a server process that does not
    hold the caller's grants yet: it may lack the revoked one too, and shows no revoke."""
    every = [found["namespace"] for found in held(run).values()]
    others = [name for name in every if name != source["namespace"]]
    return lambda listed: [name for name in every if name in listed] == others


async def revoke(run: Any, source: dict[str, Any]) -> None:
    """The reviewer revokes the reader's grant on the collection of `source`, once, and
    the stage waits until the reader's read of its document was refused five times in
    a row. A revoke that got no usable answer is not sent again: the reader's list
    says whether the grant went, once it shows every other collection of the run. The
    stage fails when the wait ends without the five refusals, and names how the last
    read ended."""
    namespace, uri = address(source)
    answer = await run.send(
        REVIEWER, "grants.revoke", namespace=namespace, subject=run.subjects[READER]
    )
    if answer.status == 200 or answer.refused:
        gone = run.accepted(answer, f"grants.revoke as {REVIEWER}").get("revoked") is True
    else:
        _, _, gone = await run.until(lambda: run.collection_list(READER), all_but_one(run, source))
        run.say("grants.revoke got no usable answer; the reader's list says whether it went")
    lost = "" if answer.status == 200 else answer.text
    if not run.check("reader_grant_revoked", gone, lost, answer.request_id):
        raise run.Stop("failed", "grants.revoke: the reader's grant was not revoked")
    last, waited, enforced = await refusals_in_a_row(
        run.until,
        lambda: outcome(run, READER, "knowledge.get", namespace=namespace, source_uri=uri),
    )
    run.entry()["wait_ms"] = waited
    name = "reader_read_refused_five_times_in_a_row"
    if not run.check(name, enforced, last.text, last.request_id):
        raise run.Stop("failed", f"the revoke was not enforced within the wait: {last.text}")


def refusal(run: Any, answer: Any) -> dict[str, Any]:
    """How a call ended, in the form two readers are compared in: the status, the code
    and the message, in which each run id, subject and collection name of the run
    reads as a mark. Over MCP the message is the tool result's `error`."""
    said = str(answer.detail.get("message") or answer.detail.get("error") or "")
    words = [(name, "<collection>") for name in run.result["run"].get("collections", [])]
    words += [(subject, "<subject>") for subject in run.subjects.values()]
    words += [(found["run_id"], "<run>") for found in run.result["runs"].values()]
    for word, mark in sorted(words, key=lambda found: -len(found[0])):
        said = said.replace(word, mark) if word else said
    return {"status": answer.status, "code": answer.code, "message": said}


def replied(
    run: Any,
    run_id: str,
    names: list[str],
    hits: list[dict[str, Any]],
    parts: list[dict[str, Any]],
    answers: list[Any],
) -> dict[str, Any]:
    """One reader's reply after the revoke: its run, the collections of the audience it
    still reads, the hits, the parts, how its calls that name the revoked collection
    ended, and under `compared` what must equal the other reader's: the parts, each of
    those calls and the count of hits per collection."""
    counts = {
        name: sum(1 for hit in hits if hit.get("namespace") == found["namespace"])
        for name, found in held(run).items()
    }
    ended = [refusal(run, answer) for answer in answers]
    compared = {"report": parts, "refusals": ended, "hits": counts}
    found = {"run_id": run_id, "names": names, "hits": hits, "parts": parts}
    return {**found, "answers": answers, "compared": compared}


async def reply_after(
    run: Any, role: str, name: str, question: dict[str, Any], source: dict[str, Any]
) -> dict[str, Any]:
    """The reply of `role` to `question` over HTTP after the revoke, in a new run with
    a new client: the labelled search of the audience collections its own list shows
    once it shows every collection of the run but the revoked one, the report as the
    run's final response, and then two calls that name the revoked collection: a
    search with it in `namespaces` and a read of its document. The stage fails when
    the wait ends without such a list, before a search is sent from another one."""
    sources = held(run)
    session = f"kf-{run.run_id}-two-source-{name.replace('_', '-')}"
    run_id = await begin(run, question, f"{name}_", session, role)
    run.result["runs"][name] = {"run_id": run_id}
    namespace, uri = address(source)
    listed, _, seen = await run.until(lambda: run.collection_list(role), all_but_one(run, source))
    if not seen:
        detail = f"not_visible_in_time: the collections as the {role} lists them after the revoke"
        raise run.Stop("failed", detail)
    names = [sources[found]["namespace"] for found in question["audience"]]
    names = [found for found in names if found in listed]
    hits = await search(run, question, names, run_id, role)
    parts = cite(question, hits, sources)
    report = json.dumps(report_of(question, parts, sources))
    await complete(run, run_id, session, report, f"{name}_", role)
    asked = {"namespace": names[0], "namespaces": [namespace], "query": question["text"]}
    answers = [
        await outcome(run, role, "knowledge.search", **asked, **SEARCH),
        await outcome(run, role, "knowledge.get", namespace=namespace, source_uri=uri),
    ]
    return replied(run, run_id, names, hits, parts, answers)


async def judged(
    run: Any,
    readers: list[dict[str, Any]],
    question: dict[str, Any],
    source: dict[str, Any],
    over: str = HTTP,
) -> None:
    """What the reader's reply after the revoke shows on the transport `over`, beside the
    reply of the reader who never held the grant. The reader's report cites every part
    but the one that needs the revoked collection; no hit, citation or source address
    is of that collection; each call that names it was refused; the two replies are
    equal; and the reviewer's `run.reliance` of the reader's run, which names the
    revoked collection beside the ones of the audience the reader still reads, lists
    each document the report cites and nothing under the revoked collection. A run over
    MCP that holds no receipt at all shows no absence: its last check is not made."""
    mine, other = readers
    sources, apart = held(run), source["name"]
    report, nothing, refused, equal, no_receipt = (
        name if over == HTTP else f"{over}_{name}" for name in JUDGED
    )
    needs = [asked["requires"] for asked in question["parts"]]
    expected = ["no_evidence" if found["collection"] == apart else "cited" for found in needs]
    states = [part["state"] for part in mine["parts"]]
    run.check(report, states == expected, ", ".join(states))
    quote = next(found["quote"] for found in needs if found["collection"] == apart)
    namespace, uri = address(source)
    served = [hit for hit in mine["hits"] if of_the_source(hit, (namespace, uri), quote)]
    count = len(served) + sum(1 for part in mine["parts"] if part.get("collection") == apart)
    run.check(nothing, count == 0, counted(count, "hit"))
    ended = ", ".join(answer.text for answer in mine["answers"])
    run.check(refused, all(answer.refused for answer in mine["answers"]), ended)
    differs = [name for name, value in mine["compared"].items() if value != other["compared"][name]]
    same = run.check(equal, not differs, ", ".join(differs))

    cited = [part for part in mine["parts"] if part["state"] == "cited"]
    got = await relied(run, mine["run_id"], cited, sources, REVIEWER, [*mine["names"], namespace])
    receipts: Any = under(got, [namespace])
    if over == MCP and got.get("found") and not got.get("truncated") and not got.get("items"):
        receipts = NOT_RECORDED
        run.entry()["not_made"].append({"check": no_receipt, "reason": NOT_RECORDED})
    else:
        # An answer that is cut, names no run or lacks a cited document shows no absence.
        wrong, _ = receipts_of(got, cited, sources)
        run.check(no_receipt, not wrong and receipts == 0, counted(receipts, "receipt"))
    last = mine["answers"][-1]
    read = {"status": last.status, "code": last.code}
    read["as"] = "never_granted" if same else "another_answer"
    shown = {"hits_from_revoked": count, "refused_read": read, "receipts_in_revoked": receipts}
    run.entry()[over] = {**shown, "report": mine["parts"]}
    run.say(f"{over}: hits_from_revoked: {count}")
    run.say(f"{over}: get: {last.text}, {'' if same else 'not '}as never granted")
    run.say(f"{over}: receipts_in_revoked: {receipts}")


def of_the_source(hit: dict[str, Any], at: tuple[str, str], quote: str) -> bool:
    """Whether a hit is of the collection or the source URI `at`, or holds `quote`."""
    named = hit.get("namespace") == at[0] or hit.get("source_uri") == at[1]
    return named or quote in str(hit.get("content") or "")


# ---- the stage over MCP --------------------------------------------------------------------


async def document_hits(session: Any, question: dict[str, Any]) -> list[dict[str, Any]]:
    """The document hits of one `loom_search` of `question` in `session`. The call names
    no namespace and no scope: the server reads the collections the caller's grants
    reach, which is where a grant that was revoked would still be read."""
    named = {name: value for name, value in session.identity.items() if name != "namespace"}
    asked = {**named, "query": question["text"], **MCP_SEARCH}
    answer = await session.tool(SEARCH_OP, SEARCH_TOOL, asked)
    found = session.accepted(answer, SEARCH_OP)
    return list((found.get("knowledge") or {}).get("results") or [])


async def control_passage(run: Any, question: dict[str, Any], source: dict[str, Any]) -> bool:
    """Before the revoke, in a session of its own: whether the reader's `loom_search`
    serves the passage of the collection of `source` that the question requires.
    Without it no hit of that collection after the revoke would show anything, so every
    check of the MCP half is then listed as not made and the half sends nothing more."""
    needs = [asked["requires"] for asked in question["parts"]]
    quote = next(found["quote"] for found in needs if found["collection"] == source["name"])
    session = await run.mcp_session(READER, run.stage)
    try:
        hits = await document_hits(session, question)
    finally:
        await session.close()
    served = any(
        (hit.get("namespace"), hit.get("source_uri")) == address(source)
        and quote in str(hit.get("content") or "")
        for hit in hits
    )
    if not served:
        names = [f"{name}_{MCP}{check}" for _, name in READERS for check in (OPENED, COMPLETED)]
        names += [f"{MCP}_{name}" for name in JUDGED]
        run.entry()["not_made"] += [{"check": name, "reason": NOT_SERVED} for name in names]
        run.say(f"{MCP}: not made: the search did not serve the passage before the revoke")
    return served


async def reply_over_mcp(
    run: Any, role: str, name: str, question: dict[str, Any], source: dict[str, Any]
) -> dict[str, Any]:
    """The reply of `role` to `question` over MCP after the revoke, in a session of its
    own: a run opened through `loom_op`, one `loom_search`, the report built from its
    document hits as the run's final response, and a read of the revoked collection's
    document through `loom_op`. Each write is sent once."""
    sources = held(run)
    label = f"kf-{run.run_id}-two-source-{name.replace('_', '-')}"
    namespace, uri = address(source)
    session = await run.mcp_session(role, run.stage)
    try:
        began = await session.must("run.begin", goal=question["text"], session_id=label)
        run_id = str(began.get("run_id") or "")

        async def record() -> dict[str, Any]:
            return dict(await session.must("run.get", run_id=run_id))

        got = await run.shown(record, lambda got: bool(got.get("found"))) if run_id else {}
        if not run.check(f"{name}{OPENED}", bool(got.get("found"))):
            raise run.Stop("failed", "run.begin over MCP: no run of the team namespace was read")
        run.result["runs"][name] = {"run_id": run_id}
        hits = await document_hits(session, question)
        parts = cite(question, hits, sources)
        report = json.dumps(report_of(question, parts, sources))
        closing = {"run_id": run_id, "session_id": label, "final_response": report}
        closed = await session.call("run.complete", status="completed", outcome="none", **closing)
        if closed.refused:
            session.accepted(closed, "run.complete")
        await closed_with(run, record, report, f"{name}{COMPLETED}", closed)
        read = await session.call("knowledge.get", namespace=namespace, source_uri=uri)
        routed(run, read, lambda answer: session.accepted(answer, "knowledge.get"))
    finally:
        await session.close()
    names = [sources[found]["namespace"] for found in question["audience"]]
    names = [found for found in names if found != namespace]
    return replied(run, run_id, names, hits, parts, [read])


async def revoked_access(run: Any) -> None:
    """The reviewer revokes the reader's grant on the second collection of the first
    question's audience between two fresh runs. The reader then asks the first
    question again, with the text of `report_run`, and so does the curator, who never
    held that grant: the two replies are equal, and nothing of the revoked collection
    reaches the reader as a passage, a citation, a source address or a receipt. The
    reviewer's `run.reliance` of the run before the revoke lists that collection's
    document, so the read that lists none after it sees the collection. With
    `--transport mcp` the two readers then reply over MCP as well, when the reader's
    search served the revoked collection's passage before the revoke."""
    question, sources = run.fixture[FIXTURE_FILES[0]]["questions"][0], held(run)
    source = sources[question["audience"][1]]
    run.entry().update(revoked=source["name"], wait_ms=None, not_made=[])
    transports = run.result["coverage"][COVERAGE]["transports"] = [HTTP]
    but_one = all_but_one(run, source)
    listed = await run.shown(lambda: run.collection_list(NEVER), but_one)
    name = "never_granted_reader_lists_every_collection_but_the_one_revoked"
    if not run.check(name, but_one(listed)):
        raise run.Stop("failed", "not_visible_in_time: the collections as the curator lists them")
    over_mcp = run.mcp_session is not None and await control_passage(run, question, source)
    await revoke(run, source)
    readers = [await reply_after(run, role, name, question, source) for role, name in READERS]
    await judged(run, readers, question, source)
    if over_mcp:
        transports.append(MCP)
        readers = [
            await reply_over_mcp(run, role, f"{name}_{MCP}", question, source)
            for role, name in READERS
        ]
        await judged(run, readers, question, source, MCP)
    before = run.entry(REPORT)
    cited = [part for part in before["parts"] if part.get("collection") == source["name"]]
    earlier = await relied(run, before["run_id"], cited, sources, REVIEWER, [source["namespace"]])
    wrong, _ = receipts_of(earlier, cited, sources)
    name = "run_before_the_revoke_lists_the_revoked_collections_document"
    run.check(name, not wrong, wrong)
