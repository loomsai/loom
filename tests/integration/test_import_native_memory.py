"""`loom import-native-memory` against a running server: an applied import serves its
notes, a re-import writes only what changed, an undo removes exactly its batch and a
re-import after it needs `--include-deleted`, and under a namespace's independent review
the writes are proposals that the undo withdraws.

The command runs in this process over HTTP, with a temporary home holding a Claude Code
auto memory folder and a token minted with the server's secret. The review cases start a
second server on the same store that requires sign-in, since only there is the rule
turned on. No model is called.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import import_native_memory as inm
from server.cli import native_memory
from server.core.hashing import sha256_value
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server
from tests.unit.transcript_source_fixtures import clean_client_env

NS = "acme"
ALICE = "alice@loom.test"


@dataclass
class Machine:
    url: str
    org: str
    token: str
    project: Path
    folder: Path
    http: httpx.Client
    capsys: pytest.CaptureFixture[str]

    def note(self, name: str, body: str) -> Path:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: {name}\ntype: project\n---\n{body}\n", encoding="utf-8")
        return path

    def key(self, stem: str, me: str = ALICE) -> str:
        """The key a note imported by the token subject `me` lands under."""
        return f"native/claude-code/{inm.project_scope(self.project, me)[0]}/{stem}"

    def run(self, *argv: str, token: str | None = None) -> tuple[int, str]:
        parser = argparse.ArgumentParser(prog="loom")
        inm._add_native_import_parser(parser.add_subparsers(dest="cmd", required=True))
        args = parser.parse_args(
            [
                "import-native-memory",
                *("--server-url", self.url, "--namespace", NS, "--token", token or self.token),
                *("--client", "claude-code", *argv),
            ]
        )
        self.capsys.readouterr()
        rc = int(args.func(args))
        return rc, self.capsys.readouterr().out

    def imp(self, *argv: str, token: str | None = None) -> tuple[int, str]:
        return self.run("--project", str(self.project), *argv, token=token)

    def call(self, op: str, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        r = self.http.post(
            f"{self.url}/v1/{op}",
            json={"org": self.org, "namespace": NS, "agent": "claude-code", **body},
            headers={"Authorization": f"Bearer {token or self.token}"},
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        out: dict[str, Any] = r.json()
        return out

    def get(self, key: str) -> dict[str, Any]:
        return self.call("memory.get", {"memory_key": key})

    def listed(self) -> dict[str, str]:
        got = self.call(
            "memory.list", {"prefix": "native/claude-code/", "fields": ["memory_key", "value"]}
        )
        return {e["memory_key"]: e["value"] for e in got["entries"]}


@pytest.fixture
def machine(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Machine]:
    home = clean_client_env(monkeypatch, tmp_path)
    for name in ("LOOM_AGENT", "LOOM_REPO_REMOTE", "LOOM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    project = (tmp_path / "acme").resolve()
    project.mkdir()
    folder = home / ".claude" / "projects" / native_memory.project_folder(project) / "memory"
    org = unique_org("native-import")
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"], subject=ALICE)
    with httpx.Client(timeout=60) as http:
        yield Machine(control_plane_url, org, token, project, folder, http, capsys)


def _batch(out: str) -> str:
    m = re.search(r"--undo (imp_[0-9a-f]{16}) --apply", out)
    assert m, out
    return m.group(1)


def test_apply_serves_entries(machine: Machine) -> None:
    machine.note("build.md", "make lint runs ruff and the import-order check")
    machine.note("layout.md", "the control plane lives under server/ with one package per plane")
    rc, out = machine.imp()
    assert rc == 0 and "Total: 2 new." in out, out
    assert machine.listed() == {}
    rc, out = machine.imp("--apply")
    assert rc == 0 and "Now served: 2 of 2 entries in acme." in out, out
    assert machine.listed() == {
        machine.key("build"): "make lint runs ruff and the import-order check",
        machine.key("layout"): "the control plane lives under server/ with one package per plane",
    }
    got = machine.get(machine.key("build"))
    assert got["source_class"] == "imported"
    assert {"source:native-memory", "native-type:project", "project:acme"} <= set(got["tags"])
    assert f"import-batch:{_batch(out)}" in got["tags"]


def test_reimport_of_merged_entry_writes_nothing(machine: Machine) -> None:
    text = "the release branch is cut from main after the soak passes"
    # A vector embeds the value with its key, so the peer's key is close to the note's:
    # the test embedder then finds them close enough to merge, as a real one does.
    peer = "team/claude-code/p-acme/release"
    machine.call("memory.set", {"memory_key": peer, "value": text})
    before = machine.get(peer)
    machine.note("release.md", text)
    for _ in range(2):
        rc, out = machine.imp("--apply")
        assert rc == 0, out
        assert f"already held under {peer}; not written" in out, out
    after = machine.get(peer)
    assert (after["version"], after.get("evidence_count")) == (
        before["version"],
        before.get("evidence_count"),
    )
    assert machine.get(machine.key("release"))["found"] is False


def test_reimport_edit_gives_one_live_row_two_versions(machine: Machine) -> None:
    path = machine.note("deploy.md", "deploys go out on Tuesdays")
    assert machine.imp("--apply")[0] == 0
    path.write_text("---\ntype: project\n---\ndeploys go out on Thursdays\n", encoding="utf-8")
    rc, out = machine.imp("--apply")
    assert rc == 0 and f"  changed    {machine.key('deploy')}" in out, out
    assert machine.listed() == {machine.key("deploy"): "deploys go out on Thursdays"}
    history = machine.call("memory.history", {"memory_key": machine.key("deploy"), "limit": 10})
    assert [r["value"] for r in history["rows"]] == [
        "deploys go out on Thursdays",
        "deploys go out on Tuesdays",
    ]
    rc, out = machine.imp("--apply")
    assert "Nothing to write: every entry is already in acme." in out, out


def test_undo_removes_exactly_the_batch(machine: Machine) -> None:
    machine.note("a.md", "the staging cluster runs three replicas")
    rc, out = machine.imp("--apply")
    first = _batch(out)
    machine.note("b.md", "the nightly backup runs at two in the morning")
    assert machine.imp("--apply")[0] == 0
    rc, out = machine.run("--undo", first)
    assert rc == 0 and f"  removed    {machine.key('a')}" in out, out
    assert set(machine.listed()) == {machine.key("a"), machine.key("b")}
    rc, out = machine.run("--undo", first, "--apply")
    assert rc == 0, out
    assert machine.listed() == {machine.key("b"): "the nightly backup runs at two in the morning"}


def test_reimport_after_undo_with_include_deleted(machine: Machine) -> None:
    """After an undo the key is deleted and Loom refuses its text: a plain import lists
    it as deleted, `--include-deleted` lists the refusal, and once the note's text changed
    `--include-deleted` writes it again."""
    path = machine.note("flags.md", "feature flags are read once per request")
    rc, out = machine.imp("--apply")
    rc, out = machine.run("--undo", _batch(out), "--apply")
    assert rc == 0 and "Loom now refuses the removed text" in out, out
    rc, out = machine.imp("--apply")
    assert rc == 0 and f"  deleted    {machine.key('flags')}" in out, out
    rc, out = machine.imp("--include-deleted", "--apply")
    assert rc == 0, out
    assert "its text was deleted in Loom, which refuses it" in out, out
    assert machine.listed() == {}
    text = "feature flags are read once per session"
    path.write_text(f"---\ntype: project\n---\n{text}\n", encoding="utf-8")
    rc, out = machine.imp("--include-deleted", "--apply")
    assert rc == 0 and f"  new        {machine.key('flags')}" in out, out
    got = machine.get(machine.key("flags"))
    assert got["found"] is True and got["value"] == text
    assert got["content_sha256"] == sha256_value(text)


@pytest.fixture(scope="module")
def strict(control_plane_url: str) -> Iterator[str]:
    """A second server on the same store that requires sign-in."""
    posture = {"LOOM_AUTH_REQUIRED": "true", "LOOM_BACKGROUND_WORKERS": "off"}
    with loom_server("native-import", posture) as url:
        yield url


@pytest.mark.lite_zero_server_uuid  # starts a second Loom server
def test_independent_review_turns_writes_into_proposals(
    machine: Machine, mint_test_token: Callable[..., str], strict: str
) -> None:
    """A service account's import into a namespace under independent review stores
    proposals, says who can accept them, and its undo withdraws them."""
    person = mint_test_token(
        org=machine.org, roles=["admin"], subject=ALICE, is_service_account=False
    )
    bot_sub = "import-bot"
    bot = mint_test_token(org=machine.org, namespaces=[NS], roles=["writer"], subject=bot_sub)
    r = machine.http.post(
        f"{strict}/v1/namespace.register",
        json={
            "org": machine.org,
            "namespace": NS,
            "owner_email": ALICE,
            "review_policy": "independent",
        },
        headers={"Authorization": f"Bearer {person}"},
    )
    assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
    machine.note("a.md", "the payments service retries a webhook five times")
    machine.note("b.md", "the search index is rebuilt every Sunday")
    rc, out = machine.imp("--apply", token=bot)
    assert rc == 0, out
    assert "2 of these writes wait for review: acme needs a reviewer other than you." in out
    assert "Keep Claude Code auto memory on until they are accepted." in out
    assert "Now served: 0 of 2 entries in acme." in out
    queued = machine.call("memory.proposals", {"prefix": "native/claude-code/"}, token=person)
    keys = {machine.key("a", bot_sub), machine.key("b", bot_sub)}
    assert {p["memory_key"] for p in queued["proposals"]} == keys
    rc, out = machine.run("--undo", _batch(out), "--apply", token=bot)
    assert rc == 0 and "0 removed, 2 withdrawn" in out, out
    queued = machine.call("memory.proposals", {"prefix": "native/claude-code/"}, token=person)
    assert queued["proposals"] == []
