"""Claude Code with in-session correction turns, for the corrections study.

Harbor's pinned Claude Code solver runs the task as usual. Then the controller reads
the agent's diff, checks it against the conventions active on the task, and for each
round that finds a violation resumes the same Claude Code session with one correction
turn, at most twice. The conventions stay on the host; the container only sees the
text of a correction it is sent.

A Harbor job names this agent by import path and leaves `name` unset (Harbor resolves a
known `name` such as `claude-code` before it reads `import_path`):

    {"import_path": "examples.software_factory.harbor.series_agent:SeriesClaudeCode",
     "kwargs": {"version": "2.1.326", "conventions_path": "<host path>",
                "task_index": 3, "plugin": true}}

Each step rewrites `series-agent.json` in the trial's `agent/` folder, so a run that
raised names the step it died in, and only a run that returned has `run_completed`.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import time
from pathlib import Path
from typing import Any

from harbor.agents.installed.claude_code import ClaudeCode, ClaudeCodeOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from pydantic import Field

from .conventions import Convention, active, added_lines, correction_message, load, violated

# The plugin checkout copied into the image. Harbor points CLAUDE_CONFIG_DIR at a
# fresh folder per run, so a plugin installed into a home directory is never loaded.
PLUGIN_DIR = "/opt/loom-src/integrations/claude-code-plugin"
CORRECTION_ROUNDS = 2
DRAIN_TIMEOUT_S = 120
RECEIPT = "series-agent.json"
# Process 1 keeps Harbor's stream file; correction round k tees to its own, because
# Harbor's `tee` truncates and its trajectory reads process 1's file.
FIRST_STREAM = "claude-code.txt"
# Carries a correction's text into the container, as Harbor passes the task
# instruction: in the environment, never on the command line.
CORRECTION_VARIABLE = "LOOM_SERIES_CORRECTION"
# A CLAUDE.md the harness writes into the workspace (no study image carries one now)
# is not the agent's change, so the diff the conventions read leaves it out.
DIFF_PATHSPEC = "-- . ':(exclude)CLAUDE.md'"
# The plugin's detached senders hold one of these job files until their last send.
DRAIN_COMMAND = (
    'find "${TMPDIR:-/tmp}" -maxdepth 1 '
    "\\( -name 'loom-flush-*.json' -o -name 'loom-record-*.json' \\) | wc -l"
)


class SeriesOptions(ClaudeCodeOptions):
    conventions_path: str = Field(
        description="Host path of the conventions file; the container never sees it."
    )
    task_index: int = Field(ge=1, description="The task's position in the series, from 1.")
    plugin: bool = Field(
        default=False, description="Load the Loom plugin into every process (the Loom arms)."
    )
    correction_rounds: int = Field(
        default=CORRECTION_ROUNDS,
        ge=0,
        le=CORRECTION_ROUNDS,
        description="Correction turns at most; qualification sends none.",
    )


class DrainTimeout(RuntimeError):
    """The plugin's detached SessionEnd senders still held job files at the timeout."""


class SeriesClaudeCode(ClaudeCode):
    """The pinned Claude Code solver plus at most two scripted correction turns in the
    same session."""

    options_model = SeriesOptions
    options: SeriesOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.conventions = load(Path(self.options.conventions_path))
        # The environment of Harbor's own `claude` call, captured from its setup call:
        # the resume needs the same CLAUDE_CONFIG_DIR to find the session.
        self._run_env: dict[str, str] | None = None
        self.process_started: list[float] = []
        self.receipt: dict[str, Any] = {}

    def build_cli_flags(self) -> str:
        flags = super().build_cli_flags()
        return f"{flags} --plugin-dir {PLUGIN_DIR}".strip() if self.options.plugin else flags

    async def exec_as_agent(
        self,
        environment: BaseEnvironment,
        command: str,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout_sec: int | None = None,
    ) -> Any:
        if self._run_env is None and env and "CLAUDE_CONFIG_DIR" in env:
            self._run_env = dict(env)
        return await super().exec_as_agent(
            environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec
        )

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        self._run_env = None
        self.process_started = [time.time()]
        self.receipt = {
            "task_index": self.options.task_index,
            "plugin": self.options.plugin,
            "streams": [FIRST_STREAM],
            "session_ids": [],
            "rounds": [],
            "corrections": [],
            "final": None,
            "capture_drain_s": None,
        }
        self.record_step("task")
        base_commit = await self._head(environment)
        await super().run(instruction, environment, context)
        session_id = await self._session_id(environment, FIRST_STREAM)
        self.receipt["session_ids"].append(session_id)
        await self._check_result(environment, FIRST_STREAM)
        diff = await self._diff(environment, base_commit)
        for round_ in range(1, self.options.correction_rounds + 1):
            violations = self._violations(diff)
            self.record_round(round_, violations, diff)
            if not violations:
                break
            stream = f"claude-code-r{round_}.txt"
            self.process_started.append(time.time())
            self.receipt["streams"].append(stream)
            self.record_step(f"round-{round_}")
            await self._resume(environment, session_id, correction_message(violations), stream)
            resumed = await self._session_id(environment, stream)
            self.receipt["session_ids"].append(resumed)
            if resumed != session_id:
                raise RuntimeError(f"{stream} continued session {resumed}, not {session_id}")
            await self._check_result(environment, stream)
            diff = await self._diff(environment, base_commit)
        self.record_final(self._violations(diff), diff)
        if self.options.plugin:
            self.record_step("drain")
            self.receipt["capture_drain_s"] = await self._drain(environment)
        self.record_step("done", run_completed=True)  # the last write: run returned

    def _violations(self, diff: str) -> list[Convention]:
        added = added_lines(diff)
        return [c for c in active(self.conventions, self.options.task_index) if violated(c, added)]

    async def _head(self, environment: BaseEnvironment) -> str:
        """The task's base commit: HEAD before the agent's first turn."""
        result = await self.exec_as_agent(environment, "git rev-parse HEAD")
        return result.stdout.strip()

    async def _diff(self, environment: BaseEnvironment, base_commit: str) -> str:
        """Every change since the base commit; intent-to-add puts new files in it."""
        result = await self.exec_as_agent(
            environment,
            f"git add -A -N {DIFF_PATHSPEC} && "
            "git -c core.quotePath=false diff --no-color --no-ext-diff "
            f"{shlex.quote(base_commit)} {DIFF_PATHSPEC}",
        )
        return result.stdout

    async def _session_id(self, environment: BaseEnvironment, stream: str) -> str:
        """The session id of a process's `system/init` row. Its session file is
        `projects/<cwd slug>/<session id>.jsonl` under CLAUDE_CONFIG_DIR."""
        path = shlex.quote((self.environment_logs_dir / stream).as_posix())
        result = await self.exec_as_agent(
            environment, f'grep -m 1 -F \'"subtype":"init"\' {path} || true'
        )
        line = result.stdout.strip()
        row = json.loads(line) if line.startswith("{") else {}
        if row.get("type") != "system" or not row.get("session_id"):
            raise RuntimeError(f"{stream} holds no system/init row: the process started no session")
        return str(row["session_id"])

    async def _check_result(self, environment: BaseEnvironment, stream: str) -> None:
        """Raise unless the process's last `result` row shows its turn ran. The command's
        exit status is `tee`'s, and Claude Code writes `system/init` before its first
        request, so an upstream failure shows only here. A turn limit
        (`error_max_turns`) is the agent's own outcome and passes."""
        path = shlex.quote((self.environment_logs_dir / stream).as_posix())
        result = await self.exec_as_agent(
            environment, f'grep -F \'"type":"result"\' {path} || true'
        )
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        results = [row for row in rows if row.get("type") == "result"]
        if not results:
            raise RuntimeError(f"{stream} holds no result row: the process ended mid-turn")
        row = results[-1]
        status = row.get("api_error_status")
        if (row.get("is_error") and status is not None) or (
            row.get("subtype") == "error_during_execution"
        ):
            raise RuntimeError(f"{stream} ended in an error: {row.get('subtype')}, status {status}")

    async def _resume(
        self, environment: BaseEnvironment, session_id: str, text: str, stream: str
    ) -> None:
        """One correction turn: Harbor's `claude` command line with `--resume`."""
        if self._run_env is None:
            raise RuntimeError("Harbor's setup call carried no CLAUDE_CONFIG_DIR to resume with")
        log = shlex.quote((self.environment_logs_dir / stream).as_posix())
        command = (
            'export PATH="$HOME/.local/bin:$PATH"; '
            f'correction="${CORRECTION_VARIABLE}"; unset {CORRECTION_VARIABLE}; '
            'printf "%s" "$correction" | '
            f"claude --verbose --output-format=stream-json {self.build_cli_flags()} "
            f"--resume {shlex.quote(session_id)} --print 2>&1 | tee {log}"
        )
        await self.exec_as_agent(
            environment, command, env={**self._run_env, CORRECTION_VARIABLE: text}
        )

    async def _drain(
        self,
        environment: BaseEnvironment,
        timeout_s: float = DRAIN_TIMEOUT_S,
        poll_s: float = 1.0,
    ) -> float:
        """Wait until the plugin's detached senders finish; the seconds waited. Each
        process's SessionEnd hook hands its sends to a detached copy that outlives
        `claude`, so the run waits here, before the verifier and the container go."""
        started = time.monotonic()
        while True:
            result = await self.exec_as_agent(environment, DRAIN_COMMAND, env=self._run_env)
            waited = time.monotonic() - started
            if int(result.stdout.strip() or 0) == 0:
                return round(waited, 3)
            if waited >= timeout_s:
                raise DrainTimeout(f"Loom job files were still pending after {timeout_s:g} s")
            await asyncio.sleep(poll_s)

    def record_step(self, step: str, *, run_completed: bool = False) -> None:
        self.receipt["step"] = step
        if run_completed:
            self.receipt["run_completed"] = True
        self._write_receipt()

    def record_round(self, round_: int, violations: list[Convention], diff: str) -> None:
        ids = sorted(c.id for c in violations)
        self.receipt["rounds"].append({"round": round_, "violations": ids, "diff": diff})
        self.receipt["corrections"] = sorted(set(self.receipt["corrections"]) | set(ids))
        self._write_receipt()

    def record_final(self, violations: list[Convention], diff: str) -> None:
        self.receipt["final"] = {"violations": sorted(c.id for c in violations), "diff": diff}
        self._write_receipt()

    def _write_receipt(self) -> None:
        """Rewrite the receipt whole, through a rename, so a reader never sees half."""
        self.receipt["process_started"] = self.process_started
        self.receipt["processes"] = len(self.process_started)
        path = Path(self.logs_dir) / RECEIPT
        partial = path.with_name(RECEIPT + ".partial")
        partial.write_text(json.dumps(self.receipt, indent=2))
        partial.replace(path)
