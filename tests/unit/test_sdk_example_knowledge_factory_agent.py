"""Unit tests of `run --agent-cmd` of the knowledge factory example: the flag and its
refusals, the command's environment, task and answer, how a turn ends, the check that
the command wrote nothing, the observations, the reviewer's rule and the stand-in
command, on a scripted server. A command is a real process: the stand-in reads the
scripted server through a loopback front, and a misbehaving command is a short script
the test writes. No ClickHouse, no server and no model."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import EXAMPLE, comparable, load_example
from tests.knowledge_factory_scripted import (
    BASE,
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    OWN,
    READS,
    REPORTER,
    REVIEWER,
    TEAM,
    ScriptedLoom,
    checks,
    cleanup,
    coded,
    follow_stages,
    garbled,
    loopback,
    lost,
    misses,
    not_routed,
    patched_example,
    read,
    run,
    scripted_server,
    stage,
    tokens,
)

ROOT = EXAMPLE.parents[3]
MODULE = "knowledge_factory_agent.py"
# The module as the entry loads it, by its file's name.
LOADED = "knowledge_factory_agent"
TURNS = EXAMPLE.parent / "knowledge_factory_fixture/agent-cmd/turns.json"
SAMPLES = ROOT / "bench/fixtures/agent_command"
# The stand-in as an operator names it: this interpreter, the module and its one flag.
STAND_IN = shlex.join([sys.executable, str(EXAMPLE.parent / MODULE), "--scripted"])
TURN_STAGES = ("run_1", "investigation", "run_2")
ROLE_OF = {"run_1": "reporter", "investigation": "curator", "run_2": "reporter"}
SUBJECT_OF = {"reviewer": REVIEWER, "curator": CURATOR, "reporter": REPORTER}
DEFINITION = "definition/active-account"
SOURCE = "urn:loom:example:kf:data-dictionary"
RULE = "proposal_meets_the_reviewers_rule"
WROTE_NOTHING = [f"{name}_agent_wrote_nothing" for name in TURN_STAGES]
APPLY, CLOSE, CANCEL = (f"knowledge.corrections.{name}" for name in ("apply", "close", "cancel"))
BEGIN, COMPLETE, AUDIT, GET = "run.begin", "run.complete", "audit.list", "knowledge.corrections.get"
# What the SDK puts under the fields of a call.
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id", "run_id"}


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def module() -> ModuleType:
    return load_example(MODULE)


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> ScriptedLoom:
    loom = scripted_server(patch)
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ScriptedLoom:
    return fresh(kf, monkeypatch)


@pytest.fixture
def front(server: ScriptedLoom) -> Iterator[str]:
    """The address a child process reaches the scripted server at."""
    with loopback(server) as address:
        yield address


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """With an agent command the three tokens come from the environment. A command
    that imports the SDK finds the one of this checkout."""
    held = tokens()
    for role, key in held.items():
        monkeypatch.setenv(f"LOOM_{role.upper()}_API_KEY", key)
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "sdk/python"))
    return held


@pytest.fixture
def no_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test in which no process may be started."""

    async def started(*argv: Any, **options: Any) -> Any:
        raise AssertionError("a process was started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", started)


def command(folder: Path, change: str = "", name: str = "command.py") -> str:
    """A command of the contract that reads nothing from Loom: it answers what the
    fixture holds for its turn, after the lines of `change`, which see the task, the
    turn's name and the reply."""
    lines = [
        "import json, os, sys",
        "task = json.load(sys.stdin)",
        "turn = task['task']['turn']",
        f"turns = json.load(open({str(TURNS)!r}))",
        "usage = {'calls': 0, 'input_tokens': 0, 'output_tokens': 0}",
        "reply = {'contract': 1, 'answer': turns[turn]['scripted_answer'], 'relied_on': []}",
        "reply.update(models=[], configuration={}, usage=usage)",
        textwrap.dedent(change),
        "json.dump(reply, sys.stdout)",
    ]
    script = folder / name
    script.write_text("\n".join(lines) + "\n")
    return shlex.join([sys.executable, str(script)])


def logging(folder: Path) -> tuple[str, Path]:
    """Lines for `command` that append what the process was given to a file: its
    arguments, its task and its environment."""
    log = folder / "given.jsonl"
    given = "{'argv': sys.argv, 'task': task, 'env': dict(os.environ)}"
    return f"open({str(log)!r}, 'a').write(json.dumps({given}) + '\\n')", log


def given(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


async def run_agent(
    kf: ModuleType, path: Path, cmd: str, base: str = BASE, more: tuple[str, ...] = ()
) -> tuple[int, dict[str, Any]]:
    """Run the example with the agent command `cmd`; its exit code and result file."""
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    flags = ["--result", str(path), "--base-url", base, *names, "--agent-cmd", cmd, *more]
    return await kf.main(["run", *flags]), read(path)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path, base: str = BASE) -> int:
    loom.stage = "cleanup"
    return await cleanup(kf, path, base=base)


def turn(result: dict[str, Any], name: str) -> dict[str, Any]:
    return dict(stage(result, name)["agent_turn"])


def observed(result: dict[str, Any], name: str = "") -> dict[str, str]:
    """The outcome of each observation of a result, or of one stage of it."""
    return {
        found["name"]: found["outcome"]
        for entry in result["stages"]
        if name in ("", entry["stage"])
        for found in entry.get("agent_observations", [])
    }


def failed(result: dict[str, Any]) -> set[str]:
    return {name for name, passed in checks(result).items() if not passed}


def staged(loom: ScriptedLoom, name: str, op: str = "") -> list[dict[str, Any]]:
    return [call for call in loom.calls if call["stage"] == name and op in ("", call["op"])]


def published_nothing(loom: ScriptedLoom, result: dict[str, Any]) -> bool:
    """Whether the definition holds the hash `setup` published and no accept was sent
    by the reviewer."""
    row = loom.state["rows"][f"{TEAM}|-|{DEFINITION}"]
    first = stage(result, "setup")["revision"]["sha256"]
    return row["content_sha256"] == first and not loom.ops(APPLY, REVIEWER)


def gone(pid: int) -> bool:
    """Whether the process `pid` has ended: it is absent, or waits to be reaped."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except OSError:
        return True
    return state == "Z"


async def ended(pids: list[int]) -> bool:
    """Whether every process of `pids` has ended within five seconds."""
    for _ in range(100):
        if all(gone(pid) for pid in pids):
            return True
        await asyncio.sleep(0.05)
    return False


# ---- the passing run -------------------------------------------------------------------


async def test_the_agent_mode_with_the_scripted_command_passes_and_qualified_is_null(
    kf: ModuleType,
    module: ModuleType,
    server: ScriptedLoom,
    front: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, STAND_IN, front)
    assert code == 0, [(e["stage"], e["status"], e.get("detail")) for e in result["stages"]]
    expected = json.loads((kf.FIXTURE / module.FIXTURE_FILES[1]).read_text())["result"]
    assert comparable(result) == expected
    assert (result["mode"], result["qualified"]) == ("agent", None)
    assert result["agent"] == {"command": Path(sys.executable).name}
    entry = result["coverage"]["real_agent_run"]
    assert entry == {"kind": "criterion", "exercised": True, "gates_qualified": False}
    # The entries of the default loop read as in a default run.
    loop = kf.coverage(kf.DEFAULT_CASE, [])
    assert {n: e for n, e in result["coverage"].items() if n != "real_agent_run"} == {
        n: e for n, e in loop.items() if n != "real_agent_run"
    }
    assert loop["real_agent_run"]["needs"] == "--agent-cmd"
    # The stand-in read with the run's label, so every observation reads as the
    # scripted roles' checks do, and the top-level observations stay empty.
    assert set(observed(result)) == set(kf.AGENT_OBSERVED)
    assert set(observed(result).values()) == {"passed"} and result["observations"] == {}
    assert not set(checks(result)) & set(kf.AGENT_OBSERVED) and all(checks(result).values())
    printed = capsys.readouterr().err.splitlines()
    assert printed[0] == (
        "This run gives the reporter's and the curator's turns to the agent command;"
        " the reviewer and the grader are scripted."
    )
    assert printed[-1] == "agent run: passed; qualified is read from a deterministic default run"
    assert "qualified" not in printed[-2] and printed[-2].endswith("coverage entries exercised")
    # A status other than passed is no qualification either.
    assert kf.qualified({**result, "status": "failed"}) is None
    assert await clean(kf, server, path, front) == 0 and not server.state["rows"]


async def test_the_task_and_the_answer_match_the_contracts_sample_files(
    kf: ModuleType, server: ScriptedLoom, front: str, tmp_path: Path
) -> None:
    # A command that passes its task to the stand-in and keeps both documents.
    log = tmp_path / "documents.jsonl"
    wrapper = tmp_path / "wrapper.py"
    stand_in = shlex.split(STAND_IN)
    wrapper.write_text(
        "import json, subprocess, sys\n"
        "task = sys.stdin.buffer.read()\n"
        f"done = subprocess.run({stand_in!r}, input=task, capture_output=True)\n"
        "kept = {'task': json.loads(task), 'answer': json.loads(done.stdout)}\n"
        f"open({str(log)!r}, 'a').write(json.dumps(kept) + '\\n')\n"
        "sys.stdout.buffer.write(done.stdout)\n"
        "sys.exit(done.returncode)\n"
    )
    code, result = await run_agent(
        kf, tmp_path / "result.json", shlex.join([sys.executable, str(wrapper)]), front
    )
    assert code == 0 and [turn(result, name)["outcome"] for name in TURN_STAGES] == ["answered"] * 3
    request = json.loads((SAMPLES / "request.json").read_text())
    reply = json.loads((SAMPLES / "reply.json").read_text())
    documents = given(log)
    assert [d["task"]["task"]["turn"] for d in documents] == list(TURN_STAGES)
    for document in documents:
        task, answer = document["task"], document["answer"]
        assert set(task) == set(request) and task["contract"] == request["contract"] == 1
        # The example sends no MCP address, and no list of ops or fields.
        required = {"base_url", "org", "run_id"}
        assert required <= set(task["endpoint"]) <= set(request["endpoint"]) - {"mcp_url"}
        assert set(task["budget"]) == set(request["budget"])
        assert set(task["task"]) == {"role", "turn", "words", "inputs"}
        assert set(answer) == set(reply) and answer["contract"] == reply["contract"]
        assert answer["relied_on"]
        for item in answer["relied_on"]:
            assert set(item) == set(reply["relied_on"][0])
        assert set(reply["usage"]) - {"by_model"} == set(answer["usage"])
    # The samples themselves are in the contract's envelope as the example reads it.
    module = kf.sibling(kf.AGENT_MODULE)
    with pytest.raises(module.Refused) as shape:
        module.reply_of(json.dumps(reply).encode(), "reporter", [])
    assert shape.value.reason == "answer_shape"


async def test_models_configuration_and_usage_are_recorded_per_turn(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    change = """
        number = ['run_1', 'investigation', 'run_2'].index(turn) + 1
        model = f'example-model-{number}'
        reply['models'] = [model]
        reply['configuration'] = {'adapter': 'example', 'temperature': 0, 'turn': turn}
        reply['usage'] = {'calls': number, 'input_tokens': 100 * number, 'output_tokens': number}
        reply['usage']['by_model'] = {model: {'input_tokens': 100 * number, 'output_tokens': number}}
    """
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    assert code == 0
    for number, name in enumerate(TURN_STAGES, start=1):
        record, model = turn(result, name), f"example-model-{number}"
        assert (record["turn"], record["role"], record["outcome"]) == (
            name,
            ROLE_OF[name],
            "answered",
        )
        assert record["models"] == [model]
        assert record["configuration"] == {"adapter": "example", "temperature": 0, "turn": name}
        tokens_of = {"input_tokens": 100 * number, "output_tokens": number}
        assert record["usage"] == {"calls": number, **tokens_of, "by_model": {model: tokens_of}}
        # The task's own object is recorded, and neither the endpoint nor the budget.
        assert set(record["task"]) == {"role", "turn", "words", "inputs"}
        assert not {"endpoint", "budget", "contract", "reason"} & set(record)
        assert record["run_id"] in server.state["runs"]
    assert result["agent"] == {"command": Path(sys.executable).name}


def test_the_stand_ins_answers_equal_the_scripted_roles(kf: ModuleType) -> None:
    turns = json.loads(TURNS.read_text())
    fixture, found = kf.load_fixture()
    assert not found and list(turns) == list(TURN_STAGES)
    curation = fixture["curation.json"]
    served = {"run_1": fixture["definition.json"], "run_2": curation["amended"]}
    for name, definition in served.items():
        numbers = fixture[f"numbers/{fixture['expected.json']['runs'][name]['numbers']}.json"]
        produced = kf.weekly_report(
            definition, fixture["procedure.json"], curation["personal_request"], numbers
        )
        assert turns[name]["scripted_answer"] == {"report": produced["report"]}
    assert turns["investigation"]["scripted_answer"] == {
        "definition": curation["amended"],
        "supporting_sentence": curation["supporting_sentence"],
    }
    for name, held in turns.items():
        assert set(held) == {"role", "words", "scripted_answer"}
        assert held["role"] == ROLE_OF[name] and held["words"]


# ---- the flag and its refusals -----------------------------------------------------------

SECRET = tokens()["curator"]
REFUSED: list[tuple[str, list[str], str]] = [
    (
        "another case",
        ["--case", "dispute", "--agent-cmd", "true"],
        "--agent-cmd is not accepted with --case; valid: correction",
    ),
    (
        "an opt-in stage",
        ["--stage", "stewardship", "--agent-cmd", "true"],
        "--agent-cmd is not accepted with --stage",
    ),
    (
        "the MCP transport",
        ["--transport", "mcp", "--agent-cmd", "true"],
        "--agent-cmd is not accepted with --transport mcp",
    ),
    ("an empty command", ["--agent-cmd", ""], "argument --agent-cmd: not a command line"),
    (
        "a command that does not split",
        ["--agent-cmd", f"'{SECRET}"],
        "argument --agent-cmd: not a command line",
    ),
]


@pytest.mark.parametrize("more,said", [row[1:] for row in REFUSED], ids=[row[0] for row in REFUSED])
async def test_the_agent_command_is_refused_with_another_case_a_stage_or_the_mcp_transport(
    kf: ModuleType,
    server: ScriptedLoom,
    no_process: None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    more: list[str],
    said: str,
) -> None:
    path = tmp_path / "result.json"
    with pytest.raises(SystemExit) as usage:
        await kf.main(["run", "--result", str(path), *more])
    printed = capsys.readouterr()
    assert usage.value.code == 2 and printed.err.rstrip().endswith(f"error: {said}")
    # Options and registry words only: a word that was typed may be a token.
    assert SECRET not in printed.out + printed.err
    assert not server.calls and not path.exists()


@pytest.mark.parametrize("role", ["reviewer", "curator", "reporter"])
@pytest.mark.parametrize("spelling", ["two words", "one word"])
async def test_a_token_passed_as_an_argument_is_refused_with_the_agent_command(
    kf: ModuleType,
    server: ScriptedLoom,
    no_process: None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    role: str,
    spelling: str,
) -> None:
    key, path = f"--{role}-api-key", tmp_path / "result.json"
    typed = [key, SECRET] if spelling == "two words" else [f"{key}={SECRET}"]
    with pytest.raises(SystemExit) as usage:
        await kf.main(["run", "--result", str(path), *typed, "--agent-cmd", "true"])
    printed = capsys.readouterr()
    said = (
        f"--agent-cmd is not accepted with {key}:"
        " with an agent command the three tokens come from the environment"
    )
    assert usage.value.code == 2 and printed.err.rstrip().endswith(f"error: {said}")
    for text in (printed.out, printed.err):
        assert SECRET not in text and SECRET.split(".")[1] not in text
    assert not server.calls and not path.exists()


async def test_the_agent_command_is_refused_on_a_system_without_process_groups(
    kf: ModuleType,
    server: ScriptedLoom,
    no_process: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delattr(os, "killpg")
    with pytest.raises(SystemExit) as usage:
        await kf.main(["run", "--result", str(tmp_path / "r.json"), "--agent-cmd", "true"])
    said = "error: --agent-cmd needs a system with process groups"
    assert usage.value.code == 2 and capsys.readouterr().err.rstrip().endswith(said)
    assert not server.calls


async def test_help_lists_the_agent_flags(
    kf: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def loaded(file_name: str) -> ModuleType:
        raise AssertionError(f"the help loaded {file_name}")

    monkeypatch.setattr(kf, "sibling", loaded)
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", "--help"])
    printed = capsys.readouterr().out
    line = (
        "give the reporter's and the curator's turns to this command;"
        " see the guide, With an agent command"
    )
    assert stopped.value.code == 0 and "--agent-cmd CMD" in printed.partition("cases:")[0]
    # Under the default case, after its stages, and under no other case.
    listed = printed.partition("cases:")[2]
    assert listed.count("--agent-cmd") == 1 and f"    --agent-cmd CMD: {line}\n" in listed
    case = listed.partition("  two-source:")[0]
    assert case.lstrip().startswith(f"{kf.DEFAULT_CASE}:") and "--agent-cmd CMD" in case
    with pytest.raises(SystemExit):
        await kf.main(["cleanup", "--help"])
    assert "--agent-cmd" not in capsys.readouterr().out


async def test_a_program_that_is_not_found_ends_not_ready_before_any_write(
    kf: ModuleType,
    server: ScriptedLoom,
    no_process: None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    absent = tmp_path / "no-such-program"
    unusable = tmp_path / "not-executable"
    unusable.write_text("#!/bin/sh\n")
    for number, program in enumerate((absent, unusable, Path("kf-no-such-program-on-the-path"))):
        path = tmp_path / f"result-{number}.json"
        code, result = await run_agent(kf, path, f"{program} --flag {SECRET}")
        assert code == 3 and result["status"] == "not_ready"
        assert ("input", "--agent-cmd") in misses(result)
        found = next(m for m in stage(result, "preflight")["misses"] if m["what"] == "--agent-cmd")
        assert found == {
            "kind": "input",
            "what": "--agent-cmd",
            "detail": "the program is not found or cannot be run",
        }
        # The result names the program's file; its arguments are neither printed nor
        # recorded, and the program is not printed.
        assert result["agent"] == {"command": program.name}
        printed = capsys.readouterr()
        for text in (path.read_text(), printed.out, printed.err):
            assert "--flag" not in text and SECRET not in text
        assert program.name not in printed.err.replace(str(tmp_path), "")
    assert not [call["op"] for call in server.calls if call["op"] not in READS]


async def test_a_token_that_is_not_set_ends_not_ready_and_its_miss_names_the_variable(
    kf: ModuleType,
    server: ScriptedLoom,
    no_process: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOOM_REVIEWER_API_KEY")
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path))
    assert code == 3 and result["status"] == "not_ready"
    # The key option is a usage error beside the flag: the miss names what sets the
    # token in an agent run, and only the token that is not set.
    assert stage(result, "preflight")["misses"] == [
        {
            "kind": "input",
            "what": "LOOM_REVIEWER_API_KEY",
            "detail": "not set; with an agent command the token comes from the environment",
        }
    ]
    assert not server.calls


async def test_a_default_run_starts_no_process(
    kf: ModuleType,
    server: ScriptedLoom,
    no_process: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, LOADED, raising=False)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["mode"] == "deterministic" and result["qualified"] is True
    # The module is loaded only with the flag.
    assert LOADED not in sys.modules and "agent" not in result
    entry = result["coverage"]["real_agent_run"]
    assert (entry["exercised"], entry["needs"]) == (False, "--agent-cmd")
    assert not [e for e in result["stages"] if "agent_turn" in e or "agent_observations" in e]
    # The curator opens no run of its own without an agent command.
    assert not server.ops(BEGIN, CURATOR)


# ---- the command's environment, arguments and task ----------------------------------------


async def test_the_child_gets_the_turns_token_and_no_token_of_another_role(
    kf: ModuleType,
    server: ScriptedLoom,
    keys: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = keys["reviewer"]
    # The reviewer's token under another name, inside a longer value, and under a name
    # that begins `LOOM_`; and a provider's key, which no rule of Loom names.
    monkeypatch.setenv("OPERATOR_COPY", reviewer)
    monkeypatch.setenv("OPERATOR_HEADER", f"Bearer {reviewer} and more")
    monkeypatch.setenv("LOOM_OPERATOR_NOTE", "not a token")
    monkeypatch.setenv("PROVIDER_API_KEY", "a-provider-key")
    lines, log = logging(tmp_path)
    code, _ = await run_agent(kf, tmp_path / "result.json", command(tmp_path, lines))
    assert code == 0
    turns = given(log)
    assert [found["task"]["task"]["turn"] for found in turns] == list(TURN_STAGES)
    for found in turns:
        env, role = found["env"], found["task"]["task"]["role"]
        loom = {name for name in env if name.startswith("LOOM_")}
        assert loom == {"LOOM_API_KEY", "LOOM_BASE_URL", "LOOM_ORG"}
        assert env["LOOM_API_KEY"] == keys[role]
        assert (env["LOOM_BASE_URL"], env["LOOM_ORG"]) == (BASE, ORG)
        for other in (key for held, key in keys.items() if held != role):
            assert not [name for name, value in env.items() if other in value]
        assert "OPERATOR_COPY" not in env and "OPERATOR_HEADER" not in env
        assert env["PROVIDER_API_KEY"] == "a-provider-key"


async def test_the_token_is_in_no_argument_and_not_in_the_task(
    kf: ModuleType, server: ScriptedLoom, keys: dict[str, str], tmp_path: Path
) -> None:
    lines, log = logging(tmp_path)
    cmd = command(tmp_path, lines) + " --an-argument value"
    code, result = await run_agent(kf, tmp_path / "result.json", cmd)
    assert code == 0
    secrets = [part for key in keys.values() for part in (key, key.split(".")[1])]
    for found in given(log):
        # The command line as the operator gave it, split without a shell.
        assert found["argv"][1:] == ["--an-argument", "value"]
        for text in (json.dumps(found["argv"]), json.dumps(found["task"])):
            assert not [secret for secret in secrets if secret in text]
        endpoint = found["task"]["endpoint"]
        role = found["task"]["task"]["role"]
        assert (endpoint["base_url"], endpoint["org"]) == (BASE, ORG)
        assert (endpoint["namespace"], endpoint["agent"]) == (TEAM, f"kf-{role}")
        assert endpoint["namespaces"] == ([TEAM, OWN] if role == "reporter" else [TEAM])
        assert endpoint["run_id"] in server.state["runs"]
        assert found["task"]["budget"] == {"max_seconds": 300, "max_calls": 20}
    # The result names the program's file, never its arguments.
    assert result["agent"] == {"command": Path(sys.executable).name}
    assert "--an-argument" not in json.dumps(result)


def test_the_task_holds_no_userinfo_of_the_base_url(kf: ModuleType, tmp_path: Path) -> None:
    held = "http://operator:a-password@example.invalid"
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    flags = ["--result", str(tmp_path / "result.json"), "--base-url", held, "--agent-cmd", "true"]
    module = kf.sibling(kf.AGENT_MODULE)
    fixture, found = kf.load_fixture(None, module.FIXTURE_FILES[:1])
    assert not found
    factory = kf.Factory(kf.arguments(["run", *flags, *names]), fixture, [], agent=module)
    document = module.task_document(factory, "reporter", "run_1", "a-run", {"question": "?"})
    assert document["endpoint"]["base_url"] == BASE
    assert "a-password" not in json.dumps(document) and "operator" not in json.dumps(document)
    # The command's own client is given the address as the operator gave it.
    env = module.child_environment({}, [], "a-token", held, ORG)
    assert env == {"LOOM_API_KEY": "a-token", "LOOM_BASE_URL": held, "LOOM_ORG": ORG}


# ---- how a turn ends ----------------------------------------------------------------------

NOT_AN_ANSWER: list[tuple[str, str, str]] = [
    ("empty output", "sys.exit(0)", "no_output"),
    ("text before the JSON", "print('Here is my answer:')", "not_the_contract"),
    ("a missing answer", "del reply['answer']", "not_the_contract"),
    ("models that are not a list", "reply['models'] = 'example-model'", "not_the_contract"),
    ("another contract number", "reply['contract'] = 2", "not_the_contract"),
    ("usage without its counts", "reply['usage'] = {'calls': 1}", "not_the_contract"),
    ("an answer of the wrong shape", "reply['answer'] = {'text': 'a report'}", "answer_shape"),
    (
        "a report with one more field",
        "reply['answer']['report']['note'] = 'more'",
        "answer_shape",
    ),
]


def writes_of(loom: ScriptedLoom, name: str) -> list[str]:
    """The ops of the stage `name` that are no read, in order."""
    return [call["op"] for call in staged(loom, name) if call["op"] not in READS]


@pytest.mark.parametrize(
    "change,reason", [row[1:] for row in NOT_AN_ANSWER], ids=[row[0] for row in NOT_AN_ANSWER]
)
async def test_an_answer_that_is_not_the_contract_fails_the_stage_and_writes_nothing(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, change: str, reason: str
) -> None:
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path, change))
    entry = stage(result, "run_1")
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert entry["detail"] == f"run_1: agent_error: {reason}"
    record = entry["agent_turn"]
    assert (record["outcome"], record["reason"]) == ("agent_error", reason)
    assert not {"answer", "relied_on", "models", "configuration", "usage"} & set(record)
    # The turn's run is completed as failed, with no reliance and no reflection, and
    # nothing else is written from the turn: no grade, no report and no second turn.
    assert writes_of(server, "run_1") == [BEGIN, COMPLETE]
    closing = staged(server, "run_1", COMPLETE)[0]["body"]
    assert (closing["status"], closing["outcome"]) == ("failed", "none")
    assert not {"memories_used", "reflection"} & set(closing)
    assert server.state["runs"][record["run_id"]]["status"] == "failed"
    assert stage(result, "report")["status"] == "not_run" and "run_1" not in result["runs"]
    assert not server.ops("run.grade") and len(server.ops(BEGIN)) == 1
    assert await clean(kf, server, path) == 0 and not server.state["rows"]


async def test_a_non_zero_exit_fails_the_stage_and_names_it(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A whole answer on standard output, and words on standard error, do not count.
    change = """
        json.dump(reply, sys.stdout)
        print('the adapter failed: a-word-of-the-command', file=sys.stderr)
        sys.exit(3)
    """
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    entry = stage(result, "run_1")
    assert code == 1 and entry["detail"] == "run_1: agent_error: exit_status"
    assert entry["agent_turn"]["reason"] == "exit_status" and "answer" not in entry["agent_turn"]
    assert writes_of(server, "run_1") == [BEGIN, COMPLETE]
    # The command's standard error is discarded.
    printed = capsys.readouterr()
    assert "a-word-of-the-command" not in printed.out + printed.err + json.dumps(result)


async def test_a_command_that_floods_standard_output_is_ended_at_the_bound(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    pid = tmp_path / "pid"
    change = f"""
        open({str(pid)!r}, 'w').write(str(os.getpid()))
        while True:
            sys.stdout.write('x' * 65536)
    """
    started = time.monotonic()
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    entry = stage(result, "run_1")
    assert code == 1 and entry["detail"] == "run_1: agent_error: output_too_large"
    assert entry["agent_turn"]["reason"] == "output_too_large"
    # The command is ended when the bound is passed, long before its time budget, and
    # its output is not kept.
    module = kf.sibling(kf.AGENT_MODULE)
    assert time.monotonic() - started < module.MAX_SECONDS / 2
    assert len(json.dumps(result)) < module.MAX_OUTPUT_BYTES / 4
    assert await ended([int(pid.read_text())])
    assert writes_of(server, "run_1") == [BEGIN, COMPLETE]


@pytest.mark.parametrize(
    "configuration",
    ["{'nested': {'a': 1}}", "{'listed': [1, 2]}", "{'long': 'x' * 201}", "{'none': None}"]
    + ["{f'name-{n}': 'x' * 100 for n in range(40)}"],
    ids=["an object", "a list", "a long string", "a null", "over 4 KiB"],
)
async def test_a_configuration_that_is_nested_or_over_the_bound_fails_the_turn(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, configuration: str
) -> None:
    change = f"reply['configuration'] = {configuration}"
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    entry = stage(result, "run_1")
    assert code == 1 and entry["detail"] == "run_1: agent_error: not_the_contract"
    assert "configuration" not in entry["agent_turn"]
    assert writes_of(server, "run_1") == [BEGIN, COMPLETE]


@pytest.mark.parametrize("part", ["the whole token", "its claims part"])
async def test_an_answer_that_holds_a_role_token_is_refused_and_not_recorded(
    kf: ModuleType,
    server: ScriptedLoom,
    keys: dict[str, str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    part: str,
) -> None:
    held = "os.environ['LOOM_API_KEY']" + (".split('.')[1]" if part == "its claims part" else "")
    # Inside an answer that is otherwise the contract's.
    change = f"reply['answer']['report']['title'] = 'report ' + {held}"
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path, change))
    entry = stage(result, "run_1")
    assert code == 1 and entry["detail"] == "run_1: agent_error: credential_in_answer"
    assert "answer" not in entry["agent_turn"] and writes_of(server, "run_1") == [BEGIN, COMPLETE]
    printed = capsys.readouterr()
    secrets = [piece for key in keys.values() for piece in (key, key.split(".")[1])]
    for text in (path.read_text(), printed.out, printed.err):
        assert not [secret for secret in secrets if secret in text]


async def test_a_command_that_hangs_is_ended_at_its_budget_and_the_run_is_completed_failed(
    kf: ModuleType,
    server: ScriptedLoom,
    keys: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = kf.sibling(kf.AGENT_MODULE)
    monkeypatch.setattr(module, "MAX_SECONDS", 1)
    monkeypatch.setattr(module, "KILL_GRACE_S", 1)
    pids = tmp_path / "pids"
    # The command starts a child of its own, ignores the termination signal and sleeps.
    change = f"""
        import signal, subprocess, time
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')
        time.sleep(600)
    """
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path, change))
    entry = stage(result, "run_1")
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert entry["detail"] == "run_1: over_budget: max_seconds"
    record = entry["agent_turn"]
    assert (record["outcome"], record["reason"]) == ("over_budget", "max_seconds")
    # Neither the command nor the process it started outlives the turn.
    started = [int(pid) for pid in pids.read_text().split()]
    assert len(started) == 2 and await ended(started)
    # The turn's run is completed as failed, and no report or plan is written after it.
    assert server.state["runs"][record["run_id"]]["status"] == "failed"
    assert writes_of(server, "run_1") == [BEGIN, COMPLETE]
    assert not server.ops("knowledge.reports.submit") and not server.ops("run.grade")
    assert not server.ops("knowledge.corrections.open")
    assert stage(result, "report")["status"] == "not_run"
    printed = capsys.readouterr()
    secrets = [piece for key in keys.values() for piece in (key, key.split(".")[1])]
    for text in (path.read_text(), printed.out, printed.err):
        assert not [secret for secret in secrets if secret in text]


# ---- the command wrote nothing -------------------------------------------------------------


def a_write_by(role: str, namespace: str) -> Any:
    """Scripted after the `run.begin` of a turn: the audit log then holds a memory
    write of `role` in `namespace` that the example did not send."""

    def wrote(loom: ScriptedLoom) -> None:
        about = {"memory_key": "note/by-the-command", "memory_id": "m-1", "content_sha256": "0"}
        loom.audit_row("memory.set", namespace, f"process:{SUBJECT_OF[role]}", "", **about)

    return wrote


@pytest.mark.parametrize("namespace", [TEAM, OWN], ids=["the team namespace", "the reporter's"])
async def test_a_write_by_the_command_fails_the_stage_as_agent_wrote(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, namespace: str
) -> None:
    server.script[("run_1", BEGIN, 1)] = a_write_by("reporter", namespace)
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path))
    entry = stage(result, "run_1")
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {"run_1_agent_wrote_nothing"}
    check = next(c for c in result["checks"] if c["name"] == "run_1_agent_wrote_nothing")
    assert check["detail"] == "agent_wrote: memory.set"
    assert stage(result, "report")["status"] == "not_run"
    # Each namespace is read by the token that administers it, by the role's two actors.
    reads = [call for call in staged(server, "run_1", AUDIT) if "actor" in call["body"]]
    assert [(call["subject"], call["body"]["namespace"]) for call in reads] == [
        (REVIEWER, TEAM),
        (REPORTER, OWN),
    ]
    for call in reads:
        assert call["body"]["actor"] == [REPORTER, f"process:{REPORTER}"]
        assert call["body"]["limit"] == 500 and "event_type" not in call["body"]


async def test_the_audit_bracket_waits_for_the_turns_own_rows_and_ignores_them(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The turn's own `run.begin` and `run.complete` rows and the receipt of the
    # reflection the example's `run.complete` wrote fail nothing.
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        code, result = await run_agent(kf, tmp_path / "passing.json", command(tmp_path))
        assert code == 0 and all(checks(result)[name] for name in WROTE_NOTHING)
        run_1 = turn(result, "run_1")["run_id"]
        own = [
            (row["event_type"], json.loads(row["subject"]).get("memory_key", ""))
            for row in loom.state["audit"]
            if row["actor"] in (REPORTER, f"process:{REPORTER}") and row["namespace"] == TEAM
        ]
        assert ("memory.set", f"reflection:{run_1}") in own
        assert {"run.begin", "run.complete"} <= {event for event, _ in own}
        # `since` is the instant of the turn's own `run.begin` row, on the server's clock.
        began = staged(loom, "run_1", BEGIN)[0]["request_id"]
        row = next(r for r in loom.state["audit"] if r["request_id"] == began)
        bracket = [c["body"] for c in staged(loom, "run_1", AUDIT) if "actor" in c["body"]]
        assert bracket and all(body["since"] == row["ts"] for body in bracket)

    # A log that never shows the turn's `run.complete` row proves nothing.
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        loom.wrong.add("run.complete leaves no audit row")
        code, result = await run_agent(kf, tmp_path / "silent.json", command(tmp_path))
        assert code == 1 and failed(result) == {"run_1_agent_wrote_nothing"}
        check = next(c for c in result["checks"] if c["name"] == "run_1_agent_wrote_nothing")
        assert check["detail"] == "not_visible_in_time"
        assert not [c for c in staged(loom, "run_1", AUDIT) if "actor" in c["body"]]

    # A row of the command on a later page is found: the list is read to its end.
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        loom.audit_page = 1
        loom.script[("run_1", BEGIN, 1)] = a_write_by("reporter", TEAM)
        code, result = await run_agent(kf, tmp_path / "paged.json", command(tmp_path))
        assert code == 1 and failed(result) == {"run_1_agent_wrote_nothing"}
        paged = [c["body"] for c in staged(loom, "run_1", AUDIT) if "actor" in c["body"]]
        assert len([body for body in paged if body.get("cursor")]) >= 2

    # A server that does not filter by actor has not shown the role's rows.
    with monkeypatch.context() as patch:
        loom = fresh(kf, patch)
        loom.wrong.add("audit.list does not know actor")
        code, result = await run_agent(kf, tmp_path / "unfiltered.json", command(tmp_path))
        assert code == 1 and failed(result) == {"run_1_agent_wrote_nothing"}
        check = next(c for c in result["checks"] if c["name"] == "run_1_agent_wrote_nothing")
        assert check["detail"] == "the server did not apply the actor filter"


# ---- observations --------------------------------------------------------------------------


async def test_a_report_that_differs_is_an_observation_and_does_not_fail_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    change = """
        if turn == 'run_2':
            reply['answer']['report']['accounts'] = 7
    """
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    assert code == 0 and result["status"] == "passed" and all(checks(result).values())
    assert stage(result, "run_2")["status"] == "passed"
    seen = observed(result, "run_2")
    assert seen["run_2_grade_is_pass"] == "failed"
    assert seen["control_unaffected_by_the_correction"] == "failed"
    # The report is the command's, and the grade the reviewer sent is the grader's.
    assert result["runs"]["run_2"]["report"]["accounts"] == 7
    assert result["runs"]["run_2"]["graded"]["grade"] == "fail"
    assert staged(server, "run_2", "run.grade")[0]["body"]["grade"] == "fail"
    # The evidence stage compares each run with the grade the example sent.
    assert observed(result, "evidence")["run_2_evidence_read"] == "passed"
    # An observation is no check: the checks hold what Loom did.
    assert not set(checks(result)) & set(kf.AGENT_OBSERVED)


async def test_a_turn_without_a_receipt_prints_not_recorded(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The command reads nothing, so no read carries the label of a turn's run.
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path))
    assert code == 0 and result["status"] == "passed" and all(checks(result).values())
    assert not [call for call in server.calls if call["run"]]
    for name in ("run_1", "run_2"):
        entry = stage(result, name)
        assert entry["revision"] == "not_recorded" and entry["status"] == "passed"
        seen = observed(result, name)
        assert seen[f"{name}_revision_recorded"] == "not_recorded"
        assert seen[f"{name}_served_the_published_copy"] == "not_recorded"
        # What Loom serves is still a failing check, made on the example's own read.
        served = (f"{name}_first_result_governed", f"{name}_served_text_equals_approved")
        assert all(checks(result)[check] for check in served)
        # The control read is the example's, and says so.
        control = result["runs"][name]["control"]["revision"]
        assert control["read"] == "memory.get before the turn, not labelled"
    listed = observed(result, "evidence")
    assert listed["run_1_listed_failed_under_the_reported_revision"] == "not_recorded"
    assert listed["run_2_listed_passed_under_the_published_revision"] == "not_recorded"
    # The command named no key, so each run reports none.
    assert [call["body"]["memories_used"] for call in server.ops(COMPLETE)] == [[], [], []]
    assert observed(result)["run_1_credit_counts"] == "failed"


async def test_a_first_report_with_a_rate_writes_no_reflection_and_the_report_cites_the_run_alone(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    change = """
        if turn == 'run_1':
            reply['answer']['report']['active_rate'] = '67.0 %'
    """
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    assert code == 0 and result["status"] == "passed" and all(checks(result).values())
    run_1 = turn(result, "run_1")["run_id"]
    assert "reflection" not in staged(server, "run_1", COMPLETE)[0]["body"]
    assert not [key for key in server.state["rows"] if "reflection:" in key]
    # A cited reflection that does not exist is refused: the report cites the run alone.
    filed = server.ops("knowledge.reports.submit")
    assert filed and all(call["body"]["evidence"] == [f"run:{run_1}"] for call in filed)
    report = stage(result, "report")
    assert report["personal_request"]["reader_writes_in_the_team_namespace"] == []
    assert checks(result)["reader_wrote_only_its_reflection_to_the_team"]
    assert observed(result)["run_1_grade_is_fail"] == "failed"
    assert observed(result, "evidence")["problem_recorded_by_the_reporter"] == "not_recorded"


async def test_a_null_report_is_recorded_and_writes_no_reflection(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    change = """
        if turn == 'run_1':
            reply['answer']['report'] = None
    """
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    assert code == 0 and result["runs"]["run_1"]["report"] is None
    assert "reflection" not in staged(server, "run_1", COMPLETE)[0]["body"]
    assert observed(result)["run_1_grade_is_fail"] == "passed"


# ---- the reviewer's rule -------------------------------------------------------------------


def proposing(change: str) -> str:
    return f"if turn == 'investigation':\n    {change}"


async def rejected_proposal(
    kf: ModuleType, loom: ScriptedLoom, tmp_path: Path, change: str
) -> dict[str, Any]:
    """Run with a curator's turn changed by `change` and return the result of a run
    that the reviewer's rule stopped at `review`: the plan is rejected, no accept was
    sent for it and the definition holds the text it held."""
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path, proposing(change)))
    entry = stage(result, "review")
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert RULE in failed(result) and stage(result, "publication")["status"] == "not_run"
    # The second attempt was closed with the command's text and reads rejected, by the
    # reviewer's cancel with a reason that holds no word of the proposal.
    second = result["ids"]["correction_ids"][1]
    assert loom.state["corrections"][second]["plan_state"] == "rejected"
    assert entry["rejected"]["correction_id"] == second
    assert entry["rejected"]["plan_state"] == "rejected"
    cancel = loom.ops(CANCEL, REVIEWER)
    assert [call["body"]["correction_id"] for call in cancel] == [second]
    assert cancel[0]["body"]["reason"] == kf.RULE_REASON
    assert published_nothing(loom, result)
    assert await clean(kf, loom, path) == 0 and not loom.state["corrections"]
    return result


def rule_detail(result: dict[str, Any]) -> str:
    return next(c["detail"] for c in result["checks"] if c["name"] == RULE)


@pytest.mark.parametrize(
    "change",
    [
        "reply['answer']['definition']['term'] = 'active user'",
        "reply['answer']['definition']['aliases'] = ['active accounts', 'actives']",
        "reply['answer']['definition']['source_column'] = 'active_users'",
    ],
    ids=["term", "aliases", "source_column"],
)
async def test_a_proposal_that_differs_in_a_reviewed_field_is_cancelled_and_nothing_is_published(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, change: str
) -> None:
    result = await rejected_proposal(kf, server, tmp_path, change)
    module = kf.sibling(kf.AGENT_MODULE)
    proposed = turn(result, "investigation")["answer"]["definition"]
    reviewed = kf.load_fixture()[0]["curation.json"]["amended"]
    detail = rule_detail(result)
    assert detail == (
        "proposal_differs_in_a_reviewed_field"
        f" proposed {module.reviewed_sha256(proposed)} reviewed {module.reviewed_sha256(reviewed)}"
    )
    # The hashes differ, and no word of the proposal is in the detail.
    assert len(set(detail.split()[2::2])) == 2 and "active" not in detail.partition(" ")[2]


async def test_a_body_of_the_commands_own_is_published_inside_the_reviewed_fields(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    body = "An account with a sign-in in the reporting week, counted from active_accounts."
    change = proposing(f"reply['answer']['definition']['body'] = {body!r}")
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    assert code == 0 and all(checks(result).values())
    rule = [(c["stage"], c["passed"]) for c in result["checks"] if c["name"] == RULE]
    assert rule == [("review", True), ("publication", True)]
    # The published text is the command's, in a value whose reviewed fields are the
    # fixture's, and the fresh run was served it.
    reviewed = kf.load_fixture()[0]["curation.json"]["amended"]
    row = server.state["rows"][f"{TEAM}|-|{DEFINITION}"]
    assert row["value"] == {**reviewed, "body": body}
    assert checks(result)["published_hash_is_the_amended_hash"]
    assert checks(result)["run_2_served_text_equals_approved"]
    # One turn supplied both later attempts: the command ran three times in all.
    assert len(server.ops(BEGIN)) == 3 and len(server.ops(BEGIN, CURATOR)) == 1


@pytest.mark.parametrize(
    "sentence,reason",
    [
        ("The numbers source is rebuilt every night.", "citation_not_found"),
        (
            "The weekly numbers source has one row per reporting week with two columns.",
            "quote_lacks_the_corrected_column",
        ),
    ],
    ids=["a sentence the document lacks", "a quote without the corrected column"],
)
async def test_a_proposal_whose_citation_is_not_found_is_cancelled_and_nothing_is_published(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, sentence: str, reason: str
) -> None:
    change = f"reply['answer']['supporting_sentence'] = {sentence!r}"
    result = await rejected_proposal(kf, server, tmp_path, change)
    assert rule_detail(result).startswith(f"{reason} proposed ")
    # The plan the reviewer read cites the command's sentence as it gave it.
    plans = [call["body"].get("plan") for call in staged(server, "review", CLOSE)]
    assert [plan[0]["citations"][0]["quote"] for plan in plans if plan] == [sentence]
    # The reviewed fields are the fixture's: the two hashes are equal.
    hashes = rule_detail(result).split()[2::2]
    assert len(hashes) == 2 and len(set(hashes)) == 1


async def test_a_proposal_the_server_refuses_at_close_fails_the_stage_and_nothing_is_published(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The close of the second attempt, the first in the stage: the server's own
    # support rule refuses the plan, so no plan exists.
    server.script[("review", CLOSE, 1)] = coded(422, "VALIDATION_FAILED")
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path))
    entry = stage(result, "review")
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {RULE}
    assert rule_detail(result) == "refused_at_close: 422 VALIDATION_FAILED"
    assert not server.ops(CANCEL, REVIEWER) and published_nothing(server, result)
    assert stage(result, "publication")["status"] == "not_run"
    assert await clean(kf, server, path) == 0 and not server.state["corrections"]


async def test_a_proposal_that_cites_no_words_is_refused_at_close_and_nothing_is_published(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    change = proposing("reply['answer']['supporting_sentence'] = ''")
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path, change))
    entry = stage(result, "review")
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    # A citation without quoted words is refused before any read: no plan exists, so
    # the reviewer has none to cancel.
    assert failed(result) == {RULE}
    assert rule_detail(result) == "refused_at_close: 422 VALIDATION_FAILED"
    assert not server.ops(CANCEL, REVIEWER) and published_nothing(server, result)
    # The close cited the command's sentence as it gave it, not the fixture's.
    plans = [call["body"].get("plan") for call in staged(server, "review", CLOSE)]
    assert [plan[0]["citations"][0]["quote"] for plan in plans if plan] == [""]
    assert stage(result, "publication")["status"] == "not_run"
    assert await clean(kf, server, path) == 0 and not server.state["corrections"]


def test_the_reviewers_rule_reads_the_quote_from_the_spans_of_the_passage(
    module: ModuleType,
) -> None:
    reviewed = {"term": "t", "aliases": ["a"], "source_column": "active_accounts", "body": "b"}
    passage = "two columns. The column active_accounts replaces it. More words"
    start = passage.index("The column")
    found = {"verdict": "found", "passage": passage, "quote_spans": [[start, start + 37]]}
    item = {"proposed": {**reviewed, "body": "another body"}, "citations": [found]}
    assert module.rule_miss(item, reviewed) == ""
    # The column name beside the quote, in the passage alone, does not count.
    beside = {**found, "quote_spans": [[0, 12]]}
    assert module.rule_miss({**item, "citations": [beside]}, reviewed).startswith(
        "quote_lacks_the_corrected_column "
    )
    # Two citations, no citation, and a proposal that is no object are not accepted.
    for citations in ([found, found], []):
        miss = module.rule_miss({**item, "citations": citations}, reviewed)
        assert miss.startswith("citation_not_found ")
    assert module.rule_miss({"proposed": "text", "citations": [found]}, reviewed).startswith(
        "proposal_differs_in_a_reviewed_field "
    )
    # A reviewed field is compared as a JSON value: a missing one is not a null.
    partial = {name: value for name, value in reviewed.items() if name != "aliases"}
    assert module.rule_miss({"proposed": partial, "citations": [found]}, reviewed)


# ---- every check has a fault ---------------------------------------------------------------

FAULTS: list[tuple[str, tuple[str, str, int], Any, str, str]] = [
    ("a write in run 1", ("run_1", BEGIN, 1), a_write_by("reporter", TEAM), "", WROTE_NOTHING[0]),
    (
        "a write in the curator's turn",
        ("investigation", BEGIN, 1),
        a_write_by("curator", TEAM),
        "",
        WROTE_NOTHING[1],
    ),
    ("a write in run 2", ("run_2", BEGIN, 1), a_write_by("reporter", OWN), "", WROTE_NOTHING[2]),
    (
        "a proposal that is not the reviewed correction",
        ("setup", "memory.set", 1),
        None,
        proposing("reply['answer']['definition']['term'] = 'active user'"),
        RULE,
    ),
]


@pytest.mark.parametrize(
    "after,change,answer,failing", [row[1:] for row in FAULTS], ids=[row[0] for row in FAULTS]
)
async def test_an_agent_check_fails_when_its_property_does_not_hold(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    after: tuple[str, str, int],
    change: Any,
    answer: str,
    failing: str,
) -> None:
    if change is not None:
        server.script[after] = change
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path, answer))
    assert code == 1 and failed(result) == {failing}
    assert await clean(kf, server, path) == 0 and not server.state["rows"]


def test_every_check_of_the_agent_expected_result_has_a_fault(
    kf: ModuleType, module: ModuleType
) -> None:
    expected = json.loads((kf.FIXTURE / module.FIXTURE_FILES[1]).read_text())["result"]
    default = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    held = {check["name"] for check in expected["checks"]}
    loop = {check["name"] for check in default["checks"]}
    # The mode adds its own checks and moves the observed ones out of the checks.
    assert held - loop == {failing for *_, failing in FAULTS}
    assert loop - held == set(kf.AGENT_OBSERVED)
    assert all(check["passed"] for check in expected["checks"])
    seen = [o["name"] for entry in expected["stages"] for o in entry.get("agent_observations", [])]
    assert sorted(seen) == sorted(kf.AGENT_OBSERVED)


async def test_a_check_of_what_loom_did_still_fails_in_an_agent_run(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The server stores a proposal as an accepted row: a property of Loom, which no
    # answer of the command decides.
    server.wrong.add("proposals are active")
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path))
    assert code == 1 and stage(result, "review")["status"] == "failed"
    assert "proposal_recorded_as_proposed" in failed(result)
    assert not failed(result) & set(kf.AGENT_OBSERVED)


# ---- what every module of the example keeps ------------------------------------------------


def by_the_command(loom: ScriptedLoom) -> list[dict[str, Any]]:
    """The calls a command sent: those that arrived over the loopback front."""
    return [call for call in loom.calls if call.get("front") == "loopback"]


async def test_every_op_agent_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, front: str, tmp_path: Path
) -> None:
    code, _ = await run_agent(kf, tmp_path / "result.json", STAND_IN, front)
    assert code == 0
    for op, fields in module.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
    # The stand-in's reads, each with fields preflight asked for.
    sent = by_the_command(server)
    assert {call["op"] for call in sent} == {"memory.get", "memory.search", "knowledge.get"}
    for call in sent:
        assert set(call["body"]) - IDENTITY <= set(module.NEEDS[call["op"]]), call["op"]
    # The calls the mode adds to the example's own: the curator's run, the audit
    # bracket of each turn and the reviewer's read of the proposal.
    own = [call for call in server.calls if call.get("front") != "loopback"]
    added = [call for call in own if call["op"] in (BEGIN, COMPLETE) and call["subject"] == CURATOR]
    added += [call for call in own if call["op"] == AUDIT and "actor" in call["body"]]
    added += [call for call in staged(server, "review", GET) if call["subject"] == REVIEWER][:1]
    assert {call["op"] for call in added} == {BEGIN, COMPLETE, AUDIT, GET}
    for call in added:
        assert set(call["body"]) - IDENTITY <= set(module.NEEDS[call["op"]]), call["op"]
    # The mode adds no op the default loop does not probe, and the probe asked for both.
    assert set(module.NEEDS) <= set(kf.NEEDS)
    assert kf.merged(kf.NEEDS, module.NEEDS) == kf.NEEDS
    assert server.ops("ops.capabilities")
    # `cancel` is sent only for a proposal the reviewer does not accept.
    assert not server.ops(CANCEL, REVIEWER) and CANCEL in module.NEEDS


async def test_every_call_of_agent_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: ScriptedLoom, front: str, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, STAND_IN, front)
    assert code == 0
    runs = {turn(result, name)["run_id"]: name for name in TURN_STAGES}
    sent = by_the_command(server)
    assert sent
    for call in sent:
        body, op = call["body"], call["op"]
        # A command reads, and only in the run's org and its role's namespaces.
        assert op in READS and body["org"] == ORG, op
        assert (body["user_id"], body["session_id"]) == ("-", "-"), op
        name = call["stage"]
        assert call["subject"] == SUBJECT_OF[ROLE_OF[name]], op
        personal = (op, body.get("memory_key")) == ("memory.get", kf.PERSONAL_KEY)
        assert body["namespace"] == (OWN if personal else TEAM), op
        # Every read carries the label of its turn's run but the reporter's own read.
        assert call["run"] == ("" if personal else next(r for r, n in runs.items() if n == name))
    # The receipts of each turn's run are the command's: the example's own reads of
    # the turn stages carry no label.
    own = [call for call in server.calls if call.get("front") != "loopback"]
    assert not [call for call in own if call["stage"] in TURN_STAGES and call["run"]]
    assert set(server.served) == set(runs)
    assert await clean(kf, server, path, front) == 0 and not server.state["rows"]


async def test_agent_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, module: ModuleType, server: ScriptedLoom, front: str, tmp_path: Path
) -> None:
    code, _ = await run_agent(kf, tmp_path / "result.json", STAND_IN, front)
    assert code == 0 and MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(module.NEEDS))
    searches = [call["body"] for call in by_the_command(server) if call["op"] == "memory.search"]
    # One search per reporter's turn, with the fields the task gave.
    assert len(searches) == 2
    for body in searches:
        assert {name: body[name] for name in kf.SEARCH} == kf.SEARCH
        assert (body["rerank"], body["retrieval_budget"]) == ("none", "fast")
        assert (body["namespace_scope"], body["search_mode"]) == ("this", "rrf")
        assert not {"explain", "live", "memory_type"} & set(body)


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_agent_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: ScriptedLoom, no_process: None, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path))
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, "setup")["status"] == "not_run"


AFTER_THE_PROBE = [
    ("run_1", AUDIT, 1),
    ("investigation", BEGIN, 1),
    ("investigation", COMPLETE, 1),
    ("investigation", AUDIT, 1),
    # The reviewer's read of the second attempt, after the reporter's two reads.
    ("review", GET, 3),
]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_agent_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    # A build that does not serve the op: a 404 without a code.
    server.script[at] = not_routed()
    code, result = await run_agent(kf, path, command(tmp_path))
    entry, op = stage(result, at[0]), at[1]
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"].startswith(f"{op} as ") and entry["detail"].endswith("404")
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"
    assert not server.state["rows"]


async def test_the_default_run_passes_when_only_an_op_of_agent_is_missing(
    kf: ModuleType, module: ModuleType
) -> None:
    # The mode calls no op the default loop does not call: there is no op of its own
    # whose absence a default run could meet.
    assert not set(module.NEEDS) - set(kf.NEEDS)
    for op, fields in module.NEEDS.items():
        assert set(fields) <= set(kf.NEEDS[op]), op


async def test_agent_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def the_audit_log_lags(loom: ScriptedLoom) -> None:
        # The reviewer's first two reads reach a replica without the `run.complete` row.
        loom.lag(REVIEWER, AUDIT, 2)

    def the_plan_lags(loom: ScriptedLoom) -> None:
        # The reviewer's first read reaches a replica without the second attempt's plan.
        loom.lag(REVIEWER, GET, 1)

    for name in TURN_STAGES:
        server.script[(name, COMPLETE, 1)] = the_audit_log_lags
    server.script[("review", CLOSE, 1)] = the_plan_lags
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path))
    assert code == 0 and result["status"] == "passed" and all(checks(result).values())
    assert all(reads == 0 for _, reads in server.lagging.values())
    # Each write once: three runs begun and three completed.
    assert len(server.ops(BEGIN)) == len(server.ops(COMPLETE)) == 3


WRITES = [("investigation", BEGIN, 1), ("investigation", COMPLETE, 1), ("run_1", COMPLETE, 1)]


@pytest.mark.parametrize("at", WRITES, ids=[" ".join(map(str, at)) for at in WRITES])
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_agent_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, at: tuple[str, str, int], how: str
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[at] = ends[how]
    code, result = await run_agent(kf, path, command(tmp_path))
    name, op, _ = at
    entry = stage(result, name)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert entry["detail"].startswith(f"{op} as ")
    # The write was sent once, and a run that could not be opened started no turn.
    assert len(staged(server, name, op)) == 1
    assert ("agent_turn" in entry) == (op == COMPLETE)
    assert await clean(kf, server, path) == 0


async def test_a_failed_turn_is_not_started_again(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    started = tmp_path / "started"
    change = f"""
        open({str(started)!r}, 'a').write(turn + '\\n')
        if turn == 'investigation':
            sys.exit(1)
    """
    code, result = await run_agent(kf, tmp_path / "result.json", command(tmp_path, change))
    assert code == 1 and stage(result, "investigation")["status"] == "failed"
    assert started.read_text().split() == ["run_1", "investigation"]
    # The first attempt of the pass is the fixture's and stays as it was recorded.
    assert stage(result, "investigation")["correction"]["plan_state"] == "awaiting_review"
    assert stage(result, "review")["status"] == "not_run"


async def test_a_failure_at_each_call_of_agent_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_agent(kf, tmp_path / "passing.json", command(tmp_path))
        assert code == 0
    # Each call the mode adds to a passing run, as the script names it: the audit reads
    # of each turn, the curator's run and the reviewer's read of the proposal.
    each: list[tuple[str, str, int]] = []
    counted: dict[tuple[str, str], int] = {}
    for call in passing.calls:
        key = (call["stage"], call["op"])
        counted[key] = counted.get(key, 0) + 1
        audit = call["op"] == AUDIT and call["stage"] in TURN_STAGES
        curation = call["stage"] == "investigation" and call["op"] in (BEGIN, COMPLETE)
        if audit or curation or (*key, counted[key]) == ("review", GET, 3):
            each.append((*key, counted[key]))
    assert set(AFTER_THE_PROBE) <= set(each) and len(each) == len(set(each)) >= 15
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_agent(kf, path, command(tmp_path))
            assert code == 1 and result["status"] == "failed", failing
            assert stage(result, failing[0])["status"] == "failed", failing
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["rows"] and not loom.state["corrections"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_agent(
    kf: ModuleType,
    server: ScriptedLoom,
    keys: dict[str, str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "result.json"
    code, result = await run_agent(kf, path, command(tmp_path))
    assert code == 0 and await clean(kf, server, path) == 0
    # The recorded task of each turn is in the file that is read below.
    assert all("task" in turn(result, name) for name in TURN_STAGES)
    printed = capsys.readouterr()
    # The whole token, and its claims alone.
    secrets = [part for key in keys.values() for part in (key, key.split(".")[1])]
    for text in (path.read_text(), printed.out, printed.err):
        assert not [secret for secret in secrets if secret in text]


def test_a_usage_report_of_the_contract_is_kept_and_another_is_refused(
    module: ModuleType,
) -> None:
    usage = {"calls": 2, "input_tokens": 10, "output_tokens": 3, "more": "dropped"}
    assert module.usage_of(usage) == {"calls": 2, "input_tokens": 10, "output_tokens": 3}
    by_model = {"m": {"input_tokens": 10, "output_tokens": 3, "more": 1}}
    kept = module.usage_of({**usage, "by_model": by_model})
    assert kept["by_model"] == {"m": {"input_tokens": 10, "output_tokens": 3}}
    for wrong in (None, {}, {**usage, "calls": -1}, {**usage, "calls": True}):
        assert module.usage_of(wrong) is None
    assert module.usage_of({**usage, "by_model": {"m": {"input_tokens": 1}}}) is None
    assert module.usage_of({**usage, "by_model": ["m"]}) is None


def test_without_its_flag_the_stand_in_says_what_it_is_and_exits_2(
    module: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert module.main([]) == 2 and module.main(["--scripted", "more"]) == 2
    printed = capsys.readouterr()
    assert not printed.out and printed.err.count("the stand-in command") == 2
    assert printed.err.splitlines()[0].startswith("knowledge_factory_agent.py --scripted is")


def test_the_guide_names_the_agent_mode(kf: ModuleType) -> None:
    guide = (ROOT / "docs/guides/knowledge-factory-workflow.md").read_text()
    assert "\n## With an agent command\n" in guide
    section = guide.partition("\n## With an agent command\n")[2].partition("\n## ")[0]
    for word in (
        kf.AGENT_FLAG,
        f"{MODULE} --scripted",
        "agent_turn",
        "agent_observations",
        "not_recorded",
        kf.RULE,
        "agent_wrote_nothing",
        "On each surface:",
    ):
        assert word in section, word
    for name in sorted(kf.AGENT_OBSERVED):
        assert (
            f"`{name}`" in section
            or f"`{name.replace('run_1', 'run_N')}`" in section
            or (f"`{name.replace('run_2', 'run_N')}`" in section)
        ), name
    assert httpx  # the scripted server answers through it
