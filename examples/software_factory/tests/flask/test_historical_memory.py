"""Historical knowledge is independently dated and cannot encode the observed failing test."""

import copy
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import call, patch

from examples.software_factory.evals.flask.memory import historical
from examples.software_factory.factory.model import digest


class HistoricalCorpus(unittest.TestCase):
    def setUp(self):
        self.catalog = json.loads(historical.CATALOG.read_text())
        self.cases = json.loads(historical.CASES.read_text())["cases"]
        self.paths = {path for row in self.catalog["records"] for path in row["files"]}

    def test_same_dated_corpus_is_eligible_for_each_unchanged_historical_task(self):
        self.assertEqual(len(self.cases), 8)
        self.assertEqual(len(self.catalog["records"]), 30)
        self.assertEqual(sum(bool(row["files"]) for row in self.catalog["records"]), 14)
        for case in self.cases:
            historical.validate_catalog(self.catalog, case, self.paths)

    def test_materialization_seeds_only_the_task_base(self):
        tasks = [
            {"task_id": case["case_id"], "base_commit": case["base_commit"]} for case in self.cases
        ]
        files = {path: "Synthetic public source" for path in sorted(self.paths)}
        with TemporaryDirectory() as directory:
            assets = Path(directory)
            (assets / "assets.json").write_text(json.dumps({"source_git": str(assets)}))
            (assets / "historical.json").write_text(json.dumps({"tasks": tasks}))
            with (
                patch.object(historical, "git", return_value=b"false"),
                patch.object(
                    historical,
                    "FrozenSource",
                    side_effect=lambda mirror, commit: SimpleNamespace(
                        mirror=mirror, commit=commit
                    ),
                ) as frozen,
                patch.object(historical, "source_files", return_value=files) as exported,
                patch.object(historical, "verify_sources", return_value={}),
            ):
                result = historical.materialize_cases(assets, assets / "output")
            self.assertEqual(
                frozen.call_args_list,
                [call(assets, task["base_commit"]) for task in tasks],
            )
            roots = json.loads(historical.LOCK.read_text())["source_roots"]
            self.assertEqual(
                exported.call_args_list,
                [call(assets, task["base_commit"], roots) for task in tasks],
            )
            for task in tasks:
                path = Path(result["fixtures"][task["task_id"]]["fixture_file"])
                fixture = json.loads(path.read_text())
                self.assertEqual(fixture["kind"], "historical-snapshot")
                self.assertEqual(fixture["revisions"], {"B": {"commit": task["base_commit"]}})
                self.assertEqual(fixture["source_sha256"], {"B": digest(files)})
                writes = fixture["history_events"]
                self.assertEqual(len(writes), 30)
                self.assertEqual(sum(bool(write["files"]) for write in writes), 14)
                self.assertTrue(
                    all(
                        write["operation"] == "set" and write["revision"] == "B" for write in writes
                    )
                )
                self.assertEqual(
                    {write["key"]: write["value"] for write in writes},
                    fixture["public_documents"],
                )

    def test_observed_failure_and_target_solutions_are_not_memory_content(self):
        text = json.dumps([row["value"] for row in self.catalog["records"]])
        for forbidden in (
            "ValueError",
            "AssertionError",
            "test_route_decorator_custom_endpoint_with_dots",
            "51 of 52",
            "6/9",
            "9/9",
            "hidden test",
            "raise ",
        ):
            self.assertNotIn(forbidden, text)

    def test_later_edits_target_discussions_and_unscoped_paths_refuse(self):
        mutations = [
            lambda d: d["sources"]["pr-2450"].update(last_edited_at="2025-01-01T00:00:00Z"),
            lambda d: d["sources"]["pr-2450"].update(
                number=self.cases[0]["excluded_source_numbers"][0]
            ),
            lambda d: d["records"][0].update(files=["tests/private.py"]),
            lambda d: d["records"][0].update(source_ids=["unverified"]),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                corpus = copy.deepcopy(self.catalog)
                mutate(corpus)
                with self.assertRaises(PermissionError):
                    historical.validate_catalog(corpus, self.cases[0], self.paths)
