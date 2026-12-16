"""Primary and pilot selection preserve frozen issue, history and grading inputs."""

import json
import tempfile
import unittest
from pathlib import Path

from examples.software_factory.harbor.arms import PRIMARY
from examples.software_factory.harbor.live_support import schedule
from examples.software_factory.harbor.pilot import select, select_primary
from examples.software_factory.harbor.source import sha


class PilotSelection(unittest.TestCase):
    def test_selection_copies_public_inputs_without_rewriting_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "historical.json"
            controls = root / "reference.json"
            public = [{"task_id": task, "problem": "Frozen issue " + task} for task in ("a", "b")]
            reference = [
                {"instance_id": task, "patch": "Frozen patch " + task} for task in ("a", "b")
            ]
            manifest.write_text(json.dumps({"tasks": public}))
            controls.write_text(json.dumps(reference))
            hashes = {str(path): sha(path) for path in (manifest, controls)}
            prepared = {
                "tasks": {task: {"base_commit": task * 40} for task in ("a", "b")},
                "memory_histories": {task: {"fixture_sha256": task * 64} for task in ("a", "b")},
                "schedule": schedule(["a", "b"], seed=741),
                "historical_manifest": str(manifest),
                "reference_controls_file": str(controls),
                "public_inputs": hashes,
            }
            selected = select(prepared, "b", root / "pilot")
            self.assertEqual(set(selected["tasks"]), {"b"})
            self.assertEqual(selected["tasks"]["b"], prepared["tasks"]["b"])
            self.assertEqual(selected["memory_histories"], {"b": prepared["memory_histories"]["b"]})
            self.assertEqual(
                json.loads(Path(selected["historical_manifest"]).read_text()),
                {"tasks": [public[1]]},
            )
            self.assertEqual(
                json.loads(Path(selected["reference_controls_file"]).read_text()), [reference[1]]
            )
            self.assertEqual(hashes, {str(path): sha(path) for path in (manifest, controls)})
            self.assertEqual(len(prepared["schedule"]), 30)
            self.assertEqual(len(selected["schedule"]), 5)
            repeated = select(prepared, "b", root / "repeated", repeats=3)["schedule"]
            self.assertEqual(
                [(row["repeat"], row["arm"]) for row in repeated],
                [(repeat, arm) for repeat in range(3) for arm in PRIMARY],
            )
            for path, digest in selected["public_inputs"].items():
                self.assertEqual(sha(Path(path)), digest)

    def test_unknown_task_refuses_before_creating_selection(self):
        prepared = {"tasks": {"a": {}}, "schedule": schedule(["a"], seed=741)}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "pilot"
            with self.assertRaisesRegex(ValueError, "frozen evaluation"):
                select(prepared, "b", output)
            self.assertFalse(output.exists())

    def test_primary_tasks_keep_the_schedule_they_would_have_alone(self):
        tasks = ("a", "b", "c", "d")
        families = dict.fromkeys(tasks, "historical-issue")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "historical.json"
            controls = root / "reference.json"
            manifest.write_text(json.dumps({"tasks": [{"task_id": task} for task in tasks]}))
            controls.write_text(json.dumps([{"instance_id": task} for task in tasks]))
            prepared = {
                "tasks": {task: {"scenario_family": families[task]} for task in tasks},
                "memory_histories": {task: {"fixture_sha256": task * 64} for task in tasks},
                "schedule": schedule(list(tasks), seed=741, task_families=families),
                "historical_manifest": str(manifest),
                "reference_controls_file": str(controls),
                "public_inputs": {str(path): sha(path) for path in (manifest, controls)},
            }
            selected = select_primary(prepared, ["d", "b"], root / "primary", seed=741)
            self.assertEqual(list(selected["tasks"]), ["b", "d"])
            self.assertEqual(
                selected["schedule"],
                schedule(
                    ["b", "d"], seed=741, task_families={"b": families["b"], "d": families["d"]}
                ),
            )
            self.assertEqual(list(selected["memory_histories"]), ["b", "d"])
            self.assertEqual(
                json.loads(Path(selected["historical_manifest"]).read_text()),
                {"tasks": [{"task_id": "b"}, {"task_id": "d"}]},
            )
            self.assertEqual(
                json.loads(Path(selected["reference_controls_file"]).read_text()),
                [{"instance_id": "b"}, {"instance_id": "d"}],
            )
            for path, digest in selected["public_inputs"].items():
                self.assertEqual(sha(Path(path)), digest)
            output = root / "unknown"
            with self.assertRaisesRegex(ValueError, "frozen evaluation"):
                select_primary(prepared, ["a", "z"], output, seed=741)
            self.assertFalse(output.exists())
