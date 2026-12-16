"""loom.code_contract_facets on a live ClickHouse: the rows the per-file key-diff writes
read back whole by path, a later parse of the file retires what it no longer yields, and a
deleted file leaves no live contract row while another file's rows and its own test facets
stay as they were. The route sites a registration line is looked for at leave out the
routes of `.java` files."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.ingest import tombstone_file
from server.code.app.index.ingest_reconcile import _reconcile_facets
from server.code.domain.extract.lang_sql_model import Facet
from server.code.store.index import CodeRepo, build_row
from server.core.ch import get_client
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FIRST, SECOND = "a" * 40, "b" * 40
ORDERS, USERS = "src/orders.ts", "src/users.ts"


def _key(r: dict[str, Any]) -> tuple[Any, ...]:
    """A stored row as written: FixedString and Float32 read back in their own types."""
    commit = r["indexed_commit"]
    if isinstance(commit, bytes):
        commit = commit.decode().rstrip("\x00")
    return (
        r["org"],
        r["namespace"],
        r["facet_kind"],
        r["name"],
        r["path"],
        int(r["ordinal"]),
        int(r["line"]),
        round(float(r["confidence"]), 3),
        commit,
        r["tombstoned_at"],
    )


async def test_contract_rows_follow_a_file_through_an_edit_and_a_delete(ch_client: Any) -> None:
    org, ns = unique_org("contract-facets"), "contracts"
    await get_client().connect()
    repo = CodeRepo()

    first = [
        Facet("http_call", "GET /v1/orders/{}", 0, 4, 1.0),
        Facet("pkg_import", "npm:@acme/orders#Client", 0, 1, 0.9),
    ]
    assert await _reconcile_facets(
        repo, org, ns, ORDERS, first, FIRST, table="code_contract_facets"
    )
    users = [Facet("http_call", "GET /v1/users", 0, 2, 1.0)]
    await _reconcile_facets(repo, org, ns, USERS, users, FIRST, table="code_contract_facets")
    # the server side of the contract is a test facet of the same file
    route = build_row(
        "code_test_facets",
        org=org,
        namespace=ns,
        facet_kind="http_route",
        name="GET /v1/orders/{}",
        path=ORDERS,
        line=9,
        indexed_commit=FIRST,
    )
    await repo.insert_rows("code_test_facets", [route])

    got = await repo.live_contracts_for_paths(org, ns, [ORDERS, USERS, "src/none.ts"])
    assert got["src/none.ts"] == []
    assert sorted(_key(r) for r in got[ORDERS]) == [
        (org, ns, "http_call", "GET /v1/orders/{}", ORDERS, 0, 4, 1.0, FIRST, None),
        (org, ns, "pkg_import", "npm:@acme/orders#Client", ORDERS, 0, 1, 0.9, FIRST, None),
    ]
    assert all(r["created_at"] is not None and int(r["version"]) > 0 for r in got[ORDERS])

    # an edit moves the call and drops the import
    edit = [Facet("http_call", "GET /v1/orders/{}", 0, 6, 1.0)]
    assert await _reconcile_facets(
        repo, org, ns, ORDERS, edit, SECOND, table="code_contract_facets"
    )
    assert [_key(r) for r in await repo.live_contracts_for_path(org, ns, ORDERS)] == [
        (org, ns, "http_call", "GET /v1/orders/{}", ORDERS, 0, 6, 1.0, SECOND, None)
    ]
    assert not await _reconcile_facets(
        repo, org, ns, ORDERS, edit, SECOND, table="code_contract_facets"
    )

    # a delete (or the old path of a rename) takes the file's contract rows
    stats = await tombstone_file(repo, org, ns, path=ORDERS, embedding_model="m")
    assert stats.contracts_tombstoned == 1
    assert await repo.live_contracts_for_path(org, ns, ORDERS) == []
    assert [r["name"] for r in await repo.live_contracts_for_path(org, ns, USERS)] == [
        "GET /v1/users"
    ]
    assert [r["facet_kind"] for r in await repo.live_facets_for_path(org, ns, ORDERS)] == [
        "http_route"
    ]


async def test_route_sites_leave_out_java_routes(ch_client: Any) -> None:
    """A Java annotation route keys its handler through the handler's span, so its line is
    no registration line; the statement leaves it out, so it fills none of the read's
    limit, which takes the rows in path order."""
    org, ns = unique_org("route-sites"), "contracts"
    await get_client().connect()
    repo = CodeRepo()
    sites = [
        ("api/src/main/java/com/acme/UserController.java", 14, "GET /api/users/{id}"),
        ("web/routes.ts", 3, "GET /v1/orders"),
    ]
    rows = [
        build_row(
            "code_test_facets",
            org=org,
            namespace=ns,
            facet_kind="http_route",
            name=name,
            path=path,
            line=line,
            indexed_commit=FIRST,
        )
        for path, line, name in sites
    ]
    await repo.insert_rows("code_test_facets", rows)

    got = await repo.route_sites(org, ns)
    assert [(r["path"], int(r["line"]), r["name"]) for r in got] == [sites[1]]
