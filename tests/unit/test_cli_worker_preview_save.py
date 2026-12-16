"""`loom knowledge source worker-preview --save` and `--resource`: the file the preview
writes, what it prints instead of the answer, the paths it refuses before any request,
and the selection the repeated flag builds."""

from __future__ import annotations

import errno
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from server.cli._paths import create_private
from tests.unit.test_cli_knowledge_source_worker import (
    COMMON,
    CONNECTION,
    PROFILE,
    SELECTION,
    Server,
    _run,
)
from tests.unit.test_cli_knowledge_source_worker import posted as posted  # the fixture

PREVIEW = {
    "status": "ok",
    "selected": 2,
    "reader_policy": "owner_only",
    "stores_copy": False,
    "disclosure": "Reads each selected resource when asked and keeps no copy.",
    "fingerprint": "cd" * 32,
    "evidence": "sealed-proof",
    "expires_at": 1893456000,
}
RESOURCES = ["--resource", "doc-1", "--resource", "doc-2"]


def _argv(command: str, *chosen: str) -> list[str]:
    source = ["--name", "wiki", *PROFILE, "--connection-id", CONNECTION, "--mode", "live"]
    return [command, *COMMON, *source, *chosen]


def test_save_writes_a_private_file_and_refuses_an_existing_one(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the saved file is readable by anyone but its owner, holds anything but
    the answer, or when a path that exists, `-` or a missing directory still sends the
    request or replaces the file."""
    posted.answer = PREVIEW
    saved = tmp_path / "preview.json"
    assert _run([*_argv("worker-preview", *RESOURCES), "--save", str(saved)]) == 0
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert json.loads(saved.read_text(encoding="utf-8")) == PREVIEW
    assert len(posted) == 1
    capsys.readouterr()

    link = tmp_path / "link.json"
    link.symlink_to(tmp_path / "nowhere.json")
    refused = {
        str(saved): f"--save: {saved} exists and is not replaced; name a new file",
        str(link): f"--save: {link} exists and is not replaced; name a new file",
        "-": "--save: names a file, not standard output",
        str(tmp_path / "missing" / "p.json"): (
            f"--save: the directory of {tmp_path / 'missing' / 'p.json'} does not exist"
        ),
    }
    posted.answer = {**PREVIEW, "evidence": "newer"}
    for path, line in refused.items():
        assert _run([*_argv("worker-preview", *RESOURCES), "--save", path]) == 2
        out = capsys.readouterr()
        assert out.err.splitlines() == [line] and out.out == ""
    assert len(posted) == 1
    assert json.loads(saved.read_text(encoding="utf-8")) == PREVIEW
    assert not (tmp_path / "nowhere.json").exists() and not (tmp_path / "missing").exists()


def test_save_prints_a_summary_without_the_fingerprint_or_the_evidence(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the summary prints the fingerprint or the evidence, drops a field a
    person decides on, or prints the expiry as a number."""
    posted.answer = PREVIEW
    saved = tmp_path / "preview.json"
    assert _run([*_argv("worker-preview", *RESOURCES), "--save", str(saved)]) == 0
    out = capsys.readouterr()
    assert out.out.splitlines() == [
        "status: ok",
        "selected: 2",
        "reader_policy: owner_only",
        "stores_copy: no",
        "disclosure: Reads each selected resource when asked and keeps no copy.",
        "expires_at: 2030-01-01T00:00:00Z",
        f"saved: {saved}",
    ]
    assert out.err == ""
    assert "cd" * 32 not in out.out and "sealed-proof" not in out.out


@pytest.mark.parametrize("status", ["denied", "unavailable", "timeout", "name_taken"])
def test_a_preview_that_is_not_ok_saves_nothing(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    """Fails when a refused preview leaves a file behind, exits 0, or prints anything but
    its status."""
    posted.answer = {"status": status, "fingerprint": "cd" * 32}
    saved = tmp_path / "preview.json"
    assert _run([*_argv("worker-preview", *RESOURCES), "--save", str(saved)]) == 1
    out = capsys.readouterr()
    assert out.out.splitlines() == [f"status: {status}"]
    assert out.err.splitlines() == [f"knowledge.source.worker_preview → {status}"]
    assert not saved.exists() and list(tmp_path.iterdir()) == []


def test_a_file_that_appeared_meanwhile_is_kept(
    tmp_path: Path,
    posted: Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a file created between the check and the answer is overwritten, or
    when the command then exits 0 or prints the summary of a preview it did not save."""
    saved = tmp_path / "preview.json"
    post = cli.post_op

    def _post_after_another_writer(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        saved.write_text("another writer's", encoding="utf-8")
        return post(*args, **kwargs)

    monkeypatch.setattr(cli, "post_op", _post_after_another_writer)
    posted.answer = PREVIEW
    assert _run([*_argv("worker-preview", *RESOURCES), "--save", str(saved)]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.splitlines() == [f"--save: {saved} was not written (File exists)"]
    assert saved.read_text(encoding="utf-8") == "another writer's"


def test_a_failed_write_leaves_no_file_so_the_same_path_saves_next_time(
    tmp_path: Path,
    posted: Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write that stops after the file was created leaves a partial file
    under the name, which the next run with the same path would refuse as existing."""
    saved = tmp_path / "preview.json"

    def _disk_full(fd: int, *args: Any, **kwargs: Any) -> Any:
        os.write(fd, b"{")
        os.close(fd)
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    posted.answer = PREVIEW
    with monkeypatch.context() as patched:
        patched.setattr(os, "fdopen", _disk_full)
        assert _run([*_argv("worker-preview", *RESOURCES), "--save", str(saved)]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.splitlines() == [
        f"--save: {saved} was not written ({os.strerror(errno.ENOSPC)})"
    ]
    assert list(tmp_path.iterdir()) == []

    assert _run([*_argv("worker-preview", *RESOURCES), "--save", str(saved)]) == 0
    assert json.loads(saved.read_text(encoding="utf-8")) == PREVIEW


def test_create_private_never_replaces_a_file(tmp_path: Path) -> None:
    path = tmp_path / "p.json"
    assert create_private(path, "one") == path
    with pytest.raises(FileExistsError):
        create_private(path, "two")
    assert path.read_text(encoding="utf-8") == "one"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("command", ["worker-preview", "worker-register"])
def test_resource_flags_build_the_selection(tmp_path: Path, posted: Server, command: str) -> None:
    """Fails when `--resource` sends anything but one resource identity a flag, in the
    order given."""
    argv = _argv(command, "--resource", "doc-2", "--resource", "doc-1")
    if command == "worker-register":
        preview = tmp_path / "preview.json"
        preview.write_text(json.dumps(PREVIEW), encoding="utf-8")
        argv += ["--preview-file", str(preview)]
    assert _run(argv) == 0
    assert posted[0]["body"]["selection"] == [
        {"type": "resource", "id": "doc-2"},
        {"type": "resource", "id": "doc-1"},
    ]


@pytest.mark.parametrize("command", ["worker-preview", "worker-register"])
@pytest.mark.parametrize("chosen", ["both", "neither"])
def test_resource_and_selection_file_together_are_refused(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str], command: str, chosen: str
) -> None:
    """Fails when a selection given twice, or not at all, reaches the server."""
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps(SELECTION), encoding="utf-8")
    flags = ["--resource", "doc-1", "--selection-file", str(selection)] if chosen == "both" else []
    argv = _argv(command, *flags)
    if command == "worker-register":
        argv += ["--preview-file", str(tmp_path / "p.json")]
    with pytest.raises(SystemExit) as refused:
        _run(argv)
    assert refused.value.code == 2 and posted == []
    assert "--resource" in capsys.readouterr().err


def test_a_saved_preview_registers(
    tmp_path: Path, posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the file `--save` writes is not one `--preview-file` reads: the
    registration must send that preview's fingerprint and evidence with the same
    selection, and no shell redirect carries the answer between the two commands."""
    posted.answer = PREVIEW
    saved = tmp_path / "preview.json"
    assert _run([*_argv("worker-preview", *RESOURCES), "--save", str(saved)]) == 0
    posted.answer = {"status": "ok", "source_id": "3b0c9e1a-7d2f-4a6b-8c5d-9e0f1a2b3c4d"}
    assert _run([*_argv("worker-register", *RESOURCES), "--preview-file", str(saved)]) == 0
    preview, register = posted
    assert preview["op"] == "knowledge.source.worker_preview"
    assert register["op"] == "knowledge.source.worker_register"
    assert register["body"] == {
        **preview["body"],
        "fingerprint": PREVIEW["fingerprint"],
        "evidence": PREVIEW["evidence"],
    }
    assert register["body"]["selection"] == SELECTION
    registered = capsys.readouterr().out.split(f"saved: {saved}\n")[1]
    assert json.loads(registered) == posted.answer
