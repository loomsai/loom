"""Check graph scopes and bounded transport between the workflow jobs."""

import contextlib
import copy
import io
import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CONVERTER_PATH = Path(__file__).with_name("rust-dependency-snapshot.py")
CONVERTER = runpy.run_path(str(CONVERTER_PATH))
LIMIT = CONVERTER["MAX_SNAPSHOT_BYTES"]


def metadata():
    edges = {"root": [("runtime", None), ("dev", "dev")], "runtime": [("leaf", None)]}
    names = ["root", "runtime", "leaf", "dev"]
    return {
        "packages": [
            {"id": name, "name": name, "version": "1.0.0", "source": CONVERTER["CRATES_IO"]}
            for name in names
        ],
        "resolve": {
            "root": "root",
            "nodes": [
                {
                    "id": name,
                    "deps": [
                        {"pkg": target, "dep_kinds": [{"kind": kind}]}
                        for target, kind in edges.get(name, [])
                    ],
                }
                for name in names
            ],
        },
    }


def consume(payload, directory):
    workflow = Path(".github/workflows/rust-dependency-graph.yml").read_text()
    start = workflow.index("          import json\n")
    end = workflow.index("          PYTHON", start)
    code = "\n".join(line[10:] for line in workflow[start:end].splitlines()) + "\n"
    script = Path(directory, "consumer.py")
    script.write_text(code)
    env = {
        "SNAPSHOT_JSON": payload,
        "GITHUB_SHA": "a" * 40,
        "GITHUB_RUN_ID": "123",
        "RUNNER_TEMP": directory,
    }
    with patch.dict(os.environ, env):
        runpy.run_path(str(script))


class SnapshotTests(unittest.TestCase):
    def test_runtime_closure_and_development_scope(self):
        resolved = CONVERTER["resolved_dependencies"](metadata())
        runtime = resolved["pkg:cargo/runtime@1.0.0"]
        self.assertEqual((runtime["relationship"], runtime["scope"]), ("direct", "runtime"))
        leaf = resolved["pkg:cargo/leaf@1.0.0"]
        self.assertEqual((leaf["relationship"], leaf["scope"]), ("indirect", "runtime"))
        self.assertEqual(resolved["pkg:cargo/dev@1.0.0"]["scope"], "development")
        self.assertEqual(runtime["dependencies"], ["pkg:cargo/leaf@1.0.0"])

    def test_rejects_an_unexpected_registry(self):
        graph = metadata()
        graph["packages"][1]["source"] = "git+https://example.com/unexpected"
        with self.assertRaises(ValueError):
            CONVERTER["resolved_dependencies"](graph)

    def test_rejects_missing_graph_nodes(self):
        graph = metadata()
        graph["resolve"]["nodes"].pop()
        with self.assertRaises(ValueError):
            CONVERTER["resolved_dependencies"](graph)

    def test_size_bound_accepts_the_limit_and_rejects_one_more_byte(self):
        payload = {"value": ""}
        empty_size = len(CONVERTER["snapshot_output"](payload)) - len("snapshot=\n")
        payload["value"] = "a" * (LIMIT - empty_size)
        self.assertEqual(len(CONVERTER["snapshot_output"](payload)), LIMIT + len("snapshot=\n"))
        payload["value"] += "a"
        with self.assertRaises(ValueError):
            CONVERTER["snapshot_output"](payload)

    def test_output_is_one_ascii_line_and_preserves_data(self):
        snapshot = {"value": "\nother=1\r$(false) ' \" \u2603"}
        output = CONVERTER["snapshot_output"](snapshot)
        self.assertTrue(output.isascii())
        self.assertEqual(len(output.splitlines()), 1)
        self.assertEqual(json.loads(output.removeprefix("snapshot=")), snapshot)

    def test_producer_to_actual_consumer(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "metadata.json")
            output = Path(directory, "output")
            source.write_text(json.dumps(metadata()))
            output.write_text("earlier=1\n")
            env = {
                "GITHUB_OUTPUT": str(output),
                "GITHUB_SHA": "a" * 40,
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_RUN_ID": "123",
                "CARGO_TOOLCHAIN": "1.84.1",
            }
            with patch.dict(os.environ, env), patch("sys.argv", [str(CONVERTER_PATH), str(source)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    CONVERTER["main"]()
            lines = output.read_text().splitlines()
            self.assertEqual(lines[0], "earlier=1")
            payload = lines[1].removeprefix("snapshot=")
            consume(payload, directory)
            self.assertEqual(
                json.loads(Path(directory, "rust-snapshot.json").read_text()), json.loads(payload)
            )

    def test_consumer_rejects_another_head_ref_or_run(self):
        snapshot = {"sha": "a" * 40, "ref": "refs/heads/main", "job": {"id": "123"}}
        for field in ["sha", "ref", "job"]:
            invalid = copy.deepcopy(snapshot)
            invalid[field] = {"id": "other"} if field == "job" else "other"
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(ValueError):
                    consume(json.dumps(invalid), directory)
                self.assertFalse(Path(directory, "rust-snapshot.json").exists())

    def test_consumer_rejects_empty_oversized_or_non_ascii_payload(self):
        for payload in ["", "a" * (LIMIT + 1), "\u2603"]:
            with self.subTest(length=len(payload)), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(ValueError):
                    consume(payload, directory)
                self.assertFalse(Path(directory, "rust-snapshot.json").exists())


if __name__ == "__main__":
    unittest.main()
