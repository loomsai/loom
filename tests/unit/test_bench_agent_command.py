"""bench/agent_command.py and bench/knowledge_outcomes_agent.py: the contract a benchmark
runs an outside agent through, and the scripted agent that implements it.

Every command is a `sys.executable -c` script, and the server the shipped agent reads is
a scripted one on a loopback port: no test calls a model or a Loom server.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import signal
import sys
import threading
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from bench.agent_command import (
    MAX_OUTPUT_BYTES,
    UNREACHABLE_BASE_URL,
    ReplyError,
    build_request,
    child_environment,
    parse_reply,
    run_command,
)
from bench.knowledge_outcomes_agent import run_agent

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "bench" / "fixtures" / "agent_command"

ADMIN, OTHER, AGENT = "admin-token-aaaa", "other-token-bbbb", "agent-token-cccc"
BASE_URL, ORG = "http://127.0.0.1:7777", "example-org"
BUDGET = {"max_seconds": 30, "max_calls": 4}
USAGE = {"calls": 0, "input_tokens": 0, "output_tokens": 0}


def _reply(**changes: Any) -> dict[str, Any]:
    reply: dict[str, Any] = {"contract": 1, "answer": {}, "models": [], "usage": dict(USAGE)}
    reply.update(changes)
    return reply


def _py(script: str, *args: str) -> str:
    """A command line that runs `script` with this interpreter."""
    return shlex.join([sys.executable, "-c", script, *args])


REQUEST = build_request({"case_id": "c1"}, None, BUDGET)
# A reply whose answer is the command's own environment.
PRINT_ENVIRONMENT = (
    "import json, os, sys\n"
    f"reply = {_reply()!r}\n"
    "reply['answer'] = {'environment': dict(os.environ)}\n"
    "json.dump(reply, sys.stdout)\n"
)
PRINT_ARGUMENT = "import sys; sys.stdout.write(sys.argv[1])"


def _ended(pid: int) -> bool:
    """No such process, or one that has exited and waits for its parent to collect it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except (OSError, IndexError):
        return False  # no /proc on this platform: the signal probe is the answer
    return state == "Z"


async def _all_ended(pids: list[int], within_s: float = 10.0) -> bool:
    deadline = asyncio.get_running_loop().time() + within_s
    while not all(_ended(pid) for pid in pids):
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def _kill(pids: list[int]) -> None:
    """End what a failing test left running."""
    for pid in pids:
        if not _ended(pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


# ---- the two documents ----


def test_the_sample_request_and_reply_are_what_the_module_builds_and_parses() -> None:
    request = json.loads((SAMPLES / "request.json").read_text())
    assert build_request(request["task"], request["endpoint"], request["budget"]) == request
    reply_text = (SAMPLES / "reply.json").read_text()
    reply = json.loads(reply_text)
    assert parse_reply(reply_text) == reply

    # The samples show every field of the contract, and the reply answers the request.
    assert set(request) == {"contract", "task", "endpoint", "budget"}
    assert set(request["endpoint"]) == {
        "base_url",
        "org",
        "run_id",
        "namespace",
        "namespaces",
        "ops",
        "fields",
        "agent",
        "mcp_url",
    }
    assert set(reply) == {"contract", "answer", "relied_on", "models", "configuration", "usage"}
    assert set(reply["usage"]) == {"calls", "input_tokens", "output_tokens", "by_model"}
    assert set(reply["answer"]["parts"]) == {ask["id"] for ask in request["task"]["asks"]}
    assert request["endpoint"]["base_url"].startswith("http://127.0.0.1:")


def test_a_request_without_a_required_key_or_with_a_budget_out_of_range_is_refused() -> None:
    endpoint = {"base_url": BASE_URL, "org": ORG, "run_id": "run-0001"}
    assert build_request({"case_id": "c1"}, endpoint, BUDGET) == {
        "contract": 1,
        "task": {"case_id": "c1"},
        "endpoint": endpoint,
        "budget": BUDGET,
    }
    assert "endpoint" not in build_request({"case_id": "c1"}, None, BUDGET)
    for missing in endpoint:
        partial = {key: value for key, value in endpoint.items() if key != missing}
        with pytest.raises(ValueError, match=missing):
            build_request({}, partial, BUDGET)
    for budget in (
        {"max_calls": 1},
        {"max_seconds": 1},
        {"max_seconds": 0, "max_calls": 1},
        {"max_seconds": float("inf"), "max_calls": 1},
        {"max_seconds": 1, "max_calls": -1},
        {"max_seconds": 1, "max_calls": 1.5},
        {"max_seconds": True, "max_calls": 1},
    ):
        with pytest.raises(ValueError, match="budget"):
            build_request({}, None, budget)


def test_a_reply_gets_its_two_optional_fields_and_keeps_no_other() -> None:
    assert parse_reply(f"\n {json.dumps(_reply(note='not in the contract'))} \n") == {
        "contract": 1,
        "answer": {},
        "relied_on": [],
        "models": [],
        "configuration": {},
        "usage": USAGE,
    }
    for defect in (
        {"relied_on": [{"kind": "memory", "key": "k"}]},
        {"usage": {**USAGE, "calls": -1}},
        {"usage": {**USAGE, "by_model": {"example-model-1": {"input_tokens": 1}}}},
        {"configuration": {"reader": "x" * 201}},
        {"configuration": {"reader": None}},
        {"models": [1]},
        {"contract": True},
    ):
        with pytest.raises(ReplyError):
            parse_reply(json.dumps(_reply(**defect)))


# ---- the child's environment ----


async def test_the_child_gets_the_agents_token_and_no_token_of_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", ADMIN)
    monkeypatch.setenv("EXAMPLE_DEPLOY_KEY", ADMIN)
    monkeypatch.setenv("EXAMPLE_HEADER", f"Bearer {ADMIN}")
    monkeypatch.setenv("LOOM_OTHER", OTHER)

    env = child_environment(os.environ, [ADMIN, OTHER], AGENT, BASE_URL, ORG)
    result = await run_command(
        _py(PRINT_ENVIRONMENT), REQUEST, env, 30, secrets=[ADMIN, OTHER, AGENT]
    )

    assert result.outcome == "reply", result.detail
    assert result.reply is not None
    seen = result.reply["answer"]["environment"]
    assert {name: seen[name] for name in seen if name.startswith("LOOM_")} == {
        "LOOM_API_KEY": AGENT,
        "LOOM_BASE_URL": BASE_URL,
        "LOOM_ORG": ORG,
    }
    assert not {"EXAMPLE_DEPLOY_KEY", "EXAMPLE_HEADER"} & seen.keys()
    assert not [name for name, value in seen.items() if ADMIN in value or OTHER in value]


async def test_a_provider_variable_of_the_caller_reaches_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXAMPLE_PROVIDER_KEY", "provider-key-dddd")
    env = child_environment(os.environ, [ADMIN], AGENT, BASE_URL, ORG)
    result = await run_command(_py(PRINT_ENVIRONMENT), REQUEST, env, 30, secrets=[ADMIN, AGENT])
    assert result.reply is not None, result.detail
    assert result.reply["answer"]["environment"]["EXAMPLE_PROVIDER_KEY"] == "provider-key-dddd"


async def test_a_task_with_no_endpoint_gets_no_token_and_no_reachable_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", ADMIN)
    env = child_environment(os.environ, [ADMIN], None, BASE_URL, ORG)
    result = await run_command(_py(PRINT_ENVIRONMENT), REQUEST, env, 30, secrets=[ADMIN])
    assert result.reply is not None, result.detail
    seen = result.reply["answer"]["environment"]
    assert "LOOM_API_KEY" not in seen
    assert seen["LOOM_BASE_URL"] == UNREACHABLE_BASE_URL == "http://127.0.0.1:9"
    assert seen["LOOM_ORG"] == ORG


# ---- running a command ----


async def test_the_token_is_nowhere_in_the_request_or_the_arguments(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    touch = "import sys; open(sys.argv[1], 'w').close()"
    env = dict(os.environ)

    with pytest.raises(ValueError, match="command"):
        await run_command(_py(touch, str(marker), ADMIN), REQUEST, env, 30, secrets=[ADMIN])
    holding = build_request({"case_id": "c1", "request": f"sign in with {AGENT}"}, None, BUDGET)
    with pytest.raises(ValueError, match="request"):
        await run_command(_py(touch, str(marker)), holding, env, 30, secrets=[ADMIN, AGENT])
    assert not marker.exists()

    # The same command without a token does start: the marker is how a start shows.
    result = await run_command(_py(touch, str(marker)), REQUEST, env, 30, secrets=[ADMIN, AGENT])
    assert marker.exists()
    assert result.outcome == "agent_error" and "no output" in result.detail


async def test_a_request_that_cannot_be_encoded_is_refused_before_the_command_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def start(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the command was started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    # A lone surrogate, which a JSON case file can hold, has no UTF-8 encoding.
    request = build_request({"case_id": "c1", "request": "\ud83d"}, None, BUDGET)
    with pytest.raises(UnicodeEncodeError):
        await run_command(_py(PRINT_ARGUMENT, "{}"), request, dict(os.environ), 30)


async def test_an_empty_command_is_refused_and_a_missing_program_is_an_agent_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="empty"):
        await run_command("  ", REQUEST, {}, 30)
    result = await run_command(f"{tmp_path}/no-such-agent --flag value", REQUEST, {}, 30)
    assert result.outcome == "agent_error" and result.reply is None
    assert result.program == "no-such-agent" and "--flag" not in result.detail


async def test_a_command_that_exits_non_zero_is_an_agent_error() -> None:
    script = (
        "import os, sys\n"
        "sys.stderr.write('e' * 5000 + ' refused with ' + os.environ['LOOM_API_KEY'])\n"
        "sys.exit(3)\n"
    )
    env = child_environment(os.environ, [], AGENT, BASE_URL, ORG)
    result = await run_command(_py(script), REQUEST, env, 30, secrets=[AGENT])

    assert result.outcome == "agent_error" and result.reply is None
    assert result.detail.startswith("exit status 3: e")
    assert result.detail.endswith(" refused with ***")
    assert AGENT not in result.detail
    assert len(result.detail) == len("exit status 3: ") + 2000
    assert result.program == Path(sys.executable).name


async def test_a_token_cut_by_the_kept_end_of_standard_error_is_not_in_the_detail() -> None:
    # A command that prints its token on every retry: the kept end of standard error
    # starts inside one, and replacing the whole ones leaves it under 2,000 characters.
    script = (
        "import os, sys\n"
        "sys.stderr.write((os.environ['LOOM_API_KEY'] + '\\n') * 1000 + 'y' * 7)\n"
        "sys.exit(3)\n"
    )
    env = child_environment(os.environ, [], AGENT, BASE_URL, ORG)
    result = await run_command(_py(script), REQUEST, env, 30, secrets=[AGENT])

    assert result.outcome == "agent_error"
    assert AGENT[-8:] not in result.detail
    *lines, last = result.detail.removeprefix("exit status 3: ").split("\n")
    assert set(lines) == {"***"} and last == "y" * 7


NOT_THE_CONTRACT = {
    "empty output": "",
    "text before the JSON": "Here is the answer:\n" + json.dumps(_reply()),
    "a missing answer": json.dumps({k: v for k, v in _reply().items() if k != "answer"}),
    "models that is not a list": json.dumps(_reply(models="example-model-1")),
    "a missing usage.calls": json.dumps(_reply(usage={"input_tokens": 0, "output_tokens": 0})),
    "a configuration over 4 KiB": json.dumps(
        _reply(configuration={f"key{i}": "v" * 200 for i in range(30)})
    ),
    "a nested configuration": json.dumps(_reply(configuration={"reader": {"kind": "model"}})),
    "another contract number": json.dumps(_reply(contract=2)),
    "a document nested too deep": "[" * 100_000,
}


@pytest.mark.parametrize("output", NOT_THE_CONTRACT.values(), ids=NOT_THE_CONTRACT.keys())
async def test_a_reply_that_is_not_the_contract_is_an_agent_error(output: str) -> None:
    with pytest.raises(ReplyError):
        parse_reply(output)
    result = await run_command(_py(PRINT_ARGUMENT, output), REQUEST, dict(os.environ), 30)
    assert result.outcome == "agent_error" and result.reply is None and result.detail

    # The same command with a reply of the contract is a reply.
    good = await run_command(
        _py(PRINT_ARGUMENT, json.dumps(_reply())), REQUEST, dict(os.environ), 30
    )
    assert good.outcome == "reply" and good.reply == parse_reply(json.dumps(_reply()))


async def test_a_command_past_its_time_budget_is_a_failed_task_and_its_processes_are_ended(
    tmp_path: Path,
) -> None:
    # The command starts a child of its own and names both processes in a file.
    script = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        "with open(sys.argv[1] + '.part', 'w') as f:\n"
        "    f.write(f'{os.getpid()} {child.pid}')\n"
        "os.replace(sys.argv[1] + '.part', sys.argv[1])\n"
        "time.sleep(600)\n"
    )
    named = tmp_path / "pids"
    result = await run_command(
        _py(script, str(named)), REQUEST, dict(os.environ), 1.0, grace_seconds=0.5
    )
    pids = [int(pid) for pid in named.read_text().split()]
    try:
        assert result.outcome == "over_budget" and result.reply is None
        assert result.detail.startswith("no reply within 1 s")
        assert len(pids) == 2 and await _all_ended(pids)
    finally:
        _kill(pids)


async def test_a_command_that_floods_standard_output_is_cut_and_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = 0
    real_read = asyncio.StreamReader.read

    async def counting_read(self: asyncio.StreamReader, n: int = -1) -> bytes:
        nonlocal read
        chunk = await real_read(self, n)
        read += len(chunk)
        return chunk

    monkeypatch.setattr(asyncio.StreamReader, "read", counting_read)
    flood = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n"
    result = await run_command(_py(flood), REQUEST, dict(os.environ), 60)

    assert result.outcome == "agent_error" and result.reply is None
    assert str(MAX_OUTPUT_BYTES) in result.detail
    # The call keeps at most a chunk past the limit, ends the command there, and then reads
    # only what the pipe and its buffer held: under half a mebibyte.
    assert MAX_OUTPUT_BYTES < read <= 2 * MAX_OUTPUT_BYTES


async def test_eight_hanging_commands_are_all_ended_at_their_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def recording_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await real_exec(*args, **kwargs)
        started.append(process.pid)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording_exec)
    hang = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(600)\n"
    runs = [
        run_command(_py(hang), REQUEST, dict(os.environ), 1.0, grace_seconds=0.3) for _ in range(8)
    ]
    try:
        results = await asyncio.wait_for(asyncio.gather(*runs), 120)
        assert [result.outcome for result in results] == ["over_budget"] * 8
        assert len(started) == 8 and await _all_ended(started)
    finally:
        _kill(started)


# ---- the shipped agent ----

MEMORY_HITS = [
    {
        "memory_key": "norvale-rollout",
        "content_excerpt": "norvale window: 14 days\nnorvale owner: tides",
        "namespace": "",
    }
]
DOCUMENT_HITS = [
    {
        "source_uri": "docs://runbooks/norvale.md",
        "content": "# Norvale rollout\n- Norvale_Window: 30 days\n- norvale checklist: signed",
        "namespace": "docs-shared",
    }
]
ANSWERS = {
    "memory.search": {"results": MEMORY_HITS},
    "knowledge.search": {"results": DOCUMENT_HITS},
}
QUERY = "State the norvale rollout."


def _task(*part_ids: str) -> dict[str, Any]:
    return {
        "case_id": "c1",
        "arm": "loom",
        "request": QUERY,
        "scope": {},
        "asks": [{"id": part_id, "line": f"the {part_id}"} for part_id in part_ids],
    }


def _endpoint(**changes: Any) -> dict[str, Any]:
    endpoint: dict[str, Any] = {
        "base_url": BASE_URL,
        "org": ORG,
        "run_id": "run-0001",
        "namespace": "team-tides",
        "namespaces": ["docs-tides", "docs-shared"],
        "ops": ["memory.search", "knowledge.search"],
        "agent": "release-notes",
    }
    endpoint.update(changes)
    return {key: value for key, value in endpoint.items() if value is not None}


class Served:
    """A `post` that answers scripted bodies by operation and keeps what each call sent."""

    def __init__(self, answers: Mapping[str, Any] = ANSWERS) -> None:
        self.answers = answers
        self.calls: list[dict[str, Any]] = []

    async def post(
        self, op: str, body: dict[str, Any], *, token: str, headers: Mapping[str, str] | None = None
    ) -> Any:
        self.calls.append({"op": op, "body": body, "token": token, "headers": dict(headers or {})})
        return self.answers[op]


class ScriptedServer(ThreadingHTTPServer):
    """`POST /v1/<op>` answers `ANSWERS[op]` and keeps what each request sent."""

    calls: list[dict[str, Any]]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _Handler(BaseHTTPRequestHandler):
    server: ScriptedServer

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        op = self.path.removeprefix("/v1/")
        self.server.calls.append(
            {
                "op": op,
                "body": body,
                "token": self.headers.get("Authorization", "").removeprefix("Bearer "),
                "headers": {"X-Loom-Run-Id": self.headers.get("X-Loom-Run-Id", "")},
            }
        )
        payload = json.dumps(ANSWERS[op]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def scripted_server() -> Iterator[ScriptedServer]:
    server = ScriptedServer(("127.0.0.1", 0), _Handler)
    server.calls = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_the_shipped_agent_gives_the_same_answer_in_process_and_as_a_command(
    scripted_server: ScriptedServer,
) -> None:
    request = build_request(
        _task("norvale window", "norvale checklist", "norvale budget"),
        _endpoint(base_url=scripted_server.base_url),
        BUDGET,
    )
    served = Served()
    in_process = await run_agent(request, served.post, AGENT)

    env = child_environment(os.environ, [ADMIN], AGENT, scripted_server.base_url, ORG)
    env["PYTHONPATH"] = str(ROOT)
    command = shlex.join([sys.executable, "-m", "bench.knowledge_outcomes_agent"])
    result = await run_command(command, request, env, 60, secrets=[ADMIN, AGENT])

    assert result.outcome == "reply", result.detail
    assert result.reply == in_process == parse_reply(json.dumps(in_process))
    assert in_process["answer"]["parts"] == {
        "norvale window": "14 days",
        "norvale checklist": "signed",
        "norvale budget": None,
    }
    assert scripted_server.calls == served.calls
    assert len(served.calls) == 2 and {call["token"] for call in served.calls} == {AGENT}


async def test_the_shipped_agent_takes_the_first_served_value_and_abstains_without_one() -> None:
    # The memory hit and the document hit state `norvale window` with two values.
    request = build_request(_task("norvale window", "norvale budget"), _endpoint(), BUDGET)
    reply = await run_agent(request, Served().post, AGENT)

    assert reply == {
        "contract": 1,
        "answer": {
            "action": "answer_part",
            "parts": {"norvale window": "14 days", "norvale budget": None},
            "text": (
                "the norvale window: 14 days. the norvale budget: not stated in what was served."
            ),
        },
        "relied_on": [{"kind": "memory", "namespace": "team-tides", "key": "norvale-rollout"}],
        "models": [],
        "configuration": {"agent": "shipped", "reader": "scripted"},
        "usage": {"calls": 2, "input_tokens": 0, "output_tokens": 0},
    }

    # Memory hits are read before document hits whatever the order of the calls.
    documents_first = _endpoint(ops=["knowledge.search", "memory.search"])
    reply = await run_agent(
        build_request(_task("norvale window", "norvale checklist"), documents_first, BUDGET),
        Served().post,
        AGENT,
    )
    assert reply["answer"]["action"] == "answer"
    assert reply["answer"]["parts"] == {"norvale window": "14 days", "norvale checklist": "signed"}
    assert reply["relied_on"] == [
        {"kind": "memory", "namespace": "team-tides", "key": "norvale-rollout"},
        {"kind": "document", "namespace": "docs-shared", "key": "docs://runbooks/norvale.md"},
    ]

    # Reads that return nothing: an abstention on every part, and the reads are counted.
    nothing = Served({"memory.search": {"results": []}, "knowledge.search": {"results": []}})
    reply = await run_agent(request, nothing.post, AGENT)
    assert reply["answer"]["action"] == "abstain"
    assert reply["answer"]["parts"] == {"norvale window": None, "norvale budget": None}
    assert reply["relied_on"] == [] and reply["usage"]["calls"] == 2


async def test_the_shipped_agent_reads_a_label_and_never_a_position() -> None:
    served = Served(
        {
            "memory.search": {
                "results": [
                    {"memory_key": "owner", "content_excerpt": "norvale owner: tides"},
                    {
                        "memory_key": "rollout",
                        "content_excerpt": json.dumps(
                            {
                                "Norvale-Window": 21,
                                "frozen": True,
                                "notes": "no label here\n1. norvale  checklist: signed: twice",
                            }
                        ),
                    },
                ]
            },
            "knowledge.search": {"results": []},
        }
    )
    request = build_request(
        _task("norvale window", "norvale_checklist", "norvale owner", "frozen"),
        _endpoint(),
        BUDGET,
    )
    reply = await run_agent(request, served.post, AGENT)

    assert reply["answer"]["parts"] == {
        "norvale window": "21",
        "norvale_checklist": "signed: twice",
        "norvale owner": "tides",
        "frozen": None,
    }
    assert [item["key"] for item in reply["relied_on"]] == ["rollout", "owner"]


async def test_the_shipped_agent_reads_a_served_text_nested_too_deep_as_lines() -> None:
    deep = {"memory_key": "deep", "content_excerpt": "[" * 100_000 + "\nnorvale window: 14 days"}
    served = Served({"memory.search": {"results": [deep]}, "knowledge.search": {"results": []}})
    request = build_request(_task("norvale window"), _endpoint(), BUDGET)
    reply = await run_agent(request, served.post, AGENT)

    assert reply["answer"]["parts"] == {"norvale window": "14 days"}
    assert [item["key"] for item in reply["relied_on"]] == ["deep"]


async def test_the_shipped_agent_stops_at_max_calls() -> None:
    served = Served()
    one_call = {"max_seconds": 30, "max_calls": 1}
    request = build_request(_task("norvale window", "norvale checklist"), _endpoint(), one_call)
    reply = await run_agent(request, served.post, AGENT)

    assert [call["op"] for call in served.calls] == ["memory.search"]
    assert reply["usage"]["calls"] == 1
    assert reply["configuration"] == {
        "agent": "shipped",
        "reader": "scripted",
        "stopped": "max_calls",
    }
    assert reply["answer"]["parts"] == {"norvale window": "14 days", "norvale checklist": None}

    served = Served()
    no_call = {"max_seconds": 30, "max_calls": 0}
    reply = await run_agent(
        build_request(_task("norvale window"), _endpoint(), no_call), served.post, AGENT
    )
    assert served.calls == [] and reply["configuration"]["stopped"] == "max_calls"
    assert reply["answer"]["action"] == "abstain" and reply["usage"]["calls"] == 0


async def test_the_shipped_agent_sends_the_run_label_on_every_read() -> None:
    served = Served()
    fields = {"knowledge.search": {"namespace_scope": "all_mine", "top_k": 3}}
    request = build_request(_task("norvale window"), _endpoint(fields=fields), BUDGET)
    await run_agent(request, served.post, AGENT)

    assert [call["headers"] for call in served.calls] == [{"X-Loom-Run-Id": "run-0001"}] * 2
    assert [call["token"] for call in served.calls] == [AGENT] * 2
    assert [(call["op"], call["body"]) for call in served.calls] == [
        (
            "memory.search",
            {
                "org": ORG,
                "namespace": "team-tides",
                "agent": "release-notes",
                "query": QUERY,
                "namespace_scope": "this",
            },
        ),
        (
            "knowledge.search",
            {
                "org": ORG,
                "namespace": "docs-tides",
                "namespaces": ["docs-shared"],
                "query": QUERY,
                "namespace_scope": "all_mine",
                "top_k": 3,
            },
        ),
    ]

    # With no agent and no document collections named: every agent, and the run's namespace.
    served = Served()
    bare = _endpoint(agent=None, namespaces=None)
    await run_agent(build_request(_task("norvale window"), bare, BUDGET), served.post, AGENT)
    assert [call["body"] for call in served.calls] == [
        {
            "org": ORG,
            "namespace": "team-tides",
            "agent": "*",
            "query": QUERY,
            "namespace_scope": "this",
        },
        {"org": ORG, "namespace": "team-tides", "query": QUERY, "namespace_scope": "this"},
    ]


async def test_the_shipped_agent_refuses_an_operation_it_cannot_call() -> None:
    served = Served()
    writing = _endpoint(ops=["memory.search", "memory.set"], base_url=UNREACHABLE_BASE_URL)
    request = build_request(_task("norvale window"), writing, BUDGET)
    with pytest.raises(ValueError, match="memory.set"):
        await run_agent(request, served.post, AGENT)
    assert served.calls == []

    # As a command it exits non-zero: an error of the task, not an answer.
    env = child_environment(os.environ, [], AGENT, UNREACHABLE_BASE_URL, ORG)
    env["PYTHONPATH"] = str(ROOT)
    command = shlex.join([sys.executable, "-m", "bench.knowledge_outcomes_agent"])
    result = await run_command(command, request, env, 60, secrets=[AGENT])
    assert result.outcome == "agent_error" and "memory.set" in result.detail


async def test_the_shipped_agent_with_no_endpoint_makes_no_call() -> None:
    served = Served()
    request = build_request(_task("norvale window", "norvale owner"), None, BUDGET)
    reply = await run_agent(request, served.post, "")

    assert served.calls == []
    assert reply["answer"]["action"] == "abstain"
    assert reply["answer"]["parts"] == {"norvale window": None, "norvale owner": None}
    assert reply["relied_on"] == [] and reply["usage"]["calls"] == 0
    assert "stopped" not in reply["configuration"]
