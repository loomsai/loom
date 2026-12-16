"""The MCP half of the knowledge factory example: a session that calls Loom over MCP by
operation name, and the stage `mcp_run`, which repeats the fresh run of the default loop
through it with the reporter's token.

`knowledge_factory.py run --transport mcp` loads this module and runs `mcp_run` after
`evidence`. The reader opens a run, is served the published definition by the
`loom_search` tool, reads the procedure and its personal request through `loom_op`,
writes the report the fresh run wrote and closes the run. It then reads the revision
Loom recorded for the MCP run, which must be the one the fresh run was served over
HTTP, and files the first run's report again, which must answer that report and file
no second one. The result's `reach` lists each operation the stage called with the tool
that carried it.

A session is JSON-RPC 2.0 posted to `/mcp` with the SDK's own transport, on a client
built for the role. The module imports the standard library and the SDK only, and takes
everything else from the run it is given.
"""

from __future__ import annotations

import asyncio
from typing import Any

from loom import LoomError, RateLimited
from loom.transport import Transport

# Relative to `knowledge_factory_fixture/`: what a run with `--transport mcp` adds to the
# default loop's expected result.
FIXTURE_FILES = ("stage-mcp-run/expected.json",)
# Every op the stage calls, with the request fields it sends beside the identity. A run
# that runs the stage asks the deployment for each in preflight. Over MCP `search.query`
# is the `loom_search` tool and the others go through `loom_op`; `knowledge.reports.list`
# is the reviewer's, over HTTP, as is the reader's `run.get` of the fresh run.
NEEDS: dict[str, list[str]] = {
    "run.begin": ["goal"],
    "search.query": ["query", "namespace_scope", "recipe", "bodies"],
    "memory.get": ["memory_key"],
    "run.complete": ["run_id", "status", "outcome", "memories_used"],
    "run.reliance": ["run_id"],
    "run.get": ["run_id"],
    "knowledge.reports.submit": [
        "run_id",
        "kind",
        "target_kind",
        "target_key",
        "target_version",
        "target_sha256",
        "problem",
        "evidence",
    ],
    "knowledge.reports.get": ["report_id"],
    "knowledge.reports.list": ["target_kind", "target_key"],
}
# The endpoint, posted with no query string: the deployment's default toolset and
# schema profile.
PATH = "/mcp"
SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL = "2025-06-18"
CLIENT = {"name": "loom-knowledge-factory-example", "version": "1"}
OP_TOOL, SEARCH_TOOL, SEARCH_OP = "loom_op", "loom_search", "search.query"
# What `loom_op` answers for an operation the connection does not route: a build that
# lacks it, or a deployment whose default toolset routes reads only.
UNKNOWN_OP = "UNKNOWN_OP"
STAGE, FRESH = "mcp_run", "run_2"
REVIEWER, READER = "reviewer", "reporter"
# The search of the stage beside its question: this namespace only, the recipe that
# calls no model, and the whole value of a governed hit.
SEARCH: dict[str, Any] = {"namespace_scope": "this", "recipe": "fast", "bodies": "unit"}
NOT_RECORDED = "not_recorded"
ONE_REVISION = "one_revision_on_both_transports"
# The rate limiter refuses a call before it runs. Over HTTP the SDK waits the time a 429
# names and sends the call again, for at most this many seconds of waits a call. A
# refusal that arrives as a tool result gets the same wait and the same bound here.
RATE_LIMITED = RateLimited.code
RATE_WAITS_S = Transport.DEFAULT_RATELIMIT_MAX_WAIT_S


def rate_wait(answer: Any, waited: float) -> float:
    """The seconds to wait before the tool call that ended as `answer` is sent again,
    `waited` seconds of waits into it: the wait the refusal names, or the SDK's wait
    for a 429 that names none when the refusal names none or a shorter one. 0 for an
    answer that is not the rate limiter's refusal, and once the waits are spent: the
    refusal is then the call's answer."""
    left = RATE_WAITS_S - waited
    if not (answer.refused and answer.code == RATE_LIMITED) or left <= 0:
        return 0.0
    least = RateLimited.retry_after_s
    named = answer.detail.get("retry_after_s")
    number = isinstance(named, (int, float)) and not isinstance(named, bool)
    return min(float(named) if number and named > least else least, left)


def status_in(value: Any, low: int, high: int) -> int:
    """`value` when it is a status from `low` up to `high`, else 0."""
    whole = isinstance(value, int) and not isinstance(value, bool)
    return int(value) if whole and low <= value < high else 0


def framed(run: Any, body: dict[str, Any]) -> Any:
    """One JSON-RPC answer as the entry's `Answer`: the frame's `result` as the body.
    An error frame is no usable answer, and the server may have acted: its status is
    the one its data names from 500 up, else 0, and its code the data's, else the
    frame's own number."""
    error = body.get("error")
    if isinstance(error, dict):
        data = error.get("data")
        data = dict(data) if isinstance(data, dict) else {}
        code = str(data.get("code") or f"JSONRPC_{error.get('code')}")
        return run.Answer({}, status_in(data.get("status"), 500, 600), code, detail=data)
    result = body.get("result")
    if not isinstance(result, dict):
        return run.Answer({}, 0, "INVALID_RESPONSE")
    return run.Answer(result, 200)


def tool_answer(run: Any, answer: Any) -> Any:
    """The answer of a `tools/call`: the operation's answer, which is the result's
    structured content, or for a result with the error flag the operation's refusal,
    with the code and the status the content names, 400 when it names none from 400 to
    499. Over MCP an answer leaves out every empty value, so a reader of it takes an
    absent key as empty."""
    if answer.status != 200:
        return answer
    content = answer.data.get("structuredContent")
    body = dict(content) if isinstance(content, dict) else {}
    if not answer.data.get("isError"):
        return run.Answer(body, 200)
    status = status_in(body.get("status"), 400, 500) or 400
    return run.Answer({}, status, str(body.get("code") or ""), detail=body)


def text_of(answer: Any) -> str:
    """The text of the answer of a `tools/call`: its text blocks, one under the other.
    Empty for an answer that carries none."""
    content = answer.data.get("content")
    blocks = content if isinstance(content, list) else []
    return "\n".join(str(block.get("text") or "") for block in blocks if isinstance(block, dict))


def accepted(run: Any, answer: Any, what: str) -> dict[str, Any]:
    """The body of an MCP answer that must be a success. An operation the connection
    does not route ends the stage `unavailable`, as an endpoint that is absent does;
    any other refusal, and a call that got no usable answer, fails it."""
    if answer.code == UNKNOWN_OP:
        raise run.Stop("unavailable", f"{what}: {answer.text}", answer.request_id)
    return dict(run.accepted(answer, what))


class Session:
    """One MCP session of one role: its requests are numbered from 1, carry the
    session's id, the first one included, and are sent once, but for one the rate
    limiter refused, which ran nothing. Every call names the org,
    the team namespace and the role's agent under the arguments given, so none relies
    on a default the session would fill. The session is not ended: its client is
    closed, and the run the server opened for it stays open until the idle sweep."""

    def __init__(self, run: Any, role: str, session_id: str) -> None:
        self.run, self.role, self.id = run, role, session_id
        self.agent = run.client(role)
        self.identity = {"org": run.args.org, "namespace": run.team, "agent": run.AGENTS[role]}
        self.sent = 0
        self.protocol = ""
        # The text of the last tool result: what a client that shows no structured
        # content reads.
        self.text = ""

    async def close(self) -> None:
        await self.agent.close()

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        """One request as it ended. The transport raises for a status other than 200,
        which is read as over HTTP."""
        self.sent += 1
        envelope = {"jsonrpc": "2.0", "id": self.sent, "method": method, "params": params}
        try:
            got = await self.agent.transport.post_with_meta(
                PATH, envelope, extra_headers={SESSION_HEADER: self.id}
            )
        except LoomError as error:
            return self.run.Answer.of(error)
        return framed(self.run, got.data)

    async def tool(self, op: str, name: str, arguments: dict[str, Any]) -> Any:
        """One call of the tool `name` for `op`, recorded in the result's `reach` as it
        ended when the session is the reader's: `reach` lists that token's calls alone.
        A call whose result is the rate limiter's refusal is sent again after its
        wait (`rate_wait`). A 429 of the request itself is the call's answer: the SDK
        has waited it out. The session keeps the text of its result until the next call."""
        params = {"name": name, "arguments": arguments}
        waited = 0.0
        while True:
            result = await self.request("tools/call", params)
            answer = tool_answer(self.run, result)
            wait = rate_wait(answer, waited) if result.status == 200 else 0.0
            if not wait:
                break
            self.run.say(f"{self.sent_as(op)}: rate limited, sent again after {wait:g} s")
            await asyncio.sleep(wait)
            waited += wait
        self.text = text_of(result)
        if self.role == READER:
            self.run.reached("mcp", op, answer, name)
        return answer

    async def call(self, op: str, /, **arguments: Any) -> Any:
        """One operation by name, through `loom_op`."""
        named = {"op": op, "arguments": {**self.identity, **arguments}}
        return await self.tool(op, OP_TOOL, named)

    async def search(self, **arguments: Any) -> Any:
        """One search, through the `loom_search` tool."""
        return await self.tool(SEARCH_OP, SEARCH_TOOL, {**self.identity, **arguments})

    async def must(self, op: str, /, **arguments: Any) -> dict[str, Any]:
        """`call`, for a call that must succeed."""
        return self.accepted(await self.call(op, **arguments), op)

    def accepted(self, answer: Any, op: str) -> dict[str, Any]:
        """The body of the session's answer to `op` that must be a success."""
        return accepted(self.run, answer, self.sent_as(op))

    def sent_as(self, op: str) -> str:
        """How a message names a call of the session."""
        return f"{op} over MCP as {self.role}"


async def open_session(run: Any, role: str, session_id: str) -> Session:
    """A session of `role` under `session_id`, once the server answered `initialize`
    with the protocol version it serves. No `notifications/initialized` follows: the
    server needs none."""
    session = Session(run, role, session_id)
    hello = {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": CLIENT}
    try:
        answer = await session.request("initialize", hello)
        served = accepted(run, answer, session.sent_as("initialize"))
    except BaseException:
        await session.close()
        raise
    session.protocol = str(served.get("protocolVersion") or "")
    return session


# ---- the stage ---------------------------------------------------------------------------


async def mcp_run(run: Any) -> None:
    """The fresh run repeated over MCP in one new session of the reader, then the
    revision the two runs were served and the repeated report. Every operation of the
    session must have been answered: one that was not is in `reach` with its code."""
    session = await run.mcp_session(READER, STAGE)
    try:
        run.entry().update(mcp_session_id=session.id, protocol_version=session.protocol)
        run_id = await fresh_run(run, session)
        await one_revision(run, session, run_id)
        await repeated_report(run, session)
    finally:
        await session.close()
        operations = run.result["reach"].get("mcp", {}).get("operations", [])
        missed = [f"{found['op']}: {found['code']}" for found in operations if "code" in found]
        run.check("mcp_every_operation_answered", not missed, ", ".join(missed))


async def served(run: Any, session: Session) -> dict[str, Any] | None:
    """Search until the first memory result is the governed definition with the
    published text, and return the definition the reader may use. The hit carries no
    version over MCP, and none is read from it."""
    approved = run.fixture["curation.json"]["amended"]

    async def search() -> dict[str, Any]:
        answer = await session.search(query=run.QUESTION, **SEARCH)
        return accepted(run, answer, session.sent_as(SEARCH_OP))

    def definition(found: dict[str, Any]) -> dict[str, Any] | None:
        read = run.governed_definition(found.get("memory") or {})
        return dict(read) if read is not None else None

    found, waited, equal = await run.until(search, lambda found: definition(found) == approved)
    read = definition(found)
    held = {"governed": read is not None, "text_equals_approved": equal, "waited_ms": waited}
    run.entry()["served"] = held
    # No governed hit within the wait is told from a governed hit with another text.
    absent = "" if read is not None else "not_visible_in_time"
    run.check("mcp_run_first_result_governed", read is not None, absent)
    other = absent or ("" if equal else "another text")
    run.check("mcp_run_served_text_equals_approved", equal, other)
    return read


async def visible(run: Any, session: Session, what: str, **fields: Any) -> dict[str, Any]:
    """The value of the row the reader reads by key over MCP, once the read finds it.
    The stage stops when the wait is spent."""
    row, _, seen = await run.until(
        lambda: session.must("memory.get", **fields), lambda got: bool(got.get("found"))
    )
    if not seen:
        raise run.Stop("failed", f"not_visible_in_time: {what} as the {READER} reads it over MCP")
    value = row.get("value")
    return dict(value) if isinstance(value, dict) else {}


async def fresh_run(run: Any, session: Session) -> str:
    """One run of the reader over MCP: begin, the search, the two reads by key, the
    report on the numbers the fresh run used, and one `run.complete` that reports
    reliance and no verdict. The run is not graded. Returns its id."""
    name = f"kf-{run.run_id}-mcp-run"
    began = await session.must("run.begin", session_id=name, goal=run.GOAL)
    run_id = str(began.get("run_id") or "")
    definition = await served(run, session)
    shared = {"agent": "-", "memory_key": run.PROCEDURE_KEY}
    procedure = await visible(run, session, "the procedure", **shared)
    own = {"namespace": run.own, "memory_key": run.PERSONAL_KEY}
    preference = await visible(run, session, "the personal request", **own)
    expected = run.fixture["expected.json"]["runs"][FRESH]
    numbers = run.fixture[f"numbers/{expected['numbers']}.json"]
    # A field the answer left out is an empty one.
    produced = run.weekly_report(
        definition, {"name": "", **procedure}, {"percent_decimals": 0, **preference}, numbers
    )
    report = produced["report"]
    same = report == run.result["runs"][FRESH]["report"]
    run.check("mcp_report_equals_the_fresh_runs", same)
    await session.must(
        "run.complete",
        session_id=name,
        run_id=run_id,
        status="completed",
        outcome="none",
        memories_used=[run.DEFINITION_KEY, run.PROCEDURE_KEY],
    )
    run.result["runs"][STAGE] = {"run_id": run_id, "numbers": expected["numbers"], "report": report}
    return run_id


async def one_revision(run: Any, session: Session, run_id: str) -> None:
    """The revision of the definition the MCP run was served, as `run.reliance` lists
    it over MCP, against the one the fresh run's stage recorded over HTTP. A receipt is
    written after its search answered, so the read is repeated until its newest version
    is that of the copy the last promotion wrote. The two versions must be equal. When
    either run holds no revision the check is not made and is named in `not_made`:
    nothing is filled in from a hit or from another read. Each run's own record then
    says which run its reads were filed under: the session run the record names, else
    the run itself."""

    def named(got: dict[str, Any]) -> Any:
        return run.served_revision(got, run.team, run.DEFINITION_KEY)

    def copy_served(got: dict[str, Any]) -> bool:
        found = named(got)
        return isinstance(found, dict) and found["version"] == run.held.copy

    got = await run.shown(lambda: session.must("run.reliance", run_id=run_id), copy_served)
    revisions = {"http": run.entry(FRESH).get("revision", NOT_RECORDED), "mcp": named(got)}
    not_made = []
    if all(isinstance(found, dict) for found in revisions.values()):
        same = revisions["http"]["version"] == revisions["mcp"]["version"]
        run.check(ONE_REVISION, same, "" if same else "another version")
    else:
        not_made.append(ONE_REVISION)
        run.say(f"{ONE_REVISION}: not made, a run holds no revision of the definition")
    run.entry()["not_made"] = not_made
    fresh = run.result["runs"][FRESH]["run_id"]
    records = {
        "http": (FRESH, fresh, await run.call(READER, "run.get", run_id=fresh)),
        "mcp": (STAGE, run_id, await session.must("run.get", run_id=run_id)),
    }
    held = {}
    for transport, (name, own, record) in records.items():
        if not record.get("found"):
            raise run.Stop("failed", f"run.get: the run of {name} was not found")
        metadata = (record.get("run") or {}).get("metadata") or {}
        under = str(metadata.get("session_run") or own)
        held[transport] = {"run": name, "revision": revisions[transport], "filed_under": under}
    run.entry()["revisions"] = held


async def repeated_report(run: Any, session: Session) -> None:
    """The reader files the first run's report again over MCP, with the request the
    report stage sent: the answer is the stored report, which is resolved by now, and
    the reader reads it by its id. The reviewer's list over HTTP then holds one report
    for the definition."""
    first = run.held.report_id
    again = await session.must("knowledge.reports.submit", **run.held.filing)
    same = str(again.get("report_id") or "") == first
    run.check("mcp_repeated_submit_answers_the_first_report", same)
    got = await session.must("knowledge.reports.get", report_id=first)
    report = got.get("report") or {}
    read = got.get("found") is True and report.get("report_id") == first
    run.check("mcp_reader_reads_its_report_by_id", read and report.get("state") == "resolved")
    about = {"target_kind": "memory", "target_key": run.DEFINITION_KEY}
    listed = await run.call(REVIEWER, "knowledge.reports.list", **about)
    ids = [found.get("report_id") for found in listed.get("reports") or []]
    name = "one_report_for_the_definition_after_the_mcp_stage"
    run.check(name, ids == [first], f"{len(ids)} report(s)")
    run.entry()["report_id"] = first
