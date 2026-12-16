"""`code_calibration` calibrates a code namespace once it is embedded and has no
calibration row naming the served embedding space, one namespace a pass; and a row
written under another embedding space (another model, or the same label at another
endpoint or width) reads as missing; a row that holds a bare label, written before the
fingerprint, keeps serving search while a pass rewrites it under the served space's key."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_ingest import CodeCalibrateOutput
from server.code.app import admin
from server.code.app.index import erasing
from server.code.domain.extract.extractor_stamp import stage_stamps
from server.code.domain.index import repos as repos_mod
from server.code.domain.index.state import CALIBRATION_SOURCE_KEY, STAGE_KEY
from server.code.store import index as cr
from server.code.workers import calibration as w
from server.core import ttl_cache
from server.llm import customer
from server.memory.app import embedder_calibration as ec
from server.workers import pass_context, registry

ORG = "acme"
SERVED = "m-new"
REPLY = CodeCalibrateOutput(
    noise_floor=0.2,
    abstain_threshold=0.25,
    rerank_skip_above=0.7,
    embedder_model=SERVED,
    positives=24,
    distractors=24,
    probe_source="namespace",
    strata=4,
)


class _Cfg:
    source = "config"

    def __init__(self, ns: str) -> None:
        self.org, self.namespace = ORG, ns


def _stored(model: str) -> str:
    """The `embedder_model` a calibration row for `model` carries when written under the
    current embedding settings."""
    c = ec.derive_thresholds([0.7, 0.8, 0.9], [0.4, 0.5, 0.6], [0.1, 0.2], embedder_model=model)
    return str(ec.namespace_calibration_row(ORG, "ns", c)["embedder_model"])


class _CH:
    """`loom.namespace_calibration_result`: the `embedder_model` each namespace's row
    stores, and the namespaces whose row was read, in order."""

    def __init__(self, rows: dict[str, str]) -> None:
        self.rows = rows
        self.reads: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        ns = str((params or {})["ns"])
        self.reads.append(ns)
        model = self.rows.get(ns)
        if model is None:
            return None
        return {
            "embedder_model": model,
            **{
                k: 0.5
                for k in (
                    "similar_p10 similar_p25 similar_p50 similar_p75 distractor_p50 "
                    "distractor_p90 noise_floor rerank_skip_above hyde_fallback_threshold "
                    "query_rewrite_threshold abstain_threshold conflict_threshold "
                    "duplicate_threshold rule_paraphrase_p10 rule_distractor_p90 "
                    "instruction_close_threshold"
                ).split()
            },
            "similar_pairs_n": 20,
            "distractor_pairs_n": 20,
        }


class _Repo:
    """Namespaces by name: `stubs` still to embed and `embedded` live vectors, both under
    the served model; `other_model` names those whose vectors are under another one, and
    `stages` the bootstrap stage of a namespace (ready when not named)."""

    def __init__(
        self,
        state: dict[str, tuple[int, int]],
        other_model: set[str] | None = None,
        stages: dict[str, str] | None = None,
        index_state: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.state = state
        self.other_model = other_model or set()
        self.stages = stages or {}
        self.index_state = index_state or {}

    async def pending_embed_chunks(
        self, org: str, ns: str, model: str, max_attempts: int, limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        return [{}] * min(limit, self.state[ns][0])

    async def has_embedded_chunk(self, org: str, ns: str, model: str) -> bool:
        return self.state[ns][1] > 0 and ns not in self.other_model

    async def get_state(self, org: str, ns: str, key: str) -> str:
        if key == STAGE_KEY:
            return self.stages.get(ns, "ready")
        return "abc123"  # git_head: the first index is done

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        held = self.index_state.get(ns, {})
        return {k: held[k] for k in keys if k in held}


class _Embedder:
    model_name = SERVED


class _World:
    def __init__(self) -> None:
        self.calibrated: list[str] = []
        self.fail = False
        self.failing: set[str] = set()
        self.cancelled: set[str] = set()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    out = _World()

    async def calibrate(org: str, ns: str) -> CodeCalibrateOutput:
        out.calibrated.append(ns)
        if ns in out.cancelled:
            raise asyncio.CancelledError
        if out.fail or ns in out.failing:
            raise RuntimeError("probe failed")
        return REPLY

    async def no_erasure(org: str, ns: str) -> bool:
        return False

    async def nobody_off() -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(admin, "calibrate_namespace", calibrate)
    monkeypatch.setattr(erasing, "being_erased", no_erasure)
    monkeypatch.setattr(customer, "switched_off_orgs", nobody_off)
    monkeypatch.setattr(w, "calibration_applies", lambda: True)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: _Embedder())
    ec.clear_ns_overrides()
    w.forget_failures()
    yield out
    ec.clear_ns_overrides()


def _namespaces(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, tuple[int, int]],
    rows: dict[str, str],
    *,
    other_model: set[str] | None = None,
    stages: dict[str, str] | None = None,
    index_state: dict[str, dict[str, str]] | None = None,
) -> _CH:
    """The configured namespaces (in `state` order), their chunks, their calibration rows."""
    ch = _CH(rows)
    monkeypatch.setattr(repos_mod, "configured_repos", lambda: [_Cfg(n) for n in state])
    monkeypatch.setattr(cr, "CodeRepo", lambda: _Repo(state, other_model, stages, index_state))
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


async def _pass() -> w.CodeCalibrationResult:
    pass_context.begin("code_calibration")
    try:
        return await w.run_pass()
    finally:
        pass_context.clear()


async def test_a_drained_namespace_without_a_row_is_calibrated(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespaces(monkeypatch, {"a": (0, 5)}, {})
    result = await _pass()
    assert world.calibrated == ["a"] and result.calibrated == f"{ORG}/a"


async def test_a_row_under_another_embedder_is_recalibrated(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespaces(monkeypatch, {"a": (0, 5)}, {"a": _stored("m-old")})
    await _pass()
    assert world.calibrated == ["a"]


async def test_a_namespace_still_embedding_or_empty_is_left_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespaces(monkeypatch, {"a": (3, 5), "b": (0, 0)}, {})
    result = await _pass()
    assert world.calibrated == [] and result.calibrated == ""


async def test_vectors_only_under_another_embedder_are_not_calibrated(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After an embedder change nothing is embedded under the served label yet."""
    _namespaces(monkeypatch, {"a": (0, 5)}, {}, other_model={"a"})
    result = await _pass()
    assert world.calibrated == [] and result.calibrated == ""


async def test_a_namespace_still_being_built_is_not_calibrated(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first index built in slices has vectors and no stub between two slices."""
    _namespaces(monkeypatch, {"a": (0, 5)}, {}, stages={"a": "indexing"})
    result = await _pass()
    assert world.calibrated == [] and result.calibrated == ""


async def test_a_row_under_the_served_embedder_is_kept(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespaces(monkeypatch, {"a": (0, 5)}, {"a": _stored(SERVED)})
    await _pass()
    assert world.calibrated == []


async def test_a_fixture_row_is_recalibrated_once_the_chunks_reach_the_running_stamp(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chunker fills the doc rows the namespace's own probes need: a row taken from the
    fixed corpus before then is tried again; one taken from the fixed corpus at the
    running stamp or from the namespace is kept, and so is one written before its source
    was recorded, so an upgrade does not recalibrate every namespace calibrated before the
    source was recorded."""
    running = stage_stamps()["chunk"]
    at = {
        "unrecorded": {"extractor_stamp_chunk": running},
        "before": {"extractor_stamp_chunk": running, CALIBRATION_SOURCE_KEY: "older"},
        "still-migrating": {"extractor_stamp_chunk": "older", CALIBRATION_SOURCE_KEY: "older"},
        "at-running": {"extractor_stamp_chunk": running, CALIBRATION_SOURCE_KEY: running},
        "own": {"extractor_stamp_chunk": running, CALIBRATION_SOURCE_KEY: "namespace"},
        "mid-index": {"extractor_stamp_chunk": running, CALIBRATION_SOURCE_KEY: "unstamped"},
    }
    calibrated = []
    for ns, held in at.items():
        world.calibrated.clear()
        _namespaces(monkeypatch, {ns: (0, 5)}, {ns: _stored(SERVED)}, index_state={ns: held})
        await _pass()
        calibrated += world.calibrated
    assert calibrated == ["before", "mid-index"]


async def test_a_namespace_with_no_row_is_calibrated_before_an_outgrown_fixture_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release that moves the chunk-stage stamp outgrows every fixed-corpus row; a
    namespace with no row still goes first, whatever the configured order."""
    running = stage_stamps()["chunk"]
    outgrown = {"extractor_stamp_chunk": running, CALIBRATION_SOURCE_KEY: "older"}
    _namespaces(
        monkeypatch,
        {"fixture": (0, 5), "new": (0, 5)},
        {"fixture": _stored(SERVED)},
        index_state={"fixture": outgrown},
    )
    await _pass()
    assert world.calibrated == ["new"]
    world.calibrated.clear()
    ch = _namespaces(
        monkeypatch,
        {"fixture": (0, 5), "new": (0, 5)},
        {"fixture": _stored(SERVED), "new": _stored(SERVED)},
        index_state={"fixture": outgrown},
    )
    result = await _pass()
    assert world.calibrated == ["fixture"], "with no namespace missing a row, it is taken"
    assert result.checked == 2 and ch.reads == ["fixture", "new"], "each row is read once"
    world.calibrated.clear()
    _namespaces(
        monkeypatch,
        {"new": (3, 5), "fixture": (0, 5)},
        {"fixture": _stored(SERVED)},
        index_state={"fixture": outgrown},
    )
    await _pass()
    assert world.calibrated == ["fixture"], "a no-row namespace still embedding holds nothing back"


async def test_an_outgrown_fixture_row_waits_for_its_namespace_to_finish_embedding(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace with stubs left to embed keeps its outgrown fixed-corpus row: its own
    probes would read a half-embedded index."""
    running = stage_stamps()["chunk"]
    outgrown = {"extractor_stamp_chunk": running, CALIBRATION_SOURCE_KEY: "older"}
    _namespaces(
        monkeypatch,
        {"fixture": (3, 5)},
        {"fixture": _stored(SERVED)},
        index_state={"fixture": outgrown},
    )
    await _pass()
    assert world.calibrated == []


async def test_an_outgrown_fixture_row_in_a_gated_namespace_is_left_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second sweep takes only namespaces that passed the first sweep's gates: one
    being erased keeps its outgrown row."""
    running = stage_stamps()["chunk"]
    outgrown = {"extractor_stamp_chunk": running, CALIBRATION_SOURCE_KEY: "older"}

    async def erasing_fixture(org: str, ns: str) -> bool:
        return ns == "fixture"

    monkeypatch.setattr(erasing, "being_erased", erasing_fixture)
    _namespaces(
        monkeypatch,
        {"fixture": (0, 5)},
        {"fixture": _stored(SERVED)},
        index_state={"fixture": outgrown},
    )
    result = await _pass()
    assert world.calibrated == [] and result.checked == 0


async def test_one_namespace_is_calibrated_a_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespaces(monkeypatch, {"a": (0, 5), "b": (0, 5)}, {})
    await _pass()
    assert world.calibrated == ["a"]


async def test_a_failed_calibration_is_recorded_and_ends_the_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.fail = True
    _namespaces(monkeypatch, {"a": (0, 5), "b": (0, 5)}, {})
    result = await _pass()
    assert world.calibrated == ["a"] and len(result.errors) == 1 and result.calibrated == ""


async def test_a_namespace_that_keeps_failing_does_not_hold_the_queue(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.failing = {"a"}
    _namespaces(monkeypatch, {"a": (0, 5), "b": (0, 5)}, {})
    first = await _pass()
    second = await _pass()
    assert world.calibrated == ["a", "b"]
    assert first.calibrated == "" and second.calibrated == f"{ORG}/b"


async def test_a_namespace_cancelled_at_the_deadline_does_not_hold_the_queue(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor cancels a pass past its deadline; that pass counts as a failure."""
    world.cancelled = {"a"}
    _namespaces(monkeypatch, {"a": (0, 5), "b": (0, 5)}, {})
    with pytest.raises(asyncio.CancelledError):
        await _pass()
    second = await _pass()
    assert world.calibrated == ["a", "b"] and second.calibrated == f"{ORG}/b"


async def test_a_fake_embedder_is_not_calibrated_and_logs_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(w, "calibration_applies", lambda: False)
    _namespaces(monkeypatch, {"a": (0, 5)}, {})
    result = await _pass()
    assert world.calibrated == [] and result.checked == 0
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_a_failed_namespace_is_tried_again_after_the_cooldown(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    # A non-default interval: the cooldown is three passes of it, not three of 3600 s.
    monkeypatch.setattr(settings, "code_calibration_interval_seconds", 7)
    assert w.cooldown_seconds() == 21.0
    clock = [1000.0]
    monkeypatch.setattr(ttl_cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    world.failing = {"a"}
    _namespaces(monkeypatch, {"a": (0, 5)}, {})
    await _pass()
    await _pass()
    assert world.calibrated == ["a"]
    clock[0] += 20
    await _pass()
    assert world.calibrated == ["a"]
    clock[0] += 2
    await _pass()
    assert world.calibrated == ["a", "a"]


def test_the_worker_is_off_unless_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    def running() -> list[str]:
        return [s.name for s in registry.enabled_workers()]

    assert "code_calibration" not in running()
    monkeypatch.setattr(settings, "code_calibration_enabled", True)
    assert "code_calibration" in running()


def test_the_pass_deadline_fits_one_calibration_not_the_default() -> None:
    assert registry.pass_deadline_seconds("code_calibration") == w.MAX_PASS_SECONDS


async def test_a_memory_row_under_another_embedder_reads_as_missing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "server.core.ch.get_client", lambda: _CH({"mem": _stored("m-old"), "now": _stored(SERVED)})
    )
    assert await ec.get_namespace_calibration(ORG, "mem") is None
    current = await ec.get_namespace_calibration(ORG, "now")
    assert current is not None and current.embedder_model == SERVED


async def test_a_code_row_under_another_embedder_reads_as_missing_for_the_gates(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.common import resolve_code_thresholds

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH({"code-a": _stored("m-old")}))
    stale = await resolve_code_thresholds(ORG, "code-a")
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH({"code-a": _stored(SERVED)}))
    ec.clear_ns_overrides()
    assert await resolve_code_thresholds(ORG, "code-a") != stale


def test_a_namespace_row_names_its_embedding_space() -> None:
    assert _stored(SERVED) == ec.shared_key(SERVED) != SERVED


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("embedding_base_url", "https://other-endpoint.example/v1"),
        ("embedding_dim", 1024),
    ],
)
async def test_a_rebuild_that_keeps_the_model_label_reads_the_row_as_missing(
    world: _World, monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    """The label stays and the vectors are rebuilt at another endpoint or width: the row
    written before describes the old space, so it is missing and the namespace recalibrates."""
    _namespaces(monkeypatch, {"a": (0, 5)}, {"a": _stored(SERVED)})
    assert await ec.get_namespace_calibration(ORG, "a") is not None
    await _pass()
    assert world.calibrated == []
    ec.clear_ns_overrides()
    monkeypatch.setattr(ec.settings, field, value)
    assert await ec.get_namespace_calibration(ORG, "a") is None
    await _pass()
    assert world.calibrated == ["a"]


async def test_a_bare_label_row_is_served_and_refreshed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the build before the fingerprint wrote holds the bare label: search keeps
    serving it, so replicas of both builds read the same thresholds, and a pass probes
    the namespace and rewrites the row under the served space's key."""
    _namespaces(monkeypatch, {"a": (0, 5)}, {"a": SERVED})
    row = await ec.get_namespace_calibration(ORG, "a")
    assert row is not None and row.embedder_model == SERVED
    await _pass()
    assert world.calibrated == ["a"]


async def test_a_bare_label_row_the_worker_refreshed_reads_as_missing_after_a_width_change(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass records the space the row was probed in: a later width change under the
    same label reads as missing and the next pass calibrates again, so the row can no
    longer vouch for a space it was not measured in."""
    rows = {"a": SERVED}
    _namespaces(monkeypatch, {"a": (0, 5)}, rows)

    async def calibrate(org: str, ns: str) -> CodeCalibrateOutput:
        world.calibrated.append(ns)
        rows[ns] = _stored(SERVED)  # what persist_namespace_calibration writes
        return REPLY

    monkeypatch.setattr(admin, "calibrate_namespace", calibrate)
    assert await ec.get_namespace_calibration(ORG, "a") is not None
    await _pass()
    assert world.calibrated == ["a"] and rows == {"a": _stored(SERVED)}
    ec.clear_ns_overrides()
    monkeypatch.setattr(ec.settings, "embedding_dim", 1024)
    assert await ec.get_namespace_calibration(ORG, "a") is None
    await _pass()
    assert world.calibrated == ["a", "a"]


async def test_a_bare_label_row_under_another_label_reads_as_missing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespaces(monkeypatch, {"a": (0, 5)}, {"a": "m-old"})
    assert await ec.get_namespace_calibration(ORG, "a") is None
    await _pass()
    assert world.calibrated == ["a"]


async def test_a_legacy_row_keeps_its_thresholds_while_the_worker_is_off(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.common import resolve_code_thresholds

    _namespaces(monkeypatch, {"a": (0, 5)}, {"a": SERVED})
    assert "code_calibration" not in [s.name for s in registry.enabled_workers()]
    legacy = await resolve_code_thresholds(ORG, "a")
    ec.clear_ns_overrides()
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH({"a": _stored(SERVED)}))
    assert await resolve_code_thresholds(ORG, "a") == legacy
    ec.clear_ns_overrides()
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH({}))
    assert await resolve_code_thresholds(ORG, "a") != legacy
