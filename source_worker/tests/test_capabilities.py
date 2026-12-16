"""The capabilities route against scripted upstreams: what a server advertises and what
the profile maps become eight closed words, and nothing but the session's opening and
the tool discovery is sent."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from loom_source_worker.credential_store import CredentialRecord
from loom_source_worker.mcp_client import MCPToolMapping
from loom_source_worker.protocol import (
    AccountGrant,
    CapabilityReport,
    ReadBinding,
    ReadGrant,
    issue_account_grant,
    issue_read_grant,
)
from loom_source_worker.read_service import ReadFailure
from pydantic import ValidationError
from test_listing import _OTHER_TOOL, _SEARCH, _SEARCH_TOOL, _config, _refused, _Upstream, _Worker

_PATH = "/v1/capabilities"
_KEYS = [
    "listing",
    "search",
    "revisions",
    "removal_evidence",
    "subscriptions",
    "list_changes",
    "complete_enumeration",
    "document_permissions",
]
_READ_INPUT = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
_READ_OUTPUT = {"type": "object", "properties": {"text": {"type": "string"}}}
_READ = MCPToolMapping(
    name="read", input_schema=_READ_INPUT, output_schema=_READ_OUTPUT, argument_name="id"
)
_READ_TOOL = {"name": "read", "inputSchema": _READ_INPUT, "outputSchema": _READ_OUTPUT}
_SUBSCRIBING = {"resources": {"subscribe": True, "listChanged": True}}
# A server that lists tools advertises them: a search mapping alone is looked for only there.
_TOOLED: dict[str, Any] = _SUBSCRIBING | {"tools": {}}
_PLAIN_TOOLED: dict[str, Any] = {"resources": {}, "tools": {}}
_BOTH: dict[str, Any] = {"read": _READ, "search": _SEARCH}
# Every kind of server and profile the tests script: what the server advertises, the
# tools it lists and the profile's mappings.
_SERVERS: dict[str, tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]] = {
    "resources that subscribe": (_SUBSCRIBING, [], {}),
    "plain resources": ({"resources": {}}, [], {}),
    "no resources, nothing mapped": ({"tools": {}}, [], {}),
    "mapped read and search": ({"tools": {}}, [_READ_TOOL, _SEARCH_TOOL], _BOTH),
    "mapped read on resources": (_SUBSCRIBING, [_READ_TOOL], {"read": _READ}),
    "search on resources": (_TOOLED, [_SEARCH_TOOL], {"search": _SEARCH}),
}


def _served(
    monkeypatch: pytest.MonkeyPatch,
    advertised: dict[str, Any],
    tools: list[dict[str, Any]] | None = None,
    **mappings: Any,
) -> tuple[_Worker, _Upstream]:
    """The worker over one account of a server that advertises `advertised` and lists
    `tools`, read through a profile with `mappings`."""
    upstream = _Upstream()
    upstream.capabilities = advertised
    upstream.handlers = {"tools/list": lambda params: {"tools": [_OTHER_TOOL, *(tools or [])]}}
    return _Worker(monkeypatch, upstream, _config(**mappings)), upstream


def _grant(worker: _Worker, *, lifetime: int = 10) -> str:
    grant = AccountGrant(
        request_id=uuid4(), operation="capabilities", binding=worker.binding, query="", cursor=None
    )
    return issue_account_grant(grant, issuer="loom", key=worker.key, lifetime_seconds=lifetime)


async def _report(worker: _Worker) -> dict[str, str]:
    """The eight words of one answered call."""
    answer = await worker.post(_grant(worker), _PATH)
    assert answer.status_code == 200, answer.text
    assert answer.headers["Cache-Control"] == "no-store"
    body = answer.json()
    assert set(body) == {"status", "request_id", "capabilities"} and body["status"] == "ok"
    UUID(body["request_id"])
    assert list(body["capabilities"]) == _KEYS
    return dict(body["capabilities"])


@pytest.mark.asyncio
async def test_a_resource_server_with_subscriptions_reports_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _ = _served(monkeypatch, _SUBSCRIBING)
    assert await _report(worker) == {
        "listing": "supported",
        "search": "unsupported",
        "revisions": "unsupported",
        "removal_evidence": "unsupported",
        "subscriptions": "supported",
        "list_changes": "supported",
        "complete_enumeration": "unknown",
        "document_permissions": "unsupported",
    }


@pytest.mark.asyncio
async def test_a_resource_server_without_them_reports_neither(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for advertised in ({}, {"subscribe": False, "listChanged": False}, {"subscribe": None}):
        worker, _ = _served(monkeypatch, {"resources": advertised})
        report = await _report(worker)
        assert (report["subscriptions"], report["list_changes"]) == ("unsupported",) * 2
        assert (report["listing"], report["complete_enumeration"]) == ("supported", "unknown")
    # Each is reported for itself.
    worker, _ = _served(monkeypatch, {"resources": {"subscribe": True}})
    report = await _report(worker)
    assert (report["subscriptions"], report["list_changes"]) == ("supported", "unsupported")


@pytest.mark.asyncio
async def test_a_server_with_no_resources_and_no_mapping_reports_nothing_supported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _ = _served(monkeypatch, {"tools": {}})
    report = await _report(worker)
    assert set(report.values()) == {"unsupported"}


@pytest.mark.asyncio
async def test_a_tool_server_reports_search_and_no_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _ = _served(monkeypatch, {"tools": {}}, [_READ_TOOL, _SEARCH_TOOL], **_BOTH)
    report = await _report(worker)
    assert report["search"] == "supported"
    assert (report["listing"], report["complete_enumeration"]) == ("unsupported",) * 2


@pytest.mark.asyncio
async def test_a_mapped_profile_on_a_server_with_resources_reports_no_listing_and_no_subscriptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _ = _served(monkeypatch, _SUBSCRIBING, [_READ_TOOL], read=_READ)
    report = await _report(worker)
    for key in ("listing", "subscriptions", "list_changes", "complete_enumeration"):
        assert report[key] == "unsupported", key
    # A profile that only searches by a tool still reads resources by the protocol's call.
    searching, _ = _served(monkeypatch, _TOOLED, [_SEARCH_TOOL], search=_SEARCH)
    report = await _report(searching)
    assert [report[key] for key in ("listing", "search", "subscriptions")] == ["supported"] * 3


@pytest.mark.asyncio
async def test_a_mapped_search_tool_that_is_absent_or_changed_is_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changed_input = _SEARCH_TOOL | {"inputSchema": {"type": "object"}}
    changed_output = _SEARCH_TOOL | {"outputSchema": {"type": "object"}}
    # Its schemas equal the mapping; its description alone passes the profile's data bound.
    oversize = _SEARCH_TOOL | {"description": "y" * 1_000_001}
    for listed in ([], [changed_input], [changed_output], [oversize]):
        worker, upstream = _served(monkeypatch, _PLAIN_TOOLED, listed, search=_SEARCH)
        report = await _report(worker)
        # The call is answered: only the search word says the tool is not there.
        assert (report["search"], report["listing"]) == ("unsupported", "supported"), listed
        assert upstream.calls("tools/list") == 1
    worker, _ = _served(monkeypatch, _PLAIN_TOOLED, [_SEARCH_TOOL], search=_SEARCH)
    assert (await _report(worker))["search"] == "supported"


@pytest.mark.asyncio
async def test_a_search_mapping_on_a_server_without_tools_reports_search_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, upstream = _served(monkeypatch, {"resources": {}}, search=_SEARCH)
    # A server that advertises no tools answers no tool list, so none is asked of it.
    upstream.handlers = {}
    report = await _report(worker)
    assert (report["listing"], report["search"]) == ("supported", "unsupported")
    assert upstream.sent == ["initialize", "notifications/initialized"]
    # A mapped read tool is still looked for, and its absence fails the call as a read's.
    reading, asked = _served(monkeypatch, {"resources": {}}, **_BOTH)
    _refused(await reading.post(_grant(reading), _PATH), 422, "unsupported")
    assert asked.calls("tools/list") == 1


@pytest.mark.asyncio
async def test_a_mapped_read_tool_that_is_absent_fails_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changed = _READ_TOOL | {"inputSchema": {"type": "object"}}
    for listed in ([_SEARCH_TOOL], [changed, _SEARCH_TOOL]):
        worker, upstream = _served(monkeypatch, {"tools": {}}, listed, **_BOTH)
        _refused(await worker.post(_grant(worker), _PATH), 422, "unsupported")
        assert upstream.calls("tools/list") == 1
    worker, _ = _served(monkeypatch, {"tools": {}}, [_READ_TOOL, _SEARCH_TOOL], **_BOTH)
    assert (await _report(worker))["search"] == "supported"


@pytest.mark.asyncio
async def test_a_revision_field_in_the_read_mapping_reports_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, _ = _served(monkeypatch, {"tools": {}}, [_READ_TOOL], read=_READ)
    assert (await _report(worker))["revisions"] == "unsupported"
    revised = MCPToolMapping(
        name="read",
        input_schema=_READ_INPUT,
        output_schema=_READ_OUTPUT,
        argument_name="id",
        revision_path=("rev",),
    )
    worker, _ = _served(monkeypatch, {"tools": {}}, [_READ_TOOL], read=revised)
    assert (await _report(worker))["revisions"] == "supported"


@pytest.mark.asyncio
async def test_a_read_only_hint_changes_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    claims = "Searches every document, lists them all and says who may see each one."
    plain = [_READ_TOOL, _SEARCH_TOOL]
    hinted = [
        tool | {"description": claims, "annotations": {"readOnlyHint": hint, "title": claims}}
        for tool, hint in zip(plain, (True, False), strict=True)
    ]
    reports = []
    for listed in (plain, hinted):
        worker, _ = _served(monkeypatch, {"tools": {}}, listed, **_BOTH)
        reports.append(await _report(worker))
    assert reports[0] == reports[1]
    assert reports[0]["search"] == "supported"
    # A hint on a server that lists no search tool promises nothing either.
    worker, _ = _served(monkeypatch, {"tools": {}}, [hinted[0]], **_BOTH)
    assert (await _report(worker))["search"] == "unsupported"


@pytest.mark.asyncio
@pytest.mark.parametrize("server", sorted(_SERVERS))
async def test_document_permissions_are_never_supported(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    advertised, tools, mappings = _SERVERS[server]
    worker, _ = _served(monkeypatch, advertised, tools, **mappings)
    assert (await _report(worker))["document_permissions"] == "unsupported"


@pytest.mark.asyncio
@pytest.mark.parametrize("server", sorted(_SERVERS))
async def test_complete_enumeration_is_never_supported(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    advertised, tools, mappings = _SERVERS[server]
    worker, _ = _served(monkeypatch, advertised, tools, **mappings)
    report = await _report(worker)
    expected = "unknown" if report["listing"] == "supported" else "unsupported"
    assert report["complete_enumeration"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("server", sorted(_SERVERS))
async def test_removal_evidence_is_never_supported(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    advertised, tools, mappings = _SERVERS[server]
    worker, _ = _served(monkeypatch, advertised, tools, **mappings)
    assert (await _report(worker))["removal_evidence"] == "unsupported"


def test_a_report_never_holds_a_word_its_key_cannot() -> None:
    words = dict.fromkeys(_KEYS, "unsupported")
    CapabilityReport(**words)
    for claim in (
        {"removal_evidence": "supported"},
        {"document_permissions": "supported"},
        {"complete_enumeration": "supported"},
        {"complete_enumeration": "unknown"},  # without a listing
        {"listing": "supported"},  # without the unknown enumeration
        {"listing": "unknown"},
        {"search": "yes"},
        {"pagination": "supported"},
    ):
        with pytest.raises(ValidationError):
            CapabilityReport(**(words | claim))


@pytest.mark.asyncio
async def test_only_initialize_and_tool_discovery_are_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opening = ["initialize", "notifications/initialized"]
    # The scripted upstream answers no other method: a listing, a read, a tool call or a
    # subscription would fail the call.
    worker, upstream = _served(monkeypatch, _SUBSCRIBING)
    await _report(worker)
    assert upstream.sent == opening
    mapped, tooled = _served(monkeypatch, _SUBSCRIBING, [_READ_TOOL, _SEARCH_TOOL], **_BOTH)
    await _report(mapped)
    assert tooled.sent == [*opening, "tools/list"]
    searching, searched = _served(monkeypatch, _TOOLED, [_SEARCH_TOOL], search=_SEARCH)
    await _report(searching)
    assert searched.sent == [*opening, "tools/list"]


@pytest.mark.asyncio
async def test_a_grant_of_another_kind_is_refused_on_each_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, upstream = _served(monkeypatch, {"resources": {}}, [_SEARCH_TOOL], search=_SEARCH)
    read = ReadBinding(
        **worker.binding.model_dump(),
        source_id=uuid4(),
        selection_generation=1,
        resource_id="urn:fixture:doc",
    )
    for operation in ("live", "check_access"):
        grant = ReadGrant(request_id=uuid4(), operation=operation, binding=read)
        token = issue_read_grant(grant, issuer="loom", key=worker.key, lifetime_seconds=10)
        _refused(await worker.post(token, _PATH), 403, "denied")
    for token in (worker.grant(), worker.grant("alpha")):  # a listing and a search
        _refused(await worker.post(token, _PATH), 403, "denied")
    for path in ("/v1/live", "/v1/check-access", "/v1/list"):
        _refused(await worker.post(_grant(worker), path), 403, "denied")
    assert upstream.sent == []
    await _report(worker)


@pytest.mark.asyncio
async def test_a_capabilities_grant_with_a_query_or_a_cursor_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, upstream = _served(monkeypatch, {"resources": {}})
    for fields in ({"query": "alpha"}, {"cursor": "page-2"}, {"cursor": ""}):
        with pytest.raises(ValidationError):
            AccountGrant.model_validate(
                {"request_id": uuid4(), "operation": "capabilities", "query": "", "cursor": None}
                | fields
                | {"binding": worker.binding}
            )
        signed = worker.signed(operation="capabilities", **fields)
        _refused(await worker.post(signed, _PATH), 403, "denied")
    assert upstream.sent == []
    assert (await worker.post(worker.signed(operation="capabilities"), _PATH)).status_code == 200


@pytest.mark.asyncio
async def test_a_body_or_a_query_string_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    worker, upstream = _served(monkeypatch, {"resources": {}})
    _refused(await worker.post(_grant(worker), _PATH, content=b"{}"), 400, "invalid")
    _refused(await worker.post(_grant(worker), _PATH, params={"key": "search"}), 400, "invalid")
    assert upstream.sent == []


@pytest.mark.asyncio
async def test_an_expired_grant_and_a_grant_for_another_worker_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, upstream = _served(monkeypatch, {"resources": {}})
    expired = worker.signed(expires_in=-1, operation="capabilities")
    _refused(await worker.post(expired, _PATH), 403, "denied")
    elsewhere = worker.binding.model_copy(update={"worker_id": uuid4()})
    # Signed for this worker's audience, and for the other worker's own.
    bound = worker.signed(operation="capabilities", binding=elsewhere.model_dump(mode="json"))
    _refused(await worker.post(bound, _PATH), 403, "denied")
    other = AccountGrant(
        request_id=uuid4(), operation="capabilities", binding=elsewhere, query="", cursor=None
    )
    addressed = issue_account_grant(other, issuer="loom", key=worker.key, lifetime_seconds=10)
    _refused(await worker.post(addressed, _PATH), 403, "denied")
    assert upstream.sent == []
    # The worker keeps nothing between calls: one grant is served until it expires.
    token = _grant(worker)
    first, second = await worker.post(token, _PATH), await worker.post(token, _PATH)
    assert first.status_code == 200 and first.json() == second.json()


@pytest.mark.asyncio
async def test_a_revoked_or_replaced_record_refuses_and_a_missing_one_asks_to_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, upstream = _served(monkeypatch, {"resources": {}})
    await _report(worker)
    sent = list(upstream.sent)
    # A generation other than the grant's: the account was connected again.
    worker.reconnect_elsewhere()
    _refused(await worker.post(_grant(worker), _PATH), 403, "denied")

    def answering(failure: str) -> Callable[[UUID], Any]:
        async def get(connection_id: UUID) -> CredentialRecord:
            raise ReadFailure(failure)  # type: ignore[arg-type]

        return get

    # The credential store answers a revoked record `denied` and a deleted one `reconnect`.
    worker.get = answering("denied")  # type: ignore[method-assign]
    _refused(await worker.post(_grant(worker), _PATH), 403, "denied")
    worker.get = answering("reconnect")  # type: ignore[method-assign]
    _refused(await worker.post(_grant(worker), _PATH), 409, "reconnect")
    assert upstream.sent == sent


@pytest.mark.asyncio
async def test_a_record_replaced_during_the_call_withholds_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, upstream = _served(monkeypatch, _PLAIN_TOOLED, [_SEARCH_TOOL], search=_SEARCH)

    def answer(params: dict[str, Any]) -> dict[str, Any]:
        worker.reconnect_elsewhere()
        return {"tools": [_SEARCH_TOOL]}

    upstream.handlers["tools/list"] = answer
    _refused(await worker.post(_grant(worker), _PATH), 403, "denied")


@pytest.mark.asyncio
async def test_a_server_that_advertises_differently_on_two_calls_gets_two_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, upstream = _served(monkeypatch, _TOOLED, [_SEARCH_TOOL], search=_SEARCH)
    first = await _report(worker)
    upstream.capabilities = {"tools": {}}
    upstream.handlers["tools/list"] = lambda params: {"tools": [_OTHER_TOOL]}
    second = await _report(worker)
    assert [first[key] for key in ("listing", "search", "subscriptions")] == ["supported"] * 3
    assert [second[key] for key in ("listing", "search", "subscriptions")] == ["unsupported"] * 3
    # Nothing of the first call is kept: each opened its own session.
    assert upstream.calls("initialize") == 2


class _Stalled(_Upstream):
    """An upstream that never answers the request that opens a session."""

    def __init__(self) -> None:
        super().__init__()
        self.opening = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content)["method"] == "initialize":
            self.opening.set()
            try:
                return await asyncio.Future[httpx.Response]()
            finally:
                self.cancelled.set()
        return await super()._respond(request)


@pytest.mark.asyncio
async def test_a_server_that_hangs_in_initialize_times_out_inside_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = _Stalled()
    worker = _Worker(monkeypatch, upstream, _config())
    # The grant lives two seconds; the answer arrives well inside the test's own bound.
    async with asyncio.timeout(20):
        _refused(await worker.post(_grant(worker, lifetime=2), _PATH), 504, "timeout")
        await upstream.cancelled.wait()
    assert worker.service._total == 0 and worker.service._by_org == {}


@pytest.mark.asyncio
async def test_loom_disconnecting_cancels_the_upstream_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = _Stalled()
    worker = _Worker(monkeypatch, upstream, _config())
    left = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await left.wait()
        return {"type": "http.disconnect"}

    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": _PATH,
        "raw_path": _PATH.encode(),
        "query_string": b"",
        "headers": [(b"authorization", ("Bearer " + _grant(worker)).encode())],
    }
    async with asyncio.timeout(5):
        request = asyncio.create_task(worker.app(scope, receive, send))
        await upstream.opening.wait()
        assert worker.service._total == 1  # the slot is held while the server is asked
        left.set()  # Loom disconnects
        await request
        await upstream.cancelled.wait()
    assert sent == []
    assert worker.service._total == 0 and worker.service._by_org == {}
