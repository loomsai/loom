"""`loom.embed.reuse{path, model, outcome}` and `loom.embed.calls_saved{path, model}`: the
labels are bounded, a write with no miss saved one provider call, and the recorder never
fails its caller."""

from __future__ import annotations

from typing import Any

import pytest

from server.observability import metrics
from server.settings import settings


class _Counter:
    def __init__(self, fails: bool = False) -> None:
        self.added: list[tuple[int, dict[str, str]]] = []
        self.fails = fails

    def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
        if self.fails:
            raise RuntimeError("exporter down")
        self.added.append((amount, dict(attributes or {})))


@pytest.fixture
def counters(monkeypatch: pytest.MonkeyPatch) -> tuple[_Counter, _Counter]:
    reuse, saved = _Counter(), _Counter()
    monkeypatch.setattr(metrics, "_embed_reuse", reuse)
    monkeypatch.setattr(metrics, "_embed_calls_saved", saved)
    return reuse, saved


def _record(**over: Any) -> None:
    kw: dict[str, Any] = {
        "path": "sync",
        "model": "text-embedding-3-small",
        "hits": 3,
        "misses": 0,
        "lookup_failed": False,
    }
    metrics.record_embed_reuse(**{**kw, **over})


def test_a_write_answered_wholly_by_stored_vectors_saved_one_call(
    counters: tuple[_Counter, _Counter],
) -> None:
    reuse, saved = counters
    _record()
    labels = {"path": "sync", "model": "text-embedding-3-small"}
    assert reuse.added == [(3, {**labels, "outcome": "hit"})]
    assert saved.added == [(1, labels)]


@pytest.mark.parametrize(("failed", "outcome"), [(False, "miss"), (True, "lookup_failed")])
def test_a_miss_is_counted_by_why_and_saves_no_call(
    counters: tuple[_Counter, _Counter], failed: bool, outcome: str
) -> None:
    reuse, saved = counters
    _record(hits=2, misses=5, lookup_failed=failed)
    assert [(n, a["outcome"]) for n, a in reuse.added] == [(2, "hit"), (5, outcome)]
    assert saved.added == []


def test_an_unknown_model_reads_unlisted_and_the_deployments_keeps_its_name(
    counters: tuple[_Counter, _Counter], monkeypatch: pytest.MonkeyPatch
) -> None:
    reuse, _ = counters
    monkeypatch.setattr(settings, "embedding_model", "local:bge-small")
    _record(model="someone-elses-model")
    _record(model="local:bge-small")
    assert [a["model"] for _, a in reuse.added] == [metrics.UNLISTED_MODEL, "local:bge-small"]


def test_the_recorder_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_embed_reuse", _Counter(fails=True))
    monkeypatch.setattr(metrics, "_embed_calls_saved", _Counter(fails=True))
    _record()
    monkeypatch.setattr(metrics, "_embed_reuse", None)
    _record()
