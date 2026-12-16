"""`code.changed_paths` and `code.repos`' `default_branch` over HTTP, against a mirror the
test builds at the clone path of the deployment's code namespace's entry
(`LOOM_CODE_ORG` / `LOOM_CODE_NAMESPACE`), with that namespace's indexed head set to the
mirror's head commit.

The server under test must run from this checkout on this host to read the mirror. CI
runs it so, and there a `no_mirror` answer fails the test; elsewhere it skips, for a
server started from another checkout."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
UNKNOWN = "f" * 40  # a commit the mirror does not hold


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def indexed(tmp_path: Path, ch_client: Any) -> Iterator[tuple[str, str, str, str, str]]:
    """(org, namespace, base, head, default branch): a bare mirror at the entry's clone
    path whose head commit edits `src/a.py` and adds `src/c.py` on top of `base`, and the
    namespace's `git_head` row naming `head`. Both are removed afterwards."""
    from server.code.domain.index import repos
    from server.settings import settings

    entry = repos.config_entry(settings.code_org, settings.code_namespace)
    if entry is None or not entry.git_dir:
        pytest.skip("no entry indexes the deployment's code namespace (LOOM_CODE_*)")
    git_dir = Path(entry.git_dir)
    mirror = git_dir if git_dir.is_absolute() else ROOT / git_dir
    if mirror.exists():
        pytest.skip(f"{mirror} exists: the test builds the entry's mirror itself")
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    _git(work, "init", "-q")
    for name in ("a.py", "b.py"):
        (work / "src" / name).write_text(f"{name[0]} = 1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "base")
    base = _git(work, "rev-parse", "HEAD")
    (work / "src" / "a.py").write_text("a = 2\n")
    (work / "src" / "c.py").write_text("c = 1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "head")
    head = _git(work, "rev-parse", "HEAD")
    branch = _git(work, "symbolic-ref", "--short", "HEAD")
    made = [p for p in mirror.parents if not p.exists()]  # deepest first
    cloned = False
    key = {"org": entry.org, "ns": entry.namespace, "head": head}
    try:
        mirror.parent.mkdir(parents=True, exist_ok=True)
        _git(tmp_path, "clone", "-q", "--bare", str(work), str(mirror))
        cloned = True  # a failed clone leaves no target; a mirror found there is not ours
        ch_client.insert(
            "loom.code_index_state",
            [[entry.org, entry.namespace, "git_head", head]],
            column_names=["org", "namespace", "state_key", "state_value"],
        )
        yield entry.org, entry.namespace, base, head, branch
    finally:
        # Only the row this test wrote: its value is a commit made a moment ago.
        ch_client.command(
            "DELETE FROM loom.code_index_state WHERE org = {org:String} "
            "AND namespace = {ns:String} AND state_key = 'git_head' "
            "AND state_value = {head:String}",
            parameters=key,
            settings={"lightweight_deletes_sync": 2},
        )
        if cloned:
            shutil.rmtree(mirror)
        for p in made:  # the directories the test made, once nothing else is in them
            with contextlib.suppress(OSError):
                p.rmdir()


def _require_mirror(answer: dict[str, Any]) -> None:
    """Fail on a `no_mirror` answer in CI, where the server runs from this checkout and so
    missed the mirror the fixture built; skip on it elsewhere."""
    if answer["reason"] != "no_mirror":
        return
    if os.environ.get("CI"):
        pytest.fail("code.changed_paths answered no_mirror for the mirror the fixture built")
    pytest.skip("the server reads no mirror of this checkout")


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
    )
    assert r.status_code == 200, r.text[:300]
    return r.json()


def test_the_paths_since_a_base_commit_come_from_the_mirror(
    control_plane_url: str, mint_test_token: Any, indexed: tuple[str, str, str, str, str]
) -> None:
    org, ns, base, head, _branch = indexed
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    ask = {"org": org, "namespace": ns, "base_commit": base}
    # No `as_of`: the namespace's indexed head.
    out = _post(control_plane_url, token, "code.changed_paths", ask)
    _require_mirror(out)
    assert out == {
        "known": True,
        "reason": "",
        "base_commit": base,
        "as_of": head,
        "paths": ["src/a.py", "src/c.py"],
        "count": 2,
        "truncated": False,
    }
    assert _post(control_plane_url, token, "code.changed_paths", {**ask, "as_of": head}) == out
    same = _post(control_plane_url, token, "code.changed_paths", {**ask, "base_commit": head})
    assert (same["known"], same["paths"], same["as_of"]) == (True, [], head)
    unknown = _post(control_plane_url, token, "code.changed_paths", {**ask, "base_commit": UNKNOWN})
    assert (unknown["known"], unknown["reason"], unknown["paths"]) == (False, "base_unknown", [])


def test_the_repositorys_row_names_the_mirrors_default_branch(
    control_plane_url: str, mint_test_token: Any, indexed: tuple[str, str, str, str, str]
) -> None:
    org, ns, base, _head, branch = indexed
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    probe = {"org": org, "namespace": ns, "base_commit": base}
    _require_mirror(_post(control_plane_url, token, "code.changed_paths", probe))
    rows = _post(control_plane_url, token, "code.repos", {"org": org})["repos"]
    row = next(r for r in rows if r["namespace"] == ns)
    assert row["readable"] and row["default_branch"] == branch
