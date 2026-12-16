from __future__ import annotations

import pytest

from server.code.domain.index.remote import (
    parse_remote,
    repo_key,
    without_user_info,
    written_ref,
)


@pytest.mark.parametrize(
    ("value", "repo", "url", "provider"),
    [
        ("acme/widget", "acme/widget", "https://github.com/acme/widget.git", "github"),
        (
            "https://github.com/acme/widget.git",
            "acme/widget",
            "https://github.com/acme/widget.git",
            "github",
        ),
        (
            "https://gitlab.com/acme/platform/widget",
            "gitlab.com/acme/platform/widget",
            "https://gitlab.com/acme/platform/widget.git",
            "gitlab",
        ),
        (
            "git@bitbucket.org:acme/widget.git",
            "bitbucket.org/acme/widget",
            "git@bitbucket.org:acme/widget.git",
            "bitbucket",
        ),
        (
            "ssh://git@git.example.com:2222/team/widget",
            "git.example.com/team/widget",
            "ssh://git@git.example.com:2222/team/widget.git",
            "git",
        ),
    ],
)
def test_parse_remote(value: str, repo: str, url: str, provider: str) -> None:
    got = parse_remote(value)
    assert (got.repo, got.url, got.provider) == (repo, url, provider)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "./repo",
        "/srv/repo",
        "file:///srv/repo",
        "https://token@example.com/a/b",
        "https://x/a/../b",
        "acme/.git",
        "acme/.GIT",
        "https://github.com/acme/.GIT",
        "https://github.com/acme/./widget",
        "https://github.com/acme/%2e/widget",
        "https://github.com/acme/x/%2E%2E/widget",
        "https://github.com/acme//widget",
        "https://\uff47ithub.com/acme/widget",
        "git@\uff47ithub.com:acme/widget.git",
        "https://github%2ecom/acme/widget",
    ],
)
def test_parse_remote_refuses_unsafe_or_local_values(value: str) -> None:
    with pytest.raises(ValueError):
        parse_remote(value)


def test_an_absolute_scp_path_is_kept_as_given() -> None:
    got = parse_remote("git@git.example.com:/srv/team/widget.git")
    assert got.url == "git@git.example.com:/srv/team/widget.git"
    assert got.repo == "git.example.com/srv/team/widget"


def test_a_www_github_remote_parses_as_before() -> None:
    """Rows stored with this spelling keep their provider, slug and mirror."""
    from tests.unit.code_fixtures import repo_config

    got = parse_remote("https://www.github.com/acme/widget")
    assert (got.repo, got.url, got.provider) == (
        "www.github.com/acme/widget",
        "https://www.github.com/acme/widget.git",
        "git",
    )
    cfg = repo_config(repo=got.repo, git_remote=got.url)
    assert cfg.provider == "git"  # no GitHub API call with a www slug


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/acme/widget.git",
        "https://github.com/Acme/Widget",
        "https://www.github.com/acme/widget/",
        "https://github.com./acme/widget.GIT",
        "https://github.com:443/acme/widget",
        "ssh://git@ssh.github.com:443/acme/widget.git",
        "ssh://git@github.com:22/acme/widget",
        "git@github.com:acme/widget.git",
        "git@www.github.com:/acme/widget",
        "https://github.com/acme/wid%67et",
        "https://github.com/acme/./widget",
        "https://github.com/acme/%2e/widget",
        "https://github.com/acme/other/%2e%2e/widget",
        "https://github.com/acme//widget",
        "https://\uff47ithub.com/acme/widget",  # fullwidth g
        "https://\uff47ithub.com./acme/widget",  # and a trailing dot
    ],
)
def test_every_spelling_of_a_github_remote_has_one_key(remote: str) -> None:
    assert repo_key("", remote) == repo_key("acme/widget", "") == "github.com/acme/widget"


def test_keys_tell_repositories_and_hosts_apart() -> None:
    assert repo_key("acme/widget", "") != repo_key("other/widget", "")
    assert repo_key("group/tool", "https://gitlab.com/group/tool.git") == "gitlab.com/group/tool"
    assert repo_key("group/tool", "") != repo_key("", "https://gitlab.com/group/tool")
    # every host's path is compared without case
    assert repo_key("", "https://git.example.com/Team/Widget") == "git.example.com/team/widget"
    # a non-default port tells two servers on one host apart; 80, 443 and 22 do not
    assert repo_key("", "https://git.example.com:8443/t/w") == "git.example.com:8443/t/w"
    assert repo_key("", "http://git.example.com:80/t/w") == "git.example.com/t/w"
    # a local path or file:// mirror leaves the entry's repo to decide
    assert repo_key("acme/widget", "/srv/mirrors/widget.git") == "github.com/acme/widget"
    assert repo_key("acme/widget", "file:///srv/mirrors/widget.git") == "github.com/acme/widget"
    mirrored = repo_key("git.example.com/tool", "/srv/mirrors/tool.git")
    assert mirrored == repo_key("", "https://git.example.com/tool.git") == "git.example.com/tool"
    # a host taken from the entry's repo folds as a remote's host does
    assert repo_key("www.github.com/acme/widget", "/srv/m.git") == "github.com/acme/widget"
    assert repo_key("GitLab.example.com./g/t", "/srv/m.git") == "gitlab.example.com/g/t"
    assert repo_key("github.com:443/acme/widget", "/srv/m.git") == "github.com/acme/widget"
    assert repo_key("git.example.com:8443/t", "/srv/m.git") == "git.example.com:8443/t"
    # the other hosts' ssh-over-443 names and any port
    assert repo_key("", "ssh://git@altssh.gitlab.com:443/g/t.git") == "gitlab.com/g/t"
    assert repo_key("", "ssh://git@altssh.bitbucket.org:443/a/w") == "bitbucket.org/a/w"
    assert repo_key("", "https://www.gitlab.com/g/t") == "gitlab.com/g/t"
    assert repo_key("", "https://www.bitbucket.org/a/w.git") == "bitbucket.org/a/w"
    assert repo_key("", "https://bitbucket.org:8443/a/w") == "bitbucket.org/a/w"


@pytest.mark.parametrize(
    ("ref", "shown"),
    [
        ("acme/billing", "acme/billing"),
        (" repo:0123456789 ", "repo:0123456789"),
        ("https://user:token@github.com/acme/billing.git", "github.com/acme/billing"),
        ("git@github.com:acme/billing.git", "github.com/acme/billing"),
        ("https://user:token@git.example.com:8443/acme", "git.example.com/acme"),
        ("user:token@git.example.com/acme", "git.example.com/acme"),
        ("https://user:token@git.example.com", "git.example.com"),
    ],
)
def test_a_written_ref_keeps_no_scheme_or_user_info(ref: str, shown: str) -> None:
    """Shown back in an answer, a reference keeps no credentials, also when it names no
    owner/name."""
    assert written_ref(ref) == shown


# The same forms as the Python SDK's cases (tests/unit/test_checkout.py) and the plugins'
# (integrations/claude-code-plugin/tests/code-shunt.test.mjs): the three hold one rule.
# The plugins' cases hold the last two rows too: an empty user info, and white space
# around the value.
@pytest.mark.parametrize(
    ("remote", "read"),
    [
        ("https://ci:made-up@git.example/acme/api.git", "https://git.example/acme/api.git"),
        ("https://made-up@git.example/api.git", "https://git.example/api.git"),
        (
            "https://ci@corp.example:made-up@git.example/acme/api.git",
            "https://git.example/acme/api.git",
        ),
        (
            "HTTPS://ci:made-up@Git.Example:8443/Acme/Api.git/",
            "HTTPS://Git.Example:8443/Acme/Api.git/",
        ),
        ("ssh://git@git.example:2222/acme/api.git", "ssh://git.example:2222/acme/api.git"),
        ("helper::https://ci:made-up@git.example/acme/api", "helper::https://git.example/acme/api"),
        ("a::b::https://ci:made-up@git.example/acme/api", "a::b::https://git.example/acme/api"),
        ("https://@git.example/acme/api.git", "https://git.example/acme/api.git"),
        ("  https://ci:made-up@git.example/acme/api.git \n", "https://git.example/acme/api.git"),
    ],
)
def test_a_remote_is_read_without_the_user_info_of_a_url_with_a_scheme(
    remote: str, read: str
) -> None:
    """Fails when a checkout's remote is read with the user info of a URL with a scheme
    (its authority up to the last `@`, an empty user info too, after any remote-helper
    prefixes and after white space before the value), or when anything else of the URL
    changes."""
    assert without_user_info(remote) == read


@pytest.mark.parametrize(
    "remote",
    [
        "https://git.example/acme/api.git",
        "git@git.example:acme/api.git",
        "file:///srv/git/team@corp/api.git",
        "https://git.example/acme/api@v2.git?x=a@b",
        "/srv/git/team@corp/api.git",
        "ext::ssh git@git.example %S /acme/api.git",
        "helper::address@thing",
        "",
    ],
)
def test_a_remote_with_no_scheme_or_no_user_info_is_read_as_given(remote: str) -> None:
    """Fails when a URL with no user info changes, when the cut reaches an `@` after the
    authority (in the path or the query), or when the SSH login name of `user@host:path`,
    an `@` in a local path or a helper address that is no URL is cut."""
    assert without_user_info(remote) == remote
