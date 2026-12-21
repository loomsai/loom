"""What the `loom docs` commands share: the one rule that decides which document a target
names (read here through `cat`), the repository a `--repo` names, the repository a
checkout names, and the person at a terminal a write may need."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli_docs

from server.code.app.repos import repo_slug
from tests.unit.docs_cli import (
    NoRepository,
    ScriptedServer,
    Wire,
    checkout,
    docs,
    holds_user_info,
    terminal,
    wiring,
)
from tests.unit.test_checkout import parts_one_release_behind

ORIGIN = "git@github.com:acme/widgets.git"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def _trunk(
    namespace: str = "widgets", *, repo_key: str = "github.com/acme/widgets", **documents: Any
) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "primary_namespace": namespace,
        "readable": True,
        "repo_key": repo_key,
        "documents": {"repo_id": "r1", **documents},
    }


def _found() -> dict[str, Any]:
    return {"found": True, "content": "text\n"}


def _read_as(
    capsys: pytest.CaptureFixture[str], server: ScriptedServer, *args: str
) -> tuple[str, str]:
    """The (namespace, source_uri) `cat <args>` read."""
    code, _, err = docs(capsys, "cat", *args)
    assert (code, err) == (0, "")
    (sent,) = server.sent("knowledge.get")
    return sent["namespace"], sent["source_uri"]


@pytest.mark.parametrize(
    ("target", "named"),
    [
        ("knowledge:docs/specs/a b.md", ("docs", "specs/a b.md")),
        ("knowledge:docs", ("local", "knowledge:docs")),  # names no document: a source_uri
        ("guide.md", ("local", "guide.md")),  # a file, outside any checkout
    ],
)
def test_a_target_outside_a_checkout(
    wired: Wire, capsys: pytest.CaptureFixture[str], target: str, named: tuple[str, str]
) -> None:
    server = wired(ScriptedServer(knowledge_get=[_found()]))
    Path("guide.md").write_text("# Guide\n")
    assert _read_as(capsys, server, target) == named
    assert server.sent("code.repos") == []


def test_with_repo_the_target_is_a_path_of_its_trunk(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [_trunk(), {**_trunk(), "namespace": "widgets-26-3"}]}],
            knowledge_get=[_found()],
            knowledge_update_metadata=[{"outcome": "updated", "confirm_results": []}],
        )
    )
    args = ["./docs/../docs/auth.md", "--repo", "widgets", "--document", "--seen", "a1b2c3d"]
    docs(capsys, "confirm", *args, "--note", "x")
    (body,) = server.sent("knowledge.update_metadata")
    assert (body["namespace"], body["source_uri"]) == ("widgets", "repo-doc:r1:docs/auth.md")


TYPED = "https://ci:made-up@git.example/acme/api.git"
# What the lookup asks `code.repos` for, and how a line names the repository: its host
# and path.
ASKED = NAMED = "git.example/acme/api"


@pytest.mark.parametrize(
    "typed",
    [
        TYPED,
        "https://ci@corp.example:made-up@git.example/acme/api.git",
        "ci:made-up@git.example/acme/api",
        "ci@git.example:acme/api.git",
    ],
)
def test_a_typed_repo_with_a_login_names_the_repository_of_its_host_owner_and_name(
    wired: Wire, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    """Fails when `code.repos` is asked for more of a `--repo` that holds a login than
    its host and path, or when such a value, one whose user name holds an `@` and one
    the reader keeps as written among them, does not name the repository the server
    lists for its `host/owner/name`."""
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [_trunk(repo_key=NAMED)]}],
            knowledge_get=[_found()],
            knowledge_update_metadata=[{"outcome": "updated", "confirm_results": []}],
        )
    )
    args = ["docs/auth.md", "--repo", typed, "--document", "--seen", "a1b2c3d", "--note", "x"]
    docs(capsys, "confirm", *args)
    assert [b["repo"] for b in server.sent("code.repos")] == [ASKED]
    (body,) = server.sent("knowledge.update_metadata")
    assert (body["namespace"], body["source_uri"]) == ("widgets", "repo-doc:r1:docs/auth.md")
    assert not holds_user_info(server)


@pytest.mark.parametrize(
    "command",
    [
        ("enable",),
        ("check",),
        ("confirm", "docs/auth.md", "--document", "--seen", "a1b2c3d", "--note", "x"),
        ("protect", "docs/auth.md"),
        ("unprotect", "docs/auth.md"),
    ],
    ids=lambda command: command[0],
)
@pytest.mark.parametrize("typed", [TYPED, "ci:made-up@git.example/acme/api"])
def test_an_unknown_typed_repo_is_asked_for_and_named_by_its_name_alone(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    typed: str,
) -> None:
    """Fails when a command asks `code.repos` for more of a `--repo` that holds a login
    than its host and path, or when the line it prints for a repository the server does
    not know names it otherwise than by its `host/owner/name`."""
    terminal(monkeypatch)
    server = wired(NoRepository())
    code, out, err = docs(capsys, *command, "--repo", typed)
    assert [b["repo"] for b in server.sent("code.repos")] == [ASKED]
    unknown = f"loom docs {command[0]}: {NAMED}: unknown to this server, or you cannot read it\n"
    assert (code, err) == (2, unknown)
    assert not holds_user_info(server, out, err)


# A `--repo` value that holds a `/` and names no owner and name.
NO_OWNER_AND_NAME = ["https://ci:made-up@", "https://", "/", "name/"]


# A `--repo` value, or an origin, whose reduction holds an `@` in a part: it has no
# repository identity, whether the `@` stands in the repository's own path or follows a
# user info the reader cannot cut.
NO_IDENTITY = [
    "team/name@v2",
    "git.example/team/name@v2",
    "https://git.example/team/name@v2.git",
    "https://made/up@git.example/acme/api.git",
]
# A `--repo` value that holds `://` or an `@` and reduces to two parts: it names an
# `owner/name` at most, and no `host/owner/name`.
NO_HOST_OWNER_AND_NAME = [
    "ci:made-up@git.example/api",
    "ci@git.example:api.git",
    "https://git.example/api.git",
]
# The line for a reference that names no repository: it takes no value to print, and
# names what `--repo` takes: the host and path of the repository, its `repo:<id>` or its
# code namespace.
NOT_NAMED = (
    "loom docs confirm: --repo, or without it the origin of this checkout, names no "
    "repository; pass --repo with the host and path of the repository (no @, ? or #), "
    "its repo:<id> or its code namespace\n"
)


@pytest.mark.parametrize("typed", NO_OWNER_AND_NAME + NO_IDENTITY + NO_HOST_OWNER_AND_NAME)
def test_a_typed_repo_that_names_no_owner_and_name_names_no_repository(
    wired: Wire, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    """Fails when `confirm <path> --repo` with a value that holds a `/` and names no owner
    and name, one with no repository identity, or one that holds `://` or an `@` and
    names no `host/owner/name`, sends a request, prints a part of the value, says the
    server does not know a repository it was not asked for, or ends otherwise than with
    exit 2 and the line that names what `--repo` takes. The server here lists one
    readable repository."""
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [_trunk()]}],
            knowledge_get=[_found()],
            knowledge_update_metadata=[{"outcome": "updated", "confirm_results": []}],
        )
    )
    args = ["docs/auth.md", "--repo", typed, "--document", "--seen", "a1b2c3d", "--note", "x"]
    assert docs(capsys, "confirm", *args) == (2, "", NOT_NAMED)
    assert server.bodies == {}


@pytest.mark.parametrize("repo_id", ["884bf4d01f", "repo:884bf4d01f", "code-team"])
def test_a_repository_whose_remote_has_no_identity_is_named_by_its_id_or_code_namespace(
    wired: Wire, capsys: pytest.CaptureFixture[str], repo_id: str
) -> None:
    """Fails when `confirm <path> --repo` with the id of a repository, as `repo:<id>` or
    alone, or with its code namespace does not name the repository the server lists
    under it, or sends the server a reference to match."""
    listed = _trunk("code-team", repo_key="git.example/team/name@v2", repo_id="884bf4d01f")
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [listed]}],
            knowledge_get=[_found()],
            knowledge_update_metadata=[{"outcome": "updated", "confirm_results": []}],
        )
    )
    args = ["docs/auth.md", "--repo", repo_id, "--document", "--seen", "a1b2c3d", "--note", "x"]
    assert docs(capsys, "confirm", *args)[0] == 0
    assert ["repo" in sent for sent in server.sent("code.repos")] == [False]
    (body,) = server.sent("knowledge.update_metadata")
    assert (body["namespace"], body["source_uri"]) == (
        "code-team",
        "repo-doc:884bf4d01f:docs/auth.md",
    )


def test_stale_refresh_of_a_typed_repo_that_names_no_owner_and_name_refreshes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `stale --refresh --repo` with a URL that names no owner and name asks
    `code.repos` for a repository, refreshes one, lists the stale sections of one, or
    ends otherwise than with exit 2 and the line that names what `--repo` takes. The
    server here lists one readable repository."""
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [_trunk()]}],
            code_refresh=[{}],
            knowledge_list=[{"rows": [], "checked": [], "next_cursor": None}],
        )
    )
    code, out, err = docs(capsys, "stale", "--refresh", "--repo", "https://ci:made-up@")
    assert (code, out, err) == (2, "", NOT_NAMED.replace("confirm", "stale"))
    assert server.bodies == {}


def test_a_file_of_the_checkout_is_its_repositorys_document(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "widgets"
    checkout(root, "ci@git.example:acme/api.git", {"docs/auth.md": "# Auth\n"})
    monkeypatch.chdir(root / "docs")
    listed = {"repos": [_trunk(repo_key=NAMED)]}
    server = wired(ScriptedServer(code_repos=[listed], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "auth.md") == ("widgets", "repo-doc:r1:docs/auth.md")
    assert server.sent("code.repos")[0]["repo"] == ASKED


def test_a_file_of_the_checkout_asks_for_its_repository_without_the_origins_user_info(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every command that takes a file of the checkout as its document resolves it as
    `cat` does. Fails when `code.repos` is asked for more of the origin than its host
    and path, or when the file is no longer its repository's document."""
    root = tmp_path / "widgets"
    checkout(root, TYPED, {"docs/auth.md": "# Auth\n"})
    monkeypatch.chdir(root / "docs")
    listed = {"repos": [_trunk(repo_key=NAMED)]}
    server = wired(ScriptedServer(code_repos=[listed], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "auth.md") == ("widgets", "repo-doc:r1:docs/auth.md")
    assert [b["repo"] for b in server.sent("code.repos")] == [ASKED]
    assert not holds_user_info(server)


def test_namespace_or_an_unknown_origin_keeps_the_target_a_source_uri(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"guide.md": "# Guide\n"})
    monkeypatch.chdir(root)
    server = wired(ScriptedServer(knowledge_get=[_found()]))
    assert _read_as(capsys, server, "guide.md", "--namespace", "team") == ("team", "guide.md")
    assert server.sent("code.repos") == []
    server = wired(ScriptedServer(code_repos=[{"repos": []}], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "guide.md")[1] == "guide.md"


def test_an_origin_that_names_no_owner_and_name_keeps_the_target_a_source_uri(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a file of a checkout whose origin holds a `/` and names no owner and
    name is read as a repository's document, or `code.repos` is asked for that origin. The
    server here lists one readable repository."""
    root = tmp_path / "widgets"
    checkout(root, "/widgets", {"guide.md": "# Guide\n"})
    monkeypatch.chdir(root)
    server = wired(ScriptedServer(code_repos=[{"repos": [_trunk()]}], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "guide.md") == ("local", "guide.md")
    assert server.sent("code.repos") == []


@pytest.mark.parametrize("origin", NO_IDENTITY[2:])
def test_an_origin_with_no_identity_keeps_the_target_a_source_uri(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    """Fails when a file of a checkout whose origin has no repository identity is read as
    a repository's document, or `code.repos` is asked for that origin. The server here
    lists one readable repository."""
    root = tmp_path / "widgets"
    checkout(root, origin, {"guide.md": "# Guide\n"})
    monkeypatch.chdir(root)
    server = wired(ScriptedServer(code_repos=[{"repos": [_trunk()]}], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "guide.md") == ("local", "guide.md")
    assert server.sent("code.repos") == []


def test_a_checkout_whose_origin_is_not_utf8_reads_a_source_uri(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"guide.md": "# Guide\n"})
    url = b"https://example.com/\xff/widgets.git"
    subprocess.run([b"git", b"config", b"remote.origin.url", url], cwd=root, check=True)
    monkeypatch.chdir(root)
    server = wired(ScriptedServer(knowledge_get=[_found()]))
    assert _read_as(capsys, server, "guide.md") == ("local", "guide.md")
    assert server.sent("code.repos") == []


@pytest.mark.parametrize(
    "refused",
    [
        (412, {"detail": {"code": "PRECONDITION_FAILED", "message": "code intelligence is off"}}),
        (403, {"detail": {"code": "FORBIDDEN", "message": "no code namespace"}}),
    ],
)
def test_a_checkout_whose_repositories_the_server_refuses_to_list_reads_a_source_uri(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refused: tuple[int, dict[str, Any]],
) -> None:
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"docs/adr/0001.md": "# ADR\n"})
    monkeypatch.chdir(root)
    server = wired(ScriptedServer(code_repos=[refused], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "docs/adr/0001.md") == ("local", "docs/adr/0001.md")


@pytest.mark.parametrize(
    "documents",
    [
        {"repo_id": ""},  # its entry names no host, owner and name
        {"enabled": False},  # an older server's row, which serves no id
    ],
)
def test_a_checkout_of_a_repository_with_no_document_address_reads_a_source_uri(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    documents: dict[str, Any],
) -> None:
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"guide.md": "# Guide\n"})
    monkeypatch.chdir(root)
    row = {**_trunk(), "documents": documents}
    server = wired(ScriptedServer(code_repos=[{"repos": [row]}], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "guide.md") == ("local", "guide.md")


@pytest.mark.parametrize(
    ("documents", "listed"),
    [
        ({"repo_id": ""}, None),  # its entry names no host, owner and name
        ({"enabled": False}, "widgets"),  # an older server's row, which serves no id
    ],
)
def test_stale_in_a_checkout_lists_the_namespace_only_for_an_empty_repository_id(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    documents: dict[str, Any],
    listed: str | None,
) -> None:
    """`stale --refresh` in a checkout whose repository the server lists. A row with an
    empty id is a repository whose entry names no host, owner and name: `knowledge.list`
    is sent no `repo` and no `code.refresh` is sent. A row with no id is one of a server
    that serves none: its namespace is sent as `repo` and is refreshed, which fails when
    an absent id is read as an empty one."""
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"guide.md": "# Guide\n"})
    monkeypatch.chdir(root)
    row = {**_trunk(), "documents": documents}
    empty = {"rows": [], "checked": [], "next_cursor": None}
    server = wired(
        ScriptedServer(code_repos=[{"repos": [row]}], code_refresh=[{}], knowledge_list=[empty])
    )
    assert docs(capsys, "stale", "--refresh") == (0, "", "")
    assert [body.get("repo") for body in server.sent("knowledge.list")] == [listed]
    refreshed = [body["namespace"] for body in server.sent("code.refresh")]
    assert refreshed == ([listed] if listed else [])


def test_a_file_of_the_checkout_is_its_repositorys_document_with_documents_off(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The id is served whatever the option says, so a file keeps its address."""
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"guide.md": "# Guide\n"})
    monkeypatch.chdir(root)
    off = _trunk(enabled=False)
    server = wired(ScriptedServer(code_repos=[{"repos": [off]}], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "guide.md") == ("widgets", "repo-doc:r1:guide.md")


@pytest.mark.parametrize(
    "ref",
    [
        "github.com/acme/widgets",
        "https://github.com/acme/widgets.git",
        "git@github.com:acme/widgets.git",
        "ssh://git@github.com:22/Acme/Widgets",
    ],
)
def test_a_reference_that_states_its_host_names_the_repository_on_that_host(
    wired: Wire, capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    """The server matches by owner/name alone, so acme/widgets on two hosts answers both;
    the host the reference states picks one, by the id the server derives from a remote
    or by the row's repository key."""
    github = hashlib.sha256(b"github.com/acme/widgets").hexdigest()[:10]
    ghe = "ghe.example.com/acme/widgets"
    rows = [_trunk("widgets-ghe", repo_key=ghe, repo_id="0123456789"), _trunk(repo_id=github)]
    server = wired(ScriptedServer(code_repos=[{"repos": rows}], knowledge_get=[_found()]))
    args = ["docs/auth.md", "--repo", ref, "--document", "--seen", "a1b2c3d", "--note", "x"]
    docs(capsys, "confirm", *args)
    (sent,) = server.sent("knowledge.get")
    assert (sent["namespace"], sent["source_uri"]) == ("widgets", f"repo-doc:{github}:docs/auth.md")
    keyed = [_trunk("widgets-ghe", repo_key=ghe), _trunk(repo_key="")]
    server = wired(ScriptedServer(code_repos=[{"repos": keyed}], knowledge_get=[_found()]))
    docs(capsys, "confirm", args[0], "--repo", ghe, *args[3:])
    assert server.sent("knowledge.get")[0]["namespace"] == "widgets-ghe"


class Keyed(ScriptedServer):
    """A server whose `code.repos` lists, of `rows`, those it keys as it keys the `repo`
    asked for (`key` of the row's `repo` and of the value, `repo_slug` unless given),
    every row for no `repo`. Any other op answers as scripted."""

    def __init__(
        self, rows: list[dict[str, Any]], *, key: Callable[[str], str] = repo_slug, **replies: Any
    ) -> None:
        super().__init__(**replies)
        self.rows = rows
        self.key = key

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/code.repos":
            return super().__call__(request)
        body = json.loads(request.content)
        self.bodies.setdefault("code.repos", []).append(body)
        asked = self.key(body.get("repo") or "")
        rows = [r for r in self.rows if not asked or self.key(r["repo"]) == asked]
        return httpx.Response(200, json={"repos": rows})


def key_one_release_behind(value: str) -> str:
    """The key a server replica one release behind matches a `code.repos` row and the
    `repo` asked for by: the last two of the parts it reads in each
    (`parts_one_release_behind`)."""
    parts = parts_one_release_behind(value)
    return "/".join(parts[-2:]) if len(parts) >= 2 else ""


# A repository whose owner holds a `:`, and the trunk rows of its entry and of the entry
# that holds the key its `owner/name` reads as when it is written alone.
COLON_OWNER = "git.example/acme:team/api"
COLON_OWNER_ID = hashlib.sha256(COLON_OWNER.encode()).hexdigest()[:10]
OWN = {**_trunk("code-acme-team-api", repo_key=COLON_OWNER, repo_id=COLON_OWNER_ID)}
OWN["repo"] = COLON_OWNER
NAMESAKE = {**_trunk("code-team-api", repo_key="git.example/team/api", repo_id="0123456789")}
NAMESAKE["repo"] = "git.example/team/api"


@pytest.mark.parametrize("rows", [[OWN], [OWN, NAMESAKE]], ids=["alone", "beside-a-namesake"])
@pytest.mark.parametrize(
    "typed",
    [COLON_OWNER, "https://git.example/acme:team/api.git", "git@git.example:acme:team/api.git"],
)
def test_a_repo_that_states_its_host_names_a_repository_whose_owner_holds_a_colon(
    wired: Wire, capsys: pytest.CaptureFixture[str], rows: list[dict[str, Any]], typed: str
) -> None:
    """Fails when a `--repo` of the `host/owner/name` or the remote of a repository
    whose owner holds a `:` does not name it: the server keys the text it is asked for,
    and that `owner/name` written alone reads as a host and a path, the key of another
    entry (`team/api`). Asked for by its host and path, the server lists the entry, and
    the host match keeps it alone."""
    assert repo_slug("acme:team/api") == repo_slug(NAMESAKE["repo"]) != repo_slug(OWN["repo"])
    confirmed = {"outcome": "updated", "confirm_results": []}
    server = wired(Keyed(rows, knowledge_get=[_found()], knowledge_update_metadata=[confirmed]))
    args = ["docs/auth.md", "--repo", typed, "--document", "--seen", "a1b2c3d", "--note", "x"]
    docs(capsys, "confirm", *args)
    assert [b["repo"] for b in server.sent("code.repos")] == [COLON_OWNER]
    (body,) = server.sent("knowledge.update_metadata")
    document = f"repo-doc:{COLON_OWNER_ID}:docs/auth.md"
    assert (body["namespace"], body["source_uri"]) == ("code-acme-team-api", document)


def test_a_file_of_a_checkout_whose_owner_holds_a_colon_is_its_repositorys_document(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a file of a checkout whose origin's owner holds a `:` is not read as
    the document of the entry the server lists for that origin, beside the entry that
    holds the key its `owner/name` reads as."""
    root = tmp_path / "api"
    checkout(root, "git@git.example:acme:team/api.git", {"docs/auth.md": "# Auth\n"})
    monkeypatch.chdir(root / "docs")
    server = wired(Keyed([OWN, NAMESAKE], knowledge_get=[_found()]))
    document = f"repo-doc:{COLON_OWNER_ID}:docs/auth.md"
    assert _read_as(capsys, server, "auth.md") == ("code-acme-team-api", document)
    assert [b["repo"] for b in server.sent("code.repos")] == [COLON_OWNER]


# A remote of that repository with a login. A command that sends one text for the server
# to resolve sends such a remote nowhere: its host and path holds a `:` after its host,
# and as read it holds an `@`.
COLON_OWNER_REMOTE = "git@git.example:acme:team/api.git"
SEEN = ("--document", "--seen", "a1b2c3d", "--note", "x")
BY_COLON_OWNER_REMOTE = [
    ("check", "--local", "docs"),  # the origin of the checkout
    ("check", "--repo", COLON_OWNER_REMOTE),
    ("enable", "--repo", COLON_OWNER_REMOTE),
    ("confirm", "docs/auth.md", "--repo", COLON_OWNER_REMOTE, *SEEN),
]


@pytest.mark.parametrize(
    "command", BY_COLON_OWNER_REMOTE, ids=["origin", "check", "enable", "document"]
)
@pytest.mark.parametrize(
    ("rows", "said"),
    [
        ([], "{ref}: unknown to this server, or you cannot read it"),
        (
            [OWN, {**OWN, "namespace": "code-team", "primary_namespace": "code-team"}],
            "{ref} names more than one repository (code-acme-team-api, code-team); "
            "name one by its code namespace",
        ),
    ],
    ids=["unknown", "several"],
)
def test_a_lookup_that_finds_no_single_repository_names_the_host_and_path_it_asked_by(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    rows: list[dict[str, Any]],
    said: str,
) -> None:
    """Fails when a command that asked `code.repos` for a remote whose host and path
    holds a `:` after its host, given as `--repo` or read from the checkout's origin,
    says the reference names no repository where the server lists none or several for
    it, or names the repository otherwise than by the host and path it asked by."""
    root = tmp_path / "api"
    checkout(root, COLON_OWNER_REMOTE, {"docs/auth.md": "# Auth\n"})
    monkeypatch.chdir(root)
    terminal(monkeypatch)
    server = wired(Keyed(rows))
    code, out, err = docs(capsys, *command)
    assert [b["repo"] for b in server.sent("code.repos")] == [COLON_OWNER]
    line = f"loom docs {command[0]}: {said.format(ref=COLON_OWNER)}\n"
    assert (code, out, err) == (2, "", line)


# An `owner/name` whose name holds a `:`, the trunk row of its entry, and the trunk row
# of the entry a server replica one release behind keys that text as.
COLON_NAME = "acme/api:team"
COLON_NAME_ID = hashlib.sha256(f"git.example/{COLON_NAME}".encode()).hexdigest()[:10]
COLON_NAME_OWN = {
    **_trunk("code-acme-api-team", repo_key=f"git.example/{COLON_NAME}", repo_id=COLON_NAME_ID)
}
COLON_NAME_OWN["repo"] = f"git.example/{COLON_NAME}"
FOLDED = {**_trunk("code-api-team", repo_key="git.example/api/team", repo_id="0123456789")}
FOLDED["repo"] = "git.example/api/team"


@pytest.mark.parametrize(
    "key", [repo_slug, key_one_release_behind], ids=["this-build", "one-release-behind"]
)
@pytest.mark.parametrize(
    ("rows", "found"),
    [([FOLDED], False), ([COLON_NAME_OWN], True), ([COLON_NAME_OWN, FOLDED], True)],
    ids=["beside-no-entry-of-its-own", "alone", "beside-the-other-entry"],
)
def test_an_owner_name_whose_name_holds_a_colon_names_the_entry_whose_repo_reads_as_it(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    key: Callable[[str], str],
    rows: list[dict[str, Any]],
    found: bool,
) -> None:
    """Fails when a `--repo` of an `owner/name` whose name holds a `:` names an entry
    whose `repo` does not read as that `owner/name`: a server replica one release
    behind keys the text by the parts around its `:` and lists the entries of that key,
    so the command keeps the rows whose `repo` reads as the `owner/name` it asked by,
    and with none it names no repository and writes nothing."""
    assert key_one_release_behind(COLON_NAME) == key_one_release_behind(FOLDED["repo"])
    assert repo_slug(COLON_NAME) == repo_slug(COLON_NAME_OWN["repo"]) != repo_slug(FOLDED["repo"])
    confirmed = {"outcome": "updated", "confirm_results": []}
    replies = {"knowledge_get": [_found()], "knowledge_update_metadata": [confirmed]}
    server = wired(Keyed(rows, key=key, **replies))
    code, out, err = docs(capsys, "confirm", "docs/auth.md", "--repo", COLON_NAME, *SEEN)
    assert [b["repo"] for b in server.sent("code.repos")] == [COLON_NAME]
    if not found:
        line = f"loom docs confirm: {COLON_NAME}: unknown to this server, or you cannot read it\n"
        assert (code, out, err) == (2, "", line)
        assert server.sent("knowledge.get") == server.sent("knowledge.update_metadata") == []
        return
    (body,) = server.sent("knowledge.update_metadata")
    document = f"repo-doc:{COLON_NAME_ID}:docs/auth.md"
    assert (body["namespace"], body["source_uri"]) == ("code-acme-api-team", document)


def test_owner_name_states_no_host_and_names_every_repository_of_that_name(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_trunk("widgets-ghe", repo_key="ghe.example.com/acme/widgets"), _trunk()]
    wired(ScriptedServer(code_repos=[{"repos": rows}]))
    args = ["docs/auth.md", "--repo", "acme/widgets", "--document", "--seen", "a1b2c3d"]
    assert docs(capsys, "confirm", *args, "--note", "x") == (
        2,
        "",
        "loom docs confirm: acme/widgets names more than one repository (widgets-ghe, "
        "widgets); name one by its code namespace\n",
    )


def test_a_repository_whose_remote_names_no_host_has_no_document_address(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(code_repos=[{"repos": [_trunk(repo_id="")]}]))
    args = ["docs/auth.md", "--repo", "widgets", "--document", "--seen", "a1b2c3d"]
    assert docs(capsys, "confirm", *args, "--note", "x") == (
        2,
        "",
        "loom docs confirm: widgets: its entry names no host, owner and name, so its files "
        "have no document address\n",
    )
    assert server.sent("knowledge.get") == []


def test_a_server_that_serves_no_repository_id_cannot_address_the_file(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    older = {**_trunk(), "documents": {"enabled": True}}
    server = wired(ScriptedServer(code_repos=[{"repos": [older]}]))
    args = ["docs/auth.md", "--repo", "widgets", "--document", "--seen", "a1b2c3d"]
    assert docs(capsys, "confirm", *args, "--note", "x") == (
        2,
        "",
        "this server does not support repository-document addresses; nothing was changed\n",
    )
    assert server.sent("knowledge.get") == []


def test_a_yes_is_asked_of_a_person_at_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("asked without a terminal"))
    assert cli_docs.confirm_on_terminal("go? ") is False
    terminal(monkeypatch, "Y", " yes ", "", "no")
    assert [cli_docs.confirm_on_terminal("go? ") for _ in range(4)] == [True, True, False, False]

    def closed(_: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", closed)
    assert cli_docs.confirm_on_terminal("go? ") is False


def test_what_needs_a_person_tells_an_agent_to_hand_it_over(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_docs.need_terminal("enable") == 2
    assert capsys.readouterr().err == (
        "loom docs enable: a person must run this in their own terminal; agents: tell the user\n"
    )
