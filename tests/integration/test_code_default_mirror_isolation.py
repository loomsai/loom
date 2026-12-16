"""A code read of a namespace no repository entry indexes reads no mirror, that of the
deployment's code namespace (`LOOM_CODE_ORG` / `LOOM_CODE_NAMESPACE`) included: from
another org, and from another namespace of that org. The deployment's code namespace
reads the same mirror and finds the canary, so an empty answer cannot pass by accident.

The test builds that mirror at its entry's clone path under this checkout, so the server
under test must run from this checkout on this host (as in CI). When that namespace's read
answers `no_git_mirror:` (the server does not see the mirror) or `no_git_history:` (the
host keeps no mirrors), the test skips; the no-entry answer fails it instead, since the
fixture found the entry."""

from __future__ import annotations

import contextlib
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]
PATH = "src/window.py"
NO_ENTRY = "no_git_mirror: the namespace has no repository entry"


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


@pytest.fixture
def entry_mirror(tmp_path: Path) -> Any:
    """(org, namespace, base, to, nonce): a bare mirror at the clone path of the entry of
    the deployment's code namespace (the scalar entry, or the `LOOM_CODE_REPOS_JSON` entry
    that replaces it), whose second commit, squash-merged as PR 7, carries the nonce in its
    subject."""
    from server.code.domain.index import repos
    from server.settings import settings

    entry = repos.config_entry(settings.code_org, settings.code_namespace)
    if entry is None or not entry.git_dir:
        pytest.skip("no entry indexes the deployment's code namespace (LOOM_CODE_*)")
    git_dir = Path(entry.git_dir)
    mirror = git_dir if git_dir.is_absolute() else ROOT / git_dir
    if mirror.exists():
        pytest.skip(f"{mirror} exists: the test builds the entry's mirror itself")
    nonce = f"canary{secrets.token_hex(6)}"
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    _git(work, "init", "-q")
    (work / PATH).write_text("a = 1\nb = 2\nc = 3\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "base")
    base = _git(work, "rev-parse", "HEAD")
    (work / PATH).write_text("a = 1\nb = 20\nc = 3\n")
    _git(work, "commit", "-qam", f"{nonce} (#7)")
    to = _git(work, "rev-parse", "HEAD")
    made = [p for p in mirror.parents if not p.exists()]  # deepest first
    cloned = False
    try:
        mirror.parent.mkdir(parents=True, exist_ok=True)
        _git(tmp_path, "clone", "-q", "--bare", str(work), str(mirror))
        cloned = True  # a failed clone leaves no target; a mirror found there is not ours
        yield entry.org, entry.namespace, base, to, nonce
    finally:
        if cloned:
            shutil.rmtree(mirror)
        for p in made:  # the directories the test made, once nothing else is in them
            with contextlib.suppress(OSError):
                p.rmdir()


def _blame(url: str, token: str, org: str, ns: str, base: str, to: str) -> httpx.Response:
    body = {
        "org": org,
        "namespace": ns,
        "stage": "last_touched",
        "path": PATH,
        "start_line": 1,
        "end_line": 3,
        "from_sha": base,
        "to_sha": to,
    }
    headers = {"Authorization": f"Bearer {token}"}
    r = httpx.post(f"{url}/v1/code.blame_range", json=body, headers=headers, timeout=60.0)
    assert r.status_code == 200, r.text[:300]
    return r


@pytest.mark.parametrize("where", ["other_org", "same_org"])
def test_a_namespace_no_entry_indexes_reads_no_mirror(
    control_plane_url: str, mint_test_token: Any, entry_mirror: Any, where: str
) -> None:
    org, ns, base, to, nonce = entry_mirror
    # Positive control first: the deployment's code namespace reads its entry's mirror.
    owner = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    r = _blame(control_plane_url, owner, org, ns, base, to)
    error = str((r.json().get("window") or {}).get("error") or "")
    # the fixture found the entry: its namespace answering NO_ENTRY fails below, not skips
    if error.startswith(("no_git_mirror:", "no_git_history:")) and error != NO_ENTRY:
        pytest.skip(f"the server reads no mirror of this checkout: {error}")
    assert [c["pr_number"] for c in r.json()["candidates"]] == [7] and nonce in r.text, r.text[:300]

    if where == "other_org":
        caller_org, caller_ns = unique_org("mirror"), ns
    else:
        caller_org, caller_ns = org, f"code-unlisted-{secrets.token_hex(4)}"
    caller = mint_test_token(org=caller_org, namespaces=[caller_ns], roles=["viewer"])
    r = _blame(control_plane_url, caller, caller_org, caller_ns, base, to)
    out = r.json()
    assert out["window"]["error"] == NO_ENTRY, out["window"]
    assert out["candidates"] == [] and nonce not in r.text
