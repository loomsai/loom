"""`loom pr decisions --apply` against a live Loom, with a `gh` stub on PATH: the command
reads the PR through gh, asks the server for its block, and writes the description the
server spliced through `gh pr edit --body-file`.

Pins: the body gh is handed is byte for byte the server's answer for the same PR, it
holds the run's decision and its `Loom-Run:` line, the text around the block is kept, and
gh is asked in order to check its login, read the PR and edit it, in the repository named,
the file that held the body is gone, and the state file remembers the block's offer hash.

Skips without LOOM_BASE_URL.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

PR = 42
BRANCH = "feat/retry"
FILES = ["services/upload/retry.py"]
DESCRIPTION = "Retry failed uploads with backoff.\n"

# Records each call's words, one JSON list a line, and answers the three calls the
# command makes: the login check, the PR read and the edit, whose body file it copies.
_GH = """#!{python}
import json, os, shutil, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps(argv) + "\\n")
if argv[:2] == ["auth", "status"]:
    sys.exit(0)
if argv[:2] == ["pr", "view"]:
    with open(os.path.join(here, "view.json"), encoding="utf-8") as f:
        sys.stdout.write(f.read())
    sys.exit(0)
if argv[:2] == ["pr", "edit"]:
    shutil.copyfile(argv[argv.index("--body-file") + 1], os.path.join(here, "written.md"))
    sys.exit(0)
sys.stderr.write("gh stub: no answer for " + " ".join(argv) + "\\n")
sys.exit(1)
"""


class _Space:
    """One org and namespace, and the person who runs the command in it."""

    def __init__(self, url: str, org: str, ns: str, token: str) -> None:
        self.url, self.org, self.ns, self.token = url, org, ns, token
        self.repo = f"github.com/acme/shop-{uuid.uuid4().hex[:8]}"

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(base_url=self.url, timeout=60.0, trust_env=False) as c:
            r = await past_rate_limit(
                lambda: c.post(
                    f"/v1/{op}",
                    json={"org": self.org, "namespace": self.ns, "agent": "claude", **body},
                    headers=headers,
                )
            )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        return dict(r.json())


@pytest.fixture
def space(
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> _Space:
    org = unique_org("pr-decisions-cli")
    ns = f"coding-{uuid.uuid4().hex[:8]}"
    person = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject="maya@loom.test",
        is_service_account=False,
    )
    # The command runs as the person, outside any agent's shell, with no stored session,
    # from a directory that is no checkout, and keeps its state under the test's folder.
    from loom import pr_offer_state
    from loom.cli_person import AGENT_MARKERS

    for name in (*AGENT_MARKERS, "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN", "LOOM_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", person)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr(pr_offer_state, "STATE_PATH", tmp_path / "state" / "pr-decisions.json")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return _Space(control_plane_url, org, ns, person)


@pytest.fixture
def gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder of the `gh` stub, first on PATH."""
    folder = tmp_path / "gh"
    folder.mkdir()
    stub = folder / "gh"
    stub.write_text(_GH.format(python=sys.executable), encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ.get('PATH', '')}")
    return folder


def _gh_saw(folder: Path) -> tuple[list[list[str]], str, bool]:
    """The stub's calls, the body its edit was handed, and whether that body's file is
    left on disk."""
    lines = (folder / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    calls = [json.loads(line) for line in lines]
    edit = calls[-1]
    left = Path(edit[edit.index("--body-file") + 1]).exists()
    return calls, (folder / "written.md").read_text(encoding="utf-8"), left


def _remembered() -> dict[str, str]:
    """The block hash the state file holds for each PR."""
    from loom import pr_offer_state

    held = json.loads(pr_offer_state.STATE_PATH.read_text(encoding="utf-8"))
    return {pr: entry["hash"] for pr, entry in held.items()}


async def _loom(argv: list[str]) -> int:
    from loom import cli

    return await asyncio.to_thread(cli.main, argv, "loom")


async def test_apply_against_a_stub_gh(
    space: _Space, gh: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = f"retry-{uuid.uuid4().hex[:8]}"
    await space.call(
        "run.begin",
        run_id=run_id,
        goal="Retry failed uploads",
        repo=f"https://{space.repo}.git",
        branch=BRANCH,
    )
    progressed = await space.call("run.progress", run_id=run_id, pr_number=PR)
    assert progressed.get("skipped", []) == [], progressed
    recorded = await space.call(
        "decision.record",
        run_id=run_id,
        category="design",
        scenario=f"Retry failed uploads {uuid.uuid4().hex[:6]}",
        reasoning="Uploads fail on transient network errors",
        outcome="Retry three times with exponential backoff",
        alternatives=["Do nothing — rejected: uploads keep failing", "Retry forever"],
        files=FILES,
    )
    key = recorded["memory_key"]
    view = {
        "body": DESCRIPTION,
        "url": f"https://{space.repo}/pull/{PR}",
        "headRefName": BRANCH,
        "files": [{"path": p} for p in FILES],
        "changedFiles": len(FILES),
    }
    (gh / "view.json").write_text(json.dumps(view), encoding="utf-8")

    argv = ["pr", "decisions", str(PR), "--repo", space.repo, "--apply"]
    code = await _loom([*argv, "--org", space.org, "--namespace", space.ns, "--server", space.url])
    printed = capsys.readouterr()
    assert code == 0, printed
    remembered = _remembered()

    expected = await space.call(
        "decision.pr_block",
        repo=space.repo,
        pr_number=PR,
        branch=BRANCH,
        pr_files=FILES,
        pr_files_complete=True,
        body=DESCRIPTION,
    )
    calls, written, left = _gh_saw(gh)
    assert written == expected["body"], (written, expected)
    assert written.startswith(DESCRIPTION), written
    assert key in written and f"Loom-Run: {run_id}" in written, written
    assert [d["key"] for d in expected["decisions"]] == [key], expected
    assert "decisions block added (1 decision):" in printed.out, printed
    assert [c[:2] for c in calls] == [["auth", "status"], ["pr", "view"], ["pr", "edit"]], calls
    assert all(c[c.index("--repo") + 1] == space.repo for c in calls[1:]), calls
    assert not left, "the body file is deleted once gh read it"
    assert remembered == {f"{space.repo}#{PR}": expected["offer_hash"]}, remembered
