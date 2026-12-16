"""`call_transport()` names the transport the call in flight was bound under: '' outside
any call, `mcp` inside `mcp_call`, `http` inside `http_call`, kept by a nested `bind`
that names none (a worker pass run inside a request), and gone once the call ends."""

from __future__ import annotations

from server.observability import invocation
from server.observability.invocation import call_transport


def test_no_call_has_no_transport() -> None:
    assert call_transport() == ""


def test_each_call_binds_its_transport_and_resets_after() -> None:
    with invocation.mcp_call({}, {}, "memory.get"):
        assert call_transport() == "mcp"
    with invocation.http_call({}, "memory.get"):
        assert call_transport() == "http"
    assert call_transport() == ""


def test_a_nested_bind_keeps_the_transport() -> None:
    with invocation.http_call({}, "knowledge.update_metadata"):
        with invocation.bind({"origin": "worker", "caller_type": "worker"}):
            assert call_transport() == "http"
            assert invocation.declared("origin") == "worker"
        with invocation.bind({"transport": "mcp"}):
            assert call_transport() == "mcp"  # a bind that names one sets it
        assert call_transport() == "http"
    with invocation.bind({"origin": "worker"}):
        assert call_transport() == ""  # a worker outside any call


def test_an_unknown_declared_transport_reads_as_none() -> None:
    with invocation.bind({"transport": "carrier-pigeon"}):
        assert call_transport() == ""
