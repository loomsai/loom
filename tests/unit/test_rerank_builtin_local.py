"""The local cross-encoder reranker, `builtin:local[:<alias>]`: which names pass, what a
missing fastembed or an unknown alias refuses, and how a rerank orders, fails open and
keeps an identifier pin's slot. fastembed is stubbed: nothing is downloaded or loaded."""

from __future__ import annotations

import asyncio
import gc
import logging
import sys
import threading
import time
import types
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from server.code.api.models_search import CodeSearchInput
from server.core import cut_deadline, request_work
from server.core.read_envelope import LegCoverage
from server.embedding import local_models, local_rerank
from server.identity.api.models import NamespaceRegisterInput
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import rerank as R
from server.memory.app.loom_search import sections
from server.memory.domain.rerank_names import (
    LOCAL_RERANK_TOP,
    check_rerank_name,
    is_rerank_choice,
)
from server.observability import degradations
from server.settings import Settings, catalog, settings
from tests.unit.clock_fake import ManualClock

_MEMORY_IDENT = {"org": "o", "namespace": "n", "query": "q"}


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)


@pytest.fixture
def not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: False)


@pytest.fixture
def serving_both(monkeypatch: pytest.MonkeyPatch) -> None:
    """LOOM_LOCAL_RERANKERS lists both pinned aliases (the default lists jina-v1-tiny)."""
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-tiny,jina-v1-turbo")


@pytest.fixture
def gateway_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "inference_gateway_required", True)
    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    monkeypatch.setattr(settings, "inference_token_url", "")


_BUILDS = [
    lambda v: MemorySearchInput(**_MEMORY_IDENT, rerank=v),
    lambda v: CodeSearchInput(query="q", rerank=v),
    lambda v: KnowledgeSearchInput(org="o", namespace="n", query="q", rerank=v),
    lambda v: NamespaceRegisterInput(
        org="o", namespace="n", owner_email="a@b.c", rerank_endpoint=v
    ),
]


@pytest.mark.parametrize("build", _BUILDS)
@pytest.mark.parametrize(
    "value", ["builtin:local", "builtin:local:jina-v1-tiny", "builtin:local:jina-v1-turbo"]
)
def test_builtin_local_and_each_pinned_alias_are_accepted(
    installed: None, serving_both: None, build: Any, value: str
) -> None:
    built = build(value)
    assert getattr(built, "rerank", None) == value or built.rerank_endpoint == value


def test_builtin_local_is_accepted_while_the_gateway_is_required(
    installed: None, gateway_required: None
) -> None:
    """Nothing leaves the process, unlike Cohere's own API."""
    assert check_rerank_name("builtin:local") == "builtin:local"
    with pytest.raises(ValueError, match="builtin:openai, builtin:local or an endpoint"):
        check_rerank_name("builtin:cohere")  # the refusal names the reranker to use


@pytest.mark.parametrize("cannot_run", ["no fastembed", "none served"])
def test_the_cohere_refusal_suggests_builtin_local_only_where_it_runs(
    monkeypatch: pytest.MonkeyPatch, gateway_required: None, cannot_run: str
) -> None:
    """Advice that names builtin:local where it would be refused too would lead to a
    second 422."""
    if cannot_run == "no fastembed":
        monkeypatch.setattr(catalog, "fastembed_installed", lambda: False)
    else:
        monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
        monkeypatch.setattr(settings, "local_rerankers", "")
    with pytest.raises(ValueError) as caught:
        check_rerank_name("builtin:cohere")
    assert "rerank with builtin:openai or an endpoint behind the gateway" in str(caught.value)
    assert "builtin:local" not in str(caught.value)


def test_the_cohere_refusal_names_the_served_alias_when_the_default_is_not_served(
    installed: None, gateway_required: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-turbo")
    with pytest.raises(ValueError, match="builtin:openai, builtin:local:jina-v1-turbo or an"):
        check_rerank_name("builtin:cohere")
    assert check_rerank_name("builtin:local:jina-v1-turbo") == "builtin:local:jina-v1-turbo"


@pytest.mark.parametrize("build", _BUILDS)
def test_an_unknown_alias_is_refused_listing_the_pinned_ones(installed: None, build: Any) -> None:
    with pytest.raises(ValidationError) as caught:
        build("builtin:local:bge-reranker-base")
    text = str(caught.value)
    assert "bge-reranker-base" in text and "jina-v1-tiny" in text and "jina-v1-turbo" in text


@pytest.mark.parametrize("build", _BUILDS)
def test_an_alias_the_setting_does_not_list_is_refused_naming_it(
    installed: None, monkeypatch: pytest.MonkeyPatch, build: Any
) -> None:
    with pytest.raises(ValidationError) as caught:
        build("builtin:local:jina-v1-turbo")  # pinned, but the default lists jina-v1-tiny alone
    assert "LOOM_LOCAL_RERANKERS lists jina-v1-tiny" in str(caught.value)
    assert build("builtin:local")  # jina-v1-tiny
    monkeypatch.setattr(settings, "local_rerankers", "")
    with pytest.raises(ValidationError, match="builtin:local is off here"):
        build("builtin:local")


def test_the_setting_takes_pinned_aliases_only() -> None:
    assert Settings(_env_file=None).local_reranker_aliases() == ("jina-v1-tiny",)  # type: ignore[call-arg]
    both = Settings(_env_file=None, local_rerankers=" jina-v1-turbo , jina-v1-tiny ")  # type: ignore[call-arg]
    assert both.local_reranker_aliases() == ("jina-v1-turbo", "jina-v1-tiny")
    assert Settings(_env_file=None, local_rerankers="").local_reranker_aliases() == ()  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="LOOM_LOCAL_RERANKERS names 'bge-reranker-base'"):
        Settings(_env_file=None, local_rerankers="jina-v1-tiny,bge-reranker-base")  # type: ignore[call-arg]


@pytest.mark.parametrize("build", _BUILDS)
def test_without_fastembed_a_request_naming_it_is_refused(not_installed: None, build: Any) -> None:
    with pytest.raises(ValidationError, match="local-embedder"):
        build("builtin:local")


def test_a_stored_builtin_local_stays_a_rerank_choice_without_fastembed(
    not_installed: None,
) -> None:
    """A namespace row written on an install with the extra stays a rerank choice, so each
    search plans as with no reranker and names why in `degraded`, instead of reading it as
    an unconfigured endpoint."""
    assert is_rerank_choice("builtin:local")
    assert not is_rerank_choice("builtin:local:gone")
    assert not is_rerank_choice("builtin:localX")


@pytest.mark.parametrize(
    ("name", "alias"),
    [
        ("builtin:local", "jina-v1-tiny"),
        ("builtin:local:", "jina-v1-tiny"),
        ("builtin:local:jina-v1-turbo", "jina-v1-turbo"),
        ("builtin:local:gone", None),
        ("builtin:localX", None),
        ("", None),
        ("jina-v1-tiny", None),
        ("builtin:openai", None),
    ],
)
def test_only_a_builtin_local_name_maps_to_a_pinned_alias(name: str, alias: str | None) -> None:
    assert catalog.local_rerank_alias(name) == alias
    if not name.startswith("builtin:local"):
        # not a local name: nothing to refuse
        assert catalog.local_rerank_refusal(name, ("jina-v1-tiny",)) == ""


@pytest.mark.asyncio
async def test_a_namespace_row_holding_builtin_local_keeps_it_behind_the_gateway(
    monkeypatch: pytest.MonkeyPatch, gateway_required: None, installed: None
) -> None:
    class _Client:
        async def query_one(self, *_: Any, **__: Any) -> dict[str, str]:
            return {"rerank_endpoint": "builtin:local", "rerank_prompt_template": ""}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Client())
    assert await R.get_namespace_rerank_config("o", "n") == ("builtin:local", "")


@pytest.mark.parametrize(
    "setting", ["LOOM_CODE_SEARCH_RERANK_DEFAULT", "LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT"]
)
def test_a_search_default_fails_the_load_on_its_alias_not_on_a_missing_fastembed(
    not_installed: None, setting: str
) -> None:
    """The load checks the configuration alone: with fastembed missing, an alias that is not
    pinned or not listed still fails it and a listed one loads; the package is the server's
    check at boot (`boot.require_local_rerank_package`)."""
    field = setting.removeprefix("LOOM_").lower()
    with pytest.raises(ValidationError, match="unknown local reranker 'nope'"):
        Settings(_env_file=None, **{field: "builtin:local:nope"})  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="LOOM_LOCAL_RERANKERS lists jina-v1-tiny"):
        Settings(_env_file=None, **{field: "builtin:local:jina-v1-turbo"})  # type: ignore[call-arg]
    loaded = Settings(  # type: ignore[call-arg]
        _env_file=None,
        local_rerankers="jina-v1-tiny,jina-v1-turbo",
        **{field: "builtin:local:jina-v1-turbo"},
    )
    assert getattr(loaded, field) == "builtin:local:jina-v1-turbo"


def test_settings_with_builtin_local_defaults_load_without_fastembed(
    monkeypatch: pytest.MonkeyPatch, not_installed: None
) -> None:
    """A process that reads the settings, such as an operator's script run from a clone
    with no extras, loads them with either default naming builtin:local: fails when the
    load checks the package."""
    monkeypatch.setenv("LOOM_CODE_SEARCH_RERANK_DEFAULT", "builtin:local")
    monkeypatch.setenv("LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT", "builtin:local:jina-v1-tiny")
    loaded = Settings(_env_file=None)  # type: ignore[call-arg]
    assert loaded.code_search_rerank_default == "builtin:local"
    assert loaded.knowledge_search_rerank_default == "builtin:local:jina-v1-tiny"


@pytest.mark.parametrize(
    "setting", ["LOOM_CODE_SEARCH_RERANK_DEFAULT", "LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT"]
)
def test_the_server_refuses_to_start_with_a_builtin_local_default_and_no_fastembed(
    monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """The boot step names the setting and the extra; with fastembed, or with no default
    naming builtin:local, it passes. Fails with the step not checking the package."""
    from server import boot

    monkeypatch.setattr(catalog, "fastembed_installed", lambda: False)
    boot.require_local_rerank_package()  # no default names builtin:local
    monkeypatch.setattr(settings, setting.removeprefix("LOOM_").lower(), "builtin:local")
    with pytest.raises(RuntimeError, match=f"refusing to start: {setting}=builtin:local: "):
        boot.require_local_rerank_package()
    with pytest.raises(RuntimeError, match="local-embedder extra"):
        boot.require_local_rerank_package()
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    boot.require_local_rerank_package()


def test_startup_refuses_a_builtin_local_default_with_no_fastembed(
    monkeypatch: pytest.MonkeyPatch, not_installed: None
) -> None:
    """The lifespan runs the boot step before it connects to anything, as the startup
    refusals in `test_web_exposure.py` do: fails with the step left out of
    `server.main.lifespan`."""
    from server import main

    monkeypatch.setenv("LOOM_INSTANCE_LABEL", "test")
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "builtin:local")

    def past_the_check(*_a: object, **_k: object) -> None:
        raise AssertionError("startup went past the rerank check")

    monkeypatch.setattr("server.core.object_store.require_client", past_the_check)
    monkeypatch.setattr(main.boot, "require_clickhouse_ready", past_the_check)

    async def start() -> None:
        async with main.lifespan(main.app):
            pass

    refusal = "refusing to start: LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT=builtin:local: .*fastembed"
    with pytest.raises(RuntimeError, match=refusal):
        asyncio.run(start())


def test_a_search_default_of_builtin_local_loads_behind_the_gateway(
    monkeypatch: pytest.MonkeyPatch, installed: None
) -> None:
    env = {
        "LOOM_INFERENCE_GATEWAY_REQUIRED": "true",
        "LOOM_INFERENCE_GATEWAY_HOSTS": "gateway.example",
        "LOOM_OPENAI_BASE_URL": "https://gateway.example/v1",
        "LOOM_ANTHROPIC_BASE_URL": "https://gateway.example",
        "LOOM_CODE_SEARCH_RERANK_DEFAULT": "builtin:local",
        "LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT": "builtin:local",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    loaded = Settings(_env_file=None)  # type: ignore[call-arg]
    assert loaded.gateway_required_by()
    assert loaded.code_search_rerank_default == "builtin:local"
    assert loaded.knowledge_search_rerank_default == "builtin:local"


# ---- the rerank ----------------------------------------------------------------------


def _cands(*texts: str) -> list[R.RerankCandidate]:
    return [
        R.RerankCandidate(
            memory_key=f"k{i}",
            namespace="n",
            content_excerpt=t,
            memory_type="semantic",
            similarity=0.5,
        )
        for i, t in enumerate(texts)
    ]


class _StubCrossEncoder:
    """Stands in for fastembed's TextCrossEncoder: scores a passage by the number after
    its last space, a batch of `batch_size` at a time as fastembed runs them; records each
    construction, call and batch size. `hold` blocks an inference until
    it is set; `delay_s` makes each inference take that long; `fail` makes it raise. Each
    is read once as the inference starts, so a thread that outlives its test reads none
    a later test sets."""

    made: list[dict[str, Any]] = []
    calls: list[tuple[str, list[str]]] = []
    batch_sizes: list[int] = []
    fail: BaseException | None = None
    hold: threading.Event | None = None
    delay_s = 0.0

    def __init__(
        self, model_name: str, specific_model_path: str, cache_dir: str, threads: int
    ) -> None:
        _StubCrossEncoder.made.append(
            {
                "model_name": model_name,
                "path": specific_model_path,
                "cache": cache_dir,
                "threads": threads,
            }
        )

    def rerank(self, query: str, documents: list[str], batch_size: int = 64) -> list[float]:
        hold, delay_s, fail = (
            _StubCrossEncoder.hold,
            _StubCrossEncoder.delay_s,
            _StubCrossEncoder.fail,
        )
        _StubCrossEncoder.calls.append((query, list(documents)))
        _StubCrossEncoder.batch_sizes.append(batch_size)
        if hold is not None:
            hold.wait(5)
        time.sleep(delay_s)
        if fail is not None:
            raise fail
        batches = [documents[i : i + batch_size] for i in range(0, len(documents), batch_size)]
        return [float(d.rsplit(" ", 1)[-1]) for batch in batches for d in batch]


@pytest.fixture
def stub_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[_StubCrossEncoder]:
    """A stub `fastembed.rerank.cross_encoder` module, pinned files that need no fetch, and
    no reranker, slot or estimate kept from another test: a worker's tests share one event
    loop, and with it one `_Turns`."""
    _StubCrossEncoder.made, _StubCrossEncoder.calls = [], []
    _StubCrossEncoder.batch_sizes = []
    _StubCrossEncoder.fail, _StubCrossEncoder.hold = None, None
    _StubCrossEncoder.delay_s = 0.0
    root = types.ModuleType("fastembed")
    rerank_pkg = types.ModuleType("fastembed.rerank")
    cross = types.ModuleType("fastembed.rerank.cross_encoder")
    cross.TextCrossEncoder = _StubCrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", root)
    monkeypatch.setitem(sys.modules, "fastembed.rerank", rerank_pkg)
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", cross)
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    monkeypatch.setattr(
        local_models, "model_dir", lambda alias, family=None: tmp_path / "rerank" / alias
    )
    monkeypatch.setattr(local_rerank, "onnx_threads", lambda: 3)
    monkeypatch.setattr(local_rerank, "_RERANKERS", {})
    monkeypatch.setattr(local_rerank, "_TURNS", weakref.WeakKeyDictionary())
    monkeypatch.setattr(R, "_LOCAL_LOAD_FAILED_LOGGED", R.LogOnce())
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_LOGGED", R.LogOnce())
    return _StubCrossEncoder


def _warned(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The messages caught at WARNING or above. A worker that imported `server.main`
    (`configure_logging`) keeps the root logger at INFO, so the load's INFO line is caught
    too."""
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def _loaded(alias: str = "jina-v1-tiny") -> None:
    """Start `alias`'s load, as a first rerank does, and wait for it to end."""
    reranker = local_rerank.reranker(alias)
    try:
        reranker.model()
    except local_rerank.Unready:
        pass
    assert reranker._loading is not None
    await asyncio.wait([reranker._loading])


async def _until(condition: Any) -> None:
    """Yield to the loop until `condition()` holds (an inference thread appends its call),
    bounded so a broken wait fails rather than hangs."""
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 — an inference thread changes it
            await asyncio.sleep(0)


async def _local(cands: list[R.RerankCandidate], **kw: Any) -> list[R.RerankCandidate]:
    return await R.rerank(
        endpoint=kw.pop("endpoint", "builtin:local"),
        prompt_template="",
        query="q",
        candidates=cands,
        **kw,
    )


@pytest.mark.asyncio
async def test_candidates_come_back_by_score_with_ties_in_input_order(
    stub_model: type[_StubCrossEncoder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    successes: list[str] = []
    monkeypatch.setattr(R.provider_health, "record_success", successes.append)
    await _loaded()
    out = await _local(_cands("low 0.1", "tie a 0.5", "high 2.0", "tie b 0.5"))
    assert [c.content_excerpt for c in out] == ["high 2.0", "tie a 0.5", "tie b 0.5", "low 0.1"]
    assert [c.rank_score for c in out] == [2.0, 0.5, 0.5, 0.1]  # each keeps its score
    assert successes == ["rerank:local"]
    # the default alias, from its pinned directory, on the process's share of the CPUs
    assert stub_model.made == [
        {
            "model_name": "jinaai/jina-reranker-v1-tiny-en",
            "path": str(tmp_path / "rerank" / "jina-v1-tiny"),
            "cache": str(tmp_path / "rerank" / "jina-v1-tiny"),
            "threads": 3,
        }
    ]


@pytest.mark.asyncio
async def test_while_the_model_loads_the_input_order_is_kept_at_once(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No search waits on a load: each keeps its order and says so, and the load goes on."""
    gate = threading.Event()

    def _slow_dir(alias: str, family: Any = None) -> Path:
        gate.wait(5)
        return tmp_path

    failures: list[str] = []
    monkeypatch.setattr(local_models, "model_dir", _slow_dir)
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    degradations.begin()
    cands = _cands("a 1", "b 2")
    for _ in range(2):
        out = await asyncio.wait_for(_local(cands, timeout_s=30), timeout=1)
        assert out is cands
    assert degradations.current() == ["rerank:local: input_order_kept (model loading)"]
    assert failures == [] and stub_model.made == []
    gate.set()
    await _loaded()
    assert [c.content_excerpt for c in await _local(cands)] == ["b 2", "a 1"]
    assert len(stub_model.made) == 1  # one load, shared


@pytest.mark.asyncio
async def test_only_the_inference_counts_as_provider_wait(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """Op budgets leave a reranker's call out (`budgets.loom_ms`): the inference is a
    provider wait, the wait for the slot is Loom time, and a search that keeps its order
    while the model loads waits on nothing."""
    from server.core import request_work

    cands = _cands("a 1", "b 2")

    async def _search() -> tuple[list[R.RerankCandidate], int, float]:
        request_work.begin()  # in this task's own context: one request each
        began = time.perf_counter()
        out = await _local(cands)
        return out, request_work.provider_wait_ms(), (time.perf_counter() - began) * 1000

    loading, waited, _ = await _search()
    assert loading is cands and waited == 0  # kept at once
    await _loaded()
    stub_model.delay_s = 0.15  # after the hold: each inference takes at least this
    stub_model.hold = threading.Event()
    try:
        first = asyncio.create_task(_search())
        second = asyncio.create_task(_search())
        await _until(lambda: len(stub_model.calls) == 1 and local_rerank._turns().waiting == 1)
    finally:
        stub_model.hold.set()
    (out1, wait1, took1), (out2, wait2, took2) = await asyncio.gather(first, second)
    assert [c.content_excerpt for c in out1] == [c.content_excerpt for c in out2] == ["b 2", "a 1"]
    assert 150 <= wait1 <= took1
    assert 150 <= wait2 <= took2
    # The second waited at least the first's 150 ms sleep for the slot, which is no
    # provider wait.
    assert took2 - wait2 >= 150


@pytest.mark.asyncio
async def test_one_search_runs_one_waits_and_the_rest_keep_their_order_at_once(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _loaded()
    stub_model.hold = threading.Event()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")

    async def _search() -> tuple[list[R.RerankCandidate], list[str]]:
        degradations.begin()
        out = await _local(cands, timeout_s=5)
        return out, degradations.current()

    try:
        running = asyncio.create_task(_search())
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(_search())
        await _until(lambda: local_rerank._turns().waiting == 1)
        for _ in range(3):
            # at once: nothing it awaits waits on the held inference
            out, notes = await asyncio.wait_for(_search(), timeout=5)
            assert out is cands and notes == ["rerank:local: input_order_kept (busy)"]
        assert len(stub_model.calls) == 1
    finally:
        stub_model.hold.set()
    for task in (running, waiting):
        out, notes = await task
        assert [c.content_excerpt for c in out] == ["b 2", "a 1"] and notes == []
    assert len(stub_model.calls) == 2
    assert failures == []


@pytest.mark.asyncio
async def test_the_rerank_keeps_the_order_for_an_alias_the_setting_does_not_list_and_never_loads(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rerank itself keeps the order for an alias LOOM_LOCAL_RERANKERS does not list,
    named in `degraded`, with no provider failure and no model loaded. A search drops a
    stored one earlier, in its config read (`test_a_stored_alias_this_install_cannot_*`)."""
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    assert is_rerank_choice("builtin:local:jina-v1-turbo")  # the stored row stays a reranker
    degradations.begin()
    cands = _cands("a 1", "b 2")
    for _ in range(2):
        assert await _local(cands, endpoint="builtin:local:jina-v1-turbo") is cands
    assert degradations.current() == [
        "rerank:local: input_order_kept (builtin:local:jina-v1-turbo is not served here:"
        " LOOM_LOCAL_RERANKERS lists jina-v1-tiny)"
    ]
    assert failures == [] and stub_model.made == [] and local_rerank._RERANKERS == {}


def test_a_live_knowledge_default_is_judged_without_the_package(not_installed: None) -> None:
    """`loom settings set` judges a change in its own process, which may lack the extra the
    servers have, so the live check, like the load, reads the configuration alone."""
    from server.core import settings_overrides

    assert (
        settings_overrides.check("knowledge_search_rerank_default", "builtin:local")
        == "builtin:local"
    )


def test_a_live_knowledge_default_this_install_cannot_run_is_refused(installed: None) -> None:
    """A live change is judged with the settings in force (`Settings.validated`), so a
    knowledge default never names an alias the setting does not list."""
    from server.core import settings_overrides
    from server.core.errors import ValidationError as Refused

    with pytest.raises(Refused, match="LOOM_LOCAL_RERANKERS lists jina-v1-tiny"):
        settings_overrides.check("knowledge_search_rerank_default", "builtin:local:jina-v1-turbo")
    assert (
        settings_overrides.check("knowledge_search_rerank_default", "builtin:local")
        == "builtin:local"
    )


@pytest.fixture
def in_memory_spans(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A private TracerProvider routed through `traced()`'s tracer name."""
    from opentelemetry import trace as _trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    real_get_tracer = _trace.get_tracer

    def _get_tracer(name: str, *a: Any, **kw: Any) -> Any:
        if name == "loom.handlers":
            return provider.get_tracer(name)
        return real_get_tracer(name, *a, **kw)

    monkeypatch.setattr(_trace, "get_tracer", _get_tracer)
    return exporter


@pytest.mark.asyncio
async def test_a_loading_or_busy_search_ends_its_span_without_an_error(
    stub_model: type[_StubCrossEncoder], in_memory_spans: Any
) -> None:
    from opentelemetry.trace import StatusCode

    cands = _cands("a 1", "b 2")
    assert await _local(cands) is cands  # loading
    await _loaded()
    stub_model.hold = threading.Event()
    try:
        running = asyncio.create_task(_local(cands, timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(_local(cands, timeout_s=5))
        await _until(lambda: local_rerank._turns().waiting == 1)
        assert await _local(cands) is cands  # busy
    finally:
        stub_model.hold.set()
    await asyncio.gather(running, waiting)
    spans = [s for s in in_memory_spans.get_finished_spans() if s.name == "rerank.local"]
    assert len(spans) == 4
    assert all(s.status.status_code is not StatusCode.ERROR for s in spans)


@pytest.mark.asyncio
async def test_a_failed_load_cools_down_logs_once_and_is_tried_again(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(local_rerank.time, "monotonic", clock.monotonic)
    attempts: list[int] = []

    def _offline(alias: str, family: Any = None) -> Path:
        attempts.append(1)
        if len(attempts) <= 2:
            raise OSError("no route to huggingface.co")
        return tmp_path

    failures: list[str] = []
    monkeypatch.setattr(local_models, "model_dir", _offline)
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")
    await _loaded()
    degradations.begin()
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(3):
            assert await _local(cands) is cands
    assert len(attempts) == 1  # not tried again within the cool-down
    assert [r.getMessage() for r in caplog.records].count(
        "builtin:local:jina-v1-tiny failed to load (OSError('no route to huggingface.co')); "
        "searches keep their input order and the load is tried again after 60 s"
    ) == 1
    assert any("rerank:local: input_order_kept" in n for n in degradations.current())
    assert failures and set(failures) == {"rerank:local"}  # a failed load counts as one
    clock.advance(local_rerank.LOAD_RETRY_S)
    await _loaded()  # tried again, fails again: logged no more
    assert len(attempts) == 2
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        assert await _local(cands) is cands
    assert sum("failed to load" in r.getMessage() for r in caplog.records) == 1
    clock.advance(local_rerank.LOAD_RETRY_S)
    await _loaded()
    assert [c.content_excerpt for c in await _local(cands)] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_a_load_the_outbound_host_check_refused_marks_no_provider_failing(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`EgressRefused` is a setting to fix, never a provider's failure: searches keep their
    order naming it. The load is tried again after the cool-down, which is how a live
    allowlist change takes effect."""
    from server.core.errors import EgressRefused

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(local_rerank.time, "monotonic", clock.monotonic)
    attempts: list[int] = []

    def _refused(alias: str, family: Any = None) -> Path:
        attempts.append(1)
        if len(attempts) == 1:
            raise EgressRefused("huggingface.co is not an allowed outbound host")
        return tmp_path

    failures: list[str] = []
    monkeypatch.setattr(local_models, "model_dir", _refused)
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")
    await _loaded()
    degradations.begin()
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(2):
            assert await _local(cands) is cands
    assert degradations.current() == [
        "rerank:local: input_order_kept"
        " (EGRESS_REFUSED: huggingface.co is not an allowed outbound host)"
    ]
    assert failures == [] and len(attempts) == 1
    assert _warned(caplog) == [
        "builtin:local:jina-v1-tiny failed to load (EgressRefused('huggingface.co is not an allowed"
        " outbound host')); searches keep their input order and the load is tried again"
        " after 60 s"
    ]
    clock.advance(local_rerank.LOAD_RETRY_S)
    await _loaded()
    assert len(attempts) == 2
    assert [c.content_excerpt for c in await _local(cands)] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_an_alias_loads_its_own_model_once_and_reads_excerpt_chars(
    stub_model: type[_StubCrossEncoder], serving_both: None
) -> None:
    await _loaded("jina-v1-turbo")
    cands = _cands("abcdefgh 1", "ijklmnop 2")
    for _ in range(2):
        await _local(cands, endpoint="builtin:local:jina-v1-turbo", excerpt_chars=4)
    assert [m["model_name"] for m in stub_model.made] == ["jinaai/jina-reranker-v1-turbo-en"]
    assert stub_model.calls[0] == ("q", ["abcd", "ijkl"])


@pytest.mark.asyncio
async def test_only_the_first_candidates_are_scored_and_the_rest_keep_their_order(
    stub_model: type[_StubCrossEncoder],
) -> None:
    await _loaded()
    top = LOCAL_RERANK_TOP
    cands = _cands(*[f"c{i} {i}" for i in range(top + 10)])
    out = await _local(cands)
    assert len(stub_model.calls[0][1]) == top
    assert [c.content_excerpt for c in out] == [
        *(f"c{i} {i}" for i in reversed(range(top))),
        *(f"c{i} {i}" for i in range(top, top + 10)),
    ]
    # the rest were not scored
    assert [c.rank_score for c in out[top:]] == [None] * 10


@pytest.mark.asyncio
async def test_an_inference_error_keeps_the_input_order_and_says_so(
    stub_model: type[_StubCrossEncoder], caplog: pytest.LogCaptureFixture
) -> None:
    await _loaded()
    stub_model.fail = RuntimeError("onnx went away")
    degradations.begin()
    cands = _cands("a 1", "b 2")
    with caplog.at_level(logging.WARNING):
        assert await _local(cands) is cands
    assert any(n.startswith("rerank:local: input_order_kept") for n in degradations.current())
    # its caller still waited: logged once, by the rerank
    assert _warned(caplog) == [
        "builtin:local rerank failed (RuntimeError('onnx went away')); falling back to input order"
    ]


@pytest.mark.asyncio
async def test_no_timeout_given_takes_the_memory_search_rerank_timeout(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """code.search names no timeout: an inference still ends the wait at the setting."""
    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 0.05)
    stub_model.hold = threading.Event()
    degradations.begin()
    cands = _cands("a 1", "b 2")
    try:
        out = await asyncio.wait_for(_local(cands), timeout=2)
    finally:
        stub_model.hold.set()
    assert out is cands
    assert any("rerank:local: input_order_kept" in n for n in degradations.current())


@pytest.mark.asyncio
async def test_one_inference_at_a_time_and_a_cut_one_keeps_the_slot_until_it_ends(
    stub_model: type[_StubCrossEncoder], caplog: pytest.LogCaptureFixture
) -> None:
    """A caller whose deadline passes stops waiting; its inference keeps the slot until
    its thread ends, and a caller cut while it waits for the slot never starts one."""
    await _loaded()
    stub_model.hold = threading.Event()
    cands = _cands("a 1", "b 2")
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        first = asyncio.create_task(_local(cands, timeout_s=0.05))  # cut mid-inference
        await _until(lambda: len(stub_model.calls) == 1)  # the thread runs on, held
        assert await first is cands
    assert "builtin:local rerank failed (TimeoutError())" in caplog.text
    second = await _local(cands, timeout_s=0.05)  # cut waiting for the slot
    assert second is cands and len(stub_model.calls) == 1
    stub_model.hold.set()
    stub_model.hold = None
    third = await _local(cands, timeout_s=5)  # takes the slot once the first thread ends
    assert [c.content_excerpt for c in third] == ["b 2", "a 1"]
    assert len(stub_model.calls) == 2


@pytest.mark.asyncio
async def test_an_inference_that_fails_after_its_caller_left_is_logged_once(
    stub_model: type[_StubCrossEncoder], caplog: pytest.LogCaptureFixture
) -> None:
    """The shield drops its own read of the inference when its caller leaves first, so the
    inference's done callback reads the error: one warning, and no "Task exception was
    never retrieved" when the task is collected."""
    await _loaded()
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # raised once the gate opens
    cands = _cands("a 1", "b 2")
    # no record of the caller's TimeoutError: through its traceback it would keep the
    # inference task, and so its unread error, alive past the test
    with caplog.at_level(logging.ERROR, logger=R.log.name):
        assert await _local(cands, timeout_s=0.05) is cands  # leaves mid-inference
    with caplog.at_level(logging.WARNING):
        stub_model.hold.set()
        await _until(lambda: not local_rerank._turns().slot.locked())
        for _ in range(3):
            await asyncio.sleep(0)
        gc.collect()
    messages = _warned(caplog)
    assert not [m for m in messages if "never retrieved" in m]
    assert messages == [
        "builtin:local:jina-v1-tiny inference failed after its caller left "
        "(RuntimeError('onnx failed'))"
    ]


@pytest.mark.parametrize(("threads", "batch"), [(1, 1), (6, 1), (7, 4)])
@pytest.mark.asyncio
async def test_the_batch_size_follows_the_threads_and_scores_keep_input_order(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    threads: int,
    batch: int,
) -> None:
    """fastembed pads a batch to its longest pair, so one passage dense in tokens makes
    every pair beside it cost as much: up to ONE_PAIR_MAX_THREADS the model gets batches of
    one pair, and on more threads batches of MANY_THREADS_BATCH. Either way the scores come
    back in input order."""
    monkeypatch.setattr(local_rerank, "onnx_threads", lambda: threads)
    await _loaded()
    reranker = local_rerank.reranker("jina-v1-tiny")
    assert await reranker.scores("q", ["a 3", "b 1", "c 2"], 5) == [3.0, 1.0, 2.0]
    assert stub_model.batch_sizes == [batch]


@pytest.mark.asyncio
async def test_a_short_inferences_rate_leaves_a_long_waiter_the_time_to_run(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """A pair costs about PAIR_CHARS characters' worth beyond its text, so the rate of one
    short passage over its text alone prices 30 long ones about 20 times too high, past a
    budget they fit in: with PAIR_CHARS counted, a long search that waits after a short one
    still runs. The holder fails, so it records no rate of its own."""
    await _loaded()
    reranker = local_rerank.reranker("jina-v1-tiny")
    turns = local_rerank._turns()
    stub_model.delay_s = 0.05
    await reranker.scores("q", ["a 1"], 5)  # the short inference sets the rate
    stub_model.delay_s = 0.0
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # the holder's, raised once the gate opens
    holder = asyncio.create_task(reranker.scores("q", ["h 1"], 30))
    await _until(lambda: len(stub_model.calls) == 2)
    stub_model.fail = None
    long = [f"{'x' * 296} {i}" for i in range(30)]
    waiter = asyncio.create_task(reranker.scores("q", long, 30))
    await _until(lambda: turns.waiting == 1)
    stub_model.hold.set()
    assert await waiter == [float(i) for i in range(30)]
    with pytest.raises(RuntimeError, match="onnx failed"):
        await holder
    assert len(stub_model.calls) == 3


@pytest.mark.asyncio
async def test_a_deadline_passed_waiting_for_the_slot_is_busy_not_a_failure(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waiting for the slot is contention in this process: a search whose budget ends
    there keeps its order as busy, and `rerank:local` counts no provider failure."""
    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    stub_model.hold = threading.Event()
    cands = _cands("a 1", "b 2")
    try:
        running = asyncio.create_task(_local(cands, timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        degradations.begin()
        assert await _local(cands, timeout_s=0.05) is cands  # waits, and its budget ends
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
        assert failures == [] and len(stub_model.calls) == 1
        assert local_rerank._turns().waiting == 0
    finally:
        stub_model.hold.set()
    assert [c.content_excerpt for c in await running] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_a_search_arriving_as_the_waiters_slice_ends_leaves_it_the_slot(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice's end cancels the waiter's claim on the slot, so a release before the
    waiter resumes leaves the slot free with nobody woken. A search arriving then gets
    busy, and the waiter takes the slot rather than waiting behind that search too."""
    await _loaded()
    # A slice of 0 queues its end on the loop as it starts: the steps below run in the
    # order they are queued, with no timer.
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 0.0)
    reranker = local_rerank.reranker("jina-v1-tiny")
    turns = local_rerank._turns()
    loop = asyncio.get_running_loop()
    await turns.slot.acquire()  # the holder
    arrived: list[asyncio.Task[list[float]]] = []

    def release_then_arrive() -> None:
        # runs after the waiter's slice ended and before the waiter resumes
        turns.slot.release()
        arrived.append(asyncio.eager_task_factory(loop, reranker.scores("q", ["n 1"], 5)))

    waiter = asyncio.eager_task_factory(loop, reranker.scores("q", ["w 1", "w 2"], 5))
    assert turns.waiting == 1
    loop.call_soon(release_then_arrive)
    assert await waiter == [1.0, 2.0]
    with pytest.raises(local_rerank.Busy):
        await arrived[0]
    assert stub_model.calls == [("q", ["w 1", "w 2"])]


class _Cut:
    """A search.query deadline `seconds` from now, as `run_sections` waits on it."""

    def __init__(self, seconds: float) -> None:
        self.at = time.monotonic() + seconds

    def left(self) -> float:
        return self.at - time.monotonic()


class _RerankingSection:
    """A search.query section (`memory` unless named) whose run reranks `cands` with
    builtin:local under a rerank timeout past the section's deadline, as memory.search's
    and knowledge.search's do."""

    def __init__(self, cands: list[R.RerankCandidate], name: str = "memory") -> None:
        self.cands = cands
        self.name = name

    def applies(self, plan: Any) -> LegCoverage | None:
        return None

    async def run(self, plan: Any) -> sections.SectionResult:
        found = await _local(self.cands, timeout_s=5)
        return sections.SectionResult(
            self.name, found, LegCoverage(leg=self.name, state="searched")
        )


@pytest.mark.asyncio
async def test_a_search_query_section_waiting_for_the_slot_answers_busy_before_its_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """search.query cuts a section still running at its deadline, which counts Loom time,
    and the section then serves none of its hits. The wait for the slot is Loom time, so a
    section whose rerank waits behind another search's inference stops waiting
    CUT_RESERVE_S before the cut and answers with its fused order as busy."""
    await _loaded()
    cands = _cands("a 1", "b 2")
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(cands))
    stub_model.hold = threading.Event()
    holder = asyncio.create_task(_local(cands, timeout_s=5))  # its notes are its own
    await _until(lambda: len(stub_model.calls) == 1)
    degradations.begin()
    plan: Any = SimpleNamespace(sections=frozenset({"memory"}))
    deadline = _Cut(local_rerank.CUT_RESERVE_S + 0.3)
    try:
        results = await sections.run_sections(plan, deadline)
        answered = time.monotonic()
    finally:
        stub_model.hold.set()
    assert [(r.leg.leg, r.leg.state) for r in results] == [("memory", "searched")]
    assert results[0].value is cands and answered < deadline.at
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    assert len(stub_model.calls) == 1
    assert local_rerank._turns().waiting == 0
    assert [c.content_excerpt for c in await holder] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_search_querys_memory_and_knowledge_sections_both_rerank(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """search.query runs its memory and knowledge sections at once, and both may rerank
    with builtin:local: the one that reaches the slot second waits for the first's
    inference and runs its own, which is why a search may wait at all."""
    await _loaded()
    memory, knowledge = _cands("a 1", "b 2"), _cands("c 3", "d 4")
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(memory, "memory"))
    sections.register_section(_RerankingSection(knowledge, "knowledge"))
    stub_model.hold = threading.Event()
    degradations.begin()
    plan: Any = SimpleNamespace(sections=frozenset({"memory", "knowledge"}))
    run = asyncio.create_task(sections.run_sections(plan, _Cut(5)))
    try:
        # one section's inference holds the slot and the other waits for it
        await _until(lambda: len(stub_model.calls) == 1 and local_rerank._turns().waiting == 1)
    finally:
        stub_model.hold.set()
    results = {r.name: r for r in await run}
    assert {n: r.leg.state for n, r in results.items()} == {
        "memory": "searched",
        "knowledge": "searched",
    }
    assert [c.content_excerpt for c in results["memory"].value] == ["b 2", "a 1"]
    assert [c.content_excerpt for c in results["knowledge"].value] == ["d 4", "c 3"]
    assert len(stub_model.calls) == 2 and degradations.current() == []


@pytest.mark.asyncio
async def test_a_waiting_section_reads_its_cut_again_as_the_other_sections_inference_moves_it(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The section deadline counts Loom time, and the inference a section waits for may be
    the other section's, a provider wait, which moves that deadline out as it runs: the
    waiting section reads its cut again as it waits, and still reranks after an inference
    that outlasts both the deadline and the wait's end as they stood when it began."""
    from server.observability import budgets
    from server.operations import registry  # loaded before the request's time starts

    assert "search.query" in registry.OPERATIONS_BY_NAME
    monkeypatch.setattr(settings, "latency_budget_multiplier", 1.0)
    await _loaded()
    memory, knowledge = _cands("a 1", "b 2"), _cands("c 3", "d 4")
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(memory, "memory"))
    sections.register_section(_RerankingSection(knowledge, "knowledge"))
    stub_model.hold = threading.Event()
    degradations.begin()
    plan: Any = SimpleNamespace(sections=frozenset({"memory", "knowledge"}))
    # the deadline leaves the waiting section 0.3 s of wait at first
    first_left_s = local_rerank.CUT_RESERVE_S + 0.3
    budgets.get_overrides().set(
        "search.query", round((first_left_s + sections.SEARCH_RESERVE_S) * 1000)
    )
    try:
        with request_work.bind(request_work.RequestWork()):
            began = time.monotonic()
            run = asyncio.create_task(sections.run_sections(plan, sections.BudgetDeadline()))
            try:
                await _until(
                    lambda: len(stub_model.calls) == 1 and local_rerank._turns().waiting == 1
                )
                await asyncio.sleep(first_left_s + 0.2)
            finally:
                stub_model.hold.set()
            results = {r.name: r for r in await run}
    finally:
        budgets.get_overrides().clear("search.query")
    assert time.monotonic() - began > first_left_s
    assert {n: r.leg.state for n, r in results.items()} == {
        "memory": "searched",
        "knowledge": "searched",
    }
    assert [c.content_excerpt for c in results["memory"].value] == ["b 2", "a 1"]
    assert [c.content_excerpt for c in results["knowledge"].value] == ["d 4", "c 3"]
    assert len(stub_model.calls) == 2 and degradations.current() == []


@pytest.mark.asyncio
async def test_a_search_that_finds_the_slot_free_runs_however_near_its_cut(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """Only a wait for the slot ends CUT_RESERVE_S before the caller's cut: the inference
    is a provider wait, during which the cut can move out (`BudgetDeadline`), so a free slot
    is taken with any time left."""
    await _loaded()
    with cut_deadline.cut_by(lambda: 0.01):
        reranked = await _local(_cands("a 1", "b 2"), timeout_s=5)
    assert [c.content_excerpt for c in reranked] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_a_search_whose_cut_is_due_takes_no_free_slot(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """The caller cuts a task whose cut is due at its next check, so an inference started
    then would only hold the slot: the search keeps its order as busy and starts none, and
    the slot stays free."""
    await _loaded()
    cands = _cands("a 1", "b 2")
    degradations.begin()
    with cut_deadline.cut_by(lambda: 0.0):
        assert await _local(cands, timeout_s=5) is cands
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    assert stub_model.calls == [] and not local_rerank._turns().slot.locked()


@pytest.mark.asyncio
async def test_a_waiter_left_less_time_than_the_last_inference_took_starts_none(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that waited, holding the slot with less time left than the estimate, keeps
    its order as busy and starts no inference that would end past its deadline and hold
    the slot from the next search. No clock races: the holder is held on its gate, the
    estimate is set past any budget while the waiter waits, and the holder's inference
    fails, so it records no rate of its own."""
    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # the holder's, raised once the gate opens
    cands = _cands("a 1", "b 2")
    turns = local_rerank._turns()
    holder = asyncio.create_task(_local(cands, timeout_s=5))  # its notes are its own
    await _until(lambda: len(stub_model.calls) == 1)
    degradations.begin()
    waiter = asyncio.create_task(_local(cands, timeout_s=5))
    await _until(lambda: turns.waiting == 1)
    turns.rate["jina-v1-tiny"] = 1e6  # seconds per character: past any budget
    stub_model.hold.set()
    assert await waiter is cands
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    assert await holder is cands
    assert failures == ["rerank:local"]  # the holder's failed inference, not the waiter
    assert len(stub_model.calls) == 1
    assert not turns.slot.locked()
    assert turns.rate["jina-v1-tiny"] == 1e6  # a failed inference records no rate


@pytest.mark.asyncio
async def test_a_search_that_finds_the_slot_free_starts_whatever_the_estimate(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """Only a search that waited reads the estimate: one past every budget would otherwise
    stop every inference, and with them the readings that would correct it."""
    await _loaded()
    local_rerank._turns().rate["jina-v1-tiny"] = 1e6
    out = await _local(_cands("a 1", "b 2"), timeout_s=5)
    assert [c.content_excerpt for c in out] == ["b 2", "a 1"]
    assert local_rerank._turns().rate["jina-v1-tiny"] < 1e6  # read again from this one


@pytest.mark.asyncio
async def test_a_long_query_reaches_the_model_cut(stub_model: type[_StubCrossEncoder]) -> None:
    """A pair is tokenized whole before its 512-token cut, so the query is cut first."""
    await _loaded()
    out = await R.rerank(
        endpoint="builtin:local",
        prompt_template="",
        query="q" * 1_000_000,
        candidates=_cands("a 1", "b 2"),
    )
    assert [c.content_excerpt for c in out] == ["b 2", "a 1"]
    ((query, _),) = stub_model.calls
    assert query == "q" * local_rerank.QUERY_CHARS


@pytest.mark.asyncio
async def test_each_event_loop_counts_its_own_waiter(stub_model: type[_StubCrossEncoder]) -> None:
    """A search waiting on another loop's slot does not make this loop's searches busy."""
    await _loaded()
    stub_model.hold = threading.Event()
    cands = _cands("a 1", "b 2")
    queued = threading.Event()

    async def _busy_there() -> None:
        running = asyncio.create_task(_local(cands, timeout_s=10))
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(_local(cands, timeout_s=10))
        await _until(lambda: local_rerank._turns().waiting == 1)
        queued.set()
        await asyncio.gather(running, waiting)

    other = threading.Thread(target=asyncio.run, args=(_busy_there(),))
    other.start()
    try:
        await _until(queued.is_set)
        assert local_rerank._turns().waiting == 0
        degradations.begin()
        here = asyncio.create_task(_local(cands, timeout_s=10))
        await _until(lambda: len(stub_model.calls) == 2)  # this loop's slot was free
    finally:
        stub_model.hold.set()
    assert [c.content_excerpt for c in await here] == ["b 2", "a 1"]
    assert degradations.current() == []
    other.join(10)
    assert not other.is_alive() and len(stub_model.calls) == 3


@pytest.mark.asyncio
async def test_a_score_count_that_does_not_match_keeps_the_input_order(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _short(self: Any, query: str, passages: list[str], budget_s: float) -> list[float]:
        return [1.0]

    monkeypatch.setattr(local_rerank.LocalReranker, "scores", _short)
    cands = _cands("a 1", "b 2")
    assert await _local(cands) is cands


@pytest.mark.asyncio
async def test_without_fastembed_each_search_names_the_missing_package(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On an install without fastembed the rerank itself keeps the order on each call,
    the first included, and names the package, with no load started, no provider failure
    and one log line."""
    for name in ("fastembed", "fastembed.rerank", "fastembed.rerank.cross_encoder"):
        monkeypatch.setitem(sys.modules, name, None)  # find_spec and an import both miss it
    monkeypatch.setattr(local_rerank, "_RERANKERS", {})
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_LOGGED", R.LogOnce())
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(2):
            degradations.begin()
            assert await _local(cands) is cands
            assert degradations.current() == [
                "rerank:local: input_order_kept (builtin:local needs the fastembed package,"
                " which this install lacks: install the server with the local-embedder extra)"
            ]
    assert local_rerank._RERANKERS == {} and failures == []
    assert caplog.text.count("needs the fastembed package") == 1


@pytest.mark.asyncio
async def test_an_llm_free_read_keeps_the_local_reranker(
    stub_model: type[_StubCrossEncoder],
) -> None:
    from server.core import llm_free
    from server.knowledge.app import knowledge_search as ks

    await _loaded()
    token = llm_free._read.set(True)
    try:
        out = await _local(_cands("a 1", "b 2"))
        assert [c.content_excerpt for c in out] == ["b 2", "a 1"]
        request = KnowledgeSearchInput(org="o", namespace="n", query="q", rerank="builtin:local")
        assert ks._rerank_endpoint(request) == "builtin:local"
    finally:
        llm_free._read.reset(token)


@pytest.mark.asyncio
async def test_a_switched_off_org_is_refused_not_kept_in_order(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.llm.customer import ModelCallsDisabled

    async def _off() -> Any:
        raise ModelCallsDisabled("model calls are switched off for org 'o'")

    monkeypatch.setattr(R.customer, "require", _off)
    with pytest.raises(ModelCallsDisabled):
        await _local(_cands("a 1", "b 2"))
    assert stub_model.calls == [] and stub_model.made == []


# ---- the searches ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["load", "inference"])
async def test_code_search_keeps_its_fused_order_within_the_bound(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    slow: str,
) -> None:
    """code.search's rerank names no timeout and runs with no request budget by default."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    gate = threading.Event()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 0.1)
    if slow == "load":
        monkeypatch.setattr(
            local_models, "model_dir", lambda alias, family=None: gate.wait(5) and tmp_path
        )
    else:
        await _loaded()
        stub_model.hold = gate
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]
    try:
        ordered, reranked = await asyncio.wait_for(
            code_rerank._rerank_units("builtin:local", "q", units), timeout=2
        )
    finally:
        gate.set()
        await _loaded()  # the loader's write to `made` lands in this test, not a later one
    assert reranked is False and ordered == units
    assert len(stub_model.made) == 1


def _doc_hits(n: int) -> list[Any]:
    from server.knowledge.app.knowledge_search import _SearchHit

    return [
        _SearchHit(
            source_uri=f"d{i}.md",
            chunk_idx=0,
            content=f"text {i}",
            tags=[],
            distance=0.5,
            similarity=0.5,
            namespace="n",
        )
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_code_search_deadline_cuts_a_wait_for_the_slot_as_a_stage(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code.search `deadline_ms` that ends before the rerank timeout cuts a search
    waiting for the slot as it cuts any stage: named in the budget's cut, not as busy,
    and the waiter count goes back to 0."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.deadline import Budget
    from server.code.domain.units import CodeUnit

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 30.0)
    monkeypatch.setattr(code_rerank, "_RERANK_MIN_MS", 0)
    stub_model.hold = threading.Event()
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]
    try:
        running = asyncio.create_task(_local(_cands("a 1", "b 2"), timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        degradations.begin()
        budget = Budget(ms=code_rerank._PAGE_RESERVE_MS + 50)
        result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
        plan = ("builtin:local", 50, 300, None)
        ranked, ordered = await asyncio.wait_for(
            code_rerank._rerank_stage(plan, "q", units, {}, result), timeout=2
        )
        assert ranked == units and ordered == frozenset()
        assert budget.cut == ["rerank cut at the deadline"]
        assert degradations.current() == [] and len(stub_model.calls) == 1
        assert local_rerank._turns().waiting == 0
    finally:
        stub_model.hold.set()
    await running


@pytest.mark.asyncio
async def test_knowledge_search_counts_a_deadline_passed_waiting_for_the_slot_as_busy(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """knowledge.search's rerank timeout reaches builtin:local, which bounds the wait for
    its slot itself: a search whose timeout ends there is busy, not a cut rerank."""
    from server.knowledge.app import knowledge_search as ks

    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    monkeypatch.setattr(settings, "knowledge_search_rerank_timeout_s", 0.05)
    stub_model.hold = threading.Event()
    hits = _doc_hits(3)
    try:
        running = asyncio.create_task(_local(_cands("a 1", "b 2"), timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        degradations.begin()
        out, ordered = await asyncio.wait_for(ks._rerank("builtin:local", "q", hits, 3), 2)
        assert ordered == 0 and out == hits
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
        assert failures == [] and len(stub_model.calls) == 1
        assert local_rerank._turns().waiting == 0
    finally:
        stub_model.hold.set()
    await running


@pytest.mark.asyncio
async def test_knowledge_search_cutting_an_inference_at_its_own_deadline_is_no_failure(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    in_memory_spans: Any,
) -> None:
    """As knowledge.search's cut of any other reranker: the search's own deadline, a
    partial note, no provider failure, and a span that ends without an error;
    memory.search's timeout, the reranker's own, still counts one and fails its span."""
    from opentelemetry.trace import StatusCode

    from server.knowledge.app import knowledge_search as ks

    def span_errors() -> list[bool]:
        spans = in_memory_spans.get_finished_spans()
        return [s.status.status_code is StatusCode.ERROR for s in spans if s.name == "rerank.local"]

    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    monkeypatch.setattr(settings, "knowledge_search_rerank_timeout_s", 0.05)
    stub_model.delay_s = 0.3
    hits = _doc_hits(3)
    degradations.begin()
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        out, ordered = await asyncio.wait_for(ks._rerank("builtin:local", "q", hits, 3), 2)
    assert ordered == 0 and out == hits
    assert degradations.current() == ["rerank:local: input_order_kept (TimeoutError)"]
    assert failures == [] and _warned(caplog) == []
    assert span_errors() == [False]
    await _until(lambda: not local_rerank._turns().slot.locked())
    cands = _cands("a 1", "b 2")
    degradations.begin()
    assert await _local(cands, timeout_s=0.05) is cands  # memory.search's own timeout
    assert degradations.current() == ["rerank:local: input_order_kept (TimeoutError)"]
    assert failures == ["rerank:local"]
    assert span_errors() == [False, True]
    await _until(lambda: not local_rerank._turns().slot.locked())  # no thread outlives it


def test_code_search_default_builtin_local_scores_at_most_its_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deployment's code.search default rerank takes `code_search_rerank_top` units, and
    builtin:local at most LOCAL_RERANK_TOP of them, as a request naming it does."""
    from server.code.app.search import rerank as code_rerank

    monkeypatch.setattr(settings, "code_search_rerank_kinds", "responsibility")
    monkeypatch.setattr(settings, "code_search_rerank_top", 50)
    tops = {}
    for endpoint in ("builtin:local", "builtin:openai"):
        monkeypatch.setattr(settings, "code_search_rerank_default", endpoint)
        tops[endpoint] = code_rerank._default_rerank({"question_kind": "responsibility"})[1]
    assert tops == {"builtin:local": LOCAL_RERANK_TOP, "builtin:openai": 50}


@pytest.mark.asyncio
async def test_code_search_names_only_the_units_builtin_local_scored(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """A request's reranker gets 50 units; builtin:local scores 30, so the stage names those
    30 as ordered and leaves the rest in fused order."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(60)]
    plan = code_rerank._rerank_plan("builtin:local", units, {}, prose=False)
    assert plan[:3] == ("builtin:local", LOCAL_RERANK_TOP, 300)
    assert code_rerank._rerank_plan("builtin:openai", units, {}, prose=False)[1] == 50
    result = SimpleNamespace(budget=None, score_explanation_extra="", pick_confidence="")
    ranked, ordered = await code_rerank._rerank_stage(plan, "q", units, {}, result)
    assert len(stub_model.calls[0][1]) == LOCAL_RERANK_TOP
    assert ordered == {f"u{i}" for i in range(LOCAL_RERANK_TOP)}
    assert [u.unit_id for u in ranked] == [
        *(f"u{i}" for i in reversed(range(LOCAL_RERANK_TOP))),
        *(f"u{i}" for i in range(LOCAL_RERANK_TOP, 60)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["load", "inference"])
async def test_knowledge_search_keeps_its_fused_order_within_the_bound(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    slow: str,
) -> None:
    from server.knowledge.app import knowledge_search as ks

    gate = threading.Event()
    # knowledge.search's own rerank timeout bounds it, not memory.search's
    monkeypatch.setattr(settings, "knowledge_search_rerank_timeout_s", 0.1)
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 30.0)
    if slow == "load":
        monkeypatch.setattr(
            local_models, "model_dir", lambda alias, family=None: gate.wait(5) and tmp_path
        )
    else:
        await _loaded()
        stub_model.hold = gate
    hits = _doc_hits(3)
    try:
        out, ordered = await asyncio.wait_for(ks._rerank("builtin:local", "q", hits, 3), 2)
    finally:
        gate.set()
        await _loaded()  # the loader's write to `made` lands in this test, not a later one
    assert ordered == 0 and out == hits
    assert len(stub_model.made) == 1


def _hit(key: str, score: float, text: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=text,
        distance=1.0 - score,
        similarity=score,
        rank_score=score,
        source="fact",
        session_id="s1",
        namespace="n",
    )


@pytest.mark.asyncio
async def test_an_identifier_pin_keeps_its_slot_and_is_not_scored(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """memory.search sends the local reranker only the rows no identifier pin holds."""
    from server.memory.app.search import ranking

    await _loaded()
    pinned = _hit("ERR_4012", 0.9, "pinned 0.0")
    pinned.score_components["identifier_match"] = 1.0
    hits = [_hit("a", 0.8, "a 0.1"), pinned, _hit("b", 0.6, "b 0.9"), _hit("c", 0.5, "c 0.5")]
    ctx = SimpleNamespace(
        input=SimpleNamespace(org="o", query="q", namespace="n", search_mode="semantic"),
        endpoint="builtin:local",
        prompt_template="",
        all_hits=hits,
        chronological_intent=None,
        actual_work={},
    )
    await ranking._run_external_rerank(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["b", "ERR_4012", "c", "a"]
    assert stub_model.calls == [("q", ["a 0.1", "b 0.9", "c 0.5"])]


@pytest.mark.parametrize(
    ("endpoint", "why"),
    [
        (
            "builtin:local:jina-v1-turbo",
            "builtin:local:jina-v1-turbo is not served here: LOOM_LOCAL_RERANKERS lists jina-v1-tiny",
        ),
        (
            "builtin:local",
            "builtin:local needs the fastembed package, which this install lacks: install the"
            " server with the local-embedder extra",
        ),
    ],
    ids=["unlisted", "no-fastembed"],
)
@pytest.mark.asyncio
async def test_a_stored_alias_this_install_cannot_serve_plans_as_no_reranker(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, why: str
) -> None:
    """A namespace row naming an alias this install does not serve: the search plans as
    with no reranker, its unmatched rows pruned and no reranker's pool taken, and says why
    in `degraded`."""
    from server.core import ch
    from server.memory.app.search import plan
    from server.memory.app.search.scope import _SearchRun
    from server.memory.domain.query_planner import MemorySearchPlan

    class _CH:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, str]:
            return {"rerank_endpoint": endpoint, "rerank_prompt_template": ""}

    monkeypatch.setattr(ch, "get_client", lambda: _CH())
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-tiny")
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: endpoint != "builtin:local")
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_ROW_LOGGED", R.LogOnce())
    degradations.begin()
    planned = MemorySearchPlan(
        search_mode="bm25_hybrid",
        hyde=False,
        include_top_n_unmatched=100,
        rerank="",
        planes=["fact", "lexical", "unmatched"],
        reason="aggregational",
    )
    run = _SearchRun(
        rerank_override="",
        rerank_cfg_task=asyncio.ensure_future(R.get_namespace_rerank_config("o", "n")),
        calibration_task=cast(Any, None),  # not read here
        fanout_task=None,
    )
    asked = MemorySearchInput(**_MEMORY_IDENT)
    sent, replanned, used, _ = await plan._resolve_rerank_endpoint(asked, planned, run, {})
    assert used == ""
    assert replanned.include_top_n_unmatched == sent.include_top_n_unmatched == 0
    assert "unmatched" not in replanned.planes
    assert degradations.current() == [f"rerank:local: input_order_kept ({why})"]


@pytest.mark.asyncio
async def test_each_search_on_a_stored_unserved_alias_notes_it_and_its_row_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, installed: None
) -> None:
    """Each search's config read names the alias in `degraded`; the warning, which names
    the org and namespace that store it, is logged once per row."""
    from server.core import ch

    class _CH:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, str]:
            return {"rerank_endpoint": "builtin:local:jina-v1-turbo", "rerank_prompt_template": ""}

    monkeypatch.setattr(ch, "get_client", lambda: _CH())
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-tiny")
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_ROW_LOGGED", R.LogOnce())
    notes = []
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(2):
            degradations.begin()
            assert await R.get_namespace_rerank_config("acme", "ns") == ("", "")
            notes.append(degradations.current())
    assert (
        notes
        == [
            [
                "rerank:local: input_order_kept (builtin:local:jina-v1-turbo is not served here:"
                " LOOM_LOCAL_RERANKERS lists jina-v1-tiny)"
            ]
        ]
        * 2
    )
    warned = [m for m in _warned(caplog) if "cannot run" in m]
    assert warned == [
        "acme/ns stores a reranker this install cannot run (builtin:local:jina-v1-turbo is not"
        " served here: LOOM_LOCAL_RERANKERS lists jina-v1-tiny): not reranked"
    ]
