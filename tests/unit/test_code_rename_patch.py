"""Rename diffs against real git: `git apply --check` and `--3way` take them from any
directory, they match `git diff -U3 --full-index`, and the shell lines a reply ends with
run as written."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from server.code.domain.git_blob import blob_sha
from server.code.domain.identifiers import identifier_columns
from server.code.domain.rename.patch import (
    APPLY_LINE,
    apply_edits,
    local_check,
    patch_command,
    quote_path,
    render_file,
)
from server.code.domain.rename.plan import Edit, TargetInfo

_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": os.environ["PATH"],
}


def _run(cwd: Path, *args: str, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        args, cwd=cwd, input=stdin, capture_output=True, env={**_ENV, "HOME": str(cwd)}
    )


def _git(cwd: Path, *args: str, stdin: bytes = b"") -> str:
    done = _run(cwd, "git", *args, stdin=stdin)
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout.decode()


def _repo(root: Path, files: dict[str, bytes]) -> str:
    """A repository holding `files` at its one commit; that commit's sha."""
    _git(root, "init", "-q")
    for path, data in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    _git(root, "add", "--", *files)
    _git(root, "commit", "-qm", "fixture")
    return _git(root, "rev-parse", "HEAD").strip()


def _edits(source: bytes, old: str, new: str) -> tuple[Edit, ...]:
    cols = identifier_columns(source.decode(), old, "python")
    return tuple((line, col, col + len(old.encode()), new) for line, col in cols)


def _diff(root: Path, path: str, old: str = "Foo", new: str = "Account") -> tuple[str, bytes]:
    """The rename's diff of one committed file, and the file's bytes after it."""
    source = (root / path).read_bytes()
    edits = _edits(source, old, new)
    after = apply_edits(source, edits, old=old, path=path)
    blob = _git(root, "hash-object", "--", path).strip()
    return render_file(path, source, edits, blob, blob_sha(after), old=old), after


def _apply_line(cwd: Path, diff: str) -> subprocess.CompletedProcess[bytes]:
    return _run(cwd, "sh", "-c", APPLY_LINE, stdin=diff.encode())


def _git_diff(root: Path, path: str) -> str:
    """`git diff -U3 --full-index` of the work tree, with the file mode and each hunk's
    function heading left out, as a rename diff writes neither."""
    out = _git(root, "-c", "core.quotePath=false", "diff", "-U3", "--full-index", "--", path)
    out = re.sub(r"^(index \w+\.\.\w+) \d+$", r"\1", out, flags=re.M)
    return re.sub(r"^(@@ -\S+ \+\S+ @@).*$", r"\1", out, flags=re.M)


MODELS = (
    b"class Foo:\n    pass\n\n\ndef foo():\n    return Foo()\n\n\nclass FooBar(Foo):\n    pass\n"
)
USE = b"from pkg.models import Foo, FooBar\n\nitem = Foo()\nother = FooBar()\n"


def test_a_plan_applies_from_a_subdirectory(tmp_path: Path) -> None:
    _repo(tmp_path, {"pkg/models.py": MODELS, "app/use.py": USE})
    models, models_after = _diff(tmp_path, "pkg/models.py")
    use, use_after = _diff(tmp_path, "app/use.py")
    plan = models + use
    assert _run(tmp_path, "git", "apply", "--check", stdin=plan.encode()).returncode == 0

    done = _apply_line(tmp_path / "app", plan)

    assert done.returncode == 0, done.stderr.decode()
    assert (tmp_path / "pkg/models.py").read_bytes() == models_after
    assert (tmp_path / "app/use.py").read_bytes() == use_after
    assert b"class Account:" in models_after and b"def foo():" in models_after
    assert b"class FooBar(Account):" in models_after and b"FooBar()" in use_after
    # --3way stages what it applies; each staged blob is the plan's new blob id.
    for path, after in (("pkg/models.py", models_after), ("app/use.py", use_after)):
        staged = _git(tmp_path, "ls-files", "-s", "--", path).split()[1]
        assert staged == blob_sha(after) == _git(tmp_path, "hash-object", "--", path).strip()


def test_a_crlf_file_keeps_its_line_endings(tmp_path: Path) -> None:
    source = b"class Foo:\r\n    pass\r\n\r\nx = Foo()\r\n"
    _repo(tmp_path, {"m.py": source})
    diff, after = _diff(tmp_path, "m.py")

    assert "-x = Foo()\r\n+x = Account()\r\n" in diff
    assert _apply_line(tmp_path, diff).returncode == 0
    assert (tmp_path / "m.py").read_bytes() == after == source.replace(b"Foo", b"Account")


@pytest.mark.parametrize(
    ("line", "header"), [(10, "@@ -7,4 +7,4 @@"), (8, "@@ -5,6 +5,6 @@"), (1, "@@ -1,4 +1,4 @@")]
)
def test_an_edit_near_the_end_has_no_phantom_context_line(
    tmp_path: Path, line: int, header: str
) -> None:
    lines = [f"v{n} = {n}" for n in range(1, 11)]  # ten lines, the last one newline-ended
    lines[line - 1] = f"v{line} = Foo"
    _repo(tmp_path, {"m.py": ("\n".join(lines) + "\n").encode()})
    diff, after = _diff(tmp_path, "m.py")
    (tmp_path / "m.py").write_bytes(after)

    assert diff.splitlines()[4] == header
    assert diff == _git_diff(tmp_path, "m.py")
    _git(tmp_path, "checkout", "--", "m.py")
    assert _apply_line(tmp_path, diff).returncode == 0
    assert (tmp_path / "m.py").read_bytes() == after


def test_an_edit_off_the_old_name_raises_even_under_python_o() -> None:
    source = b"x = Foo\ny = Foo\n"
    for edits in (
        [(1, 4, 7, "Bar"), (2, 3, 6, "Bar")],  # off by one
        [(2, 4, 7, "Bar"), (1, 4, 7, "Bar")],  # not sorted
        [(1, 4, 7, "Bar"), (1, 4, 7, "Bar")],  # overlapping
        [(3, 4, 7, "Bar")],  # past the last line
        [(0, 4, 7, "Bar")],
        [(1, -3, 7, "Bar")],
    ):
        with pytest.raises(ValueError, match="edit mismatch at m.py:"):
            apply_edits(source, edits, old="Foo", path="m.py")
        with pytest.raises(ValueError, match="edit mismatch at m.py:"):
            render_file("m.py", source, edits, "0" * 40, "1" * 40, old="Foo")
    program = (
        "from server.code.domain.rename.patch import apply_edits\n"
        "try:\n    apply_edits(b'x = Foo\\n', [(1, 3, 6, 'Bar')], old='Foo', path='m.py')\n"
        "except ValueError as e:\n    print(e)\n"
    )
    done = subprocess.run(
        [sys.executable, "-O", "-c", program], capture_output=True, text=True, check=True
    )
    assert done.stdout == "edit mismatch at m.py:1:3\n"


@pytest.mark.parametrize(
    ("source", "markers"),
    [
        (b"a = 1\nb = 2\nx = Foo", 2),  # the changed last line: after its - and its + line
        (b"a = 1\nx = Foo\nb = 2", 1),  # an unchanged last line in the context
        (b"x = Foo", 2),
    ],
)
def test_no_newline_at_end_of_file(tmp_path: Path, source: bytes, markers: int) -> None:
    _repo(tmp_path, {"m.py": source})
    diff, after = _diff(tmp_path, "m.py")
    (tmp_path / "m.py").write_bytes(after)

    assert diff.count("\\ No newline at end of file\n") == markers
    assert diff == _git_diff(tmp_path, "m.py")
    _git(tmp_path, "checkout", "--", "m.py")
    assert _apply_line(tmp_path, diff).returncode == 0
    assert (tmp_path / "m.py").read_bytes() == after


@pytest.mark.parametrize("path", ["my models.py", "naïve/ü.py", "tab\there.py", 'q"uote.py'])
def test_awkward_paths_apply(tmp_path: Path, path: str) -> None:
    _repo(tmp_path, {path: MODELS, "other.py": USE})
    (diff, after), (other, _) = _diff(tmp_path, path), _diff(tmp_path, "other.py")

    assert _run(tmp_path, "git", "apply", "--check", stdin=(diff + other).encode()).returncode == 0
    assert _apply_line(tmp_path, diff + other).returncode == 0
    assert (tmp_path / path).read_bytes() == after
    assert after.count(b"Account") == 3 and b"FooBar" in after


@pytest.mark.parametrize(
    ("changed", "hunks"),
    [
        ((5, 12), 1),  # six unchanged lines between: one hunk, as git merges them
        ((5, 13), 2),  # seven: two hunks
        ((1, 2, 3, 30), 2),
        ((14, 15, 17, 30), 2),
    ],
)
@pytest.mark.parametrize("path", ["m.py", "with space.py", 'q"t.py', "naïve.py"])
def test_hunks_match_git_diff(
    tmp_path: Path, changed: tuple[int, ...], hunks: int, path: str
) -> None:
    lines = [f"line{n} = {n}" for n in range(1, 31)]
    for n in changed:
        lines[n - 1] = f"line{n} = Foo(Foo)"
    _repo(tmp_path, {path: ("\n".join(lines) + "\n").encode()})
    diff, after = _diff(tmp_path, path)
    (tmp_path / path).write_bytes(after)

    assert diff.count("\n@@ ") == hunks
    assert diff == _git_diff(tmp_path, path)


def test_quote_path_is_gits_c_quoting() -> None:
    assert quote_path("a/", "pkg/models.py") == "a/pkg/models.py"
    assert quote_path("a/", "my file.py") == "a/my file.py"
    assert quote_path("a/", "naïve.py") == "a/naïve.py"
    assert quote_path("b/", 'q"t.py') == '"b/q\\"t.py"'
    assert quote_path("a/", "back\\slash") == '"a/back\\\\slash"'
    assert quote_path("a/", "t\tn\nr\rbell\x07del\x7fesc\x1b") == (
        '"a/t\\tn\\nr\\rbell\\adel\\177esc\\033"'
    )


def _check(cwd: Path, as_of: str, old: str) -> subprocess.CompletedProcess[bytes]:
    return _run(cwd, "sh", "-c", local_check(as_of, old))


def test_local_check_lists_the_name_in_changed_and_untracked_files(tmp_path: Path) -> None:
    as_of = _repo(
        tmp_path,
        {"a.py": b"x = 1\n", "same.py": b"Foo = 1\n", "gone.py": b"Foo\n", "b/c.py": b"\n"},
    )
    (tmp_path / "a.py").write_bytes(b"x = 1\ny = Foo()\n")  # modified, tracked
    (tmp_path / "new.py").write_bytes(b"import Foo\n")  # untracked
    (tmp_path / "with space.py").write_bytes(b"z = Foo\n")
    (tmp_path / "foo.js").write_bytes(b"FooBar Foo_ xFoo\nconst y = x$ + 1\n")  # no Foo
    (tmp_path / "gone.py").unlink()  # deleted: not grepped, so no error

    done = _check(tmp_path / "b", as_of, "Foo")

    assert done.stderr == b""
    assert sorted(done.stdout.decode().splitlines()) == [
        "a.py:2:y = Foo()",
        "new.py:1:import Foo",
        "with space.py:1:z = Foo",
    ]
    # -F reads a JavaScript `$` as itself, not as the end of a line.
    assert _check(tmp_path, as_of, "x$").stdout == b"foo.js:2:const y = x$ + 1\n"


def test_local_check_says_when_as_of_is_not_in_the_clone(tmp_path: Path) -> None:
    _repo(tmp_path, {"a.py": b"Foo\n"})
    missing = "0123456789abcdef0123456789abcdef01234567"

    done = _check(tmp_path, missing, "Foo")

    assert done.stdout == b""
    assert done.stderr.decode() == (
        f"loom: {missing} is not in this clone; git fetch, then run this again\n"
    )


@pytest.mark.parametrize(
    ("org", "ns", "old", "new"),
    [
        ("acme", "acme/api", "Foo", "Account"),
        ("acme corp", "it's mine", "$Foo", "naïve"),
        ('o"rg', "a b/c'd", "Foo", "Bar"),
    ],
)
def test_patch_command_quotes_every_value_and_pins_the_symbol(
    org: str, ns: str, old: str, new: str
) -> None:
    target = TargetInfo(
        symbol_id="scip-python python pkg 1.0 `pkg.models`/Foo#",
        qualified_name="pkg.models::Foo",
        kind="class",
        site="pkg/models.py:1",
        tier="scip",
        scope="module",
        old_name=old,
        new_name=new,
    )
    lexer = shlex.shlex(patch_command(org, ns, target), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words = list(lexer)

    pipe = words.index("|")
    assert words[:pipe] == [
        "loom",
        "rename-plan",
        old,
        new,
        "--org",
        org,
        "--namespace",
        ns,
        "--symbol-id",
        target.symbol_id,
        "--patch",
    ]
    assert patch_command(org, ns, target).endswith(f" | {APPLY_LINE}")
