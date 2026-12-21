"""`loom import-native-memory` against a fake Loom: the dry run and the target it names,
the probe, the writes and their tags, a re-import of what changed, the undo of one batch,
the notes it leaves out (personal, off the record, deleted in Loom, refused), the run
budget, rate limits, exit codes, and that it writes no file of the coding agent's."""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import _client, native_memory
from server.cli import import_native_memory as inm
from server.cli._apply import APPLY_HINT, dry_run_hint
from server.cli._client import DEFAULT_BASE_URL
from server.cli._ingest_off_record import (
    LEDGER_ONLY,
    LEDGER_UNNAMED,
    LedgerScope,
)
from server.cli._ingest_sessions import StatusLine
from server.cli.client_state import offhold_path, session_record_path
from server.core.hashing import sha256_text, sha256_value
from tests.unit.cli_notes import NOTED, run_notes_of
from tests.unit.login_session import empty_home, sign_in
from tests.unit.transcript_source_fixtures import clean_client_env, ms, write_session_record

ROOT = Path(__file__).resolve().parents[2]
NS = "acme"
ME = "alice@example.com"


def _jwt(claims: dict[str, Any]) -> str:
    def part(d: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


TOKEN = _jwt({"sub": ME, "org": "o", "namespaces": [NS]})
SECRET = "sk-ant-api03-" + "Q" * 40


# ---- the fake Loom -----------------------------------------------------------------------


class _Resp:
    def __init__(self, body: dict[str, Any]) -> None:
        self._raw = json.dumps(body).encode()
        self.status = 200

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._raw


def _error(url: str, status: int, detail: Any, headers: dict[str, str] | None = None) -> Exception:
    raw = json.dumps({"detail": detail}).encode()
    return urllib.error.HTTPError(url, status, "Error", headers or {}, io.BytesIO(raw))  # type: ignore[arg-type]


class Loom:
    """The memory ops an import and an undo call, over one namespace's rows: `heads`
    holds each key's versions, newest first. Knobs: `namespace` (namespace.get's answer,
    or None to fail it), `grants` (rows, or None to fail grants.list), `review` (writes
    are stored as proposals), `probe` (key -> a dry run's answer), `scripted` ((op, key)
    -> answers before the real one), `busy` (op -> the `retry_after_s` of each 429 it
    answers first), `runs` ((namespace, session) -> run.list runs), `run_list_429`
    (run.list's 429s first), `down` (no answer), `on_run_list` (called per run.list),
    `high` (keys whose hash memory.list withholds, as for a `high` row), `noted` (keys
    every 200 answer carries beside its own). A version put with `pinned=True` is a pinned
    key. `answered` holds each 200 answer given."""

    def __init__(self) -> None:
        self.heads: dict[str, list[dict[str, Any]]] = {}
        self.namespace: dict[str, Any] | None = {
            "found": True,
            "namespace": NS,
            "own": True,
            "visibility": "private",
            "retention_days": 0,
        }
        self.grants: list[dict[str, Any]] | None = []
        self.grants_truncated = False
        self.review = False
        self.probe: dict[str, dict[str, Any]] = {}
        self.scripted: dict[tuple[str, str], list[tuple[int, Any]]] = {}
        self.busy: dict[str, list[Any]] = {}
        self.runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.run_list_429 = 0
        self.down = False
        self.on_run_list: Callable[[], None] = lambda: None
        self.high: set[str] = set()
        self.noted: dict[str, Any] = {}
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.answered: list[dict[str, Any]] = []
        self.refused: list[str] = []  # texts a deletion made Loom refuse
        self._lock = threading.Lock()
        self._tick = 0

    def posted(self, op: str) -> list[dict[str, Any]]:
        return [b for name, b in self.requests if name == op]

    def writes(self) -> list[dict[str, Any]]:
        return [b for b in self.posted("memory.set") if not b.get("dry_run")]

    def put(self, key: str, value: Any, tags: list[str], **row: Any) -> dict[str, Any]:
        """Add a version over `key`'s head, as another writer would."""
        with self._lock:
            return self._put(key, value, tags, **row)

    def _put(self, key: str, value: Any, tags: list[str], **row: Any) -> dict[str, Any]:
        versions = self.heads.setdefault(key, [])
        self._tick += 1
        new = {
            "memory_key": key,
            "value": value,
            "content_sha256": sha256_value(value) if value is not None else row.pop("sha"),
            "tags": list(tags),
            "status": "active",
            "version": versions[0]["version"] + 1 if versions else 1,
            "tombstoned_at": None,
            "memory_type": "semantic",
            "evidence_count": 1,
            **row,
        }
        versions.insert(0, new)
        return new

    def head(self, key: str) -> dict[str, Any]:
        return self.heads[key][0]

    def live(self) -> dict[str, str]:
        return {
            k: v[0]["value"]
            for k, v in self.heads.items()
            if not v[0]["tombstoned_at"] and v[0]["status"] != "rejected"
        }

    def urlopen(self, req: Any, timeout: float = 0) -> _Resp:
        url = req.full_url
        op = url.rsplit("/v1/", 1)[-1]
        body = json.loads(req.data or b"{}")
        with self._lock:
            self.requests.append((op, body))
            if self.down:
                raise urllib.error.URLError("connection refused")
            if op == "run.list":
                self.on_run_list()
                if self.run_list_429:
                    self.run_list_429 -= 1
                    raise _error(url, 429, {"code": "RATE_LIMITED"}, {"Retry-After": "1"})
            if self.busy.get(op):
                wait = self.busy[op].pop(0)
                detail = {"code": "RATE_LIMITED", "message": "slow down"}
                raise _error(url, 429, {**detail, **({"retry_after_s": wait} if wait else {})})
            if answers := self.scripted.get((op, body.get("memory_key", ""))):
                status, out = answers.pop(0)
            else:
                status, out = getattr(self, "_" + op.replace(".", "_"))(body)
            if status == 200:
                out = {**out, **self.noted}
                self.answered.append(out)
        if status != 200:
            raise _error(url, status, out)
        return _Resp(out)

    def _namespace_get(self, b: dict[str, Any]) -> tuple[int, Any]:
        if self.namespace is None:
            return 500, {"code": "INTERNAL", "message": "boom"}
        return 200, self.namespace

    def _grants_list(self, b: dict[str, Any]) -> tuple[int, Any]:
        if self.grants is None:
            return 403, {"code": "FORBIDDEN", "message": "admin only"}
        return 200, {"rows": self.grants, "truncated": self.grants_truncated}

    def _run_list(self, b: dict[str, Any]) -> tuple[int, Any]:
        return 200, {"runs": self.runs.get((b["namespace"], b["session_id"]), [])}

    def _memory_list(self, b: dict[str, Any]) -> tuple[int, Any]:
        assert (b["org"], b["namespace"]) == ("o", NS)
        assert b["include_proposed"] and b["include_duplicates"] and b["include_superseded"]
        rows = []
        for key in sorted(self.heads):
            head = self.heads[key][0]
            if not key.startswith(b["prefix"]) or head["status"] == "rejected":
                continue
            if head["tombstoned_at"] and not b.get("include_tombstoned"):
                continue
            if any(t not in head["tags"] for t in b.get("tags") or []):
                continue
            row = {f: head.get(f) for f in b["fields"]}
            if key in self.high:
                row["content_sha256"] = ""
            rows.append(row)
        page = rows[b["offset"] : b["offset"] + b["limit"]]
        more = b["offset"] + len(page) < len(rows)
        return 200, {"entries": page, "truncated": more, "rows_read": len(page)}

    def _memory_set(self, b: dict[str, Any]) -> tuple[int, Any]:
        key = b["memory_key"]
        versions = self.heads.get(key, [])
        head = versions[0] if versions else None
        present = head is not None and not head["tombstoned_at"]
        want = b.get("if_match_sha256", "")
        if (want == "absent" and present) or (
            want not in ("", "absent") and (not present or head["content_sha256"] != want)  # type: ignore[index]
        ):
            return 409, {"code": "PRECONDITION_FAILED", "message": "if_match_sha256 differs"}
        if present and head and head.get("pinned") and b["value"] != head["value"]:
            # A write that does not pin never replaces a pinned key; a dry run answers so.
            if b.get("dry_run"):
                why = f"verdict=rejected: {key!r} is pinned; change it with memory.update."
                return 200, {"dry_run": True, "conflict_verdict": "rejected", "next": why}
            return 409, {"code": "PINNED_CONFLICT", "message": f"{key!r} is pinned"}
        if b.get("dry_run"):
            verdict = "update" if present else "new"
            return 200, {"dry_run": True, "conflict_verdict": verdict, **self.probe.get(key, {})}
        if any(text in b["value"] for text in self.refused):
            # The deletion's refusal is checked at the commit, after a dry run answered.
            return 422, {
                "code": "VALIDATION_FAILED",
                "message": "The value is refused by a previous deletion",
                "reason": "forgotten",
            }
        status = "proposed" if self.review else "active"
        row = self._put(key, b["value"], b["tags"], status=status, memory_type=b["memory_type"])
        row.update(source_class=b["source_class"], source_resource_id=b.get("source_resource_id"))
        return 200, {"status": status, "version": row["version"], "noop": False}

    def _memory_get(self, b: dict[str, Any]) -> tuple[int, Any]:
        assert b["fields"] == ["content_sha256"]
        head = self.heads.get(b["memory_key"], [None])[0]
        if head is None or head["tombstoned_at"]:
            return 200, {"found": False}
        return 200, {"found": True, "content_sha256": head["content_sha256"]}

    def _memory_history(self, b: dict[str, Any]) -> tuple[int, Any]:
        versions = self.heads.get(b["memory_key"], [])
        start = int(b.get("cursor") or 0)
        page = versions[start : start + b["limit"]]
        more = start + len(page) < len(versions)
        return 200, {
            "rows": [dict(r) for r in page],
            "next_cursor": str(start + len(page)) if more else None,
        }

    def _memory_delete_version(self, b: dict[str, Any]) -> tuple[int, Any]:
        head = self.heads[b["memory_key"]][0]
        if head["version"] != b["version"]:
            return 200, {"deleted": False, "reason": "version_changed"}
        self._put(
            b["memory_key"], None, head["tags"], sha=head["content_sha256"], tombstoned_at="now"
        )
        self.refused.append(head["value"])
        return 200, {"tombstoned": True}


# ---- the machine -------------------------------------------------------------------------


@dataclass
class Env:
    home: Path
    project: Path
    tmp: Path
    loom: Loom
    slept: list[float]
    scope: str  # the project's key scope

    @property
    def folder(self) -> Path:
        """The project's Claude Code auto memory folder."""
        return (
            self.home
            / ".claude"
            / "projects"
            / native_memory.project_folder(self.project)
            / "memory"
        )

    @property
    def codex(self) -> Path:
        return self.home / ".codex" / "memories_v2"

    def key(self, stem: str) -> str:
        return f"native/claude-code/{self.scope}/{stem}"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Env:
    home = clean_client_env(monkeypatch, tmp_path)
    for name in ("LOOM_AGENT", "LOOM_REPO_REMOTE", "LOOM_BASE_URL", "LOOM_NATIVE_MEMORY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME", raising=False)
    project = tmp_path / "acme"
    project.mkdir()
    slept: list[float] = []
    real_sleep = time.sleep

    def sleep(s: float) -> None:
        # A subprocess wait polls with sleeps under 0.1 s; those are not the import's.
        if s < 0.5:
            real_sleep(s)
        else:
            slept.append(s)

    monkeypatch.setattr(time, "sleep", sleep)
    loom = Loom()
    monkeypatch.setattr(_client, "open_request", loom.urlopen)
    project = project.resolve()
    return Env(home, project, tmp_path / "tmp", loom, slept, inm.project_scope(project, ME)[0])


NOW = datetime.now(UTC).replace(microsecond=0)


def note(
    folder: Path,
    name: str,
    body: str,
    *,
    kind: str = "project",
    origin: str = "",
    at: datetime | None = None,
) -> Path:
    """A Claude Code topic file, as Claude Code writes it, last changed at `at`."""
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = f"type: {kind}\n" + (f"metadata:\n  originSessionId: {origin}\n" if origin else "")
    path.write_text(f"---\nname: {name}\ndescription: \n{meta}---\n{body}\n", encoding="utf-8")
    when = (at or NOW).timestamp()
    os.utime(path, (when, when))
    return path


def _args(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    inm._add_native_import_parser(sub)
    return parser.parse_args(["import-native-memory", *argv])


BASE = ("--server-url", "http://x", "--namespace", NS, "--token", TOKEN)


def run(*argv: str) -> int:
    args = _args(*BASE, *argv)
    return int(args.func(args))


def imp(env: Env, *argv: str, client: str = "claude-code") -> int:
    return run("--client", client, "--project", str(env.project), *argv)


def undo(batch: str, *argv: str) -> int:
    return run("--client", "claude-code", "--undo", batch, *argv)


def out_of(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out


def batch_of(out: str) -> str:
    m = re.search(r"--undo (imp_[0-9a-f]{16}) --apply", out)
    assert m, out
    return m.group(1)


# ---- the dry run -------------------------------------------------------------------------


def test_dry_run_lists_entries_and_target(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a dry run writes, or its listing names a wrong folder, target or key."""
    note(env.folder, "MEMORY.md", "- index")
    note(env.folder, "build.md", "make lint before a push")
    note(env.folder, "layout.md", "the server is in server/", kind="reference")
    assert imp(env) == 0
    out = out_of(capsys)
    rel = native_memory.project_folder(env.project)
    assert out.splitlines()[:4] == [
        "Importing Claude Code auto memory (dry run)",
        f"  from:    ~/.claude/projects/{rel}/memory (2 files)",
        "  into:    acme on http://x as agent claude-code; project notes tagged project:acme",
        "  readers: only you can read acme",
    ]
    assert f"  new        {env.key('build')}  (build.md)" in out
    assert f"  new        {env.key('layout')}  (layout.md)" in out
    assert "Total: 2 new." in out
    assert env.loom.writes() == []
    probes = env.loom.posted("memory.set")
    assert {p["memory_key"] for p in probes} == {env.key("build"), env.key("layout")}
    assert all(p["dry_run"] is True and p["if_match_sha256"] == "absent" for p in probes)
    assert "Undo this import" not in out


def test_the_target_line_names_the_server_without_a_credential(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the `into:` line of an import holds the query or the fragment of the
    server's address."""
    note(env.folder, "build.md", "make lint before a push")
    assert imp(env, "--server-url", "https://loom.example/base?key=s3cret#frag") == 0
    out = out_of(capsys)
    assert out.splitlines()[2] == (
        "  into:    acme on https://loom.example/base as agent claude-code; "
        "project notes tagged project:acme"
    )
    assert not any(mark in out for mark in ("s3cret", "key=", "frag"))


def test_dry_run_prints_no_hint_itself(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one fact")
    args = _args(*BASE, "--client", "claude-code", "--project", str(env.project))
    assert args.func(args) == 0
    assert APPLY_HINT not in out_of(capsys)
    # The dispatcher prints it after a successful dry run.
    assert dry_run_hint(args, 0) == APPLY_HINT


def test_dry_run_probe_reports_merges(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one fact")
    env.loom.probe[env.key("a")] = {"conflict_verdict": "merge", "merged_into_key": "team/build"}
    args = _args(*BASE, "--client", "claude-code", "--project", str(env.project))
    assert args.func(args) == 0
    out = out_of(capsys)
    assert (
        f"  in Loom    {env.key('a')}  (a.md) — already held under team/build; not written" in out
    )
    assert "Nothing to write" in out
    # --apply would write nothing either.
    assert dry_run_hint(args, 0) is None


def test_no_request_for_locally_skipped_entries(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the text of a note the run skips on this machine is sent anywhere."""
    env.loom.grants = [{"subject": "bob@example.com", "role": "writer", "status": "active"}]
    note(env.folder, "huge.md", "x" * 16_001)
    note(env.folder, "me.md", "my private note", kind="user")
    (env.folder / "torn.md").write_bytes(b"\xff\xfe")
    note(env.folder, "ok.md", "a project fact")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    sent = json.dumps(env.loom.requests)
    assert "my private note" not in sent and "x" * 100 not in sent
    assert {b["memory_key"] for b in env.loom.posted("memory.set")} == {env.key("ok")}
    assert "  skipped    huge.md — longer than 16,000 characters" in out
    assert "  skipped    torn.md — could not be read" in out
    assert "  skipped    me.md — personal note; 1 person or agent with a grant could read it" in out


@pytest.mark.parametrize("case", ["namespace_window", "deleted_without_window", "neither"])
def test_retention_note_printed(env: Env, capsys: pytest.CaptureFixture[str], case: str) -> None:
    """The namespace's own window is named: a note it removes comes back as new. A
    deletion needs no note: Loom refuses deleted text, whatever window removes the row."""
    note(env.folder, "a.md", "one fact")
    if case == "namespace_window":
        env.loom.namespace["retention_days"] = 30  # type: ignore[index]
    if case == "deleted_without_window":
        env.loom.put(env.key("a"), "old", [], tombstoned_at="then")
    assert imp(env) == 0
    notes = [line for line in out_of(capsys).splitlines() if line.startswith("  note:")]
    if case == "namespace_window":
        assert notes == [
            "  note:    acme sets retention_days 30 (its own window; an org or server window "
            "is not shown); a note a window removes is written again by a later import"
        ]
    else:
        assert notes == []


def test_unknown_format_lists_no_removed(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a Codex file this reader cannot parse lists its imported sections as
    gone from Codex."""
    (env.home / ".codex").mkdir()
    (env.home / ".codex" / "config.toml").write_text("[features]\nmemories = true\n")
    env.codex.mkdir(parents=True)
    (env.codex / "memory_summary.md").write_text("v1\n## General Tips\nrun make lint\n")
    assert imp(env, "--apply", client="codex") == 0
    key = f"native/codex/{inm.summary_scope(ME)}/memory_summary#general-tips"
    assert env.loom.live() == {key: "run make lint"}
    assert "native-type:tips" in env.loom.head(key)["tags"]
    assert not any(t.startswith("project:") for t in env.loom.head(key)["tags"])
    capsys.readouterr()
    (env.codex / "memory_summary.md").write_text("v2\n# something new\n")
    assert imp(env, client="codex") == 0
    out = out_of(capsys)
    assert "  skipped    memory_summary.md — unknown format" in out
    assert "removed" not in out


def test_removed_entry_is_reported_not_deleted(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    note(env.folder, "a.md", "one")
    gone = note(env.folder, "b.md", "two")
    assert imp(env, "--apply") == 0
    gone.unlink()
    capsys.readouterr()
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  removed    {env.key('b')} — no longer in Claude Code auto memory; Loom keeps it "
        "until you delete it"
    ) in out
    assert env.key("b") in env.loom.live()
    assert "Total: 1 unchanged, 1 removed." in out


# ---- the run budget and the status line --------------------------------------------------


def test_entries_past_the_run_budget_are_later_520_entries(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run probes or writes more than RUN_BUDGET notes, or the next run
    does not continue where it stopped."""
    for i in range(520):
        note(env.folder, f"n{i:03}.md", f"fact {i}")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert len(env.loom.writes()) == 500
    assert len(env.loom.posted("memory.set")) == 1000
    assert (
        "  later      20 more notes, not checked yet: a run checks and writes at most 500; "
        "run the import again after this one"
    ) in out
    assert "Total: 500 new, 20 later." in out
    env.loom.requests.clear()
    assert imp(env, "--apply") == 0
    assert "Total: 20 new, 500 unchanged." in out_of(capsys)
    assert len(env.loom.writes()) == 20
    assert len(env.loom.live()) == 520


def test_entries_past_the_run_budget_are_later_501_origin_sessions(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    for i in range(501):
        note(env.folder, f"n{i:03}.md", f"fact {i}", origin=f"S{i:03}")
    assert imp(env) == 0
    out = out_of(capsys)
    sessions = {b["session_id"] for b in env.loom.posted("run.list")}
    assert len(sessions) == 500
    assert "Total: 500 new, 1 later." in out
    assert "off the record" not in out


def test_sessions_off_the_record_hold_back_no_later_note(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the origin sessions of notes skipped as off the record use up a run's
    budget: those notes are never written, so every run checks the same sessions first and
    none reaches the notes after them."""
    for i in range(520):
        note(env.folder, f"n{i:03}.md", f"fact {i}", origin=f"S{i:03}")
        if i < 500:
            env.loom.runs[(NS, f"S{i:03}")] = [
                {"metadata": {"off_record": True, "off_record_spans": 1}}
            ]
    assert imp(env, "--apply") == 0
    assert "Total: 20 new, 500 skipped (500 off the record)." in out_of(capsys)
    assert imp(env, "--apply") == 0
    assert "Total: 20 unchanged, 500 skipped (500 off the record)." in out_of(capsys)
    assert sorted(env.loom.live().values()) == sorted(f"fact {i}" for i in range(500, 520))


def test_sixty_origin_sessions_are_all_checked(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    for i in range(60):
        note(env.folder, f"n{i:02}.md", f"fact {i}", origin=f"S{i:02}")
    note(env.folder, "again.md", "same session", origin="s00")
    assert imp(env) == 0
    assert len({b["session_id"].lower() for b in env.loom.posted("run.list")}) == 60
    assert len(env.loom.posted("run.list")) == 60
    assert "Total: 61 new." in out_of(capsys)


class _Terminal(io.StringIO):
    def __init__(self, tty: bool, log: list[tuple[str, str]], name: str) -> None:
        super().__init__()
        self._tty, self._log, self._name = tty, log, name

    def isatty(self) -> bool:
        return self._tty

    def write(self, s: str) -> int:
        self._log.append((self._name, s))
        return super().write(s)


@pytest.mark.parametrize("tty", [True, False])
def test_status_line_on_a_terminal(env: Env, monkeypatch: pytest.MonkeyPatch, tty: bool) -> None:
    """Fails when the status line draws before 2 s, hides a 429 wait, is left on screen
    under the listing, or reaches a stream that is not a terminal."""
    log: list[tuple[str, str]] = []
    err, out = _Terminal(tty, log, "err"), _Terminal(False, log, "out")
    monkeypatch.setattr("sys.stdout", out)
    clock = [100.0]
    monkeypatch.setattr(inm, "StatusLine", lambda: StatusLine(err, clock=lambda: clock[0]))
    monkeypatch.setenv("COLUMNS", "200")

    def tick() -> None:
        clock[0] += 1.0

    env.loom.on_run_list = tick
    for i in range(5):
        note(env.folder, f"n{i}.md", f"fact {i}", origin=f"S{i}")
    env.loom.runs[(NS, "S3")] = []
    assert imp(env) == 0
    drawn = "".join(s for name, s in log if name == "err")
    if not tty:
        assert "\r" not in drawn
        return
    assert "checking off-the-record marks: 1/5" not in drawn
    assert "checking off-the-record marks: 2/5" not in drawn
    assert "checking off-the-record marks: 3/5 sessions" in drawn
    first_out = next(i for i, (name, _) in enumerate(log) if name == "out")
    assert log[first_out - 1][0] == "err" and log[first_out - 1][1].endswith("\r")
    assert not any(name == "err" for name, _ in log[first_out:])


def test_status_line_draws_a_429_wait_at_once(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[tuple[str, str]] = []
    err = _Terminal(True, log, "err")
    monkeypatch.setattr(inm, "StatusLine", lambda: StatusLine(err, clock=lambda: 0.0))
    note(env.folder, "a.md", "fact", origin="S1")
    env.loom.run_list_429 = 1
    assert imp(env) == 0
    drawn = "".join(s for _, s in log)
    assert "waiting 1 s: the server limits run.list to 10 a second by default" in drawn
    assert env.slept == [1.0]


# ---- apply, re-import, undo --------------------------------------------------------------


@pytest.mark.parametrize(
    "remote", ["ci:made/up/more@git.example/acme/api", "/srv/git/acme/api.git"]
)
def test_a_remote_that_names_no_repository_tags_the_notes_by_their_project(
    env: Env, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    """Fails when a project's notes are tagged `repo:<id>` for a remote that reduces
    with an `@` in a part, or is a path on the machine: such a remote names no
    host/owner/name, so the tag is the checkout's `project:<name>`, as without a
    remote."""
    monkeypatch.delenv("LOOM_PROJECT_NAME", raising=False)
    monkeypatch.setenv("LOOM_REPO_REMOTE", remote)
    assert inm.project_scope(env.project, ME) == (env.scope, f"project:{env.project.name}")


def test_apply_writes_imported_rows_with_tags(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_REPO_REMOTE", "git@github.com:acme/server.git")
    note(env.folder, "feedback_tests.md", "run the focused tests", kind="feedback")
    note(env.folder, "user_role.md", "a backend engineer", kind="user")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    batch = batch_of(out)
    scope, tag = inm.project_scope(env.project, ME)
    # The remote names the tag; the key scope is the checkout's, whatever its remote.
    assert scope == env.scope and re.fullmatch(r"repo:[0-9a-f]{10}", tag)
    writes = {b["memory_key"]: b for b in env.loom.writes()}
    feedback = writes[f"native/claude-code/{scope}/feedback-tests"]
    assert feedback == {
        "org": "o",
        "namespace": NS,
        "agent": "claude-code",
        "memory_key": f"native/claude-code/{scope}/feedback-tests",
        "memory_type": "preference",
        "value": "run the focused tests",
        "tags": [
            "source:native-memory",
            "native-type:feedback",
            f"import-batch:{batch}",
            tag,
        ],
        "source_class": "imported",
        "source_resource_id": "claude-code-memory:feedback_tests.md",
        "if_match_sha256": "absent",
    }
    # A note about the person carries no project tag.
    assert writes[f"native/claude-code/{scope}/user-role"]["tags"] == [
        "source:native-memory",
        "native-type:user",
        f"import-batch:{batch}",
    ]
    assert f"project notes tagged {tag}" in out
    assert "Now served: 2 of 2 entries in acme." in out
    assert (
        f"Undo this import: loom import-native-memory --client claude-code --server-url "
        f"http://x --org o --namespace acme --agent claude-code --undo {batch} --apply"
    ) in out


def test_changed_entry_writes_if_match_live_sha(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    path = note(env.folder, "a.md", "first")
    assert imp(env, "--apply") == 0
    first_sha = env.loom.head(env.key("a"))["content_sha256"]
    path.write_text("---\ntype: project\n---\nsecond\n")
    capsys.readouterr()
    env.loom.requests.clear()
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  changed    {env.key('a')}  (a.md)" in out
    (write,) = env.loom.writes()
    assert write["if_match_sha256"] == first_sha
    assert [v["value"] for v in env.loom.heads[env.key("a")]] == ["second", "first"]


def test_unchanged_entry_is_not_written(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a re-import with no edits sends a note's text again."""
    note(env.folder, "a.md", "one fact")
    assert imp(env, "--apply") == 0
    capsys.readouterr()
    env.loom.requests.clear()
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  unchanged  {env.key('a')}  (a.md)" in out
    assert "Nothing to write: every entry is already in acme." in out
    assert "Undo this import" not in out
    assert env.loom.posted("memory.set") == []
    assert len(env.loom.heads[env.key("a")]) == 1


def test_hash_the_list_withholds_is_read_by_key(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a note whose row memory.list lists without its hash (a `high` row) is
    written again on every run, or written with an empty if_match_sha256, which checks
    nothing."""
    path = note(env.folder, "a.md", "the test card is 4242 4242 4242 4242")
    assert imp(env, "--apply") == 0
    env.loom.high.add(env.key("a"))
    capsys.readouterr()
    env.loom.requests.clear()
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  unchanged  {env.key('a')}  (a.md)" in out
    assert env.loom.posted("memory.set") == []
    assert env.loom.posted("memory.get") == [
        {
            "org": "o",
            "namespace": NS,
            "agent": "claude-code",
            "memory_key": env.key("a"),
            "fields": ["content_sha256"],
        }
    ]
    sha = env.loom.head(env.key("a"))["content_sha256"]
    path.write_text("---\ntype: project\n---\nthe card changed\n", encoding="utf-8")
    assert imp(env, "--apply") == 0
    assert f"  changed    {env.key('a')}  (a.md)" in out_of(capsys)
    assert {b["if_match_sha256"] for b in env.loom.posted("memory.set")} == {sha}


@pytest.mark.parametrize("case", ["read_failed", "gone_meanwhile"])
def test_hash_unread_is_failed_not_written(
    env: Env, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    note(env.folder, "a.md", "new text")
    env.loom.put(env.key("a"), "old text", [])
    env.loom.high.add(env.key("a"))
    answer: tuple[int, dict[str, Any]] = (500, {"code": "INTERNAL", "message": "boom"})
    if case == "gone_meanwhile":
        answer = (200, {"found": False})
    env.loom.scripted[("memory.get", env.key("a"))] = [answer]
    assert imp(env, "--apply") == 1
    out = out_of(capsys)
    why = "HTTP 500 INTERNAL: boom" if case == "read_failed" else inm.CHANGED_MEANWHILE
    assert f"  failed     {env.key('a')}  (a.md) — {why}" in out
    assert env.loom.posted("memory.set") == []


def test_interrupted_apply_names_its_undo(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an apply stopped after a write landed leaves no way to undo it."""
    note(env.folder, "a.md", "one")
    note(env.folder, "b.md", "two")
    fake = env.loom.urlopen

    def urlopen(req: Any, timeout: float = 0) -> Any:
        body = json.loads(req.data or b"{}")
        if body.get("memory_key") == env.key("b") and "dry_run" not in body:
            raise KeyboardInterrupt
        return fake(req, timeout)

    monkeypatch.setattr(_client, "open_request", urlopen)
    with pytest.raises(KeyboardInterrupt):
        imp(env, "--apply")
    captured = capsys.readouterr()
    assert captured.out == ""
    (tag,) = (t for t in env.loom.head(env.key("a"))["tags"] if t.startswith("import-batch:"))
    assert captured.err.splitlines()[-1] == (
        "Undo this import: loom import-native-memory --client claude-code --server-url "
        f"http://x --org o --namespace acme --agent claude-code --undo {tag[13:]} --apply"
    )


@pytest.mark.parametrize("case", ["defaults", "no_org", "named", "profile"])
def test_undo_command_names_where_the_rows_are(
    env: Env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when the printed undo, run from another shell, could resolve another agent,
    org or server than the import wrote to, or sign there with another credential than
    the `--profile` the import was given; or when it names an org for a `--token` that
    names none."""
    token = "t" if case == "no_org" else TOKEN
    argv: tuple[str, ...] = ("--server-url", DEFAULT_BASE_URL, "--token", token)
    if case == "named":
        monkeypatch.setenv("LOOM_AGENT", "my agent")
        argv = ("--server-url", "https://loom.example.com/", "--org", "other", "--token", TOKEN)
    if case == "profile":
        argv = ("--server-url", "https://loom.example.com/", "--profile", "staging")
    args = _args(*argv, "--namespace", NS, "--client", "codex")
    got = inm.undo_command(inm._target(args, token), "imp_0123456789abcdef")
    where = {
        "defaults": "--server-url http://localhost:7777 --org o --namespace acme --agent codex",
        "no_org": "--server-url http://localhost:7777 --namespace acme --agent codex",
        "named": "--server-url https://loom.example.com --org other --namespace acme "
        "--agent 'my agent'",
        "profile": "--server-url https://loom.example.com --profile staging --namespace acme "
        "--agent codex",
    }[case]
    assert got == (
        f"loom import-native-memory --client codex {where} --undo imp_0123456789abcdef --apply"
    )


def test_the_printed_undo_names_its_server_whatever_the_shell_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the undo of an import to the default server names no server: a shell
    that has since signed in to another one would send the undo there."""
    home = empty_home(monkeypatch, tmp_path)
    args = _args("--server-url", DEFAULT_BASE_URL, "--namespace", NS, "--client", "codex")
    undo = inm.undo_command(inm._target(args, TOKEN), "imp_0123456789abcdef")
    sign_in(home, default=("https://other.example", "T1"))
    later = _args(*shlex.split(undo)[2:], "--token", TOKEN)
    _client.connect(later)
    assert later.server_url == DEFAULT_BASE_URL


def test_the_printed_undo_names_its_server_without_a_credential(env: Env) -> None:
    """Fails when the undo prints the `user:password@` of the server the import wrote to,
    or names another server than that one."""
    address = "https://ci:s3cret@staging.example"
    args = _args("--server-url", address, "--namespace", NS, "--client", "codex")
    undo = inm.undo_command(inm._target(args, TOKEN), "imp_0123456789abcdef")
    assert "s3cret" not in undo
    assert _args(*shlex.split(undo)[2:]).server_url == "https://staging.example"


def test_the_printed_undo_joins_a_value_that_begins_with_a_dash_to_its_option(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace or an agent that begins with `-`, read from the
    environment, is printed as a word of its own, which the parser of the undo reads as
    an option."""
    monkeypatch.setenv("LOOM_AGENT", "-agent")
    args = _args("--server-url", DEFAULT_BASE_URL, "--namespace=-team", "--client", "codex")
    undo = inm.undo_command(inm._target(args, TOKEN), "imp_0123456789abcdef")
    words = shlex.split(undo)
    assert "--namespace=-team" in words and "--agent=-agent" in words
    again = _args(*words[2:])
    assert (again.namespace, again.undo) == ("-team", "imp_0123456789abcdef")


@pytest.mark.parametrize("case", ["token", "env", "project_scope", "project_named", "flag"])
def test_default_namespace_is_where_the_hooks_write(
    env: Env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when the import writes the notes to another namespace than the one the
    plugin hooks write to and recall from in the project (`scopeFor`)."""
    if case == "env":
        monkeypatch.setenv("LOOM_NAMESPACE", "team")
    if case in ("project_scope", "project_named", "flag"):
        monkeypatch.setenv("LOOM_NAMESPACE", "team")
        monkeypatch.setenv("LOOM_PROJECT_SCOPE", "namespace")
    if case == "project_named":
        monkeypatch.setenv("LOOM_PROJECT_NAME", "Acme Server")
    flag = ("--namespace", "chosen") if case == "flag" else ()
    argv = ("--server-url", "http://x", "--token", TOKEN, "--client", "claude-code", *flag)
    args = _args(*argv, "--project", str(env.project))
    want = {
        "token": NS,
        "env": "team",
        "project_scope": "acme",
        "project_named": "Acme Server",
        "flag": "chosen",
    }[case]
    assert inm._target(args, TOKEN).namespace == want


def _git_repo(main: Path, *trees: Path) -> None:
    main.mkdir(parents=True)
    for argv in (
        ["init", "-q"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x"],
        *(["worktree", "add", "-q", str(tree)] for tree in trees),
    ):
        subprocess.run(["git", *argv], cwd=main, check=True, capture_output=True)


def test_every_checkout_keys_notes_as_its_main_checkout(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when two checkouts of one project key its notes apart (each import would then
    write them again and list the other's as removed), or when a second clone of the same
    repository, another project of the same name, or another person's checkout at the same
    path keys its own notes as this one's (each import would then rewrite the other's
    notes), or when the tag stops being the checkout's own name or `LOOM_PROJECT_NAME`
    without a remote."""
    monkeypatch.delenv("LOOM_PROJECT_NAME", raising=False)
    monkeypatch.setenv("LOOM_REPO_REMOTE", "git@github.com:acme/server.git")
    main, tree = tmp_path / "work" / "acme", tmp_path / "work" / "feature-x"
    clone = tmp_path / "other" / "acme"
    _git_repo(main, tree)
    _git_repo(clone)
    digest = sha256_text(f"{ME}\0{os.path.realpath(main)}")[:8]
    scope = f"acme-{digest}"
    assert inm.project_scope(main, ME)[0] == inm.project_scope(tree, ME)[0] == scope
    assert inm.project_scope(clone, ME)[0] not in (scope, "")
    assert inm.project_scope(main, "bob@example.com")[0] not in (scope, "")
    monkeypatch.delenv("LOOM_REPO_REMOTE")
    assert inm.project_scope(tree, ME) == (scope, "project:feature-x")
    # The override names the tag only; the key scope stays the main checkout's.
    monkeypatch.setenv("LOOM_PROJECT_NAME", "Acme Server")
    assert inm.project_scope(tree, ME) == (scope, "project:Acme Server")
    assert inm.checkouts(main) == inm.checkouts(tree) == (main.resolve(), tree.resolve())
    # Codex keeps one MEMORY.md for every project: each checkout reads the task groups of
    # all of them, numbered alike.
    (env.home / ".codex" / "memories").mkdir(parents=True)
    (env.home / ".codex" / "config.toml").write_text("[features]\nmemories = true\n")
    (env.home / ".codex" / "memories" / "MEMORY.md").write_text(
        "".join(
            f"# Task Group: build\napplies_to: cwd={where}\n\n## General tips\n{tip}\n\n"
            for where, tip in ((main, "make lint"), (tree, "make test"), (clone, "clone"))
        )
    )
    assert run("--client", "codex", "--project", str(main), "--apply") == 0
    stem = f"native/codex/{scope}/MEMORY"
    assert env.loom.live() == {
        f"{stem}#build/general-tips": "make lint",
        f"{stem}#build-2/general-tips": "make test",
    }
    capsys.readouterr()
    assert run("--client", "codex", "--project", str(tree)) == 0
    assert "Total: 2 unchanged.\n" in out_of(capsys)


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_another_person_keys_their_own_notes(
    env: Env, capsys: pytest.CaptureFixture[str], client: str
) -> None:
    """Fails when two people import into one namespace under the same keys: their notes
    folders at one path (every dev container checkout sits at /workspaces/<repo>), or
    their Codex summaries of all projects. Each import would then rewrite the other's
    notes as changed and list the other's as removed."""
    if client == "codex":
        env.codex.mkdir(parents=True)
        (env.home / ".codex" / "config.toml").write_text("[features]\nmemories = true\n")

    def write(text: str) -> None:
        if client == "codex":
            (env.codex / "memory_summary.md").write_text(f"v1\n## General Tips\n{text}\n")
        else:
            note(env.folder, "build.md", text)

    write("run make lint")
    assert imp(env, "--apply", client=client) == 0
    write("run make test")
    bob = _jwt({"sub": "bob@example.com", "org": "o", "namespaces": [NS]})
    capsys.readouterr()
    assert imp(env, "--apply", "--token", bob, client=client) == 0
    out = out_of(capsys)
    assert "Total: 1 new.\n" in out and "removed" not in out
    assert sorted(env.loom.live().values()) == ["run make lint", "run make test"]


def test_undo_removes_exactly_the_batch(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    assert imp(env, "--apply") == 0
    first = batch_of(out_of(capsys))
    note(env.folder, "b.md", "two")
    assert imp(env, "--apply") == 0
    second = batch_of(out_of(capsys))
    env.loom.put("team/other", "not ours", [f"import-batch:{first}"])
    assert undo(first) == 0
    out = out_of(capsys)
    assert f"  removed    {env.key('a')}" in out
    assert f"Undo of {first}: 1 removed, 0 withdrawn, 0 restored, 0 kept." in out
    assert out.rstrip().splitlines()[-1].startswith("With --apply, Loom then refuses the")
    assert env.loom.posted("memory.delete_version") == []
    assert undo(first, "--apply") == 0
    out = out_of(capsys)
    assert env.loom.live() == {env.key("b"): "two", "team/other": "not ours"}
    assert out.rstrip().splitlines()[-1] == (
        "Loom now refuses the removed text: a later import lists these notes as deleted, and "
        "with --include-deleted writes one again once its text no longer holds what was "
        "removed."
    )
    assert undo(second, "--apply") == 0
    assert env.loom.live() == {"team/other": "not ours"}


def test_undo_lists_proposed_and_duplicate_rows(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.loom.put(env.key("a"), "one", ["import-batch:imp_0123456789abcdef"], status="duplicate")
    assert undo("imp_0123456789abcdef", "--apply") == 0
    (body,) = env.loom.posted("memory.list")
    assert body["include_proposed"] and body["include_duplicates"] and body["include_superseded"]
    assert body["tags"] == ["import-batch:imp_0123456789abcdef"]
    assert body["prefix"] == "native/claude-code/"
    assert env.loom.live() == {}


def test_undo_restores_prior_version(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    path = note(env.folder, "a.md", "first")
    assert imp(env, "--apply") == 0
    first = batch_of(out_of(capsys))
    path.write_text("---\ntype: project\n---\nsecond\n")
    assert imp(env, "--apply") == 0
    second = batch_of(out_of(capsys))
    head = env.loom.head(env.key("a"))
    writes = len(env.loom.writes())
    assert undo(second) == 0
    assert f"  restored   {env.key('a')} (version 1)" in out_of(capsys)
    assert env.loom.posted("memory.set")[-1]["dry_run"] is True
    assert len(env.loom.writes()) == writes
    assert env.loom.live() == {env.key("a"): "second"}
    assert undo(second, "--apply") == 0
    out = out_of(capsys)
    assert f"  restored   {env.key('a')} (version 1)" in out
    restore = env.loom.writes()[-1]
    assert restore["value"] == "first" and restore["if_match_sha256"] == head["content_sha256"]
    assert restore["tags"] == env.loom.heads[env.key("a")][2]["tags"]
    assert f"import-batch:{first}" in restore["tags"]
    assert env.loom.live() == {env.key("a"): "first"}
    assert "refuses" not in out


def test_undo_reads_history_past_its_first_page(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import's version that is the last row of a history page reads as the
    key's first, so the undo deletes the key instead of giving back the value it replaced."""
    env.loom.put(env.key("a"), "first", [])
    note(env.folder, "a.md", "second")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    for _ in range(inm._UNDO_HISTORY - 1):  # pins and checks keep the text and the tags
        env.loom.put(env.key("a"), "second", env.loom.head(env.key("a"))["tags"])
    assert undo(batch, "--apply") == 0
    assert f"  restored   {env.key('a')} (version 1)" in out_of(capsys)
    assert env.loom.live() == {env.key("a"): "first"}
    pages = env.loom.posted("memory.history")
    assert [p.get("cursor") for p in pages] == [None, str(inm._UNDO_HISTORY)]


def test_undo_never_restores_a_redacted_version(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the redaction marker history serves for a redacted version is written
    back as the key's value."""
    env.loom.put(env.key("a"), "[REDACTED]", [], redacted_at="2026-01-01T00:00:00Z")
    note(env.folder, "a.md", "second")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    assert undo(batch, "--apply") == 0
    assert f"  removed    {env.key('a')}\n" in out_of(capsys)
    assert all(w["value"] != "[REDACTED]" for w in env.loom.writes())
    assert env.loom.live() == {}


@pytest.mark.parametrize("readable", [True, False])
def test_undo_of_a_revision_whose_earlier_text_another_row_holds(
    env: Env, capsys: pytest.CaptureFixture[str], readable: bool
) -> None:
    """Fails when the undo deletes a revised key, without saying so, after Loom merged the
    restore of its earlier text into another row: a key whose earlier text only a row
    outside the read scope holds is kept, and a deleted one names the key holding it. The
    dry run asks Loom the same question with `dry_run`, so it lists what `--apply` does."""
    path = note(env.folder, "a.md", "first")
    assert imp(env, "--apply") == 0
    out_of(capsys)
    path.write_text("---\ntype: project\n---\nsecond\n")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    env.loom.put("team/first", "first", [])
    # The server names no id or key of a merge target outside the caller's read scope.
    named = {"memory_id": "m-first", "merged_into_key": "team/first"} if readable else {}
    merge = {"noop": True, "conflict_verdict": "merge", "version": 0, **named}
    env.loom.scripted[("memory.set", env.key("a"))] = [
        (200, {**merge, "dry_run": True}),
        (200, merge),
    ]
    if readable:
        line = f"  removed    {env.key('a')} — its earlier text is held under team/first\n"
        total = f"Undo of {batch}: 1 removed, 0 withdrawn, 0 restored, 0 kept."
    else:
        line = f"  kept       {env.key('a')} — its earlier text is {inm.OUT_OF_SCOPE}\n"
        total = f"Undo of {batch}: 0 removed, 0 withdrawn, 0 restored, 1 kept."
    for argv in ((), ("--apply",)):
        sent = len(env.loom.requests)
        assert undo(batch, *argv) == 0
        out = out_of(capsys)
        assert line in out and total in out
        restore = env.loom.posted("memory.set")[-1]
        assert (restore["memory_key"], restore["value"]) == (env.key("a"), "first")
        assert restore["dry_run"] == (not argv)
        if not argv:
            assert [op for op, _ in env.loom.requests[sent:]] == [
                "memory.list",
                "memory.history",
                "memory.set",
            ]
    if readable:
        assert env.loom.live() == {"team/first": "first"}
    else:
        assert env.loom.posted("memory.delete_version") == []
        assert env.loom.live() == {env.key("a"): "second", "team/first": "first"}


@pytest.mark.parametrize(("revised", "moved"), [("a", "b"), ("b", "a")])
def test_undo_keeps_a_revision_whose_earlier_text_the_import_also_wrote(
    env: Env, capsys: pytest.CaptureFixture[str], revised: str, moved: str
) -> None:
    """Fails when the undo deletes a revised key whose earlier text the same import wrote
    under another key: undoing that key takes the text away, so a note moved to a new file
    while its old file got new text lost both texts. In either key order the revised key
    keeps the import's text; the other key's undo comes first in one, and Loom then refuses
    the earlier text it removed."""
    old = note(env.folder, f"{revised}.md", "first")
    assert imp(env, "--apply") == 0
    out_of(capsys)
    old.write_text("---\ntype: project\n---\nsecond\n")
    note(env.folder, f"{moved}.md", "first")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    merge = {
        "noop": True,
        "conflict_verdict": "merge",
        "version": 0,
        "memory_id": "m-moved",
        "merged_into_key": env.key(moved),
    }
    # The dry run, and an --apply that reaches the revised key while the moved one holds
    # its earlier text, merge into that key.
    answers = [(200, {**merge, "dry_run": True})] + ([(200, merge)] if revised < moved else [])
    env.loom.scripted[("memory.set", env.key(revised))] = answers
    held = f"its earlier text is what this import wrote under {env.key(moved)}"
    total = f"Undo of {batch}: 1 removed, 0 withdrawn, 0 restored, 1 kept."
    assert undo(batch) == 0
    out = out_of(capsys)
    assert f"  kept       {env.key(revised)} — {held}\n" in out
    assert f"  removed    {env.key(moved)}\n" in out and total in out
    assert undo(batch, "--apply") == 0
    out = out_of(capsys)
    refused = "its earlier text was deleted in Loom, which refuses it"
    assert f"  kept       {env.key(revised)} — {held if revised < moved else refused}\n" in out
    assert f"  removed    {env.key(moved)}\n" in out and total in out
    assert [b["memory_key"] for b in env.loom.posted("memory.delete_version")] == [env.key(moved)]
    assert env.loom.live() == {env.key(revised): "second"}


@pytest.mark.parametrize("pinned", ["key", "peer"])
def test_undo_keeps_a_revision_a_pin_refuses_to_restore(
    env: Env, capsys: pytest.CaptureFixture[str], pinned: str
) -> None:
    """Fails when the undo dry run lists `restored` for a revised key whose restore Loom
    refuses for a pin, which `--apply` keeps: the key pinned since the import (a pin is a
    version with the same text and tags), or a pinned row close to its earlier text. Both
    runs list the key `kept` with the same detail, and neither deletes it."""
    path = note(env.folder, "a.md", "first")
    assert imp(env, "--apply") == 0
    out_of(capsys)
    path.write_text("---\ntype: project\n---\nsecond\n")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    if pinned == "key":
        env.loom.put(env.key("a"), "second", env.loom.head(env.key("a"))["tags"], pinned=True)
    else:
        why = "verdict=rejected: 'team/first' is pinned and close to this value."
        env.loom.scripted[("memory.set", env.key("a"))] = [
            (200, {"dry_run": True, "conflict_verdict": "rejected", "next": why}),
            (409, {"code": "PINNED_CONFLICT", "message": "write conflicts with a pinned memory"}),
        ]
    line = f"  kept       {env.key('a')} — {inm.PINNED_REFUSAL}\n"
    total = f"Undo of {batch}: 0 removed, 0 withdrawn, 0 restored, 1 kept."
    for argv in ((), ("--apply",)):
        assert undo(batch, *argv) == 0
        out = out_of(capsys)
        assert line in out and total in out
        assert env.loom.posted("memory.set")[-1]["dry_run"] == (not argv)
    assert env.loom.posted("memory.delete_version") == []
    assert env.loom.live() == {env.key("a"): "second"}


def test_undo_keeps_rows_edited_since(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    note(env.folder, "b.md", "two")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    env.loom.put(env.key("a"), "edited in Loom", env.loom.head(env.key("a"))["tags"])
    # b changes between the undo's read and its delete.
    env.loom.scripted[("memory.delete_version", env.key("b"))] = [
        (200, {"deleted": False, "reason": "version_changed"})
    ]
    assert undo(batch, "--apply") == 0
    out = out_of(capsys)
    assert f"  kept       {env.key('a')} — changed since the import" in out
    assert f"  kept       {env.key('b')} — changed since the import" in out
    assert env.loom.live() == {env.key("a"): "edited in Loom", env.key("b"): "two"}


def test_undo_withdraws_proposals(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.loom.review = True
    note(env.folder, "a.md", "one")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    assert env.loom.head(env.key("a"))["status"] == "proposed"
    assert undo(batch, "--apply") == 0
    out = out_of(capsys)
    assert f"  withdrawn  {env.key('a')} — proposal withdrawn" in out
    assert f"Undo of {batch}: 0 removed, 1 withdrawn, 0 restored, 0 kept." in out
    assert env.loom.live() == {}


def test_reimport_after_undo_needs_include_deleted(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a note whose key was deleted is written without --include-deleted, or
    when Loom's refusal of the deleted text reads as a failure."""
    path = note(env.folder, "a.md", "one")
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    assert undo(batch, "--apply") == 0
    assert out_of(capsys).rstrip().splitlines()[-1].startswith("Loom now refuses")
    env.loom.requests.clear()
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  deleted    {env.key('a')}  (a.md) — deleted in Loom; not imported again "
        "(--include-deleted imports it)"
    ) in out
    assert env.loom.posted("memory.set") == []
    # The same text: Loom refuses what was deleted.
    assert imp(env, "--include-deleted", "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  deleted    {env.key('a')}  (a.md) — its text was deleted in Loom, which refuses "
        "it; not imported again"
    ) in out
    assert "Total: 1 deleted." in out
    assert env.loom.live() == {}
    path.write_text("---\ntype: project\n---\ntwo\n", encoding="utf-8")
    assert imp(env, "--apply") == 0
    assert f"  deleted    {env.key('a')}" in out_of(capsys)
    assert imp(env, "--include-deleted", "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  new        {env.key('a')}  (a.md) — was deleted in Loom; written again because of "
        "--include-deleted"
    ) in out
    assert env.loom.writes()[-1]["if_match_sha256"] == "absent"
    assert env.loom.live() == {env.key("a"): "two"}


def test_text_deleted_under_another_key_is_refused_not_failed(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    note(env.folder, "a.md", "the staging cluster runs three replicas")
    env.loom.refused.append("runs three replicas")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  deleted    {env.key('a')}  (a.md) — its text was deleted in Loom" in out
    assert "Undo this import" not in out


_ADMINS = [
    {"subject": ME, "role": "admin", "status": "active"},
    *({"subject": f"admin{i}@example.com", "role": "admin", "status": "active"} for i in range(4)),
]


@pytest.mark.parametrize(
    "case",
    ["other_admins", "no_other_admin_grant", "readers_failed", "truncated_without_other_admin"],
)
def test_proposals_print_admins_and_keep_on_warning(
    env: Env, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    env.loom.review = True
    note(env.folder, "a.md", "one")
    note(env.folder, "b.md", "two")
    if case == "other_admins":
        env.loom.grants = _ADMINS
    elif case == "no_other_admin_grant":
        env.loom.grants = [{"subject": "bob@example.com", "role": "writer", "status": "active"}]
    elif case == "readers_failed":
        env.loom.grants = None
    else:
        env.loom.grants = [{"subject": ME, "role": "admin", "status": "active"}]
        env.loom.grants_truncated = True
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    want = {
        "other_admins": "admin0@example.com, admin1@example.com, admin2@example.com and 1 "
        "more can accept them in the dashboard under Review queue → Proposals.",
        "no_other_admin_grant": "No one else holds an admin grant on acme: ask an org admin "
        "to review them.",
        "readers_failed": "An admin of acme other than you can accept them in the dashboard "
        "under Review queue → Proposals.",
        "truncated_without_other_admin": "An admin of acme other than you can accept them in "
        "the dashboard under Review queue → Proposals.",
    }[case]
    assert f"2 of these writes wait for review: acme needs a reviewer other than you. {want}" in out
    assert "Keep Claude Code auto memory on until they are accepted." in out
    assert "Now served: 0 of 2 entries in acme." in out


def test_advisory_review_counts_as_a_proposal(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    env.loom.scripted[("memory.set", env.key("a"))] = [
        (200, {"dry_run": True, "conflict_verdict": "new"}),
        (200, {"status": "active", "advisories": ["review_required: a second admin"]}),
    ]
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert "1 of these writes waits for review" in out
    assert "Now served: 0 of 1 entries in acme." in out


# ---- what the run leaves out -------------------------------------------------------------


@pytest.mark.parametrize("case", ["alone", "shared", "shared_with_flag", "public", "not_own"])
def test_personal_skipped_unless_alone_or_flag(
    env: Env, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    note(env.folder, "me.md", "prefers short answers", kind="user")
    note(env.folder, "fact.md", "a project fact")
    if case in ("shared", "shared_with_flag"):
        env.loom.grants = [
            {"subject": ME, "role": "admin", "status": "active"},
            {"subject": "bob@example.com", "role": "writer", "status": "active"},
            {"subject": "carol@example.com", "role": "reader", "status": "revoked"},
        ]
    if case == "public":
        env.loom.namespace["visibility"] = "public"  # type: ignore[index]
    if case == "not_own":
        env.loom.namespace["own"] = False  # type: ignore[index]
    flags = ("--include-personal",) if case == "shared_with_flag" else ()
    assert imp(env, "--apply", *flags) == 0
    out = out_of(capsys)
    written = {b["memory_key"] for b in env.loom.writes()}
    if case in ("alone", "shared_with_flag"):
        assert written == {env.key("me"), env.key("fact")}
    else:
        assert written == {env.key("fact")}
    readers = next(line for line in out.splitlines() if line.startswith("  readers:"))
    if case == "alone":
        assert readers == "  readers: only you can read acme"
    elif case == "shared":
        assert readers == (
            "  readers: 2 people and agents with a grant can read acme; personal notes are skipped"
        )
        assert "me.md — personal note; 2 people and agents with a grant could read it" in out
    elif case == "shared_with_flag":
        assert readers == "  readers: 2 people and agents with a grant can read acme"
    elif case == "not_own":
        assert readers == (
            "  readers: acme is not your own namespace; 0 people and agents with a grant on it; "
            "personal notes are skipped"
        )
        assert "me.md — personal note; acme is not your own namespace" in out
    else:
        assert readers == "  readers: acme is public in o; personal notes are skipped"
        assert "everyone in the org could read it (--include-personal imports it)" in out


@pytest.mark.parametrize("fails", ["namespace.get", "grants.list"])
def test_readers_failure_is_not_alone(
    env: Env, capsys: pytest.CaptureFixture[str], fails: str
) -> None:
    note(env.folder, "me.md", "prefers short answers", kind="user")
    if fails == "namespace.get":
        env.loom.namespace = None
    else:
        env.loom.grants = None
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert env.loom.writes() == []
    why = (
        "HTTP 500 INTERNAL: boom" if fails == "namespace.get" else "HTTP 403 FORBIDDEN: admin only"
    )
    assert f"  readers: unknown ({why}); personal notes are skipped" in out
    assert f"me.md — personal note; who could read it is unknown ({why})" in out


def _span(start: datetime, end: datetime | None) -> tuple[int, int | None]:
    return ms(start), None if end is None else ms(end)


def _codex_on(env: Env) -> None:
    (env.home / ".codex").mkdir(exist_ok=True)
    (env.home / ".codex" / "config.toml").write_text("[features]\nmemories = true\n")
    env.codex.mkdir(parents=True, exist_ok=True)


def _sweep(env: Env, now: datetime) -> None:
    """The plugin's own sweep of its state folder, as it runs at session start."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    lib = (ROOT / "integrations" / "claude-code-plugin" / "lib" / "durable-state.mjs").as_uri()
    script = f"import({json.dumps(lib)}).then(m => m.sweepDurable({{ now: {ms(now)} }}))"
    subprocess.run(
        [node, "-e", script],
        env={**os.environ, "HOME": str(env.home)},
        check=True,
        timeout=60,
    )


_OFF_CASES = [
    "origin_off",
    "unreadable",
    "offhold_of_origin",
    "ledger_off",
    "ledger_off_in_plugin_namespace",
    "ledger_429_then_ok",
    "plugin_namespace_unresolved",
    "no_origin_any_off",
    "codex_off_before",
    "edited_in_other_off_span",
    "edited_on_record_after_off_span",
    "other_client_ignored",
    "other_project_ignored",
    "main_root_absent_counts",
    "main_root_from_git_fallback_counts",
    "custom_dir_counts_all",
    "import_root_unknown_counts_all",
    "origin_in_other_project_counts",
    "offhold_counts",
    "clean_before_off",
    "old_off_span_transcript_gone",
    "codex_old_off_span_transcript_gone",
]


def _off_setup(env: Env, monkeypatch: pytest.MonkeyPatch, case: str) -> str | None:
    """Write case's notes and plugin state; the skip detail the note must get (None: it is
    imported)."""
    t = NOW - timedelta(hours=1)
    before, after = t - timedelta(minutes=10), t + timedelta(minutes=10)
    here, other = str(env.project), str(env.project.parent / "other")

    def began(d: datetime) -> str:
        return f"changed after an off-the-record session began ({d.date().isoformat()})"

    if case.startswith("codex_"):
        _codex_on(env)
        (env.codex / "memory_summary.md").write_text("v1\n## General Tips\nrun make lint\n")
        when = (before if case == "codex_off_before" else t - timedelta(days=100)).timestamp()
        os.utime(env.codex / "memory_summary.md", (when, when))
        start = t - timedelta(days=100, minutes=20) if "old" in case else before
        rec = write_session_record(
            env.home, "S", spans=[_span(start, start + timedelta(minutes=30))], client="codex"
        )
        if "old" in case:
            old = (NOW - timedelta(days=100)).timestamp()
            os.utime(rec, (old, old))
            _sweep(env, NOW)
            assert rec.exists()
        return began(start)
    from_origin = {"origin_off", "unreadable", "offhold_of_origin"}
    from_origin |= {"plugin_namespace_unresolved", *(c for c in _OFF_CASES if "ledger" in c)}
    origin = "O" if case in from_origin else ""
    note(env.folder, "a.md", "a project fact", origin=origin, at=t)
    if case == "origin_off":
        write_session_record(env.home, "O", spans=[_span(before, None)], main_root=here)
        return began(before)
    if case == "unreadable":
        write_session_record(env.home, "O").write_text("{")
        return None  # checked below: the whole run fails closed
    if case == "offhold_of_origin":
        path = offhold_path("O", tmp=env.tmp)
        path.write_text(
            json.dumps({"v": 1, "session": "O", "spans": [], "transcript": "", "at_ms": 1})
        )
        os.chmod(path, 0o600)
        return None
    if case == "ledger_off":
        env.loom.runs[(NS, "O")] = [{"metadata": {"off_record": True, "off_record_spans": 1}}]
        return f"its session: {LEDGER_ONLY}"
    if case == "ledger_off_in_plugin_namespace":
        monkeypatch.setenv("LOOM_NAMESPACE", "coding")
        env.loom.runs[("coding", "O")] = [{"metadata": {"off_record": True, "off_record_spans": 1}}]
        return f"its session: {LEDGER_ONLY}"
    if case == "ledger_429_then_ok":
        env.loom.run_list_429 = 1
        return ""
    if case == "plugin_namespace_unresolved":
        monkeypatch.setattr(LedgerScope, "namespaces", lambda self, project: None)
        return f"its session: {LEDGER_UNNAMED}"
    span = [_span(before, after)]
    if case == "no_origin_any_off":
        write_session_record(env.home, "S", spans=span, main_root=here)
        return began(before)
    if case == "edited_in_other_off_span":
        write_session_record(env.home, "S", spans=[_span(before, after)], main_root=here)
        return began(before)
    if case == "edited_on_record_after_off_span":
        # The note last changed after the span closed: the span began before, so an edit
        # made inside it may still be in the file.
        earlier = before - timedelta(minutes=30)
        write_session_record(env.home, "S", spans=[_span(earlier, before)], main_root=here)
        return began(earlier)
    if case == "other_client_ignored":
        write_session_record(env.home, "S", spans=span, client="codex", main_root=here)
        return ""
    if case == "other_project_ignored":
        write_session_record(env.home, "S", spans=span, main_root=other)
        return ""
    if case == "main_root_absent_counts":
        # A record written before the plugin stamped `main_root`.
        write_session_record(env.home, "S", spans=span)
        return began(before)
    if case == "main_root_from_git_fallback_counts":
        # Started in a subdirectory where git gave no answer: the plugin stamps "".
        write_session_record(env.home, "S", spans=span, main_root="")
        return began(before)
    if case == "custom_dir_counts_all":
        custom = env.home / "notes"
        note(custom, "a.md", "a project fact", at=t)
        (env.home / ".claude").mkdir(exist_ok=True)
        (env.home / ".claude" / "settings.json").write_text(
            json.dumps({"autoMemoryDirectory": str(custom)})
        )
        write_session_record(env.home, "S", spans=span, main_root=other)
        return began(before)
    if case == "import_root_unknown_counts_all":
        monkeypatch.setattr(native_memory, "_git", lambda *a, **k: None)
        (env.project / ".git").mkdir()
        write_session_record(env.home, "S", spans=span, main_root=other)
        return began(before)
    if case == "origin_in_other_project_counts":
        note(env.folder, "a.md", "a project fact", origin="O", at=t)
        write_session_record(env.home, "O", spans=span, main_root=other)
        return began(before)
    if case == "offhold_counts":
        path = offhold_path("S", tmp=env.tmp)
        body = {"v": 1, "session": "S", "spans": [list(span[0])], "transcript": "", "at_ms": 1}
        path.write_text(json.dumps(body))
        os.chmod(path, 0o600)
        return began(before)
    if case == "clean_before_off":
        write_session_record(env.home, "S", spans=[_span(after, None)], main_root=here)
        return ""
    assert case == "old_off_span_transcript_gone"
    old_t = NOW - timedelta(days=100)
    note(env.folder, "a.md", "a project fact", origin="O", at=old_t)
    start = old_t - timedelta(minutes=10)
    rec = write_session_record(
        env.home,
        "S",
        spans=[_span(start, old_t + timedelta(minutes=10))],
        main_root=here,
        transcript=str(env.home / "gone.jsonl"),
    )
    os.utime(rec, (old_t.timestamp(), old_t.timestamp()))
    _sweep(env, NOW)
    assert rec.exists()
    return began(start)


@pytest.mark.parametrize("case", _OFF_CASES)
def test_off_record_entries_skipped(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when a note an off-the-record session may have written is sent, or when a
    session that cannot reach the note's folder skips it."""
    want = _off_setup(env, monkeypatch, case)
    client = "codex" if case.startswith("codex_") else "claude-code"
    assert imp(env, "--apply", client=client) == 0
    out = out_of(capsys)
    if case == "unreadable":
        name = session_record_path("O", home=env.home).name
        assert f"could not tell whether it was written off the record ({name}: not JSON)" in out
        assert env.loom.posted("memory.set") == []
        return
    if case == "offhold_of_origin":
        # An offhold file without spans holds its session off from its start, which no
        # file says, and counts for every folder.
        assert "may have changed during an off-the-record session whose start is unknown" in out
        assert env.loom.posted("memory.set") == []
        return
    if want:
        assert f"— {want} (--include-off-record imports it)" in out, out
        assert env.loom.posted("memory.set") == []
        assert "(1 off the record)" in out
        if case.startswith("old") or case.startswith("codex_old"):
            assert env.loom.posted("run.list") == []
    else:
        assert len(env.loom.writes()) == 1, out
    if case == "ledger_429_then_ok":
        assert len(env.loom.posted("run.list")) == 2
        assert env.slept == [1.0]


def test_include_off_record_imports_and_checks_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    t = NOW - timedelta(hours=1)
    note(env.folder, "a.md", "a project fact", origin="O", at=t)
    write_session_record(env.home, "O", spans=[_span(t - timedelta(minutes=5), None)])
    assert imp(env, "--include-off-record", "--apply") == 0
    assert len(env.loom.writes()) == 1
    assert env.loom.posted("run.list") == []


def test_off_record_skips_are_counted_in_total(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    t = NOW - timedelta(hours=1)
    env.loom.grants = [{"subject": "bob@example.com", "role": "writer", "status": "active"}]
    note(env.folder, "a.md", "one", at=t)
    note(env.folder, "b.md", "two", at=t)
    note(env.folder, "c.md", "three", at=t - timedelta(days=2))
    note(env.folder, "me.md", "mine", kind="user")
    write_session_record(
        env.home, "S", spans=[_span(t - timedelta(minutes=5), None)], main_root=str(env.project)
    )
    assert imp(env) == 0
    assert "Total: 1 new, 3 skipped (2 off the record)." in out_of(capsys)


# ---- calls -------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["probe", "write"])
def test_rate_limited_call_waits_and_resends(
    env: Env, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    note(env.folder, "a.md", "one")
    probe = (200, {"dry_run": True, "conflict_verdict": "new"})
    busy = (429, {"code": "RATE_LIMITED", "retry_after_s": 3})
    write = (200, {"status": "active"})
    env.loom.scripted[("memory.set", env.key("a"))] = (
        [busy, probe, write] if step == "probe" else [probe, busy, write]
    )
    assert imp(env, "--apply") == 0
    assert env.slept == [3.0]
    assert f"  new        {env.key('a')}  (a.md)" in out_of(capsys)


@pytest.mark.parametrize("case", ["server_error", "rate_limited_after_retries", "no_answer"])
def test_probe_error_is_failed(env: Env, capsys: pytest.CaptureFixture[str], case: str) -> None:
    note(env.folder, "a.md", "one")
    key = ("memory.set", env.key("a"))
    if case == "server_error":
        env.loom.scripted[key] = [(500, {"code": "INTERNAL", "message": "boom"})]
        want = "— HTTP 500 INTERNAL: boom"
    elif case == "rate_limited_after_retries":
        env.loom.scripted[key] = [(429, {"code": "RATE_LIMITED", "message": "slow"})] * 7
        want = "— HTTP 429 RATE_LIMITED: slow; run it again later"
    else:
        original = env.loom.urlopen

        def urlopen(req: Any, timeout: float = 0) -> Any:
            if req.full_url.endswith("/memory.set"):
                raise urllib.error.URLError("refused")
            return original(req, timeout)

        _client.open_request = urlopen  # type: ignore[assignment]  # restored by the fixture
        want = "— no answer from Loom: URLError: <urlopen error refused>"
    assert imp(env, "--apply") == 1
    out = out_of(capsys)
    assert f"  failed     {env.key('a')}  (a.md) {want}" in out
    assert env.loom.writes() == []
    if case == "rate_limited_after_retries":
        assert env.slept == [2.0] * 6


@pytest.mark.parametrize(
    ("detail", "want"),
    [
        ({"retry_after_s": 3}, 3.0),
        ({}, 2.0),
        ({"retry_after_s": True}, 2.0),
        ({"retry_after_s": 300}, 30.0),
        ({"retry_after_s": 0.2}, 1.0),
        ("busy", 2.0),
    ],
    ids=["named", "absent", "bool", "over_30", "under_1", "not_an_object"],
)
def test_wait_s(detail: Any, want: float) -> None:
    assert inm.wait_s({"detail": detail}) == want


@pytest.mark.parametrize("case", ["first_run", "re_import"])
def test_merged_entry_is_never_written(
    env: Env, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    note(env.folder, "a.md", "make lint before a push")
    env.loom.put("team/lint", "make lint before a push", [])
    env.loom.probe[env.key("a")] = {"conflict_verdict": "merge", "merged_into_key": "team/lint"}
    if case == "re_import":
        assert imp(env, "--apply") == 0
        capsys.readouterr()
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  in Loom    {env.key('a')}  (a.md) — already held under team/lint; not written" in out
    assert env.loom.writes() == []
    assert env.loom.head("team/lint")["version"] == 1
    assert env.key("a") not in env.loom.heads


def test_merge_on_write_is_not_counted_as_a_write(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    note(env.folder, "a.md", "one")
    env.loom.scripted[("memory.set", env.key("a"))] = [
        (200, {"dry_run": True, "conflict_verdict": "new"}),
        (200, {"noop": True, "conflict_verdict": "merge", "merged_into_key": "team/x"}),
    ]
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert "already held under team/x; not written" in out
    assert "Undo this import" not in out


def test_write_stored_as_a_duplicate_names_its_undo(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run whose every write came back a duplicate reads as one that wrote
    nothing: the rows carry the batch tag, and the undo line is the only place its id shows."""
    note(env.folder, "a.md", "one")
    env.loom.scripted[("memory.set", env.key("a"))] = [
        (200, {"dry_run": True, "conflict_verdict": "new"}),
        (200, {"status": "duplicate", "version": 1, "noop": False}),
    ]
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  in Loom    {env.key('a')}  (a.md) — stored in Loom as a duplicate" in out
    assert "Nothing to write" not in out
    assert "Undo this import: " in out


def test_duplicate_probe_is_not_written(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    env.loom.probe[env.key("a")] = {
        "conflict_verdict": "duplicate",
        "duplicate_of": "m-1",
        "peers": [{"memory_id": "m-1", "memory_key": "team/one"}],
    }
    assert imp(env, "--apply") == 0
    assert "already held under team/one; not written" in out_of(capsys)
    assert env.loom.writes() == []


@pytest.mark.parametrize("case", ["merge_out_of_scope", "duplicate_out_of_scope", "merge_own"])
def test_probe_into_a_row_it_cannot_name(
    env: Env, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """Fails when a note absorbed by a row outside the caller's read scope (which the
    server names by no key or id) reads as unchanged under its own key, as held under
    an empty key, or as served to a caller whose recall cannot return it."""
    note(env.folder, "a.md", "one")
    env.loom.probe[env.key("a")] = {
        "merge_out_of_scope": {"conflict_verdict": "merge", "merged_into_key": "", "memory_id": ""},
        "duplicate_out_of_scope": {"conflict_verdict": "duplicate", "duplicate_of": ""},
        "merge_own": {"conflict_verdict": "merge", "merged_into_key": "", "memory_id": "m-1"},
    }[case]
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    if case == "merge_own":
        assert f"  unchanged  {env.key('a')}  (a.md)\n" in out
        assert "Nothing to write: every entry is already in acme." in out
    else:
        assert (
            f"  in Loom    {env.key('a')}  (a.md) — held by a row outside your read scope, "
            "which your recall does not return; not written"
        ) in out
        assert "Nothing to write.\n" in out
    assert env.loom.writes() == []
    # Beside a note it writes: the count of served notes leaves out the one held out of scope.
    note(env.folder, "b.md", "two")
    assert imp(env, "--apply") == 0
    served = 2 if case == "merge_own" else 1
    assert f"Now served: {served} of 2 entries in acme." in out_of(capsys)


def test_duplicate_row_is_in_loom(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    env.loom.put(env.key("a"), "one", [], status="duplicate")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  in Loom    {env.key('a')}  (a.md) — stored in Loom as a duplicate; not written" in out
    )
    assert env.loom.posted("memory.set") == []


def test_key_holding_a_fact_under_review_is_held(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    note(env.folder, "a.md", "new text")
    env.loom.put(env.key("a"), "accepted text", [])
    env.loom.scripted[("memory.set", env.key("a"))] = [
        (409, {"code": "KEY_HOLDS_FACT", "message": "the key holds an accepted fact"})
    ]
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  held       {env.key('a')}  (a.md) — acme requires independent review and this key "
        "holds an accepted fact; an admin revises it in Loom"
    ) in out
    assert env.loom.writes() == []


def test_rejected_proposal_is_not_reimported(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    env.loom.put(env.key("a"), "one", [], status="rejected")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  rejected   {env.key('a')}  (a.md) — an admin rejected it in review; not imported again"
    ) in out
    assert env.loom.writes() == []
    assert env.loom.posted("memory.history")[0]["limit"] == 1


def test_conflict_409_reported_per_entry(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    env.loom.scripted[("memory.set", env.key("a"))] = [
        (200, {"dry_run": True, "conflict_verdict": "new"}),
        (409, {"code": "PRECONDITION_FAILED", "message": "differs"}),
    ]
    assert imp(env, "--apply") == 1
    assert "changed in Loom during the import; run it again" in out_of(capsys)


def test_superseded_row_is_retired_not_rewritten(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    note(env.folder, "a.md", "one")
    env.loom.put(env.key("a"), "one", [], status="superseded")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert (
        f"  retired    {env.key('a')}  (a.md) — Loom replaced it with a later fact; not "
        "imported again"
    ) in out
    assert env.loom.posted("memory.set") == []


def test_proposed_row_is_pending(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    env.loom.put(env.key("a"), "one", [], status="proposed")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  pending    {env.key('a')}  (a.md) — waiting for review in Loom" in out
    assert "Nothing to write: every entry is already in acme." in out


@pytest.mark.parametrize("days", [1, 30])
def test_deleted_in_loom_is_not_reimported(
    env: Env, capsys: pytest.CaptureFixture[str], days: int
) -> None:
    note(env.folder, "a.md", "one")
    env.loom.namespace["retention_days"] = days  # type: ignore[index]
    env.loom.put(env.key("a"), None, [], sha=sha256_value("one"), tombstoned_at="then")
    assert imp(env, "--apply") == 0
    out = out_of(capsys)
    assert f"  deleted    {env.key('a')}  (a.md)" in out
    assert f"acme sets retention_days {days} (its own window;" in out
    assert env.loom.posted("memory.set") == []


def test_key_gone_with_its_history_is_new(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    note(env.folder, "a.md", "one")
    assert imp(env, "--apply") == 0
    del env.loom.heads[env.key("a")]  # erased: no version is left
    capsys.readouterr()
    assert imp(env, "--apply") == 0
    assert f"  new        {env.key('a')}  (a.md)" in out_of(capsys)
    assert env.loom.writes()[-1]["if_match_sha256"] == "absent"


@pytest.mark.parametrize(
    ("case", "rc", "message"),
    [
        ("done", 0, ""),
        ("no_native_memory", 3, "ERROR: no Claude Code auto memory found for"),
        ("list_failed", 1, "ERROR: HTTP 500"),
        ("entry_failed", 1, ""),
        ("undo_unknown_batch", 3, "ERROR: no rows of import imp_0000000000000000 in acme"),
        ("undo_with_project", 2, "ERROR: --undo takes no --project or --include-* flag"),
        ("undo_bad_batch", 2, "ERROR: --undo takes a batch id like imp_0123456789abcdef"),
        (
            "no_token",
            2,
            "ERROR: not signed in; run `loom login --server http://x`, or pass --token",
        ),
        ("agent", 2, "ERROR:"),
    ],
)
def test_exit_codes(
    env: Env,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    rc: int,
    message: str,
) -> None:
    if case != "no_native_memory":
        note(env.folder, "a.md", "one")
    if case == "list_failed":
        env.loom.scripted[("memory.list", "")] = [(500, {"code": "INTERNAL", "message": "x"})]
    if case == "entry_failed":
        env.loom.scripted[("memory.set", env.key("a"))] = [(500, {"code": "INTERNAL"})]
    base = ("--server-url", "http://x", "--namespace", NS)
    if case == "undo_unknown_batch":
        got = undo("imp_0000000000000000")
    elif case == "undo_with_project":
        got = undo("imp_0000000000000000", "--project", str(env.project))
    elif case == "undo_bad_batch":
        got = undo("batch-1")
    elif case in ("no_token", "agent"):
        if case == "agent":
            monkeypatch.setenv("LOOM_CLIENT_ID", "agent-1")
            monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "w")
        args = _args(*base, "--client", "claude-code", "--project", str(env.project))
        got = int(args.func(args))
    else:
        got = imp(env, "--apply")
    assert got == rc
    if message:
        assert message in capsys.readouterr().err
    if case in ("undo_with_project", "undo_bad_batch", "no_token", "agent"):
        assert env.loom.requests == []


def test_no_codex_memories_with_an_unreadable_config(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    (env.home / ".codex").mkdir()
    (env.home / ".codex" / "config.toml").write_text("[features\n")
    assert imp(env, client="codex") == 3
    assert capsys.readouterr().err == f"ERROR: no Codex memories found for {env.project}\n"


def test_secrets_redacted_before_print_and_write(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    note(env.folder, "a.md", f"the key is {SECRET} and the token {TOKEN}")
    assert imp(env, "--apply") == 0
    captured = capsys.readouterr()
    sent = json.dumps(env.loom.requests)
    assert SECRET not in sent and SECRET not in captured.out + captured.err
    (write,) = env.loom.writes()
    assert "[redacted]" in write["value"]
    assert TOKEN.split(".")[1] not in write["value"]


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_import_writes_no_harness_file(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when an import, a re-import or an undo changes a file under the home folder
    or the temp folder: the notes, the coding agent's settings and the plugin's state are
    only read."""
    note(env.folder, "a.md", "one", at=NOW - timedelta(days=4))
    span = _span(NOW - timedelta(days=3), NOW - timedelta(days=2))
    write_session_record(env.home, "S", spans=[span], main_root=str(env.project))
    (env.home / ".claude" / "settings.json").write_text("{}")
    before = _tree(env.home), _tree(env.tmp)
    assert imp(env, "--apply") == 0
    batch = batch_of(out_of(capsys))
    assert imp(env, "--apply") == 0
    assert undo(batch, "--apply") == 0
    assert (_tree(env.home), _tree(env.tmp)) == before
    assert session_record_path("S", home=env.home).exists()


# ---- the notes of a run's answers ----------------------------------------------------------


def _plain_and_noted(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: Callable[[Loom], int],
) -> tuple[tuple[int, str, str], tuple[int, str, str], list[dict[str, Any]]]:
    """`command` against a fresh stand-in, and again against one whose every 200 answer
    carries `NOTED`'s keys, under one batch id so both print the same standard output:
    each run's (exit code, standard output, standard error), and the answers the second
    stand-in gave."""
    monkeypatch.setattr(inm, "new_batch_id", lambda: "imp_0123456789abcdef")
    runs = []
    for keys in ({}, NOTED):
        loom = Loom()
        loom.noted = keys
        monkeypatch.setattr(_client, "open_request", loom.urlopen)
        rc = command(loom)
        printed = capsys.readouterr()
        runs.append((rc, printed.out, printed.err))
    return runs[0], runs[1], loom.answered


@pytest.mark.parametrize("mode", ["apply", "dry run"])
def test_an_import_ends_with_the_notes_of_its_answers(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    """Fails when an import, or its dry run, whose answers name a field the server did
    not apply and a part it could not read prints its listing and names neither; when a
    call a pool thread sent is not counted (five notes over four threads: every answer
    the stand-in gave is one call); or when the notes change standard output or the exit
    code."""
    for stem in "abcde":
        note(env.folder, f"{stem}.md", f"note {stem}")
    flags = ("--apply",) if mode == "apply" else ()
    plain, noted, answers = _plain_and_noted(monkeypatch, capsys, lambda loom: imp(env, *flags))
    assert plain[0] == 0 and plain[2] == ""
    assert noted[:2] == plain[:2]
    assert len(answers) >= 5 and all("degraded" in answer for answer in answers)
    assert noted[2] == run_notes_of(answers)


def test_an_interrupted_apply_ends_with_its_undo_then_the_notes(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an apply stopped by Ctrl-C drops the notes of the calls answered before
    it, prints them ahead of the undo line, or no longer raises."""
    note(env.folder, "a.md", "one")
    note(env.folder, "b.md", "two")
    env.loom.noted = NOTED
    fake = env.loom.urlopen

    def urlopen(req: Any, timeout: float = 0) -> Any:
        body = json.loads(req.data or b"{}")
        if body.get("memory_key") == env.key("b") and "dry_run" not in body:
            raise KeyboardInterrupt
        return fake(req, timeout)

    monkeypatch.setattr(_client, "open_request", urlopen)
    with pytest.raises(KeyboardInterrupt):
        imp(env, "--apply")
    captured = capsys.readouterr()
    assert captured.out == ""
    err = captured.err.splitlines(keepends=True)
    assert err[-3].startswith("Undo this import: loom import-native-memory ")
    assert "".join(err[-2:]) == run_notes_of(env.loom.answered)


def test_an_undo_ends_with_the_notes_of_its_answers(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--undo` ends with its counts alone while the answers of its reads and
    deletes name a field the server did not apply and a part it could not read, or when
    the notes change standard output or the exit code."""
    note(env.folder, "a.md", "one")
    note(env.folder, "b.md", "two")

    def undo_an_import(loom: Loom) -> int:
        keys, loom.noted = loom.noted, {}
        assert imp(env, "--apply") == 0
        batch = batch_of(out_of(capsys))
        loom.noted = keys
        loom.answered.clear()
        return undo(batch, "--apply")

    plain, noted, answers = _plain_and_noted(monkeypatch, capsys, undo_an_import)
    assert plain[0] == 0 and plain[2] == ""
    assert noted[:2] == plain[:2]
    assert noted[2] == run_notes_of(answers)


def test_a_call_answered_429_then_200_counts_once(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a call that was refused with a 429, waited out and sent again counts
    twice, or its refusal counts at all: the run's calls are the 200 answers given."""
    note(env.folder, "a.md", "one")
    probe = (200, {"dry_run": True, "conflict_verdict": "new"})
    busy = (429, {"code": "RATE_LIMITED", "retry_after_s": 3})

    def busy_once(loom: Loom) -> int:
        loom.scripted[("memory.set", env.key("a"))] = [probe, busy, (200, {"status": "active"})]
        return imp(env, "--apply")

    plain, noted, answers = _plain_and_noted(monkeypatch, capsys, busy_once)
    assert plain[0] == 0 and env.slept == [3.0, 3.0]
    assert noted[:2] == plain[:2]
    assert noted[2] == plain[2] + run_notes_of(answers)
