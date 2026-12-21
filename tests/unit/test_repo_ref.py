"""A run's repository reference: the id and owner/name it names without the registry, and
what the registry adds for an owner/name or a code namespace, only for a repository the
caller may read."""

from __future__ import annotations

import pytest

from server.code.app import repo_scope
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RegistryUnread
from server.observability import degradations
from server.tasks.app import repo_ref as repo_ref_app
from server.tasks.domain.repo_ref import NO_REPO, RepoRef, parse, run_repo_name
from tests.unit import code_registry_fake

ACME_ID = repo_tag("github.com/acme/api").removeprefix("repo:")


@pytest.mark.parametrize(
    "ref",
    [
        "github.com/acme/api",
        "https://github.com/Acme/API.git",
        "git@github.com:acme/api.git",
        "ssh://git@github.com:22/acme/api",
    ],
)
def test_a_remote_or_host_owner_name_names_its_id_and_owner_name(ref: str) -> None:
    assert parse(ref) == RepoRef(ACME_ID, "acme/api")


@pytest.mark.parametrize(
    "ref",
    [
        "https://ci@corp.example:made-up@git.example/acme/api.git",
        "https://ci:made/up@git.example/acme/api.git",
        "\ufeffhttps://ci:made-up@git.example/acme/api.git",
    ],
    ids=["at-in-user", "raw-slash", "u+feff"],
)
def test_a_url_with_user_info_names_the_id_and_owner_name_of_the_url_without_it(ref: str) -> None:
    """Fails when a part of a URL's user info is read as its host, owner or name."""
    assert parse(ref) == RepoRef("f838eeb29e", "acme/api")
    assert parse(ref) == parse("https://git.example/acme/api.git")


@pytest.mark.parametrize(
    "ref",
    [
        "https:///ci:made-up@git.example/acme/api",
        "https:/made-up@git.example/acme/api",
        "ci:made/up@git.example/acme/api",
        "ci:made/up/more@git.example/acme/api",
        "https://proxy.example/https://ci:made-up@git.example/acme/api.git",
        "https://git.example/acme/api.git https://ci:made-up@git.example/acme/api.git",
        "https://git.example/acme/api@v2",
        "acme/api@v2",
    ],
    ids=[
        "empty-authority",
        "one-slash",
        "raw-slash-no-scheme",
        "at-past-the-name",
        "second-url",
        "two-urls",
        "at-in-the-name",
        "owner-name-with-at",
    ],
)
def test_a_reference_with_an_at_sign_in_a_reduced_part_names_no_id_and_no_name(ref: str) -> None:
    """Fails when an id or a name is derived from a reference whose reduction holds an
    `@` in any part, the first three or one past them: the text before an `@` the reader
    leaves can be a part of a user info, so the reference names nothing by itself."""
    assert parse(ref) == NO_REPO


@pytest.mark.parametrize(
    "ref",
    [
        "https://git.example/acme/api.git?name=made-up",
        "git.example/acme/api?name=made-up",
        "https://git.example/acme/api/tree?name=made-up",
        "https://git.example/acme/api#made-up",
        "acme/api#made-up",
    ],
    ids=["query", "query-no-scheme", "query-past-the-name", "fragment", "owner-name-fragment"],
)
def test_a_reference_with_a_query_or_a_fragment_names_no_id_and_no_name(ref: str) -> None:
    """Fails when an id or a name is derived from a reference whose reduction holds a
    `?` or a `#` in any part: neither is a part of a repository's name."""
    assert parse(ref) == NO_REPO


@pytest.mark.parametrize(
    "ref",
    [
        "ssh://ci:made-up%40git.example/acme/api.git",
        "https://ci:made-up%40git.example/acme/api.git",
        "ci%40git.example:acme/api.git",
        "https://git.example/acme/api%3Fmade-up",
        "git.example/acme/api%3fmade-up",
        "https://git.example/acme/api%23made-up",
        "git.example/acme/api%40team",
        "https://git.example/acme/api/team%40made-up",
        "acme/api%3Fteam",
    ],
    ids=[
        "at-in-the-host-ssh",
        "at-in-the-host-https",
        "at-in-the-host-no-scheme",
        "query",
        "query-no-scheme",
        "fragment",
        "at-in-the-name",
        "at-past-the-name",
        "owner-name-with-query",
    ],
)
def test_a_reference_with_a_percent_encoded_at_sign_query_or_fragment_names_no_id_and_no_name(
    ref: str,
) -> None:
    """Fails when an id or a name is derived from a reference whose reduction holds a
    percent-encoded `@`, `?` or `#`, hex digits in either case, in any part, the first
    three or one past them: the escape is that character in another spelling."""
    assert parse(ref) == NO_REPO


def test_an_escape_the_reduction_drops_and_an_escaped_percent_keep_the_id_and_the_name() -> None:
    """Fails when an escape inside a user info the reader cuts costs the reference its
    id or its name, or when an escaped `%` is read as one of the three characters."""
    assert parse("https://ci%40corp:made-up@git.example/acme/api.git") == RepoRef(
        "f838eeb29e", "acme/api"
    )
    assert parse("https://git.example/acme/api%2540team") == RepoRef(
        "f0200cc51b", "acme/api%2540team"
    )


@pytest.mark.parametrize(
    "ref",
    [
        "/srv/git/acme/api.git",
        "file:///srv/git/acme/api.git",
        "C:\\Users\\ci\\acme\\api",
        "git.example/acme/api\\1234",
    ],
    ids=["path", "file-url", "drive-path", "backslash-in-the-name"],
)
def test_a_path_on_the_machine_or_a_backslash_names_no_id_and_no_name(ref: str) -> None:
    """Fails when an id or a name is derived from a reference that is a path on the
    machine, whose folders are no host, owner or name, or from one whose reduction holds
    a `\\` in any part: a run takes no repository from either."""
    assert parse(ref) == NO_REPO


@pytest.mark.parametrize(
    "ref",
    ["made-up@git.example/acme/api", "first.last@corp.example@git.example:acme/api.git"],
    ids=["login-no-scheme", "at-in-login"],
)
def test_an_at_sign_before_the_host_keeps_the_id_and_the_name(ref: str) -> None:
    """Fails when an `@` that stands before the host costs the reference its id or its
    name: the one the reduction drops with its login (`login-no-scheme`), or the one in
    the host part, read after its last `@` (`at-in-login`)."""
    assert parse(ref) == RepoRef("f838eeb29e", "acme/api")


def test_a_login_with_an_at_sign_before_a_path_of_one_part_names_the_host_and_the_name() -> None:
    """Fails when the host part of a reduction of two parts is not read after its last
    `@`: `login@host:name` with an `@` in its login names no id and the host and the
    name, as the same remote with a plain login does."""
    named = parse("first.last@corp.example@git.example:api")
    assert named == parse("git@git.example:api") == RepoRef("", "git.example/api")


def test_a_host_in_brackets_is_one_part_of_the_reference_a_run_names() -> None:
    """Fails when a host written in brackets is not one part of the reduction, with the
    `:` it holds: the `host/owner/name` a client sends for such a repository names its
    own id and the owner and name after the host, as the repository's URL does."""
    assert parse("[2001:db8::1]/acme/api") == RepoRef("fb62a7ab5f", "acme/api")
    assert parse("https://[2001:db8::1]:8443/acme/api.git") == parse("[2001:db8::1]/acme/api")


def test_digits_after_the_colon_of_login_at_host_are_the_owner_a_run_stores() -> None:
    """Fails when the digits after the `:` of `login@host:path` are read as a port: the
    id and the name of a run begun with such a remote are those of the repository's
    URL, and of the first three parts of a longer path."""
    assert parse("git@git.example:1234/api.git") == RepoRef("3fa11b5fb7", "1234/api")
    assert parse("git@git.example:1234/api.git") == parse("https://git.example/1234/api.git")
    assert parse("git@git.example:1234/team/api.git") == RepoRef("ab4b1f9fbf", "1234/team")


def test_a_colon_after_the_host_stays_in_the_name_a_run_stores() -> None:
    """Fails when a `:` in the owner or the name of a reference splits a part or is read
    as a port: a run begun with the host and path a client sends for a checkout has
    the id and the name of the checkout's remote."""
    assert parse("git.example/acme/api:1234") == RepoRef("dbc5c6f4f7", "acme/api:1234")
    assert parse("git.example/acme/api:1234") == parse("git@git.example:acme/api:1234")
    named = RepoRef("ecb1bd00b5", "acme:team/api")
    assert parse("https://git.example/acme:team/api.git") == named
    assert parse("git.example/acme:team/api") == parse("git@git.example:acme:team/api") == named


def test_a_scheme_of_any_name_and_a_port_are_no_part_of_the_name_a_run_stores() -> None:
    """Fails when a scheme whose name holds a digit, a `.` or a `-` is read as a part of
    the reference, so that the id is not the repository's, or when the port a URL ends
    with is read as a name."""
    named = RepoRef("f838eeb29e", "acme/api")
    for ref in ("x-proto://git.example/acme/api.git", "x-1.y+z://git.example:8443/acme/api"):
        assert parse(ref) == named, ref
    for ref in ("https://git.example:8443", "ssh://git@git.example:2222"):
        assert parse(ref) == NO_REPO, ref


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("ci/made-up@git.example", ""),
        ("made-up@git.example/acme", ""),
        ("acme/api?name=made-up", ""),
        ("acme/api#made-up", ""),
        ("c/\\users\\ci\\acme\\api", ""),
        ("made-up%40git.example/acme", ""),
        ("acme/api%3fmade-up", ""),
        ("acme/api%3Fmade-up", ""),
        ("acme/api%23made-up", ""),
        ("acme/api%2540team", "acme/api%2540team"),
        ("acme/api", "acme/api"),
        ("", ""),
        (None, ""),
    ],
)
def test_a_stored_name_with_an_at_sign_a_query_or_a_fragment_is_answered_empty(
    stored: str | None, shown: str
) -> None:
    """Fails when a stored name that holds an `@`, a `?` or a `#`, written or
    percent-encoded with hex digits in either case, or a `\\` is answered or copied
    into a link, or when one that holds an escaped `%` is not answered as stored."""
    assert run_repo_name(stored) == shown


def test_a_repo_tag_or_bare_id_names_the_id_and_no_name() -> None:
    assert parse(f"repo:{ACME_ID}") == RepoRef(ACME_ID, "")
    assert parse(ACME_ID) == RepoRef(ACME_ID, "")


def test_an_owner_name_alone_names_no_id() -> None:
    assert parse("acme/api") == RepoRef("", "acme/api")
    assert parse("") == RepoRef("", "")


def test_a_long_reference_is_bounded() -> None:
    ref = "github.com/acme/" + "x" * 400
    assert len(parse(ref).name) <= 200


def test_the_name_loses_its_control_characters() -> None:
    assert parse("github.com/acme/ap\x1b[31mi").name == "acme/ap[31mi"


def _registry(
    monkeypatch: pytest.MonkeyPatch,
    known: dict[str, repo_scope.Repository],
    readable: frozenset[str] = frozenset({"code-acme"}),
) -> list[str]:
    """The registry knows `known`; the caller reads the trunk namespaces in `readable`.
    Returns the namespaces the gate was asked about."""
    gated: list[str] = []

    def resolve_repository(org: str, ref: str) -> repo_scope.Repository | None:
        return next((r for r in known.values() if ref in (r.name, r.code_namespace)), None)

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        gated.append(code_namespace)
        return code_namespace if code_namespace in readable else ""

    monkeypatch.setattr(repo_ref_app, "resolve_repository", resolve_repository)
    monkeypatch.setattr(repo_ref_app, "repositories_by_id", lambda org: known)
    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    return gated


@pytest.mark.asyncio
async def test_the_registry_resolves_an_owner_name_and_names_a_known_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = repo_scope.Repository(ACME_ID, "Acme/API", "code-acme")
    _registry(monkeypatch, {ACME_ID: repo})
    assert await repo_ref_app.resolve("o", "Acme/API") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", "code-acme") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", f"repo:{ACME_ID}") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", "other/repo") == RepoRef("", "other/repo")


@pytest.mark.asyncio
async def test_a_registry_entry_whose_remote_holds_an_at_sign_keeps_its_id_and_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry of the registry whose remote path holds an `@` has another id
    than the one its remote derives, or when `resolve` drops or cuts the registry's name
    of a repository the caller reads because it holds an `@`: the id and the name are the
    registry's own, taken from no reference, whichever form names the repository. The
    registry here is the real resolver over one entry."""
    team = code_registry_fake.entry(
        "code-team", "git.example/team/name@v2", "https://git.example/team/name@v2.git", org="o"
    )
    code_registry_fake.configure(monkeypatch, team)

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        return code_namespace

    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    assert list(repo_scope.repositories_by_id("o")) == ["884bf4d01f"]
    for ref in (
        "repo:884bf4d01f",
        "https://git.example/team/name@v2.git",
        "git.example/team/name@v2",
        "team/name@v2",
        "code-team",
    ):
        assert parse(ref).name == "", ref
        assert await repo_ref_app.resolve("o", ref) == RepoRef("884bf4d01f", "team/name@v2"), ref


@pytest.mark.asyncio
async def test_a_registry_entry_whose_owner_holds_an_at_sign_is_resolved_by_its_owner_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry of the registry whose owner part holds an `@` is not resolved
    by the owner/name the registry lists it under, a text the reduction of a reference
    reads as a login and a host: the id and the name are the registry's own, whichever
    form names the repository. The registry here is the real resolver over one entry."""
    api = code_registry_fake.entry(
        "code-api", "git.example/acme@corp/api", "https://git.example/acme@corp/api.git", org="o"
    )
    code_registry_fake.configure(monkeypatch, api)
    rid = code_registry_fake.repo_id(api)

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        return code_namespace

    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    assert parse("acme@corp/api") == RepoRef("", "corp/api")
    for ref in (
        f"repo:{rid}",
        "https://git.example/acme@corp/api.git",
        "git.example/acme@corp/api",
        "acme@corp/api",
        "code-api",
    ):
        assert await repo_ref_app.resolve("o", ref) == RepoRef(rid, "acme@corp/api"), ref


@pytest.mark.asyncio
async def test_a_registry_entry_whose_name_holds_a_colon_is_resolved_by_each_of_its_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry of the registry whose name part holds a `:` is not resolved
    by its id, by the remote it is configured by, by its host and path, by its code
    namespace or by the owner/name the registry lists it under, or when the parts
    around the `:` resolve it: a `:` after the first `/` of a reference is a character
    of the part it stands in."""
    remote = "git@git.example:acme/api:v2"
    api = code_registry_fake.entry("code-api", remote, remote, org="o")
    code_registry_fake.configure(monkeypatch, api)
    rid = code_registry_fake.repo_id(api)

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        return code_namespace

    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    assert parse("acme/api:v2") == RepoRef("", "acme/api:v2")
    for ref in (f"repo:{rid}", remote, "git.example/acme/api:v2", "code-api", "acme/api:v2"):
        assert await repo_ref_app.resolve("o", ref) == RepoRef(rid, "acme/api:v2"), ref
    assert await repo_ref_app.resolve("o", "api/v2") == RepoRef("", "api/v2")


@pytest.mark.asyncio
async def test_a_registry_entry_whose_owner_holds_a_colon_is_resolved_by_its_id_remote_or_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry of the registry whose owner part holds a `:` is not resolved
    by its id, by the remote it is configured by, by its host and path or by its code
    namespace, or when the owner/name the registry lists it under resolves it: no host
    stands before the `:` of an owner written alone, so that text reads as a host and
    a path and names another reference."""
    remote = "git@git.example:acme:team/api.git"
    api = code_registry_fake.entry("code-api", remote, remote, org="o")
    code_registry_fake.configure(monkeypatch, api)
    rid = code_registry_fake.repo_id(api)
    assert rid == "ecb1bd00b5"

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        return code_namespace

    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    for ref in (f"repo:{rid}", remote, "git.example/acme:team/api", "code-api"):
        assert await repo_ref_app.resolve("o", ref) == RepoRef(rid, "acme:team/api"), ref
    listed = parse("acme:team/api")
    assert listed.repo_id != rid and listed.name == "team/api"
    assert await repo_ref_app.resolve("o", "acme:team/api") == listed


@pytest.mark.asyncio
async def test_a_reference_that_names_no_id_is_resolved_by_the_registrys_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reference whose reduction holds an `@` in a part is not resolved as
    an owner/name is: the registry's repository of that owner/name, when the caller reads
    it, gives the id and the name, and with none the reference names nothing."""
    api = code_registry_fake.entry(
        "code-api", "acme/api", "https://git.example/acme/api.git", org="o"
    )
    code_registry_fake.configure(monkeypatch, api)
    readable = {"code-api"}

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        return code_namespace if code_namespace in readable else ""

    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    ref = "ci:made/up/more@git.example/acme/api"
    assert await repo_ref_app.resolve("o", ref) == RepoRef("f838eeb29e", "acme/api")
    assert await repo_ref_app.resolve("o", "ci:made/up/more@git.example/acme/other") == NO_REPO
    readable.clear()
    assert await repo_ref_app.resolve("o", ref) == NO_REPO


def test_a_reference_with_an_escape_is_matched_by_owner_and_name_in_the_callers_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reference that names no id, because a part of it holds a
    percent-encoded `@`, is matched otherwise than an owner/name is: by its last two
    parts among the entries of the caller's org, whatever host it wrote. Where two
    entries of the org share that owner and name, the first answers for the remote of
    either, and an entry of another org answers for none. The registry here is the real
    resolver over three entries."""
    elsewhere = code_registry_fake.entry(
        "code-other", "corp/acme/api%40team", "https://corp/acme/api%40team.git", org="p"
    )
    first = code_registry_fake.entry(
        "code-team", "git.example/acme/api%40team", "https://git.example/acme/api%40team.git"
    )
    second = code_registry_fake.entry(
        "code-team-corp", "corp/acme/api%40team", "https://corp/acme/api%40team.git"
    )
    code_registry_fake.configure(monkeypatch, elsewhere, first, second)
    by_id = repo_scope.repositories_by_id("acme")
    assert sorted(r.code_namespace for r in by_id.values()) == ["code-team", "code-team-corp"]
    refs = (
        "https://git.example/acme/api%40team.git",
        "https://corp/acme/api%40team.git",
        "mirror.example/acme/api%40team",
        "acme/api%40team",
    )
    for ref in refs:
        assert parse(ref) == NO_REPO, ref
        found = repo_scope.resolve_repository("acme", ref)
        assert found is not None and found.code_namespace == "code-team", ref
        other = repo_scope.resolve_repository("p", ref)
        assert other is not None and other.code_namespace == "code-other", ref
        assert repo_scope.resolve_repository("q", ref) is None, ref
    # The second entry is named by its id and by its code namespace.
    (second_id,) = (rid for rid, r in by_id.items() if r.code_namespace == "code-team-corp")
    for ref in (f"repo:{second_id}", "code-team-corp"):
        found = repo_scope.resolve_repository("acme", ref)
        assert found is not None and found.code_namespace == "code-team-corp", ref


@pytest.mark.asyncio
async def test_a_path_on_the_machine_is_resolved_by_the_registrys_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry of the registry whose remote is a path on the machine has
    another id than the one its name derives, or when a reference written as that path,
    which names nothing by itself, is not resolved as an owner/name is: the registry's
    repository of that name gives the id and the name to a caller who reads it, and
    nothing to one who does not. The registry here is the real resolver over one entry."""
    mirror = code_registry_fake.entry("code-api", "acme/api", "/srv/git/acme/api.git", org="o")
    code_registry_fake.configure(monkeypatch, mirror)
    readable = {"code-api"}

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        return code_namespace if code_namespace in readable else ""

    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    assert list(repo_scope.repositories_by_id("o")) == [ACME_ID]
    ref = "/srv/git/acme/api.git"
    assert parse(ref) == NO_REPO
    assert await repo_ref_app.resolve("o", ref) == RepoRef(ACME_ID, "acme/api")
    assert await repo_ref_app.resolve("o", "/srv/git/acme/other.git") == NO_REPO
    readable.clear()
    assert await repo_ref_app.resolve("o", ref) == NO_REPO


@pytest.mark.asyncio
async def test_a_repository_the_caller_cannot_read_answers_as_an_unknown_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restricted repository's owner/name, code namespace or id confirms nothing: no id
    for a name or a namespace, and no registry name for an id."""
    secret_id = repo_tag("github.com/acme/secret").removeprefix("repo:")
    secret = repo_scope.Repository(secret_id, "acme/secret", "code-acme-secret")
    gated = _registry(monkeypatch, {secret_id: secret})
    for ref in ("acme/secret", "code-acme-secret", f"repo:{secret_id}", secret_id):
        assert await repo_ref_app.resolve("o", ref) == parse(ref), ref
    assert await repo_ref_app.resolve("o", "unknown/repo") == parse("unknown/repo")
    assert gated == ["code-acme-secret"] * 4, "the gate is asked only about a known repository"


@pytest.mark.asyncio
async def test_an_unread_registry_keeps_what_the_reference_says_and_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unread(*a: object) -> None:
        raise RegistryUnread("not read yet")

    monkeypatch.setattr(repo_ref_app, "resolve_repository", unread)
    monkeypatch.setattr(repo_ref_app, "repositories_by_id", unread)
    with degradations.scoped():
        assert await repo_ref_app.resolve("o", "acme/api") == RepoRef("", "acme/api")
        assert await repo_ref_app.resolve("o", "github.com/acme/api") == RepoRef(
            ACME_ID, "acme/api"
        )
        notes = degradations.current()
    assert any("run_state: registry_unread" in n for n in notes), notes
