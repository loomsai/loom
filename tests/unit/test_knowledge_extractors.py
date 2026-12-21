"""The server's calls to extractor services: a format goes to the service its
route names, is extracted only if that service declares it, and comes back
checked; with no service, an unreachable one or one that refuses the token,
nothing is extracted and there is no fallback. The reference service runs in
process (ASGI); a stub service answers with chosen bodies for the checks on
untrusted output.
"""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from loom_extractor import service
from server.knowledge.app import extractors
from server.knowledge.domain.extract import (
    InvalidArtifact,
    format_of,
    parse_artifact,
    refuse_past_source,
)
from tests.unit.embedder_tokens import window_spec

TOKEN = "s" * 24


def _stub(
    extract: Callable[[Request], Response | Awaitable[Response]],
    formats: list[str] | None = None,
    *,
    entries: list[dict[str, Any]] | None = None,
    capabilities_status: int = 200,
) -> Starlette:
    """A service whose /v1/extract runs `extract` (sync or async) on the request, and
    whose capabilities declare `entries`, else the bare `formats` (PDF alone)."""

    async def capabilities(request: Request) -> Response:
        return JSONResponse(
            {
                "contract_version": 1,
                "extractor": {"name": "stub"},
                "max_bytes": 1000,
                "formats": entries or [{"format": f} for f in formats or ["pdf"]],
            },
            status_code=capabilities_status,
        )

    async def run(request: Request) -> Response:
        out = extract(request)
        return await out if inspect.isawaitable(out) else out

    return Starlette(
        routes=[
            Route("/v1/capabilities", capabilities),
            Route("/v1/extract", run, methods=["POST"]),
        ]
    )


class _Hosts(httpx.AsyncBaseTransport):
    """Each host is an app in this process; an unknown host is unreachable."""

    def __init__(self, apps: dict[str, Starlette]) -> None:
        self.apps = apps
        self.calls: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.host, request.url.path))
        app = self.apps.get(request.url.host)
        if app is None:
            raise httpx.ConnectError("unreachable", request=request)
        return await httpx.ASGITransport(app=app).handle_async_request(request)


@pytest.fixture
def hosts(monkeypatch: pytest.MonkeyPatch, settings_override: Any) -> Iterator[_Hosts]:
    transport = _Hosts({"ref": service.create_app(service.Config(token=TOKEN))})
    monkeypatch.setattr(extractors, "transport", transport)
    extractors._declared.clear()
    extractors._unreadable.clear()
    settings_override(document_extractor_url="http://ref", document_extractor_token=TOKEN)
    yield transport
    extractors._declared.clear()
    extractors._unreadable.clear()


async def test_a_source_is_extracted_by_the_service_and_read_back_checked(hosts: _Hosts) -> None:
    a = await extractors.extract(b"[server]\nport = 7777\n", name="c.toml")
    assert a.format == "toml" and [b.text for b in a.blocks] == ["[server]", "server.port = 7777"]
    assert a.coverage.complete
    assert ("ref", "/v1/extract") in hosts.calls


async def test_options_reach_the_extractor(hosts: _Hosts) -> None:
    a = await extractors.extract(b"SELECT 1;", name="q.sql", options={"sql_dialect": "postgres"})
    assert a.options == {"sql_dialect": "postgres"}


async def test_a_format_goes_to_its_own_route_then_its_media_types_then_the_default(
    hosts: _Hosts, settings_override: Any
) -> None:
    settings_override(
        document_extractors_json=json.dumps(
            {"sql": "http://sql-x/", "text/markdown": "http://md-x"}
        )
    )
    assert extractors.endpoint_for("sql", "text/markdown") == "http://sql-x"
    assert extractors.endpoint_for("markdown", "Text/Markdown; charset=utf-8") == "http://md-x"
    assert extractors.endpoint_for("toml") == "http://ref"
    settings_override(document_extractors_json='{"text/markdown": "http://md-x"}')
    # A media type's route is for its own format: a `.sql` file sent as text/markdown
    # goes to the default service, which declares SQL.
    assert extractors.endpoint_for("sql", "text/markdown") == "http://ref"
    a = await extractors.extract(b"SELECT 1;", name="q.sql", media_type="text/markdown")
    assert a.format == "sql"
    settings_override(document_extractors_json='{"sql": "http://sql-x"}')
    with pytest.raises(extractors.ExtractorUnavailable, match="unreachable"):
        await extractors.extract(b"SELECT 1;", name="q.sql")


async def test_with_no_service_configured_nothing_is_extracted(
    hosts: _Hosts, settings_override: Any
) -> None:
    settings_override(document_extractor_url="")
    with pytest.raises(extractors.ExtractorUnavailable, match="no extractor is configured"):
        await extractors.extract(b"# a", name="a.md")
    assert await extractors.available_formats() == {}
    assert hosts.calls == []


async def test_a_format_its_service_does_not_declare_is_unavailable(
    hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A FormatUnavailable, which is an ExtractorUnavailable: configuration, not an outage.
    _ref_without_parquet(monkeypatch)
    with pytest.raises(extractors.FormatUnavailable, match="does not declare"):
        await extractors.extract(b"PAR1PAR1", name="a.parquet")
    assert await extractors.available_formats() == {
        f: "http://ref"
        for f in ("markdown", "html", "text", "sql", "toml", "csv", "pdf", "docx", "pptx", "xlsx")
    }


async def test_a_service_that_refuses_the_token_is_unavailable(
    hosts: _Hosts, settings_override: Any
) -> None:
    settings_override(document_extractor_token="w" * 24)
    with pytest.raises(extractors.ExtractorUnavailable, match="401"):
        await extractors.extract(b"# a", name="a.md")


async def test_a_refused_source_keeps_the_extractors_code(hosts: _Hosts) -> None:
    with pytest.raises(extractors.ExtractionFailed) as e:
        await extractors.extract(b"%PDF-1.7\n", name="a.md")
    assert e.value.code == "format_mismatch"
    calls = len(hosts.calls)
    with pytest.raises(extractors.ExtractionFailed) as e:
        await extractors.extract(b"x", name="old.doc")
    assert e.value.code == "unsupported_format"
    assert len(hosts.calls) == calls, "a legacy name is refused before any call"


async def test_declarations_are_read_once_a_minute(hosts: _Hosts) -> None:
    for _ in range(3):
        await extractors.extract(b"# a", name="a.md")
    assert hosts.calls.count(("ref", "/v1/capabilities")) == 1


def _with_stub(hosts: _Hosts, settings_override: Any, app: Starlette) -> None:
    hosts.apps["stub"] = app
    settings_override(document_extractors_json='{"pdf": "http://stub"}')


async def test_a_source_over_the_declared_size_is_not_sent(
    hosts: _Hosts, settings_override: Any
) -> None:
    _with_stub(hosts, settings_override, _stub(lambda r: Response(status_code=500)))
    with pytest.raises(extractors.ExtractionFailed) as e:
        await extractors.extract(b"x" * 1001, name="a.pdf")
    assert e.value.code == "too_large" and ("stub", "/v1/extract") not in hosts.calls


@pytest.mark.parametrize(
    ("status", "body", "kind", "code"),
    [
        (500, b"", extractors.ExtractorUnavailable, None),
        (
            503,
            b'{"error": {"code": "busy", "message": "m"}}',
            extractors.ExtractorUnavailable,
            None,
        ),
        (429, b"", extractors.ExtractorUnavailable, None),
        (407, b"", extractors.ExtractorUnavailable, None),
        (408, b"", extractors.ExtractorUnavailable, None),
        (302, b"", extractors.ExtractorUnavailable, None),
        (204, b"", extractors.ExtractorUnavailable, None),
        (
            422,
            b'{"error": {"code": "corrupt", "message": "bad xref"}}',
            extractors.ExtractionFailed,
            "corrupt",
        ),
        (
            422,
            b'{"error": {"code": "Not A Code!", "message": "m"}}',
            extractors.ExtractionFailed,
            "refused",
        ),
        (400, b"not json", extractors.ExtractionFailed, "refused"),
        (422, b"[" * 60_000, extractors.ExtractionFailed, "refused"),
        (
            422,
            b'{"error": {"code": "format_unavailable", "message": "m"}}',
            extractors.FormatUnavailable,
            None,
        ),
    ],
)
async def test_a_stub_services_answers_map_to_typed_errors(
    hosts: _Hosts, settings_override: Any, status: int, body: bytes, kind: type, code: str | None
) -> None:
    _with_stub(hosts, settings_override, _stub(lambda r: Response(body, status_code=status)))
    with pytest.raises(kind) as e:
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    if code is not None:
        assert e.value.code == code


def _artifact(**changes: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "schema_version": 1,
        "format": "pdf",
        "parser": "stub",
        "parser_version": "1",
        "coverage": {"unit": "pages", "total": 1, "extracted": 1},
        "blocks": [{"id": "b0", "type": "paragraph", "text": "x"}],
    }
    d.update(changes)
    return d


async def test_a_stub_services_artifact_is_read_through_the_contract(
    hosts: _Hosts, settings_override: Any
) -> None:
    good = json.dumps(_artifact()).encode()
    _with_stub(hosts, settings_override, _stub(lambda r: Response(good)))
    a = await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert a.parser == "stub" and a.coverage.complete
    bad = json.dumps(_artifact(format="text")).encode()
    hosts.apps["stub"] = _stub(lambda r: Response(bad))
    with pytest.raises(extractors.ExtractionFailed, match="format") as e:
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert e.value.code == "invalid_artifact" and isinstance(e.value.__cause__, InvalidArtifact)


async def test_an_artifact_over_the_bound_is_refused_while_it_is_read(
    hosts: _Hosts, settings_override: Any
) -> None:
    _with_stub(hosts, settings_override, _stub(lambda r: Response(b"x" * 5000)))
    settings_override(document_extractor_max_artifact_bytes=1024)
    with pytest.raises(extractors.ExtractionFailed) as e:
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert e.value.code == "resource_limit"


def _parse(d: dict[str, Any]) -> Any:
    return parse_artifact(json.dumps(d).encode(), fmt="pdf", max_bytes=1 << 20)


def _nested(depth: int) -> Any:
    value: Any = 1
    for _ in range(depth):
        value = [value]
    return value


def _block(**changes: Any) -> dict[str, Any]:
    return {"id": "b0", "type": "paragraph", "text": "x", **changes}


@pytest.mark.parametrize(
    ("artifact", "why"),
    [
        (_artifact(schema_version=2), "schema_version"),
        (_artifact(schema_version=True), "schema_version"),
        (_artifact(schema_version=1.0), "schema_version"),
        (_artifact(format="text"), "format"),
        (_artifact(parser=""), "parser"),
        (_artifact(blocks={}), "blocks"),
        (_artifact(blocks=["x"]), "blocks"),
        (_artifact(blocks=[_block(type="table")]), "type"),
        (_artifact(blocks=[_block(text=7)]), "text"),
        (_artifact(blocks=[_block(text="\ud800")]), "Unicode"),
        (_artifact(blocks=[_block(), _block()]), "repeats"),
        (_artifact(blocks=[_block(id="")]), "id"),
        (_artifact(blocks=[_block(parent="b9")]), "parent"),
        (_artifact(blocks=[_block(id="b0", parent="b0")]), "parent"),
        (_artifact(blocks=[_block(depth=-1)]), "depth"),
        (_artifact(blocks=[_block(depth=1.5)]), "depth"),
        (_artifact(blocks=[_block(keys="a")]), "keys"),
        (_artifact(blocks=[_block(keys=[1])]), "keys"),
        (_artifact(blocks=[_block(section_path=[None])]), "section_path"),
        (_artifact(blocks=[_block(locator={"line_start": 3, "line_end": 2})]), "line"),
        (_artifact(blocks=[_block(locator={"line_start": 0, "line_end": 2})]), "line"),
        (_artifact(blocks=[_block(locator={"line_start": -1, "line_end": -1})]), "line"),
        (_artifact(blocks=[_block(locator={"char_start": 5, "char_end": 4})]), "char"),
        (_artifact(blocks=[_block(locator={"char_start": 5})]), "char"),
        (_artifact(blocks=[_block(locator={"line_start": "1", "line_end": 1})]), "integer"),
        (_artifact(blocks=[_block(locator=[1])]), "locator"),
        (_artifact(blocks=[_block(attrs={"a": _nested(20)})]), "nests"),
        (_artifact(options=[]), "options"),
        (_artifact(warnings=[1]), "warnings"),
        (_artifact(coverage={"unit": "pages", "total": 1, "extracted": 2}), "extracted"),
        (_artifact(coverage={"unit": "pages", "total": 1, "extracted": -1}), "extracted"),
        (_artifact(coverage={"unit": "", "total": 1, "extracted": 1}), "unit"),
        (
            _artifact(coverage={"unit": "pages", "total": 2, "extracted": 1, "complete": True}),
            "complete",
        ),
        (
            _artifact(
                coverage={
                    "unit": "pages",
                    "total": 1,
                    "extracted": 1,
                    "lost": ["x"],
                    "complete": True,
                }
            ),
            "complete",
        ),
        (
            _artifact(coverage={"unit": "pages", "total": 1, "extracted": 1, "failed": ["x"]}),
            "failed",
        ),
        (_artifact(coverage=None), "coverage"),
        (_artifact(blocks=[_block(keys=["k"] * 10_001)]), "over the 10000"),
        (_artifact(blocks=[_block(section_path=["s"] * 65)]), "over the 64"),
        (_artifact(blocks=[_block(section_path=["s" * 501])]), "over the 500 characters"),
        (_artifact(blocks=[_block(keys=["k" * 1025])]), "over the 1024 characters"),
        (_artifact(schema_version="v" * 10_000), "schema_version"),
    ],
)
def test_an_artifact_that_breaks_the_contract_is_refused(
    artifact: dict[str, Any], why: str
) -> None:
    with pytest.raises(InvalidArtifact, match=why):
        _parse(artifact)


def test_an_artifact_is_refused_before_it_is_decoded_when_too_large_or_not_json() -> None:
    with pytest.raises(InvalidArtifact, match="bytes"):
        parse_artifact(b" " * 2000, fmt="pdf", max_bytes=1000)
    nan = json.dumps(_artifact(attrs={"x": float("nan")})).encode()
    good = json.dumps(_artifact(attrs={"x": 1.5})).encode()
    huge = [
        good.replace(b"1.5", n)
        for n in (b"1e999", b"-1e999", b"1.0e400", b"1" + b"0" * 400, b"9223372036854775808")
    ]
    assert parse_artifact(good, fmt="pdf", max_bytes=1 << 20).attrs == {"x": 1.5}
    edge = good.replace(b"1.5", b"-9223372036854775808")
    assert parse_artifact(edge, fmt="pdf", max_bytes=1 << 20).attrs == {"x": -(2**63)}
    for data in (b"{", b"[" * 100_000, b"[]", nan, *huge):
        with pytest.raises(InvalidArtifact):
            parse_artifact(data, fmt="pdf", max_bytes=1 << 20)


@pytest.mark.parametrize(
    ("locator", "where", "within"),
    [
        ({"char_start": 0, "char_end": 8}, "blocks", True),
        ({"char_start": 0, "char_end": 9}, "blocks", False),
        ({"line_start": 1, "line_end": 9}, "blocks", True),
        ({"line_start": 1, "line_end": 10}, "blocks", False),
        ({"page_start": 1, "page_end": 500}, "blocks", True),
        ({"line_start": 2, "line_end": 10}, "tables", False),
    ],
)
def test_a_line_or_character_range_past_the_original_is_refused(
    locator: dict[str, int], where: str, within: bool
) -> None:
    """An 8-byte original holds at most 8 characters and 9 lines in any
    encoding; pages are not bounded, the server not reading the original."""
    table = {"id": "t0", "name": "t", "columns": [], "rows": []}
    if where == "tables":
        table["locator"] = locator
        a = _parse(_artifact(tables=[table]))
    else:
        a = _parse(_artifact(blocks=[_block(locator=locator)]))
    if within:
        refuse_past_source(a, 8)
    else:
        with pytest.raises(InvalidArtifact, match=rf"{where}\[0\]\.locator: ends past the 8-byte"):
            refuse_past_source(a, 8)


async def test_an_extractor_locator_past_the_original_fails_the_extraction(
    hosts: _Hosts, settings_override: Any
) -> None:
    past = json.dumps(_artifact(blocks=[_block(locator={"line_start": 1, "line_end": 99})]))
    _with_stub(hosts, settings_override, _stub(lambda r: Response(past.encode())))
    with pytest.raises(extractors.ExtractionFailed, match="ends past") as e:
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert e.value.code == "invalid_artifact"


def test_completeness_is_recomputed_and_unknown_fields_are_dropped() -> None:
    a = _parse(
        _artifact(
            coverage={"unit": "pages", "total": 2, "extracted": 1},
            blocks=[_block(locator={"line_start": 1, "line_end": 1, "page": 3}, future=1)],
            newer_field={"x": 1},
        )
    )
    assert not a.coverage.complete
    assert a.blocks[0].locator.to_dict() == {"line_start": 1, "line_end": 1}
    assert "newer_field" not in a.to_dict()


@pytest.mark.parametrize(
    ("name", "media_type", "declared", "fmt"),
    [
        ("a.SQL", "", "", "sql"),
        ("notes", "text/markdown; charset=utf-8", "", "markdown"),
        ("a.md", "application/pdf", "", "markdown"),
        ("README", "", "", "text"),
        ("a.bin", "", "toml", "toml"),
        ("a.doc", "", "text", "text"),
    ],
)
def test_the_format_comes_from_the_declaration_then_the_name_then_the_media_type(
    name: str, media_type: str, declared: str, fmt: str
) -> None:
    assert format_of(name, media_type, declared) == fmt


def test_an_unknown_declared_format_or_a_legacy_name_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown format"):
        format_of("a.txt", declared="docm")
    for name in ("a.doc", "b.XLS", "c.ppt"):
        with pytest.raises(ValueError, match="not supported"):
            format_of(name)


@pytest.mark.parametrize(
    "change",
    [
        {"document_extractor_url": "extractor:8790"},
        {"document_extractor_url": "ftp://extractor"},
        {"document_extractor_url": "http://extractor:87a0"},
        {"document_extractor_url": "http://extractor:99999"},
        {"document_extractor_url": "http://extractor:8790?k=v"},
        {"document_extractor_url": "http://extractor:8790#x"},
        {"document_extractor_url": "http://extractor:8790?"},
        {"document_extractor_url": "http://extractor:8790#"},
        {"document_extractors_json": '{"pdf": "http://xn--a-.com"}'},
        {"document_extractors_json": '{"pdf": "file:///x"}'},
        {"document_extractors_json": '{"pdf": "http://"}'},
        {"document_extractors_json": '{"pdf": 1}'},
        {"document_extractors_json": "[]"},
    ],
)
def test_an_extractor_url_that_is_not_http_is_refused_without_naming_it(
    change: dict[str, str],
) -> None:
    from server.settings import Settings

    with pytest.raises(ValueError, match="LOOM_DOCUMENT_EXTRACTOR|document_extractors_json") as e:
        Settings(**change)  # type: ignore[arg-type]
    assert "file:///x" not in str(e.value) and "extractor:8790" not in str(e.value)


async def test_the_client_takes_the_calls_timeout_and_its_token_from_the_settings(
    settings_override: Any,
) -> None:
    settings_override(document_extractor_token=TOKEN)
    async with extractors._client("http://ref", 0.5) as client:
        assert client.timeout.read == client.timeout.connect == 0.5
        assert client.headers["authorization"] == f"Bearer {TOKEN}"
    settings_override(document_extractor_token="")
    async with extractors._client("http://ref", 0.5) as client:
        assert "authorization" not in client.headers


async def test_each_service_gets_its_own_token_when_one_is_set(
    hosts: _Hosts, settings_override: Any
) -> None:
    seen: list[str] = []

    def record(r: Request) -> Response:
        seen.append(r.headers.get("authorization", ""))
        return Response(json.dumps(_artifact()).encode())

    _with_stub(hosts, settings_override, _stub(record))
    settings_override(document_extractor_tokens_json='{"http://stub/": "' + "p" * 24 + '"}')
    await extractors.extract(b"%PDF-1.7", name="a.pdf")
    await extractors.extract(b"# a", name="a.md")  # the reference service, the shared token
    assert seen == [f"Bearer {'p' * 24}"]
    settings_override(document_extractor_token="", document_extractor_tokens_json="{}")
    await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert seen[-1] == "", "no token, no Authorization header"


@pytest.mark.parametrize(
    "tokens",
    ['{"http://PDF-x:8080": "t"}', '{"http://pdf-x:8081": "t"}', '{"http://pdf-x:8080": 5}'],
)
def test_a_token_for_no_configured_url_or_not_a_string_is_refused_at_load(tokens: str) -> None:
    from server.settings import Settings

    with pytest.raises(ValueError, match="LOOM_DOCUMENT_EXTRACTOR_TOKENS_JSON|strings"):
        Settings(
            document_extractors_json='{"pdf": "http://pdf-x:8080"}',
            document_extractor_tokens_json=tokens,
        )


def _ref_without_parquet(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reference service as a build without pyarrow: it does not declare Parquet."""
    declared = {f: o for f, o in service._FORMAT_OPTIONS.items() if f != "parquet"}
    monkeypatch.setattr(service, "_FORMAT_OPTIONS", declared)


async def test_a_format_routed_only_by_media_type_is_available(
    hosts: _Hosts, settings_override: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ref_without_parquet(monkeypatch)
    hosts.apps["stub"] = _stub(lambda r: Response(status_code=500), formats=["parquet"])
    settings_override(document_extractors_json='{"application/vnd.apache.parquet": "http://stub"}')
    assert (await extractors.available_formats())["parquet"] == "http://stub"


async def test_a_response_dripped_past_the_timeout_is_unavailable(
    hosts: _Hosts, settings_override: Any
) -> None:
    import asyncio

    from starlette.responses import StreamingResponse

    async def drip() -> Any:
        for _ in range(100):
            yield b" "
            await asyncio.sleep(0.05)

    _with_stub(hosts, settings_override, _stub(lambda r: StreamingResponse(drip())))
    settings_override(document_extractor_timeout_s=0.3)
    with pytest.raises(extractors.ExtractorUnavailable, match="timeout"):
        await extractors.extract(b"%PDF-1.7", name="a.pdf")


async def test_capabilities_nested_too_deep_are_unavailable_and_declare_nothing(
    hosts: _Hosts, settings_override: Any
) -> None:
    async def deep(request: Request) -> Response:
        return Response(b"[" * 60_000)

    hosts.apps["stub"] = Starlette(routes=[Route("/v1/capabilities", deep)])
    settings_override(document_extractors_json='{"pdf": "http://stub"}')
    with pytest.raises(extractors.ExtractorUnavailable, match="RecursionError"):
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert "pdf" not in await extractors.available_formats()


async def test_a_deep_toml_value_from_the_reference_extractor_passes_the_contract(
    hosts: _Hosts,
) -> None:
    a = await extractors.extract(
        b"a = " + b"[" * 20 + b"1" + b"]" * 20 + b"\nb = [[1]]\n", name="c.toml"
    )
    deep, shallow = a.blocks
    assert deep.attrs == {"value_type": "array"} and deep.text.startswith("a = [[[")
    assert shallow.attrs == {"value_type": "array", "value": [[1]]}


async def test_a_formats_own_route_hides_its_media_types_when_listing_too(
    hosts: _Hosts, settings_override: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ref_without_parquet(monkeypatch)
    hosts.apps["stub"] = _stub(lambda r: Response(status_code=500), formats=["parquet"])
    settings_override(
        document_extractors_json='{"parquet": "http://ref", "application/vnd.apache.parquet": "http://stub"}'
    )
    assert "parquet" not in await extractors.available_formats(), "extract would send it to ref"
    assert extractors.endpoint_for("parquet", "application/vnd.apache.parquet") == "http://ref"


async def test_a_media_type_route_key_is_read_as_routing_reads_it(
    hosts: _Hosts, settings_override: Any
) -> None:
    settings_override(
        document_extractor_url="",
        document_extractors_json='{"Text/Markdown; charset=x": "http://ref"}',
    )
    assert (await extractors.available_formats()) == {"markdown": "http://ref"}
    a = await extractors.extract(b"# a", name="notes", media_type="text/markdown")
    assert a.format == "markdown"


@pytest.mark.parametrize("key", ["PDF", "markdwon", "image/png", ""])
def test_a_route_key_that_names_no_format_is_refused_at_load(key: str) -> None:
    from server.settings import Settings

    with pytest.raises(ValueError, match="neither a document format"):
        Settings(document_extractors_json=json.dumps({key: "http://x"}))


def test_two_spellings_of_one_media_type_route_are_refused_at_load() -> None:
    from server.settings import Settings

    with pytest.raises(ValueError, match="routes 'text/markdown' again"):
        Settings(
            document_extractors_json=json.dumps(
                {"text/markdown": "http://a", "Text/Markdown; charset=utf-8": "http://b"}
            )
        )


def test_two_spellings_of_one_token_url_are_refused_at_load() -> None:
    from server.settings import Settings

    with pytest.raises(ValueError, match="entry 2 names the URL of an earlier entry"):
        Settings(
            document_extractor_url="http://x",
            document_extractor_tokens_json='{"http://x": "' + "a" * 24 + '", "http://x/": "b"}',
        )


async def test_an_unavailable_answer_with_a_long_body_is_still_unavailable(
    hosts: _Hosts, settings_override: Any
) -> None:
    page = b"<html>" + b"x" * 5000 + b"</html>"
    _with_stub(hosts, settings_override, _stub(lambda r: Response(page, status_code=502)))
    settings_override(document_extractor_max_artifact_bytes=1024)
    with pytest.raises(extractors.ExtractorUnavailable, match="502"):
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    long_refusal = b'{"error": {"code": "corrupt", "message": "' + b"m" * 70_000 + b'"}}'
    hosts.apps["stub"] = _stub(lambda r: Response(long_refusal, status_code=422))
    with pytest.raises(extractors.ExtractionFailed) as e:
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert e.value.code == "refused", "an error body past its bound is read as no body"


def test_checking_long_keys_over_a_wide_list_is_linear() -> None:
    wide = _artifact(attrs={"k" * 2_000_000: [0] * 1_000_000})
    data = json.dumps(wide).encode()
    start = time.perf_counter()
    a = parse_artifact(data, fmt="pdf", max_bytes=1 << 26)
    assert len(a.attrs) == 1 and time.perf_counter() - start < 10


def test_a_refused_value_is_not_repeated_whole_in_the_error() -> None:
    with pytest.raises(InvalidArtifact) as e:
        _parse(_artifact(schema_version="v" * 10_000))
    assert len(str(e.value)) < 200


def test_the_windows_of_a_long_block_share_its_keys_and_chunk_in_linear_time() -> None:
    from server.knowledge.domain.extract import structural

    text = ("word " * 15 + "\n") * 13_000  # about 1 MB, about 800 windows
    keys = [f"k{i}" for i in range(10_000)]
    big = _artifact(blocks=[_block(text=text, keys=keys, section_path=["s"] * 64)])
    a = parse_artifact(json.dumps(big).encode(), fmt="pdf", max_bytes=1 << 26)
    start = time.perf_counter()
    chunks = structural.chunk_artifact(a, spec=window_spec(300))
    assert time.perf_counter() - start < 5 and len(chunks) > 500
    assert all(c.keys is chunks[0].keys for c in chunks) and len(chunks[0].keys) == 10_000
    assert _parse(_artifact(blocks=[_block(keys=["a", "b", "a"])])).blocks[0].keys == ("a", "b")


async def test_a_listing_reads_an_unreachable_service_once(
    hosts: _Hosts, settings_override: Any
) -> None:
    settings_override(document_extractor_url="http://gone")
    assert await extractors.available_formats() == {}
    assert hosts.calls == [("gone", "/v1/capabilities")]


@pytest.mark.parametrize("version", [True, 1.0, "1"])
def test_capabilities_of_a_contract_version_that_is_not_the_integer_1_are_refused(
    version: Any,
) -> None:
    body = {"contract_version": version, "extractor": {"name": "x"}, "max_bytes": 1, "formats": []}
    with pytest.raises(ValueError, match="contract_version"):
        extractors._capabilities(json.dumps(body).encode())


async def test_the_reference_transcriber_declares_audio_and_video_with_their_media(
    tmp_path: Path,
) -> None:
    from loom_extractor.stt.config import SttConfig
    from loom_extractor.stt.profiles import declared_by_profile

    stt = SttConfig(models_dir=tmp_path, work_dir=tmp_path)
    app = service.create_app(service.Config(token=TOKEN, stt=stt), declared_by_profile(stt))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        r = await c.get("/v1/capabilities", headers={"Authorization": f"Bearer {TOKEN}"})
    caps = extractors._capabilities(r.content)
    assert (caps.name, caps.formats) == ("loom-transcriber", frozenset({"audio", "video"}))
    audio = caps.media["audio"]
    assert audio == caps.media["video"]
    assert (audio.backend, audio.max_media_seconds, audio.speakers) == ("local", 7_200, True)
    assert audio.options == ("language", "diarize", "max_media_seconds", "deadline_factor")


async def test_a_listing_logs_no_credential_of_a_service_it_cannot_read(
    hosts: _Hosts, settings_override: Any, caplog: pytest.LogCaptureFixture
) -> None:
    settings_override(document_extractor_url="http://user:pass@gone:8790/x?key=k")
    assert await extractors.available_formats() == {}
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "http://gone:8790" in logged
    assert "pass" not in logged and "key=k" not in logged


def test_a_logged_origin_keeps_an_ipv6_hosts_brackets_and_drops_user_info() -> None:
    assert extractors._origin("http://u:p@[fd00::1]:8790/x") == "http://[fd00::1]:8790"


@pytest.mark.parametrize(
    ("status", "path"), [(200, "/v1/extract"), (422, "/v1/extract"), (200, "/v1/capabilities")]
)
async def test_a_compressed_answer_is_unavailable_and_never_inflated(
    hosts: _Hosts, settings_override: Any, status: int, path: str
) -> None:
    """A compressing proxy in front of the service: out of contract, so retried
    later, and no source refused for it."""
    import gzip

    bomb = gzip.compress(b" " * 10_000_000)
    seen: list[str] = []

    def gzipped(request: Request) -> Response:
        seen.append(request.headers.get("accept-encoding", ""))
        return Response(bomb, status_code=status, headers={"Content-Encoding": "gzip"})

    async def capabilities(request: Request) -> Response:
        return gzipped(request)

    app = _stub(gzipped)
    if path == "/v1/capabilities":
        app = Starlette(routes=[Route("/v1/capabilities", capabilities)])
    hosts.apps["stub"] = app
    settings_override(document_extractors_json='{"pdf": "http://stub"}')
    with pytest.raises(extractors.ExtractorUnavailable, match="'gzip' encoding"):
        await extractors.extract(b"%PDF-1.7", name="a.pdf")
    assert seen and set(seen) == {"identity"}


# ---- audio and video: a transcriber's route, its declarations and a streamed call ----

_MEDIA_BLOCK: dict[str, Any] = {
    "speakers": True,
    "word_times": True,
    "word_confidence": True,
    "languages": ["en"],
    "max_media_seconds": 7_200,
    "backend": "local",
    "model": "transducer-0.6b-int8",
    "profile": "cpu",
}
_MEDIA_OPTIONS = ["language", "diarize", "max_media_seconds", "deadline_factor"]
_TRANSCRIBER = [
    {"format": f, "options": _MEDIA_OPTIONS, "media": _MEDIA_BLOCK} for f in ("audio", "video")
]


def _transcript_artifact(fmt: str = "audio") -> bytes:
    turn = {"speaker": "Speaker 1", "start": 0, "end": 2, "text": "hello"}
    return json.dumps(
        {
            "schema_version": 1,
            "format": fmt,
            "parser": "stub-transcriber",
            "parser_version": "1",
            "coverage": {"unit": "seconds", "total": 2, "extracted": 2, "lost": ["speakers"]},
            "blocks": [],
            "transcript": {"turns": [turn]},
        }
    ).encode()


def _with_transcriber(
    hosts: _Hosts,
    settings_override: Any,
    extract: Callable[[Request], Response | Awaitable[Response]],
    entries: list[dict[str, Any]] = _TRANSCRIBER,
) -> None:
    """A transcriber declaring `entries`, whose /v1/extract runs `extract`, as the
    route of audio and video."""
    hosts.apps["stt"] = _stub(extract, entries=entries)
    settings_override(document_extractors_json='{"audio": "http://stt", "video": "http://stt"}')


async def _chunks(*parts: bytes) -> Any:
    for part in parts:
        yield part


@pytest.mark.parametrize(
    "routes",
    [{"audio": "http://stt", "video": "http://stt"}, {"audio/mpeg": "http://stt"}],
)
def test_a_media_format_or_its_media_type_is_a_route_key(routes: dict[str, str]) -> None:
    from server.settings import Settings

    loaded = Settings(document_extractors_json=json.dumps(routes))
    assert loaded.document_extractor_routes() == routes


def test_a_media_type_that_names_no_format_is_still_refused_at_load() -> None:
    from server.settings import Settings

    with pytest.raises(ValueError, match="neither a document format, a media format"):
        Settings(document_extractors_json='{"audio/x-unknown": "http://stt"}')


def test_audio_and_video_never_go_to_the_default_extractor(settings_override: Any) -> None:
    settings_override(document_extractor_url="http://ref", document_extractors_json="{}")
    assert extractors.endpoint_for("audio") == "" and extractors.endpoint_for("video") == ""
    assert extractors._endpoints("audio") == []
    settings_override(document_extractors_json='{"audio": "http://stt/"}')
    assert extractors.endpoint_for("audio") == "http://stt"
    assert extractors.endpoint_for("video", "video/mp4") == ""
    settings_override(document_extractors_json='{"audio/ogg": "http://stt"}')
    assert extractors.endpoint_for("audio", "Audio/OGG; codecs=opus") == "http://stt"
    assert extractors.endpoint_for("audio", "audio/mpeg") == ""
    assert extractors._endpoints("audio") == ["http://stt"]
    # A media type's route is for its own format only.
    assert extractors.endpoint_for("video", "audio/ogg") == ""


def _declared(*entries: dict[str, Any]) -> extractors.Capabilities:
    body = {"contract_version": 1, "extractor": {"name": "x"}, "max_bytes": 10, "formats": entries}
    return extractors._capabilities(json.dumps(body).encode())


def test_a_valid_media_entry_declares_its_format_with_what_it_delivers() -> None:
    caps = _declared({"format": "audio", "options": _MEDIA_OPTIONS, "media": _MEDIA_BLOCK})
    assert caps.formats == frozenset({"audio"}) and set(caps.media) == {"audio"}
    assert caps.media["audio"].model == "transducer-0.6b-int8"


def _block_without(key: str) -> dict[str, Any]:
    return {k: v for k, v in _MEDIA_BLOCK.items() if k != key}


@pytest.mark.parametrize(
    "entry",
    [
        {"format": "audio", "options": _MEDIA_OPTIONS, "media": _block_without("model")},
        {
            "format": "audio",
            "options": _MEDIA_OPTIONS,
            "media": _MEDIA_BLOCK | {"max_media_seconds": 0},
        },
        {"format": "audio", "options": _MEDIA_OPTIONS, "media": _MEDIA_BLOCK | {"backend": "x"}},
        {"format": "audio", "options": _MEDIA_OPTIONS, "media": _MEDIA_BLOCK | {"languages": []}},
        {"format": "audio", "options": ["language", "diarize"], "media": _MEDIA_BLOCK},
        # A transcriber older than its server declares no media.
        {"format": "audio", "options": _MEDIA_OPTIONS},
    ],
)
def test_an_invalid_or_missing_media_block_leaves_the_format_undeclared(
    entry: dict[str, Any],
) -> None:
    caps = _declared(entry, {"format": "pdf"})
    assert caps.formats == frozenset({"pdf"}) and caps.media == {}


async def test_a_media_route_is_what_its_transcriber_declares(
    hosts: _Hosts, settings_override: Any
) -> None:
    assert await extractors.media_route("audio") is None, "no route"
    only_video = [{"format": "video", "options": _MEDIA_OPTIONS, "media": _MEDIA_BLOCK}]
    _with_transcriber(hosts, settings_override, lambda r: Response(), only_video)
    assert await extractors.media_route("audio") is None, "routed, not declared"
    video = await extractors.media_route("video")
    assert video is not None and video.profile == "cpu"
    settings_override(document_extractors_json='{"audio/mpeg": "http://stt"}')
    assert await extractors.media_route("video", "audio/mpeg") is None
    extractors._declared.clear()
    hosts.apps["stt"] = _stub(lambda r: Response(), entries=_TRANSCRIBER, capabilities_status=500)
    with pytest.raises(extractors.ExtractorUnavailable, match="500"):
        await extractors.media_route("audio", "audio/mpeg")


async def test_a_stream_is_sent_with_its_size_and_read_back_as_a_transcript(
    hosts: _Hosts, settings_override: Any
) -> None:
    seen: list[tuple[str, bytes, dict[str, str]]] = []

    async def record(r: Request) -> Response:
        seen.append((r.headers["content-length"], await r.body(), dict(r.query_params)))
        return Response(_transcript_artifact())

    _with_transcriber(hosts, settings_override, record)
    a = await extractors.extract(
        _chunks(b"abc", b"", b"defg"),
        size=7,
        name="media.audio",
        media_type="audio/mpeg",
        declared_format="audio",
        options={"max_media_seconds": "60"},
    )
    assert seen == [
        ("7", b"abcdefg", {"max_media_seconds": "60", "format": "audio", "name": "media.audio"})
    ]
    assert a.format == "audio" and a.blocks == () and a.transcript is not None
    assert a.coverage.lost == ("speakers",)


@pytest.mark.parametrize("parts", [(b"abc", b"defgh"), (b"abc", b"def")])
async def test_a_stream_longer_or_shorter_than_its_size_fails_the_call(
    hosts: _Hosts, settings_override: Any, parts: tuple[bytes, ...]
) -> None:
    async def read(r: Request) -> Response:
        await r.body()
        return Response(_transcript_artifact())

    _with_transcriber(hosts, settings_override, read)
    with pytest.raises(extractors.SourceSizeMismatch):
        await extractors.extract(_chunks(*parts), size=7, name="m", declared_format="audio")


async def _failing(error: Exception) -> Any:
    yield b"abc"
    raise error


@pytest.mark.parametrize("error", [httpx.ReadError("reset"), TimeoutError()])
async def test_a_stream_that_fails_is_the_sources_failure_not_the_transcribers(
    hosts: _Hosts, settings_override: Any, error: Exception
) -> None:
    """A download feeding the call fails midway: an HTTP error or a timeout of its own
    is never read as an unreachable or slow transcriber, which is retried for free."""

    async def read(r: Request) -> Response:
        await r.body()
        return Response(_transcript_artifact())

    _with_transcriber(hosts, settings_override, read)
    with pytest.raises(extractors.SourceReadFailed, match=type(error).__name__) as e:
        await extractors.extract(_failing(error), size=7, name="m", declared_format="audio")
    assert not isinstance(e.value, extractors.ExtractorUnavailable)


async def test_a_size_that_is_not_the_bytes_given_or_a_stream_without_one_is_refused() -> None:
    with pytest.raises(ValueError, match="size 3"):
        await extractors.extract(b"ab", size=3, name="a.md")
    with pytest.raises(ValueError, match="with its size"):
        await extractors.extract(_chunks(b"ab"), name="m", declared_format="audio")


async def test_a_calls_own_timeout_bounds_it_in_place_of_the_setting(
    hosts: _Hosts, settings_override: Any
) -> None:
    import asyncio

    async def hold(r: Request) -> Response:
        await asyncio.sleep(5)
        return Response(_transcript_artifact())

    _with_transcriber(hosts, settings_override, hold)
    settings_override(document_extractor_timeout_s=60.0)
    started = time.monotonic()
    with pytest.raises(extractors.ExtractorUnavailable, match="timeout"):
        await extractors.extract(
            b"abc", name="m", declared_format="audio", options={}, timeout_s=0.2
        )
    assert time.monotonic() - started < 3


@pytest.mark.parametrize(("header", "wait"), [("45", 45), (None, 30), ("9999", 300), ("0", 1)])
async def test_a_busy_transcriber_says_how_long_to_wait(
    hosts: _Hosts, settings_override: Any, header: str | None, wait: float
) -> None:
    headers = {"Retry-After": header} if header is not None else {}
    busy = Response(b"", status_code=429, headers=headers)
    _with_transcriber(hosts, settings_override, lambda r: busy)
    with pytest.raises(extractors.ExtractorBusy) as e:
        await extractors.extract(b"abc", name="m", declared_format="audio")
    assert e.value.retry_after_s == wait
    assert isinstance(e.value, extractors.ExtractorUnavailable)


@pytest.mark.parametrize(
    "code",
    ["too_long", "no_speech", "corrupt", "format_mismatch", "unsupported_format", "resource_limit"],
)
async def test_a_transcribers_refusal_keeps_its_code(
    hosts: _Hosts, settings_override: Any, code: str
) -> None:
    body = json.dumps({"error": {"code": code, "message": "m"}}).encode()
    _with_transcriber(hosts, settings_override, lambda r: Response(body, 422))
    with pytest.raises(extractors.ExtractionFailed) as e:
        await extractors.extract(b"abc", name="m", declared_format="video")
    assert e.value.code == code


async def test_a_transcription_past_its_deadline_is_unavailable(
    hosts: _Hosts, settings_override: Any
) -> None:
    body = b'{"error": {"code": "timeout", "message": "the job ran past its deadline"}}'
    _with_transcriber(hosts, settings_override, lambda r: Response(body, 503))
    with pytest.raises(extractors.ExtractorUnavailable, match="503") as e:
        await extractors.extract(b"abc", name="m", declared_format="audio")
    assert not isinstance(e.value, extractors.ExtractorBusy)


async def test_a_media_name_without_a_declared_format_goes_to_no_service(
    hosts: _Hosts, settings_override: Any
) -> None:
    """Audio and video are sent only as the format a caller declared, with the bound the
    call carries: a name alone sends no byte to any service."""
    _with_transcriber(hosts, settings_override, lambda r: Response())
    assert format_of("talk.mp3") == "audio"
    with pytest.raises(extractors.ExtractionFailed) as e:
        await extractors.extract(b"ID3\x04\x00", name="talk.mp3", media_type="audio/mpeg")
    assert e.value.code == "unsupported_format"
    assert not [call for call in hosts.calls if call[1] == "/v1/extract"]
