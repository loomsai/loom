"""A file whose compiler-tier document a delta skipped reads as stale, although the
tier's watermark moved past the file's last change, until a later delta of this build
applies it. The marks stay out of the whole-namespace state reads."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import scip_delta, scip_full
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.scip_delta import (
    ScipDelta,
    ScipEdge,
    ScipFile,
    ScipSymbol,
    apply_delta,
)
from server.code.app.symbol.coverage import _ctor_edge_coverage
from server.code.store.index import CodeRepo
from server.code.workers import scip_apply
from server.code.workers import scip_delta as delta_worker
from server.core.ch import get_client
from server.workers import pass_context
from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

BAD = "src/bad.cpp"
OTHER = "src/a.cpp"


async def _repo(ch_client: Any, org: str, ns: str, paths: list[str]) -> CodeRepo:
    """The files, changed before the tier ran, and the constructor-calls bit set."""
    changed = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)
    ch_client.insert(
        "loom.code_files",
        [[org, ns, p, changed] for p in paths],
        column_names=["org", "namespace", "path", "created_at"],
    )
    await get_client().connect()
    repo = CodeRepo()
    await repo.set_state(org, ns, "scip_ctor_calls", "1")
    return repo


async def _read(repo: CodeRepo, org: str, ns: str) -> tuple[set[str], set[str], bool]:
    """(stale paths of `BAD`, clang marks, constructor coverage complete)."""
    coverage, _ = await _ctor_edge_coverage(repo, org, ns)
    return (
        await repo.scip_stale_paths(org, ns, [BAD]),
        await repo.scip_stale_marks(org, ns, "clang"),
        coverage,
    )


async def _skip(repo: CodeRepo, org: str, ns: str) -> None:
    """A delta that skips `BAD`'s document, and the watermark after it."""
    await apply_delta(repo, org, ns, ScipDelta(commit="b" * 40, skipped_files=[BAD]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "b" * 40)


def _retry() -> ScipFile:
    return ScipFile(
        path=BAD,
        symbols=[ScipSymbol(qualified_name="make", line_start=3, line_end=5)],
        edges=[ScipEdge(from_qualified_name="make", to_qualified_name="Widget", line=4)],
    )


def _other() -> ScipFile:
    return ScipFile(path=OTHER, symbols=[ScipSymbol(qualified_name="other", line_start=1)])


async def _previous_build_apply(
    repo: CodeRepo, org: str, ns: str, commit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous build's completed apply of `BAD` and its watermark write: this
    build's apply without `_mark_stale` (a version-1 delta lists no skipped files)."""

    async def no_marks(*a: Any) -> None:
        return None

    with monkeypatch.context() as previous_build:
        previous_build.setattr(scip_delta, "_mark_stale", no_marks)
        await apply_delta(repo, org, ns, ScipDelta(commit=commit, files=[_retry()]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", commit)


def _fail_edges(repo: CodeRepo, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every `code_edges` insert raises after the round's symbol insert landed."""
    insert_rows = repo.insert_rows

    async def edges_fail(table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_edges":
            raise ConnectionError("edge insert failed")
        await insert_rows(table, rows)

    monkeypatch.setattr(repo, "insert_rows", edges_fail)


async def _failed_retry(repo: CodeRepo, org: str, ns: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as failing:
        _fail_edges(repo, failing)
        with pytest.raises(ConnectionError):
            await apply_delta(
                repo, org, ns, ScipDelta(commit="c" * 40, files=[_retry()]), tier="clang"
            )
    # the round's symbol insert landed before the edge insert failed
    assert (await repo.live_symbols_for_paths(org, ns, [BAD], "scip")).get(BAD)


@pytest.mark.asyncio
async def test_a_skipped_document_is_stale_until_a_delta_applies_it(ch_client: Any) -> None:
    org, ns = unique_org("scip-stale-mark"), "code-stale-mark"
    paths = [OTHER, BAD]
    repo = await _repo(ch_client, org, ns, paths)
    await repo.set_state(org, ns, "scip_commit", "a" * 40)  # the tier ran after the change
    assert await repo.scip_stale_paths(org, ns, paths) == set()

    await _skip(repo, org, ns)
    assert await repo.scip_stale_paths(org, ns, paths) == {BAD}
    assert await repo.scip_stale_marks(org, ns, "clang") == {BAD}
    assert await repo.scip_stale_marks(org, ns, "python") == set()
    assert not any(k.startswith("scip_stale:") for k in await repo.all_state(org, ns))
    many = await repo.all_state_many([(org, ns)])
    assert not any(k.startswith("scip_stale:") for k in many[(org, ns)])

    await apply_delta(
        repo, org, ns, ScipDelta(commit="c" * 40, files=[ScipFile(path=BAD)]), tier="clang"
    )
    assert await repo.scip_stale_paths(org, ns, paths) == set()
    assert await repo.scip_stale_marks(org, ns, "clang") == set()


@pytest.mark.asyncio
async def test_a_withdrawn_claim_reaches_a_reader_that_cached_it(ch_client: Any) -> None:
    """A reader's probe caches the recorded claim; another repository applies a full C++
    delta that withholds it and lists no skipped file. The reader's next read, with no
    cache cleared, finds the claim withdrawn; the next clean full run restores it."""
    org, ns = unique_org("scip-ctor-withdrawn"), "code-ctor-withdrawn"
    writer = await _repo(ch_client, org, ns, [OTHER])
    reader = CodeRepo()
    assert (await _ctor_edge_coverage(reader, org, ns))[0] is True
    before = int(time.time())
    await apply_delta(writer, org, ns, ScipDelta(commit="b" * 40, features=["full"]), tier="clang")
    row = (await reader.all_state(org, ns))["scip_ctor_calls"]
    assert row["value"] == "0"
    detail = json.loads(row["detail"])
    assert detail.keys() == {"commit", "at"} and detail["commit"] == "b" * 40
    assert before <= detail["at"] <= int(time.time())
    since = datetime.fromtimestamp(before, UTC).replace(tzinfo=None)
    assert since <= row["updated_at"] <= datetime.now(UTC).replace(tzinfo=None)
    assert (await _ctor_edge_coverage(reader, org, ns))[0] is False
    clean = ScipDelta(commit="c" * 40, features=["ctor_calls", "full"])
    await apply_delta(writer, org, ns, clean, tier="clang")
    assert (await _ctor_edge_coverage(reader, org, ns))[0] is True


@pytest.mark.asyncio
async def test_a_refresh_by_the_previous_build_keeps_the_mark_until_this_build_writes(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rollout or rollback order: this build marks a skipped file, then the previous
    build, which writes no marks, applies the file and moves the watermark. A read still
    counts the mark: only this build's apply of the file empties one, and the previous
    build writes none. Once this build is back and applies the file, the mark is emptied;
    a later skip marks it again."""
    org, ns = unique_org("scip-stale-rollout"), "code-stale-rollout"
    repo = await _repo(ch_client, org, ns, [BAD])
    await _skip(repo, org, ns)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await _previous_build_apply(repo, org, ns, "c" * 40, monkeypatch)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await apply_delta(repo, org, ns, ScipDelta(commit="d" * 40, files=[_retry()]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "d" * 40)
    assert await _read(repo, org, ns) == (set(), set(), True)

    await apply_delta(repo, org, ns, ScipDelta(commit="e" * 40, skipped_files=[BAD]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "e" * 40)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)


@pytest.mark.asyncio
async def test_a_watermark_write_by_the_previous_build_keeps_the_mark_over_a_failed_apply(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This build marks a skipped file; a retry inserts its symbols and its edge insert
    fails; then a worker of the previous build moves the tier's watermark over a window
    that changes no C++ file. That build's no-change step is the watermark write alone.
    The mark still counts until this build applies the file."""
    org, ns = unique_org("scip-stale-prev-wm"), "code-stale-prev-wm"
    repo = await _repo(ch_client, org, ns, [BAD])
    await _skip(repo, org, ns)
    await _failed_retry(repo, org, ns, monkeypatch)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await repo.set_state(org, ns, "scip_commit", "d" * 40)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await apply_delta(repo, org, ns, ScipDelta(commit="e" * 40, files=[_retry()]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "e" * 40)
    assert await _read(repo, org, ns) == (set(), set(), True)


@pytest.mark.asyncio
async def test_a_failed_apply_keeps_the_mark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry of a skipped file inserts its symbols, then the round's edge insert
    fails: the watermark stays where the skip left it. The mark still counts, so the
    file reads stale and constructor coverage incomplete. The previous build's retry
    that lands both inserts and moves the watermark leaves it counting too."""
    org, ns = unique_org("scip-stale-partial"), "code-stale-partial"
    repo = await _repo(ch_client, org, ns, [BAD])
    await _skip(repo, org, ns)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await _failed_retry(repo, org, ns, monkeypatch)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await _previous_build_apply(repo, org, ns, "c" * 40, monkeypatch)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)


@pytest.mark.asyncio
async def test_an_apply_of_another_file_keeps_the_mark_over_a_failed_apply(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed retry of the marked file, then a completed apply that does not name it
    (an upload's next batch) and the tier's watermark after it: the mark still counts
    until an apply of the file completes."""
    org, ns = unique_org("scip-stale-other"), "code-stale-other"
    repo = await _repo(ch_client, org, ns, [BAD, OTHER])
    await _skip(repo, org, ns)
    await _failed_retry(repo, org, ns, monkeypatch)

    await apply_delta(repo, org, ns, ScipDelta(commit="d" * 40, files=[_other()]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "d" * 40)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await apply_delta(repo, org, ns, ScipDelta(commit="e" * 40, files=[_retry()]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "e" * 40)
    assert await _read(repo, org, ns) == (set(), set(), True)


@pytest.mark.asyncio
async def test_a_failed_full_run_then_a_delta_without_the_file_keeps_the_mark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The weekly full run converts every file, the marked one too, and its edge insert
    fails: `scip_full_at` moves, the watermark stays. The next delta window holds only
    the files changed since the watermark, so it applies the other file and moves the
    watermark; the marked file still reads stale."""
    org, ns = unique_org("scip-stale-full"), "code-stale-full"
    repo = await _repo(ch_client, org, ns, [BAD, OTHER])
    await _skip(repo, org, ns)

    async def no_move(*a: Any, **kw: Any) -> None:
        return None

    async def harness(checkout: Path, scip_clang: Path, delta_path: Path, **kw: Any):
        files = [f.model_dump() for f in (_retry(), _other())]
        body = json.dumps({"delta_version": 1, "commit": "c" * 40, "files": files})
        await asyncio.to_thread(delta_path.write_text, body)
        return 0, "", Unmasked(b"")

    with monkeypatch.context() as full_run:
        full_run.setattr(scip_full, "move_checkout", no_move)
        full_run.setattr(scip_full, "run_full_harness", harness)
        _fail_edges(repo, full_run)
        with pytest.raises(ConnectionError):
            await scip_full.full_index(
                repo,
                repo_config(org=org, namespace=ns),
                tmp_path,
                tmp_path,
                tmp_path / "scip-clang",
                "c" * 40,
                timeout_s=60,
            )
    assert await repo.get_state(org, ns, scip_full.FULL_AT)
    assert await repo.get_state(org, ns, "scip_commit") == "b" * 40
    assert (await repo.live_symbols_for_paths(org, ns, [BAD], "scip")).get(BAD)

    await apply_delta(repo, org, ns, ScipDelta(commit="d" * 40, files=[_other()]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "d" * 40)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)


@pytest.mark.asyncio
async def test_a_window_with_nothing_to_apply_keeps_the_mark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """After a failed retry, the delta worker's next window changes no C++ file: the
    harness writes no delta and the worker moves the watermark. The mark still counts."""
    org, ns = unique_org("scip-stale-nochange"), "code-stale-nochange"
    repo = await _repo(ch_client, org, ns, [BAD])
    await _skip(repo, org, ns)
    await _failed_retry(repo, org, ns, monkeypatch)
    await repo.set_state(org, ns, "git_head", "d" * 40)

    async def no_git(*a: Any, **kw: Any) -> None:  # `move_checkout`: the fetch and the checkout
        return None

    async def no_delta(*a: Any, **kw: Any) -> tuple[int, str, Unmasked]:
        return 0, "", Unmasked(b"")  # the harness writes no delta when no C++ file changed

    monkeypatch.setattr(
        delta_worker,
        "_resolve_paths",
        lambda cfg: (tmp_path, str(tmp_path / "scip-clang"), tmp_path, None),
    )
    monkeypatch.setattr(delta_worker, "move_checkout", no_git)
    monkeypatch.setattr(delta_worker, "run_harness", no_delta)
    result = delta_worker.CodeScipDeltaResult()
    await delta_worker._run_repo(repo, repo_config(org=org, namespace=ns), result)
    assert not result.errors and not result.skipped
    assert await repo.get_state(org, ns, "scip_commit") == "d" * 40
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)


def _mirror(tmp_path: Path) -> tuple[str, str, str]:
    """A git dir whose first commit holds `BAD` and `OTHER` and whose second deletes
    `BAD`: (git dir, first commit, second commit)."""
    work = tmp_path / "mirror"
    work.mkdir()

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    git("init", "-q")
    for p in (BAD, OTHER):
        (work / p).parent.mkdir(parents=True, exist_ok=True)
        (work / p).write_text("int x;\n")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    first = git("rev-parse", "HEAD")
    git("rm", "-q", BAD)
    git("commit", "-q", "-m", "two")
    return str(work / ".git"), first, git("rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_a_mark_for_a_file_the_previous_build_deleted_is_emptied_by_the_next_apply(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This build marks a skipped file; the previous build deletes it, which no apply
    of this build names again. Constructor coverage would stay incomplete for the whole
    namespace. This build's next apply of any file empties the mark of a path that has
    no blob at the delta's commit, and keeps it when the mirror cannot say."""
    org, ns = unique_org("scip-stale-gone"), "code-stale-gone"
    git_dir, first, second = _mirror(tmp_path)
    cfg = repo_config(org=org, namespace=ns, git_dir=git_dir)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda o, n: cfg)
    repo = await _repo(ch_client, org, ns, [BAD, OTHER])
    await apply_delta(repo, org, ns, ScipDelta(commit=first, skipped_files=[BAD]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", first)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    async def no_marks(*a: Any) -> None:
        return None

    with monkeypatch.context() as previous_build:
        previous_build.setattr(scip_delta, "_mark_stale", no_marks)
        await apply_delta(
            repo, org, ns, ScipDelta(commit=second, deleted_files=[BAD]), tier="clang"
        )
    await repo.set_state(org, ns, "scip_commit", second)
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    # a commit the mirror does not hold: the mark stays
    await apply_delta(repo, org, ns, ScipDelta(commit="f" * 40, files=[_other()]), tier="clang")
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    # the file is still in the tree at the first commit: the mark stays
    await apply_delta(repo, org, ns, ScipDelta(commit=first, files=[_other()]), tier="clang")
    assert await _read(repo, org, ns) == ({BAD}, {BAD}, False)

    await apply_delta(repo, org, ns, ScipDelta(commit=second, files=[_other()]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", second)
    assert await _read(repo, org, ns) == (set(), set(), True)


@pytest.mark.asyncio
async def test_a_seed_in_a_skipped_file_with_no_edges_is_not_exact(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The compiler tier covers `BAD`, where `caller` calls nothing and nothing calls
    `callee`. The next revision adds `caller`'s first call, to `callee`, and the delta
    skips the document. No edge comes back in either direction, so the seed's own path
    has to say the answer may be missing what the tier never saw."""
    from server.code.api.models_symbol import CodeCallersInput
    from server.code.app.symbol import handle_code_callees, handle_code_callers
    from server.settings import settings

    org, ns = unique_org("scip-stale-seed"), "code-stale-seed"
    monkeypatch.setattr(settings, "code_org", org)
    monkeypatch.setattr(settings, "code_namespace", ns)
    repo = await _repo(ch_client, org, ns, [BAD])
    symbols = [
        ScipSymbol(qualified_name="caller", line_start=1, line_end=3),
        ScipSymbol(qualified_name="callee", line_start=5, line_end=7),
    ]
    await apply_delta(
        repo,
        org,
        ns,
        ScipDelta(commit="a" * 40, files=[ScipFile(path=BAD, symbols=symbols)]),
        tier="clang",
    )
    await repo.set_state(org, ns, "scip_commit", "a" * 40)

    def ask(name: str) -> CodeCallersInput:
        return CodeCallersInput(org=org, namespace=ns, name=name, include_ambiguous=False)

    for out in (await handle_code_callees(ask("caller")), await handle_code_callers(ask("callee"))):
        assert not out.edges and (out.epistemic, out.causes) == ("exact", [])

    await _skip(repo, org, ns)
    for out in (await handle_code_callees(ask("caller")), await handle_code_callers(ask("callee"))):
        assert not out.edges
        assert (out.epistemic, out.causes) == ("lower_bound", ["scip_stale_files"])
        assert BAD in (out.note or "")


@pytest.mark.asyncio
async def test_a_first_caller_in_another_skipped_file_is_not_exact(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The compiler tier covers `callee` in `OTHER` and `caller` in `BAD`, and nothing
    calls `callee`. The next revision adds `caller`'s call to `callee`, and the delta
    skips `BAD`'s document. The seed's own file is not marked and no edge names `BAD`,
    so only the namespace's marks can say an incoming answer may miss a caller."""
    from server.code.api.models_symbol import CodeCallersInput, CodeImpactInput
    from server.code.app.symbol import handle_code_callers, handle_code_impact
    from server.settings import settings

    org, ns = unique_org("scip-stale-caller"), "code-stale-caller"
    monkeypatch.setattr(settings, "code_org", org)
    monkeypatch.setattr(settings, "code_namespace", ns)
    repo = await _repo(ch_client, org, ns, [OTHER, BAD])
    files = [
        ScipFile(path=OTHER, symbols=[ScipSymbol(qualified_name="callee", line_start=1)]),
        ScipFile(path=BAD, symbols=[ScipSymbol(qualified_name="caller", line_start=1)]),
    ]
    await apply_delta(repo, org, ns, ScipDelta(commit="a" * 40, files=files), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "a" * 40)

    async def answers() -> list[tuple[str, list[str]]]:
        callers = await handle_code_callers(
            CodeCallersInput(org=org, namespace=ns, name="callee", include_ambiguous=False)
        )
        impact = await handle_code_impact(CodeImpactInput(org=org, namespace=ns, name="callee"))
        assert not callers.edges and not impact.impacted_symbols
        if callers.epistemic != "exact":
            assert BAD in (callers.note or "")
        return [(callers.epistemic, callers.causes), (impact.epistemic, impact.causes)]

    assert await answers() == [("exact", [])] * 2

    await _skip(repo, org, ns)
    assert await repo.scip_stale_paths(org, ns, [OTHER]) == set()
    assert await answers() == [("lower_bound", ["scip_stale_files"])] * 2

    await apply_delta(
        repo, org, ns, ScipDelta(commit="c" * 40, files=[ScipFile(path=BAD)]), tier="clang"
    )
    await repo.set_state(org, ns, "scip_commit", "c" * 40)
    assert await answers() == [("exact", [])] * 2


@pytest.mark.asyncio
async def test_a_callee_in_a_skipped_file_a_deeper_walk_expands_is_not_exact(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The compiler tier covers `caller` in `OTHER`, which calls `callee` in `BAD`, which
    calls nothing. The next revision adds `callee`'s first call, and the delta skips
    `BAD`'s document, or the fast tier rewrites `BAD` after the compiler run. A depth-two
    callees walk lists `callee`'s calls, and its one edge is from `OTHER`: only the file of
    the symbol it expanded can say a call may be missing."""
    from server.code.api.models_symbol import CodeCallersInput
    from server.code.app.symbol import handle_code_callees
    from server.settings import settings

    org, ns = unique_org("scip-stale-expanded"), "code-stale-expanded"
    monkeypatch.setattr(settings, "code_org", org)
    monkeypatch.setattr(settings, "code_namespace", ns)
    repo = await _repo(ch_client, org, ns, [OTHER, BAD])
    callee = ScipFile(
        path=BAD, symbols=[ScipSymbol(qualified_name="callee", line_start=1, line_end=3)]
    )
    caller = ScipFile(
        path=OTHER,
        symbols=[ScipSymbol(qualified_name="caller", line_start=1, line_end=3)],
        edges=[ScipEdge(from_qualified_name="caller", to_qualified_name="callee", line=2)],
    )
    await apply_delta(
        repo, org, ns, ScipDelta(commit="a" * 40, files=[caller, callee]), tier="clang"
    )
    await repo.set_state(org, ns, "scip_commit", "a" * 40)

    async def answer(depth: int) -> tuple[str, list[str]]:
        out = await handle_code_callees(
            CodeCallersInput(
                org=org, namespace=ns, name="caller", depth=depth, include_ambiguous=False
            )
        )
        assert [(e.to_symbol, e.path) for e in out.edges] == [("callee", OTHER)]
        if out.epistemic != "exact":
            assert BAD in (out.note or "")
        return out.epistemic, out.causes

    assert await answer(2) == ("exact", [])

    await _skip(repo, org, ns)
    assert await answer(1) == ("exact", [])
    assert await answer(2) == ("lower_bound", ["scip_stale_files"])

    await apply_delta(repo, org, ns, ScipDelta(commit="c" * 40, files=[callee]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "c" * 40)
    assert await answer(2) == ("exact", [])

    # the fast tier rewrites the file after the compiler run: no mark, the same answer
    rewritten = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=1)
    ch_client.insert(
        "loom.code_files",
        [[org, ns, BAD, rewritten]],
        column_names=["org", "namespace", "path", "created_at"],
    )
    assert await repo.scip_stale_marks(org, ns) == set()
    assert await answer(1) == ("exact", [])
    assert await answer(2) == ("lower_bound", ["scip_stale_files"])


@pytest.mark.asyncio
async def test_the_bounded_mark_read_stops_at_its_limit_and_skips_a_cleared_mark(
    ch_client: Any,
) -> None:
    org, ns = unique_org("scip-stale-sample"), "code-stale-sample"
    repo = await _repo(ch_client, org, ns, [])
    marked = [f"src/m{i}.cpp" for i in range(6)]
    await repo.set_states(org, ns, {f"scip_stale:clang:{p}": "a" * 40 for p in marked})
    assert await repo.scip_stale_marks(org, ns) == set(marked)

    sample = await repo.scip_stale_sample(org, ns)
    assert len(sample) == 4 and sample <= set(marked)
    assert len(await repo.scip_stale_sample(org, ns, "clang", limit=1)) == 1
    assert await repo.scip_stale_sample(org, ns, "python") == set()

    # a cleared mark is an empty row: no bounded read returns it, whatever its place
    await repo.set_states(org, ns, {f"scip_stale:clang:{p}": "" for p in marked[:5]})
    assert await repo.scip_stale_sample(org, ns) == {marked[5]}
    await repo.set_states(org, ns, {f"scip_stale:clang:{marked[5]}": ""})
    assert await repo.scip_stale_sample(org, ns) == set()


PY_BAD = "src/bad.py"
PY_OTHER = "src/other.py"


def _py_mirror(tmp_path: Path) -> tuple[str, list[str]]:
    """A git dir whose first commit holds `PY_BAD` and `PY_OTHER`, whose second changes
    `PY_BAD` alone and whose third `PY_OTHER` alone: (git dir, the three commits)."""
    work = tmp_path / "py-mirror"
    (work / "src").mkdir(parents=True)

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    git("init", "-q")
    (work / PY_BAD).write_text("x = 1\n")
    (work / PY_OTHER).write_text("y = 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    first = git("rev-parse", "HEAD")
    (work / PY_BAD).write_text("x = 2\n")
    git("commit", "-q", "-am", "two")
    second = git("rev-parse", "HEAD")
    (work / PY_OTHER).write_text("y = 2\n")
    git("commit", "-q", "-am", "three")
    return str(work / ".git"), [first, second, git("rev-parse", "HEAD")]


def _py_file(path: str) -> ScipFile:
    return ScipFile(
        path=path,
        symbols=[ScipSymbol(qualified_name=f"{path}:f", line_start=1)],
        edges=[ScipEdge(from_qualified_name=f"{path}:f", to_qualified_name="g", line=1)],
    )


async def _upload(org: str, ns: str, base: str, delta: ScipDelta) -> None:
    """One complete upload batch of `delta` from the Python producer."""
    repo, batch_id = CodeRepo(), str(uuid.uuid4())
    await repo.insert_scip_part(org, ns, batch_id, 0, delta.model_dump_json(), "")
    await repo.upsert_scip_batch(
        org,
        ns,
        batch_id,
        commit_sha=delta.commit,
        base_sha=base,
        total_parts=1,
        producer="scip-python",
    )


async def _apply_uploads() -> scip_apply.CodeScipApplyResult:
    pass_context.begin("code_scip_apply")
    try:
        return await scip_apply.run_pass()
    finally:
        pass_context.clear()


@pytest.mark.asyncio
async def test_a_failed_upload_keeps_the_mark_past_a_later_batch_that_moves_the_watermark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An upload marks `PY_BAD` skipped. The next batch changes `PY_BAD`; its symbols
    land and its edge insert fails, so `code_scip_apply` records it failed and leaves the
    watermark. A later batch changes `PY_OTHER` alone and moves the watermark past the
    change of `PY_BAD`, whose apply never completed: the mark stays."""
    org, ns = unique_org("scip-stale-upload"), "code-stale-upload"
    git_dir, (first, second, third) = _py_mirror(tmp_path)
    cfg = repo_config(org=org, namespace=ns, git_dir=git_dir)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda o, n: cfg)
    repo = await _repo(ch_client, org, ns, [PY_BAD, PY_OTHER])
    await _upload(org, ns, "", ScipDelta(delta_version=2, commit=first, skipped_files=[PY_BAD]))
    assert (await _apply_uploads()).batches_applied == 1
    assert await repo.scip_stale_marks(org, ns, "python") == {PY_BAD}

    await _upload(org, ns, first, ScipDelta(commit=second, files=[_py_file(PY_BAD)]))
    insert_rows = CodeRepo.insert_rows

    async def edges_fail(self: CodeRepo, table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_edges":
            raise ConnectionError("edge insert failed")
        await insert_rows(self, table, rows)

    with monkeypatch.context() as failing:
        failing.setattr(CodeRepo, "insert_rows", edges_fail)
        assert (await _apply_uploads()).batches_failed == 1
    assert (await repo.live_symbols_for_paths(org, ns, [PY_BAD], "scip")).get(PY_BAD)
    assert await repo.get_state(org, ns, "scip_commit_py") == first

    await _upload(org, ns, second, ScipDelta(commit=third, files=[_py_file(PY_OTHER)]))
    assert (await _apply_uploads()).batches_applied == 1
    assert await repo.get_state(org, ns, "scip_commit_py") == third

    assert await repo.scip_stale_marks(org, ns, "python") == {PY_BAD}
