"""The dispute case of the knowledge factory example: two definitions of one name, saved
for the whole team namespace, that say different things.

The case is `knowledge_factory_fixture/dispute/case.json`. Another harness can read it
as it stands.

`knowledge_factory.py run --case dispute` loads this module and runs its stages.
`setup`: the curator writes the first definition, the reviewer publishes it, and the
curator writes a second definition of the same name and two definitions of another name
that declare different teams. `dispute`: the reader reads the name as a suspected
dispute of both definitions and the other name as alternatives; a retry and an edit of
the second definition select no winner; the curator's allow records nothing; and a
definition Loom withholds from the read adds one to `skipped` and nothing else.
`resolution`: the reviewer allows both definitions by their two content hashes, the read
shows the dispute as allowed, and a fresh run is served the same revision of the
published definition before and after the allow. `reopen`: an edit of the second
definition makes the allow count for nothing, and the name reads suspected again.

Each of the three stages ends with the reader's two searches of the question,
`memory.search` and `search.query`: the hit of the published definition says the
definition is disputed and carries the second one, says so no longer after the allow,
and says so again after the edit. The definition Loom withholds is on no hit.

With `--transport mcp` each of the three stages also reads the dispute and searches the
question over MCP, and compares each answer with the HTTP one. The module imports the
standard library and the SDK only, and takes everything else from the run it is given.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CASE_FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture" / "dispute"
# Relative to `knowledge_factory_fixture/`, as the entry lists its own files. The case
# file is first: a run keeps what `load_case` returns under that name in its fixture.
FIXTURE_FILES = ("dispute/case.json", "dispute/expected.json")
DISPUTES, RESOLVE = "memory.definitions.disputes", "conflicts.resolve"
SEARCH, ACROSS = "memory.search", "search.query"
# Every op the case's stages call beside the ones every case sends, with the request
# fields they send beside the identity. Preflight asks the deployment for each, so a
# build without the two hash fields of an allow ends the run before any write.
NEEDS: dict[str, list[str]] = {
    DISPUTES: ["term"],
    RESOLVE: [
        "memory_id",
        "peer_id",
        "decision",
        "reason",
        "approved_sha256",
        "peer_approved_sha256",
    ],
    "memory.set": ["memory_key", "value", "memory_type", "if_match_sha256", "sensitivity"],
    "memory.get": ["memory_key"],
    "memory.promote": ["memory_key", "approved_sha256", "rationale"],
    "memory.definitions.list": [],
    "memory.lineage": ["memory_key", "scope"],
    SEARCH: [
        "query",
        "namespace_scope",
        "search_mode",
        "rerank",
        "bodies",
        "retrieval_budget",
        "scope",
        "min_body_chars",
    ],
    ACROSS: ["query", "namespace_scope", "recipe", "bodies"],
    "run.begin": ["goal"],
    "run.complete": ["run_id", "status", "outcome", "memories_used"],
    "run.reliance": ["run_id"],
}
# The roles of the run that act here: the curator writes, the reviewer publishes and
# allows, and the reader is the reporter's token.
REVIEWER, CURATOR, READER = "reviewer", "curator", "reporter"
SETUP, RESOLUTION = "setup", "resolution"
# What a stage needs of the case file, as paths into it.
REQUIRED = (
    "name",
    "question",
    "allow_reason",
    "later_wordings.0",
    "later_wordings.1",
    "claims.published.key",
    "claims.published.source",
    "claims.published.value.body",
    "claims.second.key",
    "claims.second.source",
    "claims.second.value.body",
    "claims.withheld.key",
    "claims.withheld.sensitivity",
    "claims.withheld.value.body",
    "alternatives.name",
    "alternatives.claims.0.key",
    "alternatives.claims.0.value.applies_to",
    "alternatives.claims.1.key",
    "alternatives.claims.1.value.applies_to",
)
# The fields of a dispute answer the HTTP and the MCP read are compared on.
COMPARED = ("disputes", "compared", "skipped", "capped", "unread_names")
# The counts a withheld definition must leave as they were.
UNMOVED = ("disputes", "compared", "capped", "unread_names")
NOTE = "the allow changes no served text"
LATE = "not_visible_in_time"
# The reader's search across sources beside its question: this namespace only, the
# recipe that calls no model, and the whole value of a governed hit.
ACROSS_FIELDS: dict[str, Any] = {"namespace_scope": "this", "recipe": "fast", "bodies": "unit"}
# What a hit's guidance reads of its definition's dispute, and the step of a disputed one.
UNRESOLVED, NONE, CLARIFY = "unresolved", "none", "clarify_dispute"
# What an entry prints for a value a hit does not hold.
NOT_RECORDED = "not_recorded"
# What the HTTP and the MCP hit are compared on: what the text of an MCP search carries.
AGREED = ("next_step", "dispute", "state")
# In the text of an MCP search: the step on a hit's line, and the lead of an item printed
# under a definition's line, with the dispute and the state that lead stands for.
USE = re.compile(r"\[use: ([a-z_]+)\]")
LEADS = {"DISPUTED with": (UNRESOLVED, "suspected"), "BOTH APPLY with": (NONE, "allowed")}


class CaseError(ValueError):
    """A case file that cannot be read or lacks a key a stage reads. The message names
    the key."""


def load_case(folder: Path) -> dict[str, Any]:
    """The case of `folder`. Raises `CaseError` for a file that cannot be read and for a
    key of `REQUIRED` it lacks. It makes no call and writes nothing."""
    try:
        case: dict[str, Any] = json.loads((folder / "case.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CaseError(f"case.json: cannot be read ({type(error).__name__})") from error
    for path in REQUIRED:
        held: Any = case
        for part in path.split("."):
            try:
                held = held[int(part)] if isinstance(held, list) else held[part]
            except (KeyError, IndexError, TypeError, ValueError):
                raise CaseError(f"case.json: lacks {path}") from None
    return case


# ---- writes and reads every stage shares -------------------------------------------------


async def write(
    run: Any, role: str, claim: dict[str, Any], value: Any = None, **more: Any
) -> tuple[dict[str, Any], bool]:
    """One `memory.set` of a namespace-wide definition as `role`, sent once: the claim's
    value unless `value` is given. A refusal stops the stage. After any other answer
    the writer's own `memory.get` of the key, repeated within the visibility wait, says
    whether the row holds the value, so a write that got no usable answer is never sent
    again. Returns the row as last read and whether it holds the value."""
    key, value = claim["key"], claim["value"] if value is None else value
    fields = {"agent": "-", "memory_key": key, "memory_type": "definition"}
    answer = await run.send(role, "memory.set", value=value, **fields, **more)
    if answer.refused:
        run.accepted(answer, f"memory.set as {role}")
    row = await run.shown(
        lambda: run.definition(role, key=key), lambda got: got.get("value") == value
    )
    return dict(row), row.get("value") == value


async def written(
    run: Any, role: str, claim: dict[str, Any], value: Any = None, **more: Any
) -> dict[str, Any]:
    """`write`, for a write a later step reads: the stage stops when the row does not
    hold the value within the wait."""
    row, held = await write(run, role, claim, value, **more)
    if not held:
        raise run.Stop("failed", f"{LATE}: the row {claim['key']} as the {role} reads it")
    return row


async def shown(run: Any, role: str, term: str, done: Any) -> tuple[dict[str, Any], str]:
    """The dispute read of `role` for the name `term`, repeated within the visibility
    wait until `done` holds for the answer: the read follows another token's write. An
    answer of 503 is one that does not show the write yet. Returns the last answer and
    '', or `not_visible_in_time` when the wait is spent."""

    async def read() -> dict[str, Any]:
        answer = await run.send(role, DISPUTES, term=term)
        if answer.status == 503:
            return {}
        return dict(run.accepted(answer, f"{DISPUTES} as {role}"))

    got, _, seen = await run.until(read, lambda got: bool(got) and bool(done(got)))
    return got, "" if seen else LATE


def only(got: dict[str, Any]) -> dict[str, Any]:
    """The one dispute an answer holds; empty when it holds none or several. A read
    names one name, and a name is in at most one dispute."""
    disputes = got.get("disputes") or []
    return dict(disputes[0]) if len(disputes) == 1 else {}


def keyed(got: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The claims of the one dispute an answer holds, by key."""
    return {str(claim.get("memory_key")): claim for claim in only(got).get("claims") or []}


def pair(case: dict[str, Any]) -> tuple[str, str]:
    """The keys of the two definitions that disagree: the published one and the second."""
    claims = case["claims"]
    return claims["published"]["key"], claims["second"]["key"]


def both(got: dict[str, Any], case: dict[str, Any]) -> bool:
    """Whether the answer's one dispute holds exactly the two definitions that disagree."""
    return sorted(keyed(got)) == sorted(pair(case))


def allow(case: dict[str, Any], got: dict[str, Any]) -> dict[str, Any]:
    """The request that allows the two definitions that disagree: their ids and the
    content hashes of the dispute read `got`, with the case's reason."""
    first, second = (keyed(got).get(key, {}) for key in pair(case))
    return {
        "memory_id": first.get("memory_id", ""),
        "peer_id": second.get("memory_id", ""),
        "decision": "allow",
        "reason": case["allow_reason"],
        "approved_sha256": first.get("content_sha256", ""),
        "peer_approved_sha256": second.get("content_sha256", ""),
    }


def reduced(value: Any, name: str = "") -> Any:
    """An answer in the form the HTTP and the MCP read are compared in. Over MCP an
    answer leaves out every value that is null, an empty string, an empty list or an
    empty object, and holds an integer no double holds as decimal text: those keys are
    dropped at every depth, every integer is decimal text, and `allowed_at` is an
    instant, whatever offset it is written with."""
    if isinstance(value, dict):
        kept = {key: reduced(item, key) for key, item in value.items()}
        return {key: item for key, item in kept.items() if item not in (None, "", [], {})}
    if isinstance(value, list):
        return [reduced(item) for item in value]
    if name == "allowed_at":
        try:
            at = datetime.fromisoformat(str(value))
        except ValueError:
            return value
        return (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


async def over_mcp(run: Any, term: str, http: dict[str, Any], state: str) -> None:
    """With `--transport mcp`: the reader's dispute read for `term` through `loom_op`,
    in one new session, against the HTTP answer `http`. The two are equal on the fields
    of `COMPARED` once both are reduced; a key the transport adds is not compared. An
    answer of 503 is one that does not show the write yet, as over HTTP, and the read
    is repeated within the visibility wait. The session stops the stage `unavailable`
    when the connection does not route the operation, and `failed` on any other
    refusal. Without the flag nothing is sent."""
    if run.mcp_session is None:
        return
    want = reduced({name: http.get(name) for name in COMPARED})

    def same(got: dict[str, Any]) -> bool:
        return bool(reduced({name: got.get(name) for name in COMPARED}) == want)

    session = await run.mcp_session(READER, run.stage)

    async def read() -> dict[str, Any]:
        answer = await session.call(DISPUTES, term=term)
        return {} if answer.status == 503 else dict(session.accepted(answer, DISPUTES))

    try:
        got = await run.shown(read, same)
    finally:
        await session.close()
    run.check(f"mcp_read_equals_http_{state}", same(got))
    run.entry().update(mcp_session_id=session.id, mcp_read_equals_http=same(got))


def names(case: dict[str, Any], got: dict[str, Any]) -> list[str]:
    """The names of the case the answer reads as suspected: the name, or none."""
    return [case["name"]] if only(got).get("state") == "suspected" else []


# ---- the search hit of the published definition ------------------------------------------


def hit_of(section: Any, key: str) -> dict[str, Any]:
    """The first result under `key` of a search's memory results; empty without one."""
    results = section.get("results") if isinstance(section, dict) else None
    return next((dict(hit) for hit in results or [] if hit.get("memory_key") == key), {})


def guidance_of(hit: dict[str, Any]) -> dict[str, Any]:
    """The use guidance of a hit; empty for a hit that carries none."""
    held = hit.get("use_guidance")
    return dict(held) if isinstance(held, dict) else {}


def others_of(guidance: dict[str, Any]) -> list[dict[str, Any]]:
    """The other claims the dispute object of a hit's guidance lists."""
    return [dict(other) for other in (guidance.get("definition_dispute") or {}).get("others") or []]


def read_of(guidance: dict[str, Any]) -> dict[str, Any]:
    """What a stage's entry prints of a hit's guidance: the step, the dispute, the
    state of the dispute object and each other claim it lists. A value the hit does
    not hold reads `not_recorded`."""
    others = [
        {
            "memory_key": other.get("memory_key", NOT_RECORDED),
            "version": str(other.get("version", NOT_RECORDED)),
            "sha256": other.get("content_sha256", NOT_RECORDED),
            "applies_to": other.get("applies_to", NOT_RECORDED),
        }
        for other in others_of(guidance)
    ]
    state = (guidance.get("definition_dispute") or {}).get("state", NOT_RECORDED)
    held = {name: guidance.get(name, NOT_RECORDED) for name in AGREED[:2]}
    return {**held, "state": state, "others": others}


def text_read(text: str, key: str) -> dict[str, str]:
    """The step, the dispute and the state of the definition `key` as the text of an
    MCP search prints them: the step from `[use: <step>]` on the definition's line, the
    other two from the lead (`LEADS`) of an item printed under that line, or of the
    line itself when the other claim is a hit of its own. What the text does not print
    reads `not_recorded`."""
    read = dict.fromkeys(AGREED, NOT_RECORDED)
    lines = text.splitlines()
    at = next((number for number, line in enumerate(lines) if f"[{key}]" in line), None)
    if at is None:
        return read
    step = USE.search(lines[at])
    if step:
        read["next_step"] = step.group(1)
    indent = len(lines[at]) - len(lines[at].lstrip())
    held = [lines[at]]
    for line in lines[at + 1 :]:
        # The items of a hit are indented under its line: the next hit's line is not.
        if len(line) - len(line.lstrip()) <= indent:
            break
        held.append(line)
    for lead, (dispute, state) in LEADS.items():
        if any(f" {lead} " in line for line in held):
            read.update(dispute=dispute, state=state)
    return read


def heeded(run: Any, op: str, got: dict[str, Any]) -> dict[str, Any]:
    """The answer of a search whose every field the server read. One that names a field
    the search sent in `ignored_args` stops the stage `unavailable`: the server did not
    make the search the case asks for."""
    ignored = sorted(set(got.get("ignored_args") or []) & set(NEEDS[op]))
    if ignored:
        raise run.Stop("unavailable", f"{op}: the server ignored {', '.join(ignored)}")
    return got


async def searched(run: Any, case: dict[str, Any], want: str) -> dict[str, Any]:
    """The reader's two HTTP searches of the case's question: `memory.search` with the
    run's search fields and `search.query` with `ACROSS_FIELDS`. A hit's dispute is
    derived on each request under a short deadline and reads `unknown` when it was
    late, so both searches are repeated within the visibility wait until the hit of the
    published definition reads the dispute `want` in each. Returns the last two
    answers by op, the guidance of the hit in each, and why the first hit cannot read
    `want`: `not_visible_in_time` for no hit, `unknown` for a dispute that stayed
    unknown, `not_recorded` for a hit without the dispute object, else ''. Nothing is
    filled from the dispute read."""
    key, question = case["claims"]["published"]["key"], case["question"]

    async def read() -> dict[str, Any]:
        first = heeded(run, SEARCH, (await run.search(question)).data)
        answer = await run.send(READER, ACROSS, query=question, **ACROSS_FIELDS)
        second = heeded(run, ACROSS, run.accepted(answer, f"{ACROSS} as {READER}"))
        return {SEARCH: first, ACROSS: second}

    def hits(got: dict[str, Any]) -> list[dict[str, Any]]:
        return [hit_of(got[SEARCH], key), hit_of(got[ACROSS].get("memory"), key)]

    def marked(got: dict[str, Any]) -> bool:
        return all(guidance_of(hit).get("dispute") == want for hit in hits(got))

    got = await run.shown(read, marked)
    first, second = hits(got)
    guidance = guidance_of(first)
    why = ""
    if not first:
        why = LATE
    elif guidance.get("dispute") == "unknown":
        why = "unknown"
    elif not guidance.get("definition_dispute"):
        why = NOT_RECORDED
    return {"answers": got, "guidance": [guidance, guidance_of(second)], "why": why}


async def hit_over_mcp(
    run: Any, case: dict[str, Any], http: dict[str, Any], absent: tuple[str, ...]
) -> dict[str, Any] | None:
    """With `--transport mcp`: the reader's search of the question through the
    `loom_search` tool, in one new session, against `http`, what the HTTP `search.query`
    hit reads. The step, the dispute and the state are read from the definition's hit
    in the structured content, and from the text where that hit carries no guidance. A
    late mark reads `unknown` here too, so the search is repeated within the visibility
    wait until the three equal the HTTP hit's. With `absent`, the parts of the withheld
    definition, the whole tool result must hold none of them. A tool result with the
    error flag stops the stage. Returns what was read and from which of the two; None
    without the flag, when nothing is sent."""
    if run.mcp_session is None:
        return None
    key, question = case["claims"]["published"]["key"], case["question"]
    want = {name: http[name] for name in AGREED}
    session = await run.mcp_session(READER, run.stage)

    async def read() -> dict[str, Any]:
        answer = await session.search(query=question, **ACROSS_FIELDS)
        got = heeded(run, ACROSS, session.accepted(answer, ACROSS))
        guidance = guidance_of(hit_of(got.get("memory"), key))
        seen = read_of(guidance) if guidance else text_read(session.text, key)
        held = {name: seen[name] for name in AGREED}
        whole = json.dumps(got) + session.text
        return {**held, "read": "structured" if guidance else "text", "whole": whole}

    def same(got: dict[str, Any]) -> bool:
        return {name: got[name] for name in AGREED} == want

    try:
        got = await run.shown(read, same)
    finally:
        await session.close()
    whole = got.pop("whole")
    run.check(f"{run.stage}_hit_agrees_over_mcp", same(got))
    if absent:
        run.check("withheld_claim_in_no_mcp_result", not any(part in whole for part in absent))
    return dict(got)


async def on_hit(
    run: Any,
    case: dict[str, Any],
    named: str,
    want: str,
    state: str,
    carried: Any,
    absent: tuple[str, ...] = (),
) -> None:
    """The state of the name on the reader's search hit of the published definition,
    once the dispute read shows that state. The `memory.search` hit reads the dispute
    `want`, the step `clarify_dispute` for an unresolved dispute alone, and a dispute
    object with `state` and one other claim for which `carried` holds; the check is
    named for the stage and `named`. The `search.query` hit carries the same guidance,
    and with `--transport mcp` the MCP search reads the same step, dispute and state.
    With `absent`, the parts of the withheld definition, neither whole answer holds
    one of them. The stage's entry gains `hit`."""
    found = await searched(run, case, want)
    first, second = found["guidance"]
    read, others = read_of(first), others_of(first)
    step = (read["next_step"] == CLARIFY) == (want == UNRESOLVED)
    reads = (read["dispute"], read["state"]) == (want, state) and step
    reads = reads and len(others) == 1 and bool(carried(others[0]))
    run.check(f"{run.stage}_hit_reads_{named}", reads, found["why"])
    run.check(f"{run.stage}_hit_agrees_on_both_http_reads", bool(first) and first == second)
    if absent:
        whole = json.dumps(found["answers"])
        nowhere = not any(part in whole for part in absent)
        run.check("withheld_claim_in_no_hit_and_no_guidance", nowhere)
    over = await hit_over_mcp(run, case, read_of(second), absent)
    run.entry()["hit"] = {"http": read, **({"mcp": over} if over else {})}


# ---- the stages --------------------------------------------------------------------------


async def setup(run: Any) -> None:
    """Register both namespaces with the run's marker. The curator writes the first
    definition, and the reviewer reads it and publishes it. The curator then writes the
    second definition of the name and the two definitions of the other name."""
    await run.register_namespaces()
    case = run.fixture[FIXTURE_FILES[0]]
    published = case["claims"]["published"]
    key = published["key"]
    row, held = await write(run, CURATOR, published)
    if not run.check("published_definition_written", held, "" if held else LATE):
        raise run.Stop("failed", "the row does not hold the first definition")
    read = await run.definition_until(REVIEWER, row["content_sha256"], key=key)
    rationale = f"The definition of the {published['source']}."
    event, _ = await run.publish(read["content_sha256"], rationale, key=key)
    entry = await run.shown(
        lambda: run.listed(key=key), lambda got: got.get("verdict") == "governed"
    )
    verdict = entry.get("verdict")
    run.check("published_definition_governed", verdict == "governed", str(verdict))
    copy = await run.shared_copy(published["value"], key=key, question=case["question"])
    others = (case["claims"]["second"], *case["alternatives"]["claims"])
    wrote = [(await write(run, CURATOR, claim))[1] for claim in others]
    if not run.check("second_definition_and_alternatives_written", all(wrote)):
        raise run.Stop("failed", f"{LATE}: a definition as the {CURATOR} reads it")
    revision = run.revision(read, run.team, key, "memory.get before the promotion")
    run.entry().update(revision=revision, promotion_event=event, copy=copy)


async def claims_as_rows(run: Any, got: dict[str, Any]) -> bool:
    """Whether each claim of the answer's dispute carries the id, the version and the
    content hash the reader's `memory.get` of its key serves."""
    same = bool(keyed(got))
    for key, claim in keyed(got).items():

        def served(row: dict[str, Any], claim: dict[str, Any] = claim) -> bool:
            fields = ("memory_id", "version", "content_sha256")
            return all(row.get(name) == claim.get(name) for name in fields)

        row = await run.shown(lambda key=key: run.definition(READER, key=key), served)
        same = same and served(row)
    return same


async def unsettled(run: Any, case: dict[str, Any], listed: dict[str, Any]) -> dict[str, Any]:
    """The retry and the edit of the second definition, neither of which selects a
    winner: after each the dispute holds both definitions and the published one is the
    row it was. The retry restates the write with no precondition, and the edit names
    the hash the curator read. Returns the dispute read after the edit."""
    first, second = pair(case)
    name, claim = case["name"], case["claims"]["second"]
    before = keyed(listed)

    def published_kept(got: dict[str, Any]) -> bool:
        fields = ("version", "content_sha256")
        held = keyed(got).get(first, {})
        return both(got, case) and all(held.get(n) == before[first].get(n) for n in fields)

    def retried(got: dict[str, Any]) -> bool:
        same = keyed(got).get(second, {}).get("content_sha256")
        return published_kept(got) and same == before[second].get("content_sha256")

    row = await written(run, CURATOR, claim)
    got, late = await shown(run, READER, name, retried)
    if not run.check("retry_keeps_both_claims", retried(got), late):
        raise run.Stop("failed", "the retry did not leave both definitions as they were")
    wording = case["later_wordings"][0]

    def edited(got: dict[str, Any]) -> bool:
        held = keyed(got).get(second, {})
        fresh = held.get("content_sha256") not in (None, "", before[second].get("content_sha256"))
        return published_kept(got) and held.get("body") == wording and fresh

    hashed = {"if_match_sha256": row["content_sha256"]}
    await written(run, CURATOR, claim, {**claim["value"], "body": wording}, **hashed)
    got, late = await shown(run, READER, name, edited)
    if not run.check("edit_keeps_both_claims", edited(got), late):
        raise run.Stop("failed", "the edit did not leave both definitions in the dispute")
    entry, lineage = await run.listed(key=first), await run.lineage(key=first)
    promoted = lineage.get("promotion_event") == run.entry(SETUP)["promotion_event"]
    still = entry.get("verdict") == "governed" and promoted
    run.check("published_definition_unchanged_by_retry_and_edit", still)
    return got


async def withheld(run: Any, case: dict[str, Any], before: dict[str, Any]) -> dict[str, Any]:
    """A third definition of the name, written by the reviewer with the label `high`,
    which the dispute read withholds: against the reader's answer `before`, the answer
    after the write counts one more row as skipped, holds the same disputes and other
    counts, and holds nothing of the row. Returns the answer after, the two counts, and
    the parts of the row no answer to the reader may hold: its key, hash and words."""
    claim = case["claims"]["withheld"]
    row = await written(run, REVIEWER, claim, sensitivity=claim["sensitivity"])
    after, late = await shown(
        run, READER, case["name"], lambda got: got.get("skipped") != before.get("skipped")
    )
    unmoved = all(after.get(name) == before.get(name) for name in UNMOVED)
    run.check("withheld_claim_changes_no_dispute_and_no_other_count", unmoved)
    rose = int(after.get("skipped") or 0) - int(before.get("skipped") or 0)
    other = late or ("" if rose == 1 else f"rose by {rose}")
    run.check("withheld_claim_counted_once_as_skipped", rose == 1, other)
    sha256 = str(row.get("content_sha256") or "")
    text = json.dumps(after)
    parts = (claim["key"], sha256, claim["value"]["body"])
    absent = bool(sha256) and not any(part in text for part in parts)
    run.check("withheld_claim_absent_from_the_answer", absent, "" if sha256 else "no hash read")
    counts = {"skipped_before": before.get("skipped"), "skipped_after": after.get("skipped")}
    return {"after": after, "parts": parts, "withheld": {**counts, "in_answer": not absent}}


async def dispute(run: Any) -> None:
    """The reader reads the name as one suspected dispute of the two definitions, each
    claim as the row `memory.get` serves, and the other name as alternatives. A retry
    and an edit of the second definition select no winner, the curator's allow records
    nothing, and a definition the read withholds changes one count. The reader's search
    hit of the published definition then reads unresolved and carries the second
    definition as the dispute read lists it, and no search answer holds the withheld one."""
    case = run.fixture[FIXTURE_FILES[0]]
    name, other = case["name"], case["alternatives"]

    def suspected(got: dict[str, Any]) -> bool:
        open_ = (only(got).get("state"), only(got).get("exceptions") or []) == ("suspected", [])
        return open_ and both(got, case)

    got, late = await shown(run, READER, name, suspected)
    if not run.check("dispute_listed_suspected_with_both_claims", suspected(got), late):
        raise run.Stop("failed", f"the name {name} does not read as a dispute of both definitions")
    run.check("claims_carry_the_rows_version_and_hash", await claims_as_rows(run, got))
    teams = {claim["key"]: claim["value"]["applies_to"] for claim in other["claims"]}

    def apart(found: dict[str, Any]) -> bool:
        declared = {key: claim.get("applies_to") for key, claim in keyed(found).items()}
        return only(found).get("state") == "alternatives" and declared == teams

    found, late = await shown(run, READER, other["name"], apart)
    alone = not set(teams) & set(keyed(got))
    run.check("different_teams_read_as_alternatives", apart(found) and alone, late)
    got = await unsettled(run, case, got)

    # The curator does not administer the namespace: Loom refuses its allow for the
    # role, or answers it as for an unknown memory, and records nothing either way.
    answer = await run.send(CURATOR, RESOLVE, **allow(case, got))
    if answer.refused and not answer.denied:
        run.accepted(answer, f"{RESOLVE} as {CURATOR}")
    refused = answer.denied or (answer.status == 200 and answer.data.get("resolved") is False)
    before, late = await shown(run, READER, name, suspected)
    kept = refused and suspected(before)
    run.check("allow_by_the_curator_refused", kept, late or answer.text, answer.request_id)
    read = await withheld(run, case, before)
    after = read["after"]
    await over_mcp(run, name, after, "suspected")
    held = keyed(after)
    listed = [
        {
            "key": claim["key"],
            "source": claim["source"],
            "version": str(held.get(claim["key"], {}).get("version") or ""),
            "sha256": str(held.get(claim["key"], {}).get("content_sha256") or ""),
        }
        for claim in (case["claims"]["published"], case["claims"]["second"])
    ]
    run.entry().update(
        name=name,
        state=only(after).get("state"),
        suspected=names(case, after),
        claims=listed,
        alternatives=[other["name"]] if apart(found) else [],
        compared=after.get("compared"),
        withheld=read["withheld"],
    )
    second = held.get(case["claims"]["second"]["key"], {})
    fields = ("memory_key", "version", "content_sha256", "applies_to")
    await on_hit(
        run,
        case,
        "unresolved_with_the_other_claim",
        UNRESOLVED,
        "suspected",
        lambda claim: all(claim.get(field) == second.get(field) for field in fields),
        read["parts"],
    )
    run.say(f"{name}: {only(after).get('state')}; {other['name']}: {only(found).get('state')}")


async def fresh_run(run: Any, name: str, case: dict[str, Any]) -> dict[str, Any]:
    """A run of the reader with a new client, which keeps nothing of an earlier one:
    `run.begin`, the search of the question labelled with the run, which waits for the
    governed definition with the published text, and one `run.complete` that reports
    the published key and no verdict. The run is not graded. Returns the revision Loom
    recorded the run was served and whether the hit held the published text."""
    published = case["claims"]["published"]
    key, question = published["key"], case["question"]
    stale = run.agents[READER]
    run.agents[READER] = run.client(READER)
    await stale.close()
    session = f"kf-{run.run_id}-dispute-{name.replace('_', '-')}"
    began = await run.call(READER, "run.begin", session_id=session, goal=question)
    run_id = str(began.get("run_id") or "")
    served, _ = await run.served(name, run_id, published["value"], key=key, question=question)
    closing = {"run_id": run_id, "status": "completed", "outcome": "none", "memories_used": [key]}
    await run.call(READER, "run.complete", session_id=session, **closing)
    revision = await run.recorded(name, run_id, key=key)
    run.result["runs"][name] = {"run_id": run_id, "revision": revision}
    return {"revision": revision, "published_text": served["text_equals_approved"]}


async def allowed_by_the_reviewer(run: Any, case: dict[str, Any]) -> dict[str, Any]:
    """The reviewer reads the dispute and allows the two definitions by the ids and the
    content hashes that read served, once. A read that does not show both definitions
    within the wait stops the stage before the allow, which would name no id. A refusal
    stops the stage. A call that got no usable answer, or that the server did not take,
    is settled by the reader's dispute read and never sent again: the stage stops when
    that read does not show the allow within the wait. Returns the request and the
    reader's read."""
    name = case["name"]
    got, late = await shown(run, REVIEWER, name, lambda got: both(got, case))
    if late:
        raise run.Stop(
            "failed", f"{late}: the dispute of both definitions as the {REVIEWER} reads it"
        )
    asked = allow(case, got)
    answer = await run.send(REVIEWER, RESOLVE, **asked)
    if answer.refused:
        run.accepted(answer, f"{RESOLVE} as {REVIEWER}")
    done = answer.data
    recorded = (done.get("resolved"), done.get("decision")) == (True, "allow")
    recorded = recorded and not done.get("affected_memory_ids")
    got, late = await shown(run, READER, name, lambda got: only(got).get("state") == "allowed")
    lost = "" if answer.status == 200 else f"{RESOLVE} got no usable answer: {answer.text}"
    if lost and late:
        raise run.Stop("failed", lost, answer.request_id)
    if lost:
        run.say(f"{lost}; the dispute read shows the allow")
    run.check("allow_recorded", recorded or bool(lost), lost, answer.request_id)
    run.check("dispute_reads_allowed", only(got).get("state") == "allowed", late)
    return {"asked": asked, "read": got}


async def resolution(run: Any) -> None:
    """A fresh run is served the published definition. The reviewer then allows the two
    definitions: the reader's dispute read shows the name as allowed, with one current
    exception that names both keys and the reviewer, over the two texts the allow named.
    A second fresh run is served the same revision: the allow changes no memory. The
    reader's search hit then reads no dispute, and its dispute object reads allowed
    with a claim whose hash the allow named."""
    case = run.fixture[FIXTURE_FILES[0]]
    name, (first, second) = case["name"], pair(case)
    before = await fresh_run(run, "before_allow", case)
    done = await allowed_by_the_reviewer(run, case)
    asked, got = done["asked"], done["read"]
    exceptions = only(got).get("exceptions") or []
    exception = exceptions[0] if len(exceptions) == 1 else {}
    keys = [exception.get("memory_key_a"), exception.get("memory_key_b")]
    named = exception.get("current") is True and keys == sorted([first, second])
    named = named and exception.get("reason") == case["allow_reason"]
    by = exception.get("allowed_by")
    named = named and by == f"human:{run.subjects[REVIEWER]}"
    run.check("exception_names_both_keys_and_the_reviewer", named)
    sent = {first: asked["approved_sha256"], second: asked["peer_approved_sha256"]}
    served = {key: claim.get("content_sha256") for key, claim in keyed(got).items()}
    run.check("allowed_claims_hold_the_hashes_the_allow_named", served == sent)
    await over_mcp(run, name, got, "allowed")

    after = await fresh_run(run, "after_allow", case)
    revisions = {"before": before["revision"], "after": after["revision"]}
    lacking = "not_recorded" if "not_recorded" in revisions.values() else ""
    same = not lacking and revisions["before"]["version"] == revisions["after"]["version"]
    other = lacking or ("" if same else "another version")
    run.check("allow_changes_no_served_revision", same, other)
    row = await run.definition(READER, key=first)
    bound = row.get("content_sha256") == sent[first] and after["published_text"]
    run.check("allow_names_the_served_text", bound)
    about = {"keys": keys, "sha256": [sent[key] for key in sorted(sent)], "allowed_by": by}
    run.entry().update(
        state=only(got).get("state"),
        suspected=names(case, got),
        exception={**about, "current": exception.get("current")},
        served=revisions,
        note=NOTE,
    )
    await on_hit(
        run,
        case,
        "no_dispute_and_carries_the_allowed_claim",
        NONE,
        "allowed",
        lambda claim: claim.get("content_sha256") in sent.values(),
    )
    run.say(f"{name}: {only(got).get('state')}")


async def reopen(run: Any) -> None:
    """The curator edits the second definition again, naming the hash it read. The
    reader's dispute read shows the name as suspected, with both definitions and the
    exception no longer current: the second definition holds a text the allow did not
    name, and the published one the text it did. The reader's search hit reads
    unresolved again and carries the edited text's hash."""
    case = run.fixture[FIXTURE_FILES[0]]
    name, (first, second) = case["name"], pair(case)
    allowed = run.entry(RESOLUTION)["exception"]
    sent = dict(zip(sorted([first, second]), allowed["sha256"], strict=True))
    claim = case["claims"]["second"]
    row = await run.definition(CURATOR, key=second)
    value = {**claim["value"], "body": case["later_wordings"][-1]}
    hashed = {"if_match_sha256": row.get("content_sha256")}
    edited = (await written(run, CURATOR, claim, value, **hashed)).get("content_sha256")

    def again(got: dict[str, Any]) -> bool:
        return only(got).get("state") == "suspected" and both(got, case)

    got, late = await shown(run, READER, name, again)
    run.check("dispute_listed_again_after_the_edit", again(got), late)
    exceptions = only(got).get("exceptions") or []
    current = exceptions[0].get("current") if len(exceptions) == 1 else None
    run.check("exception_no_longer_current", current is False)
    held = {key: claim.get("content_sha256") for key, claim in keyed(got).items()}
    fresh = held.get(second) not in (None, "", *sent.values()) and held.get(first) == sent[first]
    run.check("edited_claim_holds_a_hash_the_allow_did_not_name", fresh)
    await over_mcp(run, name, got, "reopened")
    run.entry().update(
        state=only(got).get("state"), suspected=names(case, got), exception={"current": current}
    )
    # The hash of the edited text as its writer read it: neither hash the allow named.
    unnamed = edited not in (None, "", *sent.values())
    await on_hit(
        run,
        case,
        "unresolved_with_the_edited_claim",
        UNRESOLVED,
        "suspected",
        lambda claim: unnamed and claim.get("content_sha256") == edited,
    )
    run.say(f"{name}: {only(got).get('state')}")
