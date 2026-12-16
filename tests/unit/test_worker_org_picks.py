"""Every worker takes an org's work only while the org is active on its cell (the rule in
server/workers/registry.py): each worker is in `ORG_PICKS` or `ORG_FREE_WORKERS`, each
pick read leaves out the refused orgs, each check calls `org_registry.takes_work`, and
every Postgres claim (a statement holding SKIP LOCKED) is a listed read or a listed
deletion."""

from __future__ import annotations

import ast
import importlib
import inspect
import pathlib
from typing import Any

from server.workers import registry

REPO = pathlib.Path(__file__).resolve().parents[2]


def _resolve(dotted: str) -> Any:
    module, _, name = dotted.rpartition(".")
    return getattr(importlib.import_module(module), name)


def _source(dotted: str) -> str:
    return inspect.getsource(inspect.unwrap(_resolve(dotted)))


def test_every_worker_is_classified_once() -> None:
    names = {row.name for row in registry._WORKERS}
    free, picks = set(registry.ORG_FREE_WORKERS), set(registry.ORG_PICKS)
    assert not free & picks
    unlisted = sorted(names - free - picks)
    assert not unlisted, (
        f"add {unlisted} to ORG_PICKS or ORG_FREE_WORKERS in server/workers/registry.py"
    )
    assert not (free | picks) - names
    assert all(registry.ORG_FREE_WORKERS.values())


def _all_picks() -> dict[str, registry.OrgPicks]:
    return {**registry.ORG_PICKS, "pg_lanes": registry.LANE_PICKS}


def test_every_pick_read_leaves_out_the_refused_orgs() -> None:
    for worker, picks in _all_picks().items():
        for read in picks.reads:
            params = inspect.signature(_resolve(read)).parameters
            assert {"refused", "exclude_orgs"} & set(params) or (
                "org_registry.work_refused" in _source(read)
            ), f"{worker}: {read} takes no refused list"


def test_every_check_calls_takes_work() -> None:
    for worker, picks in _all_picks().items():
        calls = ("work_refused(",) if worker == "instance_transfers" else ("takes_work(", "taken(")
        for check in picks.checks:
            source = _source(check)
            assert any(f"org_registry.{c}" in source for c in calls), f"{worker}: {check}"


def _skip_locked_holders() -> set[str]:
    """`module.name` of each top-level function or constant whose text holds SKIP LOCKED."""
    found = set()
    for path in sorted((REPO / "server").rglob("*.py")):
        module = ".".join(path.relative_to(REPO).with_suffix("").parts)
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
            elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
            else:
                continue
            if any(
                isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and "SKIP LOCKED" in n.value
                for n in ast.walk(node)
            ):
                found.add(f"{module}.{name}")
    return found


def test_every_postgres_claim_is_a_listed_read_or_deletion() -> None:
    reads = {read for picks in _all_picks().values() for read in picks.reads}
    holders = _skip_locked_holders()
    assert holders, "the scan found no SKIP LOCKED statement"
    unlisted = sorted(holders - reads - set(registry.NOT_PICKS))
    assert not unlisted, (
        f"{unlisted}: add each to an ORG_PICKS or LANE_PICKS read or to NOT_PICKS in "
        "server/workers/registry.py"
    )
    assert not set(registry.NOT_PICKS) - holders  # no stale entry


def test_the_docs_say_a_suspended_orgs_work_waits() -> None:
    cells = " ".join((REPO / "docs/architecture/cells.md").read_text().split())
    assert "org_registry.work_refused" in cells and "org_registry.takes_work" in cells
    for path in [*(REPO / "docs").rglob("*.md"), REPO / "server/core/errors.py"]:
        text = " ".join(path.read_text().split())
        assert "queued for the org keeps running" not in text, path
        assert "already queued for the org runs" not in text, path
