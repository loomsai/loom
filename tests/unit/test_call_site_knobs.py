"""The timeouts and retry policies a call site used to hard-code come from their settings
in server/settings/catalog.py: each test changes the setting and sees the call use it."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.settings import Settings, settings
from server.settings._live import coerce


class _Stop(Exception):
    """Ends a stubbed call once it has recorded what it was given."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module", "setting"),
    [
        ("server.llm._retry", "llm_retry_total_s"),
        ("server.embedding._provider", "embedding_retry_total_s"),
    ],
)
async def test_the_llm_and_embedding_retry_policies_follow_their_settings(
    monkeypatch: pytest.MonkeyPatch, module: str, setting: str
) -> None:
    import importlib

    import httpx

    from server.clients import _retry
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(_retry, "_now", clock.monotonic)
    monkeypatch.setattr(_retry, "_sleep", clock.async_sleep)
    monkeypatch.setattr(_retry, "RETRY_FLOOR", 10**6)  # the time budget alone ends the retries
    monkeypatch.setattr(settings, setting, 6.0)
    tries: list[float] = []
    with pytest.raises(httpx.ConnectError):
        async for attempt in importlib.import_module(module).retrying("acme"):
            with attempt:
                tries.append(clock.t)
                raise httpx.ConnectError("down")
    # 0.5 s doubling, capped at a sixth of the budget: the next wait of 1 s would not fit.
    assert tries == [1000.0, 1000.5, 1001.5, 1002.5, 1003.5, 1004.5, 1005.5]


@pytest.mark.asyncio
async def test_an_identity_provider_call_waits_its_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import issuer_keys

    seen: list[Any] = []

    class _Stream:
        async def __aenter__(self) -> None:
            raise _Stop

        async def __aexit__(self, *exc: object) -> None:
            return None

    class _Client:
        def __init__(self, *, timeout: float, follow_redirects: bool, **_: Any) -> None:
            seen.append(timeout)
            assert follow_redirects is False

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def stream(self, *a: Any, **k: Any) -> _Stream:
            return _Stream()

    # Every call to an identity provider (discovery, keys, token, revocation, UserInfo)
    # goes through this one request.
    monkeypatch.setattr(settings, "identity_provider_timeout_s", 2.5)
    monkeypatch.setattr(issuer_keys.httpx, "AsyncClient", _Client)
    with pytest.raises(_Stop):
        await issuer_keys.request("POST", "https://idp.example/token", tenant=False)
    assert seen == [2.5]


@pytest.mark.asyncio
async def test_a_machine_issuers_discovery_waits_the_identity_provider_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.clients._http as http_client
    from server.auth import machines

    seen: list[float] = []

    class _Http:
        async def get(self, url: str, **kw: Any) -> Any:
            seen.append(kw["timeout"])
            raise _Stop

    monkeypatch.setattr(settings, "identity_provider_timeout_s", 4.0)
    monkeypatch.setattr(http_client, "get_client", lambda: _Http())
    monkeypatch.setattr(machines, "_discovered", {})
    with pytest.raises(_Stop):
        await machines._jwks_uri("https://issuer.example")
    assert seen == [4.0]


@pytest.mark.asyncio
async def test_the_gateway_token_exchange_waits_its_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.clients._http as http_client
    from server.llm import gateway

    seen: list[float] = []

    class _Http:
        async def post(self, url: str, **kw: Any) -> Any:
            seen.append(kw["timeout"])
            raise _Stop

    async def _identity_token() -> str:
        return "jwt"

    monkeypatch.setattr(settings, "inference_token_exchange_timeout_s", 3.0)
    monkeypatch.setattr(settings, "inference_token_url", "https://gateway.example/token")
    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    monkeypatch.setattr(http_client, "get_model_client", lambda: _Http())
    monkeypatch.setattr(gateway, "_identity_token", _identity_token)
    with pytest.raises(_Stop):
        await gateway._renew()
    assert seen == [3.0]


@pytest.mark.asyncio
async def test_a_langfuse_score_post_waits_its_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.clients._http as http_client
    from server.observability import langfuse_scores

    seen: list[float] = []

    class _Http:
        async def post(self, url: str, **kw: Any) -> Any:
            seen.append(kw["timeout"])
            raise _Stop

    monkeypatch.setattr(settings, "langfuse_timeout_s", 7.0)
    monkeypatch.setattr(settings, "langfuse_url", "https://langfuse.example")
    monkeypatch.setattr(langfuse_scores, "_auth_header", lambda: "Basic x")
    monkeypatch.setattr(http_client, "get_client", lambda: _Http())
    with pytest.raises(_Stop):
        await langfuse_scores._post_score({"name": "s", "value": 1})
    assert seen == [7.0]


@pytest.mark.asyncio
async def test_a_hyde_call_slower_than_its_setting_falls_back_to_the_query(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio

    import server.llm.client as llm_client
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import embed

    class _Slow:
        async def complete(self, **k: Any) -> Any:
            await asyncio.sleep(5)

    class _Embedder:
        model_name = "fake"

        async def embed(self, text: str) -> list[float]:
            return [0.1, 0.2]

    monkeypatch.setattr(settings, "memory_search_hyde_timeout_s", 0.05)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: _Slow())
    work: dict[str, Any] = {"embedding_calls": 0}
    clock = SimpleNamespace(mark=lambda stage: None)
    budget = SimpleNamespace(note_llm_call=lambda n: None)
    inp = MemorySearchInput(org="o", namespace="n", agent="a", query="where", hyde=True)
    with caplog.at_level(logging.WARNING):
        vec = await embed._embed_search_query(inp, _Embedder(), "where", "", budget, work, clock)  # type: ignore[arg-type]
    assert vec and "HyDE generation failed" in caplog.text


def test_the_shared_http_clients_take_their_timeout_and_pool_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.clients import _http

    seen: dict[str, Any] = {}
    monkeypatch.setattr(settings, "http_client_timeout_s", 7.0)
    monkeypatch.setattr(settings, "http_client_connect_timeout_s", 1.5)
    monkeypatch.setattr(settings, "http_client_max_connections", 9)
    monkeypatch.setattr(settings, "http_client_max_keepalive_connections", 3)
    monkeypatch.setattr(_http, "_ProviderClient", lambda **kw: seen.update(kw))
    _http._build()
    assert (seen["timeout"].read, seen["timeout"].connect) == (7.0, 1.5)
    assert (seen["limits"].max_connections, seen["limits"].max_keepalive_connections) == (9, 3)


class _RecordingClient:
    """The model client: records the timeout each post waits, then fails the call."""

    seen: list[Any] = []

    async def post(self, url: str, **kw: Any) -> Any:
        _RecordingClient.seen.append(kw["timeout"])
        raise _Stop


@pytest.fixture
def recording_client(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from server.clients import _http
    from server.llm import customer

    async def _org() -> str:
        return "acme"

    _RecordingClient.seen = []
    monkeypatch.setattr(customer, "require", _org)
    monkeypatch.setattr(customer, "headers", lambda org: {})
    monkeypatch.setattr(_http, "get_model_client", _RecordingClient)
    return _RecordingClient.seen


@pytest.mark.asyncio
async def test_a_rerank_endpoint_call_waits_its_setting(
    monkeypatch: pytest.MonkeyPatch, recording_client: list[Any]
) -> None:
    from server.memory.app import rerank

    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 3.5)
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"gw": "https://rerank.example/v1"}')
    candidate = rerank.RerankCandidate("k", "ns", "text", "fact", 0.5)
    kept = await rerank.rerank(endpoint="gw", prompt_template="", query="q", candidates=[candidate])
    assert kept == [candidate]  # fail open
    assert [t.read for t in recording_client] == [3.5]


@pytest.mark.asyncio
async def test_a_classify_endpoint_call_waits_its_setting(
    monkeypatch: pytest.MonkeyPatch, recording_client: list[Any]
) -> None:
    from server.memory.app import classify

    monkeypatch.setattr(settings, "memory_classify_timeout_s", 2.5)

    async def _vetted(url: str, **kw: Any) -> tuple[str, str, str, str]:
        return "", "https://203.0.113.7/v1", "classify.example", "classify.example"

    class _Pinned:
        def __init__(self, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> _Pinned:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        def stream(self, method: str, url: str, **kw: Any) -> Any:
            _RecordingClient.seen.append(kw["timeout"])
            raise _Stop

    # Off the gateway the call goes to the address its host was vetted to, on its own client.
    monkeypatch.setattr("server.core.webhooks.pinned_target", _vetted)
    monkeypatch.setattr(classify.httpx, "AsyncClient", _Pinned)
    got = await classify.classify(
        org="acme",
        namespace="ns",
        endpoint="https://classify.example/v1",
        prompt_template="",
        value="v",
        valid_types=[],
    )
    assert got == ""  # the caller's type stays
    assert [t.read for t in recording_client] == [2.5]


@pytest.mark.asyncio
async def test_a_provider_check_waits_its_setting_then_reports_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib

    from server.insights.app import provider_validation

    seen: list[float] = []

    @contextlib.asynccontextmanager
    async def _timeout(delay: float) -> Any:
        seen.append(delay)
        raise TimeoutError
        yield  # pragma: no cover

    monkeypatch.setattr(settings, "provider_check_timeout_s", 12.0)
    monkeypatch.setattr(provider_validation.asyncio, "timeout", _timeout)
    check = await provider_validation._check("llm", "openai", "gpt-x", "sk-test", 0)
    assert (seen, check.code) == ([12.0], "timeout")


@pytest.mark.asyncio
async def test_a_tracker_source_connects_within_its_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import clickhouse_connect

    from server.tracker.store.source import qa_intel

    seen: dict[str, Any] = {}

    async def _client(**kw: Any) -> Any:
        seen.update(kw)
        return object()

    monkeypatch.setattr(settings, "tracker_source_connect_timeout_s", 2.5)
    monkeypatch.setattr(clickhouse_connect, "get_async_client", _client)
    await qa_intel.connect(
        "tracker.example",
        address="",
        port=8443,
        secure=True,
        database="default",
        user="u",
        password="p",
        client_name="loom",
        send_receive_timeout=30,
    )
    assert seen["connect_timeout"] == 2.5


def test_the_coverage_source_connects_within_its_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.clients.coverage_source import source_from_settings

    monkeypatch.setattr(settings, "code_coverage_source_url", "https://coverage.example")
    monkeypatch.setattr(settings, "code_coverage_source_timeout_s", 40.0)
    monkeypatch.setattr(settings, "code_coverage_source_connect_timeout_s", 1.25)
    source = source_from_settings()
    assert source is not None
    assert (source._timeout.read, source._timeout.connect) == (40.0, 1.25)


_NEVER_ZERO = [
    # a work cap of 0 would starve or break its path
    "memory_durability_verifier_max_facts_per_call",
    "memory_profile_cas_max_retries",
    "memory_profile_search_embed_cap",
    "memory_proposals_scan_cap",
    "sensitivity_sweep_max_rows_per_pass",
    "sensitivity_sweep_pages_per_pass",
    "memory_entity_extract_parse_fail_max",
    "memory_observe_extract_session_context_limit",
    "memory_usage_fold_acted_max_rows_per_pass",
    "code_citations_git_call_cap",
    "code_merge_shas_max_log_commits",
    "code_blame_introduced_max_diff_calls",
    "code_blame_max_graph_commits",
    "namespace_audit_index_row_scan_cap",
    "audit_verify_max_rows_per_pass",
    "delete_version_check_batch_size",
    "model_calls_off_drop_per_pass",
    "http_client_max_connections",
    "ch_replica_bound_retries",
    # an interval or backoff of 0 would spin
    "delete_version_check_interval_seconds",
    "delete_version_check_idle_interval_seconds",
    "memory_code_links_sweep_interval_s",
    "code_bootstrap_backoff_max_s",
    "code_bootstrap_embed_breaker_hold_s",
    "code_bootstrap_mirror_refresh_s",
    "code_bootstrap_mirror_retry_s",
    "code_mirror_warmup_retry_s",
    "code_scip_full_retry_s",
    "storage_frontend_assets_retry_s",
    "storage_frontend_assets_retry_max_s",
    "worker_backoff_base_s",
    "worker_backoff_cap_s",
    "worker_partial_retry_s",
]


@pytest.mark.parametrize("name", _NEVER_ZERO)
def test_a_cap_or_interval_of_zero_is_refused(name: str) -> None:
    with pytest.raises(ValidationError):
        coerce(Settings, name, 0)


def test_the_replica_bound_retry_count_has_a_ceiling() -> None:
    """More reconnects would only multiply a real SQL bug's round-trips."""
    assert coerce(Settings, "ch_replica_bound_retries", 5) == 5
    with pytest.raises(ValidationError):
        coerce(Settings, "ch_replica_bound_retries", 6)


def test_the_sensitivity_sweep_pages_per_pass_have_a_ceiling() -> None:
    """The reference promises 1 to 1000 pages per pass."""
    assert coerce(Settings, "sensitivity_sweep_pages_per_pass", 1000) == 1000
    with pytest.raises(ValidationError):
        coerce(Settings, "sensitivity_sweep_pages_per_pass", 1001)


def test_zero_retries_of_an_empty_block_read_still_means_none() -> None:
    assert coerce(Settings, "memory_retrieval_empty_block_retries", 0) == 0
    assert coerce(Settings, "memory_retrieval_empty_block_retry_sleep_s", 0) == 0
