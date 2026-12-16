"""`loom code backfill --contract-facets` against a live ClickHouse and a real git
repository: on a namespace indexed without contract facts it writes them and leaves the
`git_head` watermark and the test facets as they were; its orphan sweep retires the
contract rows of a path the index does not hold once they are older than the grace, and
keeps younger ones; a later commit that removes a call has the call's rows tombstoned.

The command's body runs in-process on the test's connection; skips without
LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import argparse
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("contractbackfill")

_CLIENT = """export const getOrder = (id: string) => fetch(`/v1/orders/${id}`);
export const listOrders = () => fetch("/v1/orders");
"""
_ROUTES = """from fastapi import APIRouter

router = APIRouter()


@router.get("/v1/orders/{order_id}")
def get_order(order_id: str):
    return {"id": order_id}
"""
_PROTO = """syntax = "proto3";
package acme.orders.v1;

message OrderRequest {
  string id = 1;
}
"""
_PACKAGE = '{"name": "@acme/web", "version": "1.0.0"}\n'


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(root: Path, files: dict[str, str]) -> str:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        _git(root, "add", path)
    _git(root, "commit", "-q", "-m", "change")
    return _git(root, "rev-parse", "HEAD")


async def _backfill(monkeypatch: Any, cfg: Any, commit: str, *, contract_facets: bool) -> int:
    """`loom code backfill --commit <commit> --no-fetch --phase index` for `cfg`."""
    from server.cli import code_backfill

    async def _nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _args: cfg)
    # The test holds the connection, and the operator's pass row is not its subject.
    monkeypatch.setattr(code_backfill, "connect_code_plane", _nothing)
    monkeypatch.setattr(code_backfill, "_record_manual_pass", _nothing)
    args = argparse.Namespace(
        org=cfg.org,
        namespace=cfg.namespace,
        phase="index",
        embed=False,
        commit=commit,
        no_fetch=True,
        paths_file="",
        contract_facets=contract_facets,
        limit=0,
        concurrency=2,
        workers=1,
        edges_second_pass=False,
        no_edges_second_pass=False,
        dialect_folder_pass=False,
        embedding_model_suffix="",
    )
    return await code_backfill._backfill(args)


async def _rows(table: str, ns: str) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    return await get_client().query_all(
        f"""
        SELECT * FROM loom.{table} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
        ORDER BY path, facet_kind, name, ordinal
        """,
        {"org": ORG, "ns": ns},
    )


def _live(rows: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
    return {(r["path"], r["facet_kind"], r["name"]) for r in rows if r["tombstoned_at"] is None}


async def test_the_contract_facets_backfill_fills_sweeps_and_reconciles(
    ch_client: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    from server.code.domain.extract import contract_facets as cf
    from server.code.domain.index.repos import RepoConfig
    from server.code.store.index import CodeRepo, build_row
    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now
    from server.settings import settings

    await get_client().connect()
    root = tmp_path / "web"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "it@example.com")
    _git(root, "config", "user.name", "it")
    first = _commit(
        root,
        {
            "src/orders.ts": _CLIENT,
            "app/orders.py": _ROUTES,
            "api/acme/orders/v1/orders.proto": _PROTO,
            "package.json": _PACKAGE,
        },
    )
    ns = f"code-contracts-{os.urandom(3).hex()}"
    cfg = RepoConfig(
        org=ORG,
        namespace=ns,
        repo="acme/web",
        git_dir=str(root / ".git"),
        git_remote="https://github.com/acme/web.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
    )
    repo = CodeRepo()

    # A namespace indexed by a build that extracts no contract facts.
    with monkeypatch.context() as m:
        m.setattr(cf, "contract_facets", lambda _pf, _path: [])
        assert await _backfill(m, cfg, first, contract_facets=False) == 0
    assert await _rows("code_contract_facets", ns) == []
    tests_before = await _rows("code_test_facets", ns)
    assert ("app/orders.py", "http_route", "GET /v1/orders/{order_id}") in _live(tests_before)

    # Rows a build that did not retire them left at paths the index does not hold.
    grace = timedelta(seconds=2 * int(settings.code_ingest_max_pass_seconds))
    old, young = "src/deleted.ts", "src/being_ingested.ts"
    await repo.insert_rows(
        "code_contract_facets",
        [
            build_row(
                "code_contract_facets",
                org=ORG,
                namespace=ns,
                facet_kind="http_call",
                name="GET /v1/gone",
                path=path,
                ordinal=1,
                line=1,
                indexed_commit=first,
                created_at=created,
            )
            for path, created in (
                (old, naive_utc_now() - grace - timedelta(minutes=5)),
                (young, naive_utc_now()),
            )
        ],
    )

    assert await _backfill(monkeypatch, cfg, first, contract_facets=True) == 0
    assert await repo.get_state(ORG, ns, "git_head") == first
    live = _live(await _rows("code_contract_facets", ns))
    assert {
        ("src/orders.ts", "http_call", "GET /v1/orders/{}"),
        ("src/orders.ts", "http_call", "GET /v1/orders"),
        ("api/acme/orders/v1/orders.proto", "idl_def", "proto:acme.orders.v1.OrderRequest"),
        ("package.json", "pkg_export", "npm:@acme/web"),
        ("app/orders.py", "pkg_import", "pypi:fastapi#APIRouter"),
    } <= live
    assert (old, "http_call", "GET /v1/gone") not in live
    assert (young, "http_call", "GET /v1/gone") in live
    # the repair re-read unchanged files: their test facets are the rows already stored
    assert await _rows("code_test_facets", ns) == tests_before

    # A commit that removes one call: its rows go, the other call's stay.
    second = _commit(root, {"src/orders.ts": _CLIENT.splitlines(keepends=True)[0]})
    assert await _backfill(monkeypatch, cfg, second, contract_facets=True) == 0
    rows = await _rows("code_contract_facets", ns)
    assert ("src/orders.ts", "http_call", "GET /v1/orders") not in _live(rows)
    assert ("src/orders.ts", "http_call", "GET /v1/orders/{}") in _live(rows)
    [gone] = [r for r in rows if r["path"] == "src/orders.ts" and r["name"] == "GET /v1/orders"]
    assert gone["tombstoned_at"] is not None
    assert await repo.get_state(ORG, ns, "git_head") == first
