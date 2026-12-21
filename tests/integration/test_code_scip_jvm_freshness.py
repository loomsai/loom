"""A JVM upload's compiler rows read as current only for the files whose content the
fast tier held at the commit the build indexed. The watermark's time is when the fast
tier reached that commit (the delta's `indexed_at`, which the harness reads with
git_head), and a row the fast tier wrote at that commit is current whatever its
second: a file it rewrote for a later commit while the build ran reads as stale once
the build's delta applies, through the apply worker, on the read the callers use. The
rebuild a higher root-rules release starts keeps that time, so the same file still reads
as stale until the rebuild applies; the full pass for a watermark beside no key that
reads dates it so that every JVM file reads as stale."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app.index.scip_delta import ScipDelta, ScipFile, ScipSymbol
from server.code.domain.index.state import written_at
from server.code.store.index import CodeRepo
from server.code.workers import scip_apply
from server.code.workers import scip_jvm_delta as w
from server.core.ch import get_client
from server.workers import pass_context
from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

A, B, EARLIER = "a" * 40, "b" * 40, "c" * 40
OLD = "core/src/main/scala/Old.scala"  # unchanged since an earlier commit
SAME = "core/src/main/scala/Same.scala"  # read by the fast tier at A
CHANGED = "core/src/main/java/Changed.java"  # rewritten at B while the build ran
CHANGED_KT = "core/src/main/kotlin/Changed.kt"  # likewise, a Kotlin file


def _files(ch_client: Any, org: str, ns: str, rows: list[tuple[str, datetime, str]]) -> None:
    ch_client.insert(
        "loom.code_files",
        [[org, ns, path, at, commit] for path, at, commit in rows],
        column_names=["org", "namespace", "path", "created_at", "indexed_commit"],
    )


async def _upload_and_apply(org: str, ns: str, delta: ScipDelta) -> scip_apply.CodeScipApplyResult:
    repo, batch_id = CodeRepo(), str(uuid.uuid4())
    await repo.insert_scip_part(org, ns, batch_id, 0, delta.model_dump_json(), "")
    await repo.upsert_scip_batch(
        org, ns, batch_id, commit_sha=delta.commit, total_parts=1, producer="scip-jvm"
    )
    pass_context.begin("code_scip_apply")
    try:
        return await scip_apply.run_pass()
    finally:
        pass_context.clear()


@pytest.mark.asyncio
async def test_a_file_the_fast_tier_rewrote_while_the_jvm_build_ran_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-jvm-fresh"), "code-jvm-fresh"
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda o, n: repo_config(org=org, namespace=ns),
    )
    await get_client().connect()
    repo = CodeRepo()
    reached_a = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=5)
    # the fast tier at A: one file from an earlier commit, two it read at A, all in
    # the second it recorded git_head
    _files(
        ch_client,
        org,
        ns,
        [
            (OLD, reached_a - timedelta(hours=1), EARLIER),
            (SAME, reached_a, A),
            (CHANGED, reached_a, A),
            (CHANGED_KT, reached_a, A),
        ],
    )
    await repo.set_state(org, ns, "git_head", A, at=reached_a)
    # the harness's identity read: the commit to index and when the fast tier reached it
    state = await repo.all_state(org, ns)
    assert state["git_head"]["value"] == A
    indexed_at = written_at(state["git_head"])
    # the fast tier reaches B while the build runs, in that same second
    _files(ch_client, org, ns, [(CHANGED, reached_a, B), (CHANGED_KT, reached_a, B)])
    await repo.set_state(org, ns, "git_head", B, at=reached_a)

    delta = ScipDelta(
        delta_version=3,
        commit=A,
        indexed_at=indexed_at,
        files=[
            ScipFile(path=p, symbols=[ScipSymbol(qualified_name=f"q{n}", line_start=1)])
            for n, p in enumerate((OLD, SAME, CHANGED, CHANGED_KT))
        ],
    )
    result = await _upload_and_apply(org, ns, delta)
    assert (result.batches_applied, result.errors) == (1, [])
    state = await repo.all_state(org, ns)
    mark = state["scip_commit_jvm"]
    assert (mark["value"], mark["updated_at"]) == (A, reached_a)
    assert "scip_commit" not in state  # JVM-only: .java, .kt and .scala read their own watermark

    asked = [OLD, SAME, CHANGED, CHANGED_KT]
    assert await repo.scip_stale_paths(org, ns, asked) == {CHANGED, CHANGED_KT}

    # the build for B applies: every file the fast tier holds is the content it read
    later = ScipDelta(delta_version=3, commit=B, indexed_at=indexed_at + 60, files=[])
    assert (await _upload_and_apply(org, ns, later)).batches_applied == 1
    assert await repo.scip_stale_paths(org, ns, asked) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("keyed", [True, False], ids=["key", "no-key"])
async def test_a_rebuild_dates_the_cleared_watermark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, keyed: bool
) -> None:
    """The rebuild clears the watermark's commit. Beside a key that reads, written by the
    noted pass whose rules a release raised, the row keeps its time: a file the fast tier
    rewrote after that pass's commit still reads as stale, and one it did not rewrite
    reads as current. Beside none, an upload moved the watermark, maybe past a file it
    did not build: the row is dated so that every JVM file reads as stale, the unchanged
    one too, until the rebuild's own delta applies."""
    org, ns = unique_org("scip-jvm-rebuild"), "code-jvm-rebuild"
    cfg = repo_config(org=org, namespace=ns)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda o, n: cfg)
    await get_client().connect()
    repo = CodeRepo()
    path = "core/src/main/java/A.java"
    kept = "core/src/main/kotlin/Kept.kt"  # read by the fast tier at A, not built
    reached_a = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    _files(ch_client, org, ns, [(p, reached_a - timedelta(minutes=1), A) for p in (path, kept)])
    await repo.set_state(org, ns, "git_head", A, at=reached_a)
    indexed_at = written_at((await repo.all_state(org, ns))["git_head"])
    delta = ScipDelta(
        delta_version=3,
        commit=A,
        indexed_at=indexed_at,
        files=[ScipFile(path=path, symbols=[ScipSymbol(qualified_name="q", line_start=1)])],
    )
    assert (await _upload_and_apply(org, ns, delta)).batches_applied == 1
    assert (await repo.all_state(org, ns))["scip_commit_jvm"]["updated_at"] == reached_a
    if keyed:
        key = {"rules": 1, "tools": ["mvn"], "at": A, "left_out": True}
        await repo.set_state(org, ns, w.NOTE_INPUTS, json.dumps(key))
    # the fast tier reads the file's next version after the pass at A
    _files(ch_client, org, ns, [(path, reached_a + timedelta(minutes=5), B)])
    assert await repo.scip_stale_paths(org, ns, [path, kept]) == {path}

    state = await repo.all_state(org, ns)
    await w._rebuild_every_root(repo, cfg, state, w._stored_inputs(state))
    mark = (await repo.all_state(org, ns))["scip_commit_jvm"]
    at = reached_a if keyed else datetime(1970, 1, 1, 0, 0, 1)
    assert (mark["value"], mark["updated_at"]) == ("", at)
    stale = {path} if keyed else {path, kept}
    assert await repo.scip_stale_paths(org, ns, [path, kept]) == stale
