"""`loom docs enable` over a scripted server: an unknown repository and one the caller
cannot read answer alike; only a caller the server says can turn them on, at a terminal,
after reading what it does and answering yes, turns the documents on in the repository's
org, keeping the stored paths and link template unless --paths names others; a server
that serves no effects to show, and a repository whose files would have no address,
refuse before anything is asked; --json prints only the answer on standard output."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom import cli

from tests.unit.cli_commands import session_of
from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.docs_cli import BASE_URL, ScriptedServer, Wire, docs, terminal, wiring

EFFECTS = (
    "Turning it on puts widgets' Markdown in loom_search and the file hook for everyone who "
    "reads widgets, and makes Loom's copies read-only (you edit the file and commit)."
)
LINK = "https://github.com/acme/widgets/blob/{commit}/{path}"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def _enable(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    return docs(capsys, "enable", *args)


def _repo(
    namespace: str = "widgets",
    *,
    org: str = "acme",
    role: str = "admin",
    readable: bool = True,
    **documents: Any,
) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "primary_namespace": namespace,
        "readable": readable,
        "my_role": role,
        "documents": {
            "enabled": False,
            "paths": ["docs/**/*.md"],
            "link_template": LINK,
            "repo_id": "r1",
            "can_enable": role == "admin",
            "enable_effects": EFFECTS,
            **documents,
        },
    }


def _repos(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"repos": list(rows)}


@pytest.mark.parametrize(
    "rows", [[], [_repo("other")], [_repo(readable=False)], [{**_repo(), "primary_namespace": "x"}]]
)
def test_an_unknown_or_unreadable_repository_answers_alike(
    wired: Wire, capsys: pytest.CaptureFixture[str], rows: list[dict[str, Any]]
) -> None:
    server = wired(ScriptedServer(code_repos=[_repos(*rows)]))
    assert _enable(capsys, "--repo", "widgets") == (
        2,
        "",
        "loom docs enable: widgets: unknown to this server, or you cannot read it\n",
    )
    assert server.sent("code.repo.set_documents") == []


def test_owner_name_is_matched_by_the_server_and_names_one_repository(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(ScriptedServer(code_repos=[_repos(_repo(), _repo("widgets-ghe"))]))
    assert _enable(capsys, "--repo", "acme/widgets") == (
        2,
        "",
        "loom docs enable: acme/widgets names more than one repository (widgets, "
        "widgets-ghe); name one by its code namespace\n",
    )
    assert [b.get("repo") for b in server.sent("code.repos")] == ["acme/widgets"]


def test_a_repository_id_names_its_repository(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal(monkeypatch, "y")
    server = wired(
        ScriptedServer(
            code_repos=[_repos(_repo("other", repo_id="r2"), _repo())],
            code_repo_set_documents=[{"namespace": "widgets", "enabled": True}],
        )
    )
    assert _enable(capsys, "--repo", "repo:r1")[0] == 0
    assert [b.get("repo") for b in server.sent("code.repos")] == [None]
    assert server.sent("code.repo.set_documents")[0]["namespace"] == "widgets"


def test_only_a_caller_the_server_admits_turns_them_on(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(code_repos=[_repos(_repo(role="writer"))]))
    assert _enable(capsys, "--repo", "widgets") == (
        2,
        "",
        "loom docs enable: only an admin of widgets can turn on repository documents; ask one "
        "to run loom docs enable --repo widgets --org acme\n",
    )
    assert server.sent("code.repo.set_documents") == []


def test_the_command_named_for_an_administrator_carries_the_session_options(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command a writer is told to hand an administrator leaves out the
    `--org` and `--server` the run was given: run as written, it turns the documents on
    for a repository of the default session's server and org. Fails too when a run given
    neither names one."""
    wired(ScriptedServer(code_repos=[_repos(_repo(role="writer"))]))
    err = _enable(capsys, "--repo", "widgets", "--server", BASE_URL)[2]
    command = err.strip().partition("ask one to run ")[2]
    assert command == f"loom docs enable --repo widgets --org acme --server {BASE_URL}"
    assert session_of(command) == ("acme", BASE_URL, None)
    # A run given no session option.
    wired(ScriptedServer(code_repos=[_repos(_repo(role="writer"))]))
    assert cli.main(["docs", "enable", "--repo", "widgets"]) == 2
    assert capsys.readouterr().err.endswith(" ask one to run loom docs enable --repo widgets\n")


@pytest.mark.parametrize(
    "role",
    [
        "",  # a server with auth off: no grant, and everyone may
        "writer",  # an admin by a role the token claims, over a writer grant
    ],
)
def test_the_server_decides_who_can_whatever_the_grant(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    terminal(monkeypatch, "y")
    server = wired(
        ScriptedServer(
            code_repos=[_repos(_repo(role=role, can_enable=True))],
            code_repo_set_documents=[{"namespace": "widgets", "enabled": True}],
        )
    )
    assert _enable(capsys, "--repo", "widgets")[0] == 0
    assert server.sent("code.repo.set_documents")[0]["enabled"] is True


def test_without_a_terminal_it_shows_the_effects_and_changes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(code_repos=[_repos(_repo())]))
    assert _enable(capsys, "--repo", "widgets") == (
        2,
        f"{EFFECTS}\nPaths: docs/**/*.md\n",
        "loom docs enable: a person must run this in their own terminal; agents: tell the user\n",
    )
    assert server.sent("code.repo.set_documents") == []


def test_no_changes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    shown = terminal(monkeypatch, "n")
    server = wired(ScriptedServer(code_repos=[_repos(_repo())]))
    assert _enable(capsys, "--repo", "widgets") == (
        1,
        f"{EFFECTS}\nPaths: docs/**/*.md\nnothing was changed\n",
        "",
    )
    assert shown == ["Turn on repository documents for widgets? [y/N] "]
    assert server.sent("code.repo.set_documents") == []


def test_yes_turns_them_on_with_the_stored_paths_and_link(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the org of the repository's row, which a listing may serve beside the session's."""
    terminal(monkeypatch, "yes")
    server = wired(
        ScriptedServer(
            code_repos=[_repos(_repo(org="platform"))],
            code_repo_set_documents=[{"namespace": "widgets", "enabled": True}],
        )
    )
    code, out, err = _enable(capsys, "--repo", "widgets")
    assert (code, err) == (0, "")
    assert out.splitlines()[-1] == (
        "repository documents are on for widgets; the next ingest pass brings the files over"
    )
    (sent,) = server.sent("code.repo.set_documents")
    keys = ("org", "namespace", "enabled", "paths", "link_template")
    assert {k: sent[k] for k in keys} == {
        "org": "platform",
        "namespace": "widgets",
        "enabled": True,
        "paths": ["docs/**/*.md"],
        "link_template": LINK,
    }


def test_the_notes_of_the_write_follow_the_confirmation_and_json_prints_none(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the confirmation of a write whose answer names a field the server did
    not apply and a part it could not read is printed without those two lines on
    standard error, when they change standard output, or when `--json`, which prints the
    answer, prints a note."""
    terminal(monkeypatch, "yes", "yes", "yes")
    written = {"namespace": "widgets", "enabled": True}

    def server(**noted: Any) -> ScriptedServer:
        return ScriptedServer(
            code_repos=[_repos(_repo())], code_repo_set_documents=[{**written, **noted}]
        )

    wired(server())
    code, plain, err = _enable(capsys, "--repo", "widgets")
    assert (code, err) == (0, "") and plain.splitlines()[-1].startswith("repository documents")
    wired(server(**NOTED))
    assert _enable(capsys, "--repo", "widgets") == (0, plain, NOTES)
    wired(server(**NOTED))
    code, out, err = _enable(capsys, "--repo", "widgets", "--json")
    assert code == 0 and json.loads(out) == {**written, **NOTED} and "zz_" not in err


def test_paths_replace_the_stored_ones(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal(monkeypatch, "y")
    answer = {"namespace": "widgets", "enabled": True, "paths": ["*.md", "guides/**/*.md"]}
    server = wired(
        ScriptedServer(code_repos=[_repos(_repo(enabled=True))], code_repo_set_documents=[answer])
    )
    code, out, err = _enable(
        capsys, "--repo", "widgets", "--paths", "*.md", "guides/**/*.md", "--json"
    )
    assert (code, json.loads(out)) == (0, answer)
    assert err == f"{EFFECTS}\nPaths: *.md, guides/**/*.md\n"
    assert server.sent("code.repo.set_documents")[0]["paths"] == ["*.md", "guides/**/*.md"]


@pytest.mark.parametrize("paths", [[], ["docs/**/*.md"]])
def test_already_on_exits_0(
    wired: Wire, capsys: pytest.CaptureFixture[str], paths: list[str]
) -> None:
    server = wired(ScriptedServer(code_repos=[_repos(_repo(enabled=True, role="viewer"))] * 2))
    args = ["--repo", "widgets", *(["--paths", *paths] if paths else [])]
    said = "widgets: repository documents are already on (docs/**/*.md)\n"
    assert _enable(capsys, *args) == (0, said, "")
    assert _enable(capsys, *args, "--json") == (0, "", said)
    assert server.sent("code.repo.set_documents") == []


@pytest.mark.parametrize("role", ["admin", "writer"])
def test_a_repository_whose_files_have_no_address_is_refused_before_the_prompt(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    shown = terminal(monkeypatch, "y")
    server = wired(ScriptedServer(code_repos=[_repos(_repo(role=role, repo_id=""))]))
    assert _enable(capsys, "--repo", "widgets") == (
        2,
        "",
        "loom docs enable: widgets: its remote names no host, owner and name, so its files "
        "have no document address\n",
    )
    assert shown == []
    assert server.sent("code.repo.set_documents") == []


def test_an_older_server_without_the_effects_changes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal(monkeypatch, "y")
    older = _repo()
    del older["documents"]["enable_effects"]
    server = wired(ScriptedServer(code_repos=[_repos(older)]))
    assert _enable(capsys, "--repo", "widgets") == (
        2,
        "",
        "this server does not support repository-document notices; nothing was changed\n",
    )
    assert server.sent("code.repo.set_documents") == []


def test_a_refusal_of_the_server_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal(monkeypatch, "y")
    refused = (403, {"detail": {"code": "FORBIDDEN", "message": "needs admin on widgets"}})
    wired(ScriptedServer(code_repos=[_repos(_repo())], code_repo_set_documents=[refused]))
    code, _, err = _enable(capsys, "--repo", "widgets")
    assert (code, err) == (2, "loom docs enable: needs admin on widgets (FORBIDDEN)\n")
