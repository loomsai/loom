"""The edges a one-member TypeScript delta holds settle against the kinds ClickHouse
stores: `scip_kinds_for_keys` reads the compiler tier's live kind by full key, and a held
edge reaches `code_edges` only when its target is stored as a function."""

from __future__ import annotations

import os
from typing import Any

import pytest

from server.code.app.index.scip_delta import ScipDelta, apply_delta
from server.code.domain.extract.treesitter import symbol_id
from server.code.store.index import CodeRepo
from server.core.ch import get_client

pytestmark = pytest.mark.asyncio

_COMMIT = "e" * 40
_B_PATH = "b/src/index.ts"
_A_PATH = "a/src/index.ts"
_F, _C, _GONE, _TOMB, _G = (
    "b.src.index::f",
    "b.src.index::c",
    "b.src.index::gone",
    "b.src.index::t",
    "a.src.index::g",
)


@pytest.fixture
async def env(ch_client: Any):
    await get_client().connect()
    yield CodeRepo(), "test-org", f"held-it-{os.urandom(4).hex()}"


def _symbol(qname: str, kind: str, line: int) -> dict[str, Any]:
    return {"qualified_name": qname, "kind": kind, "line_start": line, "line_end": line}


def _edge(to: str, line: int) -> dict[str, Any]:
    return {
        "edge_kind": "calls",
        "from_qualified_name": "a.src.index::run",
        "to_qualified_name": to,
        "line": line,
    }


def _delta(files: list[dict[str, Any]]) -> ScipDelta:
    return ScipDelta.model_validate({"delta_version": 1, "commit": _COMMIT, "files": files})


async def _members(repo: CodeRepo, org: str, ns: str) -> None:
    """Member `b` as the compiler tier stored it: `f` a function, `c` a const, `t` a
    function whose file a later delta then deletes."""
    await apply_delta(
        repo,
        org,
        ns,
        _delta(
            [
                {
                    "path": _B_PATH,
                    "symbols": [_symbol(_F, "function", 1), _symbol(_C, "const", 2)],
                },
                {"path": "b/src/gone.ts", "symbols": [_symbol(_TOMB, "function", 1)]},
            ]
        ),
        tier="typescript",
    )
    await apply_delta(
        repo, org, ns, _delta([{"path": "b/src/gone.ts", "deleted": True}]), tier="typescript"
    )


async def test_the_store_reads_each_key_s_compiler_tier_kind(env: Any) -> None:
    repo, org, ns = env
    await _members(repo, org, ns)
    keys = [(q, symbol_id(q, "")) for q in (_F, _C, _TOMB, _GONE)]
    got = await repo.scip_kinds_for_keys(org, ns, keys)
    # a key with no live compiler-tier row (a deleted file's, or never indexed) is absent
    assert got == {keys[0]: "function", keys[1]: "const"}
    assert await repo.scip_kinds_for_keys(org, ns, []) == {}
    # another namespace sees none of them
    assert await repo.scip_kinds_for_keys(org, ns + "-other", keys) == {}


async def test_a_held_edge_is_written_only_into_a_stored_function(env: Any) -> None:
    repo, org, ns = env
    await _members(repo, org, ns)
    stats = await apply_delta(
        repo,
        org,
        ns,
        _delta(
            [
                {
                    "path": _A_PATH,
                    "symbols": [_symbol("a.src.index::run", "function", 3)],
                    "edges": [_edge(_G, 5)],
                    "held_edges": [_edge(_F, 4), _edge(_C, 6), _edge(_GONE, 7), _edge(_TOMB, 8)],
                }
            ]
        ),
        tier="typescript",
    )
    assert stats.edges_dropped_unresolved == 3
    rows = await repo.live_edges_for_path(org, ns, _A_PATH, "scip")
    assert {r["to_qualified_name"] for r in rows} == {_G, _F}
