"""The HTTP API reference's provider callback table lists every route of the knowledge
push router, with its query string."""

from __future__ import annotations

from fastapi.routing import APIRoute

from server.knowledge.app import source_push_routes
from tests.unit._docs_tables import ROOT, code_spans, table

PAGE = ROOT / "docs" / "reference" / "http-api.md"
COLUMNS = ["Method and path", "Auth", "What it is"]


def _address(method: str, route: APIRoute) -> str:
    query = "&".join(f"{p.alias}=<{p.alias}>" for p in route.dependant.query_params)
    return f"{method} {route.path}" + (f"?{query}" if query else "")


def test_the_provider_callback_table_lists_the_knowledge_push_routes() -> None:
    listed = {
        code_spans(row["Method and path"])[0]
        for row in table(PAGE, "### Provider callbacks", COLUMNS)
    }
    routes = [r for r in source_push_routes.router.routes if isinstance(r, APIRoute)]
    served = [_address(method, r) for r in routes for method in sorted(r.methods or ())]
    assert served
    missing = [address for address in served if address not in listed]
    assert not missing, f"{PAGE.name}, Provider callbacks, does not list: {missing}"
    assert "no inbound webhook route" not in PAGE.read_text(encoding="utf-8")
