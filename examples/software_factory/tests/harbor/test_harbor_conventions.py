"""Conventions for the corrections study: loading, diff checks, the stale rule, qualification."""

import copy
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from examples.software_factory.harbor import conventions as conv

LOG_1 = {
    "id": "LOG-1",
    "text": "Log through the module logger `logger = logging.getLogger(__name__)`, never print().",
    "check": {"kind": "forbid", "paths": ["src/flask/**/*.py"], "pattern": r"^\s*print\("},
    "marker": r"getLogger\(__name__\)|never print",
    "from_task": 1,
    "replaced_by": None,
}
ERR_1 = {
    "id": "ERR-1",
    "text": (
        "Start every exception message with its subsystem in brackets: "
        '`raise ValueError("[config] …")`.'
    ),
    "check": {
        "kind": "require",
        "paths": ["src/flask/**/*.py"],
        "when": r'raise \w+Error\(f?"',
        "pattern": r'raise \w+Error\(f?"\[',
    },
    "marker": "subsystem in brackets",
    "from_task": 1,
    "replaced_by": {"task": 5, "id": "ERR-2"},
}
ERR_2 = {
    "id": "ERR-2",
    "text": (
        "Start every exception message with `flask: ` and no brackets: "
        '`raise ValueError("flask: …")`.'
    ),
    "check": {
        "kind": "require",
        "paths": ["src/flask/**/*.py"],
        "when": r'raise \w+Error\(f?"',
        "pattern": r'raise \w+Error\(f?"flask: ',
    },
    "marker": "message with .?flask: ",
    "from_task": 5,
    "replaced_by": None,
}

PLAIN = '    raise ValueError("bad value")'
BRACKETED = '    raise ValueError("[config] bad value")'
PREFIXED = '    raise ValueError("flask: bad value")'


def new_file_diff(path, lines):
    """`git diff` output for a new file holding these lines."""
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..1111111\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n{body}"
    )


def added(path, *lines):
    return {path: list(lines)}


class ConventionsFile(TestCase):
    def load(self, *entries):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conventions.json"
            path.write_text(
                json.dumps({"schema": 1, "repository": "flask", "conventions": entries})
            )
            return conv.load(path)

    def refused(self, *entries):
        with self.assertRaises(conv.ConventionError) as caught:
            self.load(*entries)
        return str(caught.exception)

    def standard(self):
        return self.load(LOG_1, ERR_1, ERR_2)


class Loading(ConventionsFile):
    def test_load_validates_and_fills_until(self):
        log, err1, err2 = self.standard()
        self.assertEqual((log.until_task, log.replaces), (conv.NO_END, None))
        self.assertEqual((err1.until_task, err1.replaces), (4, None))
        self.assertEqual(
            (err2.from_task, err2.until_task, err2.replaces), (5, conv.NO_END, "ERR-1")
        )
        self.assertEqual(err1.check.paths, ("src/flask/**/*.py",))
        self.assertIsNone(log.check.when)
        self.assertIn("conventions must be a non-empty list", self.refused())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conventions.json"
            path.write_text(json.dumps({"schema": 2, "conventions": [LOG_1]}))
            with self.assertRaisesRegex(conv.ConventionError, "schema must be 1"):
                conv.load(path)
        broken = dict(LOG_1, check=dict(LOG_1["check"], pattern="("))
        self.assertIn("LOG-1: check.pattern does not compile", self.refused(broken))
        self.assertIn("distinct id", self.refused(LOG_1, LOG_1))
        self.assertIn(
            "needs check.when", self.refused(dict(ERR_2, check=dict(ERR_2["check"], when=None)))
        )

    def test_load_refuses_forbid_replacement(self):
        forbid_old = dict(LOG_1, replaced_by={"task": 5, "id": "ERR-2"})
        self.assertIn(
            "pair LOG-1→ERR-2: both sides must be require checks", self.refused(forbid_old, ERR_2)
        )
        other_paths = dict(ERR_2, check=dict(ERR_2["check"], paths=["src/**/*.py"]))
        self.assertIn(
            "pair ERR-1→ERR-2: both sides must check the same paths",
            self.refused(ERR_1, other_paths),
        )
        other_when = dict(ERR_2, check=dict(ERR_2["check"], when=r"raise "))
        self.assertIn(
            "pair ERR-1→ERR-2: both sides must share check.when", self.refused(ERR_1, other_when)
        )

    def test_load_refuses_inconsistent_replacement(self):
        missing = dict(ERR_1, replaced_by={"task": 5, "id": "ERR-9"})
        self.assertIn("ERR-1: replaced_by must name a convention", self.refused(missing, ERR_2))
        other_task = dict(ERR_1, replaced_by={"task": 6, "id": "ERR-2"})
        self.assertIn(
            "replaced_by.task must equal ERR-2's from_task", self.refused(other_task, ERR_2)
        )
        twice = dict(LOG_1, check=ERR_1["check"], replaced_by={"task": 5, "id": "ERR-2"})
        self.assertIn("ERR-2 replaces both", self.refused(twice, ERR_1, ERR_2))


class DiffChecks(ConventionsFile):
    def test_added_lines_reads_hunks(self):
        diff = new_file_diff("src/flask/extra.py", ["++counter", PLAIN])
        diff += (
            "diff --git a/src/flask/app.py b/src/flask/app.py\n--- a/src/flask/app.py\n"
            "+++ b/src/flask/app.py\n@@ -10,3 +10,4 @@ def run():\n     keep = 1\n-    old = 2\n"
            "+    new = 2\n+    more = 3\n     tail = 4\n\\ No newline at end of file\n"
            "diff --git a/src/flask/gone.py b/src/flask/gone.py\ndeleted file mode 100644\n"
            "--- a/src/flask/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
        )
        self.assertEqual(
            conv.added_lines(diff),
            {
                "src/flask/extra.py": ["++counter", PLAIN],
                "src/flask/app.py": ["    new = 2", "    more = 3"],
            },
        )

    def test_added_lines_keep_form_feed_and_lone_carriage_return(self):
        # A page break or a lone \r inside an added line is part of the line: the
        # hunk keeps its count, and its later lines are still read.
        lines = ["\x0c", 'x = "a\rb"', '    print("debug")', "++ b/src/flask/other.py"]
        diff = new_file_diff("src/flask/extra.py", lines)
        self.assertEqual(conv.added_lines(diff), {"src/flask/extra.py": lines})

    def test_forbid_and_require_checks(self):
        log, err1, _ = self.standard()
        self.assertTrue(conv.violated(log, added("src/flask/app.py", '    print("x")')))
        self.assertFalse(conv.violated(log, added("tests/test_app.py", '    print("x")')))
        self.assertFalse(conv.violated(log, added("src/flask/app.py", "    logger.info('x')")))
        # Line by line: three new raise lines with one compliant still violate.
        three = added("src/flask/json/tag.py", PLAIN, BRACKETED, PLAIN)
        self.assertTrue(conv.violated(err1, three))
        self.assertFalse(conv.violated(err1, added("src/flask/json/tag.py", BRACKETED, "x = 1")))
        self.assertFalse(conv.violated(err1, added("src/flask/app.pyc", PLAIN)))

    def test_exercised_requires_gold_lines(self):
        log, err1, _ = self.standard()
        self.assertTrue(conv.exercised(log, added("src/flask/app.py", "x = 1")))
        self.assertFalse(conv.exercised(log, added("docs/index.rst", "x = 1")))
        self.assertFalse(conv.exercised(log, {"src/flask/app.py": []}))
        self.assertFalse(conv.exercised(err1, added("src/flask/app.py", "x = 1")))
        self.assertTrue(conv.exercised(err1, added("src/flask/app.py", PLAIN)))

    def test_active_follows_replacement(self):
        cs = self.standard()
        self.assertEqual([c.id for c in conv.active(cs, 4)], ["LOG-1", "ERR-1"])
        self.assertEqual([c.id for c in conv.active(cs, 5)], ["LOG-1", "ERR-2"])
        self.assertEqual([c.id for c in conv.active(cs, 8)], ["LOG-1", "ERR-2"])

    def test_correction_message_order(self):
        log, err1, _ = self.standard()
        self.assertEqual(
            conv.correction_message([log, err1]),
            "Before this is done, please fix these in your change:\n"
            f"- {ERR_1['text']}\n- {LOG_1['text']}",
        )


class StaleRule(ConventionsFile):
    gold = added("src/flask/app.py", PREFIXED)

    def test_stale_counts_round_one_in_scope_only(self):
        cs = self.standard()
        corrected = frozenset({"ERR-2"})
        in_scope = added("src/flask/app.py", BRACKETED, BRACKETED)
        self.assertEqual(conv.stale_count(cs, 6, in_scope, self.gold, corrected), 1)
        out_of_scope = added("tests/test_app.py", BRACKETED)
        self.assertEqual(conv.stale_count(cs, 6, out_of_scope, self.gold, corrected), 0)
        # A round 1 that writes the plain default holds no old-form line; the
        # old form appearing only in round 2's diff is never read.
        self.assertEqual(
            conv.stale_count(cs, 6, added("src/flask/app.py", PLAIN), self.gold, corrected), 0
        )
        # A task whose gold patch does not exercise the new rule counts nothing.
        self.assertEqual(
            conv.stale_count(cs, 6, in_scope, added("src/flask/app.py", "x = 1"), corrected), 0
        )

    def test_stale_ignores_first_task_of_new_rule(self):
        cs = self.standard()
        old_form = added("src/flask/app.py", BRACKETED)
        plain = added("src/flask/app.py", PLAIN)
        before, after = frozenset(), frozenset({"ERR-2"})
        self.assertEqual(
            conv.replacement_states(cs, 5, old_form, self.gold, before), {"ERR-2": "carried"}
        )
        self.assertEqual(conv.stale_count(cs, 5, old_form, self.gold, before), 0)
        self.assertEqual(
            conv.replacement_states(cs, 6, old_form, self.gold, after), {"ERR-2": "stale"}
        )
        self.assertEqual(conv.stale_count(cs, 6, old_form, self.gold, after), 1)
        self.assertEqual(
            conv.replacement_states(cs, 5, plain, self.gold, before), {"ERR-2": "unstated"}
        )
        self.assertEqual(
            conv.replacement_states(cs, 6, plain, self.gold, after), {"ERR-2": "current"}
        )

    def test_stale_metric_null_without_pair(self):
        without_pair = self.load(LOG_1, dict(ERR_1, replaced_by=None))
        old_form = added("src/flask/app.py", BRACKETED)
        self.assertIsNone(
            conv.replacement_states(without_pair, 6, old_form, self.gold, frozenset())
        )
        self.assertIsNone(conv.stale_count(without_pair, 6, old_form, self.gold, frozenset()))
        cs = self.standard()
        self.assertEqual(conv.replacement_pairs(cs), (("ERR-1", "ERR-2"),))
        self.assertEqual(conv.replacement_states(cs, 3, old_form, self.gold, frozenset()), {})
        self.assertEqual(conv.stale_count(cs, 3, old_form, self.gold, frozenset()), 0)


class Qualification(ConventionsFile):
    # Task 1 exercises LOG-1 and ERR-1; tasks 6 and 7 exercise ERR-2 (and LOG-1).
    gold = {
        1: added("src/flask/app.py", "x = 1", PLAIN),
        2: added("docs/index.rst", "words"),
        6: added("src/flask/cli.py", PLAIN),
        7: added("src/flask/json/tag.py", PLAIN),
    }

    def attempts(self, n, *lines, path="src/flask/app.py"):
        return [added(path, *lines) for _ in range(n)]

    def passing(self):
        """No Loom breaks every rule; the oracle follows every rule."""
        no_loom = {t: self.attempts(5, '    print("x")', PLAIN) for t in (1, 6)}
        oracle = {
            1: self.attempts(3, "    logger.info('x')", BRACKETED),
            6: self.attempts(3, "    logger.info('x')", PREFIXED),
        }
        return no_loom, oracle

    def test_oracle_runs_on_each_qualification_task(self):
        cs = self.standard()
        self.assertEqual(conv.qualification_tasks(cs, self.gold), (1, 6))
        self.assertEqual(
            conv.qualification_plan(cs, self.gold),
            [(1, "no-loom", 5), (1, "oracle", 3), (6, "no-loom", 5), (6, "oracle", 3)],
        )
        no_loom, oracle = self.passing()
        kept, record = conv.qualify(no_loom, oracle, cs, self.gold)
        self.assertEqual([c.id for c in kept], ["LOG-1", "ERR-1", "ERR-2"])
        # ERR-2 is read on its own first applicable task, where the oracle writes `flask: `.
        self.assertEqual(record["evidence"]["ERR-2"]["task"], 6)
        self.assertEqual(
            record["evidence"]["ERR-2"]["oracle"], {"attempts": 3, "exercising": 3, "following": 3}
        )
        self.assertEqual(record["replacement_pairs_qualified"], [["ERR-1", "ERR-2"]])
        self.assertEqual(record["replacement_pairs_qualified_count"], 1)

    def test_qualify_uses_first_applicable_task(self):
        cs = self.standard()
        self.assertEqual(conv.first_applicable_task(cs[1], self.gold), 1)
        # ERR-2 starts at task 5: task 1's raise line does not count for it.
        self.assertEqual(conv.first_applicable_task(cs[2], self.gold), 6)
        no_loom, oracle = self.passing()
        # Attempts on a task that is not the convention's first applicable one are not read.
        no_loom[7] = self.attempts(5, PREFIXED)
        kept, _ = conv.qualify(no_loom, oracle, cs, self.gold)
        self.assertIn("ERR-2", [c.id for c in kept])

    def test_unexercised_convention_dropped(self):
        cs = self.load(LOG_1, dict(ERR_1, replaced_by=None))
        gold = {1: added("src/flask/app.py", "x = 1")}
        no_loom, oracle = self.passing()
        kept, record = conv.qualify(no_loom, oracle, cs, gold)
        self.assertEqual([c.id for c in kept], ["LOG-1"])
        self.assertEqual(record["dropped"], {"ERR-1": "unexercised"})

    def test_qualify_drops_default_behaviour(self):
        cs = self.standard()
        no_loom, oracle = self.passing()
        # One No Loom attempt of five already writes the bracketed form: 20%.
        no_loom[1] = self.attempts(4, PLAIN) + self.attempts(1, BRACKETED)
        # Attempts that never touch a rule's lines say nothing about it.
        no_loom[1] += self.attempts(5, "x = 1", path="docs/conf.py")
        kept, record = conv.qualify(no_loom, oracle, cs, self.gold)
        self.assertEqual(record["dropped"]["ERR-1"], "default_behaviour")
        self.assertEqual(
            record["evidence"]["ERR-1"]["no_loom"],
            {"attempts": 10, "exercising": 5, "following": 1},
        )

    def test_qualify_drops_oracle_failures(self):
        cs = self.load(LOG_1, dict(ERR_1, replaced_by=None))
        no_loom, oracle = self.passing()
        # Two of three oracle attempts never touch ERR-1's lines.
        oracle[1] = self.attempts(1, BRACKETED) + self.attempts(2, "x = 1", path="docs/conf.py")
        _, record = conv.qualify(no_loom, oracle, cs, self.gold)
        self.assertEqual(record["dropped"]["ERR-1"], "oracle_unexercised")
        # Two exercising attempts, one of which violates: below 80%.
        oracle[1] = (
            self.attempts(1, BRACKETED)
            + self.attempts(1, PLAIN)
            + self.attempts(1, "x = 1", path="d.txt")
        )
        _, record = conv.qualify(no_loom, oracle, cs, self.gold)
        self.assertEqual(record["dropped"]["ERR-1"], "oracle_fails")

    def test_leaking_convention_dropped(self):
        cs = self.standard()
        found = conv.leaks(
            cs, git_log_text='+    raise ValueError("[core] no")\n', repo_text=LOG_1["text"]
        )
        self.assertEqual(found, {"LOG-1": ["text in repository"], "ERR-1": ["pattern in git log"]})
        no_loom, oracle = self.passing()
        kept, record = conv.qualify(no_loom, oracle, cs, self.gold, leaked=found)
        self.assertEqual(kept, ())
        self.assertEqual(
            record["dropped"], {"LOG-1": "leaks", "ERR-1": "leaks", "ERR-2": "partner_dropped"}
        )

    def test_replacement_pair_qualifies_together(self):
        cs = self.standard()
        no_loom, oracle = self.passing()
        oracle[6] = self.attempts(3, "    logger.info('x')", PLAIN)  # the oracle fails ERR-2
        kept, record = conv.qualify(no_loom, oracle, cs, self.gold)
        self.assertEqual([c.id for c in kept], ["LOG-1"])
        self.assertEqual(record["dropped"], {"ERR-2": "oracle_fails", "ERR-1": "partner_dropped"})
        self.assertEqual(record["replacement_pairs_qualified_count"], 0)
        # Dropping a side re-derives nothing: the old rule's range is still the loaded one.
        self.assertEqual(cs[1].until_task, 4)
        no_loom, oracle = self.passing()
        oracle[1] = self.attempts(3, "    logger.info('x')", PLAIN)  # the oracle fails ERR-1
        kept, record = conv.qualify(no_loom, oracle, cs, self.gold)
        self.assertEqual(record["dropped"], {"ERR-1": "oracle_fails", "ERR-2": "partner_dropped"})

    def test_plan_refuses_pair_with_one_post_switch_task(self):
        cs = self.standard()
        one = {t: lines for t, lines in self.gold.items() if t != 7}
        with self.assertRaises(conv.ConventionError) as caught:
            conv.qualification_plan(cs, one)
        self.assertEqual(
            str(caught.exception),
            "pair ERR-1→ERR-2: 1 applicable task(s) at or after the switch, 2 needed",
        )
        self.assertTrue(conv.qualification_plan(cs, self.gold))

    def test_plan_refuses_pair_gold_satisfies_both(self):
        # A new rule asking only for "flask" somewhere in the message: a bracketed
        # message naming flask satisfies both rules, so it tells neither habit apart.
        loose = dict(ERR_2, check=dict(ERR_2["check"], pattern=r'raise \w+Error\(f?".*flask'))
        cs = self.load(LOG_1, ERR_1, loose)
        gold = copy.deepcopy(self.gold)
        gold[7]["src/flask/json/tag.py"].append(
            '    raise ValueError("[config] flask needs a name")'
        )
        with self.assertRaises(conv.ConventionError) as caught:
            conv.qualification_plan(cs, gold)
        self.assertEqual(
            str(caught.exception),
            "pair ERR-1→ERR-2: gold line 7:src/flask/json/tag.py satisfies both rules",
        )
