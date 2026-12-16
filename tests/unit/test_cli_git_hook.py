"""`loom git-hook` (the Python SDK's command): the opt-in `prepare-commit-msg` block that
writes `Loom-Run: $LOOM_RUN_ID` into a commit message, run by a real git in `tmp_path`.

These tests fail when a commit gets a second or a forged trailer, or one that is not at
the end of its message, when a message git prepares for a merge or a squash, an empty
message, a message a person's editor opens on, or a commit a rebase replays gets one,
when a reused message, a message of `#` lines git keeps, a message under the user's
`trailer.*` settings, or a cherry-pick or revert that stopped gets none, when the block
fails a commit or never runs because it sits after another hook's `exec`, when install
rewrites a hook it cannot own (not a shell script, a link) or uninstall leaves another
hook changed, when the hook goes anywhere but where git runs it (core.hooksPath, the
directory a linked worktree shares), when install or uninstall is silent about a hooks
directory other repositories share or calls one only this repository uses shared, when
install is silent about a hook a commit can carry or a hook git skips, or when a refusal
names a temporary file or a bare `.` or omits git's reason or a link's target.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from loom import cli, cli_git_hook
from loom.cli_git_hook import BEGIN, BLOCK, END, HOOK

from server import cli as server_cli
from server.cli.login import SDK_COMMANDS

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

RUN = "cc-1234"
TRAILER = f"Loom-Run: {RUN}"
MANAGED = "core.hooksPath is {hooks}: a tool that manages that directory may overwrite this block"
CARRIED = ": committing it adds the block for everyone who uses that directory"
SHARED = (
    "every repository that uses that directory runs this block, and a tool that manages it "
    "may overwrite the block"
)
REMOVED = "every repository that uses that directory no longer adds the trailer"
WITH_SETTING = (
    "only commits made with that setting run this block, in any repository, and a tool that "
    "manages that directory may overwrite the block"
)
REMOVED_WITH_SETTING = "commits made with that setting no longer add the trailer, in any repository"
DELETED = "deleted {hook}, which held only the Loom-Run trailer block\n"


def _git(repo: Path, *args: str, run_id: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **({} if run_id is None else {"LOOM_RUN_ID": run_id})}
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False
    )


def _commit(repo: Path, *args: str, run_id: str | None = None) -> None:
    done = _git(repo, "commit", "-q", "--allow-empty", *args, run_id=run_id)
    assert done.returncode == 0, done.stderr


def _message(repo: Path, rev: str = "HEAD") -> str:
    return _git(repo, "log", "-1", "--format=%B", rev).stdout.rstrip("\n")


def _trailers(repo: Path, rev: str = "HEAD") -> list[str]:
    parsed = subprocess.run(
        ["git", "interpret-trailers", "--parse", "--no-divider"],
        input=_message(repo, rev),
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return parsed.stdout.splitlines()


def _loom(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["git-hook", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository with one commit; no personal or system git config or locale applies."""
    for name in ("LOOM_RUN_ID", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_EDITOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("LC_ALL", "C")  # git's messages in English, as the tests match them
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.com")
    root = tmp_path / "repo"
    assert _git(tmp_path, "init", "-q", "-b", "main", str(root)).returncode == 0
    _commit(root, "-m", "base")
    return root


def _hook(repo: Path) -> Path:
    return (repo / ".git" / "hooks").resolve() / HOOK


def test_a_commit_made_in_a_run_carries_one_trailer_and_an_amend_keeps_it(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    hook = _hook(repo)
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"created {hook} with the Loom-Run trailer block\n",
        "",
    )
    assert hook.read_text() == "#!/bin/sh\n" + BLOCK
    assert stat.S_IMODE(hook.stat().st_mode) == 0o755
    _commit(repo, "-m", "x", run_id=RUN)
    assert _trailers(repo) == [TRAILER]
    _commit(repo, "--amend", "--no-edit", run_id=RUN)
    assert _trailers(repo) == [TRAILER]
    message = tmp_path / "message.txt"
    message.write_text("from a file\n\nCo-Authored-By: a <a@example.com>\n")
    _commit(repo, "-F", str(message), run_id=RUN)
    assert _trailers(repo) == ["Co-Authored-By: a <a@example.com>", TRAILER]
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"{hook} already holds the Loom-Run trailer block\n",
        "",
    )


@pytest.mark.parametrize(
    "reuse",
    [("--amend", "--no-edit"), ("-C", "HEAD"), ("-c", "HEAD")],
    ids=["amend", "-C", "-c"],
)
def test_a_reused_message_without_a_trailer_gets_one(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reuse: tuple[str, str],
) -> None:
    _loom(capsys, "install", "--path", str(repo))
    monkeypatch.setenv("GIT_EDITOR", "true")  # `-c` opens the editor; this saves it unchanged
    _commit(repo, *reuse, run_id=RUN)
    assert _message(repo) == f"base\n\n{TRAILER}"


def test_no_trailer_without_the_hook_or_without_a_run_id(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, "-m", "no hook", run_id=RUN)
    assert _trailers(repo) == []
    _loom(capsys, "install", "--path", str(repo))
    _commit(repo, "-m", "no variable")
    assert _trailers(repo) == []
    _commit(repo, "-m", "empty variable", run_id="")
    assert _trailers(repo) == []


def test_a_message_with_a_loom_run_trailer_is_left_as_it_is(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _loom(capsys, "install", "--path", str(repo))
    _commit(repo, "-m", "x\n\nLoom-Run: other", run_id=RUN)
    assert _message(repo) == "x\n\nLoom-Run: other"


def test_a_message_with_a_dashes_line_gets_one_trailer_at_its_end(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Unless told its input is only a message, git reads a `---` line as the start of a
    patch and puts the trailer above it."""
    _loom(capsys, "install", "--path", str(repo))
    message = tmp_path / "message.txt"
    message.write_text("subject\n\nabove\n---\nbelow\n")
    _commit(repo, "-F", str(message), run_id=RUN)
    assert _message(repo) == f"subject\n\nabove\n---\nbelow\n\n{TRAILER}"
    _commit(repo, "--amend", "--no-edit", run_id="cc-other")
    assert _message(repo) == f"subject\n\nabove\n---\nbelow\n\n{TRAILER}"


def test_a_signed_off_message_gets_the_trailer_last_whatever_the_trailer_config(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The subject above a `Signed-off-by:` line is text. The block names every placement
    option, so a `trailer.*` setting can neither drop the trailer nor put it first."""
    _loom(capsys, "install", "--path", str(repo))
    _git(repo, "config", "trailer.ifmissing", "doNothing")
    _git(repo, "config", "trailer.where", "start")
    _commit(repo, "-s", "-m", "x", run_id=RUN)
    assert _message(repo) == f"x\n\nSigned-off-by: t <t@example.com>\n{TRAILER}"


@pytest.mark.parametrize(
    "run_id",
    ["cc 1234", "cc-1234\nLoom-Run: forged", "cc-1234\tx", "x" * 129],
    ids=["space", "newline", "tab", "129 characters"],
)
def test_a_value_a_trailer_cannot_carry_adds_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str], run_id: str
) -> None:
    _loom(capsys, "install", "--path", str(repo))
    _commit(repo, "-m", "x", run_id=run_id)
    assert _message(repo) == "x"


def test_a_run_id_of_128_characters_is_written(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _loom(capsys, "install", "--path", str(repo))
    run_id = "a1._:-" * 21 + "zz"
    _commit(repo, "-m", "x", run_id=run_id)
    assert _trailers(repo) == [f"Loom-Run: {run_id}"]


def test_a_merge_or_squash_message_git_prepares_gets_no_trailer_and_a_cherry_pick_does(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _loom(capsys, "install", "--path", str(repo))
    for branch in ("merged", "squashed", "by-hand", "squashed-by-hand"):
        _git(repo, "checkout", "-q", "-b", branch, "main")
        (repo / branch).write_text(branch)
        _git(repo, "add", branch)
        _commit(repo, "-m", f"on {branch}")
    _git(repo, "checkout", "-q", "main")
    # git writes a merge message with no final newline, so a trailer would land right under
    # its subject, where no trailer parser finds it: these look anywhere in the message.
    done = _git(repo, "merge", "-q", "--no-ff", "--no-edit", "merged", run_id=RUN)
    assert done.returncode == 0, done.stderr
    assert "Loom-Run" not in _message(repo)
    done = _git(repo, "merge", "-q", "--squash", "squashed", run_id=RUN)
    assert done.returncode == 0, done.stderr
    _commit(repo, "--no-edit", run_id=RUN)
    assert "Loom-Run" not in _message(repo)
    done = _git(repo, "merge", "-q", "--no-ff", "--no-commit", "by-hand", run_id=RUN)
    assert done.returncode == 0, done.stderr
    _commit(repo, "-m", "merged by hand", run_id=RUN)  # the person's message, not git's
    assert _trailers(repo) == [TRAILER]
    done = _git(repo, "merge", "-q", "--squash", "squashed-by-hand", run_id=RUN)
    assert done.returncode == 0, done.stderr
    _commit(repo, "-m", "squashed by hand", run_id=RUN)
    assert _message(repo) == f"squashed by hand\n\n{TRAILER}"
    _git(repo, "checkout", "-q", "-b", "picked", "main~3")
    (repo / "picked").write_text("picked")
    _git(repo, "add", "picked")
    _commit(repo, "-m", "on picked")
    _git(repo, "checkout", "-q", "main")
    done = _git(repo, "cherry-pick", "picked", run_id=RUN)
    assert done.returncode == 0, done.stderr
    assert _trailers(repo) == [TRAILER]


def test_a_cherry_pick_or_revert_that_stopped_gets_the_trailer_and_a_merge_that_stopped_none(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """git runs the hook with the `merge` source for each: a merge holds a MERGE_HEAD."""
    _loom(capsys, "install", "--path", str(repo))
    monkeypatch.setenv("GIT_EDITOR", "true")  # `--continue` and `commit` open it; it saves

    def commit_file(name: str, text: str) -> None:
        (repo / name).write_text(text)
        _git(repo, "add", name)
        _commit(repo, "-m", f"{name} {text}")

    commit_file("f", "base")
    _git(repo, "checkout", "-q", "-b", "side")
    commit_file("f", "side")
    _git(repo, "checkout", "-q", "-b", "clean", "main")
    commit_file("g", "clean")
    _git(repo, "checkout", "-q", "main")
    commit_file("f", "main")
    for start, finish in (
        (("cherry-pick", "side"), ("cherry-pick", "--continue")),  # stops on a conflict
        (("revert", "HEAD~1"), ("revert", "--continue")),  # stops on a conflict
        (("cherry-pick", "-n", "clean"), ("commit",)),  # stops before its commit
    ):
        _git(repo, *start, run_id=RUN)
        (repo / "f").write_text(" ".join(start))
        _git(repo, "add", "f")
        done = _git(repo, *finish, run_id=RUN)
        assert done.returncode == 0, done.stderr
        assert _trailers(repo) == [TRAILER]
    assert _git(repo, "merge", "-q", "side", run_id=RUN).returncode == 1  # a conflict on f
    (repo / "f").write_text("merged")
    _git(repo, "add", "f")
    _commit(repo, "--no-edit", run_id=RUN)
    assert "Loom-Run" not in _message(repo)


def test_a_rebase_in_a_run_leaves_the_commits_it_replays_as_they_were(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _loom(capsys, "install", "--path", str(repo))
    _git(repo, "checkout", "-q", "-b", "topic")
    for name, run_id in (("by-hand", None), ("in-another-run", "cc-other")):
        (repo / name).write_text(name)
        _git(repo, "add", name)
        _commit(repo, "-m", name, run_id=run_id)
    _git(repo, "checkout", "-q", "main")
    (repo / "on-main").write_text("on-main")
    _git(repo, "add", "on-main")
    _commit(repo, "-m", "on-main")
    _git(repo, "checkout", "-q", "topic")
    done = _git(repo, "rebase", "main", run_id=RUN)
    assert done.returncode == 0, done.stderr
    subjects = _git(repo, "log", "--format=%s", "-3").stdout.splitlines()
    assert subjects == ["in-another-run", "by-hand", "on-main"]
    assert (_trailers(repo, "HEAD~1"), _trailers(repo)) == ([], ["Loom-Run: cc-other"])
    _commit(repo, "-m", "after the rebase", run_id=RUN)
    assert _trailers(repo) == [TRAILER]


@pytest.mark.parametrize(
    "given",
    [
        (),
        ("-m", ""),
        ("-m", " \n\n"),
        ("-m", "", "-e"),
        ("-v", "-m", "", "-e"),
        ("-F", os.devnull),
        ("-s", "-m", ""),
        ("-s", "-m", "", "-e"),
    ],
    ids=["editor", "-m", "-m blank lines", "-m -e", "-v -m -e", "-F", "-s -m", "-s -m -e"],
)
def test_an_empty_message_still_aborts_the_commit(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    given: tuple[str, ...],
) -> None:
    """A trailer alone would make an empty message one git commits. With `-v` git writes
    the staged diff below its cut line, which it drops from the message; `-s` writes a
    `Signed-off-by:` line, which git's test for an empty message skips."""
    _loom(capsys, "install", "--path", str(repo))
    head = _git(repo, "rev-parse", "HEAD").stdout
    (repo / "staged").write_text("staged\n")
    _git(repo, "add", "staged")
    monkeypatch.setenv("GIT_EDITOR", "true")  # saves the message as git wrote it
    done = _git(repo, "commit", *given, run_id=RUN)
    assert done.returncode == 1 and "empty commit message" in done.stderr
    assert _git(repo, "rev-parse", "HEAD").stdout == head


@pytest.mark.parametrize(
    ("before", "given"),
    [
        ((), ("--amend",)),
        ((), ("-c", "HEAD")),
        ((), ("-m", "x", "-e")),
        (("cherry-pick", "-n", "picked"), ()),
    ],
    ids=["--amend", "-c", "-m -e", "cherry-pick -n then commit"],
)
def test_a_message_a_person_clears_in_the_editor_still_aborts_the_commit(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    before: tuple[str, ...],
    given: tuple[str, ...],
) -> None:
    """A trailer written before the editor opens would stay when a person clears the text
    above it to abort, and git would commit the trailer alone, since its test for an empty
    message skips only `Signed-off-by:` lines. This editor keeps only `Loom-Run:` lines."""
    _git(repo, "checkout", "-q", "-b", "picked")
    (repo / "picked").write_text("picked")
    _git(repo, "add", "picked")
    _commit(repo, "-m", "on picked")
    _git(repo, "checkout", "-q", "main")
    _loom(capsys, "install", "--path", str(repo))
    if before:
        assert _git(repo, *before).returncode == 0
    head = _git(repo, "rev-parse", "HEAD").stdout
    editor = tmp_path / "clear-the-text"
    editor.write_text('#!/bin/sh\ngrep "^Loom-Run: " "$1" >"$1.kept"\nmv "$1.kept" "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("GIT_EDITOR", str(editor))
    done = _git(repo, "commit", "--allow-empty", *given, run_id=RUN)
    assert done.returncode == 1 and "empty commit message" in done.stderr
    assert _git(repo, "rev-parse", "HEAD").stdout == head


def test_a_message_of_hash_lines_git_keeps_gets_one_trailer(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no editor git keeps lines that start with `#`: they are the message's text."""
    _loom(capsys, "install", "--path", str(repo))
    _commit(repo, "-m", "#123 Fix the login", run_id=RUN)
    assert _message(repo) == f"#123 Fix the login\n\n{TRAILER}"


def test_an_existing_shell_hook_keeps_its_lines_and_runs_the_block_before_its_exec(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    marker = tmp_path / "marker"
    hook = _hook(repo)
    rest = f'echo "$2" >> "{marker}"\nexec true\n'
    hook.write_text("#!/usr/bin/env bash\n" + rest)
    hook.chmod(0o750)
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"added the Loom-Run trailer block to {hook}\n",
        "",
    )
    assert hook.read_text() == "#!/usr/bin/env bash\n" + BLOCK + rest
    assert stat.S_IMODE(hook.stat().st_mode) == 0o750
    _commit(repo, "-m", "x", run_id=RUN)
    assert marker.read_text() == "message\n"
    assert _trailers(repo) == [TRAILER]


@pytest.mark.parametrize(
    "content",
    [
        b"#!/usr/bin/env python3\nimport sys\n",
        b"#!/opt/sh/bin/python3\nimport sys\n",
        b"#!/opt/bash-5.2/bin/python3\nimport sys\n",
        b"echo no shebang\n",
        b"\x7fELF\x02\x01",
        b"",
    ],
    ids=[
        "python",
        "python in a sh directory",
        "python in a bash-5.2 directory",
        "no shebang",
        "binary",
        "empty",
    ],
)
def test_a_hook_that_is_not_a_shell_script_is_refused_and_left_byte_for_byte(
    repo: Path, capsys: pytest.CaptureFixture[str], content: bytes
) -> None:
    hook = _hook(repo)
    hook.write_bytes(content)
    code, out, err = _loom(capsys, "install", "--path", str(repo))
    assert (code, out) == (1, "")
    assert err == (
        f"loom git-hook: {hook} is not a shell script, so it was left as it is; have it run "
        f"these lines with its own arguments:\n{BLOCK}"
    )
    assert hook.read_bytes() == content


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs file permissions")
@pytest.mark.parametrize(
    ("action", "content", "verb"),
    [
        ("install", "#!/bin/sh\necho mine\n", "write"),
        ("uninstall", f"#!/bin/sh\n{BLOCK}echo mine\n", "write"),
        ("uninstall", f"#!/bin/sh\n{BLOCK}", "delete"),
    ],
    ids=["install", "uninstall", "uninstall deleting the hook"],
)
def test_a_hooks_directory_it_cannot_write_exits_1_names_the_hook_and_keeps_it(
    repo: Path, capsys: pytest.CaptureFixture[str], action: str, content: str, verb: str
) -> None:
    hook = _hook(repo)
    hook.write_text(content)
    names = sorted(p.name for p in hook.parent.iterdir())
    hook.parent.chmod(0o500)
    try:
        code, out, err = _loom(capsys, action, "--path", str(repo))
    finally:
        hook.parent.chmod(0o755)
    assert (code, out, err) == (1, "", f"loom git-hook: cannot {verb} {hook}: Permission denied\n")
    assert hook.read_text() == content
    assert sorted(p.name for p in hook.parent.iterdir()) == names


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (
            "#!/bin/sh\necho shared\n",
            ", so it was left as it is; add these lines to that file, after its first line:",
        ),
        (
            "#!/bin/sh\n" + BLOCK.replace("-le 128", "-le 64"),
            ", so it was left as it is; replace the block in that file with these lines:",
        ),
        (
            "#!/usr/bin/env python3\nimport sys\n",
            ", which is not a shell script, so it was left as it is; have that file run these "
            "lines with its own arguments:",
        ),
    ],
    ids=["shell", "older block", "python"],
)
def test_a_linked_hook_is_refused_by_its_link_and_its_file_left_unchanged(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, content: str, said: str
) -> None:
    """The link is named whatever the file it points to holds: an edit there reaches every
    hook that links to it."""
    target = tmp_path / "shared-hook"
    target.write_text(content)
    hook = _hook(repo)
    hook.symlink_to(target)
    code, out, err = _loom(capsys, "install", "--path", str(repo))
    assert (code, out, err) == (
        1,
        "",
        f"loom git-hook: {hook} is a symbolic link to {target}{said}\n{BLOCK}",
    )
    assert hook.is_symlink() and target.read_text() == content


def test_a_linked_hook_that_holds_the_block_is_unchanged(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "shared-hook"
    target.write_text(f"#!/bin/sh\n{BLOCK}")
    target.chmod(0o755)
    hook = _hook(repo)
    hook.symlink_to(target)
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"{hook} already holds the Loom-Run trailer block\n",
        "",
    )
    assert hook.is_symlink()


def test_uninstall_refuses_a_linked_hook_and_leaves_the_file_it_points_to(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "shared-hook"
    content = "#!/bin/sh\n" + BLOCK + "echo shared\n"
    target.write_text(content)
    hook = _hook(repo)
    hook.symlink_to(target)
    assert _loom(capsys, "uninstall", "--path", str(repo)) == (
        1,
        "",
        f"loom git-hook: {hook} is a symbolic link to {target}, so it was left as it is; "
        f"remove the lines from `{BEGIN}` to `{END}` from that file\n",
    )
    assert hook.is_symlink() and target.read_text() == content


def test_a_link_to_nothing_is_refused_and_named(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    missing = tmp_path / "missing-hook"
    hook = _hook(repo)
    hook.symlink_to(missing)
    assert _loom(capsys, "install", "--path", str(repo)) == (
        1,
        "",
        f"loom git-hook: {hook} is a symbolic link to {missing}, which does not exist, so it "
        "was left as it is; remove the link and run the command again\n",
    )
    assert hook.is_symlink() and not missing.exists()


def test_an_older_block_is_replaced_where_it_stands(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = _hook(repo)
    hook.write_text("#!/bin/sh\necho first\n" + BLOCK.replace("-le 128", "-le 64") + "echo last\n")
    hook.chmod(0o755)
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"updated the Loom-Run trailer block in {hook}\n",
        "",
    )
    assert hook.read_text() == "#!/bin/sh\necho first\n" + BLOCK + "echo last\n"


def test_a_block_without_its_last_line_is_refused(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = _hook(repo)
    content = f"#!/bin/sh\n{BEGIN}\necho mine\n"
    hook.write_text(content)
    for action in ("install", "uninstall"):
        code, _, err = _loom(capsys, action, "--path", str(repo))
        assert code == 1 and "holds the block's first line and not its last" in err
    assert hook.read_text() == content


def test_uninstall_restores_a_hook_byte_for_byte_and_deletes_one_it_created(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = _hook(repo)
    original = b"#!/bin/sh\r\n# mine\n\nexit 0"
    hook.write_bytes(original)
    hook.chmod(0o700)
    _loom(capsys, "install", "--path", str(repo))
    assert _loom(capsys, "uninstall", "--path", str(repo)) == (
        0,
        f"removed the Loom-Run trailer block from {hook}\n",
        "",
    )
    assert hook.read_bytes() == original and stat.S_IMODE(hook.stat().st_mode) == 0o700
    assert _loom(capsys, "uninstall", "--path", str(repo)) == (
        0,
        f"no Loom-Run trailer block in {hook}\n",
        "",
    )
    hook.unlink()
    _loom(capsys, "install", "--path", str(repo))
    assert _loom(capsys, "uninstall", "--path", str(repo)) == (
        0,
        f"deleted {hook}, which held only the Loom-Run trailer block\n",
        "",
    )
    assert not hook.exists()
    assert _loom(capsys, "uninstall", "--path", str(repo))[0] == 0


def test_a_linked_worktree_installs_in_the_directory_it_shares(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    worktree = tmp_path / "worktree"
    assert _git(repo, "worktree", "add", "-q", "-b", "side", str(worktree)).returncode == 0
    assert _loom(capsys, "install", "--path", str(worktree))[0] == 0
    assert BLOCK in _hook(repo).read_text()
    _commit(worktree, "-m", "in the worktree", run_id=RUN)
    assert _trailers(worktree) == [TRAILER]


def test_core_hooks_path_is_honoured_from_a_subdirectory(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "config", "core.hooksPath", "githooks")
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    hook = (repo / "githooks").resolve() / HOOK
    assert _loom(capsys, "install", "--path", str(sub)) == (
        0,
        f"created {hook} with the Loom-Run trailer block\n",
        f"{MANAGED.format(hooks=hook.parent)}\n{hook} is in the work tree of the repository "
        f"that holds it, and git does not ignore it{CARRIED}\n",
    )
    assert not _hook(repo).exists()
    _commit(repo, "-m", "x", run_id=RUN)
    assert _trailers(repo) == [TRAILER]


def test_a_committed_hook_is_named_as_one_a_commit_shares_and_an_ignored_one_is_not(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "config", "core.hooksPath", "githooks")
    hook = (repo / "githooks").resolve() / HOOK
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\necho mine\n")
    hook.chmod(0o755)
    _git(repo, "add", "githooks")
    _commit(repo, "-m", "hooks")
    managed = MANAGED.format(hooks=hook.parent)
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"added the Loom-Run trailer block to {hook}\n",
        f"{managed}\n{hook} is committed in the repository that holds it{CARRIED}\n",
    )
    assert _git(repo, "status", "--porcelain").stdout == f" M githooks/{HOOK}\n"
    _git(repo, "rm", "-q", "--cached", f"githooks/{HOOK}")
    (repo / ".gitignore").write_text("githooks/\n")
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"{hook} already holds the Loom-Run trailer block\n",
        f"{managed}\n",
    )


@pytest.mark.parametrize(
    ("source", "where", "added", "removed"),
    [
        ("global", ", set in the global git config: ", SHARED, REMOVED),
        (
            "environment",
            ", set by `git -c` or a GIT_CONFIG_* variable: ",
            WITH_SETTING,
            REMOVED_WITH_SETTING,
        ),
        ("older git", ": when it is set outside this repository's own config, ", SHARED, REMOVED),
    ],
    ids=["global", "environment", "older git"],
)
def test_a_hooks_path_from_outside_the_repository_is_named_as_shared(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
    where: str,
    added: str,
    removed: str,
) -> None:
    shared = tmp_path / "shared-hooks"
    if source == "environment":
        for name, value in (("COUNT", "1"), ("KEY_0", "core.hooksPath"), ("VALUE_0", shared)):
            monkeypatch.setenv(f"GIT_CONFIG_{name}", str(value))
    else:
        config = tmp_path / "gitconfig"
        config.write_text(f"[core]\n\thooksPath = {shared}\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    if source == "older git":  # git before 2.26 has no --show-scope and exits 129
        real = cli_git_hook._git

        def old_git(path: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
            if "--show-scope" in args:
                return subprocess.CompletedProcess(args, 129, b"", b"error: unknown option\n")
            return real(path, *args)

        monkeypatch.setattr(cli_git_hook, "_git", old_git)
    hook = shared.resolve() / HOOK
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"created {hook} with the Loom-Run trailer block\n",
        f"core.hooksPath is {hook.parent}{where}{added}\n",
    )
    assert _loom(capsys, "uninstall", "--path", str(repo)) == (
        0,
        DELETED.format(hook=hook),
        f"core.hooksPath is {hook.parent}{where}{removed}\n",
    )


@pytest.mark.parametrize(
    ("source", "added", "removed"),
    [
        ("global", f"{MANAGED}\n", ""),
        (
            "environment",
            "core.hooksPath is {hooks}, set by `git -c` or a GIT_CONFIG_* variable: only commits "
            "made with that setting run this block, and a tool that manages that directory may "
            "overwrite the block\n",
            "core.hooksPath is {hooks}, set by `git -c` or a GIT_CONFIG_* variable: commits made "
            "with that setting no longer add the trailer\n",
        ),
    ],
    ids=["global", "environment"],
)
def test_a_relative_hooks_path_from_outside_the_repository_names_its_own_directory(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
    added: str,
    removed: str,
) -> None:
    """git resolves a relative core.hooksPath from each repository's work tree, so no other
    repository runs the block."""
    if source == "environment":
        for name, value in (("COUNT", "1"), ("KEY_0", "core.hooksPath"), ("VALUE_0", "githooks")):
            monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    else:
        config = tmp_path / "gitconfig"
        config.write_text("[core]\n\thooksPath = githooks\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    hook = (repo / "githooks").resolve() / HOOK
    carried = (
        f"{hook} is in the work tree of the repository that holds it, and git does not ignore "
        f"it{CARRIED}\n"
    )
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"created {hook} with the Loom-Run trailer block\n",
        added.format(hooks=hook.parent) + carried,
    )
    _commit(repo, "-m", "x", run_id=RUN)
    assert _trailers(repo) == [TRAILER]
    assert _loom(capsys, "uninstall", "--path", str(repo)) == (
        0,
        DELETED.format(hook=hook),
        removed.format(hooks=hook.parent),
    )


@pytest.mark.parametrize("outside", [True, False], ids=["outside", "in the git directory"])
def test_a_hooks_path_in_the_repository_s_config_is_named_as_shared_when_outside_it(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, outside: bool
) -> None:
    """A setup script may point many repositories' own config at one directory. Inside the
    repository, only install warns: a tool that manages it may overwrite the block."""
    hooks = tmp_path / "my-hooks" if outside else repo / ".git" / "my-hooks"
    _git(repo, "config", "core.hooksPath", str(hooks))
    hook = hooks.resolve() / HOOK
    said = f"core.hooksPath is {hook.parent}, a directory outside this repository: "
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"created {hook} with the Loom-Run trailer block\n",
        f"{said}{SHARED}\n" if outside else f"{MANAGED.format(hooks=hook.parent)}\n",
    )
    assert _loom(capsys, "uninstall", "--path", str(repo)) == (
        0,
        DELETED.format(hook=hook),
        f"{said}{REMOVED}\n" if outside else "",
    )


@pytest.mark.parametrize("outside", [True, False], ids=["outside", "in the git directory"])
def test_a_hooks_directory_linked_outside_the_repository_is_named_as_shared(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, outside: bool
) -> None:
    """Repositories can share hooks by linking `.git/hooks` to one directory, the way it was
    done before core.hooksPath. The hook in it is then a plain file: only the directory is
    a link. Run from a subdirectory, where git names the directory `../.git/hooks`. A
    second uninstall removes nothing, so it names no repository."""
    target = tmp_path / "shared-hooks" if outside else repo / ".git" / "my-hooks"
    target.mkdir()
    linked = repo / ".git" / "hooks"
    shutil.rmtree(linked)
    linked.symlink_to(target, target_is_directory=True)
    sub = repo / "sub"
    sub.mkdir()
    hook = target.resolve() / HOOK
    said = (
        f"{repo.resolve() / '.git' / 'hooks'} is a symbolic link to {hook.parent}, a "
        "directory outside this repository: "
    )
    assert _loom(capsys, "install", "--path", str(sub)) == (
        0,
        f"created {hook} with the Loom-Run trailer block\n",
        f"{said}{SHARED}\n" if outside else "",
    )
    _commit(repo, "-m", "x", run_id=RUN)
    assert _trailers(repo) == [TRAILER]
    assert _loom(capsys, "uninstall", "--path", str(sub)) == (
        0,
        DELETED.format(hook=hook),
        f"{said}{REMOVED}\n" if outside else "",
    )
    assert _loom(capsys, "uninstall", "--path", str(sub)) == (
        0,
        f"no Loom-Run trailer block in {hook}\n",
        "",
    )


@pytest.mark.skipif(os.name != "posix", reason="git reads the mode bits only on POSIX")
def test_a_hook_git_skips_because_it_is_not_executable_is_named(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = _hook(repo)
    hook.write_text("#!/bin/sh\necho mine\n")
    hook.chmod(0o644)
    skipped = f"{hook} is not executable, so git skips it: no commit gets the trailer until it is"
    assert _loom(capsys, "install", "--path", str(repo)) == (
        0,
        f"added the Loom-Run trailer block to {hook}\n",
        f"{skipped}\n",
    )
    assert stat.S_IMODE(hook.stat().st_mode) == 0o644
    code, out, _ = _loom(capsys, "status", "--path", str(repo))
    assert (code, out.splitlines()[:2]) == (0, [f"installed in {hook}", skipped])


@pytest.mark.parametrize(
    ("run_id", "line"),
    [
        (None, "LOOM_RUN_ID is not set in this shell: commits made here carry no trailer"),
        ("", "LOOM_RUN_ID is not set in this shell: commits made here carry no trailer"),
        (RUN, "LOOM_RUN_ID is set in this shell"),
        (
            "cc 1234",
            "LOOM_RUN_ID is set in this shell but is not a run id the block writes (at most "
            "128 letters, digits and ._:-): commits made here carry no trailer",
        ),
    ],
    ids=["unset", "empty", "a run id", "not a run id"],
)
def test_status_says_whether_the_block_is_installed_and_what_loom_run_id_does(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    run_id: str | None,
    line: str,
) -> None:
    if run_id is not None:
        monkeypatch.setenv("LOOM_RUN_ID", run_id)
    hook = _hook(repo)
    assert _loom(capsys, "status", "--path", str(repo)) == (
        0,
        f"not installed in {hook}\n{line}\n",
        "",
    )
    _loom(capsys, "install", "--path", str(repo))
    assert _loom(capsys, "status", "--path", str(repo)) == (0, f"installed in {hook}\n{line}\n", "")


def test_a_directory_git_cannot_use_exits_1_with_git_s_reason_and_its_full_path(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    missing = tmp_path / "missing"
    for action in ("install", "uninstall", "status"):
        code, out, err = _loom(capsys, action, "--path", str(plain))
        assert (code, out) == (1, "")
        assert err.startswith(f"loom git-hook: {plain}: not a git repository")
        code, out, err = _loom(capsys, action, "--path", str(missing))
        assert (code, out) == (1, "")
        assert err.startswith(f"loom git-hook: {missing}: cannot change to '{missing}'")
    monkeypatch.chdir(plain)
    code, _, err = _loom(capsys, "status")
    assert code == 1 and err.startswith(f"loom git-hook: {plain}: not a git repository")


def test_git_hook_is_an_sdk_command_the_server_cli_routes(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "git-hook" in cli.COMMANDS and "git-hook" in SDK_COMMANDS
    assert server_cli.main(["git-hook", "status", "--path", str(repo)]) == 0
    assert capsys.readouterr().out.startswith(f"not installed in {_hook(repo)}\n")
    with pytest.raises(SystemExit) as usage:
        cli.main(["git-hook", "install", "--repo", str(repo)])
    assert usage.value.code == 2
