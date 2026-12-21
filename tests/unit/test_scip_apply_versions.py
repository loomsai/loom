"""The apply worker's delta-version gate and watermark time: versions 1 to 3 apply,
each moving the watermark its producer names, and a version this build does not
know fails the batch. A delta's indexed_at is the watermark's time: a JVM batch
without one, or one outside the store's DateTime range, fails the batch before any
row, and one past the apply time is the apply time."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from server.code.app.index import scip_delta as sd
from server.code.domain.index.blame_range import sha_text
from server.code.workers import scip_apply as w
from tests.unit.scip_apply_fakes import FakeApplyRepo, pending_batch


def _delta(version: int, commit: str, **fields: object) -> str:
    """A serialized delta, as the converter uploads it."""
    return sd.ScipDelta(delta_version=version, commit=commit, **fields).model_dump_json()


def _applying(monkeypatch, applied: list) -> None:
    """The real delta parse and version gate; the apply records what reached it."""

    async def record(repo_, org, ns, delta, *, tier, **_):
        applied.append((ns, delta.delta_version, delta.commit, tier))
        return SimpleNamespace(files=0, symbols_new=0, edges_new=0)

    monkeypatch.setattr(sd, "apply_delta", record)


# When the fast tier reached the indexed commit: the time a JVM batch must name.
_REACHED = 1_760_000_000
_REACHED_AT = datetime.fromtimestamp(_REACHED, tz=UTC).replace(tzinfo=None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "producer,version,indexed_at,key,tier,at",
    [
        ("scip-jvm", 3, _REACHED, "scip_commit_jvm", "jvm", _REACHED_AT),
        ("scip-java", 3, _REACHED, "scip_commit_jvm", "jvm", _REACHED_AT),
        ("scip-java", 1, _REACHED, "scip_commit_jvm", "jvm", _REACHED_AT),
        # no indexed_at: the apply time stands
        ("scip-clang", 1, 0, "scip_commit", "clang", None),
        ("scip-clang", 2, 0, "scip_commit", "clang", None),  # it lists skipped files
        ("scip-python", 1, 0, "scip_commit_py", "python", None),
    ],
)
async def test_each_delta_version_applies_and_advances_only_its_producer_s_watermark(
    monkeypatch, producer: str, version: int, indexed_at: int, key: str, tier: str, at
) -> None:
    """The JVM producer writes version 3 deltas: a build that applies versions 1 and
    2 only refuses them during a rolling upgrade, so it cannot advance the C++
    watermark on a batch it would apply as C++. This build applies each version
    and keys the watermark and the tier by producer."""
    batch = pending_batch("code-x", "b1")
    batch["producer"] = producer
    commit = sha_text(batch["commit_sha"])
    repo = FakeApplyRepo([batch], {"b1": _delta(version, commit, indexed_at=indexed_at)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert (result.batches_applied, result.errors) == (1, [])
    assert applied == [("code-x", version, commit, tier)]
    assert repo.states == [("code-x", key, commit)]
    assert repo.states_at == [(key, at)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("producer", "version"), [("scip-java", 3), ("scip-jvm", 3), ("jvm", 1)])
async def test_a_jvm_batch_without_indexed_at_fails_before_any_row(
    monkeypatch, producer: str, version: int
) -> None:
    """A CI job's `scip_to_delta.py --producer scip-java` without `--indexed-at`, or an
    older uploader's batch: dated at the apply, the JVM watermark would read a file the
    fast tier rewrote while the build ran as current against the build's rows. The
    batch fails before the apply, so no row is written and no watermark moves."""
    batch = pending_batch("code-jvm", "b1")
    batch["producer"] = producer
    repo = FakeApplyRepo([batch], {"b1": _delta(version, "c" * 40)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_failed == 1 and "a JVM upload without indexed_at" in result.errors[0]
    assert applied == [] and repo.states == []
    assert repo.upserts == [("code-jvm", "b1", "failed")]


@pytest.mark.asyncio
async def test_a_mixed_build_poll_applies_v1_and_v3_batches_without_crossing_watermarks(
    monkeypatch,
) -> None:
    """One poll holds a version-1 C++ batch and a version-3 JVM batch: each applies
    at its own version and tier and advances only its own key, so a mixed rollout
    cannot let the JVM batch move the C++ watermark."""
    v1 = pending_batch("code-cpp", "b1")
    v1["producer"] = "scip-clang"
    v3 = pending_batch("code-jvm", "b2")
    v3["producer"] = "scip-jvm"
    v3["commit_sha"] = b"d" * 40
    payloads = {"b1": _delta(1, "c" * 40), "b2": _delta(3, "d" * 40, indexed_at=_REACHED)}
    repo = FakeApplyRepo([v1, v3], payloads)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert (result.batches_applied, result.errors) == (2, [])
    assert applied == [("code-cpp", 1, "c" * 40, "clang"), ("code-jvm", 3, "d" * 40, "jvm")]
    assert repo.states == [
        ("code-cpp", "scip_commit", "c" * 40),
        ("code-jvm", "scip_commit_jvm", "d" * 40),
    ]


@pytest.mark.asyncio
async def test_a_delta_version_this_build_does_not_know_fails_without_an_apply(
    monkeypatch,
) -> None:
    batch = pending_batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    repo = FakeApplyRepo([batch], {"b1": _delta(4, "c" * 40)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_failed == 1 and "unsupported delta_version 4" in result.errors[0]
    assert applied == [] and repo.states == []
    assert repo.upserts == [("code-jvm", "b1", "failed")]


@pytest.mark.asyncio
async def test_a_delta_s_indexed_at_is_the_watermark_s_time(monkeypatch) -> None:
    """A fast-tier file rewritten for a later commit while the build ran must read as
    stale: the watermark's time is the delta's indexed_at, when the fast tier reached
    the indexed commit, not the apply time."""
    batch = pending_batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    repo = FakeApplyRepo([batch], {"b1": _delta(3, "c" * 40, indexed_at=_REACHED)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    _applying(monkeypatch, [])
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 1
    assert repo.states == [("code-jvm", "scip_commit_jvm", "c" * 40)]
    assert repo.states_at == [("scip_commit_jvm", _REACHED_AT)]


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed_at", ["-1", "4294967296", "100000000000000000000", '"soon"'])
async def test_an_indexed_at_the_watermark_column_cannot_hold_fails_before_any_row(
    monkeypatch, indexed_at: str
) -> None:
    """The watermark's time is a DateTime: a value outside its range fails the batch
    at the parse, before the apply writes a row or the watermark moves, instead of
    after the rows landed."""
    batch = pending_batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    payload = '{"delta_version": 3, "commit": "' + "c" * 40 + '", "indexed_at": ' + indexed_at + "}"
    repo = FakeApplyRepo([batch], {"b1": payload})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_failed == 1 and "(at indexed_at)" in result.errors[0]
    assert applied == [] and repo.states == []
    assert repo.upserts == [("code-jvm", "b1", "failed")]


@pytest.mark.asyncio
async def test_an_indexed_at_past_the_apply_time_writes_the_apply_time(monkeypatch) -> None:
    """A watermark dated ahead would read every fast-tier write until then as
    current: a later indexed_at than the apply is the apply time."""
    now = datetime(2026, 6, 1, 12, 0, 0)
    monkeypatch.setattr(w, "naive_utc_now", lambda: now)
    batch = pending_batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    ahead = int(now.replace(tzinfo=UTC).timestamp()) + 3600
    repo = FakeApplyRepo([batch], {"b1": _delta(3, "c" * 40, indexed_at=ahead)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    _applying(monkeypatch, [])
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 1
    assert repo.states_at == [("scip_commit_jvm", now)]
