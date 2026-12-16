"""The Python SDK's skill folder reader and `loom skill check`.

`read_folder` decides what leaves the machine: it must never follow a link out of the
folder, send a dot path, or send bytes that are not UTF-8 in place of a file. The
command is run against the registered `skill.check` handler, so what it prints and how
it exits are checked on the server's own rules.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_skill
from loom.skills import FolderError, read_folder

from server.identity.api.models_skills import SkillCheckInput
from server.identity.app.skills import handle_skill_check

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "skill_manifest.json").read_text("utf-8"))
SKILL = (
    "---\nname: deploy-notes\ndescription: Use when deploying.\n---\n\nSave with `memory.set`.\n"
)


def _folder(tmp_path: Path, files: dict[str, str], name: str = "deploy-notes") -> Path:
    root = tmp_path / name
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


# ---------------------------------------------------------------- the reader


def test_the_reader_returns_the_fixtures_files_in_manifest_order(tmp_path: Path) -> None:
    root = _folder(tmp_path, {f["path"]: f["text"] for f in reversed(FIXTURE["files"])})
    files = read_folder(root)
    assert list(files) == FIXTURE["files"] and files.left_out == []
    # What it read hashes to the fixture's hash by the documented construction.
    manifest = "".join(
        f"{hashlib.sha256(f['text'].encode()).hexdigest()}  {f['path']}\n" for f in files
    )
    assert hashlib.sha256(manifest.encode()).hexdigest() == FIXTURE["content_sha256"]


def test_dot_paths_and_archive_folders_are_left_out_and_listed(tmp_path: Path) -> None:
    root = _folder(
        tmp_path,
        {
            "SKILL.md": SKILL,
            ".env": "TOKEN=not-sent",
            ".git/config": "[core]",
            "references/.DS_Store": "x",
            "references/steps.md": "1.\n",
            "__MACOSX/._SKILL.md": "x",
            "references/__MACOSX/x.md": "x",
        },
    )
    files = read_folder(root)
    assert [f["path"] for f in files] == ["SKILL.md", "references/steps.md"]
    assert files.left_out == [
        ".env",
        ".git/",
        "__MACOSX/",
        "references/.DS_Store",
        "references/__MACOSX/",
    ]
    assert "not-sent" not in json.dumps(files)


def test_a_file_named_like_the_archive_folder_is_read(tmp_path: Path) -> None:
    files = read_folder(_folder(tmp_path, {"SKILL.md": SKILL, "docs/__MACOSX": "kept"}))
    assert [f["path"] for f in files] == ["SKILL.md", "docs/__MACOSX"]


def test_a_link_is_never_followed(tmp_path: Path) -> None:
    secret = tmp_path / "outside.md"
    secret.write_text("outside the folder")
    root = _folder(tmp_path, {"SKILL.md": SKILL})
    (root / "notes.md").symlink_to(secret)
    with pytest.raises(FolderError, match=r"^notes\.md: a link"):
        read_folder(root)
    (root / "notes.md").unlink()
    # A link to a file inside the folder, and a linked folder, are refused the same way.
    (root / "copy.md").symlink_to(root / "SKILL.md")
    with pytest.raises(FolderError, match=r"^copy\.md: a link"):
        read_folder(root)
    (root / "copy.md").unlink()
    (tmp_path / "elsewhere").mkdir()
    (root / "references").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(FolderError, match=r"^references: a link"):
        read_folder(root)


@pytest.mark.parametrize(
    ("target", "refusal"),
    [
        ("outside.md", "resolves outside the folder"),
        ("deploy-notes/SKILL.md", "cannot be opened without following a link"),
    ],
)
def test_a_link_swapped_in_after_the_listing_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, refusal: str
) -> None:
    """The listing's answer may be stale by the time a file is opened: a path that then
    leaves the folder is refused, and the open itself follows no link."""
    (tmp_path / "outside.md").write_text("outside the folder")
    root = _folder(tmp_path, {"SKILL.md": SKILL, "notes.md": "x"})
    from loom import skills

    real = skills._read

    def swap_then_read(full: Path, rel: str, base: Path) -> str:
        if rel == "notes.md":
            full.unlink()
            full.symlink_to(tmp_path / target)
        return real(full, rel, base)

    monkeypatch.setattr(skills, "_read", swap_then_read)
    with pytest.raises(FolderError, match=rf"^notes\.md: {refusal}$"):
        read_folder(root)


def test_bytes_that_are_not_utf8_stop_the_read_and_name_the_path(tmp_path: Path) -> None:
    root = _folder(tmp_path, {"SKILL.md": SKILL})
    (root / "references").mkdir()
    (root / "references" / "logo.md").write_bytes(b"\xff\xfe\x00binary")
    with pytest.raises(FolderError, match=r"^references/logo\.md: not UTF-8 text$"):
        read_folder(root)


def test_a_file_that_is_not_regular_is_refused(tmp_path: Path) -> None:
    root = _folder(tmp_path, {"SKILL.md": SKILL})
    os.mkfifo(root / "pipe.md")
    with pytest.raises(FolderError, match=r"^pipe\.md: not a regular file$"):
        read_folder(root)


def test_the_reader_opens_a_file_on_a_platform_without_the_unix_open_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where `os` has no `O_NONBLOCK` the read still opens the file, and where it has
    `O_BINARY` the open asks for the file's bytes, not text-mode ones."""
    root = _folder(tmp_path, {"SKILL.md": SKILL, "references/steps.md": "1.\n"})
    binary, flags, real_open = 1 << 30, [], os.open

    def open_binary(path: Any, asked: int, *args: Any, **kwargs: Any) -> int:
        flags.append(asked)
        return real_open(path, asked & ~binary, *args, **kwargs)

    with monkeypatch.context() as m:
        m.delattr(os, "O_NONBLOCK")
        m.setattr(os, "O_BINARY", binary, raising=False)
        m.setattr(os, "open", open_binary)
        files = read_folder(root)
    assert [f["text"] for f in files] == [SKILL, "1.\n"]
    assert len(flags) == 2 and all(asked & binary for asked in flags)


def test_a_path_that_is_no_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FolderError, match="not a folder"):
        read_folder(tmp_path / "missing")
    file = tmp_path / "SKILL.md"
    file.write_text(SKILL)
    with pytest.raises(FolderError, match="not a folder"):
        read_folder(file)


# ---------------------------------------------------------------- the command


class _Server:
    """A deployment that serves `ops.capabilities` and the registered `skill.check`."""

    def __init__(self, *, serves: bool = True, build: str = "abc1234") -> None:
        self.serves = serves
        self.build = build
        self.checks: list[dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/v1/ops.capabilities":
            ops = [{"name": "skill.check", "required_role": "VIEWER"}] if self.serves else []
            return httpx.Response(
                200, json={"build_commit": self.build, "schema_version": "1", "ops": ops}
            )
        assert request.url.path == "/v1/skill.check", request.url.path
        self.checks.append(body)
        answer = await handle_skill_check(SkillCheckInput(**body))
        return httpx.Response(200, json=answer.model_dump())


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    wire = _Server()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


def test_a_folder_that_passes_exits_0_and_prints_the_hash(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _folder(tmp_path, {"SKILL.md": SKILL, "references/steps.md": "1.\n", ".env": "x"})
    assert cli.main(["skill", "check", str(root), "--namespace", "team"]) == 0
    out = capsys.readouterr().out
    (sent,) = server.checks
    assert (sent["org"], sent["namespace"]) == ("dev", "team")
    assert [f["path"] for f in sent["files"]] == ["SKILL.md", "references/steps.md"]
    assert "left out   .env" in out
    assert "memory.set" in out and "writer" in out and "mcp=tool" in out and "SKILL.md:6" in out
    assert "content_sha256  " in out and "ok: the package rules pass (2 files" in out
    assert "does not say the text is safe" in out and "refused" not in out


def test_a_refused_folder_exits_1_and_prints_every_refusal(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _folder(
        tmp_path,
        {"SKILL.md": SKILL + "!`date`\n`memory.gone` `loom_gone`\n", "scripts/run.sh": "x"},
    )
    assert cli.main(["skill", "check", str(root)]) == 1
    out = capsys.readouterr().out
    assert "refused    shell_form" in out and "SKILL.md line 7" in out
    # A message that names its file by path is not followed by the path again.
    assert "refused    file_type" in out and out.count("scripts/run.sh") == 1
    # An unknown name is worded by the build that does not hold it, and refuses nothing.
    assert "memory.gone" in out and out.count("not held by build abc1234") == 2
    assert "refused: 2 rules broken" in out


def test_a_folder_that_cannot_be_read_exits_2_and_sends_nothing(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _folder(tmp_path, {"SKILL.md": SKILL})
    (root / "logo.md").write_bytes(b"\xff\xfe")
    assert cli.main(["skill", "check", str(root)]) == 2
    err = capsys.readouterr().err
    assert "logo.md: not UTF-8 text; nothing was sent" in err
    assert cli.main(["skill", "check", str(tmp_path / "missing")]) == 2
    assert server.checks == []


def test_a_file_name_cannot_carry_terminal_escapes_into_the_report(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hide = "\x1b[8m"
    root = _folder(tmp_path, {"SKILL.md": SKILL, f".{hide}": "x"})
    assert cli.main(["skill", "check", str(root)]) == 0
    out = capsys.readouterr().out
    assert "left out   .\\x1b[8m\n" in out and "\x1b" not in out
    assert "ok: the package rules pass" in out
    # A name that is sent: the server's messages name its place in the request, and each
    # line of the report that carries one ends with the path. The file names no operation,
    # so no other line holds the path.
    (root / f"notes{hide}.md").write_text("line one\nline two\x00\n")
    assert cli.main(["skill", "check", str(root)]) == 1
    out = capsys.readouterr().out
    invalid, control = (line for line in out.splitlines() if line.startswith("refused    "))
    assert invalid.startswith("refused    path_invalid") and "file 2 of the request:" in invalid
    assert control.startswith("refused    content_control")
    assert "file 2 of the request line 2:" in control
    assert invalid.endswith("  notes\\x1b[8m.md") and control.endswith("  notes\\x1b[8m.md")
    assert out.count("notes\\x1b[8m.md") == 2 and "\x1b" not in out
    # A folder that cannot be read names the path the same way.
    (root / f"logo{hide}.md").write_bytes(b"\xff\xfe")
    assert cli.main(["skill", "check", str(root)]) == 2
    err = capsys.readouterr().err
    assert "logo\\x1b[8m.md: not UTF-8 text; nothing was sent" in err and "\x1b" not in err


def test_a_server_without_the_op_exits_2_and_says_so(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.serves = False
    root = _folder(tmp_path, {"SKILL.md": SKILL})
    assert cli.main(["skill", "check", str(root)]) == 2
    assert "this server does not serve skill.check" in capsys.readouterr().err
    assert server.checks == []


def test_json_prints_the_answer_plus_the_local_findings(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _folder(tmp_path, {"SKILL.md": SKILL, ".env": "x"}, name="another-name")
    assert cli.main(["skill", "check", str(root), "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    (sent,) = server.checks
    assert printed["ok"] is True and printed["name"] == "deploy-notes"
    assert [f["code"] for f in printed["findings"]] == ["left_out", "folder_name_differs"]
    assert printed["findings"][0]["path"] == ".env"
    assert [e["name"] for e in printed["operations"]] == ["memory.set"]
    assert set(printed) == {
        "ok",
        "refusals",
        "findings",
        "name",
        "description",
        "listing_line",
        "content_sha256",
        "bytes",
        "file_count",
        "operations",
        "draft",
        "evidence",
    }
    assert sent["files"] == [{"path": "SKILL.md", "text": SKILL}]


def test_the_folder_name_finding_needs_a_loaded_name(tmp_path: Path) -> None:
    files = read_folder(_folder(tmp_path, {"SKILL.md": "no frontmatter"}, name="x"))
    assert cli_skill.local_findings(tmp_path / "x", files, {"name": ""}) == []
    assert cli_skill.local_findings(tmp_path / "x", files, {"name": "x"}) == []
    (finding,) = cli_skill.local_findings(tmp_path / "x", files, {"name": "y"})
    assert finding["code"] == "folder_name_differs"
    # Its message names its file as a server message does, so the report prints it once.
    report = cli_skill.render({"ok": True}, [finding], "abc1234")
    assert report.count("SKILL.md") == 1 and "SKILL.md: the folder's name" in report


def test_the_command_is_listed_and_its_help_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.cli.login import SDK_COMMANDS

    assert "skill" in cli.COMMANDS and set(SDK_COMMANDS) == set(cli.COMMANDS)
    with pytest.raises(SystemExit) as asked:
        cli.main(["skill", "check", "--help"])
    assert asked.value.code == 0
    shown = capsys.readouterr().out
    assert "does not say the text is safe" in shown and "Exit 0" in shown
    with pytest.raises(SystemExit) as refused:
        cli.main(["skill"])
    assert refused.value.code == 2
    assert server.checks == []
