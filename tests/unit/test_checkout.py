"""The checkout facts `loom why` reads: the origin in the form the server derives a
repository's id from (never a credential), the path from the checkout's root, the commit
the lines are read at, and whether the file differs from it; the one rule that reads the
origin's URL and a repository reference a person types without the user info of a URL;
the repository a `--repo` names, never sent with a credential; and the options of the
commands the SDK package serves that take a repository reference, each read by that
rule."""

from __future__ import annotations

import argparse
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from loom import _checkout, cli

from server.code.app.repos import repo_slug
from server.code.domain.index.remote import repo_tag
from tests.unit.git_repo import git


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/Acme/API.git",
        "ssh://git@github.com:22/acme/api",
        "git@github.com:acme/api.git",
        "https://github.com:443/acme/api",
        "https://user:s3cret-token@github.com/acme/api.git",
        "github.com/acme/api",
    ],
)
def test_the_canonical_remote_is_the_one_the_server_hashes(url: str) -> None:
    canonical = _checkout.canonical_remote(url)
    assert canonical == "github.com/acme/api" and "s3cret" not in canonical
    assert repo_tag(url) == repo_tag(canonical)


def test_a_reference_with_no_host_has_no_canonical_remote() -> None:
    assert _checkout.canonical_remote("acme/api") == ""


def test_a_repo_reference_is_sent_without_a_credential() -> None:
    """What `loom why`, `loom catch-up` and `loom runs` send for `--repo`: a URL as its
    host/owner/name, an owner/name or a code namespace as given, and never a URL that
    names no repository, whose user info can be a credential."""
    assert _checkout.repo_reference("https://sam:tok@github.com/acme/api") == "github.com/acme/api"
    assert [_checkout.repo_reference(ref) for ref in ("acme/api", "code-acme", "")] == [
        "acme/api",
        "code-acme",
        "",
    ]
    for bad in ("https://sam:tok@github.com/acme", "sam@github.com"):
        with pytest.raises(ValueError, match="--repo names no repository"):
            _checkout.repo_reference(bad)


# A repository reference as a person types it and as it is read.
TYPED = [
    ("https://ci:made-up@github.com/acme/widgets.git", "https://github.com/acme/widgets.git"),
    ("https://made-up@git.example/api.git", "https://git.example/api.git"),
    (
        "https://ci@corp.example:made-up@git.example/acme/api.git",
        "https://git.example/acme/api.git",
    ),
    ("ssh://git@git.example:2222/acme/api.git", "ssh://git.example:2222/acme/api.git"),
    ("helper::https://ci:made-up@git.example/acme/api", "helper::https://git.example/acme/api"),
    ("a::b::https://ci:made-up@git.example/acme/api", "a::b::https://git.example/acme/api"),
    ("HTTPS://ci:made-up@git.example/acme/api.git", "HTTPS://git.example/acme/api.git"),
    (
        "https://ci%40corp.example:made-up@git.example/acme/api.git",
        "https://git.example/acme/api.git",
    ),
    ("https://ci:made-up@[2001:db8::1]/acme/api.git", "https://[2001:db8::1]/acme/api.git"),
    ("  https://ci:made-up@git.example/acme/api.git ", "https://git.example/acme/api.git"),
    ("acme/widgets", "acme/widgets"),
    (" widgets\n", "widgets"),
    ("repo:0123456789", "repo:0123456789"),
    ("github.com/acme/widgets", "github.com/acme/widgets"),
    ("git@github.com:acme/widgets.git", "git@github.com:acme/widgets.git"),
    ("https://git.example/acme/api@v2.git?x=a@b", "https://git.example/acme/api@v2.git?x=a@b"),
    ("/srv/git/team@corp/api.git", "/srv/git/team@corp/api.git"),
    ("helper::address@thing", "helper::address@thing"),
    ("", ""),
    ("  ", ""),
]


@pytest.mark.parametrize(("typed", "read"), TYPED)
def test_a_typed_reference_is_read_without_the_user_info_of_a_url(typed: str, read: str) -> None:
    """Fails when a reference read holds the user info of a URL with a scheme (its
    authority up to the last `@`, after any remote-helper prefixes too, a percent-encoded
    `@` included) or the white space around it, or when anything else of the value
    changes: the scheme as typed, a host in brackets, a name, an id, a host/owner/name,
    the SSH login name of `user@host:path`, an `@` after the authority, a local path and a
    helper address that is no URL are read as typed. A value of white space alone is read
    as the empty value."""
    assert _checkout.without_user_info(typed) == read


def test_the_host_owner_and_name_of_a_url_are_those_of_the_url_without_its_user_info() -> None:
    """Fails when the host/owner/name of a URL whose user name holds an `@` is not the
    repository's, when the reference `loom why`, `loom catch-up` and `loom runs` send for a
    URL behind a remote-helper prefix, or with a scheme that holds a `-`, differs from the
    one they send for the same URL without user info, or when the owner/name of a URL
    whose path has one part holds a part of its user info."""
    at_in_user = "https://ci@corp.example:made-up@git.example/acme/api.git"
    assert _checkout.canonical_remote(at_in_user) == "git.example/acme/api"
    assert _checkout.repo_reference(at_in_user) == "git.example/acme/api"
    for url in (
        "helper::https://ci:made-up@git.example/acme/api",
        "x-proto://ci:made-up@git.example/acme/api",
    ):
        sent = _checkout.repo_reference(url)
        assert sent == _checkout.repo_reference(url.replace("ci:made-up@", ""))
        assert "ci:" not in sent and "made-up" not in sent
    assert _checkout.owner_name("https://ci:made-up@git.example/api.git") == "git.example/api"


def test_a_typed_url_with_a_path_of_one_part_is_named_by_its_host_and_name() -> None:
    """Fails when the owner/name the server reduces a typed URL whose path has one part
    to, once read, is not its host and its name, the name the server lists such a
    repository by."""
    assert repo_slug(_checkout.without_user_info("https://made-up@git.example/api.git")) == (
        "git.example/api"
    )


def _repository_options(
    parser: argparse.ArgumentParser, command: tuple[str, ...] = ()
) -> Iterator[tuple[str, argparse.Action]]:
    """(command, option) for each option of `parser` and of its subcommands that is
    `--repo` or ends in `-repo`."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from _repository_options(sub, (*command, name))
        elif any(s.endswith("-repo") for s in action.option_strings):
            yield " ".join(command), action


def test_every_option_that_takes_a_repository_reference_reads_it_by_the_one_rule() -> None:
    """Fails when an option of a command the SDK package serves (`cli.build_parser()`)
    named `--repo`, or whose name ends in `-repo`, is declared without
    `type=_checkout.without_user_info`, or when the commands that take one are not the
    ones listed here: a new one is declared the same way and added. An option that names
    a repository under another spelling is not seen here, nor is a command the server
    package adds to the `loom` program."""
    options = list(_repository_options(cli.build_parser()))
    assert {command for command, _ in options} == {
        "catch-up",
        "docs check",
        "docs confirm",
        "docs covering",
        "docs enable",
        "docs protect",
        "docs stale",
        "docs unprotect",
        "pr decisions",
        "runs",
        "skill save",
        "why",
    }
    read = _checkout.without_user_info
    assert [command for command, option in options if option.type is not read] == []


def _origin(tmp_path: Path, url: str) -> Path:
    """A checkout with no commit whose origin is `url`; nothing is fetched."""
    work = tmp_path / "work"
    git(tmp_path, "init", "-b", "main", str(work))
    git(work, "remote", "add", "origin", url)
    return work


NAMED = "https://git.example/acme/api.git"
# An origin as git prints it, what `origin_repo` returns for it, and whether the server
# derives one repository id from both: a URL with one `@` and no helper prefix. Each path
# has two parts, so the server reduces both to one owner/name.
WITH_USER_INFO = [
    ("https://ci:made-up@git.example/acme/api.git", NAMED, True),
    ("https://made-up@git.example/acme/api.git", NAMED, True),
    ("https://ci@corp.example:made-up@git.example/acme/api.git", NAMED, False),
    (
        "HTTPS://ci:made-up@Git.Example:8443/Acme/Api.git/",
        "HTTPS://Git.Example:8443/Acme/Api.git/",
        True,
    ),
    ("ssh://git@git.example:2222/acme/api.git", "ssh://git.example:2222/acme/api.git", True),
    ("a::b::https://ci:made-up@git.example/acme/api", "a::b::https://git.example/acme/api", False),
    (
        "helper::https://ci:made-up@git.example/acme/api",
        "helper::https://git.example/acme/api",
        False,
    ),
]
HELPER = WITH_USER_INFO[-1][0]
FORMS = [
    "user-and-password",
    "user",
    "at-in-user",
    "case-and-port",
    "ssh-login",
    "two-helper-prefixes",
    "helper-prefix",
]


@pytest.mark.parametrize(("url", "returned", "same_id"), WITH_USER_INFO, ids=FORMS)
def test_the_origin_is_read_without_the_user_info_of_its_url(
    tmp_path: Path, url: str, returned: str, same_id: bool
) -> None:
    """Fails when the origin read holds the user info of a URL with a scheme (its
    authority up to the last `@`, after any remote-helper prefixes too), when anything
    else of the URL differs from what git prints, or when the server would reduce the
    value returned to another owner/name, which `code.repos` matches, or derive another
    repository id from it."""
    assert _checkout.origin_repo(str(_origin(tmp_path, url))) == returned
    assert repo_slug(returned) == repo_slug(url) == "acme/api"
    if same_id:
        assert repo_tag(returned) == repo_tag(url)


def test_an_origin_with_a_path_of_one_part_is_named_by_its_host_and_name(tmp_path: Path) -> None:
    """Fails when the origin read of a URL whose path has one part holds its login, or
    when the owner/name the server reduces the value returned to is not the host and the
    name. The server reduces the URL as git prints it to the login with the host, so a
    path of one part is where the owner/name of the two differs."""
    url = "ssh://git@git.example/api.git"
    returned = _checkout.origin_repo(str(_origin(tmp_path, url)))
    assert returned == "ssh://git.example/api.git"
    assert repo_slug(returned) == "git.example/api"
    assert repo_slug(url) == "git@git.example/api"


def test_an_origin_with_no_scheme_or_no_user_info_is_read_as_git_prints_it(tmp_path: Path) -> None:
    """Fails when a URL with no user info changes, when the cut reaches an `@` after the
    authority (in the path or the query of a URL with a scheme), when the SSH login name
    of `user@host:path`, an `@` in a local path or a helper address that is no URL is cut,
    or when a checkout without an origin reads one."""
    work = _origin(tmp_path, NAMED)
    for url in (
        NAMED,
        "file:///srv/git/team@corp/api.git",
        "https://git.example/acme/api@v2.git?x=a@b",
        "git@git.example:acme/api.git",
        "/srv/git/team@corp/api.git",
        "ext::ssh git@git.example %S /acme/api.git",
        "helper::address@thing",
    ):
        git(work, "remote", "set-url", "origin", url)
        assert _checkout.origin_repo(str(work)) == url
    git(work, "remote", "remove", "origin")
    assert _checkout.origin_repo(str(work)) == ""


def _repo(tmp_path: Path) -> Path:
    """A checkout with one commit, which its origin's default branch holds."""
    work = tmp_path / "work"
    git(tmp_path, "init", "-b", "main", str(work))
    (work / "src").mkdir()
    (work / "src" / "a.py").write_text("one\ntwo\n")
    git(work, "add", ".")
    git(work, "commit", "-m", "first")
    git(work, "remote", "add", "origin", "https://user:tok@example.com/Acme/Api.git")
    # the remote branch and origin/HEAD, as a clone sets them
    git(work, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(work, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return work


def test_find_reads_the_checkout_and_names_no_credential(tmp_path: Path) -> None:
    work = _repo(tmp_path)
    found = _checkout.find(str(work / "src"))
    assert found is not None
    assert found.remote == "example.com/acme/api" and found.branch == "main"
    assert found.head_sha == git(work, "rev-parse", "HEAD").strip()
    assert Path(found.root).resolve() == work.resolve()
    assert _checkout.find(str(tmp_path)) is None


def test_the_remote_find_reads_holds_no_user_info(tmp_path: Path) -> None:
    """Fails when the remote of an origin whose user name holds an `@` is not the
    repository's host/owner/name, or when the remote of an origin behind a remote-helper
    prefix holds a part of its user info."""
    work = _repo(tmp_path)
    for url, _, _ in (WITH_USER_INFO[0], WITH_USER_INFO[2]):
        git(work, "remote", "set-url", "origin", url)
        found = _checkout.find(str(work))
        assert found is not None and found.remote == "git.example/acme/api"
    git(work, "remote", "set-url", "origin", HELPER)
    found = _checkout.find(str(work))
    assert found is not None and "made-up" not in found.remote


def test_the_push_remote_is_the_one_git_pushes_the_branch_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the remote a branch is pushed to is not the one git resolves for a push
    (the `branch.<name>.remote` that `git push -u` sets, a `pushRemote` over it, either a
    URL in place of a remote's name) at its push URL and without its user info, or when a
    branch with no remote reads one."""
    # a host's `remote.pushDefault` would name the remote of a branch that sets none
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    work = _repo(tmp_path)
    root = str(work)
    assert _checkout.push_remote(root, "main") == ""  # never pushed with -u
    git(work, "config", "branch.main.remote", ".")  # tracks a local branch
    assert _checkout.push_remote(root, "main") == ""
    git(work, "remote", "add", "me", "https://ci:made-up@github.com/Me/api.git")
    git(work, "config", "branch.main.remote", "me")
    assert _checkout.push_remote(root, "main") == "github.com/me/api"
    git(work, "config", "branch.main.pushRemote", "origin")
    assert _checkout.push_remote(root, "main") == "example.com/acme/api"
    git(work, "config", "--unset", "branch.main.pushRemote")
    git(work, "config", "branch.main.remote", "https://ci:made-up@github.com/Them/api.git")
    assert _checkout.push_remote(root, "main") == "github.com/them/api"
    git(work, "config", "branch.main.remote", "me")
    git(work, "remote", "set-url", "--push", "me", "git@github.com:you/api.git")
    assert _checkout.push_remote(root, "main") == "github.com/you/api"


def test_a_path_is_read_from_the_directory_given(tmp_path: Path) -> None:
    work = _repo(tmp_path)
    found = _checkout.find(str(work))
    assert found is not None
    assert _checkout.relative_path(found, "a.py", cwd=str(work / "src")) == "src/a.py"
    assert _checkout.relative_path(found, str(work / "src" / "gone.py")) == "src/gone.py"
    with pytest.raises(ValueError):
        _checkout.relative_path(found, "../elsewhere.py", cwd=str(work))


def test_the_pushed_commit_is_head_once_pushed_and_the_fork_point_before(tmp_path: Path) -> None:
    work = _repo(tmp_path)
    found = _checkout.find(str(work))
    assert found is not None
    pushed = git(work, "rev-parse", "HEAD").strip()
    assert _checkout.pushed_commit(found) == pushed
    (work / "src" / "a.py").write_text("one\ntwo\nthree\n")
    git(work, "commit", "-am", "local")
    assert _checkout.pushed_commit(found) == pushed


def test_with_no_default_branch_known_the_pushed_commit_is_where_the_upstream_meets_head(
    tmp_path: Path,
) -> None:
    """`git remote add` then `git push -u` leaves no `origin/HEAD`: the branch's upstream
    names the pushed commit."""
    work = _repo(tmp_path)
    git(work, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    git(work, "update-ref", "refs/remotes/origin/feature", "HEAD")
    git(work, "branch", "--set-upstream-to", "origin/feature")
    found = _checkout.find(str(work))
    assert found is not None
    pushed = git(work, "rev-parse", "HEAD").strip()
    (work / "src" / "a.py").write_text("one\ntwo\nthree\n")
    git(work, "commit", "-am", "local")
    assert _checkout.pushed_commit(found) == pushed
    git(work, "branch", "--unset-upstream")
    assert _checkout.pushed_commit(found) == ""


def test_differs_counts_edits_and_local_commits(tmp_path: Path) -> None:
    work = _repo(tmp_path)
    found = _checkout.find(str(work))
    assert found is not None
    pushed = git(work, "rev-parse", "HEAD").strip()
    assert not _checkout.differs(found, "src/a.py", pushed)
    (work / "src" / "a.py").write_text("one\nTWO\n")
    assert _checkout.differs(found, "src/a.py", pushed)
    git(work, "commit", "-am", "local")
    assert _checkout.differs(found, "src/a.py", pushed)
    assert not _checkout.differs(found, "src/a.py", "--output=x")
