"""The key `code.repos` matches a candidate and a configured entry by (`repo_slug`): the
last two parts of the registry's reduction of a remote (`remote_parts`), where a value
with no `:` before its first `/` is a path and holds no login. The key of a URL that
starts with a scheme and names a path, or of `user@host:path`, holds neither its port
nor its login, a `:` after the host stays in the owner or the name it stands in, and
for a reference with a repository identity that is no path with an `@` in its first
part the key is the name the Python client gives a checkout (`owner_name`). A key
whose owner holds no `:` outside a host in brackets, that does not end in `.git`,
written with an `i` or with a dotless one (U+0131), and that has no white space at
either end is its own key, so it names the entry it is the key of. The values swept are
the shared table of reference forms (tests/fixtures/repo_reference_rows.json) and the
rows of `KEYS`."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from loom import _checkout

from server.code.api.models_repos import CodeReposInput
from server.code.app import repo_scope
from server.code.app import repos as repos_mod
from server.code.app.repos import repo_slug
from server.code.domain.index.remote import identity_parts, parse_remote, remote_parts
from tests.unit import code_registry_fake

_TABLE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "repo_reference_rows.json").read_text(
        encoding="utf-8"
    )
)
SHARED = [value for row in _TABLE["rows"] for value in row] + [
    ref for ref, _ in _TABLE["identities"]
]

# A repository whose URL has a port or a login, one that holds an `@` too, and a path of
# one part.
ONE_PART = [
    "https://git.example:8443/api.git",
    "ssh://git@git.example:2222/api.git",
    "git@git.example:api.git",
    "ci@corp@git.example:api.git",
]

LAST_TWO = "the last two parts of the reduction"
PORT = "a port is no owner"
LOGIN = "the login before a host is no part of a key"
SUFFIX = "`.git` is dropped in any letter case"
INVISIBLE = "a character that renders as nothing is dropped"
HOST_ALONE = "a host alone has no key"
COLON = "a `:` ends the host only before the first `/` that follows it"
BRACKETS = "a host in brackets is one part with the `:` it holds"
PATH = "a value with no `:` before its first `/` is a path, and a path holds no login"
NO_IDENTITY = "a value with no repository identity is keyed by the same two parts"
# Each value whose key is pinned: the key, and the class of the value. A swept value
# that has no row here has a repository identity, and its key is the last two parts of
# it (the test of identities below).
KEYS: dict[str, tuple[str, str]] = {
    "https://git.example/api.git": ("git.example/api", LAST_TWO),
    "https://git.example:8443/acme/api.git": ("acme/api", LAST_TWO),
    "git@git.example:acme/api.git": ("acme/api", LAST_TWO),
    "https://git.example/group/sub/api.git": ("sub/api", LAST_TWO),
    "acme/api": ("acme/api", LAST_TWO),
    "Acme/Api": ("acme/api", LAST_TWO),
    " acme/api ": ("acme/api", LAST_TWO),
    "acme/api.git": ("acme/api", LAST_TWO),
    "acme/api/": ("acme/api", LAST_TWO),
    "acme/api.git/": ("acme/api", LAST_TWO),
    "acme/api.git.git": ("acme/api.git", LAST_TWO),
    "acme//api": ("acme/api", LAST_TWO),
    "git.example/acme/api": ("acme/api", LAST_TWO),
    "git.example:8443/acme/api": ("acme/api", LAST_TWO),
    "git.example:api": ("git.example/api", LAST_TWO),
    "git.example/api": ("git.example/api", LAST_TWO),
    "my org/my repo": ("my org/my repo", LAST_TWO),
    "acme / api": ("acme / api", LAST_TWO),
    "acme/my api": ("acme/my api", LAST_TWO),
    # White space is stripped at the ends of the value alone: at an end of a part that
    # is no end of the value it stays in the key.
    "git.example/ acme/api": (" acme/api", LAST_TWO),
    "acme/api /": ("acme/api ", LAST_TWO),
    "api": ("", LAST_TWO),
    "": ("", LAST_TWO),
    "/srv/git/acme/api.git": ("acme/api", LAST_TWO),
    "file:///srv/git/acme/api.git": ("acme/api", LAST_TWO),
    "ci@git.example/acme/api": ("acme/api", LAST_TWO),
    # A `:` in the name stays in it, with a host before the owner or without one.
    "https://git.example/acme/api:v2": ("acme/api:v2", COLON),
    "git.example/acme/api:v2": ("acme/api:v2", COLON),
    "acme/api:v2": ("acme/api:v2", COLON),
    "https://git.example:8443/api.git": ("git.example/api", PORT),
    "ssh://git@git.example:2222/api.git": ("git.example/api", PORT),
    "ssh://git.example:2222/api.git": ("git.example/api", PORT),
    "git.example:8443/api": ("git.example/api", PORT),
    # With no scheme and no `/`, the digits after the `:` are a path, never a port.
    "git.example:2222": ("git.example/2222", LAST_TWO),
    "https://git.example:8443/api/": ("git.example/api", PORT),
    # In `login@host:path` the digits after the `:` are an owner, never a port.
    "git@git.example:2222/api.git": ("2222/api", LAST_TWO),
    "git@git.example:api.git": ("git.example/api", LOGIN),
    "ci@corp@git.example:api.git": ("git.example/api", LOGIN),
    "ssh://git@git.example/api.git": ("git.example/api", LOGIN),
    "https://made-up@git.example/api.git": ("git.example/api", LOGIN),
    "ci:made-up@git.example/api": ("git.example/api", LOGIN),
    "acme/api.GIT": ("acme/api", SUFFIX),
    "https://git.example/acme/api.g\u0131t": ("acme/api", SUFFIX),
    # One suffix is dropped: the one before it, written with a dotless `\u0131`, stays.
    "acme/api.g\u0131t.git": ("acme/api.g\u0131t", SUFFIX),
    "https://git.example/\u200bacme/api.git\u2060": ("acme/api", INVISIBLE),
    "\ufeffacme/api": ("acme/api", INVISIBLE),
    "https://git.example/": ("", HOST_ALONE),
    "https://git.example": ("", HOST_ALONE),
    "https://v2.git": ("", HOST_ALONE),
    "ssh://v2.git": ("", HOST_ALONE),
    "https://h": ("", HOST_ALONE),
    # The port a URL ends with is no name.
    "https://git.example:8443": ("", HOST_ALONE),
    # Read without its user info (`without_user_info`), each is a URL with a host alone.
    "https://git.example:made-up/acme/api@v2.git": ("", HOST_ALONE),
    "ssh://git@git.example:acme/api@v2.git": ("", HOST_ALONE),
    "https://a:b@c:d@e:f/g@h": ("", HOST_ALONE),
    # What stands before the `@` is read as a login, and a host is all that is left.
    "helper::address@thing": ("", HOST_ALONE),
    "https://[2001:db8::1]/api.git": ("[2001:db8::1]/api", BRACKETS),
    "https://[2001:db8::1]:8443/api.git": ("[2001:db8::1]/api", BRACKETS),
    # No host stands before the first `:` of a value with no scheme and no login: what
    # stands before it is read as one.
    "acme:team/api:v2": ("team/api:v2", COLON),
    "https://git.example/acme:team/api:v2": ("acme:team/api:v2", COLON),
    "git@git.example:acme/api:v2": ("acme/api:v2", COLON),
    # In `login@host:path` digits after a `:` are a part of the path, never a port.
    "git@git.example:acme/api:80/x": ("api:80/x", COLON),
    # A remote-helper prefix is no part of the reduction: the port of the URL is dropped.
    "helper::https://git.example:8443/api": ("git.example/api", PORT),
    # A scheme is a name of letters, digits, `+`, `.` and `-` that starts with a letter,
    # a digit or a `+`: the port of its URL is dropped too.
    "x-proto://git.example:8443/api": ("git.example/api", PORT),
    # An `@` in the first part of a path is a character of the owner.
    "acme@corp/api": ("acme@corp/api", PATH),
    "Acme@Corp/Api.git": ("acme@corp/api", PATH),
    "team@corp/api": ("team@corp/api", PATH),
    "ci@git.example/api": ("ci@git.example/api", PATH),
    "git.example/acme@corp/api": ("acme@corp/api", NO_IDENTITY),
    "https://git.example/acme@corp/api.git": ("acme@corp/api", NO_IDENTITY),
    "https://git.example/acme@corp/api": ("acme@corp/api", NO_IDENTITY),
    "/srv/git/team@corp/api.git": ("team@corp/api", NO_IDENTITY),
    "file:///srv/git/team@corp/api.git": ("team@corp/api", NO_IDENTITY),
    "acme/api@v2": ("acme/api@v2", NO_IDENTITY),
    "https://git.example/acme/api@v2": ("acme/api@v2", NO_IDENTITY),
    "git.example/acme/api@v2": ("acme/api@v2", NO_IDENTITY),
    "https://git.example:8443/acme/api@v2.git": ("acme/api@v2", NO_IDENTITY),
    "https://git.example:/acme/api@v2.git": ("acme/api@v2", NO_IDENTITY),
    "https://[2001:db8::1]/acme/api@v2.git": ("acme/api@v2", NO_IDENTITY),
    "https://[2001:db8::1]:8443/acme/api@v2.git": ("acme/api@v2", NO_IDENTITY),
    "https://git.example/acme:team/corp@v2/api.git": ("corp@v2/api", NO_IDENTITY),
    "https://git.example/acme/api@v2.git?x=a@b": ("acme/api@v2.git?x=a@b", NO_IDENTITY),
    "https://git.example/acme/api.git?name=made-up": ("acme/api.git?name=made-up", NO_IDENTITY),
    "https://git.example/acme/api#made-up": ("acme/api#made-up", NO_IDENTITY),
    "git.example/acme/api?name=made-up": ("acme/api?name=made-up", NO_IDENTITY),
    "git.example/acme/api#made-up": ("acme/api#made-up", NO_IDENTITY),
    "https://git.example/acme/api/tree?name=made-up": ("api/tree?name=made-up", NO_IDENTITY),
    "ci:made/up/more@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "ci:made/up@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "https://ci:/made/up@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "https://ci:123/ma/de/up@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "https://made/up@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "https://made/up@git.example/api": ("up@git.example/api", NO_IDENTITY),
    "https:///ci:made-up@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "https:/made-up@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "https:/ci:made-up@git.example/acme/api": ("acme/api", NO_IDENTITY),
    "https://git.example/ci:made/up@other.example/acme/api": ("acme/api", NO_IDENTITY),
    "https://proxy.example/https://ci:made-up@git.example/acme/api.git": ("acme/api", NO_IDENTITY),
    "ci@@/acme/api": ("acme/api", NO_IDENTITY),
    "  ": ("", NO_IDENTITY),
    " \u200b ": ("", NO_IDENTITY),
    # A path on the machine, in each form the shared table holds.
    "FILE:///srv/git/acme/api.git": ("acme/api", NO_IDENTITY),
    "f\u0131le:///srv/git/acme/api.git": ("acme/api", NO_IDENTITY),
    "F\u0130LE:///srv/git/acme/api.git": ("acme/api", NO_IDENTITY),
    "helper::/srv/git/acme/api.git": ("acme/api", NO_IDENTITY),
    "helper::file:///srv/git/acme/api.git": ("acme/api", NO_IDENTITY),
    "../acme/api.git": ("acme/api", NO_IDENTITY),
    "./git/acme/api": ("acme/api", NO_IDENTITY),
    "~/git/acme/api": ("acme/api", NO_IDENTITY),
    "//corp/acme/api": ("acme/api", NO_IDENTITY),
    "C:/Users/ci/acme/api": ("acme/api", NO_IDENTITY),
    "\u017f:/srv/acme/api": ("acme/api", NO_IDENTITY),
    "\u0130:/srv/acme/api": ("acme/api", NO_IDENTITY),
    "\u0131:/srv/acme/api": ("acme/api", NO_IDENTITY),
    "\u212a:/srv/acme/api": ("acme/api", NO_IDENTITY),
    "ci@/srv/git/acme/api.git": ("acme/api", NO_IDENTITY),
    "ci@./git/acme/api": ("acme/api", NO_IDENTITY),
    "ci@../acme/api": ("acme/api", NO_IDENTITY),
    "ci@~/git/acme/api": ("acme/api", NO_IDENTITY),
    "C:\\Users\\ci@corp/acme/api": ("acme/api", NO_IDENTITY),
    "\\Users\\ci@corp/acme/api": ("acme/api", NO_IDENTITY),
    "\\\\corp\\share\\ci@team/acme/api": ("acme/api", NO_IDENTITY),
    # A `\\` in a part of the reduction.
    "git.example/acme/api\\1234": ("acme/api\\1234", NO_IDENTITY),
    # A percent-encoded `@`, `?` or `#` in a part of the reduction.
    "ssh://ci:made-up%40git.example/acme/api.git": ("acme/api", NO_IDENTITY),
    "https://ci:made-up%40git.example/acme/api.git": ("acme/api", NO_IDENTITY),
    "ci%40git.example:acme/api.git": ("acme/api", NO_IDENTITY),
    "https://git.example/acme/api%3Fmade-up": ("acme/api%3fmade-up", NO_IDENTITY),
    "git.example/acme/api%3fmade-up": ("acme/api%3fmade-up", NO_IDENTITY),
    "https://git.example/acme/api%23made-up": ("acme/api%23made-up", NO_IDENTITY),
    "git.example/acme/api%40team": ("acme/api%40team", NO_IDENTITY),
    "https://git.example/acme/api/team%40made-up": ("api/team%40made-up", NO_IDENTITY),
    "acme/api%3Fteam": ("acme/api%3fteam", NO_IDENTITY),
    # A user info written with no scheme before a host in brackets.
    "ci@corp:made-up@[2001:db8::1]/acme/api": ("acme/api", NO_IDENTITY),
    # No host stands before the `:` that ends the host part.
    "https://:git.example:8443/acme/api": ("acme/api", NO_IDENTITY),
    "https://:8443/git.example:acme/api/team": ("api/team", NO_IDENTITY),
    # The first part holds a `:` before text in brackets it does not start with.
    "https://:acme:[team]/api/team": ("api/team", NO_IDENTITY),
}
SWEPT = list(dict.fromkeys([*SHARED, *KEYS]))
_PATHS = [value for value, (_, why) in KEYS.items() if why == PATH]

# Each swept value whose key is read as another key, and that key: a key whose owner
# holds a `:` outside a host in brackets is read as a host and a path, or as a host and
# a port, one that ends in `.git` loses the suffix, and one with white space at an end
# loses that white space.
# The pattern that drops `.git` in any letter case reads a dotless `\u0131` as an `i`,
# so a key that ends in `.g\u0131t` loses a suffix too. Its key names no entry: such a
# repository is named by the value its entry holds, by its `repo:<id>` or by its code
# namespace.
READ_AGAIN = {
    "https://git.example/acme:team/api:v2": "team/api:v2",
    "https://git.example/acme:team/api.git": "team/api",
    "https://[2001:db8::1]:8443/acme:team/api.git": "team/api",
    "git.example/acme:1234/api": "acme/api",
    "git.example:acme:1234/api": "acme/api",
    "git@git.example:acme/api:80/x": "api/x",
    "acme/api.git.git": "acme/api",
    "acme/api.g\u0131t.git": "acme/api",
    "git.example/ acme/api": "acme/api",
    "acme/api /": "acme/api",
}


@pytest.mark.parametrize("configured", ONE_PART)
def test_an_entry_configured_by_a_url_with_a_path_of_one_part_is_found_by_host_and_name(
    configured: str,
) -> None:
    """Fails when an entry configured by a URL with a port or a login and a path of one
    part is not matched by the candidate the Python client names its checkout by: the
    host and the name."""
    candidate = _checkout.owner_name(configured)
    assert candidate == "git.example/api"
    slugs = repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[candidate]))
    assert slugs == ["git.example/api"]
    entry = SimpleNamespace(repo=configured)
    assert repos_mod._rows_for([entry], slugs[0]) == [entry], repo_slug(configured)


@pytest.mark.parametrize("configured", ONE_PART)
def test_the_trunk_of_such_an_entry_is_found_by_host_and_name(
    monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    """Fails when the trunk code namespace of a repository configured by a URL with a
    port or a login and a path of one part is not found by its host and name, the
    match `repo_trunk` shares with `code.repos`, or when a port and the name find it:
    an entry has one key."""
    code_registry_fake.configure(
        monkeypatch, code_registry_fake.entry("code-api", configured, configured)
    )
    assert repo_scope.repo_trunk("acme", "git.example/api")[0] == "code-api"
    for port in ("8443", "2222"):
        assert repo_scope.repo_trunk("acme", f"{port}/api") == ("", "")


def test_two_entries_on_two_ports_of_one_host_share_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two entries configured by URLs on two ports of one host, each with the
    same path of one part, have two keys: a candidate `host/name` matches both, and a
    read that resolves one repository (`repo_trunk`) takes the first configured."""
    first = code_registry_fake.entry("code-api-8443", ONE_PART[0], ONE_PART[0])
    other = "https://git.example:2222/api.git"
    second = code_registry_fake.entry("code-api-2222", other, other)
    code_registry_fake.configure(monkeypatch, first, second)
    assert repos_mod._rows_for([first, second], "git.example/api") == [first, second]
    assert repo_scope.repo_trunk("acme", "git.example/api")[0] == "code-api-8443"


def test_the_entry_of_an_owner_of_digits_is_found_by_the_name_of_its_checkout() -> None:
    """Fails when the name the Python client gives a checkout whose origin is written
    `login@host:path` with an owner of digits alone does not find the entry
    `code.repo.add` stores for that remote and one configured by its owner/name, or
    finds an entry whose `repo` is such a remote with another owner."""
    origin = "git@git.example:1234/api.git"
    candidate = _checkout.owner_name(origin)
    assert candidate == "1234/api"
    slugs = repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[candidate]))
    assert slugs == ["1234/api"]
    stored = SimpleNamespace(repo=parse_remote(origin).repo)
    assert stored.repo == "git.example/1234/api"
    configured = SimpleNamespace(repo="1234/api")
    other = SimpleNamespace(repo="git@git.example:5678/api.git")
    assert repos_mod._rows_for([stored, configured, other], slugs[0]) == [stored, configured]


def test_the_key_of_every_listed_value_is_the_one_its_row_gives() -> None:
    """Fails when a value of `KEYS` has another key than its row, or when a swept value
    with no row has no repository identity: the key of a value with one is the last two
    parts of it, which the test of identities below checks."""
    for value in SWEPT:
        if value in KEYS:
            assert repo_slug(value) == KEYS[value][0], ascii(value)
        else:
            assert identity_parts(value), ascii(value)


def test_a_key_with_no_colon_in_its_owner_no_git_suffix_and_no_end_space_is_its_own_key() -> None:
    """Fails when the key of a swept value is read as another key, so that the key of
    an entry would not name it, a key with a `:` in its name included; when a key whose
    owner holds a `:` outside a host in brackets, or that ends in `.git`, written with
    an `i` or with a dotless one (U+0131), or has white space at an end is read as
    another key than its row of `READ_AGAIN` gives; or when a value listed there has a
    key that is its own key after all."""
    assert set(READ_AGAIN) <= set(SWEPT)
    for value in SWEPT:
        key = repo_slug(value)
        assert repo_slug(key) == READ_AGAIN.get(value, key), ascii(value)
        colon = ":" in key.partition("/")[0].rpartition("]")[2]
        read_again = colon or key.endswith((".git", ".g\u0131t")) or key != key.strip()
        assert (value in READ_AGAIN) == read_again, ascii(value)
    assert all(repo_slug(value) != again for value, again in READ_AGAIN.items())


def test_the_owner_name_of_a_repository_whose_owner_holds_a_colon_is_not_its_key() -> None:
    """Fails when the key of the entry `code.repo.add` stores for a repository whose
    owner or name holds a `:` is not the key of the host and path a client sends for
    its checkout; when the `owner/name` a client sends alone for a name that holds the
    `:` has another key; or when the one a client sends alone for an owner that holds
    it has the entry's key after all: no host stands before that `:`, so the value
    reads as a host and a path, and such a repository is found by its host and path or
    its `repo:<id>`."""
    url = "https://git.example/acme:team/api.git"
    stored = parse_remote(url).repo
    assert stored == _checkout.repo_reference(url) == "git.example/acme:team/api"
    alone = _checkout.owner_name(url)
    assert alone == repo_slug(stored) == "acme:team/api"
    assert repo_slug(alone) == "team/api"
    url = "https://git.example/acme/api:team"
    stored = parse_remote(url).repo
    assert stored == _checkout.repo_reference(url) == "git.example/acme/api:team"
    alone = _checkout.owner_name(url)
    assert alone == repo_slug(stored) == repo_slug(alone) == "acme/api:team"


def test_the_key_of_a_reference_with_an_identity_is_the_name_the_client_gives_it() -> None:
    """Fails when the key of a value with a repository identity (`identity_parts`) is
    not the last two parts of it, the owner/name the Python client names a checkout by,
    or when such a key holds an `@`. A path with an `@` in its first part is not such a
    value: the reduction of a reference reads a login there, and the key reads none."""
    named = [value for value in SWEPT if identity_parts(value) and value not in _PATHS]
    assert len(named) > 60
    for value in named:
        parts = identity_parts(value)
        key = repo_slug(value)
        assert key == ("/".join(parts[-2:]) if len(parts) >= 2 else ""), ascii(value)
        assert key == _checkout.owner_name(value), ascii(value)
        assert "@" not in key, ascii(value)


def test_the_first_part_of_the_reduction_of_every_swept_value_holds_no_at_sign() -> None:
    """Fails when the first part of the registry's reduction (`remote_parts`) of a swept
    value holds an `@`: that part is read after its last `@`, for an entry's remote as
    for a reference. No swept value is the one exception, a path on the machine of two
    parts, which tests/unit/test_code_remote_spec.py pins."""
    reduced = [(value, remote_parts(value)) for value in SWEPT]
    assert sum(1 for _, parts in reduced if parts) > 150
    for value, parts in reduced:
        assert not parts or "@" not in parts[0], ascii(value)


def test_the_key_of_a_file_url_of_two_folders_is_the_key_of_its_path() -> None:
    """Fails when the key of a `file` URL of two folders whose first holds an `@` is not
    the key of the same path written with no scheme: the two folders, the first with
    its `@`, as the key of a longer path holds its last two."""
    assert repo_slug("file:///team@corp/api.git") == "team@corp/api"
    assert repo_slug("/team@corp/api.git") == "team@corp/api"
    assert repo_slug("file:///srv/git/team@corp/api.git") == "team@corp/api"


def test_a_path_of_two_parts_keeps_an_at_sign_in_its_first_part() -> None:
    """Fails when the key of a value of two parts with no `:` before its `/`, which git
    reads as a path and never as a remote, drops what stands before an `@` in its first
    part as a login: the key of a repository whose owner holds an `@` is such a value,
    and it has to name that repository."""
    assert len(_PATHS) == 4
    for value in _PATHS:
        owner, _, name = repo_slug(value).partition("/")
        assert "@" in owner and name == "api", value
        assert repo_slug(value) == value.lower().removesuffix(".git"), value


def test_a_value_with_no_identity_is_keyed_by_the_name_the_registry_holds() -> None:
    """Fails when an entry whose path holds an `@`, which has no repository identity,
    or a bare owner/name loses the key the registry lists it by."""
    assert identity_parts("https://git.example/acme/api@v2") == []
    assert repo_slug("https://git.example/acme/api@v2") == "acme/api@v2"
    assert repo_slug("acme/api") == "acme/api"


def test_an_entry_whose_owner_holds_an_at_sign_is_found_by_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the key of an entry whose owner part holds an `@` does not find that
    entry where a key is looked up: as a candidate of `code.repos`, in `repo_trunk`, in
    the name `repo_names` gives the repository and in `shown_reference`; or when it
    finds the entry of the owner/name that follows the `@`."""
    remote = "https://git.example/acme@corp/api.git"
    entry = code_registry_fake.entry("code-api", "git.example/acme@corp/api", remote)
    other = code_registry_fake.entry(
        "code-corp-api", "corp/api", "https://git.example/corp/api.git"
    )
    code_registry_fake.configure(monkeypatch, other, entry)
    key = repo_slug(entry.repo)
    assert key == repo_slug(remote) == "acme@corp/api"
    slugs = repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[key]))
    assert slugs == [key]
    assert repos_mod._rows_for([other, entry], slugs[0]) == [entry]
    assert repo_scope.repo_trunk("acme", key)[0] == "code-api"
    assert repo_scope.repo_trunk("acme", "corp/api")[0] == "code-corp-api"
    rid = code_registry_fake.repo_id(entry)
    assert repo_scope.repo_names("acme")[f"repo:{rid}"] == (key, "code-api")
    assert repo_scope.shown_reference("acme", rid, key) == key
    assert repo_scope.shown_reference("acme", rid, "corp/api") == ""


def test_an_entry_whose_owner_holds_a_colon_is_named_by_its_remote_its_id_or_its_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry whose owner holds a `:` is not found by the value it is
    configured by, by its host and path, by its `repo:<id>` or by its code namespace,
    or when its key read again names it: no host stands before the `:` of an owner
    written alone, so the key reads as a host and a path."""
    remote = "git@git.example:acme:team/api.git"
    entry = code_registry_fake.entry("code-api", remote, remote)
    code_registry_fake.configure(monkeypatch, entry)
    key = repo_slug(remote)
    assert key == repo_slug("git.example/acme:team/api") == "acme:team/api"
    assert repo_slug(key) == "team/api"
    assert repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[remote])) == [key]
    assert repo_scope.repo_trunk("acme", remote)[0] == "code-api"
    assert repo_scope.repo_trunk("acme", key) == ("", "")
    found = repo_scope.Repository(code_registry_fake.repo_id(entry), key, "code-api")
    assert found.repo_id == "ecb1bd00b5"
    for ref in (f"repo:{found.repo_id}", remote, "git.example/acme:team/api", "code-api"):
        assert repo_scope.resolve_repository("acme", ref) == found, ref
    assert repo_scope.resolve_repository("acme", key) is None


def test_the_owner_name_of_an_owner_with_a_colon_is_answered_the_entry_of_the_key_it_reads_as(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, with a repository whose owner holds a `:` and one listed under the
    two parts its `owner/name` reads as both configured, a lookup by that `owner/name`
    names another candidate than those two parts, lists the entry of the first, or
    answers none: the text reads as a host and a path, so `code.repos`, the trunk read
    and `resolve_repository` answer the entry that holds the key it reads as. The
    repository itself is answered for its host and path, its `repo:<id>` and its code
    namespace."""
    remote = "https://git.example/acme:team/api.git"
    own = code_registry_fake.entry("code-acme-team-api", parse_remote(remote).repo, remote)
    other = code_registry_fake.entry("code-team-api", "team/api", "git@git.example:team/api.git")
    code_registry_fake.configure(monkeypatch, own, other)
    alone = _checkout.owner_name(remote)
    assert alone == repo_slug(own.repo) == "acme:team/api"
    slugs = repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[alone]))
    assert slugs == [repo_slug(other.repo)] == ["team/api"]
    assert repos_mod._rows_for([own, other], slugs[0]) == [other]
    assert repo_scope.repo_trunk("acme", alone)[0] == "code-team-api"
    answered = repo_scope.resolve_repository("acme", alone)
    assert answered is not None and answered.code_namespace == "code-team-api"
    sent = _checkout.repo_reference(remote)
    assert sent == own.repo == "git.example/acme:team/api"
    assert repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[sent])) == [alone]
    assert repos_mod._rows_for([own, other], alone) == [own]
    found = repo_scope.Repository(code_registry_fake.repo_id(own), alone, "code-acme-team-api")
    for ref in (sent, remote, f"repo:{found.repo_id}", "code-acme-team-api"):
        assert repo_scope.resolve_repository("acme", ref) == found, ref


def test_an_entry_whose_name_holds_a_colon_is_named_by_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the key of an entry whose name holds a `:` does not find that entry
    where a key is looked up, or when the key of the parts around the `:` finds it: a
    `:` after the first `/` of a value is a character of the part it stands in."""
    remote = "git@git.example:acme/api:v2"
    entry = code_registry_fake.entry("code-api", remote, remote)
    code_registry_fake.configure(monkeypatch, entry)
    key = repo_slug(remote)
    assert key == repo_slug(key) == repo_slug("git.example/acme/api:v2") == "acme/api:v2"
    assert repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[key])) == [key]
    assert repos_mod._rows_for([entry], key) == [entry]
    assert repo_scope.repo_trunk("acme", key)[0] == "code-api"
    assert repo_scope.repo_trunk("acme", "api/v2") == ("", "")
    found = repo_scope.Repository(code_registry_fake.repo_id(entry), key, "code-api")
    for ref in (f"repo:{found.repo_id}", remote, "git.example/acme/api:v2", key, "code-api"):
        assert repo_scope.resolve_repository("acme", ref) == found, ref
    assert repo_scope.resolve_repository("acme", "api/v2") is None


def test_a_request_that_names_a_host_alone_names_no_candidate() -> None:
    """Fails when a URL with a host alone is a candidate: it has no key, as a bare name
    has none, so the request is answered as one that names a bare name."""
    for bare in ("https://git.example", "https://git.example/", "api"):
        assert repos_mod._candidate_slugs(CodeReposInput(org="acme", repo=bare)) == [], bare
