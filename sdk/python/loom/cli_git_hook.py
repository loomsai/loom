"""`loom git-hook install | uninstall | status`: an opt-in block in a repository's
`prepare-commit-msg` hook that adds `Loom-Run: <run id>` to a commit message while
LOOM_RUN_ID holds a run id.

  loom git-hook install                 # the checkout in the current directory
  loom git-hook install --path ../api   # another checkout
  loom git-hook status                  # whether it is installed, whether LOOM_RUN_ID is set
  loom git-hook uninstall

The hook is the one git runs: core.hooksPath when it is set, else the repository's own
hooks directory, which its linked worktrees share. When other repositories run hooks from
that directory too, or only commits made with a core.hooksPath from `git -c` or a
GIT_CONFIG_* variable do, install and uninstall say so. With core.hooksPath set, install
also says that a tool that manages that directory may overwrite the block. When the hook
is a file a commit can carry, one its repository tracks or one in a work tree that git
does not ignore, install says that committing it adds the block for everyone who uses
that directory. The block goes right after the hook's first line, so a hook that ends in
`exec` still runs it, and a missing hook is created as a shell script. A hook that is not
a shell script, or is a symbolic link, is left as it is, and the command says what to
change by hand. git skips a hook that is not executable: install and status say so.

The block adds the trailer to a message given with -m or -F, reused with -c, -C or
--amend, or written by a cherry-pick or a revert, also one that stopped on a conflict or
ran with -n, when the message has text and no Loom-Run trailer yet, so git still aborts
a commit whose message is empty: a `Signed-off-by:` line that -s adds is not text, as
git counts it. A message git prepares for a merge or a squash gets none, and neither does
one git opens in an editor, unless GIT_EDITOR is `true`, which saves it unchanged: a
person who clears the text above the trailer to abort would commit the trailer alone. A
commit made while a rebase is in progress gets none either, since a rebase replays
commits a person or another run may have made. The run id is the only thing written: a
value longer than 128 characters, or holding a character other than a letter, a digit or
`._:-`, adds nothing. The block never fails a commit, and on a git older than 2.20 it
adds nothing. `uninstall` removes only the block, and deletes a hook left with nothing
else.

Exit 0 when done, 1 when git cannot use the directory as a repository (git's own message
says why) or the hook is refused or cannot be written, 2 for a usage error. It reads and
writes files only: no server, no sign-in.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

from loom._files import write_atomic

HOOK = "prepare-commit-msg"
BEGIN = "# >>> loom git-hook: Loom-Run trailer >>>"
END = "# <<< loom git-hook: Loom-Run trailer <<<"
# Hook sources: `message` is -m, -F or a cherry-pick or revert, `commit` is -c, -C or
# --amend, and `merge` without a MERGE_HEAD is a cherry-pick or revert that stopped before
# its commit. GIT_EDITOR is `:` when git opens no editor, as git sets it for the hook
# then, or `true`, which saves the message unchanged. With any other editor a person who
# clears the text above the trailer to abort would commit the trailer alone, since git's
# empty-message test skips only `Signed-off-by: ` lines. The text check drops what git
# drops from the message: everything from its cut line, below which `-v` writes the diff,
# and comment lines only when the editor is `true`, since with `:` git keeps `#` lines by
# default. Of what is left, the check skips `Signed-off-by: ` lines, since `-s` writes one
# before the hook runs. The text check runs last: it starts three processes, and a rebase
# replays many commits. interpret-trailers gets every placement option, since one left
# out comes from the user's trailer.* config. The block sets no variable, since the hook
# it sits in may use any name.
BLOCK = f"""{BEGIN}
# Added by `loom git-hook install`; `loom git-hook uninstall` removes this block.
# Adds `Loom-Run: $LOOM_RUN_ID` when the variable holds a run id and the message has
# text and no Loom-Run trailer, except to a message git prepares for a merge or a
# squash, one a person can edit after this hook, or a commit made during a rebase. It
# never fails the commit, and leaves an empty message for git to refuse.
case "${{2:-}}" in message|commit|merge)
  case "${{LOOM_RUN_ID:-}}" in ''|*[!A-Za-z0-9._:-]*) ;; *)
    if [ "${{#LOOM_RUN_ID}}" -le 128 ] &&
      {{ [ "${{GIT_EDITOR-}}" = : ] || [ "${{GIT_EDITOR-}}" = true ]; }} &&
      {{ [ "$2" != merge ] || ! git rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1; }} &&
      [ ! -d "$(git rev-parse --git-path rebase-merge 2>/dev/null)" ] &&
      [ ! -d "$(git rev-parse --git-path rebase-apply 2>/dev/null)" ] &&
      [ -n "$(sed '/^[^ ]* -* >8 -*$/,$d' "$1" 2>/dev/null | if [ "$GIT_EDITOR" = : ]
        then git stripspace; else git stripspace --strip-comments; fi 2>/dev/null |
        sed '/^Signed-off-by: /d')" ]; then
      git interpret-trailers --in-place --no-divider --where end --if-exists doNothing \\
        --if-missing add --trailer "Loom-Run: ${{LOOM_RUN_ID}}" "$1" >/dev/null 2>&1 || :
    fi ;;
  esac ;;
esac
{END}
"""
RUN_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")

_BLOCK = BLOCK.encode()
_BEGIN = BEGIN.encode()
_END = END.encode()
_SHELL = re.compile(rb"#!\s*(\S*/)?(env\s+)?(sh|bash|dash|zsh|ksh)(\s|$)")
_INSTALLED = {
    "created": "created {hook} with the Loom-Run trailer block",
    "added": "added the Loom-Run trailer block to {hook}",
    "updated": "updated the Loom-Run trailer block in {hook}",
    "unchanged": "{hook} already holds the Loom-Run trailer block",
}
_UNINSTALLED = {
    "removed": "removed the Loom-Run trailer block from {hook}",
    "deleted": "deleted {hook}, which held only the Loom-Run trailer block",
    "absent": "no Loom-Run trailer block in {hook}",
}
_Write = Literal["created", "added", "updated"]
_Action = Literal["install", "uninstall"]
# action -> what it changes: `_SHARED` for a directory other repositories use,
# `_WITH_SETTING` for a core.hooksPath from `git -c` or GIT_CONFIG_*, where `{anywhere}`
# names every repository when the value is an absolute path.
_SHARED: dict[_Action, str] = {
    "install": (
        "every repository that uses that directory runs this block, and a tool that manages "
        "it may overwrite the block"
    ),
    "uninstall": "every repository that uses that directory no longer adds the trailer",
}
_WITH_SETTING: dict[_Action, str] = {
    "install": (
        "only commits made with that setting run this block{anywhere}, and a tool that manages "
        "that directory may overwrite the block"
    ),
    "uninstall": "commits made with that setting no longer add the trailer{anywhere}",
}
# `--show-scope` scope whose absolute core.hooksPath every repository without its own
# uses -> where it is set.
_SHARED_SCOPES = {
    "global": "set in the global git config",
    "system": "set in the system git config",
}


class HookRefused(Exception):
    """Why a command wrote nothing, and the lines to add by hand ('' for none)."""

    def __init__(self, message: str, lines: str = "") -> None:
        super().__init__(message)
        self.lines = lines


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "git-hook",
        help="add or remove the opt-in Loom-Run commit trailer hook in a repository",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("install", "add the block to the repository's prepare-commit-msg hook"),
        ("uninstall", "remove the block, and the hook when nothing else is left in it"),
        ("status", "say whether the block is installed and whether LOOM_RUN_ID is set"),
    ):
        a = actions.add_parser(
            name,
            help=help_text,
            description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        a.add_argument(
            "--path",
            default=".",
            metavar="DIR",
            help="a directory inside the checkout (default: the current directory)",
        )


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """`git -C path args`, its output captured."""
    try:
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, check=False)
    except OSError as e:
        raise HookRefused(f"could not run git: {e}") from None


def _git_value(path: Path, *args: str) -> str | None:
    """`git -C path args`'s standard output less its line end; None when git fails. Not
    `loom._checkout.git`, which answers None for output that is not UTF-8 and for a git
    slower than a second: the answers here are paths and the core.hooksPath setting, and
    None for one of them would print a wrong warning or drop a right one."""
    done = _git(path, *args)
    return os.fsdecode(done.stdout).removesuffix("\n") if done.returncode == 0 else None


def hooks_dir(path: Path) -> Path:
    """The directory git runs `path`'s hooks from, as git names it: every part but the
    last is resolved, so a caller can tell a directory that is a symbolic link. `--git-path`
    answers core.hooksPath when it is set and the shared directory in a linked worktree,
    relative to `path`. A directory git cannot use is refused with git's own message,
    which says whether it is in no repository, does not exist, or is a repository git
    does not trust."""
    done = _git(path, "rev-parse", "--git-path", "hooks")
    if done.returncode:
        said = os.fsdecode(done.stderr).strip().removeprefix("fatal: ")
        raise HookRefused(f"{path.resolve()}: {said or f'git exited with {done.returncode}'}")
    named = path / os.fsdecode(done.stdout).removesuffix("\n")
    return named.parent.resolve() / named.name


def _read(hook: Path) -> list[bytes] | None:
    """The hook's lines with their line ends; None for no file."""
    try:
        return hook.read_bytes().splitlines(keepends=True)
    except FileNotFoundError:
        return None


def _span(hook: Path, lines: list[bytes] | None) -> tuple[int, int] | None:
    """The block's first line and the line after its last; None when it holds none."""
    marks = [line.rstrip(b"\r\n") for line in lines or ()]
    if _BEGIN not in marks:
        return None
    start = marks.index(_BEGIN)
    if _END not in marks[start:]:
        raise HookRefused(
            f"{hook} holds the block's first line and not its last: remove the block's "
            "lines by hand, then run the command again"
        )
    return start, marks.index(_END, start) + 1


def install(hook: Path) -> _Write | Literal["unchanged"]:
    """Add the block right after the hook's shebang, or replace a block whose text
    differs; refuse a hook that is a symbolic link or is not a shell script. The write is
    atomic, so a commit runs the old hook or the new one."""
    lines = _read(hook)
    span = _span(hook, lines)
    action: _Write | None = None  # None: not a shell script
    new: list[bytes] = []
    if lines is None:
        action, new = "created", [b"#!/bin/sh\n", _BLOCK]
    elif span:
        if b"".join(lines[span[0] : span[1]]) == _BLOCK:
            return "unchanged"
        action, new = "updated", [*lines[: span[0]], _BLOCK, *lines[span[1] :]]
    elif lines and _SHELL.match(lines[0]):
        shebang = lines[0] if lines[0].endswith(b"\n") else lines[0] + b"\n"
        action, new = "added", [shebang, _BLOCK, *lines[1:]]
    if hook.is_symlink():
        raise _link_refused(hook, action)
    if action is None:
        raise HookRefused(
            f"{hook} is not a shell script, so it was left as it is; have it run these "
            "lines with its own arguments:",
            BLOCK,
        )
    try:
        write_atomic(hook, b"".join(new), 0o755 if action == "created" else None)
    except OSError as e:  # its message names the temporary file, not the hook
        raise HookRefused(f"cannot write {hook}: {e.strerror or e}") from None
    return action


def _link_refused(hook: Path, action: _Write | None) -> HookRefused:
    """The refusal of a hook that is a symbolic link, by what install would do to the file
    it points to (None: that file is not a shell script). Replacing the link would turn a
    hook every linked repository runs into a private copy, and an edit to that file
    reaches all of them, so install leaves the edit to the user."""
    link = f"{hook} is a symbolic link to {os.readlink(hook)}"
    if action == "created":
        return HookRefused(
            f"{link}, which does not exist, so it was left as it is; remove the link and run "
            "the command again"
        )
    if action is None:
        return HookRefused(
            f"{link}, which is not a shell script, so it was left as it is; have that file "
            "run these lines with its own arguments:",
            BLOCK,
        )
    how = (
        "replace the block in that file with these lines"
        if action == "updated"
        else "add these lines to that file, after its first line"
    )
    return HookRefused(f"{link}, so it was left as it is; {how}:", BLOCK)


def uninstall(hook: Path) -> Literal["removed", "deleted", "absent"]:
    """Remove the block; delete a hook left with only a shebang and blank lines."""
    lines = _read(hook)
    if not lines or not (span := _span(hook, lines)):
        return "absent"
    if hook.is_symlink():
        raise HookRefused(
            f"{hook} is a symbolic link to {os.readlink(hook)}, so it was left as it is; "
            f"remove the lines from `{BEGIN}` to `{END}` from that file"
        )
    rest = [*lines[: span[0]], *lines[span[1] :]]
    empty = all(
        not line.strip() or (i == 0 and line.startswith(b"#!")) for i, line in enumerate(rest)
    )
    try:
        if empty:
            hook.unlink()
        else:
            write_atomic(hook, b"".join(rest))
    except OSError as e:
        verb = "delete" if empty else "write"
        raise HookRefused(f"cannot {verb} {hook}: {e.strerror or e}") from None
    return "deleted" if empty else "removed"


def installed(hook: Path) -> bool:
    return _span(hook, _read(hook)) is not None


def _in_repository(path: Path, hooks: Path) -> bool:
    """Whether `hooks` lies in the work tree or the git directory of `path`'s repository."""
    roots = (
        _git_value(path, "rev-parse", flag) for flag in ("--show-toplevel", "--git-common-dir")
    )
    return any(root and hooks.is_relative_to((path / root).resolve()) for root in roots)


def _hooks_dir_line(path: Path, named: Path, action: _Action) -> str | None:
    """The line saying what the hooks directory `named` means for the block `action` adds
    or removes; None when the directory is this repository's own and needs no warning."""
    hooks = named.resolve()
    shared = _SHARED[action]
    value = _git_value(path, "config", "--type=path", "--get", "core.hooksPath")
    if value is None:
        if named.is_symlink() and not _in_repository(path, hooks):
            return (
                f"{named} is a symbolic link to {hooks}, a directory outside this repository: "
                f"{shared}"
            )
        return None
    found = _git_value(path, "config", "--show-scope", "--get", "core.hooksPath")
    scope = (found or "").partition("\t")[0]
    local = scope in ("local", "worktree")
    # git resolves a relative value from each repository's work tree.
    private = _in_repository(path, hooks) if local else not os.path.isabs(value)
    if scope == "command":
        said = _WITH_SETTING[action].format(anywhere="" if private else ", in any repository")
        return f"core.hooksPath is {hooks}, set by `git -c` or a GIT_CONFIG_* variable: {said}"
    if private:
        if action == "uninstall":
            return None
        return (
            f"core.hooksPath is {hooks}: a tool that manages that directory may overwrite "
            "this block"
        )
    if local:
        return f"core.hooksPath is {hooks}, a directory outside this repository: {shared}"
    if where := _SHARED_SCOPES.get(scope):
        return f"core.hooksPath is {hooks}, {where}: {shared}"
    # git before 2.26 has no --show-scope.
    return (
        f"core.hooksPath is {hooks}: when it is set outside this repository's own config, {shared}"
    )


def _committed_line(hook: Path) -> str | None:
    """None unless a commit can carry the hook: a file the repository around its directory
    tracks, or one in that work tree that `git add -A` would add. In `.git/hooks` both
    `ls-files` calls fail, since that directory is in no work tree."""
    if _git(hook.parent, "ls-files", "--error-unmatch", "--", hook.name).returncode == 0:
        state = "is committed in the repository that holds it"
    elif _git_value(hook.parent, "ls-files", "--others", "--exclude-standard", "--", hook.name):
        state = "is in the work tree of the repository that holds it, and git does not ignore it"
    else:
        return None
    return f"{hook} {state}: committing it adds the block for everyone who uses that directory"


def _skipped_line(hook: Path) -> str | None:
    """None when git runs the hook; git skips one that is not executable."""
    if os.access(hook, os.X_OK):
        return None
    return f"{hook} is not executable, so git skips it: no commit gets the trailer until it is"


def _run_id_line(value: str) -> str:
    """What LOOM_RUN_ID in this shell does to a commit made here."""
    if not value:
        return "LOOM_RUN_ID is not set in this shell: commits made here carry no trailer"
    if RUN_ID.fullmatch(value):
        return "LOOM_RUN_ID is set in this shell"
    return (
        "LOOM_RUN_ID is set in this shell but is not a run id the block writes (at most 128 "
        "letters, digits and ._:-): commits made here carry no trailer"
    )


def run(args: argparse.Namespace, base_url: str | None = None) -> int:
    """`loom git-hook`: the exit code. A refusal prints its line and exits 1. The command
    calls no server, so `base_url` is not read."""
    try:
        _run(args)
    except (HookRefused, OSError) as e:
        print(f"loom git-hook: {e}", file=sys.stderr)
        if isinstance(e, HookRefused) and e.lines:
            print(e.lines, end="", file=sys.stderr)
        return 1
    return 0


def _run(args: argparse.Namespace) -> None:
    path = Path(args.path)
    named = hooks_dir(path)
    hook = named.resolve() / HOOK
    if args.action == "install":
        print(_INSTALLED[install(hook)].format(hook=hook))
        for line in (
            _hooks_dir_line(path, named, args.action),
            _committed_line(hook),
            _skipped_line(hook),
        ):
            if line:
                print(line, file=sys.stderr)
    elif args.action == "uninstall":
        removed = uninstall(hook)
        print(_UNINSTALLED[removed].format(hook=hook))
        if removed != "absent" and (shared := _hooks_dir_line(path, named, args.action)):
            print(shared, file=sys.stderr)
    else:
        found = installed(hook)
        print(f"installed in {hook}" if found else f"not installed in {hook}")
        if found and (skipped := _skipped_line(hook)):
            print(skipped)
        print(_run_id_line(os.environ.get("LOOM_RUN_ID", "")))
