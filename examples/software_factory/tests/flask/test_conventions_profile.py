"""The flask profile's conventions file and its eight-task series (README "Conventions").

What needs the reference patches (each pair's rules applicable on their side of the
switch, no reference line satisfying both rules) is checked by `corrections plan
--dataset`, which reads the pinned dataset; these checks need only the checkout.
"""

import json
import unittest
from pathlib import Path

from examples.software_factory.harbor import conventions
from examples.software_factory.harbor.arms import SERIES_TASKS
from examples.software_factory.harbor.corrections import profile_tasks

ROOT = Path(__file__).resolve().parents[4]
PROFILE = ROOT / "examples/software_factory/evals/flask"


class FlaskConventions(unittest.TestCase):
    def setUp(self):
        path = PROFILE / "conventions.json"
        self.entries = {entry["id"]: entry for entry in json.loads(path.read_text())["conventions"]}
        self.conventions = conventions.load(path)
        self.by_id = {c.id: c for c in self.conventions}

    def test_two_replacement_pairs_among_four_to_six_conventions(self):
        self.assertIn(len(self.conventions), range(4, 7))
        self.assertEqual(
            conventions.replacement_pairs(self.conventions),
            (("ERR-1", "ERR-2"), ("VER-1", "VER-2")),
        )

    def test_each_convention_names_the_flask_line_it_rejects(self):
        for cid, entry in self.entries.items():
            check = self.by_id[cid].check
            with self.subTest(cid):
                self.assertTrue(entry["not_default"].strip())
                self.assertTrue(check.when.search(entry["default_line"]))
                self.assertFalse(check.pattern.search(entry["default_line"]))
                # The correction turn sends the text verbatim and a recording arm serves
                # it back; a marker that misses it would count nothing as delivered.
                self.assertTrue(self.by_id[cid].marker.search(entry["text"]))

    def test_each_marker_tells_the_sides_of_its_pair_apart(self):
        for old, new in conventions.replacement_pairs(self.conventions):
            with self.subTest(pair=(old, new)):
                self.assertFalse(self.by_id[old].marker.search(self.entries[new]["text"]))
                self.assertFalse(self.by_id[new].marker.search(self.entries[old]["text"]))

    def test_a_third_form_satisfies_neither_side_of_a_pair(self):
        for old, new in conventions.replacement_pairs(self.conventions):
            for line in {self.entries[old]["default_line"], self.entries[new]["default_line"]}:
                with self.subTest(pair=(old, new), line=line):
                    self.assertFalse(self.by_id[old].check.pattern.search(line))
                    self.assertFalse(self.by_id[new].check.pattern.search(line))

    def test_each_switch_leaves_tasks_after_it(self):
        for _, new in conventions.replacement_pairs(self.conventions):
            self.assertLess(self.by_id[new].from_task, SERIES_TASKS)


class FlaskSeries(unittest.TestCase):
    def test_eight_tasks_each_with_a_historical_case_at_its_base(self):
        tasks = profile_tasks(ROOT, "flask")
        self.assertEqual(len(tasks), SERIES_TASKS)
        cases = json.loads((PROFILE / "memory/historical_cases.json").read_text())["cases"]
        self.assertEqual(
            [(case["case_id"], case["base_commit"]) for case in cases],
            [(task["task_id"], task["base_commit"]) for task in tasks],
        )


if __name__ == "__main__":
    unittest.main()
