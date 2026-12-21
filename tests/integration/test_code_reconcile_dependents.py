"""A reconcile heal re-resolves the untouched files whose names it changed.

The heal re-ingests a file whose blob moved at the branch head. When that adds or
removes a definition, the files that call it were not touched, so only the dependents
step re-derives them: a declined site binds to a definition the heal added, and an
edge into a definition the heal removed is retired and declined again. Against the
live ClickHouse, a real git repository and the real reconcile; skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_LIB = b"namespace DB {\nint other() { return 1; }\n}\n"
_LIB_HELPER = b"namespace DB {\nint other() { return 1; }\nint helper() { return 2; }\n}\n"
_EDGE_FIELDS = (
    "tier",
    "edge_kind",
    "path",
    "line",
    "from_qualified_name",
    "to_qualified_name",
    "to_symbol_id",
    "confidence",
    "indexed_commit",
)


def _caller(i: int) -> bytes:
    return f"namespace DB {{\nint run{i}() {{ return helper(); }}\n}}\n".encode()


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes]) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture
async def env(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    _git(tmp_path, "init", "-q")
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    cfg = repo_config(
        org=unique_org("heal-deps"),
        namespace=f"code-heal-{os.urandom(4).hex()}",
        git_dir=str(tmp_path / ".git"),
        path_prefixes=("src/",),
        embed_reuse_from="",
    )
    return CodeRepo(), cfg, tmp_path, embedder


async def _index(repo: Any, cfg: Any, embedder: Any, sha: str, paths: list[str]) -> None:
    """The index as the commit walk left it at `sha`, one file after another."""
    from server.code.app.index.gitrepo import show_file
    from server.code.app.index.ingest import ingest_file

    for path in paths:
        await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            source=await show_file(cfg.git_dir, sha, path),
            commit_sha=sha,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )


async def _reconcile(repo: Any, cfg: Any, head: str) -> Any:
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_reconcile(repo, cfg, head, result)
    assert result.errors == []
    return result


async def _helper_id(repo: Any, cfg: Any) -> str:
    (row,) = await repo.symbols_by_name(cfg.org, cfg.namespace, "DB::helper")
    return str(row["symbol_id"])


async def _edges_to(repo: Any, cfg: Any, path: str, symbol_id: str) -> list[dict[str, Any]]:
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
    return [e for e in edges if e["to_symbol_id"] == symbol_id]


def _text(value: Any) -> Any:
    """A FixedString column (a commit sha) reads back as bytes."""
    return value.decode() if isinstance(value, bytes) else value


async def _declined(repo: Any, cfg: Any, path: str) -> list[tuple[str, str, int, str]]:
    misses = await repo.live_call_misses_for_path(cfg.org, cfg.namespace, path)
    return [
        (m["callee_name"], m["disposition"], int(m["line"]), _text(m["indexed_commit"]))
        for m in misses
    ]


async def test_a_definition_the_heal_adds_binds_an_untouched_callers_declined_site(env) -> None:
    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched
    result = await _reconcile(repo, cfg, head)

    assert result.healed == 1, "lib.cpp's blob moved: the heal re-ingested it"
    helper = await _helper_id(repo, cfg)
    (edge,) = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert {k: _text(edge[k]) for k in _EDGE_FIELDS} == {
        "tier": "treesitter",
        "edge_kind": "calls",
        "path": "src/caller0.cpp",
        "line": 2,
        "from_qualified_name": "DB::run0",
        "to_qualified_name": "DB::helper",
        "to_symbol_id": helper,
        "confidence": pytest.approx(0.6),  # Float32
        "indexed_commit": head,
    }
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert result.closure_resolved == 1


async def test_a_definition_the_heal_removes_retires_the_untouched_callers_edge(env) -> None:
    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    helper = await _helper_id(repo, cfg)
    assert len(await _edges_to(repo, cfg, "src/caller0.cpp", helper)) == 1

    head = _commit(work, {"src/lib.cpp": _LIB})  # caller0.cpp untouched
    result = await _reconcile(repo, cfg, head)

    assert result.healed == 1
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == [], "no edge outlives it"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]
    assert result.dependents_reingested == 1 and result.dependents_queued == 0


async def test_a_symbol_rechunk_binds_a_caller_that_sorts_before_the_new_definition(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-chunk re-derives the files in path order, so `a_caller.cpp` resolves before
    `lib.cpp` gains `helper` (here, an older extractor's rows for lib.cpp lack it); the
    edge walk after the symbol walk binds the site before the stamp completes."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.ingest import ingest_file
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp as es
    from server.settings import settings

    repo, cfg, work, embedder = env
    head = _commit(work, {"src/a_caller.cpp": _caller(0), "src/lib.cpp": _LIB_HELPER})
    await _index(repo, cfg, embedder, head, ["src/a_caller.cpp"])
    await ingest_file(
        repo,
        cfg.org,
        cfg.namespace,
        path="src/lib.cpp",
        source=_LIB,
        commit_sha=head,
        embedding_model=embedder.model_name,
        embedder=embedder,
    )
    for key in ("extractor_stamp", *(f"extractor_stamp_{s}" for s in es.STAGES)):
        await repo.set_state(cfg.org, cfg.namespace, key, "old")
    monkeypatch.setattr(es, "extractor_stamp", lambda: "new")
    monkeypatch.setattr(es, "stage_stamps", lambda: dict.fromkeys(es.STAGES, "new"))
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 10)

    async def rechunk() -> None:
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert result.errors == []

    # The caller must resolve before lib.cpp publishes helper, or the edge walk has nothing to fix.
    with monkeypatch.context() as first_walk:
        first_walk.setattr(settings, "code_extractor_rechunk_concurrency", 1)
        await rechunk()
    assert await _declined(repo, cfg, "src/a_caller.cpp") == [("helper", "unresolved", 2, head)]
    embedded: list[str] = []
    for name in ("embed", "embed_many"):
        method = getattr(embedder, name)

        async def counted(*a: Any, _m: Any = method, _n: str = name, **k: Any) -> Any:
            embedded.append(_n)
            return await _m(*a, **k)

        monkeypatch.setattr(embedder, name, counted)
    await rechunk()
    assert embedded == [], "the edge walk writes no chunk, so it embeds nothing"
    (edge,) = await _edges_to(repo, cfg, "src/a_caller.cpp", await _helper_id(repo, cfg))
    assert _text(edge["indexed_commit"]) == head
    assert await _declined(repo, cfg, "src/a_caller.cpp") == []
    state = await repo.all_state(cfg.org, cfg.namespace)
    assert state["extractor_stamp"]["value"] == "new"


async def test_the_heals_dependents_keep_the_cap_and_queue_the_overflow(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from server.code.app.index import dependents
    from server.settings import settings

    repo, cfg, work, embedder = env
    callers = [f"src/caller{i}.cpp" for i in range(3)]
    first = _commit(
        work, {"src/lib.cpp": _LIB_HELPER} | {p: _caller(i) for i, p in enumerate(callers)}
    )
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", *callers])
    helper = await _helper_id(repo, cfg)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 1)

    head = _commit(work, {"src/lib.cpp": _LIB})
    result = await _reconcile(repo, cfg, head)

    assert (result.dependents_reingested, result.dependents_queued) == (1, 2)
    assert await _edges_to(repo, cfg, callers[0], helper) == [], "the first under the cap"
    for path in callers[1:]:
        assert len(await _edges_to(repo, cfg, path, helper)) == 1, "left for the queue"
    queued, detail = await dependents.read_pending(repo, cfg.org, cfg.namespace)
    assert queued == callers[1:] and detail["head"] == head[:12]
    state = await repo.all_state(cfg.org, cfg.namespace)
    assert json.loads(state["reconcile"]["detail"])["dependents_pending"] == 2

    # the next reconcile drains the queue ahead of its own heal
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    drained = await _reconcile(repo, cfg, head)
    assert drained.dependents_drained == 2
    for path in callers:
        assert await _edges_to(repo, cfg, path, helper) == []
        assert await _declined(repo, cfg, path) == [("helper", "unresolved", 2, head)]
    assert (await dependents.read_pending(repo, cfg.org, cfg.namespace))[0] == []


async def _reconcile_detail(repo: Any, cfg: Any) -> dict[str, Any]:
    import json

    state = await repo.all_state(cfg.org, cfg.namespace)
    detail: dict[str, Any] = json.loads(state["reconcile"]["detail"])
    return detail


async def test_a_definition_a_gone_path_retired_releases_the_untouched_callers_edge(env) -> None:
    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    helper = await _helper_id(repo, cfg)
    assert len(await _edges_to(repo, cfg, "src/caller0.cpp", helper)) == 1

    _git(work, "rm", "-q", "src/lib.cpp")  # caller0.cpp untouched
    _git(work, "commit", "-qm", "drop lib")
    head = _git(work, "rev-parse", "HEAD")
    result = await _reconcile(repo, cfg, head)

    detail = await _reconcile_detail(repo, cfg)
    assert (detail["gone"], detail["gone_tombstoned"], detail["healed"]) == (1, 1, 0), (
        "lib.cpp's row recorded its blob, so the head tree judged it gone and the "
        "reconcile tombstoned it"
    )
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == [], "no edge outlives it"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]
    assert result.dependents_reingested == 1


async def test_a_definition_the_backfill_adds_binds_an_untouched_callers_declined_site(
    env,
) -> None:
    repo, cfg, work, embedder = env
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, head, ["src/caller0.cpp"])  # the walk never reached lib.cpp
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]

    result = await _reconcile(repo, cfg, head)

    detail = await _reconcile_detail(repo, cfg)
    assert (detail["missing"], detail["backfilled"], detail["healed"]) == (0, 1, 0)
    helper = await _helper_id(repo, cfg)
    (edge,) = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert (
        _text(edge["to_qualified_name"]),
        edge["confidence"],
        _text(edge["indexed_commit"]),
    ) == (
        "DB::helper",
        pytest.approx(0.6),
        head,
    )
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert result.closure_resolved == 1


class _Killed(BaseException):
    """The worker dies: nothing after this point runs, no handler catches it."""


async def test_a_worker_killed_between_the_heal_and_its_dependents_refreshes_the_callers_on_restart(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import dependents, ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(reconcile, "resolve_heal_dependents", killed)
        with git_text_source(cfg.git_dir, head), pytest.raises(_Killed):
            await ingest_pass._maybe_reconcile(repo, cfg, head, CodeIngestResult())
    helper = await _helper_id(repo, cfg)  # the heal's rows are durable
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == []
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    restarted = await _reconcile(repo, cfg, head)

    assert restarted.healed == 0, "lib.cpp is no longer stale: the restart heals nothing"
    edges = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert len(edges) == 1, "the restart binds the caller's declined site"
    assert (_text(edges[0]["to_qualified_name"]), edges[0]["confidence"]) == (
        "DB::helper",
        pytest.approx(0.6),
    )
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert restarted.closure_resolved == 1
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_the_previous_builds_queue_write_keeps_a_killed_heals_record(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """During a rolling upgrade the previous build still drains and enqueues the
    dependents queue, and its writer rewrites the queue's row knowing nothing of the
    record. A worker of this build killed between its heal and its step keeps its
    record through that write, and the restart binds the caller from it."""
    import json
    import time

    from server.code.app.index import dependents, ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(reconcile, "resolve_heal_dependents", killed)
        with git_text_source(cfg.git_dir, head), pytest.raises(_Killed):
            await ingest_pass._maybe_reconcile(repo, cfg, head, CodeIngestResult())
    # The previous build's `write_pending`, as its drain or enqueue writes the row.
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        dependents.PENDING_KEY,
        "0",
        detail=json.dumps(
            {"at": int(time.time()), "head": head[:12], "paths": [], "dropped_total": 0}
        ),
    )
    helper = await _helper_id(repo, cfg)
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    restarted = await _reconcile(repo, cfg, head)

    assert restarted.healed == 0, "lib.cpp is no longer stale: the restart heals nothing"
    edges = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert len(edges) == 1, "the restart binds the caller's declined site from the record"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"


async def test_a_dependents_step_that_fails_is_run_again_by_the_next_reconcile(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import dependents, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    helper = await _helper_id(repo, cfg)
    head = _commit(work, {"src/lib.cpp": _LIB})  # caller0.cpp untouched

    async def down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("ch down")

    failed = CodeIngestResult()
    with monkeypatch.context() as m:
        m.setattr(dependents, "run_for_commit", down)
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_reconcile(repo, cfg, head, failed)
    assert failed.healed == 1 and any("dependents: RuntimeError" in e for e in failed.errors)
    assert len(await _edges_to(repo, cfg, "src/caller0.cpp", helper)) == 1, "nothing ran"

    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    again = await _reconcile(repo, cfg, head)

    assert again.healed == 0
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == [], "no edge outlives it"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]
    assert again.dependents_reingested == 1
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_cli_heal_killed_before_its_dependents_leaves_them_to_the_next_run(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom code reconcile --heal` records what it is about to heal as the worker's
    reconcile does: killed between the heal and the dependents step, the next run
    finds nothing stale and still binds the caller from the record."""
    import argparse
    from unittest.mock import AsyncMock

    from server.cli import code_maintenance
    from server.code.app.index import dependents, gitrepo, reconcile

    repo, cfg, work, embedder = env
    monkeypatch.setattr(embedder, "model_name", "cli-heal-model")  # not the fallback's name
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched
    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_maintenance, "connect_declared", AsyncMock())
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
    args = argparse.Namespace(heal=True, no_fetch=True, max_commits=50, show=0, limit=0)

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(reconcile, "resolve_heal_dependents", killed)
        with pytest.raises(_Killed):
            await code_maintenance._reconcile(args)
    helper = await _helper_id(repo, cfg)  # the heal's rows are durable
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == []
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    assert await code_maintenance._reconcile(args) == 0

    edges = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert len(edges) == 1, "the next run binds the caller's declined site"
    assert (_text(edges[0]["to_qualified_name"]), edges[0]["confidence"]) == (
        "DB::helper",
        pytest.approx(0.6),
    )
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}
