"""A branch added from an index takes that index's rules, not only its path prefixes.

The index a branch is added from is an operator entry (`LOOM_CODE_REPOS_JSON`) as often as a
person's row, and an operator entry carries rules a row never did: the whole tree spelled
`("",)`, exclusion globs, embed-exclusion globs, a further compiler tier, a TypeScript
project, a contrib path, an ignore file, a dependency, a pull-request source. Against the
live ClickHouse: the row a branch is registered as — `repo_admin.inherited_rules` through
`insert_entry`, the registry read and `row_to_config`, the path every process takes to a
config — reads back every one of them, so the branch and the entry it is added from are
indexed the same way, workers included. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(ch_client: Any) -> Any:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    await get_client().connect()
    yield CodeRepo(), unique_org("prof"), os.urandom(4).hex()


async def _added_branch(repo: Any, src: Any, ns: str) -> Any:
    """The entry `code.repo.add_branch` leaves for a branch of `src`: its row written with
    the rules it inherits, read back through the registry as every process reads it."""
    from server.code.app.index import repo_registry as reg
    from server.code.app.repo_admin import inherited_rules

    await reg.insert_entry(
        org=src.org,
        namespace=ns,
        repo=src.repo,
        git_remote=src.git_remote,
        branch="feat",
        classification="standard",
        join_policy="open",
        github_token="",
        created_by="test",
        **inherited_rules(src),
    )
    row = next(r for r in await repo.registry_rows() if (r["org"], r["namespace"]) == (src.org, ns))
    return reg.row_to_config(row)


@pytest.mark.parametrize(
    "rules",
    [
        {},
        {"path_prefixes": ("src/", "bench/")},
        {"exclude": ("src/gen/**",), "embed_exclude": ("bench/**",)},
        {"path_prefixes": ("src/",), "exclude": ("src/gen/**",), "exclude_generated": True},
        {"path_prefixes": ("",), "embed_exclude": ("docs/**", "*.png")},
    ],
)
async def test_an_entry_gives_the_branch_added_from_it_its_path_rules(world, rules) -> None:
    from server.code.domain.index.repos import WHOLE_TREE

    repo, org, tag = world
    base = repo_config(
        org=org,
        namespace=f"code-prof-{tag}",
        repo="example/profiled",
        git_remote="https://example.com/example/profiled.git",
        git_branch="main",
        path_prefixes=rules.get("path_prefixes") or WHOLE_TREE,
        exclude=rules.get("exclude", ()),
        embed_exclude=rules.get("embed_exclude", ()),
        exclude_generated=rules.get("exclude_generated", False),
        source="config",
    )
    target = await _added_branch(repo, base, f"code-prof-feat-{tag}")

    assert target.path_prefixes == base.path_prefixes
    assert target.exclude == base.exclude
    assert target.embed_exclude == base.embed_exclude
    assert target.exclude_generated == base.exclude_generated
    assert target.source == "registry"


_TIERS = [
    {"scip_producer": "none"},  # the compiler tiers off: no worker owns the entry
    {
        "scip_producer": "python",
        "scip_extra_producers": ("typescript",),
        "scip_ts_projects": ("web",),
        "depends_on": ("code-other",),
        "forge": "none",
    },
    {
        "include_contrib": True,
        "include_contrib_paths": ("contrib/weave",),
        "ignore_file": ".indexignore",
    },
]


@pytest.mark.parametrize("tiers", _TIERS)
async def test_a_branch_is_indexed_by_the_same_tiers_as_the_entry_it_is_added_from(
    world, tiers
) -> None:
    """An entry decides how a namespace is indexed as well as which paths: the branch row
    carries the compiler tiers and the files taken in, read back through the registry, so
    a tier an operator switched off stays off for the sibling."""
    from server.code.app.index.producer_inference import PRODUCERS, worker_owns

    repo, org, tag = world
    src = repo_config(
        org=org,
        namespace=f"code-tier-{tag}",
        repo="example/tiered",
        git_remote="https://example.com/example/tiered.git",
        git_branch="main",
        source="config",
        **tiers,
    )
    target = await _added_branch(repo, src, f"code-tier-feat-{tag}")
    for field in (
        "scip_producer",
        "scip_extra_producers",
        "scip_ts_projects",
        "include_contrib",
        "include_contrib_paths",
        "ignore_file",
        "depends_on",
        "forge",
    ):
        assert getattr(target, field) == getattr(src, field), field

    class _Tree:  # a tree with a Python manifest, for an entry that names no producer
        async def live_paths_present(self, *_a: Any) -> set[str]:
            return {"pyproject.toml"}

        async def live_paths_named(self, *_a: Any, **_k: Any) -> list[str]:
            return []

    for producer in PRODUCERS:  # the scheduler's own ownership test, entry against branch
        owned = await worker_owns(_Tree(), target, producer)
        assert owned == await worker_owns(_Tree(), src, producer)
        assert not (owned and tiers.get("scip_producer") == "none")
