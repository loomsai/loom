"""Live treatment wiring is fully bound before an optional model call."""

import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from examples.software_factory.factory.model import Task, digest
from examples.software_factory.harbor.arms import PRIMARY
from examples.software_factory.harbor.runtime import task_inputs
from examples.software_factory.harbor.scopes import binding_for, selected_scopes


class RuntimeBindings(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.files = {"src/public.py": "def public():\n    return 1\n"}
        self.source = {
            "verified": True,
            "base_commit": "a" * 40,
            "source_sha256": digest(self.files),
            "paths_sha256": digest(sorted(self.files)),
            "file_count": 1,
            "tables": {},
        }
        counts = {
            "compiler_definitions": 0,
            "compiler_references": 0,
            "python_definitions": 0,
            "python_references": 0,
        }
        self.slots = []
        bindings = {}
        for order, arm in enumerate(("baseline", "loom-treesitter", "loom-treesitter-memory")):
            spec = PRIMARY[arm]
            self.slots.append(
                {"order": order, "task_id": "task", "repeat": 0, "arm": arm, **spec.identity()}
            )
            token = self.root / (str(order) + ".token")
            token.write_text("test-slot-" + str(order))
            bindings[str(order)] = {
                "task_id": "task",
                "index_tier": spec.index_tier,
                "org": "org" if spec.index_tier else "-",
                "code_namespace": "code" if spec.index_tier else "-",
                "memory_namespace": "working-" + str(order) if spec.memory_enabled else None,
                "token_file": str(token) if spec.index_tier else None,
                "base_commit": "a" * 40,
                "repository_tag": "repo:0123456789",
                "compiler_rows": counts if spec.index_tier else None,
                "source_scope": self.source if spec.index_tier else None,
                "memory_history_sha256": digest(
                    {"decision": "Public project document."} if spec.history_seeded else {}
                )
                if spec.memory_enabled
                else None,
            }
        certificate = self.root / "index.json"
        certificate.write_text(
            json.dumps(
                {
                    "scopes": {
                        "task:treesitter": {
                            "org": "org",
                            "namespace": "code",
                            "repo": "owner/repo",
                            "git_head": "a" * 40,
                            "build_commit": "b" * 40,
                            "compiler_rows": counts,
                            "source_scope": self.source,
                        }
                    }
                }
            )
        )
        fixture = self.root / "fixture.json"
        fixture.write_text(
            json.dumps({"public_documents": {"decision": "Public project document."}})
        )
        self.protocol = {
            "suite": {"adapter": "examples.software_factory.evals.flask.profile"},
            "schedule": self.slots,
            "attempt_scopes": bindings,
            "tasks": {"task": {"base_commit": "a" * 40, "source_roots": ["src", "tests", "docs"]}},
            "server_commit": "b" * 40,
            "loom_url": "http://unused",
            "index_certificate_file": str(certificate),
            "index_certificate_sha256": hashlib.sha256(certificate.read_bytes()).hexdigest(),
            "memory_histories": {
                "task": {
                    "fixture_file": str(fixture),
                    "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
                }
            },
        }
        self.task = Task(
            task_id="task",
            kind="fixture",
            namespace="code",
            repository="owner/repo",
            base_commit="a" * 40,
            problem="Public issue",
            symbol="public",
            files=self.files,
            source_sha256=digest(self.files),
        )

    def test_shared_read_only_code_scope_deduplicates_and_memory_is_private(self):
        self.assertEqual(selected_scopes(self.protocol), [{"org": "org", "namespace": "code"}])
        self.assertEqual(selected_scopes(self.protocol, self.slots[0]), [])
        self.assertEqual(binding_for(self.protocol, self.slots[2])["memory_namespace"], "working-2")

    def test_model_identity_and_no_old_global_namespace_fallback(self):
        for change in ({"memory_enabled": False}, {"index_tier": "scip"}, {"mode": "baseline"}):
            altered = {**self.slots[2], **change}
            with self.assertRaises(PermissionError):
                binding_for(self.protocol, altered)
        del self.protocol["attempt_scopes"]["2"]
        self.protocol["org"] = "old-global"
        with self.assertRaises(PermissionError):
            binding_for(self.protocol, self.slots[2])

    def test_task_inputs_propagates_bound_scope_to_profile(self):
        profile = Mock()
        profile.task_inputs.return_value = "profile-result"
        with patch("examples.software_factory.harbor.runtime.load_profile", return_value=profile):
            self.assertEqual(
                task_inputs(self.protocol, "task", "treesitter", slot=self.slots[2]),
                "profile-result",
            )
            self.assertEqual(
                profile.task_inputs.call_args.kwargs["binding"],
                self.protocol["attempt_scopes"]["2"],
            )

    def test_code_certificate_and_memory_scope_cannot_be_substituted(self):
        from examples.software_factory.harbor.native_environment import mcp_settings

        path = Path(self.protocol["index_certificate_file"])
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with self.assertRaisesRegex(PermissionError, "Frozen artifact bytes changed"):
            mcp_settings(self.protocol, self.slots[1])
        path.write_bytes(original)
        self.protocol["attempt_scopes"]["2"]["memory_namespace"] = "code"
        with self.assertRaises(PermissionError):
            binding_for(self.protocol, self.slots[2])

    def test_loaded_task_source_must_match_the_certified_indexed_roots(self):
        readonly = {
            "docs/public.md": "Public docs",
            "docs/nul.txt": "\0binary",
            "README.md": "Outside index roots",
        }
        self.task = replace(self.task, read_only_files=readonly)
        indexed = {**self.files, "docs/public.md": readonly["docs/public.md"]}

        def certify(roots, expected):
            self.protocol["tasks"]["task"]["source_roots"] = roots
            self.source.update(
                source_sha256=digest(expected),
                paths_sha256=digest(sorted(expected)),
                file_count=len(expected),
            )
            certificate = Path(self.protocol["index_certificate_file"])
            value = json.loads(certificate.read_text())
            value["scopes"]["task:treesitter"]["source_scope"] = self.source
            certificate.write_text(json.dumps(value))
            self.protocol["index_certificate_sha256"] = hashlib.sha256(
                certificate.read_bytes()
            ).hexdigest()

        public = self.root / "public.json"
        public.write_text(json.dumps({"tasks": [{"task_id": "task", "base_commit": "a" * 40}]}))
        evaluation = self.root / "evaluation.json"
        evaluation.write_text(json.dumps({"base_commit": "a" * 40}))
        self.protocol["historical_manifest"] = str(public)
        self.protocol["tasks"]["task"].update(
            source_git="public.git", symbol="public", evaluation_file=str(evaluation)
        )
        source = Mock()
        source.task.return_value = self.task
        with patch(
            "examples.software_factory.evals.flask.profile.FrozenSource", return_value=source
        ):
            for roots, expected in [
                (["src", "tests", "docs"], indexed),
                (["src/", "tests/./", "docs//"], indexed),
                (
                    ["."],
                    {
                        **self.files,
                        "docs/public.md": "Public docs",
                        "README.md": "Outside index roots",
                    },
                ),
            ]:
                with self.subTest(roots=roots):
                    certify(roots, expected)
                    loaded = task_inputs(self.protocol, "task", "treesitter", slot=self.slots[1])[2]
                    self.assertEqual(loaded.files, self.files)
                    self.assertEqual(loaded.read_only_files, readonly)
            for root in ("src/*", ":(glob)src/**"):
                with self.subTest(literal_root=root):
                    literal = {root + "/literal.py": "Concrete path"}
                    source.task.return_value = replace(
                        self.task, read_only_files={**readonly, **literal}
                    )
                    certify([root], literal)
                    loaded = task_inputs(self.protocol, "task", "treesitter", slot=self.slots[1])[2]
                    self.assertEqual(loaded.read_only_files[root + "/literal.py"], "Concrete path")
            certify(["src", "tests", "docs"], indexed)
            source.task.return_value = self.task
            changes = [
                {"files": {**self.files, "tests/hidden.py": "private"}},
                {"files": {"src/public.py": "Changed implementation"}},
                {"read_only_files": {**readonly, "docs/public.md": "Changed public docs"}},
            ]
            for change in changes:
                with self.subTest(change=change):
                    altered = replace(self.task, **change)
                    if "files" in change:
                        altered = replace(altered, source_sha256=digest(altered.files))
                    source.task.return_value = altered
                    with self.assertRaisesRegex(
                        PermissionError, "Task source differs from its certified code scope"
                    ):
                        task_inputs(self.protocol, "task", "treesitter", slot=self.slots[1])

    def test_snapshot_groups_org_and_selects_only_requested_code_scopes(self):
        from examples.software_factory.harbor.index import (
            TABLES,
            fingerprint,
            select_snapshot,
            snapshot,
        )

        tables = {table: [] for table in TABLES}
        tables["code_symbols"] = [
            {"org": "a", "namespace": "code", "name": "first"},
            {"org": "b", "namespace": "code", "name": "second"},
        ]
        full = fingerprint(tables)
        selected = select_snapshot(full, [{"org": "b", "namespace": "code"}])
        rows = next(table["scopes"] for table in selected if table["table"] == "code_symbols")
        self.assertEqual(
            [(row["org"], row["namespace"], row["rows"]) for row in rows], [("b", "code", 1)]
        )
        with patch("examples.software_factory.harbor.index.subprocess.run") as run:
            self.assertEqual(snapshot("unused", []), fingerprint({table: [] for table in TABLES}))
            run.assert_not_called()

    def test_replicates_share_code_certificate_but_reused_memory_scope_refuses(self):
        repeated = {**self.slots[2], "order": 3, "repeat": 1}
        self.protocol["schedule"].append(repeated)
        self.protocol["attempt_scopes"]["3"] = {
            **self.protocol["attempt_scopes"]["2"],
            "memory_namespace": "working-3",
        }
        self.assertEqual(binding_for(self.protocol, repeated)["code_namespace"], "code")
        self.assertEqual(selected_scopes(self.protocol), [{"org": "org", "namespace": "code"}])
        self.protocol["attempt_scopes"]["3"]["memory_namespace"] = "working-2"
        with self.assertRaises(PermissionError):
            binding_for(self.protocol, repeated)
