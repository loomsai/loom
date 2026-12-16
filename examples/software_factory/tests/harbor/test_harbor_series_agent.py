"""The corrections study's Claude Code agent: correction turns, resume, receipt, drain.

`fixtures/claude-code-two-process/` holds the two stream files of one resumed session,
recorded from Harbor 0.27.0 running `SeriesClaudeCode` with Claude Code 2.1.326 as user
`agent` under Harbor's CLAUDE_CONFIG_DIR, against a scripted stand-in for the Messages
API (no provider call): the task turn wrote a file breaking LOG-1 and ERR-1, and the one
correction turn fixed it.
"""

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from harbor.agents.installed.claude_code import ClaudeCode

from examples.software_factory.harbor import series_agent
from examples.software_factory.harbor.series_agent import DrainTimeout, SeriesClaudeCode
from examples.software_factory.tests.harbor.test_harbor_conventions import (
    ERR_1,
    ERR_2,
    LOG_1,
    new_file_diff,
)

FIXTURE = Path(__file__).parent / "fixtures" / "claude-code-two-process"
SESSION = "e76c3d55-edd1-4dbf-aece-9dda90c53089"
INIT_ROW = json.dumps({"type": "system", "subtype": "init", "session_id": SESSION}) + "\n"
OK_RESULT = json.dumps({"type": "result", "subtype": "success", "is_error": False}) + "\n"
# Claude Code's last row after an upstream failure: the process started, then its
# request failed after retries.
OVERLOADED = (
    json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 529})
    + "\n"
)
RUN_ENV = {"CLAUDE_CONFIG_DIR": "/logs/agent/sessions", "ANTHROPIC_API_KEY": "sk-test"}
BAD = new_file_diff("src/flask/extra.py", ['    print("debug")'])
CLEAN = new_file_diff("src/flask/extra.py", ["    logger.debug('debug')"])


async def harbor_run(self, instruction, environment, context):
    """Harbor's ClaudeCode.run, reduced to its two agent commands: the setup call
    that carries CLAUDE_CONFIG_DIR, then `claude` with the instruction variable."""
    await self.exec_as_agent(environment, "mkdir -p $CLAUDE_CONFIG_DIR/projects/-app", env=RUN_ENV)
    command = (
        "claude --verbose --output-format=stream-json --print | tee /logs/agent/claude-code.txt"
    )
    await self.exec_as_agent(environment, command, env={**RUN_ENV, "INSTRUCTION": instruction})


def stream_of(command):
    """The stream file a `grep ... <path> || true` command reads."""
    return command.split(" || ")[0].rsplit("/", 1)[1]


class FakeEnvironment:
    """Answers the commands the agent runs and records each with its environment."""

    def __init__(self, diffs, *, job_files=(0,), init_rows=None, results=None, fail_on=None):
        self.diffs = list(diffs)
        self.job_files = list(job_files)
        # The `grep` output for a stream file, by its name; INIT_ROW and OK_RESULT else.
        self.init_rows = init_rows or {}
        self.results = results or {}
        self.fail_on = fail_on
        self.calls = []

    async def exec(self, command, user=None, env=None, cwd=None, timeout_sec=None):
        self.calls.append((command, env))
        if self.fail_on and self.fail_on in command:
            return SimpleNamespace(return_code=1, stdout="", stderr="failed")
        if "git rev-parse HEAD" in command:
            out = "0123abc\n"
        elif "--no-ext-diff" in command:
            out = self.diffs.pop(0)
        elif '"subtype":"init"' in command:
            out = self.init_rows.get(stream_of(command), INIT_ROW)
        elif '"type":"result"' in command:
            out = self.results.get(stream_of(command), OK_RESULT)
        elif "loom-flush" in command:
            out = f"{self.job_files.pop(0) if len(self.job_files) > 1 else self.job_files[0]}\n"
        else:
            out = ""
        return SimpleNamespace(return_code=0, stdout=out, stderr="")

    def commands(self, needle):
        return [(command, env) for command, env in self.calls if needle in command]


class SeriesAgent(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.logs = Path(self.directory.name)
        conventions = self.logs / "conventions.json"
        conventions.write_text(json.dumps({"schema": 1, "conventions": [LOG_1, ERR_1, ERR_2]}))
        self.conventions = str(conventions)

    def agent(self, *, plugin=False, task_index=1):
        return SeriesClaudeCode(
            logs_dir=self.logs,
            model_name="anthropic/claude-sonnet-4-5",
            version="2.1.326",
            conventions_path=self.conventions,
            task_index=task_index,
            plugin=plugin,
        )

    def run_agent(self, agent, environment):
        with mock.patch.object(ClaudeCode, "run", harbor_run):
            asyncio.run(agent.run("Add a helper.", environment, None))

    def receipt(self):
        return json.loads((self.logs / "series-agent.json").read_text())

    def test_correction_rounds_stop_when_clean(self):
        environment = FakeEnvironment([BAD, CLEAN])
        self.run_agent(self.agent(), environment)
        receipt = self.receipt()
        self.assertEqual([r["violations"] for r in receipt["rounds"]], [["LOG-1"], []])
        self.assertEqual(receipt["final"]["violations"], [])
        self.assertEqual(receipt["corrections"], ["LOG-1"])
        self.assertEqual(receipt["streams"], ["claude-code.txt", "claude-code-r1.txt"])
        self.assertEqual(receipt["session_ids"], [SESSION, SESSION])
        self.assertEqual(receipt["processes"], 2)
        self.assertEqual((receipt["step"], receipt["run_completed"]), ("done", True))
        self.assertIsNone(receipt["capture_drain_s"])
        self.assertEqual(len(environment.commands("--resume")), 1)
        self.assertEqual(environment.commands("loom-flush"), [])
        self.assertFalse((self.logs / "series-agent.json.partial").exists())
        # The diff is taken against the base commit read before the first turn, and
        # leaves out the guidance file the Loom arms' image adds.
        [diff_command, _] = environment.commands("--no-ext-diff")[0]
        self.assertIn("diff --no-color --no-ext-diff 0123abc", diff_command)
        self.assertEqual(diff_command.count(series_agent.DIFF_PATHSPEC), 2)
        self.assertIn("':(exclude)CLAUDE.md'", series_agent.DIFF_PATHSPEC)

    def test_dropped_convention_draws_no_correction_round(self):
        # Qualification dropped DBG-1: the series agent, built from the job a series
        # slot gets, is never corrected on it; one built from the full file is.
        from examples.software_factory.harbor import corrections
        from examples.software_factory.tests.harbor.test_harbor_series import DBG_1, Study

        study = Study(self.logs / "study", conventions=(LOG_1, DBG_1), kept=("LOG-1",))
        corrections.write_qualified_conventions(study.protocol)
        slot = study.protocol["schedule"][0]  # No Loom, task 1
        kwargs = corrections.job_config(study.protocol, slot, "job")["agents"][0]["kwargs"]
        debug = new_file_diff("src/flask/extra.py", ["    breakpoint()"])
        clean = new_file_diff("src/flask/extra.py", ["    pass"])
        for conventions, diffs, rounds in (
            (kwargs["conventions_path"], [debug], [[]]),
            (str(study.conventions), [debug, clean], [["DBG-1"], []]),
        ):
            environment = FakeEnvironment(diffs)
            agent = SeriesClaudeCode(
                logs_dir=self.logs,
                model_name="anthropic/claude-sonnet-4-5",
                **{**kwargs, "conventions_path": conventions},
            )
            self.run_agent(agent, environment)
            self.assertEqual([r["violations"] for r in self.receipt()["rounds"]], rounds)
            self.assertEqual(len(environment.commands("--resume")), len(rounds) - 1)

    def test_residual_violations_after_two_rounds(self):
        environment = FakeEnvironment([BAD, BAD, BAD])
        self.run_agent(self.agent(), environment)
        receipt = self.receipt()
        self.assertEqual([r["violations"] for r in receipt["rounds"]], [["LOG-1"], ["LOG-1"]])
        self.assertEqual(receipt["final"]["violations"], ["LOG-1"])
        self.assertEqual(receipt["processes"], 3)
        self.assertEqual(
            receipt["streams"], ["claude-code.txt", "claude-code-r1.txt", "claude-code-r2.txt"]
        )
        tees = [command.rsplit("tee ", 1)[1] for command, _ in environment.commands("--resume")]
        self.assertEqual(tees, ["/logs/agent/claude-code-r1.txt", "/logs/agent/claude-code-r2.txt"])

    def test_plugin_loaded_from_run_config_dir(self):
        agent = self.agent(plugin=True)
        self.assertTrue(agent.build_cli_flags().endswith(f"--plugin-dir {series_agent.PLUGIN_DIR}"))
        self.assertNotIn("--plugin-dir", self.agent().build_cli_flags())
        environment = FakeEnvironment([BAD, CLEAN], job_files=(2, 0))
        with mock.patch.object(series_agent.asyncio, "sleep", mock.AsyncMock()):
            self.run_agent(agent, environment)
        [(command, env)] = environment.commands("--resume")
        self.assertIn(f"--plugin-dir {series_agent.PLUGIN_DIR} --resume {SESSION} --print", command)
        # The resume runs with the environment Harbor's own `claude` call extended.
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], RUN_ENV["CLAUDE_CONFIG_DIR"])
        # The correction travels in an environment variable, never on the command line.
        correction = env[series_agent.CORRECTION_VARIABLE]
        self.assertTrue(
            correction.startswith("Before this is done, please fix these in your change:")
        )
        self.assertNotIn("Before this is done", command)
        self.assertEqual(len(environment.commands("loom-flush")), 2)
        receipt = self.receipt()
        self.assertIsInstance(receipt["capture_drain_s"], float)
        self.assertTrue(receipt["run_completed"])

    def test_failed_run_names_its_step(self):
        environment = FakeEnvironment([BAD, CLEAN], fail_on="--resume")
        with self.assertRaises(RuntimeError):
            self.run_agent(self.agent(), environment)
        receipt = self.receipt()
        self.assertEqual(receipt["step"], "round-1")
        self.assertNotIn("run_completed", receipt)
        environment = FakeEnvironment([BAD, CLEAN])
        with (
            mock.patch.object(SeriesClaudeCode, "_drain", side_effect=DrainTimeout("pending")),
            self.assertRaises(DrainTimeout),
        ):
            self.run_agent(self.agent(plugin=True), environment)
        self.assertEqual(self.receipt()["step"], "drain")
        self.assertNotIn("run_completed", self.receipt())

    def test_session_id_needs_init_row(self):
        environment = FakeEnvironment([BAD], init_rows={"claude-code.txt": ""})
        with self.assertRaisesRegex(RuntimeError, "claude-code.txt holds no system/init row"):
            self.run_agent(self.agent(), environment)
        self.assertEqual(self.receipt()["step"], "task")

    def test_failed_resume_stops_at_its_round(self):
        # The resumed process wrote its init row, then its request failed: the
        # correction never reached the model, so no round 2 and no final.
        environment = FakeEnvironment([BAD, BAD], results={"claude-code-r1.txt": OVERLOADED})
        with self.assertRaisesRegex(
            RuntimeError, "claude-code-r1.txt ended in an error: success, status 529"
        ):
            self.run_agent(self.agent(), environment)
        receipt = self.receipt()
        self.assertEqual(receipt["step"], "round-1")
        self.assertNotIn("run_completed", receipt)
        self.assertIsNone(receipt["final"])
        self.assertEqual(len(environment.commands("--resume")), 1)
        # A stream that stops before its result row fails the same way.
        environment = FakeEnvironment([BAD, BAD], results={"claude-code-r1.txt": ""})
        with self.assertRaisesRegex(RuntimeError, "claude-code-r1.txt holds no result row"):
            self.run_agent(self.agent(), environment)
        self.assertEqual(self.receipt()["step"], "round-1")
        # Process 1's failure stops the run at its task step.
        environment = FakeEnvironment([BAD], results={"claude-code.txt": OVERLOADED})
        with self.assertRaisesRegex(RuntimeError, "claude-code.txt ended in an error"):
            self.run_agent(self.agent(), environment)
        self.assertEqual(self.receipt()["step"], "task")
        self.assertEqual(environment.commands("--no-ext-diff"), [])

    def test_turn_limit_is_the_agents_outcome(self):
        max_turns = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})
        environment = FakeEnvironment([BAD, CLEAN], results={"claude-code-r1.txt": max_turns})
        self.run_agent(self.agent(), environment)
        self.assertTrue(self.receipt()["run_completed"])

    def test_recorded_result_rows_pass_the_check(self):
        agent = self.agent()
        for name in ("claude-code.txt", "claude-code-r1.txt"):
            lines = (FIXTURE / name).read_text().splitlines(keepends=True)
            grep = "".join(line for line in lines if '"type":"result"' in line)
            asyncio.run(agent._check_result(FakeEnvironment([], results={name: grep}), name))

    def test_resume_must_continue_the_session(self):
        forked = json.dumps({"type": "system", "subtype": "init", "session_id": "other"})
        environment = FakeEnvironment([BAD, BAD], init_rows={"claude-code-r1.txt": forked})
        with self.assertRaisesRegex(
            RuntimeError, f"claude-code-r1.txt continued session other, not {SESSION}"
        ):
            self.run_agent(self.agent(), environment)
        receipt = self.receipt()
        self.assertEqual(receipt["step"], "round-1")
        self.assertNotIn("run_completed", receipt)

    def test_drain_waits_for_job_files_and_times_out(self):
        agent = self.agent(plugin=True)
        agent._run_env = dict(RUN_ENV)
        waited = asyncio.run(agent._drain(FakeEnvironment([], job_files=(1, 1, 0)), poll_s=0))
        self.assertGreaterEqual(waited, 0)
        with self.assertRaisesRegex(DrainTimeout, "still pending"):
            asyncio.run(
                agent._drain(FakeEnvironment([], job_files=(1,)), timeout_s=0.02, poll_s=0.005)
            )


class ResumedStreams(TestCase):
    """What a resumed process's `result` row reports (Claude Code 2.1.326)."""

    def results(self):
        rows = []
        for name in ("claude-code.txt", "claude-code-r1.txt"):
            lines = (FIXTURE / name).read_text().splitlines()
            rows.append([json.loads(line) for line in lines if line.startswith("{")])
        return rows

    def test_resume_continues_the_session(self):
        first, resumed = self.results()
        inits = [rows[0] for rows in (first, resumed)]
        self.assertEqual([r["subtype"] for r in inits], ["init", "init"])
        self.assertEqual({r["session_id"] for r in inits}, {SESSION})
        self.assertEqual({r["claude_code_version"] for r in inits}, {"2.1.326"})
        # The session file is named after the session, under the cwd's project folder.
        self.assertEqual(inits[0]["cwd"], "/workspace")
        self.assertEqual(
            inits[0]["memory_paths"]["auto"], "/logs/agent/sessions/projects/-workspace/memory/"
        )

    def test_resumed_process_reports_session_cost_and_own_usage(self):
        first, resumed = (rows[-1] for rows in self.results())
        self.assertEqual((first["type"], resumed["type"]), ("result", "result"))
        # `usage` is the process's own: the resumed request's input is not added to it.
        own = resumed["usage"]
        session = resumed["modelUsage"]["claude-sonnet-4-5"]
        self.assertEqual(
            session["inputTokens"], first["usage"]["input_tokens"] + own["input_tokens"]
        )
        self.assertEqual(
            session["outputTokens"], first["usage"]["output_tokens"] + own["output_tokens"]
        )
        # `total_cost_usd` is the session's running total: the first process's cost
        # plus the resumed process's own usage at list prices.
        own_cost = (
            own["input_tokens"] * 3
            + own["cache_creation_input_tokens"] * 3.75
            + own["cache_read_input_tokens"] * 0.30
            + own["output_tokens"] * 15
        ) / 1e6
        self.assertAlmostEqual(
            resumed["total_cost_usd"], first["total_cost_usd"] + own_cost, places=9
        )
        self.assertEqual(session["costUSD"], resumed["total_cost_usd"])
