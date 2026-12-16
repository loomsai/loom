"""`loom runs` against a live server: a person's run that waits at a permission prompt is
listed with its worktree and state, `--json` prints `run.active`'s answer, `loom runs
show .` opens it from its worktree and from a directory under it, and `loom runs show`
of the short id it printed opens the same run.

Needs LOOM_BASE_URL.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from loom import cli  # noqa: E402
from loom.cli_person import AGENT_MARKERS  # noqa: E402

from tests.integration._resources import past_rate_limit_sync, unique_org  # noqa: E402

NS = "team"


def _call(url: str, token: str, org: str, op: str, **body: Any) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=url, timeout=90.0, trust_env=False) as c:
        r = past_rate_limit_sync(
            lambda: c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body}, headers=headers)
        )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
    return dict(r.json())


def _loom(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["runs", *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_a_persons_waiting_run_is_listed_and_opened_from_its_worktree(
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org = unique_org("runs-cli")
    token = mint_test_token(
        org=org,
        namespaces=[NS],
        roles=["writer"],
        subject="sam@example.com",
        is_service_account=False,
    )
    worktree = tmp_path / "wt" / "api"
    (worktree / "server").mkdir(parents=True)
    begun = _call(
        control_plane_url,
        token,
        org,
        "run.begin",
        agent="claude-code",
        goal="Pin the CI runner image",
        environment="claude-code",
        presence="off",
        repo="github.com/acme/api",
        branch="fix/runner",
        metadata={"cwd": os.path.realpath(worktree)},
    )
    run_id = str(begun["run_id"])
    _call(
        control_plane_url,
        token,
        org,
        "run.progress",
        run_id=run_id,
        turn_open=True,
        waiting="permission",
        signal_seq=1,
    )

    for name in (*AGENT_MARKERS, "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN", "LOOM_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", control_plane_url)
    monkeypatch.setenv("LOOM_API_KEY", token)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")

    code, out, err = _loom(capsys, "--json")
    assert (code, err) == (0, ""), err
    (row,) = [r for r in json.loads(out)["runs"] if r["run_id"] == run_id]
    assert (row["own"], row["state"], row["reason"]) == (True, "waiting_on_person", "permission")

    code, out, err = _loom(capsys)
    assert (code, err) == (0, ""), err
    lines = out.split("\n")
    assert lines[0] == "acme/api", out
    assert lines[1].split()[:3] == ["RUN", "WORKTREE", "STATE"], out
    short = lines[2].split()[0]
    assert run_id.startswith(short) and len(short) >= 4, out
    # The time is left out: a slow runner can pass a minute between the report and here.
    assert "Waiting on you: permission prompt shown" in lines[2], out
    assert "fix/runner" in lines[2], out

    for where in (worktree, worktree / "server"):
        monkeypatch.chdir(where)
        code, out, err = _loom(capsys, "show", ".")
        assert (code, err) == (0, ""), err
        shown = out.split("\n")
        assert shown[:2] == [run_id, "  goal            Pin the CI runner image"], out
        assert shown[2].startswith("  state           Waiting on you: permission prompt shown")
        assert "  branch          fix/runner" in shown, out

    code, out, err = _loom(capsys, "show", short)
    assert code == 0 and out.startswith(f"{run_id}\n"), err
    # The start of a longer id names the run it opened.
    opened = f"Opened {run_id}, the one run active or closed in the last day whose id starts"
    assert err == ("" if short == run_id else f"{opened} with {short}.\n")
