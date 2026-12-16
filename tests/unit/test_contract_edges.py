"""The contract edges between a repository group's members (`contract_edges`): what each
member provides (routes, IDL definitions, published packages) folded with what the
others consume (calls, references, imports) into consumer -> provider edges, each
counting the consumer's sites once."""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import patch

import pytest

from server.code.app import cross_repo
from server.code.domain import contracts
from server.code.domain.contracts import ContractEdge
from server.code.store.index import CodeRepo
from server.core import ch_params
from server.observability import degradations

ORG = "acme"


def _provided(ns: str, kind: str, name: str, path: str = "x", line: int = 1) -> dict[str, Any]:
    return {"namespace": ns, "facet_kind": kind, "name": name, "path": path, "line": line}


def _consumed(ns: str, kind: str, sites: int, *names: str) -> dict[str, Any]:
    """`sites` consumer sites of `ns`, each holding `names` of those asked for."""
    return {"namespace": ns, "facet_kind": kind, "names": list(names), "sites": sites}


PROVIDER = [
    _provided("api", "http_route", "GET /v1/orders/{order_id}", "app/orders.py", 9),
    _provided("apis", "idl_def", "proto:acme.orders.v1.OrderRequest", "orders.proto", 4),
    _provided("apis", "idl_def", "~proto:v1.OrderRequest", "orders.proto", 4),
    _provided("sdk", "pkg_export", "npm:@acme/sdk", "package.json", 1),
]


def test_routes_idl_and_packages_fold_into_edges_with_their_shown_keys() -> None:
    owners, packages, capped = contracts.edge_owners(PROVIDER)
    assert not capped and packages == {"npm:@acme/sdk": ["sdk"]}
    assert owners["^GET /v1/orders/{}"] == [("api", "http_route", "GET /v1/orders/{}")]
    # the `~` row is shown as the exact name stored at its line
    assert owners["~proto:v1.OrderRequest"] == [
        ("apis", "idl", "proto:acme.orders.v1.OrderRequest")
    ]
    consumer = [
        _consumed("web", "http_call", 3, "^GET /v1/orders/{}"),
        _consumed("web", "http_call", 1, "~GET /v1/orders/{}"),
        _consumed("billing", "idl_ref", 2, "~proto:v1.OrderRequest"),
        # an import of a package's symbol matches by the package its module is in
        _consumed("web", "pkg_import", 5, "npm:@acme/sdk#OrdersClient"),
        _consumed("web", "pkg_import", 9, "npm:@acme/other#X"),
    ]
    edges = contracts.fold_edges(consumer, owners, packages, {}, limit=10)
    assert edges == [
        ContractEdge("web", "sdk", "package_export", "npm:@acme/sdk", 5),
        ContractEdge("web", "api", "http_route", "GET /v1/orders/{}", 4),
        ContractEdge("billing", "apis", "idl", "proto:acme.orders.v1.OrderRequest", 2),
    ]


_ORDER_REQUEST = "proto:acme.orders.v1.OrderRequest"
_ORDER_REQUEST_GO = "proto:github.com/acme/apis/gen/go/acme/orders/v1.OrderRequest"


def test_a_site_holding_several_names_of_one_edge_counts_once() -> None:
    """A reference holds a message's exact and `~` names, both the definition's; an
    import names two symbols of one package."""
    provider = [
        _provided("apis", "idl_def", _ORDER_REQUEST, "orders.proto", 6),
        _provided("apis", "idl_def", f"~{_ORDER_REQUEST}", "orders.proto", 6),
        _provided("sdk", "pkg_export", "npm:@acme/sdk", "package.json", 1),
    ]
    owners, packages, _ = contracts.edge_owners(provider)
    consumer = [
        _consumed("billing", "idl_ref", 1, _ORDER_REQUEST, f"~{_ORDER_REQUEST}"),
        _consumed("web", "pkg_import", 1, "npm:@acme/sdk#A", "npm:@acme/sdk#B"),
    ]
    assert contracts.fold_edges(consumer, owners, packages, {}, limit=10) == [
        ContractEdge("billing", "apis", "idl", _ORDER_REQUEST, 1),
        ContractEdge("web", "sdk", "package_export", "npm:@acme/sdk", 1),
    ]


@pytest.mark.parametrize("go_first", [True, False])
def test_a_message_with_a_go_package_is_one_edge_shown_by_its_package(go_first: bool) -> None:
    """Its exact rows under the package and the Go import path, and its `~` row, are
    one definition: whichever a consumer matched, the edge shows the package form."""
    rows = [
        _provided("apis", "idl_def", _ORDER_REQUEST, "orders.proto", 6),
        _provided("apis", "idl_def", _ORDER_REQUEST_GO, "orders.proto", 6),
        _provided("apis", "idl_def", f"~{_ORDER_REQUEST}", "orders.proto", 6),
    ]
    owners, packages, _ = contracts.edge_owners(rows[::-1] if go_first else rows)
    shown = [("apis", "idl", _ORDER_REQUEST)]
    assert owners == dict.fromkeys([_ORDER_REQUEST, _ORDER_REQUEST_GO, f"~{_ORDER_REQUEST}"], shown)
    consumer = [
        _consumed("fulfil", "idl_ref", 2, _ORDER_REQUEST_GO, f"~{_ORDER_REQUEST}"),
        _consumed("billing", "idl_ref", 1, _ORDER_REQUEST, f"~{_ORDER_REQUEST}"),
    ]
    assert contracts.fold_edges(consumer, owners, packages, {}, limit=10) == [
        ContractEdge("fulfil", "apis", "idl", _ORDER_REQUEST, 2),
        ContractEdge("billing", "apis", "idl", _ORDER_REQUEST, 1),
    ]


def test_a_member_s_own_and_its_repository_s_other_entries_make_no_edge() -> None:
    owners, packages, _ = contracts.edge_owners(PROVIDER)
    consumer = [
        _consumed("api", "http_call", 7, "^GET /v1/orders/{}"),
        _consumed("api-fork", "http_call", 7, "^GET /v1/orders/{}"),
        _consumed("web", "http_call", 1, "^GET /v1/orders/{}"),
    ]
    repo_keys = {"api": "github.com/acme/api", "api-fork": "github.com/acme/api"}
    edges = contracts.fold_edges(consumer, owners, packages, repo_keys, limit=10)
    assert [(e.src_ns, e.dst_ns) for e in edges] == [("web", "api")]


def test_two_providers_of_one_key_each_get_the_edge() -> None:
    provider = [
        _provided("api", "http_route", "GET /health"),
        _provided("admin", "http_route", "GET /health"),
    ]
    owners, packages, _ = contracts.edge_owners(provider)
    edges = contracts.fold_edges(
        [_consumed("web", "http_call", 2, "^GET /health")], owners, packages, {}, limit=10
    )
    assert {e.dst_ns for e in edges} == {"api", "admin"}


def test_edges_sort_by_sites_then_names_and_stop_at_the_limit() -> None:
    provider = [_provided("api", "http_route", f"GET /r{i}") for i in range(4)]
    owners, packages, _ = contracts.edge_owners(provider)
    consumer = [
        _consumed("web", "http_call", 1, "^GET /r0"),
        _consumed("b-app", "http_call", 1, "^GET /r1"),
        _consumed("web", "http_call", 6, "^GET /r2"),
        _consumed("a-app", "http_call", 1, "^GET /r3"),
    ]
    edges = contracts.fold_edges(consumer, owners, packages, {}, limit=3)
    assert [(e.src_ns, e.key, e.count) for e in edges] == [
        ("web", "GET /r2", 6),
        ("a-app", "GET /r3", 1),
        ("b-app", "GET /r1", 1),
    ]


def test_the_package_read_asks_for_the_most_published_packages_first() -> None:
    packages = {f"npm:p{i:02d}": ["a"] for i in range(60)}
    packages["npm:zz"] = ["a", "b"]
    asked, cut = contracts.edge_packages(packages)
    assert asked[0] == "npm:zz" and len(asked) == contracts.MAX_EDGE_PACKAGES and cut


_GO_APIS = "go:github.com/acme/apis"


@pytest.mark.parametrize(
    ("imported", "edge"),
    [
        ("go:github.com/acme/apis/gen/v1#OrderRequest", ("apis", _GO_APIS)),
        ("go:github.com/acme/apis#Client", ("apis", _GO_APIS)),
        ("pypi:acme_sdk.client#Foo", ("pysdk", "pypi:acme_sdk")),
        # a module nested in another is its own package: the longest one holds it
        ("go:github.com/acme/apis/tools/cmd#Run", ("tools", f"{_GO_APIS}/tools")),
        # a longer name that shares the prefix is another package
        ("pypi:acme_sdk_extra.client#Foo", None),
        (f"{_GO_APIS}2/gen#X", None),
    ],
)
def test_an_import_goes_to_the_package_its_module_is_in(
    imported: str, edge: tuple[str, str] | None
) -> None:
    provider = [
        _provided("apis", "pkg_export", _GO_APIS, "go.mod"),
        _provided("tools", "pkg_export", f"{_GO_APIS}/tools", "tools/go.mod"),
        _provided("pysdk", "pkg_export", "pypi:acme_sdk", "pyproject.toml"),
    ]
    owners, packages, _ = contracts.edge_owners(provider)
    edges = contracts.fold_edges(
        [_consumed("web", "pkg_import", 2, imported)], owners, packages, {}, limit=10
    )
    assert edges == ([ContractEdge("web", edge[0], "package_export", edge[1], 2)] if edge else [])


class _Recording:
    """A client that keeps each statement it is sent and answers no rows."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **kw: Any) -> list[Any]:
        self.sent.append((sql, params))
        return []


async def test_the_import_read_takes_each_package_as_a_bare_prefix() -> None:
    client = _Recording()
    await CodeRepo(client).consumer_counts(ORG, ["web"], [], ["pypi:acme_sdk", _GO_APIS])
    ((sql, params),) = client.sent
    assert "startsWith(name, {p0:String}) OR startsWith(name, {p1:String})" in sql
    assert (params["p0"], params["p1"]) == ("pypi:acme_sdk", _GO_APIS)


async def test_the_key_read_binds_the_keys_a_form_field_at_a_time_in_one_statement() -> None:
    """Keys up to the cap are more than one form field carries: each part fits one, and
    every part is in the one statement, so a site counts once across parts."""
    keys = [f"GET /v1/s{i % 16}/r{i}/{{}}" for i in range(contracts.MAX_EDGE_KEYS)]
    client = _Recording()
    await CodeRepo(client).consumer_counts(ORG, ["web"], keys, [])
    ((sql, params),) = client.sent
    parts = [value for name, value in params.items() if re.fullmatch(r"k\d+", name)]
    assert len(parts) > 1 and all(ch_params.fits(part) for part in parts)
    assert [key for part in parts for key in part] == keys
    terms = " OR ".join(f"name IN {{k{i}:Array(String)}}" for i in range(len(parts)))
    assert f"({terms})" in sql


class _Repo:
    def __init__(self, provider: list[dict[str, Any]], consumer: list[dict[str, Any]]) -> None:
        self.provider, self.consumer = provider, consumer
        self.asked: tuple[list[str], list[str]] | None = None

    async def provider_facets(self, org: str, members: list[str]) -> list[dict[str, Any]]:
        return self.provider

    async def consumer_counts(
        self, org: str, members: list[str], keys: list[str], packages: list[str]
    ) -> list[dict[str, Any]]:
        self.asked = (keys, packages)
        return self.consumer


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cross_repo, "_repositories", lambda org, members: {})


@pytest.mark.usefixtures("configured")
async def test_past_the_key_cap_the_edges_say_they_were_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(contracts, "MAX_EDGE_KEYS", 5)
    provider = [_provided("api", "http_route", f"GET /r{i}") for i in range(3)]
    repo = _Repo(provider, [_consumed("web", "http_call", 2, "^GET /r0")])
    degradations.begin()
    with patch.object(cross_repo, "CodeRepo", return_value=repo):
        edges = await cross_repo.contract_edges(ORG, ["api", "web"])
    assert edges == [ContractEdge("web", "api", "http_route", "GET /r0", 2)]
    assert "code_index: contract_edges_capped" in degradations.current()
    assert repo.asked is not None and len(repo.asked[0]) == 5


@pytest.mark.usefixtures("configured")
async def test_under_the_caps_nothing_is_noted() -> None:
    repo = _Repo(PROVIDER, [_consumed("web", "pkg_import", 1, "npm:@acme/sdk#A")])
    degradations.begin()
    with patch.object(cross_repo, "CodeRepo", return_value=repo):
        edges = await cross_repo.contract_edges(ORG, ["api", "apis", "sdk", "web"])
    assert edges == [ContractEdge("web", "sdk", "package_export", "npm:@acme/sdk", 1)]
    assert degradations.current() == []
    assert repo.asked is not None and repo.asked[1] == ["npm:@acme/sdk"]
