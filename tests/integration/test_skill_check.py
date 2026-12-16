"""`skill.check` over HTTP, and `loom skill check` against a running server.

The op is a read that stores nothing: these tests fail when a folder sent over the wire
is answered with anything but a report, when a package limit rejects the request
instead of answering a refusal, when another namespace's viewer is served, or when the
request ledger keeps a file's text.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "skill_manifest.json").read_text("utf-8"))
ORG = unique_org("skill-check")
NS = f"skills-{uuid.uuid4().hex[:6]}"
SKILL = (
    "---\nname: deploy-notes\ndescription: Use when deploying.\n---\n\nSave with `memory.set`.\n"
)


@pytest.fixture
def viewer(mint_test_token: Any) -> str:
    token: str = mint_test_token(
        org=ORG, namespaces=[NS], roles=["viewer"], subject="sa:skill-check"
    )
    return token


def _check(base: str, token: str, files: list[dict[str, str]], *, namespace: str = NS) -> Any:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(
            "/v1/skill.check",
            json={"org": ORG, "namespace": namespace, "files": files},
            headers={"Authorization": f"Bearer {token}"},
        )


def test_a_folder_is_answered_with_its_hash_and_the_operations_it_names(
    control_plane_url: str, viewer: str
) -> None:
    r = _check(control_plane_url, viewer, list(reversed(FIXTURE["files"])))
    assert r.status_code == 200, r.text
    answer = r.json()
    assert answer["ok"] is True and answer["refusals"] == []
    assert answer["name"] == "deploy-notes"
    assert answer["content_sha256"] == FIXTURE["content_sha256"]
    assert answer["file_count"] == len(FIXTURE["files"])
    (named,) = answer["operations"]
    assert (named["name"], named["kind"], named["known"]) == ("memory.set", "op", True)
    assert (named["required_role"], named["mcp"]) == ("WRITER", "tool")
    assert (named["path"], named["line"]) == ("SKILL.md", 6)


def test_a_package_that_breaks_rules_is_a_report_with_every_refusal(
    control_plane_url: str, viewer: str
) -> None:
    files = [
        {"path": "SKILL.md", "text": SKILL + "!`date`\n`memory.gone`\n"},
        {"path": "scripts/run.sh", "text": "x"},
        {"path": "big.md", "text": "x" * 100_001},
    ]
    r = _check(control_plane_url, viewer, files)
    assert r.status_code == 200, r.text
    answer = r.json()
    assert answer["ok"] is False
    assert {x["code"] for x in answer["refusals"]} == {"shell_form", "file_type", "file_too_large"}
    assert [(o["name"], o["known"]) for o in answer["operations"]] == [
        ("memory.set", True),
        ("memory.gone", False),
    ]
    empty = _check(control_plane_url, viewer, [])
    assert empty.status_code == 200, empty.text
    assert [x["code"] for x in empty.json()["refusals"]] == ["no_skill_md"]


def test_only_a_request_past_the_transport_bounds_is_rejected(
    control_plane_url: str, viewer: str
) -> None:
    over = _check(control_plane_url, viewer, [{"path": "SKILL.md", "text": "x" * 400_001}])
    assert over.status_code == 422, over.text
    many = [{"path": f"n{i}.md", "text": "x"} for i in range(257)]
    assert _check(control_plane_url, viewer, many).status_code == 422
    # Inside them, a package over the package limits is answered.
    answered = _check(control_plane_url, viewer, many[:200])
    assert answered.status_code == 200, answered.text
    assert {x["code"] for x in answered.json()["refusals"]} == {"no_skill_md", "too_many_files"}
    # Its text is not read: no content rule, no operation and no hash is answered.
    parts = [{"path": f"part{i}.md", "text": "!`date`\n" + "x" * 90_000} for i in range(5)]
    large = _check(control_plane_url, viewer, [{"path": "SKILL.md", "text": SKILL}, *parts])
    assert large.status_code == 200, large.text
    answer = large.json()
    assert [x["code"] for x in answer["refusals"]] == ["skill_too_large"]
    assert (answer["operations"], answer["content_sha256"]) == ([], "")
    assert (answer["name"], answer["file_count"]) == ("deploy-notes", 6)


def test_a_viewer_of_another_namespace_is_refused(control_plane_url: str, viewer: str) -> None:
    r = _check(control_plane_url, viewer, [{"path": "SKILL.md", "text": SKILL}], namespace="other")
    assert r.status_code == 403, r.text


def test_the_ledger_keeps_the_name_and_hash_and_no_file_text(
    control_plane_url: str, viewer: str, ch_client: Any
) -> None:
    canary = f"canary-{uuid.uuid4().hex}"
    files = [{"path": "SKILL.md", "text": SKILL}, {"path": "notes.md", "text": canary}]
    r = _check(control_plane_url, viewer, files)
    assert r.status_code == 200, r.text
    answer = r.json()

    def rows() -> list[tuple[Any, ...]]:
        found = ch_client.query(
            "SELECT args, toString(args) FROM loom.agent_events "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND operation = 'skill.check' AND args['out_content_sha256'] = {sha:String}",
            parameters={"org": ORG, "ns": NS, "sha": answer["content_sha256"]},
        ).result_rows
        assert found
        return found

    ((args, text),) = wait_until(rows, max_wait=30.0, interval=0.5)[:1]
    assert args["out_name"] == "deploy-notes" and "_sha256" in args
    assert canary not in text and "notes.md" not in text and "files" not in args


@pytest.mark.asyncio
async def test_the_command_checks_a_folder_against_the_server(
    control_plane_url: str,
    viewer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import cli

    monkeypatch.setenv("LOOM_API_KEY", viewer)
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    good = tmp_path / "deploy-notes"
    for f in FIXTURE["files"]:
        path = good / f["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f["text"], encoding="utf-8")
    (good / ".env").write_text("not sent")
    argv = ["skill", "check", str(good), "--server", control_plane_url, "--json"]
    capsys.readouterr()
    # the CLI runs its own event loop
    assert await asyncio.to_thread(cli.main, argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is True and printed["content_sha256"] == FIXTURE["content_sha256"]
    assert [f["code"] for f in printed["findings"]] == ["left_out"]

    bad = tmp_path / "bad-notes"
    bad.mkdir()
    (bad / "SKILL.md").write_text(SKILL + "`memory.gone`\n")
    (bad / "run.sh").write_text("x")
    assert (
        await asyncio.to_thread(
            cli.main, ["skill", "check", str(bad), "--server", control_plane_url]
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "refused    file_type" in out and "not held by" in out
    assert "folder_name_differs" in out
