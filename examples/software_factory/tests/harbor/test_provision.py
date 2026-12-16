"""Provisioning owns exact resources and never substitutes fake native evidence."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from examples.software_factory.harbor.provision import Provisioner


class ProvisioningContracts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.run = Mock(return_value=SimpleNamespace(stdout="", stderr="", returncode=0))
        self.provision = Provisioner(
            self.source,
            self.root / "runtime",
            "a" * 32,
            run=self.run,
            gateway={
                "url": "http://controller:9001",
                "token": "opaque-unit-token",
                "controller_container": "b" * 64,
            },
        )

    def test_constructor_has_no_processes_and_refuses_foreign_output(self):
        self.run.assert_not_called()
        with self.assertRaises(PermissionError):
            Provisioner(self.source, self.root / "runtime", "b" * 32, run=self.run)

    def test_missing_gateway_refuses_before_build_or_resource_creation(self):
        instance = Provisioner(self.source, self.root / "without-gateway", "c" * 32, run=self.run)
        with self.assertRaises(PermissionError):
            instance.start()
        self.run.assert_not_called()

    def test_audit_keeps_the_native_first_conditional_declaration(self):
        from examples.software_factory.harbor.index_setup import remember_declarations

        first = SimpleNamespace(qualified_name="View.as_view.view", id="binding", start_line=103)
        alternative = SimpleNamespace(
            qualified_name=first.qualified_name, id=first.id, start_line=112
        )
        declarations = {}
        remember_declarations(declarations, "views.py", [first, alternative])
        self.assertEqual(len(declarations), 1)
        self.assertIs(declarations[("views.py", first.qualified_name, first.id)], first)

    def test_compiler_is_reconciled_before_index_audit(self):
        token = self.root / "setup.token"
        token.write_text("setup token")
        head = "b" * 40
        files = {"src/a.py": "source"}
        snapshot = {"commit": head}
        provision = Mock()
        provision._mint_setup.return_value = provision._mint.return_value = token
        provision._source.return_value = (head, files)
        provision._compile.return_value = snapshot
        provision._rpc.side_effect = [None, RuntimeError("Reached index audit")]
        group = {
            "task_id": "task",
            "org": "org",
            "namespace": "code",
            "index_tier": "scip",
            "producer": "scip-python",
            "producer_count_fields": {},
            "memory_slots": [],
        }
        with self.assertRaisesRegex(RuntimeError, "Reached index audit"):
            Provisioner._prepare_group(
                provision,
                "task:scip",
                group,
                {"task": {"source_roots": ["src"]}},
                {"task": {"data": {"kind": "cold", "history_events": []}}},
                [],
                {},
                {},
                {},
                {"task": "source.git"},
                {},
                {},
            )
        writes = [c[0] for c in provision.mock_calls if c[0] in {"_backfill", "_compile"}]
        self.assertEqual(writes, ["_backfill", "_compile", "_backfill", "_compile"])
        self.assertEqual(provision._rpc.call_args.args[1]["compiler_snapshots"], {head: snapshot})

    def test_namespace_installer_and_attempt_tokens_use_distinct_claim_shapes(self):
        from examples.software_factory.harbor.native_setup import external

        cases = [
            (
                "mint_setup",
                {"namespaces": ["code", "memory"]},
                {"namespaces": ["code", "memory"], "roles": ["admin"]},
            ),
            ("mint", {"ns_roles": {"code": "viewer"}}, {"ns_roles": {"code": "viewer"}}),
        ]
        for operation, body, claims in cases:
            summary = {"org": "owned", "token": "test-token", **claims}
            with (
                self.subTest(operation=operation),
                patch(
                    "examples.software_factory.harbor.native_setup.subprocess.run",
                    return_value=SimpleNamespace(stdout=json.dumps(summary)),
                ) as run,
            ):
                external(
                    {
                        "operation": operation,
                        "body": {"org": "owned", "subject": "sa:setup", **body},
                    }
                )
                command = run.call_args.args[0]
                self.assertEqual("--namespace-role" in command, operation == "mint")
                self.assertEqual("--roles" in command, operation == "mint_setup")

    def test_mirror_fetches_the_pinned_commit_from_a_shallow_source_without_refs(self):
        repository = self.root / "repository"
        repository.mkdir()

        def git(path, *args):
            return subprocess.run(
                ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
            ).stdout.strip()

        git(repository, "init")
        (repository / "source.py").write_text("value = 1\n")
        git(repository, "add", "source.py")
        git(
            repository,
            "-c",
            "user.name=agent",
            "-c",
            "user.email=agent@example.com",
            "commit",
            "-m",
            "base",
        )
        commit = git(repository, "rev-parse", "HEAD")
        source = self.root / "public.git"
        source.mkdir()
        git(source, "init", "--bare")
        git(source, "fetch", "--depth=1", str(repository), commit)
        self.assertEqual(git(source, "for-each-ref"), "")
        mirror = self.root / "frozen.git"
        self.provision.run = subprocess.run
        self.provision._mirror({"source_git": str(source), "base_commit": commit}, mirror)
        self.assertEqual(git(mirror, "rev-parse", "factory-frozen"), commit)
        self.assertEqual(git(mirror, "show", commit + ":source.py"), "value = 1")
        self.assertTrue((mirror / "shallow").is_file())
        self.assertEqual(git(source, "for-each-ref"), "")

    def test_runtime_build_uses_the_local_model_stage_in_the_same_recipe(self):
        owner = self.provision.owner
        images = {}

        def run(command, **kwargs):
            if command[:2] == ["docker", "build"]:
                tag = command[command.index("--tag") + 1]
                identifier = "sha256:" + ("d" if tag.endswith("local-models") else "e") * 64
                images[tag] = images[identifier] = identifier
                Path(command[command.index("--iidfile") + 1]).write_text(identifier)
                target = command[command.index("--target") + 1]
                self.assertEqual(
                    target, "factory-runtime" if tag.endswith("runtime") else "local-models"
                )
                self.assertNotIn("--build-arg", command)
                return SimpleNamespace(stdout="built", stderr="", returncode=0)
            identifier = images[command[-1]]
            return SimpleNamespace(
                stdout=json.dumps(
                    [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": owner}}}]
                ),
                stderr="",
                returncode=0,
            )

        self.provision.run = run
        result = self.provision._build_images(self.root)
        self.assertEqual(result.read_text(), "sha256:" + "e" * 64)
        self.assertEqual(len(list((self.provision.output / "logs").glob("build-*.json"))), 2)

    def test_container_create_passes_credentials_through_the_client_environment(self):
        credential = "opaque-unit-token"
        self.run.side_effect = [
            SimpleNamespace(stdout="container-id", stderr="", returncode=0),
            SimpleNamespace(
                stdout=json.dumps(
                    [{"Config": {"Labels": {"loom.factory.owner": self.provision.owner}}}]
                ),
                stderr="",
                returncode=0,
            ),
        ]

        name = self.provision._create_with_env(
            "runtime", ["docker", "create", "image"], {"LOOM_JWT_SECRET": credential}
        )

        self.assertEqual(name, "container-id")
        command = self.run.call_args_list[0]
        self.assertEqual(command.args[0], ["docker", "create", "--env", "LOOM_JWT_SECRET", "image"])
        self.assertEqual(command.kwargs["env"]["LOOM_JWT_SECRET"], credential)
        self.assertNotIn(credential, self.provision.journal.read_text())
        self.assertEqual(list((self.provision.output / "private").iterdir()), [])

    def test_cleanup_never_removes_a_resource_with_another_owner(self):
        self.provision._record("created", kind="container", name="exact-owned-name", id="c" * 64)
        self.run.return_value.stdout = json.dumps(
            [{"Id": "c" * 64, "Config": {"Labels": {"loom.factory.owner": "foreign"}}}]
        )
        with self.assertRaises(PermissionError):
            self.provision.cleanup()
        self.assertFalse(any("rm" in call.args[0] for call in self.run.call_args_list))

    def test_operation_intent_hook_refusal_prevents_native_http(self):
        def refuse(*args):
            raise PermissionError("plan not approved")

        self.provision.before_paid = refuse
        self.provision.runtime = {"loom_url": "http://owned:7777"}
        self.provision.http = Mock()
        with self.assertRaises(PermissionError):
            self.provision._api(
                "memory.set",
                {"org": "o", "namespace": "m", "value": "public"},
                "test-token",
                phase="A",
            )
        self.provision.http.post.assert_not_called()

    def test_cleanup_removes_only_journaled_owned_exact_id(self):
        self.provision._record("created", kind="container", name="owned-one", id="d" * 64)
        self.run.return_value.stdout = json.dumps(
            [{"Id": "d" * 64, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        result = self.provision.cleanup()
        removes = [call.args[0] for call in self.run.call_args_list if "rm" in call.args[0]]
        self.assertEqual(removes, [["docker", "rm", "-f", "-v", "d" * 64]])
        self.assertTrue(result["complete"])

    def test_cleanup_recovers_a_labelled_image_when_the_build_interrupted_before_iidfile(self):
        tag = "factory-dependency:test"
        identifier = "sha256:" + "d" * 64
        self.provision._record(
            "intent", kind="image", name=tag, iidfile=str(self.root / "unwritten-iid")
        )
        self.run.return_value.stdout = json.dumps(
            [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        result = self.provision.cleanup()
        commands = [call.args[0] for call in self.run.call_args_list]
        self.assertIn(["docker", "image", "inspect", tag], commands)
        self.assertEqual(result["removed"], [{"kind": "image", "id": identifier, "name": tag}])
        self.assertIn(["docker", "image", "rm", "--no-prune", tag], commands)

    def test_cleanup_recovers_a_container_removal_before_its_journal_update(self):
        name, identifier = "owned-compiler", "c" * 64
        self.provision._record("created", kind="container", name=name, id=identifier)
        inspect = ["docker", "container", "inspect", identifier]
        self.run.side_effect = subprocess.CalledProcessError(
            1, inspect, stderr=f"Error response from daemon: No such container: {identifier}"
        )
        result = self.provision.cleanup()
        self.assertTrue(result["complete"])
        self.assertEqual(result["removed"], [{"kind": "container", "id": identifier, "name": name}])
        self.assertTrue(self.provision.cleanup()["complete"])
        self.run.assert_called_once()

    def test_cleanup_removes_each_registered_image_tag_with_the_same_digest(self):
        identifier = "sha256:" + "d" * 64
        tags = ["factory-dependency:one", "factory-dependency:two"]
        for tag in tags:
            self.provision._record("created", kind="image", name=tag, id=identifier)
        self.run.return_value.stdout = json.dumps(
            [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        result = self.provision.cleanup()
        self.assertTrue(result["complete"])
        removals = [call.args[0] for call in self.run.call_args_list if "rm" in call.args[0]]
        self.assertEqual(removals, [["docker", "image", "rm", "--no-prune", t] for t in tags[::-1]])

    def test_cleanup_records_a_busy_image_and_removes_independent_resources(self):
        identifier = "sha256:" + "d" * 64
        tag = "factory-harbor:busy"
        self.provision._record("created", kind="container", name="owned-worker", id="c" * 64)
        self.provision._record("created", kind="image", name=tag, id=identifier)

        def run(command, **kwargs):
            if command[:3] == ["docker", "image", "rm"]:
                raise subprocess.CalledProcessError(1, command, stderr="Image is in use")
            return SimpleNamespace(
                stdout=json.dumps(
                    [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
                ),
                stderr="",
                returncode=0,
            )

        self.provision.run = run
        result = self.provision.cleanup()
        self.assertFalse(result["complete"])
        self.assertEqual([r["name"] for r in result["retained"]], [tag])
        self.assertEqual([r["name"] for r in result["removed"]], ["owned-worker"])

    def test_shared_twelve_code_bindings_and_thirty_six_memory_only_scopes(self):
        from examples.software_factory.harbor.live_support import schedule

        tasks = {
            f"case-{number}": {
                "repository": "owner/repo",
                "base_commit": "b" * 40,
                "source_git": "public.git",
                "source_roots": ["src/project"],
            }
            for number in range(6)
        }
        fixtures = {
            task: {
                "data": {
                    "public_documents": {}
                    if number < 3
                    else {str(i): "Short public project observation." for i in range(100)}
                }
            }
            for number, task in enumerate(tasks)
        }
        rows = schedule(list(tasks), seed=741)
        groups, bindings = self.provision._layout(tasks, rows, fixtures)
        self.assertEqual(len(groups), 12)
        self.assertEqual(len(bindings), 90)
        memories = [
            (value["org"], value["memory_namespace"])
            for value in bindings.values()
            if value["memory_namespace"] is not None
        ]
        self.assertEqual(len(memories), 36)
        self.assertEqual(len(set(memories)), 36)
        for group in groups.values():
            self.assertEqual(len(group["memory_slots"]), 3)
        self.run.assert_not_called()

    def test_native_backfill_uses_fixed_commit_real_embeddings_and_no_fetch(self):
        from unittest.mock import patch

        from examples.software_factory.harbor.native_setup import external

        with patch(
            "examples.software_factory.harbor.native_setup.subprocess.run",
            return_value=SimpleNamespace(stdout="native progress", stderr="", returncode=0),
        ) as run:
            receipt = external(
                {
                    "operation": "backfill",
                    "body": {"org": "org", "namespace": "code", "commit": "b" * 40},
                }
            )
        command = run.call_args.args[0]
        self.assertIn("--embed", command)
        self.assertIn("--edges-second-pass", command)
        self.assertIn("--no-fetch", command)
        self.assertNotIn("--allow-fake-embedder", command)
        self.assertEqual(command[command.index("--commit") + 1], "b" * 40)
        self.assertEqual(receipt["exit_code"], 0)

    def test_lost_native_write_response_is_recorded_unknown_without_replay(self):
        self.provision.runtime = {"loom_url": "http://owned:7777"}
        self.provision.http = Mock()
        self.provision.http.post.side_effect = TimeoutError("uncertain write")
        with self.assertRaises(TimeoutError):
            self.provision._api(
                "memory.set",
                {"org": "org", "namespace": "memory", "memory_key": "key", "value": "Public note"},
                "opaque",
                phase="A",
            )
        self.assertEqual(self.provision.http.post.call_count, 1)
        receipt = json.loads((self.provision.output / "setup-events.jsonl").read_text())
        self.assertIsNone(receipt["physical_requests"])
        self.assertIsNone(receipt["request_id"])
        self.assertEqual(receipt["error_type"], "TimeoutError")

    def test_interrupted_creation_is_recovered_only_from_exact_owned_intent(self):
        self.provision._record("intent", kind="container", name="exact-intended-name")
        self.run.return_value.stdout = json.dumps(
            [{"Id": "e" * 64, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        self.provision.cleanup()
        removes = [call.args[0] for call in self.run.call_args_list if "rm" in call.args[0]]
        self.assertEqual(removes, [["docker", "rm", "-f", "-v", "e" * 64]])
        self.assertFalse(any("--filter" in call.args[0] for call in self.run.call_args_list))

    def test_polling_retains_complete_private_calls_but_only_qualified_link_observations(self):
        from unittest.mock import patch

        self.provision._worker = Mock(
            return_value={
                "operation": "memory_code_links",
                "result": {"errors": 0},
                "checked_head": "a" * 40,
            }
        )
        self.provision._api = Mock(
            side_effect=[
                {"response": {"found": True, "code": []}},
                {"response": {"found": True, "code": [{"state": "fresh"}]}},
            ]
        )
        events = []
        with patch("examples.software_factory.harbor.provision.time.sleep"):
            rows, worker = self.provision._gets(
                {"org": "o", "namespace": "code"},
                {"order": 1},
                ["key"],
                "opaque",
                "a" * 40,
                "A",
                events,
                expect=lambda key, row: bool(row["code"]),
            )
        self.assertEqual(self.provision._api.call_count, 2)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["response"]["code"], [{"state": "fresh"}])

    def test_completed_setup_resume_refuses_changed_immutable_artifact(self):
        from examples.software_factory.factory.model import digest

        self.provision.runtime = {}
        inputs = [{}, [], {}, {}]
        artifact = self.provision.output / "public-proof.json"
        artifact.write_text("qualified")
        import hashlib

        (self.provision.output / "prepare-started.json").write_text(
            json.dumps({"inputs_sha256": digest([*inputs, "standard"])})
        )
        (self.provision.output / "setup.json").write_text(
            json.dumps(
                {"files": {str(artifact): hashlib.sha256(artifact.read_bytes()).hexdigest()}}
            )
        )
        self.provision.prepare(*inputs, loom_schema_profile="standard")
        with self.assertRaisesRegex(PermissionError, "Setup inputs changed"):
            self.provision.prepare(*inputs, loom_schema_profile="compact")
        artifact.write_text("changed")
        with self.assertRaises(PermissionError):
            self.provision.prepare(*inputs, loom_schema_profile="standard")
        self.run.assert_not_called()

    def test_current_native_chunk_body_span_context_and_embedding_all_must_match(self):
        from examples.software_factory.harbor.index_setup import check_chunks

        expected = SimpleNamespace(
            path="src/project/a.py",
            scope="run",
            kind="function",
            start_line=1,
            end_line=2,
            content="def run():\n return 2",
            content_hash="current-hash",
        )
        row = {key: getattr(expected, key) for key in vars(expected)}
        row.update(
            chunk_id="unit",
            embedding_dim=384,
            embed_last_error="",
            context_text="Current source context",
            indexed_commit="a" * 40,
        )
        check_chunks([row], {"unit": expected}, {"unit": "Current source context"}, 384)
        for field, value in [
            ("content", "old body"),
            ("end_line", 8),
            ("context_text", "old context"),
            ("embedding_dim", 0),
        ]:
            with self.subTest(field=field), self.assertRaises(PermissionError):
                check_chunks(
                    [{**row, field: value}],
                    {"unit": expected},
                    {"unit": "Current source context"},
                    384,
                )
        with self.assertRaises(PermissionError):
            check_chunks([], {"unit": expected}, {"unit": "Current source context"}, 384)

    def test_build_context_contains_only_declared_public_runtime_inputs(self):
        source = self.source
        tracked = [
            "server/public.py",
            "sdk/python/loom/__init__.py",
            "schemas/schema.sql",
            "scripts/scip_harness/scip_to_delta.py",
        ]
        extras = [
            "Dockerfile",
            "README.md",
            "pyproject.toml",
            "hatch_build.py",
            "uv.lock",
            "LICENSE",
            "NOTICE",
            "THIRD_PARTY_NOTICES",
        ]
        extras += [
            "examples/software_factory/" + part
            for part in (
                "factory/model.py",
                "harbor/native_setup.py",
                "harbor/index.py",
                "harbor/anchors.py",
                "harbor/compiler_parity.py",
                "harbor/index_setup.py",
                "harbor/source_tree.py",
                "harbor/runtime-stage.dockerfile.inc",
            )
        ]
        for name in tracked + extras:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("public source " + name)
        (source / "Dockerfile").write_text(Path("Dockerfile").read_text())
        stage = Path("examples/software_factory/harbor/runtime-stage.dockerfile.inc")
        (source / stage).write_text(stage.read_text())
        (source / ".env").write_text("ANTHROPIC_API_KEY=credential-sentinel")
        private = source / ".task-artifacts/private-evaluator.json"
        private.parent.mkdir()
        private.write_text("hidden-answer-sentinel")
        self.run.return_value.stdout = "\0".join(tracked) + "\0"
        context = self.provision._build_context()
        dockerfile = (context / "Dockerfile").read_text()
        self.assertIn("FROM py-builder AS local-models\n", dockerfile)
        self.assertIn("FROM local-models AS factory-runtime\n", dockerfile)
        contents = "".join(path.read_text() for path in context.rglob("*") if path.is_file())
        self.assertNotIn("credential-sentinel", contents)
        self.assertNotIn("hidden-answer-sentinel", contents)
        self.assertFalse((context / ".env").exists())
        self.assertEqual(
            {str(path.relative_to(context)) for path in context.rglob("*") if path.is_file()},
            set(tracked + extras),
        )

    def test_launcher_owned_output_is_accepted_but_foreign_launch_refused(self):
        owned = self.root / "launcher-output"
        owned.mkdir()
        (owned / "launch.json").write_text(
            json.dumps({"owner": "b" * 32, "source_root": str(self.source)})
        )
        Provisioner(self.source, owned, "b" * 32, run=self.run)
        foreign = self.root / "foreign-output"
        foreign.mkdir()
        (foreign / "launch.json").write_text(
            json.dumps({"owner": "c" * 32, "source_root": str(self.source)})
        )
        with self.assertRaises(PermissionError):
            Provisioner(self.source, foreign, "b" * 32, run=self.run)
        self.run.assert_not_called()

    def test_cold_fixture_must_be_explicit_and_hashed_not_inferred_from_missing_data(self):
        with self.assertRaises(PermissionError):
            self.provision._fixtures({"case": {}}, {})

    def test_source_revision_must_be_explicit_even_if_bytes_match_task_base(self):
        from unittest.mock import patch

        from examples.software_factory.factory.model import digest

        task = {"base_commit": "b" * 40, "source_git": "owned.git", "source_roots": ["src"]}
        fixture = {"source_sha256": {"A": digest({"src/a.py": "current"})}}
        with patch(
            "examples.software_factory.harbor.provision.source_files",
            return_value={"src/a.py": "current"},
        ) as read:
            with self.assertRaises(PermissionError):
                self.provision._source(task, fixture, "A")
        read.assert_not_called()

    def test_network_detach_rechecks_controller_owner_without_stopping_it(self):
        self.provision._record(
            "created", kind="network_attachment", name="outer", id="c" * 64, network="n" * 64
        )
        self.provision._owned = Mock(side_effect=[{}, PermissionError("foreign controller")])
        with self.assertRaises(PermissionError):
            self.provision.cleanup()
        self.assertEqual(self.provision._owned.call_count, 2)
        self.run.assert_not_called()
