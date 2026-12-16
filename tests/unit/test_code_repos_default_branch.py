"""`code.repos` names each repository's default branch: the branch its mirror's HEAD
names, the same on every branch row of the repository, '' without a mirror here and on
a row the caller may not read."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_repos import CodeReposInput
from server.code.app import index_status
from server.code.app import repos as repos_mod
from server.code.app.index import mirrors
from server.operations.base import Role
from server.settings import settings
from tests.unit.code_fixtures import repo_config

ORG = "o"  # repo_config's org


def _mirror(root: Path, head: bytes) -> str:
    """A bare clone whose HEAD file holds `head`."""
    subprocess.run(["git", "init", "-q", "--bare", str(root)], check=True)
    (root / "HEAD").write_bytes(head)
    return str(root)


def _reftable_mirror(root: Path, branch: str) -> str:
    """A bare clone in the reftable format whose HEAD names `branch`."""
    argv = ["git", "init", "-q", "--bare", "--ref-format=reftable", "-b", branch, str(root)]
    if subprocess.run(argv, capture_output=True).returncode:
        pytest.skip("this git has no reftable format (git 2.45 added it)")
    return str(root)


@pytest.fixture(autouse=True)
def _history_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "git_history", "local")


@pytest.mark.parametrize(
    ("head", "branch"),
    [
        (b"ref: refs/heads/develop\n", "develop"),
        (b"ref: refs/heads/release/26.3\n", "release/26.3"),
        (b"ref: refs/heads/caf\xc3\xa9\n", "caf\u00e9"),
        (b"0123456789abcdef0123456789abcdef01234567\n", ""),  # detached
        (b"ref: refs/tags/v1\n", ""),
        # the placeholder a mirror in the reftable format keeps in its HEAD file
        (b"ref: refs/heads/.invalid\n", ""),
        # not UTF-8: names no branch rather than raising
        (b"ref: refs/heads/caf\xe9\n", ""),
        (b"\x00\xff garbage", ""),
        (b"", ""),
    ],
)
async def test_the_default_branch_is_the_branch_the_mirrors_head_names(
    tmp_path: Path, head: bytes, branch: str
) -> None:
    git_dir = _mirror(tmp_path / "app.git", head)
    assert await mirrors.default_branch(repo_config(git_dir=git_dir)) == branch


async def test_a_reftable_mirror_names_the_branch_its_head_names(tmp_path: Path) -> None:
    """Its HEAD file holds only the placeholder `ref: refs/heads/.invalid`."""
    git_dir = _reftable_mirror(tmp_path / "app.git", "develop")
    assert await mirrors.default_branch(repo_config(git_dir=git_dir)) == "develop"


async def test_no_mirror_here_names_no_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await mirrors.default_branch(repo_config(git_dir=str(tmp_path / "absent.git"))) == ""
    git_dir = _mirror(tmp_path / "app.git", b"ref: refs/heads/main\n")
    # another Loom instance indexes it: a directory left at its path is not read
    assert await mirrors.default_branch(repo_config(git_dir=git_dir, indexer="external")) == ""
    # a host that keeps no mirrors reads none
    monkeypatch.setattr(settings, "git_history", "none")
    assert await mirrors.default_branch(repo_config(git_dir=git_dir)) == ""


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[dict[str, Any]]:
    """`code.repos` over four entries: two branches of one repository sharing a mirror
    whose HEAD names `develop`, a third branch of it another Loom instance indexes on the
    same `git_dir`, and a repository the caller may not read."""
    import server.code.domain.index.repos as index_repos

    git_dir = _mirror(tmp_path / "app.git", b"ref: refs/heads/develop\n")
    secret_dir = _mirror(tmp_path / "secret.git", b"ref: refs/heads/trunk\n")
    entries = [
        repo_config(namespace="code-app", repo="acme/app", git_branch="develop", git_dir=git_dir),
        repo_config(namespace="code-app-26-3", repo="acme/app", git_branch="26.3", git_dir=git_dir),
        repo_config(
            namespace="code-app-27-1",
            repo="acme/app",
            git_branch="27.1",
            git_dir=git_dir,
            indexer="external",
        ),
        repo_config(
            namespace="code-secret", repo="acme/secret", git_branch="trunk", git_dir=secret_dir
        ),
    ]
    monkeypatch.setattr(index_repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(index_status, "require_code_intel", lambda: None)

    async def _refresh() -> None:
        return None

    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _refresh)

    async def _status(cfg: Any) -> Any:
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=0.0,
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)
    index_status.reset_repo_status_cache()

    async def _gate(auth: Any, role: Any, org: Any = None, namespace: Any = None, **_: Any) -> None:
        if namespace == "code-secret":
            raise PermissionError("no grant")

    monkeypatch.setattr(authz, "check_authorized", _gate)
    policies = {(ORG, c.namespace): "approval" for c in entries}

    async def _state(auth: Any) -> Any:
        return repos_mod._DirectoryState(policies, {}, {}, {}, None)

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    reads: list[str] = []
    real = mirrors._head_branch

    async def _counted(path: str) -> str:
        reads.append(path)
        return await real(path)

    monkeypatch.setattr(mirrors, "_head_branch", _counted)
    nc.reset()
    set_current_auth(
        AuthInfo(
            subject="v@acme.example",
            org=ORG,
            namespaces=("personal",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    yield {"reads": reads, "git_dir": git_dir}
    nc.reset()
    set_current_auth(None)
    index_status.reset_repo_status_cache()


async def test_every_branch_row_names_the_repositorys_default_branch_from_one_read(
    listing: dict[str, Any],
) -> None:
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    rows = {r.namespace: r for r in out.repos}
    assert {ns: (r.readable, r.branch, r.default_branch) for ns, r in rows.items()} == {
        "code-app": (True, "develop", "develop"),
        "code-app-26-3": (True, "26.3", "develop"),
        # indexed elsewhere: no mirror here, though a local entry shares its directory
        "code-app-27-1": (True, "27.1", ""),
        # the remote's default branch is listed to readers only
        "code-secret": (False, "trunk", ""),
    }
    assert listing["reads"] == [listing["git_dir"]], "one read for the shared mirror"
    again = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert [r.default_branch for r in again.repos] == ["develop", "develop", "", ""]
    assert len(listing["reads"]) == 1, "cached per mirror"


async def test_a_field_list_that_does_not_name_it_still_gets_it(listing: dict[str, Any]) -> None:
    """A client does not name `default_branch`: a replica of a build before the field
    would refuse it during a rolling upgrade."""
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, fields=["namespace"]))
    rows = [r.model_dump() for r in out.repos]
    assert [r["default_branch"] for r in rows] == ["develop", "develop", "", ""]
