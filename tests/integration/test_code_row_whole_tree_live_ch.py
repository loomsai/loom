"""A registry row with no path prefixes is the whole tree, and its commits are ingested.

`code.repo.add` stores an empty `path_prefixes`, and `row_to_config` reads it as `("",)`, the
spelling an operator entry without prefixes uses. `str.startswith(())` is false for every path, so
`()` would plan no file of any commit; the whole tree is what keeps the per-commit pass of
`pass_commit._ingest_commit` planning files. Against the live ClickHouse and a real two-commit git
repository through the real pass; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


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


async def _build_full(repo: Any, cfg: Any, sha: str) -> None:
    """A full build of one commit, as `loom code backfill` leaves it: every file, then the
    watermark."""
    from server.code.app.index import gitrepo
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    model = get_embedder().model_name
    for edges_only in (False, True):
        for path in sorted(await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes)):
            await ingest_file(
                repo,
                cfg.org,
                cfg.namespace,
                path=path,
                source=await gitrepo.show_file(cfg.git_dir, sha, path),
                commit_sha=sha,
                embedding_model=model,
                embedder=get_embedder(),
                edges_only=edges_only,
            )
    await repo.set_state(cfg.org, cfg.namespace, "git_head", sha)


_FIRST = {
    "src/a.py": b"def a():\n    return 1\n",
    "lib/b.py": b"def b():\n    return 2\n",
}
_SECOND = {
    "src/a.py": b"def a():\n    return 11\n",
    "lib/new_c.py": b"def wholetreenugget():\n    return 'wholetreenugget'\n",
    "docs/guide.py": b"def guide():\n    return 'guide'\n",
}
_REPO = "acme/widgets"


@pytest.fixture
async def world(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.app.index import repo_registry as reg
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "mirrors"))
    monkeypatch.setattr(settings, "code_repos_json", "")
    # The hourly reconcile heals what the commit pass missed; it is what these cases would
    # otherwise measure.
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))

    async def fetched(_cfg: Any, _git_dir: str, _repo: Any, _result: Any) -> bool:
        return True  # the mirror is pushed to by the test

    async def no_prefetch(_repos: Any, _result: Any) -> int:
        return 0

    monkeypatch.setattr("server.code.app.index.ingest_pass.fetch_entry", fetched)
    monkeypatch.setattr("server.code.app.index.ingest_pass.prefetch_mirrors", no_prefetch)
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    org = unique_org("wtree")
    mirror = Path(reg.git_dir_for(org, _REPO, reg.remote_for(_REPO)))
    mirror.parent.mkdir(parents=True)
    _bare(mirror)
    reg.reset_for_tests()
    yield SimpleNamespace(repo=CodeRepo(), work=work, mirror=mirror, org=org, ch=get_client())
    reg.reset_for_tests()


def _bare(mirror: Path) -> None:
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(mirror)], check=True)


def _push(w: Any) -> None:
    _git(w.work, "push", "-q", str(w.mirror), "HEAD:refs/heads/main")


async def _entry(w: Any, namespace: str) -> Any:
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace

    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(w.org, namespace)
    assert cfg is not None and cfg.source == "registry"
    return cfg


async def _commit_through_the_pass(w: Any, cfg: Any) -> Any:
    """The first commit built in full, the second pushed and read by the real pass."""
    import asyncio

    from server.code.app.index import ingest_pass

    first = _commit(w.work, _FIRST)
    _push(w)
    await _build_full(w.repo, cfg, first)
    _commit(w.work, _SECOND)
    _push(w)
    return await asyncio.wait_for(ingest_pass.run_pass(cfg.org, cfg.namespace), 120)


async def _chunk_paths(w: Any, ns: str) -> set[str]:
    rows = await w.ch.query_all(
        "SELECT DISTINCT path FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": w.org, "n": ns},
    )
    return {str(r["path"]) for r in rows}


def _the_second_commit_was_ingested(result: Any, paths: set[str]) -> None:
    assert result.files_planned > 0, result
    assert {"lib/new_c.py", "docs/guide.py", "src/a.py"} <= paths


async def test_a_plain_add_without_prefixes_ingests_its_per_commit_files(
    world, monkeypatch
) -> None:
    """`code.repo.add` with no `path_prefixes`, through the real op: the row it writes, the
    commit pass over the next commit."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.app.index import sandbox
    from server.identity.store import grants as grants_repo
    from server.operations.base import Role

    w = world
    monkeypatch.setattr(sandbox, "_available", True)

    async def remote_ok(*_a: Any, **_k: Any) -> str:
        return "0" * 40

    async def insert_grant(_row: dict[str, Any], **_k: Any) -> None:
        return None

    monkeypatch.setattr(reg, "remote_has_branch", remote_ok)
    monkeypatch.setattr(grants_repo, "insert_row", insert_grant)
    set_current_auth(
        AuthInfo(
            subject="ops@x",
            org=w.org,
            namespaces=("*",),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=True,
        )
    )
    try:
        out = await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=w.org, repo=_REPO, branch="main")
        )
    finally:
        set_current_auth(None)
    cfg = await _entry(w, out.namespace)
    result = await _commit_through_the_pass(w, cfg)
    _the_second_commit_was_ingested(result, await _chunk_paths(w, out.namespace))
    assert cfg.path_prefixes == ("",)
