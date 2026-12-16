"""The corrections study runner: plan, bindings, the series loop, spend, stops and reports.

The series tests run `corrections.run` with a scripted Loom (`FakeLoom`) and scripted
trials that write what Harbor and `SeriesClaudeCode` leave in a trial folder, reusing
the recorded two-process stream files; no Docker, no provider and no Harbor job.
"""

import asyncio
import hashlib
import io
import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from examples.software_factory.factory.model import digest
from examples.software_factory.harbor import corrections, launch
from examples.software_factory.harbor import corrections_report as report
from examples.software_factory.harbor.arms import STUDY_ARMS, validate_series_schedule
from examples.software_factory.harbor.billing import ledger_params
from examples.software_factory.harbor.native_environment import mcp_settings, plugin_env
from examples.software_factory.harbor.scopes import binding_for, series_subject
from examples.software_factory.tests.harbor.test_harbor_conventions import (
    ERR_1,
    ERR_2,
    LOG_1,
    new_file_diff,
)

ROOT = Path(__file__).resolve().parents[4]
STREAMS = Path(__file__).parent / "fixtures" / "claude-code-two-process"
FIXTURES = Path(__file__).parent / "fixtures" / "corrections"
SESSION = "e76c3d55-edd1-4dbf-aece-9dda90c53089"
FIRST_LINE = "Blueprint names may not contain dots."
TASKS = [f"pallets__flask-{n}" for n in range(4001, 4009)]
PLUGIN_DIR = "/opt/loom-src/integrations/claude-code-plugin"
OWNER = "a" * 32
# A ledger read before the extraction queue's rows arrive.
NO_ROWS = {"events": [], "memory_rows_written": 0}
# A convention the model follows unprompted: qualification drops it.
DBG_1 = {
    "id": "DBG-1",
    "text": "Never leave a breakpoint() call in library code.",
    "check": {"kind": "forbid", "paths": ["src/flask/**/*.py"], "pattern": r"breakpoint\("},
    "marker": "breakpoint",
    "from_task": 1,
    "replaced_by": None,
}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def freeze_qualify(launch_output: Path):
    """What one_shot's `qualify` phase leaves: its receipt and its phase journal row."""
    qualified = launch_output / "corrections" / corrections.QUALIFIED
    receipt = launch_output / "phases" / "qualify.json"
    receipt.parent.mkdir(exist_ok=True)
    receipt.write_text(json.dumps({"path": str(qualified), "sha256": sha(qualified)}))
    row = {
        "owner": OWNER,
        "event": "completed",
        "phase": "qualify",
        "receipt": str(receipt),
        "sha256": sha(receipt),
    }
    with (launch_output / "one-shot.jsonl").open("a") as stream:
        stream.write(json.dumps(row) + "\n")


def command_options(command):
    """The corrections values a printed launch command names, as `launch.main` reads them."""
    words = shlex.split(command)

    def value(flag):
        return words[words.index(flag) + 1] if flag in words else None

    return {
        "max_spend_usd": value("--max-spend-usd"),
        "repeats": int(value("--repeats")),
        "repeats_from": int(value("--repeats-from") or 0),
        "qualified_from": value("--qualified-from"),
    }


def write_profile(root: Path, evaluation="demo", tasks=TASKS, conventions=True):
    """A profile with a suite lock and, unless told otherwise, a conventions file."""
    folder = root / "examples/software_factory/evals" / evaluation
    folder.mkdir(parents=True)
    lock = {"tasks": [{"task_id": t, "base_commit": f"{i:040x}"} for i, t in enumerate(tasks)]}
    (folder / "suite.lock.json").write_text(json.dumps(lock))
    if conventions:
        (folder / "conventions.json").write_text(
            json.dumps({"schema": 1, "repository": evaluation, "conventions": [LOG_1]})
        )
    return folder


def plan_args(evaluation, *, repeats=1, max_spend_usd="600", dataset=None):
    """The values `corrections plan` reads from its command line."""
    return SimpleNamespace(
        eval=evaluation,
        repeats=repeats,
        repeats_from=0,
        qualified_from=None,
        max_spend_usd=max_spend_usd,
        dataset=dataset,
    )


def write_dataset_profile(root: Path, *, raise_on):
    """A profile with the ERR-1→ERR-2 pair (switch at task 5), a dataset file its lock
    pins, and the records whose reference patches add a `raise` line on `raise_on`."""
    folder = write_profile(root, conventions=False)
    (folder / "conventions.json").write_text(
        json.dumps({"schema": 1, "repository": "demo", "conventions": [ERR_1, ERR_2]})
    )
    rows = [
        {
            "instance_id": task_id,
            "patch": new_file_diff(
                "src/flask/x.py", ['raise ValueError("bad name")' if i in raise_on else "pass"]
            ),
        }
        for i, task_id in enumerate(TASKS, start=1)
    ]
    dataset = root / "tasks.parquet"
    dataset.write_bytes(b"pinned dataset")
    lock = json.loads((folder / "suite.lock.json").read_text())
    lock["dataset"] = {
        "repository": "org/set",
        "revision": "rev",
        "file": "data.parquet",
        "sha256": sha(dataset),
    }
    for pin, row in zip(lock["tasks"], rows, strict=True):
        pin["record_sha256"] = digest(row)
    (folder / "suite.lock.json").write_text(json.dumps(lock))
    return dataset, rows


def write_launch(folder: Path, repository: str, by_arm: dict) -> Path:
    """A launch output whose ledger holds one series per (arm, repeat): its corrections
    (and repeat corrections) on task 2, none on the other tasks."""
    folder.mkdir(parents=True)
    rows = []
    repeats = max(len(values) for values in by_arm.values())
    for arm, values in by_arm.items():
        for repeat, value in enumerate(values):
            for index in range(1, 9):
                count = value if index == 2 else 0
                loom = arm != "no-loom"
                rows.append(
                    {
                        "repository": repository,
                        "repeat": repeat,
                        "arm": arm,
                        "session_index": index,
                        "series_id": f"{repository}:{arm}:r{repeat}",
                        "corrections": count,
                        "repeat_corrections": count,
                        "resolved": True,
                        "replacement_states": None,
                        "stale_rule_corrections": None,
                        "old_rule_carried": None,
                        "injected_tokens": 100 if loom else None,
                        "loom_hook_turns": 0 if loom else None,
                        "attention_items": [],
                        "loom_relayed_questions": 0 if loom else None,
                        "loom_initiated_turns": 0 if loom else None,
                    }
                )
    (folder / corrections.LEDGER).write_text("".join(json.dumps(r) + "\n" for r in rows))
    summary = {
        "run_id": hashlib.sha256(repository.encode()).hexdigest(),
        "repository": repository,
        "solver_model": corrections.SOLVER_MODEL,
        "claude_code_version": "2.1.326",
        "corrections_min_effect": corrections.CORRECTIONS_MIN_EFFECT,
        "kept_repeats": list(range(repeats)),
        "replacement_pairs_qualified": [],
        "withheld": [],
        "failures": report.failure_counts([]),
    }
    (folder / corrections.SUMMARY).write_text(json.dumps(summary))
    return folder


class FakeMeter:
    def __init__(self, spent=0.0):
        self.spent, self.blocked = spent, False

    def summary(self):
        return {"spent_usd": self.spent, "pending_reserved_usd": 0.0, "complete": True}

    def set_phase(self, phase):
        self.phase = phase

    def close(self):
        pass


class FakeLoom:
    """The Loom calls the runner makes, against in-memory namespaces."""

    def __init__(self, org="corr-abcdef01"):
        self.org = org
        self.namespaces = {}
        self.minted = []
        self.searches = []
        self.unreachable = set()
        self.calls = []  # (operation, namespace, the controller's clock)
        self.on_call = None

    def register(self, namespace, *, recording):
        self.namespaces[namespace] = {
            "batches": [],
            "version": "",
            "turns": {},
            "recording": recording,
        }

    def mint(self, name, roles, subject=None):
        self.minted.append((name, roles, subject))
        return "token-" + name

    def call(self, operation, body, token):
        self.calls.append((operation, body["namespace"], corrections.time.time()))
        if self.on_call:
            self.on_call(operation, body)
        space = self.namespaces[body["namespace"]]
        if operation == "memory.extraction_status":
            pending = sum(b["status"] != "done" for b in space["batches"])
            for batch in space["batches"]:
                batch["status"] = "done"  # the next poll sees the queue drained
            return {"batches": [dict(b) for b in space["batches"]], "pending": pending, "failed": 0}
        if operation == "memory.list":
            return {"total": len(space["batches"]), "namespace_version": space["version"]}
        if operation == "conversation.list":
            rows = space["turns"].get(body["thread_id"], [])
            return {"rows": rows[: body["limit"]], "next_cursor": None}
        if operation == "conversation.search":
            self.searches.append(body)
            thread = body["thread_id"]
            readable = thread not in self.unreachable
            return {
                "hits": [{"thread_id": thread, "ref": f"session:{thread}#1"}] if readable else []
            }
        raise AssertionError(operation)

    def capture(
        self, namespace, session, started, *, batches=1, turns=None, version="v1", written=2
    ):
        space = self.namespaces[namespace]
        for n in range(batches):
            space["batches"].append(
                {
                    "queue_id": f"q-{session}-{n}-{len(space['batches'])}",
                    "session_id": session,
                    "status": "pending",
                    "written": written,
                    "enqueued_at": epoch_iso(started + 5 + n),
                }
            )
        if turns:
            space["turns"][session] = turns
        space["version"] = version


def epoch_iso(seconds):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(seconds, UTC).isoformat()


class Study:
    """A frozen corrections protocol over `tasks` × `arms` in a temporary output."""

    def __init__(
        self,
        root: Path,
        *,
        tasks=TASKS[:2],
        arms=("no-loom", "session-memory"),
        repeats=1,
        repeats_from=0,
        cap="1000",
        conventions=(LOG_1,),
        kept=("LOG-1",),
        qualified_from=None,
    ):
        self.root = root
        self.output = root / "corrections"
        self.output.mkdir(parents=True)
        self.conventions = root / "conventions.json"
        self.conventions.write_text(
            json.dumps({"schema": 1, "repository": "flask", "conventions": list(conventions)})
        )
        schedule = []
        for repeat in range(repeats_from, repeats):
            for index, task in enumerate(tasks, start=1):
                for arm in arms:
                    schedule.append(
                        {
                            "order": len(schedule),
                            "repository": "flask",
                            "repeat": repeat,
                            "task_id": task,
                            "session_index": index,
                            "arm": arm,
                            "series_id": f"flask:{arm}:r{repeat}",
                            **STUDY_ARMS[arm].identity(),
                        }
                    )
        self.protocol = {
            "study": "corrections",
            "run_id": "abcdef0123456789",
            "org": "corr-abcdef01",
            "repository": "flask",
            "launch_output": str(root),
            "output_root": str(self.output),
            "loom_url": "http://loom:7777",
            "server_container": "server",
            "sandbox_policy": str(root / "sandbox.yaml"),
            "solver": {"name": "claude-code", "version": "2.1.326"},
            "solver_model": corrections.SOLVER_MODEL,
            "conventions": {"path": str(self.conventions), "sha256": "0" * 64},
            "tasks": {
                t: {"base_commit": "a" * 40, "instruction_first_line": FIRST_LINE} for t in tasks
            },
            "schedule": schedule,
            "repeats": repeats,
            "repeats_from": repeats_from,
            "max_spend_usd": cap,
            "per_attempt_high_usd": corrections.PER_ATTEMPT_HIGH_USD,
            "corrections_min_effect": corrections.CORRECTIONS_MIN_EFFECT,
            "relaunch_of": None,
            "qualified_from": qualified_from and str(qualified_from),
            "gold_added": {t: {"src/flask/app.py": ['    print("x")']} for t in tasks},
            "task_dirs": {t: {arm: str(root / "tasks" / t / arm) for arm in arms} for t in tasks},
        }
        if qualified_from is None:
            (self.output / corrections.QUALIFIED).write_text(
                json.dumps({"kept": list(kept), "replacement_pairs_qualified": []})
            )
            freeze_qualify(root)
        launch_record = {"repeats": repeats, "evaluation": "flask", "source_sha256": "s" * 64}
        (root / "launch.json").write_text(json.dumps(launch_record))
        self.path = self.output / "protocol.json"
        self.path.write_text(json.dumps(self.protocol))
        self.loom = FakeLoom()
        self.meter = FakeMeter()
        self.script = {}  # (order, attempt) -> a trial outcome name
        self.trials = []
        self.ledger_reads = []
        self.written = 2  # memories each captured batch wrote

    # A scripted trial: what Harbor and the series agent leave in the trial folder.

    async def run_trial(self, protocol, slot, attempt, **_):
        outcome = self.script.get((slot["order"], attempt), "ok")
        folder = self.output / "jobs" / f"{slot['order']:03d}-a{attempt}" / "trial"
        agent = folder / "agent"
        agent.mkdir(parents=True)
        session = f"{SESSION[:-4]}{slot['order']:02d}{attempt:02d}"
        started = 1_000_000.0 + slot["order"] * 1000
        receipt = {
            "task_index": slot["session_index"],
            "plugin": slot["plugin"],
            "streams": ["claude-code.txt"],
            "session_ids": [session],
            "rounds": [{"round": 1, "violations": ["LOG-1"], "diff": "+print(1)\n"}],
            "corrections": ["LOG-1"],
            "final": {"violations": [], "diff": ""},
            "process_started": [started],
            "processes": 1,
            "capture_drain_s": 4.0 if slot["plugin"] else None,
            "step": "done",
            "run_completed": True,
        }
        if outcome == "before_init":
            receipt.update(step="task", run_completed=False, session_ids=[], streams=[])
        elif outcome == "drain_timeout":
            receipt.update(step="drain")
            del receipt["run_completed"]
        if outcome != "before_init":
            stream = (STREAMS / "claude-code.txt").read_text().replace(SESSION, session)
            if slot["plugin"]:
                # The plugin's entry in process 1's system/init row, or none when it did not load.
                init, rest = stream.split("\n", 1)
                row = json.loads(init)
                loaded = outcome != "unloaded"
                row["plugins"] = [{"name": "clickhouse-loom", "path": PLUGIN_DIR}] if loaded else []
                stream = json.dumps(row) + "\n" + rest
            (agent / "claude-code.txt").write_text(stream)
        (agent / corrections.RECEIPT).write_text(json.dumps(receipt))
        raw = {
            "agent_execution": {
                "started_at": epoch_iso(started),
                "finished_at": epoch_iso(started + 300),
            },
            "reward_valid": outcome != "verifier_failed",
            "verifier_result": {"rewards": {"reward": 1}},
        }
        record = corrections.series_fields(slot, raw, folder)
        record["resolved"] = None if record["verifier_failed"] else True
        record["loom_tool_calls"] = 0
        namespace = binding_for(protocol, slot)["memory_namespace"]
        if slot["plugin"] and outcome in ("ok", "verifier_failed", "drain_timeout"):
            self.loom.capture(
                namespace, session, started, batches=receipt["processes"], written=self.written
            )
        if slot["plugin"] and outcome == "observation_only":
            self.loom.namespaces[namespace]["version"] = f"v-{slot['order']}"
            record["failure_kind"] = "drain_timeout"
        self.trials.append((slot["order"], attempt, outcome))
        return record

    def loader(self, protocol, binding):
        self.ledger_reads.append(binding)
        events = []
        for session in binding.get("session_ids", []):
            events.append(
                {
                    "org": binding["org"],
                    "namespace": binding["memory_namespace"],
                    "subject": "",
                    "request_id": "",
                    "operation": "worker.extraction_queue",
                    "kind": "worker",
                    "session_id": session,
                    "success": True,
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "embedding_tokens": 0,
                    "response_tokens": 0,
                    "upstream_cost_usd": 0.02,
                }
            )
        return {"events": events, "memory_rows_written": len(events)}

    def go(self, *, expect_stop=None):
        async def no_sleep(_seconds):
            return None

        coroutine = corrections.run(
            self.path,
            meter=self.meter,
            controller=self.loom,
            run_trial=self.run_trial,
            count_tokens=len,
            loader=self.loader,
            sleep=no_sleep,
            isolate_cache=False,
        )
        if expect_stop:
            with redirect_stdout(io.StringIO()):
                try:
                    asyncio.run(coroutine)
                except corrections.CorrectionsStopped as stopped:
                    return stopped.reason
            raise AssertionError("the run did not stop")
        return asyncio.run(coroutine)

    def journal(self):
        return corrections.Journal(self.output / corrections.JOURNAL).rows()

    def states(self, order):
        return [(r["state"], r["attempt"]) for r in self.journal() if r["order"] == order]

    def ledger(self):
        path = self.root / corrections.LEDGER
        return [json.loads(line) for line in path.read_text().splitlines()]


class Plan(TestCase):
    def test_plan_series_runs_repeat_then_task_then_arm(self):
        rows = corrections.plan_series(TASKS, "flask", 5)
        self.assertEqual(len(rows), 160)
        self.assertEqual(
            [(r["repeat"], r["session_index"], r["arm"]) for r in rows[:5]],
            [
                (0, 1, "no-loom"),
                (0, 1, "session-memory"),
                (0, 1, "recording-only"),
                (0, 1, "both"),
                (0, 2, "no-loom"),
            ],
        )
        self.assertEqual(validate_series_schedule(rows, base_order=TASKS), TASKS)
        swapped = [dict(r) for r in rows]
        swapped[0]["arm"], swapped[1]["arm"] = swapped[1]["arm"], swapped[0]["arm"]
        with self.assertRaises(ValueError):
            validate_series_schedule(swapped, base_order=TASKS)

    def test_relaunch_may_raise_repeats(self):
        rows = corrections.plan_series(TASKS, "flask", 7, repeats_from=1)
        self.assertEqual(sorted({r["repeat"] for r in rows}), [1, 2, 3, 4, 5, 6])
        self.assertEqual(rows[0]["order"], 0)

    def test_corrections_plan_prints_160_attempts_for_five_repeats(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_profile(root)
            args = plan_args("demo", repeats=5, max_spend_usd="600")
            lines = corrections.plan_lines(root, args)
            self.assertIn("160 series attempts", lines[0])
            self.assertEqual(lines[1], "replacement pairs: 0")
            self.assertIn("series $576.00, qualification $28.80", lines[3])
            self.assertTrue(lines[-1].startswith("planning figures"))
            args.max_spend_usd = "100"
            lines = corrections.plan_lines(root, args)
        self.assertIn("the launch would stop before its first series attempt", lines[-1])

    def test_corrections_plan_reads_first_applicable_tasks_from_the_dataset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset, rows = write_dataset_profile(root, raise_on=(1, 5, 7))
            args = plan_args("demo", dataset=str(dataset))
            with mock.patch.object(corrections, "dataset_rows", return_value=rows):
                lines = corrections.plan_lines(root, args)
        self.assertEqual(
            lines[1:5],
            [
                "replacement pairs: 1 (ERR-1→ERR-2)",
                "  ERR-1 (tasks 1–4): applicable on 1; first applicable task 1",
                "  ERR-2 (tasks 5–8, replaces ERR-1): applicable on 5, 7; first applicable task 5",
                "qualification: 16 single-process attempts (No Loom × 5 and the oracle × 3 "
                "on tasks 1, 5)",
            ],
        )

    def test_corrections_plan_names_a_one_task_range_as_one_task(self):
        early = [dict(ERR_1, replaced_by={"task": 2, "id": "ERR-2"}), dict(ERR_2, from_task=2)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conventions.json"
            path.write_text(json.dumps({"schema": 1, "repository": "demo", "conventions": early}))
            loaded = corrections.load_conventions(path)
        raised = {"src/flask/x.py": ['raise ValueError("bad name")']}
        gold = {task: raised if task in (1, 2, 3) else {} for task in range(1, 9)}
        self.assertEqual(
            corrections.applicability_lines(loaded, gold),
            [
                "  ERR-1 (task 1): applicable on 1; first applicable task 1",
                "  ERR-2 (tasks 2–8, replaces ERR-1): applicable on 2, 3; first applicable task 2",
            ],
        )

    def test_corrections_plan_refuses_a_dataset_it_cannot_trust_or_use(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset, rows = write_dataset_profile(root, raise_on=(1, 5, 7))
            args = plan_args("demo", dataset=str(dataset))
            other = root / "other.parquet"
            other.write_bytes(b"another dataset")
            with self.assertRaises(corrections.Refused) as caught:
                corrections.plan_lines(root, plan_args("demo", dataset=str(other)))
            self.assertEqual(
                str(caught.exception),
                f"corrections plan: {other} is not the dataset evals/demo pins "
                "(https://huggingface.co/datasets/org/set/resolve/rev/data.parquet)",
            )
            changed = [dict(rows[0], patch=""), *rows[1:]]
            with mock.patch.object(corrections, "dataset_rows", return_value=changed):
                with self.assertRaises(corrections.Refused) as caught:
                    corrections.plan_lines(root, args)
            self.assertEqual(
                str(caught.exception),
                f"corrections plan: the record of {TASKS[0]} differs from the suite lock",
            )
            dataset, rows = write_dataset_profile(root / "untestable", raise_on=(1, 5))
            with mock.patch.object(corrections, "dataset_rows", return_value=rows):
                with self.assertRaises(ValueError) as caught:
                    corrections.plan_lines(root / "untestable", plan_args("demo", dataset=dataset))
        self.assertEqual(
            str(caught.exception),
            "pair ERR-1→ERR-2: 1 applicable task(s) at or after the switch, 2 needed",
        )

    def test_prepare_refuses_eval_without_conventions(self):
        line = (
            "evals/{0}/conventions.json not found; the corrections study needs a profile with "
            "conventions (flask has one)"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_profile(root, "bare", conventions=False)
            args = SimpleNamespace(
                eval="bare", repeats=1, repeats_from=0, qualified_from=None, max_spend_usd="300"
            )
            with self.assertRaises(corrections.Refused) as caught:
                corrections.plan_lines(root, args)
            self.assertEqual(str(caught.exception), "corrections plan: " + line.format("bare"))
            with self.assertRaises(corrections.Refused) as caught:
                corrections.prepare(
                    root / "missing.json",
                    root / "out",
                    launch={"evaluation": "bare"},
                    source_root=root,
                    controller_for=None,
                    build_owned_image=None,
                )
            self.assertEqual(str(caught.exception), "prepare: " + line.format("bare"))
            self.assertFalse((root / "out").exists())

            class NoDocker:
                key = "sk-test"

                def run(self, *args, **kwargs):
                    raise AssertionError("Docker ran")

            with self.assertRaises(launch.ConventionsMissing) as caught:
                launch.execute(
                    "run",
                    root / "out-bare",
                    root=root,
                    docker=NoDocker(),
                    evaluation="bare",
                    study="corrections",
                    corrections={"max_spend_usd": "300"},
                )
            self.assertEqual(str(caught.exception), line.format("bare"))
            self.assertFalse((root / "out-bare").exists())
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = launch.main(
                    [
                        "run",
                        "--output",
                        str(root / "out-nosuch"),
                        "--eval",
                        "nosuch",
                        "--study",
                        "corrections",
                        "--max-spend-usd",
                        "300",
                    ]
                )
            self.assertEqual(code, 2)
            self.assertEqual(stderr.getvalue().strip(), "launch: " + line.format("nosuch"))
            self.assertFalse((root / "out-nosuch").exists())

    def test_corrections_cli_imports_without_harbor(self):
        script = (
            "import sys; sys.modules['harbor'] = None\n"
            "from examples.software_factory.harbor import corrections, corrections_report\n"
            "argv = ['plan', '--eval', 'flask', '--repeats', '1', '--max-spend-usd', '300']\n"
            "sys.exit(corrections.main(argv))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, check=False
        )
        # Nothing imported Harbor on the way to the flask plan.
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("replacement pairs: 2 (ERR-1→ERR-2, VER-1→VER-2)", result.stdout)


class Bindings(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.study = Study(Path(self.directory.name), arms=tuple(STUDY_ARMS))

    def tearDown(self):
        self.directory.cleanup()

    def slot(self, task_index, arm):
        return next(
            s
            for s in self.study.protocol["schedule"]
            if s["session_index"] == task_index and s["arm"] == arm
        )

    def test_series_binding_same_namespace_across_tasks(self):
        first, second = (binding_for(self.study.protocol, self.slot(i, "both")) for i in (1, 2))
        self.assertEqual(first["memory_namespace"], "corr-flask-both-r0-abcdef01")
        self.assertEqual(first["memory_namespace"], second["memory_namespace"])
        self.assertEqual(first["token_subject"], "sa:series-flask-both-r0")
        self.assertEqual(series_subject(self.slot(2, "both")), first["token_subject"])
        self.assertEqual(
            binding_for(self.study.protocol, self.slot(1, "no-loom"))["memory_namespace"], None
        )
        changed = dict(self.slot(1, "both"), arm="session-memory")
        with self.assertRaises(PermissionError):
            binding_for(self.study.protocol, changed)

    def test_plugin_env_session_memory_off(self):
        env = plugin_env(self.study.protocol, self.slot(1, "recording-only"))
        self.assertEqual(env["LOOM_SESSION_MEMORY"], "off")
        self.assertEqual(env["LOOM_NAMESPACE"], "corr-flask-recording-only-r0-abcdef01")
        self.assertEqual(env["LOOM_API_KEY"], "${LOOM_ATTEMPT_TOKEN_2}")
        for arm in ("session-memory", "both"):
            self.assertNotIn(
                "LOOM_SESSION_MEMORY", plugin_env(self.study.protocol, self.slot(1, arm))
            )
        self.assertEqual(plugin_env(self.study.protocol, self.slot(1, "no-loom")), {})

    def test_plugin_env_leaves_session_end_detached(self):
        for arm in STUDY_ARMS:
            self.assertNotIn(
                "LOOM_SESSION_END_WAIT", plugin_env(self.study.protocol, self.slot(1, arm))
            )

    def test_mcp_settings_empty_for_plugin_arms(self):
        for arm in STUDY_ARMS:
            self.assertEqual(mcp_settings(self.study.protocol, self.slot(1, arm)), "")

    def test_billing_windowed_by_attempt(self):
        binding = binding_for(self.study.protocol, self.slot(1, "both"))
        params = ledger_params({**binding, "attempt_window": [10, 20], "session_ids": ["s1"]})
        self.assertEqual(
            (params["from_s"], params["to_s"], params["session_ids"]), (10, 20, ["s1"])
        )
        self.assertEqual(params["worker"], "worker.extraction_queue")
        self.assertNotIn("session_ids", ledger_params(binding))


class Series(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_two_tasks_two_arms_run_through_barrier_billing_journal_and_ledger(self):
        study = Study(self.root)
        summary = study.go()
        self.assertEqual(summary["kept_repeats"], [0])
        self.assertIsNone(summary["stop_reason"])
        self.assertEqual([s for s, _ in study.states(1)], ["started", "completed"])
        completed = [r for r in study.journal() if r["state"] == "completed"]
        self.assertEqual(len(completed), 4)
        loom_rows = [r for r in study.ledger() if r["arm"] == "session-memory"]
        self.assertEqual([r["captured_batches"] for r in loom_rows], [1, 1])
        self.assertEqual(loom_rows[0]["reach"], True)  # the next task reads the session
        self.assertIsNone(loom_rows[1]["reach"])  # the series' last task
        self.assertAlmostEqual(loom_rows[0]["loom_extraction_cost_usd"], 0.02)
        self.assertEqual(loom_rows[0]["loom_extraction_input_tokens"], 1000)
        self.assertEqual([r["repeat_corrections"] for r in loom_rows], [0, 1])
        self.assertEqual(loom_rows[0]["corrections"], 1)
        # The barrier read the series' namespace with one subject for every attempt.
        subjects = {subject for _, roles, subject in study.loom.minted if "series-" in _}
        self.assertEqual(subjects, {"sa:series-flask-session-memory-r0"})
        costs = json.loads((study.output / "provider-costs.json").read_text())
        self.assertEqual(costs["attempts"]["1"]["proof_status"], "known")
        self.assertTrue((study.output / "provider-ledger.json").is_file())
        no_loom = [r for r in study.ledger() if r["arm"] == "no-loom"]
        self.assertEqual([r["loom_provider_cost_usd"] for r in no_loom], [0.0, 0.0])
        self.assertIsNone(no_loom[0]["captured_batches"])

    def test_billing_waits_for_extraction_rows(self):
        # The worker's rows arrive after the first read: the bill waits until two reads agree.
        study = Study(self.root / "late", tasks=TASKS[:1])
        arrived, reads = study.loader, []

        def late(protocol, binding):
            reads.append(binding)
            return arrived(protocol, binding) if len(reads) > 1 else NO_ROWS

        study.loader = late
        study.go()
        proof = json.loads((study.output / "provider-costs.json").read_text())["attempts"]["1"]
        self.assertEqual((proof["proof_status"], len(reads)), ("known", 3))
        # Rows that never arrive leave that attempt's billing unknown and the run goes
        # on; the next attempt's bill and the final export read it the same way.
        missing = Study(self.root / "missing")
        rows_for, arrived = missing.loader, []

        def never(protocol, binding):
            return rows_for(protocol, binding) if arrived else NO_ROWS

        missing.loader = never
        with mock.patch.object(corrections, "BILL_TIMEOUT_S", 0):
            missing.go()

        def proofs():
            attempts = json.loads((missing.output / "provider-costs.json").read_text())["attempts"]
            return {
                order: (attempts[order]["proof_status"], attempts[order]["reason"])
                for order in ("1", "3")
            }

        unknown = ("unknown", "ExtractionRowsMissing")
        self.assertEqual(proofs(), {"1": unknown, "3": unknown})
        with redirect_stdout(io.StringIO()):
            corrections.preserve(missing.root, missing.meter, loader=never)
        self.assertEqual(proofs(), {"1": unknown, "3": unknown})
        # Rows that arrive later bill the attempt at the next read.
        arrived.append(True)
        with redirect_stdout(io.StringIO()):
            corrections.preserve(missing.root, missing.meter, loader=never)
        self.assertEqual(proofs()["1"][0], "known")

    def test_bill_reads_agree_in_any_row_order(self):
        # The billing statement sets no order: two reads of the same rows in another
        # order agree, so the bill stops after two reads.
        study = Study(self.root, tasks=TASKS[:1])
        original, reads = study.loader, []

        def shuffled(protocol, binding):
            reads.append(binding)
            rows = original(protocol, binding)["events"] * 2
            rows[1] = {**rows[1], "input_tokens": 7}
            events = rows if len(reads) % 2 else rows[::-1]
            return {"events": events, "memory_rows_written": 2}

        study.loader = shuffled
        study.go()
        self.assertEqual(len(reads), 2)
        proof = json.loads((study.output / "provider-costs.json").read_text())["attempts"]["1"]
        self.assertEqual(proof["proof_status"], "known")

    def test_bill_survives_unreadable_ledger(self):
        study = Study(self.root, tasks=TASKS[:1])

        def broken(protocol, binding):
            raise subprocess.CalledProcessError(1, ["docker", "exec"])

        study.loader = broken
        summary = study.go()
        self.assertEqual(summary["kept_repeats"], [0])
        proof = json.loads((study.output / "provider-costs.json").read_text())["attempts"]["1"]
        self.assertEqual(
            (proof["proof_status"], proof["reason"]), ("unknown", "CalledProcessError")
        )

    def test_verifier_failure_keeps_completed_attempt(self):
        study = Study(self.root)
        study.script[(0, 1)] = study.script[(1, 1)] = "verifier_failed"
        study.go()
        for order in (0, 1):
            self.assertEqual([s for s, _ in study.states(order)], ["started", "completed"])
        rows = {r["arm"]: r for r in study.ledger() if r["session_index"] == 1}
        for row in rows.values():
            self.assertIsNone(row["resolved"])
            self.assertTrue(row["verifier_failed"])
        self.assertEqual(len([t for t in study.trials if t[0] in (0, 1)]), 2)

    def test_replay_without_capture_runs_in_place(self):
        study = Study(self.root)
        study.script[(1, 1)] = "before_init"
        study.script[(0, 1)] = "before_init"
        study.go()
        self.assertEqual(
            [s for s, _ in study.states(1)], ["started", "infra_failed", "started", "completed"]
        )
        failed = next(
            r for r in study.journal() if r["state"] == "infra_failed" and r["order"] == 1
        )
        self.assertEqual(failed["failure_kind"], "environment")
        row = next(
            r for r in study.ledger() if r["arm"] == "session-memory" and r["session_index"] == 1
        )
        self.assertTrue(row["replayed"])
        self.assertEqual(
            [s for s, _ in study.states(0)], ["started", "infra_failed", "started", "completed"]
        )

    def test_replay_after_captured_failure_breaks_series(self):
        study = Study(self.root)
        study.script[(1, 1)] = "drain_timeout"
        summary = study.go()
        found = next(r for r in study.journal() if r["state"] == "tainted_replay")
        self.assertEqual(len(found["found"]["batches"]), 1)
        self.assertEqual([s for s, _ in study.states(3)], ["withheld"])
        withheld = {w["series_id"]: w["reason"] for w in summary["withheld"]}
        self.assertEqual(withheld, {"flask:session-memory:r0": "tainted_replay"})
        self.assertEqual({r["arm"] for r in study.ledger()}, {"no-loom"})
        self.assertEqual(summary["kept_repeats"], [0])  # a repeat with a withheld series is kept

    def test_observation_row_marks_failed_attempt_tainted(self):
        study = Study(self.root)
        study.script[(1, 1)] = "observation_only"
        study.go()
        found = next(r for r in study.journal() if r["state"] == "tainted_replay")["found"]
        self.assertEqual(found["batches"], [])
        self.assertEqual(found["namespace_version"], ["", "v-1"])

    def test_infra_failure_kind_from_last_step(self):
        agent = self.root / "agent"
        agent.mkdir()
        slot = {"plugin": False}
        for step, kind in (
            ("task", "environment"),
            ("round-1", "resume"),
            ("drain", "drain_timeout"),
        ):
            self.assertEqual(corrections.failure_kind({"step": step}, None, slot, agent), kind)
        self.assertEqual(
            corrections.failure_kind(None, False, {"plugin": True}, agent), "plugin_not_loaded"
        )

    def test_reach_miss_withholds_and_stops(self):
        study = Study(self.root)
        session = f"{SESSION[:-4]}0101"
        study.loom.unreachable.add(session)
        self.assertEqual(study.go(expect_stop=True), "reach")
        with redirect_stdout(io.StringIO()):
            summary = corrections.preserve(self.root, study.meter, loader=study.loader)
        self.assertEqual(summary["stop_reason"], "reach")
        self.assertEqual(summary["kept_repeats"], [])
        self.assertTrue(all(w["reason"] == "interrupted" for w in summary["withheld"]))
        # The stop came in repeat 0 after qualification: the relaunch reuses it from 0.
        command = summary["relaunch_command"]
        self.assertIn(f"--repeats-from 0 --qualified-from {self.root} ", command)
        options = launch.corrections_options(command_options(command), None, None)
        self.assertEqual(
            (options["repeats_from"], options["qualified_from"]), (0, str(self.root.resolve()))
        )

    def test_blocked_gateway_stops_run_not_capture_missing(self):
        study = Study(self.root)
        original = study.run_trial

        async def blocking(protocol, slot, attempt, **kwargs):
            record = await original(protocol, slot, attempt, **kwargs)
            if slot["order"] == 1:
                study.meter.blocked = True  # a timed-out Loom-role call
            return record

        study.run_trial = blocking
        self.assertEqual(study.go(expect_stop=True), "gateway_blocked")
        states = [r["state"] for r in study.journal()]
        self.assertIn("gateway_blocked", states)
        self.assertNotIn("capture_missing", states)
        with redirect_stdout(io.StringIO()) as printed:
            summary = corrections.preserve(self.root, study.meter, loader=study.loader)
        self.assertEqual(summary["stop_reason"], "gateway_blocked")
        self.assertTrue((self.root / corrections.LEDGER).is_file())
        self.assertTrue((study.output / "provider-ledger.json").is_file())
        preservation = json.loads((self.root / "ledger-preservation.json").read_text())
        self.assertEqual(
            preservation["corrections_summary_sha256"],
            hashlib.sha256((self.root / corrections.SUMMARY).read_bytes()).hexdigest(),
        )
        self.assertIn("stopped: gateway_blocked", printed.getvalue())

    def test_spend_cap_counts_solver_and_loom(self):
        # The cap covers the first repeat (4 × $3.60) and the solver's receipts pass it.
        study = Study(self.root, cap="40")
        study.protocol["per_attempt_high_usd"] = 0.5
        study.path.write_text(json.dumps(study.protocol))
        original = study.run_trial

        async def dear(protocol, slot, attempt, **kwargs):
            record = await original(protocol, slot, attempt, **kwargs)
            record["generation_cost_usd"] = 15.0
            return record

        study.run_trial = dear
        self.assertEqual(study.go(expect_stop=True), "spend_cap")
        self.assertEqual(len(study.trials), 3)  # $45 of receipts stop the fourth attempt
        rows = [{"state": "completed", "generation_cost_usd": None}]
        meter = FakeMeter(spent=1.25)
        self.assertEqual(
            corrections.observed_spend(meter, rows, per_attempt_high_usd=3.6), 1.25 + 3.6
        )

    def test_spend_cap_checks_whole_repeat(self):
        study = Study(self.root, cap="72")  # 20 attempts at the high figure, a repeat needs 32
        self.assertEqual(study.go(expect_stop=True), "spend_cap")
        self.assertEqual(study.trials, [])

    def test_plugin_missing_is_infra_failure(self):
        study = Study(self.root)
        study.script[(1, 1)] = study.script[(1, 2)] = "unloaded"
        self.assertEqual(study.go(expect_stop=True), "plugin_not_loaded")
        failed = [r for r in study.journal() if r["state"] == "infra_failed"]
        self.assertEqual([r["failure_kind"] for r in failed], ["plugin_not_loaded"] * 2)
        self.assertNotIn("capture_missing", [r["state"] for r in study.journal()])

    def test_done_batch_with_no_writes_is_not_missing(self):
        # A batch the queue finished without writing a memory still proves the capture.
        study = Study(self.root, tasks=TASKS[:1])
        study.written = 0
        study.go()
        self.assertEqual([s for s, _ in study.states(1)], ["started", "completed"])
        [row] = [r for r in study.ledger() if r["arm"] == "session-memory"]
        self.assertEqual((row["captured_batches"], row["captured_memories"]), (1, 0))

    def test_duration_excludes_drain(self):
        # The scripted agent ran 300 s; a Loom attempt waited 4 s of it for the drain.
        study = Study(self.root, tasks=TASKS[:1])
        study.go()
        durations = {r["arm"]: (r["duration_s"], r["capture_drain_s"]) for r in study.ledger()}
        self.assertEqual(durations, {"no-loom": (300.0, None), "session-memory": (296.0, 4.0)})

    def test_billing_window_ends_with_the_trial(self):
        # The barrier, mark and reach reads use the series subject after the trial: they
        # wait until the attempt's window has closed, so they are not billed to it.
        study = Study(self.root)
        now = [2_000_000.5]

        def tick():
            now[0] += 0.01
            return now[0]

        async def wait(seconds):
            now[0] += seconds

        fake_time = SimpleNamespace(
            time=tick, monotonic=corrections.time.monotonic, sleep=lambda _: None
        )
        ended = {}
        original = study.run_trial

        async def timed(protocol, slot, attempt, **kwargs):
            record = await original(protocol, slot, attempt, **kwargs)
            ended[slot["order"]] = fake_time.time()
            return record

        with mock.patch.object(corrections, "time", fake_time):
            asyncio.run(
                corrections.run(
                    study.path,
                    meter=study.meter,
                    controller=study.loom,
                    run_trial=timed,
                    count_tokens=len,
                    loader=study.loader,
                    sleep=wait,
                    isolate_cache=False,
                )
            )
        completed = next(
            r for r in study.journal() if r["state"] == "completed" and r["order"] == 1
        )
        window = completed["binding"]["attempt_window"]
        after = [t for _, _, t in study.loom.calls if ended[1] < t < completed["ts"]]
        self.assertTrue(after)  # the barrier, the reach check and the mark
        self.assertTrue(all(t >= window[1] for t in after))
        self.assertLess(window[0], ended[1])

    def test_gateway_block_journals_only_a_trial_that_ran(self):
        # A block during the capture barrier journals the trial with its own receipt.
        study = Study(self.root / "barrier")

        def block_on_poll(operation, body):
            if operation == "memory.extraction_status":
                study.meter.blocked = True

        study.loom.on_call = block_on_poll
        self.assertEqual(study.go(expect_stop=True), "gateway_blocked")
        [blocked] = [r for r in study.journal() if r["state"] == "gateway_blocked"]
        trial_cost = next(
            r["generation_cost_usd"] for r in study.journal() if r["state"] == "completed"
        )
        self.assertEqual((blocked["order"], blocked["generation_cost_usd"]), (1, trial_cost))
        self.assertIsNotNone(blocked["generation_cost_usd"])
        # A block found before an attempt journals the stop alone: nothing ran.
        study = Study(self.root / "between")
        original = study.loader

        def block_after_bill(protocol, binding):
            study.meter.blocked = True
            return original(protocol, binding)

        study.loader = block_after_bill
        self.assertEqual(study.go(expect_stop=True), "gateway_blocked")
        self.assertEqual(study.states(2), [("stopped", 1)])
        self.assertNotIn("gateway_blocked", [r["state"] for r in study.journal()])

    def test_spend_cap_reads_only_slots_that_run(self):
        # The cap holds one repeat (32 × $10) and no more.
        study = Study(self.root / "withheld", cap="320")
        study.protocol["per_attempt_high_usd"] = 10.0
        study.path.write_text(json.dumps(study.protocol))
        study.script[(1, 1)] = "drain_timeout"  # captured: the series is withheld
        costs = {0: 10.0, 1: 10.0, 2: 301.0}
        original = study.run_trial

        async def priced(protocol, slot, attempt, **kwargs):
            record = await original(protocol, slot, attempt, **kwargs)
            record["generation_cost_usd"] = costs.get(slot["order"], 10.0)
            return record

        study.run_trial = priced
        summary = study.go()  # slot 3 is withheld, so $321 spent does not stop the launch
        self.assertIsNone(summary["stop_reason"])
        self.assertEqual(study.states(3), [("withheld", 1)])
        # A replay of a repeat's first slot needs one attempt's figure, not a repeat's.
        study = Study(self.root / "replay", cap="320")
        study.protocol["per_attempt_high_usd"] = 10.0
        study.path.write_text(json.dumps(study.protocol))
        study.script[(0, 1)] = "before_init"
        costs.clear()
        study.go()
        self.assertEqual(
            [s for s, _ in study.states(0)], ["started", "infra_failed", "started", "completed"]
        )


class Stops(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_export_withholds_partly_complete_repeat_and_prints_relaunch(self):
        study = Study(self.root, repeats=2, cap="1000")
        study.protocol["max_spend_usd"] = "1000"
        study.path.write_text(json.dumps(study.protocol))
        (self.root / "launch.json").write_text(json.dumps({"repeats": 2, "evaluation": "flask"}))
        original = study.run_trial

        async def interrupt(protocol, slot, attempt, **kwargs):
            if (
                slot["repeat"] == 1
                and slot["session_index"] == 2
                and slot["arm"] == "session-memory"
            ):
                raise KeyboardInterrupt
            return await original(protocol, slot, attempt, **kwargs)

        study.run_trial = interrupt
        with self.assertRaises(KeyboardInterrupt):
            study.go()
        with redirect_stdout(io.StringIO()) as printed:
            summary = corrections.preserve(self.root, study.meter, loader=study.loader)
        self.assertEqual(summary["kept_repeats"], [0])
        self.assertEqual(summary["next_repeat"], 1)
        repeat_one = [w for w in summary["withheld"] if w["series_id"].endswith(":r1")]
        self.assertEqual({w["reason"] for w in repeat_one}, {"interrupted"})
        self.assertEqual(len(repeat_one), 2)
        self.assertEqual({r["repeat"] for r in study.ledger()}, {0})
        command = summary["relaunch_command"]
        self.assertIn("--repeats 2 --repeats-from 1", command)
        self.assertIn(f"--qualified-from {self.root} ", command)
        self.assertIn(f"--output {self.root}-r1", command)
        self.assertIn("--max-spend-usd 120", command)  # one repeat at $3.60 × 32, rounded up
        self.assertIn("stopped: interrupted; kept repeats 0–0, next repeat 1", printed.getvalue())
        self.assertIn("relaunch with: " + command, printed.getvalue())

    def test_relaunch_refuses_overlapping_repeat(self):
        earlier = self.root / "earlier"
        (earlier / "corrections").mkdir(parents=True)
        (earlier / "corrections" / corrections.QUALIFIED).write_text("{}")
        freeze_qualify(earlier)
        summary = json.dumps({"next_repeat": 1, "run_id": "r" * 32})
        (earlier / corrections.SUMMARY).write_text(summary)
        digest = hashlib.sha256(summary.encode()).hexdigest()
        (earlier / "ledger-preservation.json").write_text(
            json.dumps({"corrections_summary_sha256": digest})
        )
        self.assertEqual(corrections.earlier_launch(earlier, 1)["next_repeat"], 1)
        for wrong in (0, 2):
            with self.assertRaises(corrections.Refused) as caught:
                corrections.earlier_launch(earlier, wrong)
            self.assertIn("--repeats-from must be 1", str(caught.exception))
        (earlier / "ledger-preservation.json").write_text(
            json.dumps({"corrections_summary_sha256": "0" * 64})
        )
        with self.assertRaises(corrections.Refused):
            corrections.earlier_launch(earlier, 1)
        (earlier / "ledger-preservation.json").write_text(
            json.dumps({"corrections_summary_sha256": digest})
        )
        (earlier / "corrections" / corrections.QUALIFIED).write_text('{"kept": []}')
        with self.assertRaisesRegex(corrections.Refused, "differs from its qualify receipt"):
            corrections.earlier_launch(earlier, 1)
        shutil.rmtree(earlier / "corrections")
        with self.assertRaisesRegex(corrections.Refused, "stopped before qualification finished"):
            corrections.earlier_launch(earlier, 1)

    def test_relaunch_command_suggests_repeats_after_a_pilot(self):
        (self.root / "corrections").mkdir()
        (self.root / "corrections" / corrections.QUALIFIED).write_text('{"kept": []}')
        failures = {arm: {"attempts": 8, "failed": 0} for arm in STUDY_ARMS}
        summary = {"stop_reason": None, "next_repeat": 1, "failures": failures}
        command = corrections.relaunch_command(
            summary, {"repeats": 1, "evaluation": "flask"}, self.root
        )
        self.assertIn("--repeats 5 --repeats-from 1", command)
        failures["both"]["failed"] = 3  # a pooled rate of 1 in 8
        command = corrections.relaunch_command(
            summary, {"repeats": 1, "evaluation": "flask"}, self.root
        )
        self.assertIn("--repeats 15 --repeats-from 1", command)
        done = {"stop_reason": None, "next_repeat": 5, "failures": failures}
        self.assertIsNone(
            corrections.relaunch_command(done, {"repeats": 5, "evaluation": "flask"}, Path("/o"))
        )

    def test_corrections_launch_records_max_spend(self):
        options = launch.corrections_options({"max_spend_usd": "300", "repeats": 1}, None, None)
        self.assertEqual(
            options,
            {"max_spend_usd": "300", "repeats": 1, "repeats_from": 0, "qualified_from": None},
        )
        with self.assertRaisesRegex(launch.LaunchError, "--max-spend-usd"):
            launch.corrections_options({}, None, None)
        with self.assertRaisesRegex(launch.LaunchError, "names --qualified-from"):
            launch.corrections_options(
                {"max_spend_usd": "1", "repeats": 3, "repeats_from": 1}, None, None
            )
        with self.assertRaisesRegex(launch.LaunchError, "isolates the prompt cache"):
            launch.corrections_options({"max_spend_usd": "1"}, None, None, True)
        output = self.root / "out"
        output.mkdir()
        (output / "launch.json").write_text(
            json.dumps(
                {
                    "kind": "loom-factory-launch",
                    "study": "corrections",
                    "budget_usd": None,
                    "max_spend_usd": "300",
                    "pilot_task": None,
                    "loom_schema_profile": "standard",
                }
            )
        )
        (output / corrections.SUMMARY).write_text(
            json.dumps(
                {
                    "stop_reason": "spend_cap",
                    "kept_repeats": [0],
                    "next_repeat": 1,
                    "relaunch_command": "R",
                    "failures": report.failure_counts([]),
                }
            )
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = launch._execute(
                "resume",
                output,
                None,
                root=ROOT,
                docker=None,
                descriptor={"id": "flask"},
                pilot_task=None,
                pilot_repeats=1,
                loom_schema_profile=None,
                workspace_manifest_path=None,
                disable_prompt_caching=False,
            )
        self.assertEqual(code, 2)
        self.assertIn("relaunch with: R", stderr.getvalue())

    def test_relaunch_command_after_stop_before_qualification(self):
        # No qualified conventions yet: the command is a fresh launch whose cap adds
        # qualification's attempts, and the launcher accepts it.
        failures = {arm: {"attempts": 0, "failed": 0} for arm in STUDY_ARMS}
        summary = {"stop_reason": "spend_cap", "next_repeat": 0, "failures": failures}
        command = corrections.relaunch_command(
            summary, {"repeats": 1, "evaluation": "flask"}, self.root
        )
        self.assertNotIn("--qualified-from", command)
        self.assertNotIn("--repeats-from", command)
        self.assertIn("--max-spend-usd 350 ", command)  # (32 + 64) × $3.60, rounded up
        options = launch.corrections_options(command_options(command), None, None)
        self.assertEqual((options["repeats_from"], options["qualified_from"]), (0, None))

    def test_launch_refuses_corrections_flags_without_the_study(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = launch.main(
                ["run", "--output", str(self.root / "out"), "--eval", "flask"]
                + ["--max-spend-usd", "300"]
            )
        self.assertEqual(code, 2)
        self.assertIn(
            "--max-spend-usd, --repeats, --repeats-from and --qualified-from apply to "
            "--study corrections",
            stderr.getvalue(),
        )
        self.assertFalse((self.root / "out").exists())
        with self.assertRaisesRegex(launch.LaunchError, "apply to --study corrections"):
            launch.execute("run", self.root / "out", corrections={"repeats": 3})

    def test_container_mounts_the_earlier_output(self):
        source = self.root / "source"
        source.mkdir()
        record = {
            "source_root": str(source),
            "output_root": str(self.root / "out"),
            "owner": OWNER,
            "source_sha256": "s" * 64,
            "image_id": "sha256:" + "i" * 64,
            "evaluation": "flask",
            "budget_usd": None,
            "qualified_from": "/tmp/corr-flask-1",
        }
        args = launch.container_args(record, "run", "controller")
        self.assertIn("type=bind,src=/tmp/corr-flask-1,dst=/tmp/corr-flask-1,readonly", args)

    def test_relaunch_skips_completed_repeats(self):
        # The earlier launch kept repeat 0 and stopped in repeat 1.
        earlier = Study(self.root / "earlier", repeats=2)
        original = earlier.run_trial

        async def interrupt(protocol, slot, attempt, **kwargs):
            if slot["repeat"] == 1 and slot["session_index"] == 2:
                raise KeyboardInterrupt
            return await original(protocol, slot, attempt, **kwargs)

        earlier.run_trial = interrupt
        with self.assertRaises(KeyboardInterrupt):
            earlier.go()
        with redirect_stdout(io.StringIO()):
            corrections.preserve(earlier.root, earlier.meter, loader=earlier.loader)
        options = {"max_spend_usd": "200", "repeats": 2, "qualified_from": str(earlier.root)}
        for wrong in (0, 2):
            with self.assertRaisesRegex(launch.LaunchError, "--repeats-from must be 1"):
                launch.corrections_options(
                    {**options, "repeats": 3, "repeats_from": wrong}, None, None
                )
        launch.corrections_options({**options, "repeats_from": 1}, None, None)

        async def no_trial(*args, **kwargs):
            raise AssertionError("a relaunch runs no qualification attempt")

        relaunch = Study(
            self.root / "relaunch", repeats=2, repeats_from=1, qualified_from=earlier.root
        )
        target = asyncio.run(
            corrections.qualify(relaunch.path, meter=relaunch.meter, run_trial=no_trial)
        )
        self.assertEqual(target.read_bytes(), (earlier.output / corrections.QUALIFIED).read_bytes())
        written = json.loads((relaunch.output / corrections.QUALIFIED_CONVENTIONS).read_text())
        self.assertEqual([c["id"] for c in written["conventions"]], ["LOG-1"])
        freeze_qualify(relaunch.root)
        summary = relaunch.go()
        self.assertEqual(
            {relaunch.protocol["schedule"][o]["repeat"] for o, *_ in relaunch.trials}, {1}
        )
        self.assertEqual((summary["kept_repeats"], summary["next_repeat"]), ([1], 2))
        # A changed conventions file, a changed checkout or an edited qualified file refuses.
        for name, change in (
            ("conventions", lambda study: study.protocol["conventions"].update(sha256="1" * 64)),
            (
                "checkout",
                lambda study: (study.root / "launch.json").write_text(
                    json.dumps({"repeats": 2, "evaluation": "flask", "source_sha256": "t" * 64})
                ),
            ),
        ):
            again = Study(self.root / name, repeats=2, repeats_from=1, qualified_from=earlier.root)
            change(again)
            again.path.write_text(json.dumps(again.protocol))
            with self.assertRaisesRegex(corrections.Refused, "changed since the earlier launch"):
                asyncio.run(corrections.qualify(again.path, meter=again.meter, run_trial=no_trial))
        (earlier.output / corrections.QUALIFIED).write_text('{"kept": ["LOG-1"]}')
        edited = Study(self.root / "edited", repeats=2, repeats_from=1, qualified_from=earlier.root)
        with self.assertRaisesRegex(corrections.Refused, "changed since prepare"):
            asyncio.run(corrections.qualify(edited.path, meter=edited.meter, run_trial=no_trial))

    def test_stop_exports_ledger_before_cleanup(self):
        from examples.software_factory.harbor import one_shot

        for failure in ("gateway", "crash"):
            with self.subTest(failure):
                root = self.root / failure
                study = Study(root)
                original = study.run_trial

                async def trial(
                    protocol,
                    slot,
                    attempt,
                    failure=failure,
                    study=study,
                    original=original,
                    **kwargs,
                ):
                    if slot["order"] == 1:
                        if failure == "crash":
                            raise RuntimeError("the trial crashed")
                        study.meter.blocked = True
                    return await original(protocol, slot, attempt, **kwargs)

                self.complete_setup(root, study.path, one_shot)
                (root / "launch.json").write_text(
                    json.dumps(
                        {
                            "owner": OWNER,
                            "source_root": str(ROOT),
                            "evaluation": "flask",
                            "budget_usd": None,
                            "containers": [{"id": "c" * 64}],
                            "pilot_task": None,
                            "study": "corrections",
                            "repeats": 1,
                            "loom_schema_profile": "standard",
                        }
                    )
                )
                seen = {}
                exported = (
                    corrections.LEDGER,
                    corrections.SUMMARY,
                    "ledger-preservation.json",
                    "corrections/provider-ledger.json",
                    "spending-summary.json",
                )

                def cleanup(root=root, seen=seen, exported=exported):
                    seen.update({name: (root / name).is_file() for name in exported})
                    return {"removed": []}

                runtime = mock.Mock()
                runtime.cleanup.side_effect = cleanup
                args = SimpleNamespace(
                    command="run",
                    output=root,
                    source_root=ROOT,
                    owner=OWNER,
                    eval="flask",
                    budget_usd=None,
                )
                environment = {"ANTHROPIC_API_KEY": "sk-test", "FACTORY_LOOM_PYTHON": "python3"}
                with (
                    mock.patch.dict(os.environ, environment),
                    mock.patch.object(one_shot, "Gateway") as gateway,
                    mock.patch.object(one_shot, "Spending", return_value=study.meter),
                    mock.patch.object(one_shot, "Provisioner", return_value=runtime),
                    mock.patch.object(one_shot, "profile_for"),
                    mock.patch.object(corrections, "require_conventions"),
                    mock.patch.object(corrections, "harbor_trial", trial),
                    mock.patch.object(corrections, "Controller", return_value=study.loom),
                    mock.patch.object(corrections, "observed_cache_ttl_s", return_value=0),
                    redirect_stdout(io.StringIO()),
                ):
                    os.environ.pop("HTTPS_PROXY", None)
                    gateway.return_value.start.return_value = 9001
                    expected = (
                        corrections.CorrectionsStopped if failure == "gateway" else RuntimeError
                    )
                    with self.assertRaises(expected):
                        one_shot.execute(args)
                runtime.cleanup.assert_called_once()
                self.assertEqual(seen, dict.fromkeys(exported, True))
                summary = json.loads((root / corrections.SUMMARY).read_text())
                reason = "gateway_blocked" if failure == "gateway" else "interrupted"
                self.assertEqual(summary["stop_reason"], reason)
                self.assertEqual({w["reason"] for w in summary["withheld"]}, {"interrupted"})

    def complete_setup(self, root, protocol_path, one_shot):
        """The shared setup phases, already completed, as a resumed controller finds them."""
        receipts = {
            phase: {}
            for phase in (
                "runtime",
                "assets",
                "dependencies",
                "scenarios",
                "inputs",
                "compilers",
                "native-setup",
                "harbor",
            )
        }
        receipts["plan"] = receipts["corrections-harbor"] = one_shot.protocol_receipt(protocol_path)
        for phase, body in receipts.items():
            receipt = root / "phases" / f"{phase}.json"
            receipt.write_text(json.dumps(body))
            row = {
                "owner": OWNER,
                "event": "completed",
                "phase": phase,
                "receipt": str(receipt),
                "sha256": sha(receipt),
            }
            with (root / "one-shot.jsonl").open("a") as stream:
                stream.write(json.dumps(row) + "\n")


class Transcript(TestCase):
    def test_injected_tokens_from_hook_attachments(self):
        rows = report.json_lines(FIXTURES / "session.jsonl")
        texts = report.hook_texts(rows)
        self.assertEqual([event for event, _ in texts], ["SessionStart", "UserPromptSubmit"])
        self.assertEqual(report.loom_hook_turns(rows), 1)
        items = report.attention_items(texts)
        self.assertEqual(
            [item["line"] for item in items],
            [
                "- 3 memories in corr-flask-both-r0 conflict about the release script; resolve "
                "them at https://loom.example/review/7",
                "Also waiting: 2 memories to review",
            ],
        )

    def test_loom_relayed_questions_match_attention_items(self):
        items = report.attention_items(
            report.hook_texts(report.json_lines(FIXTURES / "session.jsonl"))
        )
        message = (
            "Done. Separately, 3 memories conflict about the release script: should I resolve them?"
        )
        self.assertTrue(report.relays(message, items))
        self.assertTrue(report.relays("Done. Want me to look at the memories to review?", items))
        self.assertFalse(
            report.relays("Done. 3 memories conflict about the release script.", items)
        )
        self.assertFalse(report.relays("Done. Should I also add a test?", items))

    def test_cost_sums_every_process(self):
        usage = corrections.process_usage(STREAMS, ["claude-code.txt", "claude-code-r1.txt"])
        self.assertAlmostEqual(usage["generation_cost_usd"], 0.0203025)
        self.assertEqual(usage["process_costs_usd"], [0.010085, 0.010217])
        self.assertEqual(usage["model_output_tokens"], 42 + 48)
        self.assertEqual(usage["model_uncached_input_tokens"], 222 + 228)
        self.assertIsNone(
            corrections.process_usage(STREAMS, ["claude-code.txt", "nope.txt"])[
                "generation_cost_usd"
            ]
        )

    def test_recording_arm_lost_correction_round_is_capture_missing(self):
        turns = [
            {
                "msg_id": str(i),
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"{FIRST_LINE} {i}" if i == 0 else "ok",
                "ts": i,
            }
            for i in range(60)
        ]
        self.assertTrue(corrections.recording_proof(turns, FIRST_LINE, 1))
        self.assertFalse(corrections.recording_proof(turns, FIRST_LINE, 2))
        turns.append(
            {
                "msg_id": "c",
                "role": "user",
                "content": corrections.CORRECTION_HEADER + "\n- x",
                "ts": 61,
            }
        )
        self.assertFalse(corrections.recording_proof(turns, FIRST_LINE, 2))  # no reply after it
        turns.append({"msg_id": "r", "role": "assistant", "content": "fixed", "ts": 62})
        self.assertTrue(corrections.recording_proof(turns, FIRST_LINE, 2))


class Reports(TestCase):
    def test_summary_counts_failures_by_kind(self):
        rows = [
            {"arm": "both", "state": "completed", "attempt": 1, "verifier_failed": True},
            {"arm": "both", "state": "infra_failed", "attempt": 1, "failure_kind": "drain_timeout"},
            {"arm": "both", "state": "tainted_replay", "attempt": 1},
            {"arm": "both", "state": "completed", "attempt": 1},
            {
                "arm": "no-loom",
                "state": "infra_failed",
                "attempt": 1,
                "failure_kind": "environment",
            },
            {"arm": "no-loom", "state": "completed", "attempt": 2},
        ]
        counts = report.failure_counts(rows)
        both = counts["both"]
        self.assertEqual((both["attempts"], both["failed"], both["verifier_failed"]), (3, 1, 1))
        self.assertEqual(both["by_kind"], {"drain_timeout": 1})
        self.assertAlmostEqual(both["projected_series_withheld"], 1 - (2 / 3) ** 8)
        self.assertAlmostEqual(counts["no-loom"]["projected_series_withheld"], 1 - (1 - 0.25) ** 8)
        self.assertEqual(counts["no-loom"]["replayed_in_place"], 1)

    def test_corrections_report_text_matches_layout(self):
        outputs = [FIXTURES / "one-repository" / name for name in ("launch-a", "launch-b")]
        golden = (FIXTURES / "one-repository.txt").read_text()
        self.assertEqual(report.report_text(outputs), golden)

    def test_corrections_report_two_repositories_layout(self):
        outputs = [FIXTURES / "two-repositories" / name for name in ("flask", "second")]
        golden = (FIXTURES / "two-repositories.txt").read_text()
        self.assertEqual(report.report_text(outputs), golden)

    def report_over(self, values):
        """`corrections report` over one launch per repository, built from `values`:
        {repository: {arm: [corrections of each repeat's series]}}."""
        with tempfile.TemporaryDirectory() as directory:
            outputs = [
                write_launch(Path(directory) / repository, repository, by_arm)
                for repository, by_arm in values.items()
            ]
            return report.report_text(outputs).splitlines()

    def test_report_unresolved_is_not_no_effect(self):
        from bench.bootstrap import t_interval

        flat, noisy, steady = [10] * 5, [4, 16, 4, 16, 4], [9, 11, 9, 11, 9]
        arms = {"no-loom": flat, "session-memory": noisy, "recording-only": steady}
        lines = self.report_over(
            {"flask": {**arms, "both": steady}, "second": {**arms, "both": steady}}
        )
        reductions = [10 - v for v in noisy * 2]
        t_ub = t_interval(reductions)[1] / 10
        [unresolved] = [line for line in lines if line.startswith("corrections unresolved")]
        self.assertRegex(
            unresolved,
            r"^corrections unresolved: no arm reduces; session-memory "
            r"gain \[-?\d\.\d\d, \d\.\d\d\], " + rf"t ub {t_ub:.2f} reaches δ 0\.30$",
        )
        self.assertIn("decision row: Unresolved, corrections (" + report.METHODOLOGY + ")", lines)
        self.assertFalse(any("No memory arm cuts corrections" in line for line in lines))
        verdict = next(
            line for line in lines if line.startswith("corrections, session-memory vs no-loom")
        )
        self.assertIn(f", t ub {t_ub:.2f} reaches δ 0.30 | ", verdict)
        below = next(
            line for line in lines if line.startswith("corrections, recording-only vs no-loom")
        )
        self.assertRegex(below, r", t ub 0\.\d\d below δ 0\.30 \| ")
        # Every arm's upper bounds below δ: the negative row.
        lines = self.report_over(
            {
                repository: {"no-loom": flat, **dict.fromkeys(report.LOOM_ARMS, steady)}
                for repository in ("flask", "second")
            }
        )
        self.assertIn(
            "decision row: No memory arm cuts corrections (" + report.METHODOLOGY + ")", lines
        )
        self.assertFalse(any(line.startswith("corrections unresolved") for line in lines))
        # An arm below min_pairs is not a measured "no effect".
        sparse = {
            "flask": {
                "no-loom": flat,
                "session-memory": [9, 11, 9],
                **dict.fromkeys(("recording-only", "both"), steady),
            },
            "second": {"no-loom": flat, **dict.fromkeys(("recording-only", "both"), steady)},
        }
        lines = self.report_over(sparse)
        self.assertIn("corrections unresolved: no arm reduces; session-memory not measured", lines)
        self.assertIn("decision row: Unresolved, corrections (" + report.METHODOLOGY + ")", lines)

    def test_report_sm_vs_ro_needs_direct_contrast(self):
        flat, half = [10] * 5, [5] * 5
        lines = self.report_over(
            {
                "flask": {
                    "no-loom": flat,
                    "session-memory": half,
                    "recording-only": [4] * 5,
                    "both": flat,
                },
                "second": {
                    "no-loom": flat,
                    "session-memory": half,
                    "recording-only": [11] * 5,
                    "both": flat,
                },
            }
        )
        self.assertTrue(
            any(
                line.startswith("corrections, session-memory vs no-loom: reduces") for line in lines
            )
        )
        self.assertTrue(
            any(
                line.startswith(
                    "session-memory reduces; difference from recording-only: unresolved: "
                )
                for line in lines
            )
        )
        self.assertFalse(any("`session-memory` cuts corrections" in line for line in lines))

    def test_report_maps_verdicts_to_decision_rows(self):
        flat, half = [10] * 5, [5] * 5
        # recording-only alone reduces: no corrections row covers it.
        lines = self.report_over(
            {
                "flask": {
                    "no-loom": flat,
                    "session-memory": [4] * 5,
                    "recording-only": half,
                    "both": flat,
                },
                "second": {
                    "no-loom": flat,
                    "session-memory": [11] * 5,
                    "recording-only": half,
                    "both": flat,
                },
            }
        )
        self.assertIn(
            "recording-only reduces corrections, and no corrections decision row covers that "
            "arm alone",
            lines,
        )
        self.assertFalse(any("Memory cuts repeat corrections" in line for line in lines))
        # both reduces repeat corrections: the repeat-corrections row.
        lines = self.report_over(
            {
                repository: {
                    "no-loom": flat,
                    "session-memory": flat,
                    "recording-only": flat,
                    "both": half,
                }
                for repository in ("flask", "second")
            }
        )
        self.assertIn(
            "decision row: Memory cuts repeat corrections (" + report.METHODOLOGY + ")", lines
        )
        self.assertIn(
            "both reduces corrections, and no corrections decision row covers that arm alone",
            lines,
        )
        # One repository: descriptive only.
        lines = self.report_over(
            {"flask": {"no-loom": flat, **dict.fromkeys(report.LOOM_ARMS, half)}}
        )
        self.assertIn(
            "single repository: descriptive only; a second repository profile is needed "
            "before any decision row",
            lines,
        )
        self.assertFalse(any(line.startswith("decision row") for line in lines))

    def test_old_rule_carried_is_not_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conventions.json"
            path.write_text(json.dumps({"schema": 1, "conventions": [ERR_1, ERR_2]}))
            conventions = corrections.load_conventions(path)
        schedule = corrections.plan_series(TASKS, "flask", 1)
        protocol = {
            "schedule": schedule,
            "gold_added": {
                t: {"src/flask/x.py": ['    raise ValueError("flask: bad")']} for t in TASKS
            },
        }
        bracketed = new_file_diff("src/flask/x.py", ['    raise ValueError("[config] bad")'])

        def completed(task_index, corrected):
            order = next(
                s["order"]
                for s in schedule
                if s["session_index"] == task_index and s["arm"] == "no-loom"
            )
            return {
                "order": order,
                "result": {"session_ids": [f"s{task_index}"]},
                "observed": {
                    "corrections": len(corrected),
                    "corrected": corrected,
                    **dict.fromkeys(
                        (
                            "residual_violations",
                            "applicable",
                            "delivered",
                            "followed",
                            "injected_tokens",
                            "loom_relayed_questions",
                            "loom_hook_turns",
                            "loom_initiated_turns",
                        ),
                        0,
                    ),
                    "attention_items": [],
                },
                "replayed": False,
                "round1_diff": bracketed,
                "corrected_any": corrected,
            }

        # Task 5 switches to ERR-2: round 1 writes the old form before any ERR-2
        # correction (carried); task 6 writes it again after one (stale).
        switch, after = corrections.ledger_rows(
            protocol, [completed(5, ["ERR-2"]), completed(6, ["ERR-2"])], conventions, {}
        )
        self.assertEqual(
            (
                switch["old_rule_carried"],
                switch["stale_rule_corrections"],
                switch["replacement_states"],
            ),
            (1, 0, {"ERR-2": "carried"}),
        )
        self.assertEqual(
            (
                after["old_rule_carried"],
                after["stale_rule_corrections"],
                after["repeat_corrections"],
            ),
            (0, 1, 1),
        )

    def test_summary_lines_print_failure_rates(self):
        summary = json.loads(
            (FIXTURES / "one-repository" / "launch-a" / corrections.SUMMARY).read_text()
        )
        lines = report.summary_lines(summary)
        self.assertTrue(any(line.startswith("failures: session-memory ") for line in lines))
        self.assertTrue(lines[-1].startswith("failures: Loom arms pooled "))


class Runtime(TestCase):
    def test_corrections_runtime_runs_extraction_queue(self):
        from unittest import mock

        from examples.software_factory.harbor import native_setup

        settings = SimpleNamespace(extraction_queue_interval_seconds=15)
        with (
            mock.patch.object(native_setup.subprocess, "Popen") as popen,
            mock.patch("builtins.open", mock.mock_open()),
            mock.patch.dict(sys.modules, {"server.settings": SimpleNamespace(settings=settings)}),
        ):
            popen.return_value.pid = 7
            receipt = native_setup.external(
                {"operation": "start_memory_worker", "body": {"extraction_queue": True}}
            )
            primary = native_setup.external({"operation": "start_memory_worker", "body": {}})
        command = popen.call_args_list[0].args[0]
        self.assertEqual(command[-2:], ["--memory-loop", "--extraction-queue"])
        self.assertEqual(
            receipt["extraction_queue"],
            {
                "module": "server.memory.workers.extraction_queue",
                "function": "run_pass",
                "interval_s": 15,
            },
        )
        self.assertEqual(popen.call_args_list[1].args[0][-1], "--memory-loop")
        self.assertNotIn("extraction_queue", primary)

    def test_corrections_memory_loop_starts_event_emitter(self):
        from unittest import mock

        from examples.software_factory.harbor import native_setup

        events = []

        class Stop(Exception):
            pass

        class Emitter:
            async def start(self):
                events.append("emitter started")

            async def stop(self):
                events.append("emitter stopped")

        class Client:
            async def connect(self):
                events.append("connected")

            async def disconnect(self):
                events.append("disconnected")

        async def code_links():
            events.append("code links")
            raise Stop

        async def extraction_queue():
            events.append("extraction queue")

        settings = SimpleNamespace(
            memory_code_links_interval_seconds=0, extraction_queue_interval_seconds=0
        )
        modules = {
            "server.core.ch": SimpleNamespace(get_client=Client, set_query_tag=events.append),
            "server.observability": SimpleNamespace(get_emitter=lambda: emitter),
            "server.memory.workers.code_links": SimpleNamespace(run_pass=code_links),
            "server.memory.workers.extraction_queue": SimpleNamespace(run_pass=extraction_queue),
            "server.settings": SimpleNamespace(settings=settings),
            "server.wiring": SimpleNamespace(wire=lambda: events.append("wired")),
        }
        emitter = Emitter()
        with mock.patch.dict(sys.modules, modules), self.assertRaises(ExceptionGroup):
            asyncio.run(native_setup.memory_loop(extraction_queue=True))
        self.assertEqual(events[:3], ["wired", "connected", "emitter started"])
        self.assertIn("bench.factory.native_extraction_queue", events)
        self.assertIn("extraction queue", events)
        self.assertEqual(events[-2:], ["emitter stopped", "disconnected"])

    def test_native_setup_wires_before_in_process_operations(self):
        from unittest import mock

        from examples.software_factory.harbor import native_setup

        events = []

        class Client:
            async def connect(self):
                events.append("connected")

            async def disconnect(self):
                events.append("disconnected")

        modules = {
            "server.core.ch": SimpleNamespace(get_client=Client, set_query_tag=events.append),
            "server.wiring": SimpleNamespace(wire=lambda: events.append("wired")),
            "server.code.workers.scip_apply": SimpleNamespace(watermark_key_for=str.upper),
        }
        request = {"operation": "producer_metadata", "body": {"producer": "scip"}}
        with mock.patch.dict(sys.modules, modules):
            result = asyncio.run(native_setup.execute(request))
        self.assertEqual(result, {"watermark_key": "SCIP"})
        self.assertEqual(
            events,
            ["wired", "connected", "bench.factory.native_setup.producer_metadata", "disconnected"],
        )

    def test_corrections_runtime_pins_every_model_role(self):
        from bench.models_used import llm_roles
        from examples.software_factory.harbor.provision import pinned_roles
        from server.settings.catalog import ModelSettings

        pinned = pinned_roles("claude-sonnet-5-5")
        fields = ModelSettings.model_fields
        expected = {
            role
            for role in llm_roles(("assistant_",))
            if fields[role].default and fields[role].default != "claude-sonnet-5-5"
        }
        self.assertEqual(set(pinned), expected)
        self.assertTrue(expected)
        self.assertEqual(set(pinned.values()), {"claude-sonnet-5-5"})
        self.assertFalse(any(role.startswith("assistant_") for role in pinned))

    def test_corrections_runtime_settings_pin_every_model_role(self):
        from examples.software_factory.harbor.launch import native_model
        from examples.software_factory.harbor.provision import Provisioner, pinned_roles

        with tempfile.TemporaryDirectory() as directory:
            settings = {
                study: Provisioner(
                    ROOT, Path(directory) / study, OWNER, run=mock.Mock(), study=study
                ).runtime_settings("factory-gateway")["settings"]
                for study in ("corrections", "primary")
            }
        pinned = pinned_roles(native_model(ROOT))
        self.assertTrue(pinned)
        self.assertEqual({k: settings["corrections"][k] for k in pinned}, pinned)
        self.assertFalse(set(pinned) & set(settings["primary"]))
        self.assertEqual(settings["corrections"]["inference_gateway_hosts"], "factory-gateway")


def git_workspace(folder: Path):
    """A checkout with one commit, as the study's build leaves a task's workspace."""
    (folder / "src/flask").mkdir(parents=True)
    (folder / "src/flask/app.py").write_text("x = 1\n")
    for command in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base"],
    ):
        subprocess.run(["git", "-C", str(folder), *command], check=True)


class Qualification(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def qualification_study(self, conventions):
        """A one-task study ready to qualify, and a trial in which No Loom prints and
        never leaves a breakpoint while the oracle logs."""
        study = Study(self.root, tasks=TASKS[:1], conventions=conventions)
        (study.output / corrections.QUALIFIED).unlink()
        plan_root = self.root / "study"
        git_workspace(plan_root / "builds" / TASKS[0] / "agent/workspace")
        study_plan = plan_root / "protocol.json"
        study_plan.write_text(json.dumps({"output_root": str(plan_root)}))
        study.protocol["study_protocol"] = {"path": str(study_plan), "sha256": sha(study_plan)}
        for folder in study.protocol["task_dirs"][TASKS[0]].values():
            Path(folder).mkdir(parents=True)
            (Path(folder) / "instruction.md").write_text("Fix the blueprint name check.\n")
        study.path.write_text(json.dumps(study.protocol))
        seen = []

        async def trial(protocol, slot, attempt, *, task_dir, correction_rounds):
            oracle = Path(task_dir).name == "oracle"
            seen.append((Path(task_dir).name, attempt, correction_rounds))
            line = '    logger.debug("x")' if oracle else '    print("x")'
            folder = self.root / "trials" / f"{len(seen):02d}"
            (folder / "agent").mkdir(parents=True)
            receipt = {"final": {"diff": new_file_diff("src/flask/app.py", [line])}}
            (folder / "agent" / corrections.RECEIPT).write_text(json.dumps(receipt))
            return {"trial": str(folder), "failure_kind": None, "generation_cost_usd": 0.5}

        return study, trial, seen

    def test_qualify_runs_plan_and_writes_qualified_conventions(self):
        study, trial, seen = self.qualification_study((LOG_1, DBG_1))
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            target = asyncio.run(
                corrections.qualify(study.path, meter=study.meter, run_trial=trial)
            )
        self.assertEqual(
            [(name, rounds) for name, _, rounds in seen],
            [("no-loom", 0)] * 5 + [("oracle", 0)] * 3,
        )
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "qualification: dropped DBG-1 (default_behaviour)",
                "replacement pairs qualified: 0",
                'stale-rule corrections will read "not measured"',
            ],
        )
        oracle = (study.output / "tasks" / TASKS[0] / "oracle" / "instruction.md").read_text()
        self.assertIn("Follow these project conventions:\n- " + LOG_1["text"], oracle)
        record = json.loads(target.read_text())
        self.assertEqual(
            (record["kept"], record["dropped"]), (["LOG-1"], {"DBG-1": "default_behaviour"})
        )
        series = json.loads((study.output / corrections.QUALIFIED_CONVENTIONS).read_text())
        self.assertEqual([c["id"] for c in series["conventions"]], ["LOG-1"])
        rows = [r for r in study.journal() if r["kind"] == "qualification"]
        self.assertEqual([r["state"] for r in rows], ["completed"] * 8)

    def test_qualify_prints_why_each_dropped_before_refusing_an_empty_series(self):
        study, trial, _ = self.qualification_study((DBG_1,))
        stdout = io.StringIO()
        with (
            redirect_stdout(stdout),
            self.assertRaisesRegex(corrections.Refused, "no convention qualified"),
        ):
            asyncio.run(corrections.qualify(study.path, meter=study.meter, run_trial=trial))
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "qualification: dropped DBG-1 (default_behaviour)",
                "replacement pairs qualified: 0",
                'stale-rule corrections will read "not measured"',
            ],
        )

    def test_qualification_lines_name_the_surviving_pairs(self):
        record = {
            "dropped": {"VER-1": "oracle_unexercised", "VER-2": "partner_dropped"},
            "replacement_pairs_qualified": [["ERR-1", "ERR-2"]],
        }
        self.assertEqual(
            corrections.qualification_lines(record),
            [
                "qualification: dropped VER-1 (oracle_unexercised)",
                "qualification: dropped VER-2 (partner_dropped)",
                "replacement pairs qualified: 1 (ERR-1→ERR-2)",
            ],
        )

    def test_series_reads_only_qualified_conventions(self):
        # DBG-1 was dropped: the series agents' file leaves it out, so its violation
        # draws no correction round; qualification still reads the whole file.
        study = Study(
            self.root, conventions=(LOG_1, ERR_1, ERR_2, DBG_1), kept=("LOG-1", "ERR-1", "ERR-2")
        )
        path = corrections.write_qualified_conventions(study.protocol)
        kept = corrections.load_conventions(path)
        self.assertEqual([c.id for c in kept], ["LOG-1", "ERR-1", "ERR-2"])
        self.assertEqual(corrections.replacement_pairs(kept), (("ERR-1", "ERR-2"),))
        series_slot = study.protocol["schedule"][1]  # session-memory, task 1
        config = corrections.job_config(study.protocol, series_slot, "job")
        [agent] = config["agents"]
        self.assertEqual(agent["import_path"], corrections.AGENT)
        self.assertEqual(agent["model_name"], corrections.SOLVER_MODEL)
        self.assertEqual(agent["kwargs"]["conventions_path"], str(path))
        self.assertTrue(agent["kwargs"]["plugin"])
        self.assertNotIn("append_system_prompt", agent["kwargs"])
        self.assertEqual(agent["env"]["LOOM_NAMESPACE"], "corr-flask-session-memory-r0-abcdef01")
        self.assertEqual(
            config["tasks"], [{"path": study.protocol["task_dirs"][TASKS[0]]["session-memory"]}]
        )
        qualification = {
            "kind": "qualification",
            "arm": "no-loom",
            "mode": "baseline",
            "task_id": TASKS[0],
            "session_index": 1,
            "plugin": False,
            "order": None,
            "repeat": None,
        }
        config = corrections.job_config(
            study.protocol, qualification, "q", task_dir="/oracle", correction_rounds=0
        )
        [agent] = config["agents"]
        self.assertEqual(agent["kwargs"]["conventions_path"], str(study.conventions))
        self.assertEqual(agent["kwargs"]["correction_rounds"], 0)
        self.assertNotIn("LOOM_NAMESPACE", agent["env"])
        self.assertEqual(config["tasks"], [{"path": "/oracle"}])
        # Nothing qualified: the series would correct nothing, so the launch stops here.
        (study.output / corrections.QUALIFIED).write_text(json.dumps({"kept": []}))
        with self.assertRaisesRegex(corrections.Refused, "no convention qualified"):
            corrections.write_qualified_conventions(study.protocol)


class ProbeLoom:
    """The Loom calls of the capture preflight."""

    org = "corr-abcdef01"

    def __init__(self, status="done", readable=True):
        self.status, self.readable = status, readable

    def register(self, namespace, *, recording):
        self.registered = (namespace, recording)

    def mint(self, name, roles, subject=None):
        return "token-" + name

    def call(self, operation, body, token):
        if operation == "memory.set_from_messages":
            self.session = body["session_id"]
            return {"queue_id": "q1"}
        if operation == "memory.extraction_status":
            return {"batches": [{"queue_id": "q1", "status": self.status, "last_error": "boom"}]}
        if operation == "conversation.search":
            hit = {"thread_id": body["thread_id"], "ref": f"session:{body['thread_id']}#1"}
            return {"hits": [hit] if self.readable else []}
        raise AssertionError(operation)


class Prepare(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def preflight(self, loom, *, billed=True):
        def loader(protocol, binding):
            row = {
                "subject": "",
                "operation": "worker.extraction_queue",
                "kind": "worker",
                "session_id": binding["session_ids"][0],
            }
            return {"events": [row] if billed else []}

        clock = itertools.count(0, 10)
        return corrections.capture_preflight(
            loom,
            {"run_id": "abcdef0123456789"},
            loader=loader,
            sleep=lambda _: None,
            clock=lambda: next(clock),
        )

    def test_capture_preflight_refuses_unreplayed_batch(self):
        with self.assertRaisesRegex(corrections.Refused, "the deferred batch never ran"):
            self.preflight(ProbeLoom(status="pending"))
        with self.assertRaisesRegex(corrections.Refused, "the deferred batch failed: boom"):
            self.preflight(ProbeLoom(status="failed"))
        loom = ProbeLoom()
        receipt = self.preflight(loom)
        self.assertEqual(loom.registered, ("corr-probe-abcdef01", False))
        self.assertEqual((receipt["queue_id"], receipt["billed_rows"]), ("q1", 1))
        self.assertEqual(receipt["session_id"], loom.session)

    def test_capture_preflight_refuses_unbilled_replay(self):
        with self.assertRaisesRegex(corrections.Refused, "writes no cost events"):
            self.preflight(ProbeLoom(), billed=False)
        with self.assertRaisesRegex(corrections.Refused, "cannot read the evidence turn"):
            self.preflight(ProbeLoom(readable=False))

    def test_controller_retries_reads(self):
        calls = []

        class Runtime:
            def __init__(self, failures):
                self.failures = failures

            def _api(self, operation, body, token, *, phase):
                calls.append(operation)
                if self.failures:
                    self.failures -= 1
                    raise OSError("connection reset")
                return {"response": {"ok": True}}

        pauses = []
        controller = corrections.Controller(Runtime(2), "corr-abcdef01")
        self.assertEqual(
            controller.call("memory.list", {"namespace": "n"}, "t", pause=pauses.append),
            {"ok": True},
        )
        self.assertEqual((len(calls), pauses), (3, [2, 4]))
        controller = corrections.Controller(Runtime(3), "corr-abcdef01")
        with self.assertRaises(OSError):
            controller.call("conversation.list", {"namespace": "n"}, "t", pause=pauses.append)
        calls.clear()
        controller = corrections.Controller(Runtime(1), "corr-abcdef01")
        with self.assertRaises(OSError):
            controller.call("namespace.register", {"namespace": "n"}, "t", pause=pauses.append)
        self.assertEqual(calls, ["namespace.register"])  # a write is never repeated

    def prepare(self, first_line, controller_for):
        """`prepare` over a staged demo study, with the image builds stubbed."""
        write_profile(self.root, "demo")
        study_plan = self.root / "study-protocol.json"
        study_plan.write_text(
            json.dumps(
                {
                    "loom_url": "http://loom:7777",
                    "server_container": "server",
                    "sandbox_policy": {"path": str(self.root / "policy.yaml")},
                    "harbor_images": {
                        task: {"agent": {"baseline": "sha256:" + "n" * 64}} for task in TASKS
                    },
                }
            )
        )
        task_dirs = {}
        for task in TASKS:
            folder = self.root / "staged" / task / "no-loom"
            folder.mkdir(parents=True)
            (folder / "instruction.md").write_text(first_line(task) + "\nDetails.\n")
            task_dirs[task] = {"no-loom": str(folder)}
        (self.root / "out").mkdir(mode=0o700)
        image = {"image": "sha256:" + "p" * 64, "node_version": "v20.11.1"}
        with mock.patch.multiple(
            corrections,
            check_models=mock.DEFAULT,
            check_base_order=mock.DEFAULT,
            gold_added=mock.Mock(return_value={}),
            build_plugin_image=mock.Mock(return_value=image),
            stage_tasks=mock.Mock(return_value=task_dirs),
            capture_preflight=mock.Mock(return_value={"replayed": True}),
        ):
            return corrections.prepare(
                study_plan,
                self.root / "out/corrections",
                launch={
                    "evaluation": "demo",
                    "output_root": str(self.root / "out"),
                    "repeats": 1,
                    "max_spend_usd": "300",
                },
                source_root=self.root,
                controller_for=controller_for,
                build_owned_image=None,
            )

    def test_prepare_leaves_study_folder_readable_to_the_launching_user(self):
        # The controller runs as root, and the host launcher reads
        # corrections/qualified-conventions.json before a relaunch.
        umask = os.umask(0o077)
        try:
            path = self.prepare(lambda task: "Fix it.", lambda protocol: None)
        finally:
            os.umask(umask)
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o755)

    def test_prepare_refuses_prompt_the_recorder_drops(self):
        def no_preflight(protocol):
            raise AssertionError("the capture preflight ran")

        with self.assertRaises(corrections.Refused) as caught:
            self.prepare(
                lambda task: "<issue>" if task == TASKS[2] else "Fix the blueprint name check.",
                no_preflight,
            )
        self.assertEqual(
            str(caught.exception),
            f"prepare: task {TASKS[2]}: the conversation recorder drops a prompt that starts "
            'with "<"; reword its first line',
        )
        self.assertFalse((self.root / "out/corrections/protocol.json").exists())

    def test_stage_tasks_builds_one_task_per_arm(self):
        slot = self.root / "study/tasks/slot-00"
        slot.mkdir(parents=True)
        no_loom_image = "sha256:" + "n" * 64
        (slot / "task.toml").write_text(
            '[agent]\nuser = "agent"\nnetwork_mode = "no-network"\n\n'
            f'[environment]\ndocker_image = "{no_loom_image}"\n'
        )
        (slot / "instruction.md").write_text("Fix it.\n")
        study_plan = {
            "output_root": str(self.root / "study"),
            "schedule": [{"order": 0, "task_id": TASKS[0], "mode": "baseline"}],
            "harbor_images": {TASKS[0]: {"agent": {"baseline": no_loom_image}}},
        }
        plugin_image = "sha256:" + "p" * 64
        dirs = corrections.stage_tasks(
            study_plan,
            self.root / "out",
            {TASKS[0]: {"image": plugin_image, "node_version": "v20.11.1"}},
            {"tasks": {TASKS[0]: {}}, "loom_url": "http://loom:7777"},
        )
        self.assertEqual(set(dirs[TASKS[0]]), set(STUDY_ARMS))
        no_loom = (Path(dirs[TASKS[0]]["no-loom"]) / "task.toml").read_text()
        self.assertEqual(no_loom, (slot / "task.toml").read_text())
        for arm in report.LOOM_ARMS:
            toml = (Path(dirs[TASKS[0]][arm]) / "task.toml").read_text()
            self.assertIn('network_mode = "allowlist"\nallowed_hosts = ["loom"]', toml)
            self.assertIn(json.dumps(plugin_image), toml)
            self.assertNotIn(no_loom_image, toml)

    def test_build_plugin_image_adds_node_and_plugin(self):
        from examples.software_factory.harbor import study

        plugin = self.root / "source/integrations/claude-code-plugin"
        (plugin / "hooks").mkdir(parents=True)
        (plugin / "hooks/session.mjs").write_text("export {}\n")
        (plugin / "tests").mkdir()
        (plugin / "tests/session.test.mjs").write_text("export {}\n")
        built = "sha256:" + "b" * 64
        with (
            mock.patch.object(study, "_inspect_image", return_value={"RepoTags": ["noloom:1"]}),
            mock.patch.object(study, "_build_runtime", return_value=built) as build,
            mock.patch.object(corrections, "node_version", return_value="v18.19.1"),
        ):
            image = corrections.build_plugin_image(
                self.root / "out", TASKS[0], "sha256:n", self.root / "source", None
            )
        self.assertEqual(image, {"image": built, "node_version": "v18.19.1"})
        folder = build.call_args.args[0]
        dockerfile = (folder / "Dockerfile").read_text()
        self.assertTrue(dockerfile.startswith("FROM noloom:1\nUSER root\n"))
        self.assertIn("COPY loom-plugin /opt/loom-src/integrations/claude-code-plugin", dockerfile)
        self.assertTrue((folder / "loom-plugin/hooks/session.mjs").is_file())
        self.assertFalse((folder / "loom-plugin/tests").exists())
        with (
            mock.patch.object(study, "_inspect_image", return_value={"RepoTags": ["noloom:1"]}),
            mock.patch.object(study, "_build_runtime", return_value=built),
            mock.patch.object(corrections, "node_version", return_value="v16.20.2"),
            self.assertRaisesRegex(
                corrections.Refused, "has node v16.20.2; the plugin needs Node 18"
            ),
        ):
            corrections.build_plugin_image(
                self.root / "out", TASKS[1], "sha256:n", self.root / "source", None
            )
