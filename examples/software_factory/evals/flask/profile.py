"""Flask's source, pytest environment and compiler-proof adapter."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

from examples.software_factory.evals.flask.historical import FrozenSource, HistoricalGrader, git
from examples.software_factory.factory.model import digest
from examples.software_factory.harbor.runtime import read, write
from examples.software_factory.harbor.source_tree import index_roots, indexed_files

from .full_suite import regressions as full_suite_regressions
from .grading import validate_candidate
from .indexing import ScopeVerifier

__all__ = [
    "ScopeVerifier",
    "validate_candidate",
    "full_suite_regressions",
    "task_inputs",
    "stage_task",
    "TASK_KIND",
    "create_assets",
    "build_dependencies",
    "materialize_cases",
    "prepare_compiler_artifacts",
    "plan_inputs",
    "freeze_plan",
]
TASK_KIND = "flask-e2e"
HERE = Path(__file__).resolve().parent
PACKAGE_ROOT = HERE.parents[1]


def create_assets(output, *, loom_python):
    target = Path(output)
    root = HERE.parents[3]
    logs = target.parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / "assets.log").open("wb") as stream:
        subprocess.run(
            [
                loom_python,
                "-m",
                "examples.software_factory.evals.flask.bootstrap",
                "assets",
                "--output",
                str(target),
            ],
            cwd=root,
            check=True,
            stdout=stream,
            stderr=subprocess.STDOUT,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(Path.home()),
                "HTTPS_PROXY": os.environ.get("HTTPS_PROXY", ""),
                "PYTHONPATH": str(root) + os.pathsep + str(root / "sdk/python"),
                "LOOM_ENV_FILE": "",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
    return read(target / "assets.json")


def build_dependencies(assets, *, build_image):
    from .bootstrap import build_dependencies as build

    return read(build(assets, build_image=build_image))


def materialize_cases(assets, output):
    from .memory.historical import materialize_cases as materialize

    return materialize(assets, output)


def prepare_compiler_artifacts(
    assets, materialization, output, *, loom_python, task_ids, resources
):
    from .compiler_setup import prepare_compiler_artifacts as compile_sources

    return compile_sources(
        assets,
        materialization,
        output,
        loom_python=loom_python,
        task_ids=task_ids,
        resources=resources,
    )


def plan_inputs(assets, materialization, output):
    from .planning import inputs

    return inputs(assets, materialization, output)


def freeze_plan(prepared, setup, output, **kwargs):
    from .planning import freeze

    return freeze(prepared, setup, output, **kwargs)


def _verify_task_source(task, binding, roots):
    proof = binding.get("source_scope")
    if not isinstance(proof, dict):
        raise PermissionError("Task source requires a certified scope")
    roots = index_roots(roots)
    # The index covers declared roots, including read-only public files.
    indexed = indexed_files({**task.read_only_files, **task.files}, roots)
    expected = {
        "base_commit": task.base_commit,
        "source_sha256": digest(indexed),
        "paths_sha256": digest(sorted(indexed)),
        "file_count": len(indexed),
    }
    if not indexed or any(proof.get(key) != value for key, value in expected.items()):
        raise PermissionError("Task source differs from its certified code scope")


def task_inputs(protocol, task_id, *, binding=None):
    config = protocol["tasks"][task_id]
    public = next(
        row for row in read(protocol["historical_manifest"])["tasks"] if row["task_id"] == task_id
    )
    source = FrozenSource(Path(config["source_git"]), public["base_commit"])
    namespace = "-" if binding is None else binding["code_namespace"]
    if (
        not isinstance(namespace, str)
        or not namespace
        or (binding is not None and namespace == "-")
    ):
        raise PermissionError("Treatment binding requires a code namespace")
    task = replace(source.task(public, namespace, config["symbol"]), kind=TASK_KIND)
    private = read(config["evaluation_file"])
    if private["base_commit"] != task.base_commit:
        raise PermissionError("Evaluator and task bases differ")
    if binding is not None:
        _verify_task_source(task, binding, config.get("source_roots"))
    return config, source, task, private


def agent_workspace(workspace, mirror, commit):
    """Check out the task base with no host path or account name under .git."""
    workspace.mkdir(parents=True)
    git(workspace, "init", "--quiet")
    git(workspace, "fetch", "--quiet", "--depth=1", str(mirror), commit)
    git(workspace, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    # FETCH_HEAD names the host mirror path and the reflog the host account.
    (workspace / ".git/FETCH_HEAD").unlink()
    shutil.rmtree(workspace / ".git/logs")
    git(workspace, "remote", "add", "origin", "https://github.com/pallets/flask.git")
    if git(workspace, "rev-parse", "HEAD").decode().strip() != commit:
        raise PermissionError("Native checkout differs from the frozen task base")


def stage_task(plan, task_id, output, build_image):
    config, source, task, private = task_inputs(plan, task_id)
    fixtures = source.fixtures()
    historical = HistoricalGrader(
        source,
        config["image"],
        config["visible_selectors"],
        config["hidden_selectors"],
        private["test_patch"],
        output / "unused",
    )
    spec = {
        "source_sha256": task.source_sha256,
        "read_only_sha256": digest(task.read_only_files),
        "read_only_roots": task.read_only_roots,
        "dependency_image": config["image"],
        "grader_sha256": digest([historical.sha256, fixtures]),
        "fixtures_sha256": digest(fixtures),
        "visible_selectors": config["visible_selectors"],
        "hidden_selectors": config["hidden_selectors"],
        "visible_test_call_limit": plan["visible_test_call_limit"],
    }
    images = {}
    for kind in ("agent", "verifier"):
        build = output / "builds" / task_id / kind
        if kind == "agent":
            agent_workspace(build / "workspace", source.mirror, task.base_commit)
            images[kind] = build_image(build, config["image"])
            continue
        files = build / "factory"
        files.mkdir(parents=True)
        library = files / "lib/examples/software_factory"
        for name in (
            "factory/model.py",
            "factory/patterns.py",
            "factory/workspace.py",
            "harbor/cleanup.py",
            "evals/flask/historical.py",
            "evals/flask/full_suite.py",
        ):
            target = library / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PACKAGE_ROOT / name, target)
            for parent in [target.parent, *target.parents]:
                if not parent.is_relative_to(files / "lib"):
                    break
                (parent / "__init__.py").touch()
        shutil.copyfile(HERE / "grading.py", files / "grader.py")
        base = dict(historical.base)
        if kind == "verifier":
            tree = build / "patched-base"
            tree.mkdir()
            for name, content in base.items():
                p = tree / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content)
            git(tree, "apply", "-", data=private["test_patch"].encode())
            base = {str(p.relative_to(tree)): p.read_text() for p in tree.rglob("*") if p.is_file()}
        write(files / "base.json", base)
        write(files / "fixtures.json", fixtures)
        write(files / "spec.json", spec)
        if kind == "verifier":
            tests = files / "tests"
            tests.mkdir()
            (tests / "test.sh").write_text(
                "#!/bin/sh\nset -eu\npython /factory/grader.py hidden /workspace/src/flask\n"
            )
        images[kind] = build_image(build, config["image"])
    return spec, images
