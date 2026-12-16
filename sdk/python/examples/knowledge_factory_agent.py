"""The agent mode of the knowledge factory example: a command the operator names takes
the reporter's two turns and the curator's turn of the default loop.

`knowledge_factory.py run --agent-cmd CMD` loads this module. For each turn the entry
opens a run and `turn` starts the command once: one JSON task on its standard input, one
JSON answer on its standard output, in the envelope a benchmark's agent command gets
(docs/benchmarks/running.md, "Run an agent as a command"). The command reads Loom over
HTTP with the token of its turn's role and labels each read with the run it was given.
It writes nothing: the entry makes every ledger call, every write and every check, and
`wrote_nothing` reads the audit log to show that the command left no row. `rule_miss`
is the rule the scripted reviewer holds a proposed correction to before it accepts it.

    python knowledge_factory_agent.py --scripted

is a command of that contract that calls no model: it makes the reads the scripted role
makes, labelled with the run, and answers from the fixture, so the mode runs on any
install.

The module imports the standard library and the SDK only, and takes everything else
from the run it is given.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import signal
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loom import Agent

# Relative to `knowledge_factory_fixture/`: the words and the stand-in's answer of each
# turn, and the expected result of a run with the stand-in.
FIXTURE_FILES = ("agent-cmd/turns.json", "agent-cmd/expected.json")
# Every op an agent run calls beside the default loop's, with the request fields it
# sends beside the identity, and the three reads of the stand-in. A run with an agent
# command asks the deployment for each in preflight.
NEEDS: dict[str, list[str]] = {
    "run.begin": ["goal"],
    "run.complete": ["run_id", "status", "outcome", "memories_used"],
    "audit.list": ["namespace", "event_type", "since", "limit", "cursor", "actor"],
    "knowledge.corrections.get": ["correction_id"],
    "knowledge.corrections.cancel": ["correction_id", "reason"],
    "memory.get": ["memory_key"],
    "memory.search": [
        "query",
        "namespace_scope",
        "search_mode",
        "rerank",
        "bodies",
        "retrieval_budget",
    ],
    "knowledge.get": ["source_uri"],
}
REVIEWER, CURATOR, REPORTER = "reviewer", "curator", "reporter"
ROLES = (REVIEWER, CURATOR, REPORTER)
CONTRACT = 1
# What a task tells the command it may spend. Only the time is enforced: the example
# sees none of the command's calls.
MAX_SECONDS, MAX_CALLS = 300, 20
# Standard output kept from a command; one that writes more is ended.
MAX_OUTPUT_BYTES = 1 << 20
# Between the termination signal and the kill signal of what a turn's command left.
KILL_GRACE_S = 5.0
READ_CHUNK = 65536
CONFIGURATION_MAX_BYTES = 4096
CONFIGURATION_VALUE_MAX_CHARS = 200
# How a turn ended, and why a command's output is no answer.
ANSWERED, AGENT_ERROR, OVER_BUDGET = "answered", "agent_error", "over_budget"
NOT_THE_CONTRACT, ANSWER_SHAPE = "not_the_contract", "answer_shape"
RELIED_ON = ("kind", "namespace", "key")
# As many keys as one `run.complete` takes.
MEMORIES_USED = 500
RUN_HEADER = "X-Loom-Run-Id"
# The check that a turn's command wrote nothing, by the stage of the turn.
WROTE_NOTHING = "{stage}_agent_wrote_nothing"
# The fields of a proposed definition the reviewer holds to the reviewed text.
REVIEWED = ("term", "aliases", "source_column")
# The stand-in's client: one attempt per call and no call of its own beside the reads.
OPTIONS: dict[str, Any] = {
    "auto_run": False,
    "mentor_brief": False,
    "coalesce_sets": False,
    "retry": {"max_attempts": 1},
}
# The stand-in's wait for the governed text of its turn: up to 10 s.
VISIBILITY_READS, VISIBILITY_POLL_S = 21, 0.5
# Where the fixture holds the text a reporter's turn is served: the file, and the name
# inside it, '' for the whole file.
SERVED_TEXT = {"run_1": ("definition.json", ""), "run_2": ("curation.json", "amended")}


class Refused(Exception):
    """A command's output is not an answer of its turn; `reason` is the result's word."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---- the command and its environment -------------------------------------------------------


def child_environment(
    parent: Mapping[str, str], tokens: list[str], token: str, base_url: str, org: str
) -> dict[str, str]:
    """The command's environment, by the rule of the agent-command contract: `parent`
    without every variable whose name begins `LOOM_` and without every variable whose
    value is or holds one of `tokens`, then the turn's `token`, the address and the
    org. No token of another role reaches the command under any name, and a provider
    key in the operator's shell reaches it as it is."""
    held = [found for found in tokens if found]
    env = {
        name: value
        for name, value in parent.items()
        if not name.startswith("LOOM_") and not any(found in value for found in held)
    }
    env.update(LOOM_API_KEY=token, LOOM_BASE_URL=base_url, LOOM_ORG=org)
    return env


def signalled(group: int, sent: int) -> bool:
    """Send `sent` to the process group; False when no process of it is left."""
    try:
        os.killpg(group, sent)
    except (ProcessLookupError, PermissionError):
        return False
    return True


async def end_group(process: asyncio.subprocess.Process) -> None:
    """End what a turn's command left: the termination signal to its process group,
    and the kill signal to what is left once the command has exited and its output has
    ended, or after `KILL_GRACE_S`. What is left of its standard output is read and
    dropped. A group that holds no process is not signalled."""

    async def drained() -> None:
        assert process.stdout is not None
        while await process.stdout.read(READ_CHUNK):
            pass
        await process.wait()

    if signalled(process.pid, signal.SIGTERM):
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(drained(), KILL_GRACE_S)
        signalled(process.pid, signal.SIGKILL)
    # A process that left the group can hold the pipe open: the wait is bounded.
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(drained(), KILL_GRACE_S)


async def exchange(argv: list[str], task: bytes, env: Mapping[str, str]) -> tuple[str, str, bytes]:
    """Start the command once, without a shell and in a process group of its own, write
    `task` to its standard input and read its standard output; its standard error is
    discarded. Returns how the turn ended, the reason when it did not end in an answer,
    and the output of a command that exited with status 0 inside its budget. Whatever
    the outcome, the command's process group is ended before the function returns."""
    pipe = asyncio.subprocess.PIPE
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=pipe,
            stdout=pipe,
            stderr=asyncio.subprocess.DEVNULL,
            env=dict(env),
            start_new_session=True,
        )
    except OSError:
        return AGENT_ERROR, "not_started", b""
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout
    output = bytearray()

    async def feed() -> None:
        try:
            stdin.write(task)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the command ended without reading: its exit status says what it did
        finally:
            stdin.close()

    async def read() -> None:
        while len(output) <= MAX_OUTPUT_BYTES and (chunk := await stdout.read(READ_CHUNK)):
            output.extend(chunk)

    async def talk() -> None:
        await asyncio.gather(feed(), read())
        if len(output) <= MAX_OUTPUT_BYTES:
            await process.wait()

    try:
        await asyncio.wait_for(talk(), MAX_SECONDS)
    except TimeoutError:
        return OVER_BUDGET, "max_seconds", b""
    finally:
        await end_group(process)
    if len(output) > MAX_OUTPUT_BYTES:
        return AGENT_ERROR, "output_too_large", b""
    if process.returncode != 0:
        return AGENT_ERROR, "exit_status", b""
    return ANSWERED, "", bytes(output)


# ---- the task and the answer ---------------------------------------------------------------


def task_document(
    run: Any, role: str, turn_name: str, run_id: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """The task of one turn in the contract's envelope: the example's own object, the
    endpoint the command reads from, without a token and without the userinfo of the
    address, and the budget. No MCP address: a read over MCP is filed under the MCP
    session's run and would leave no receipt under the turn's."""
    words = run.fixture[FIXTURE_FILES[0]][turn_name]["words"]
    about = run.result["run"]
    return {
        "contract": CONTRACT,
        "task": {"role": role, "turn": turn_name, "words": words, "inputs": inputs},
        "endpoint": {
            "base_url": about["base_url"],
            "org": about["org"],
            "run_id": run_id,
            "namespace": run.team,
            "namespaces": [run.team, *([run.own] if role == REPORTER else [])],
            "agent": run.AGENTS[role],
        },
        "budget": {"max_seconds": MAX_SECONDS, "max_calls": MAX_CALLS},
    }


def is_text(value: Any, most: int) -> bool:
    return isinstance(value, str) and len(value) <= most


def is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def is_report(answer: dict[str, Any]) -> bool:
    """Whether `answer` is a reporter's: `report`, which is null or holds exactly a
    title, an account count and a rate that may be null."""
    report = answer.get("report")
    if set(answer) != {"report"} or report is None:
        return set(answer) == {"report"}
    if not isinstance(report, dict) or set(report) != {"title", "accounts", "active_rate"}:
        return False
    rate = report["active_rate"]
    counted = type(report["accounts"]) is int
    return is_text(report["title"], 200) and counted and (rate is None or is_text(rate, 32))


def is_proposal(answer: dict[str, Any]) -> bool:
    """Whether `answer` is the curator's: a definition of exactly four fields and the
    sentence of the source document that supports it."""
    definition = answer.get("definition")
    if set(answer) != {"definition", "supporting_sentence"} or not isinstance(definition, dict):
        return False
    if set(definition) != {"term", "source_column", "aliases", "body"}:
        return False
    aliases = definition["aliases"]
    listed = isinstance(aliases, list) and len(aliases) <= 20
    return (
        is_text(definition["term"], 200)
        and is_text(definition["source_column"], 200)
        and listed
        and all(is_text(alias, 200) for alias in aliases)
        and is_text(definition["body"], 2000)
        and is_text(answer["supporting_sentence"], 500)
    )


SHAPES = {REPORTER: is_report, CURATOR: is_proposal}


def is_flat(configuration: Any) -> bool:
    """Whether a configuration is a map of numbers, booleans and short strings of at
    most `CONFIGURATION_MAX_BYTES` as JSON."""
    if not isinstance(configuration, dict):
        return False
    for value in configuration.values():
        if not (is_text(value, CONFIGURATION_VALUE_MAX_CHARS) or type(value) in (bool, int, float)):
            return False
    return len(json.dumps(configuration).encode()) <= CONFIGURATION_MAX_BYTES


def usage_of(usage: Any) -> dict[str, Any] | None:
    """The usage of an answer as it is recorded; None when it is not the contract's."""
    names = ("calls", "input_tokens", "output_tokens")
    if not isinstance(usage, dict) or not all(is_count(usage.get(name)) for name in names):
        return None
    kept: dict[str, Any] = {name: usage[name] for name in names}
    if "by_model" in usage:
        by_model = usage["by_model"]
        if not isinstance(by_model, dict):
            return None
        kept["by_model"] = {}
        for model, tokens in by_model.items():
            if not isinstance(tokens, dict) or not all(is_count(tokens.get(n)) for n in names[1:]):
                return None
            kept["by_model"][model] = {name: tokens[name] for name in names[1:]}
    return kept


def claims_of(token: str) -> str:
    """The claims part of a token of three parts; '' for any other token."""
    parts = token.split(".")
    return parts[1] if len(parts) == 3 and len(parts[1]) >= 16 else ""


def reply_of(output: bytes, role: str, tokens: list[str]) -> dict[str, Any]:
    """The answer in a command's standard output, as the result records it: the turn's
    own object, what the command relied on, its models, configuration and usage. The
    whole output must be the one document. Raises `Refused` with the reason: an output
    that holds a role's token, whole or its claims part, is refused before it is read."""
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(NOT_THE_CONTRACT) from None
    if not text.strip():
        raise Refused("no_output")
    secrets = [part for token in tokens for part in (token, claims_of(token)) if part]
    if any(secret in text for secret in secrets):
        raise Refused("credential_in_answer")
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        raise Refused(NOT_THE_CONTRACT) from None
    if not isinstance(document, dict):
        raise Refused(NOT_THE_CONTRACT)
    answer, models = document.get("answer"), document.get("models")
    relied, configuration = document.get("relied_on", []), document.get("configuration", {})
    usage = usage_of(document.get("usage"))
    named = isinstance(relied, list) and all(
        isinstance(item, dict) and all(isinstance(item.get(name), str) for name in RELIED_ON)
        for item in relied
    )
    listed = isinstance(models, list) and all(isinstance(model, str) for model in models)
    numbered = type(document.get("contract")) is int and document["contract"] == CONTRACT
    if not (numbered and isinstance(answer, dict) and listed and named and usage is not None):
        raise Refused(NOT_THE_CONTRACT)
    if not is_flat(configuration):
        raise Refused(NOT_THE_CONTRACT)
    if not SHAPES[role](answer):
        raise Refused(ANSWER_SHAPE)
    return {
        "answer": answer,
        "relied_on": [{name: item[name] for name in RELIED_ON} for item in relied],
        "models": models,
        "configuration": configuration,
        "usage": usage,
    }


async def turn(
    run: Any, role: str, name: str, run_id: str, session: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """One turn of the command, in the run `run_id` the entry opened for it: the task
    is written to a new process with the role's token in its environment, and the
    answer is read. The stage's entry records the task's own object, how the turn ended
    and, for an answered turn, what the command gave: never the endpoint, the
    environment, the command's arguments or an output that is no answer. A turn that
    did not end in an answer completes its run as failed and stops the stage: nothing
    is written from it, and it is not started again."""
    document = task_document(run, role, name, run_id, inputs)
    record: dict[str, Any] = {"turn": name, "role": role, "run_id": run_id}
    record["task"] = document["task"]
    run.entry()["agent_turn"] = record
    tokens = [getattr(run.args, f"{held}_api_key") for held in ROLES]
    token = getattr(run.args, f"{role}_api_key")
    env = child_environment(
        os.environ, tokens, token, run.args.base_url, document["endpoint"]["org"]
    )
    outcome, reason, output = await exchange(
        run.args.agent_argv, json.dumps(document).encode(), env
    )
    reply: dict[str, Any] = {}
    if outcome == ANSWERED:
        try:
            reply = reply_of(output, role, tokens)
        except Refused as refused:
            outcome, reason = AGENT_ERROR, refused.reason
    record["outcome"] = outcome
    if outcome != ANSWERED:
        record["reason"] = reason
        failed = {"session_id": session, "run_id": run_id, "status": "failed", "outcome": "none"}
        await run.send(role, "run.complete", **failed)
        raise run.Stop("failed", f"{name}: {outcome}: {reason}")
    record.update(reply)
    return reply


def used(run: Any, reply: dict[str, Any]) -> list[str]:
    """The keys a turn's `run.complete` reports: each memory of the team namespace the
    command says it relied on, once, in answered order."""
    relied = [(item["kind"], item["namespace"], item["key"]) for item in reply["relied_on"]]
    keys = [key for kind, namespace, key in relied if (kind, namespace) == ("memory", run.team)]
    return list(dict.fromkeys(keys))[:MEMORIES_USED]


# ---- the command wrote nothing -------------------------------------------------------------


async def wrote_nothing(run: Any, role: str, run_id: str, began: str, completed: str) -> None:
    """Check that the command of the turn that just ended wrote nothing an audit row
    records. The turn is bracketed by the audit rows of the two calls the example sent
    around it, `run.begin` (`began`) and `run.complete` (`completed`): the second is a
    write sent after the command ended, so a log that shows it is not lagging behind
    the turn, and a log that shows neither proves nothing and fails the check. Both
    namespaces are then read from the instant of the first row, by the role's two
    actors, which Loom filters by. A row of a request the example sent, and the receipt
    of the reflection the turn's own `run.complete` wrote, are the example's; any other
    row is the command's."""
    name = WROTE_NOTHING.format(stage=run.entry()["stage"])
    first = await run.audit_row("run.begin", began)
    last = first and await run.audit_row("run.complete", completed)
    if not (first and last):
        run.check(name, False, "not_visible_in_time")
        return
    # A call that got no usable answer is listed with no id, and a memory write's
    # receipt carries none either: the empty id names no request.
    sent = {found for entry in run.result["stages"] for found in entry.get("request_ids") or []}
    sent.discard("")
    actors = run.spellings(run.subjects[role], "process")
    reflection = f"reflection:{run_id}"
    kept: list[dict[str, Any]] = []
    applied = True
    for reader, namespace in ((REVIEWER, run.team), (REPORTER, run.own)):
        rows, filtered = await run.audit_rows(str(first["ts"]), actors, reader, namespace)
        applied = applied and filtered
        kept += [
            row
            for row in rows
            if row.get("request_id") not in sent
            and run.written(row).get("memory_key") != reflection
        ]
    detail = "" if applied else "the server did not apply the actor filter"
    if applied and kept:
        detail = "agent_wrote: " + ", ".join(sorted({str(row.get("event_type")) for row in kept}))
    run.check(name, applied and not kept, detail)


# ---- the reviewer's rule -------------------------------------------------------------------


def reviewed_sha256(value: Any) -> str:
    """The hash of the three reviewed fields of a definition, as JSON with sorted keys
    and no spaces."""
    held = value if isinstance(value, dict) else {}
    fields = {name: held.get(name) for name in REVIEWED}
    text = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def quoted(citation: dict[str, Any]) -> str:
    """The words of the cited revision a found citation names: the spans of its passage."""
    passage = str(citation.get("passage") or "")
    spans = citation.get("quote_spans") or []
    return " ".join(passage[int(start) : int(end)] for start, end in spans)


def rule_miss(item: dict[str, Any], reviewed: dict[str, Any]) -> str:
    """Why the reviewer does not accept the plan item `item` as it read it, '' when it
    does. The item's proposed value must equal the reviewed text in its term, aliases
    and source column, compared as JSON values, and the item must hold one citation
    that reads `found` and whose quote holds the reviewed column name. The reason is
    followed by the hashes of the proposed and of the reviewed fields: the proposed
    text is the command's and is never printed."""
    proposed = item.get("proposed")
    citations = item.get("citations") or []
    held = proposed if isinstance(proposed, dict) else {}
    miss = ""
    if any(name not in held or held[name] != reviewed[name] for name in REVIEWED):
        miss = "proposal_differs_in_a_reviewed_field"
    elif [found.get("verdict") for found in citations] != ["found"]:
        miss = "citation_not_found"
    elif str(reviewed["source_column"]) not in quoted(citations[0]):
        miss = "quote_lacks_the_corrected_column"
    hashes = f"proposed {reviewed_sha256(proposed)} reviewed {reviewed_sha256(reviewed)}"
    return f"{miss} {hashes}" if miss else ""


# ---- the stand-in --------------------------------------------------------------------------


def fixture(file_name: str) -> Any:
    """One JSON file of the example's fixture."""
    folder = Path(__file__).resolve().parent / "knowledge_factory_fixture"
    return json.loads((folder / file_name).read_text())


def served_text(turn_name: str) -> Any:
    """The text the fixture holds for a reporter's turn, which its search is served;
    None for the curator's turn."""
    file_name, name = SERVED_TEXT.get(turn_name, ("", ""))
    if not file_name:
        return None
    held = fixture(file_name)
    return held[name] if name else held


def governed(found: dict[str, Any]) -> tuple[str, Any]:
    """The key and the text of the first result of a search when it is marked
    governed; an empty key otherwise."""
    results = found.get("results") or []
    first = results[0] if results else {}
    if first.get("governed") is not True:
        return "", None
    try:
        return str(first.get("memory_key") or ""), json.loads(first.get("content_excerpt") or "")
    except ValueError:
        return "", None


async def scripted(document: dict[str, Any], answer: Any, wanted: Any) -> dict[str, Any]:
    """The stand-in command: the reads the scripted role of the task's turn makes, each
    labelled with the run the endpoint names, and `answer`, which the fixture holds for
    the turn. A reporter's search is repeated until it serves `wanted`, the text of its
    turn. It calls no model and writes nothing."""
    task, endpoint = document["task"], document["endpoint"]
    inputs, team = task["inputs"], endpoint["namespace"]
    address = {"base_url": os.environ["LOOM_BASE_URL"], "api_key": os.environ["LOOM_API_KEY"]}
    agent = Agent(os.environ["LOOM_ORG"], team, endpoint["agent"], **address, **OPTIONS)

    async def read(op: str, fields: dict[str, Any], labelled: bool = True) -> dict[str, Any]:
        label = {RUN_HEADER: endpoint["run_id"]} if labelled else None
        body = {**agent.identity(), **fields}
        got = await agent.transport.post_with_meta(f"/v1/{op}", body, extra_headers=label)
        return dict(got.data)

    def memory(namespace: str, key: str) -> dict[str, str]:
        return {"kind": "memory", "namespace": namespace, "key": key}

    async with agent:
        if task["role"] == REPORTER:
            procedure, personal = inputs["procedure"], inputs["personal"]
            await read("memory.get", procedure)
            search = {"query": inputs["question"], **inputs["search"]}
            key = ""
            for attempt in range(VISIBILITY_READS):
                key, text = governed(await read("memory.search", search))
                if text == wanted:
                    break
                if attempt + 1 < VISIBILITY_READS:
                    await asyncio.sleep(VISIBILITY_POLL_S)
            # Not labelled, as the scripted reporter reads its own namespace.
            await read("memory.get", personal, labelled=False)
            relied = [memory(team, key)] if key else []
            relied.append(memory(team, procedure["memory_key"]))
            relied.append(memory(personal["namespace"], personal["memory_key"]))
        else:
            definition, source = inputs["definition"], inputs["source"]
            await read("memory.get", {name: definition[name] for name in ("agent", "memory_key")})
            await read("knowledge.get", source)
            relied = [memory(team, definition["memory_key"])]
            relied.append({"kind": "document", "namespace": team, "key": source["source_uri"]})
    return {
        "contract": CONTRACT,
        "answer": answer,
        "relied_on": relied,
        "models": [],
        "configuration": {"stand_in": "scripted"},
        "usage": {"calls": 0, "input_tokens": 0, "output_tokens": 0},
    }


def main(argv: list[str]) -> int:
    if argv != ["--scripted"]:
        said = "the stand-in command of `knowledge_factory.py run --agent-cmd`"
        print(f"{Path(__file__).name} --scripted is {said}; it calls no model", file=sys.stderr)
        return 2
    document = json.load(sys.stdin)
    name = document["task"]["turn"]
    answer = fixture(FIXTURE_FILES[0])[name]["scripted_answer"]
    json.dump(asyncio.run(scripted(document, answer, served_text(name))), sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
