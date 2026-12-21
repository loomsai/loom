"""The method of a vector class's scope as a reader resolves it from the state rows
(server/core/vectors/index/methods.py).

A defect these fail on: a renamed slot of the namespace-wide documents or memory scope,
which an older build would no longer read; a method this build does not serve, or a
value it does not know, served as itself instead of as the class's scan; a stored
`brute_force` or a cleared override read as anything but the scan and the class default;
`codes_first` sent to a table without a Quantized codec; a graph served before its build
is ready; a build the release before failed for the index cache read as failed rather
than held; an unreadable state that serves anything but the scan; a scope that ignores the
namespace-wide row; a class default setting that admits a method the build cannot serve,
or one read once and kept; and a migration constant that names no file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import get_args

import pytest

from server.core.vectors import codes_state
from server.core.vectors.index import classes, methods, state
from server.core.vectors.index import domain as vi
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX, state_spec
from server.settings import Settings, settings

ROOT = Path(__file__).resolve().parents[2]
ORG, NS = "acme", "docs"
# The setting that holds each class's default.
DEFAULTS = {
    "documents": "vector_method_default_documents",
    "memory": "vector_method_default_memory",
    "code": "vector_method_default_code",
    "conversations": "vector_method_default_conversations",
    "entities": "vector_method_default_entities",
    "tracker": "vector_method_default_tracker",
    "other": "vector_method_default_other",
}


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """The org's state as `slot_values` answers it, by (namespace, slot). No probe yet:
    the codecs of `CODED_TABLES`."""
    held: dict[tuple[str, str], str] = {}

    async def slot_values(spec: vi.IndexSpec, org: str) -> dict[tuple[str, str], str]:
        assert org == ORG
        return held

    monkeypatch.setattr(state, "slot_values", slot_values)
    return held


@pytest.fixture(autouse=True)
def _fresh_codes() -> object:
    codes_state.reset()
    yield
    codes_state.reset()


async def _method(cls: classes.VectorClass = "documents", scope: str = "") -> methods.MethodState:
    return await methods.method_for(ORG, NS, cls, scope, spec=state_spec(cls))


def test_namespace_wide_documents_and_memory_keep_the_bare_names() -> None:
    assert methods.slot("method", "documents") == "method"
    assert methods.slot("build", "memory") == "build"
    assert methods.slot("reset", "documents") == vi.RESET
    assert methods.slot("purge_due", "memory") == vi.PURGE_DUE


def test_other_scopes_and_classes_are_qualified() -> None:
    assert methods.slot("method", "code", "repo@main") == "method/code/repo@main"
    assert methods.slot("method", "code") == "method/code/"
    assert methods.slot("build", "memory", "private") == "build/memory/private"
    assert methods.slot("method", "documents", "feature/x") == "method/documents/feature/x"
    assert methods.slot("table", "documents") == "table/documents"
    assert methods.slot("copy", "memory", "private") == "copy/memory"


async def test_no_row_reads_the_class_default(rows: dict[tuple[str, str], str]) -> None:
    documents = await _method("documents")
    assert (documents.configured, documents.source) == ("hnsw", "default")
    assert (documents.serving, documents.phase, documents.reason) == (
        "codes_first",
        "queued",
        "not_built",
    )
    memory = await _method("memory")
    assert (memory.configured, memory.serving, memory.phase, memory.reason) == (
        "codes_first",
        "codes_first",
        "ready",
        None,
    )
    assert (memory.source, memory.table, memory.generation, memory.band, memory.fallback) == (
        "default",
        None,
        0,
        0,
        "exact",
    )


async def test_brute_force_reads_as_the_scan(rows: dict[tuple[str, str], str]) -> None:
    """A coded base column scans its codes first; a plain one scans exactly."""
    rows[(NS, "method")] = vi.BRUTE_FORCE
    coded = await _method("documents")
    assert (coded.configured, coded.serving, coded.source, coded.reason) == (
        "codes_first",
        "codes_first",
        "override",
        None,
    )
    codes_state.set_coded(set())
    plain = await _method("documents")
    assert (plain.configured, plain.serving, plain.reason) == ("exact", "exact", None)


async def test_codes_first_on_a_table_without_a_codec_reads_exactly(
    rows: dict[tuple[str, str], str],
) -> None:
    codes_state.set_coded({"loom.memory_embeddings.embedding"})
    assert (await _method("memory")).serving == "codes_first"
    codes_state.set_coded(set())
    plain = await _method("memory")
    assert (plain.configured, plain.serving, plain.reason) == ("exact", "exact", None)


async def test_ivf_is_configured_but_served_as_the_scan(rows: dict[tuple[str, str], str]) -> None:
    rows[(NS, "method")] = "ivf"
    found = await _method("documents")
    assert (found.configured, found.serving, found.phase) == ("ivf", "codes_first", "ready")
    assert (found.source, found.reason, found.table) == ("override", "method_not_served", None)
    rows[(NS, "method/code/")] = "hnsw"
    code = await _method("code")
    assert (code.configured, code.serving, code.reason) == (
        "hnsw",
        "codes_first",
        "method_not_served",
    )


async def test_an_unknown_value_is_the_scan(rows: dict[tuple[str, str], str]) -> None:
    rows[(NS, "method")] = "graph9"
    found = await _method("documents")
    assert (found.configured, found.serving, found.source, found.reason) == (
        "codes_first",
        "codes_first",
        "override",
        "unknown_method",
    )


async def test_hnsw_serves_only_when_built(rows: dict[tuple[str, str], str]) -> None:
    rows[(NS, "method")] = vi.HNSW
    rows[(NS, "build")] = vi.READY
    ready = await _method("documents")
    assert (ready.serving, ready.phase, ready.reason, ready.table) == (
        "hnsw",
        "ready",
        None,
        "loom.chunk_vectors",
    )
    rows[(NS, "build")] = vi.BUILDING
    building = await _method("documents")
    assert (building.serving, building.phase, building.reason, building.table) == (
        "codes_first",
        "building",
        "building",
        None,
    )
    rows[(NS, "build")] = vi.FAILED
    failed = await _method("documents")
    assert (failed.phase, failed.reason) == ("failed", "failed")
    for not_built in (vi.OFF, "verifying"):
        rows[(NS, "build")] = not_built
        queued = await _method("documents")
        assert (queued.phase, queued.reason) == ("queued", "not_built")
    del rows[(NS, "build")]
    missing = await _method("documents")
    assert (missing.serving, missing.phase, missing.reason) == (
        "codes_first",
        "queued",
        "not_built",
    )


@pytest.mark.parametrize(
    ("reason", "phase"),
    [(vi.CACHE_TOO_SMALL, "held"), (vi.RECALL_CHECK_FAILED, "failed"), (None, "failed")],
)
@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
async def test_a_build_the_release_before_failed_for_the_cache_reads_as_held(
    monkeypatch: pytest.MonkeyPatch, store: str, reason: str | None, phase: str
) -> None:
    """A `failed` build row that a build of the release before this one wrote for the
    index cache is a held graph still to build, whether the cached state read its
    detail (ClickHouse) or the reason alone (Postgres); one that failed for another
    reason stays failed."""
    build = {"namespace": NS, "slot": vi.BUILD, "value": vi.FAILED}
    if store == "postgres":
        build["reason"] = reason
    elif reason:
        build["detail"] = json.dumps({"reason": reason})
    read = state._State(
        [{"namespace": NS, "slot": vi.METHOD, "value": vi.HNSW}, build], frozenset({NS}), 0
    )

    async def slot_values(spec: vi.IndexSpec, org: str) -> dict[tuple[str, str], str]:
        return read.values

    monkeypatch.setattr(state, "slot_values", slot_values)
    found = await _method("documents")
    assert (found.serving, found.phase) == ("codes_first", phase)
    assert found.reason == ("not_built" if phase == "held" else "failed")


async def test_an_unreadable_state_serves_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(spec: vi.IndexSpec, org: str) -> None:
        return None

    monkeypatch.setattr(state, "slot_values", unreadable)
    for cls in classes.VECTOR_CLASSES:
        found = await _method(cls)
        assert found.configured == found.serving == methods.class_scan(cls), cls
        assert (found.phase, found.source, found.reason, found.table) == (
            "ready",
            "default",
            "state_unread",
            None,
        )


async def test_a_scope_without_its_own_row_takes_the_namespace_row(
    rows: dict[tuple[str, str], str],
) -> None:
    rows[(NS, "method")] = "exact"
    scoped = await _method("documents", "feature/x")
    assert (scoped.configured, scoped.source, scoped.scope) == ("exact", "override", "feature/x")
    rows[(NS, "method/documents/feature/x")] = "codes_first"
    assert (await _method("documents", "feature/x")).configured == "codes_first"
    # Memory's namespace-wide row is the bare slot of its own state table.
    rows[(NS, "method")] = "exact"
    assert (await _method("memory", "private")).configured == "exact"


async def test_a_cleared_override_reads_the_class_default_without_the_namespace_row(
    rows: dict[tuple[str, str], str],
) -> None:
    rows[(NS, "method")] = "exact"
    rows[(NS, "method/documents/feature/x")] = "default"
    cleared = await _method("documents", "feature/x")
    assert (cleared.configured, cleared.source, cleared.reason) == ("hnsw", "default", "not_built")
    rows[(NS, "method")] = "default"
    assert (await _method("documents")).source == "default"


def test_each_class_reads_its_slots_from_its_own_state_table() -> None:
    assert state_spec("memory") is MEMORY_INDEX
    for cls in classes.VECTOR_CLASSES:
        if cls != "memory":
            assert state_spec(cls) is DOCUMENT_INDEX, cls


def test_the_migration_constant_names_the_file() -> None:
    named = (
        ROOT / "schemas" / "migrations" / f"{methods.METHOD_SLOTS_MIGRATION}_vector_state_class.sql"
    )
    assert named.is_file(), named
    assert "vector_class" in named.read_text()


def test_each_default_setting_admits_only_served_methods() -> None:
    for cls in classes.VECTOR_CLASSES:
        field = Settings.model_fields[DEFAULTS[cls]]
        assert frozenset(get_args(field.annotation)) == methods.SERVED[cls], cls
        assert field.default in methods.SERVED[cls], cls
        assert set(methods.SERVED[cls]) <= set(methods.METHODS), cls


def test_the_class_defaults_of_a_fresh_deployment() -> None:
    assert {cls: methods.class_default(cls) for cls in classes.VECTOR_CLASSES} == {
        "documents": "hnsw",
        "memory": "codes_first",
        "code": "codes_first",
        "conversations": "codes_first",
        "entities": "codes_first",
        "tracker": "codes_first",
        "other": "codes_first",
    }


def test_class_default_reads_each_setting_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    for cls in classes.VECTOR_CLASSES:
        monkeypatch.setattr(settings, DEFAULTS[cls], "exact")
        assert methods.class_default(cls) == "exact", cls
        monkeypatch.undo()
        assert methods.class_default(cls) != "exact", cls


def test_the_scan_before_any_probe_follows_the_coded_tables() -> None:
    assert methods.scan_method("chunks") == "codes_first"
    assert methods.scan_method("loom.code_chunks_prefix") == "exact"
    assert methods.scan_method("events") == "exact"
    codes_state.set_coded({"loom.events.embedding"})
    assert methods.scan_method("events") == "codes_first"
    assert methods.scan_method("chunks") == "exact"
