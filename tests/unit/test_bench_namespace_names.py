"""A bench names each namespace it starts in the shape the server starts one under: an id
with underscores (a case id, a note id, a LongMemEval question id, an arm) takes hyphens."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bench import dialogue_consistency, local_relation_extraction, memory_poison, perltqa
from bench.acceptance import memory_app
from server.core.naming import fits_namespace

ROOT = Path(__file__).resolve().parents[2]


class _Named(Exception):
    pass


def _named(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> list[str]:
    """Patch `module.name` to keep the namespace it is handed and stop the run there."""
    seen: list[str] = []

    def _keep(*args: Any, **kwargs: Any) -> None:
        seen.append(kwargs.get("namespace") or next(a for a in args if isinstance(a, str)))
        raise _Named

    monkeypatch.setattr(module, name, _keep)
    return seen


def test_memory_poison_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _named(monkeypatch, memory_poison, "register_bench_namespace_sync")
    monkeypatch.setattr(memory_poison, "remember_bench_namespace", lambda *_a: None)
    for case in memory_poison.build_cases():
        with pytest.raises(_Named):
            memory_poison.run_case(None, "", "", "o", case)  # type: ignore[arg-type]
    assert seen and all(fits_namespace(ns) for ns in seen), seen


def test_relation_extraction_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    notes = local_relation_extraction.load_notes(ROOT / "bench/fixtures/service_notes_typed.jsonl")
    note = next(n for n in notes if "_" in n.id)
    arm = local_relation_extraction.LoomExtractArm([note], "", "bench-lre-1")
    seen = _named(monkeypatch, arm, "register")
    with pytest.raises(_Named):
        arm.extract(note.text)
    assert fits_namespace(seen[0]), seen
    assert fits_namespace(local_relation_extraction.note_slug(note))


def test_dialogue_consistency_on_longmemeval_ids() -> None:
    class _Loom:
        def mint(self, ns: str) -> None:
            raise _Named(ns)

    d = dialogue_consistency.Dialogue("gpt4_2655b836_abs", "longmemeval", ["q"])
    with pytest.raises(_Named) as e:
        dialogue_consistency.run_dialogue(
            _Loom(), d, run_id="abc123", namespace_prefix="bench-dc", judge=None
        )
    assert fits_namespace(str(e.value)), e.value


def test_perltqa_characters_and_acceptance_arms() -> None:
    assert fits_namespace(perltqa.namespace_of("Zhang Xiaohong", "s"))
    assert fits_namespace(memory_app.arm_namespace("bench-pi-1", 3, 0, "follow_next"))
