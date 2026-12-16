"""What the `loom docs` commands share: the one rule that decides which document a target
names (read here through `cat`), the repository a `--repo` names, the repository a
checkout names, and the person at a terminal a write may need."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

import pytest
from loom import cli_docs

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


TYPED = "https://ci:made-up@github.com/acme/widgets.git"
NAMED = "https://github.com/acme/widgets.git"


@pytest.mark.parametrize(
    "url", [TYPED, "https://ci@corp.example:made-up@github.com/acme/widgets.git"]
)
def test_a_typed_url_names_the_repository_of_the_same_url_without_its_user_info(
    wired: Wire, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    """Fails when the `repo` sent to `code.repos` holds the user info of the URL `--repo`
    was given, or when a URL with user info, one whose user name holds an `@` among them,
    does not name the repository the server lists for the URL without it."""
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [_trunk()]}],
            knowledge_get=[_found()],
            knowledge_update_metadata=[{"outcome": "updated", "confirm_results": []}],
        )
    )
    args = ["docs/auth.md", "--repo", url, "--document", "--seen", "a1b2c3d", "--note", "x"]
    docs(capsys, "confirm", *args)
    assert [b["repo"] for b in server.sent("code.repos")] == [NAMED]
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
def test_an_unknown_typed_repo_is_asked_for_and_named_without_the_user_info_of_its_url(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
) -> None:
    """Fails when the `repo` a command sends to `code.repos` for `--repo <url>`, or the
    line it prints for a repository the server does not know, holds the user info of the
    URL."""
    terminal(monkeypatch)
    server = wired(NoRepository())
    code, out, err = docs(capsys, *command, "--repo", TYPED)
    assert [b["repo"] for b in server.sent("code.repos")] == [NAMED]
    unknown = f"loom docs {command[0]}: {NAMED}: unknown to this server, or you cannot read it\n"
    assert (code, err) == (2, unknown)
    assert not holds_user_info(server, out, err)


# A `--repo` value that holds a `/` and names no owner and name, with what it is read as.
NO_OWNER_AND_NAME = [
    ("https://ci:made-up@", "https://"),
    ("https://", "https://"),
    ("/", "/"),
    ("name/", "name/"),
]


@pytest.mark.parametrize(("typed", "read"), NO_OWNER_AND_NAME)
def test_a_typed_repo_that_names_no_owner_and_name_names_no_repository(
    wired: Wire, capsys: pytest.CaptureFixture[str], typed: str, read: str
) -> None:
    """Fails when `confirm <path> --repo` with a value that holds a `/` and names no owner
    and name sends a request, or ends otherwise than with exit 2 and the line for a
    repository the server does not know. The server here lists one readable repository."""
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [_trunk()]}],
            knowledge_get=[_found()],
            knowledge_update_metadata=[{"outcome": "updated", "confirm_results": []}],
        )
    )
    args = ["docs/auth.md", "--repo", typed, "--document", "--seen", "a1b2c3d", "--note", "x"]
    unknown = f"loom docs confirm: {read}: unknown to this server, or you cannot read it\n"
    assert docs(capsys, "confirm", *args) == (2, "", unknown)
    assert server.bodies == {}


def test_stale_refresh_of_a_typed_repo_that_names_no_owner_and_name_refreshes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `stale --refresh --repo` with a value that holds a `/` and names no
    owner and name asks `code.repos` for a repository or refreshes one, or ends otherwise
    than with exit 2 and the server's note for a repository it does not know. The server
    here lists one readable repository."""
    note = "https://: not checked: unknown to this server, or you cannot read it"
    check = {"repo": "https://", "state": "not_checked", "reason": "unknown", "note": note}
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [_trunk()]}],
            code_refresh=[{}],
            knowledge_list=[{"rows": [], "checked": [check], "next_cursor": None}],
        )
    )
    code, out, err = docs(capsys, "stale", "--refresh", "--repo", "https://ci:made-up@")
    assert (code, out, err) == (2, note + "\n", "")
    assert server.sent("code.repos") == [] and server.sent("code.refresh") == []
    assert [b["repo"] for b in server.sent("knowledge.list")] == ["https://"]
    assert not holds_user_info(server, out, err)


def test_a_file_of_the_checkout_is_its_repositorys_document(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"docs/auth.md": "# Auth\n"})
    monkeypatch.chdir(root / "docs")
    server = wired(ScriptedServer(code_repos=[{"repos": [_trunk()]}], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "auth.md") == ("widgets", "repo-doc:r1:docs/auth.md")
    assert server.sent("code.repos")[0]["repo"] == ORIGIN


def test_a_file_of_the_checkout_asks_for_its_repository_without_the_origins_user_info(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every command that takes a file of the checkout as its document resolves it as
    `cat` does. Fails when the `repo` sent to `code.repos` holds the user info of the
    origin's URL, or when the file is no longer its repository's document."""
    root = tmp_path / "widgets"
    checkout(root, "https://ci:made-up@github.com/acme/widgets.git", {"docs/auth.md": "# Auth\n"})
    monkeypatch.chdir(root / "docs")
    server = wired(ScriptedServer(code_repos=[{"repos": [_trunk()]}], knowledge_get=[_found()]))
    assert _read_as(capsys, server, "auth.md") == ("widgets", "repo-doc:r1:docs/auth.md")
    assert [b["repo"] for b in server.sent("code.repos")] == ["https://github.com/acme/widgets.git"]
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
        {"repo_id": ""},  # its remote names no host, owner and name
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
        ({"repo_id": ""}, None),  # its remote names no host, owner and name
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
    empty id is a repository whose remote names no host, owner and name: `knowledge.list`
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
        "loom docs confirm: widgets: its remote names no host, owner and name, so its files "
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
