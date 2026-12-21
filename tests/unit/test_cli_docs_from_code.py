"""`loom docs from-code`: a drafted document as four lines that name who publishes it and
the commands that review and publish it; a tree as a row a document, then why it stopped
or how many modules are left and the command that goes on; one line a part left out."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from loom import cli

from tests.unit.docs_cli import ScriptedServer, Wire, checkout, holds_user_info, wiring
from tests.unit.test_checkout import SENT, reads_alike

DRAFT_ID = "7f3a9c1e-0000-4000-8000-000000000001"
NOT_NAMED_LINE = (
    "loom docs from-code: --repo, or without it the origin of this checkout, names no "
    "repository; pass --repo with the host and path of the repository (no @, ? or #), "
    "its repo:<id> or its code namespace\n"
)
RESUME = "c-91e2"


def docs(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """`loom docs <args>` with no session option, so a printed command repeats none."""
    code = cli.main(["docs", *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def _row(uri: str, outcome: str, **fields: Any) -> dict[str, Any]:
    return {"source_uri": uri, "path": uri.split(":", 1)[1], "outcome": outcome, "note": "n"} | (
        fields
    )


def _answer(rows: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    return {"namespace": "code-shop", "repo": "acme/shop", "documents": rows} | fields


def test_single_path_lines(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    row = _row(
        "code-doc:services/upload",
        "draft",
        draft_id=DRAFT_ID,
        facts=41,
        citations_checked=41,
        citations_dropped=0,
        purpose_from="readme",
    )
    server = wired(ScriptedServer(code_draft_doc=[_answer([row])]))
    assert docs(capsys, "from-code", "services/upload", "--repo", "acme/shop") == (
        0,
        "code-doc:services/upload in code-shop  draft 7f3a9c1e  41 facts, 41 citations "
        "checked, 0 dropped, purpose from README\n"
        "Held as a draft; nobody's search returns it until a maintainer of acme/shop "
        "publishes it.\n"
        "Review:  loom docs diff 7f3a9c1e --uri knowledge:code-shop/code-doc:services/upload\n"
        "Publish: loom docs publish 7f3a9c1e --uri knowledge:code-shop/code-doc:services/upload\n",
        "",
    )
    (sent,) = server.sent("code.draft_doc")
    assert sent["repo"] == "acme/shop" and sent["path"] == "services/upload"
    # The trunk, never the token's first namespace: the transport drops the empty name
    assert "namespace" not in sent and sent["tree"] is False


def test_tree_rows_and_left_line(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    rows = [
        _row(
            "code-doc:services/billing",
            "draft",
            draft_id=DRAFT_ID,
            facts=52,
            purpose_from="model",
            cost_usd=0.004,
        ),
        _row("code-doc:services/auth", "unchanged"),
        _row(
            "code-doc:services/legacy",
            "skipped",
            skip_reason="rejected",
            rejected={
                "by": "alice (person)",
                "at": "2026-12-10T09:00:00.000Z",
                "note": "covered by the billing document",
            },
            command="loom docs from-code services/legacy --repo acme/shop --again",
        ),
        _row(
            "code-doc:services/upload",
            "edited_since_draft",
            command="loom docs from-code services/upload --repo acme/shop --replace-edits",
        ),
    ]
    answer = _answer(rows, next_cursor=RESUME, remaining=20)
    wired(ScriptedServer(code_draft_doc=[answer]))
    code, out, err = docs(capsys, "from-code", "services", "--tree", "--repo", "acme/shop")
    assert (code, err) == (0, "")
    assert out == (
        "drafted    code-doc:services/billing   52 facts, purpose from a model, model $0.004\n"
        "unchanged  code-doc:services/auth\n"
        'skipped    code-doc:services/legacy    rejected by alice (person) on 2026-12-10: "covered'
        ' by the billing document"; to draft it anyway: loom docs from-code services/legacy '
        "--repo acme/shop --again\n"
        "not drafted code-doc:services/upload   edited after it was drafted; update the marked "
        "sections by hand, or replace the edits: loom docs from-code services/upload --repo "
        "acme/shop --replace-edits\n"
        "20 modules left: loom docs from-code services --tree --repo acme/shop --resume c-91e2\n"
    )


def test_the_resume_command_repeats_again_and_replace_edits(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """The rest of the tree and its index page are drafted with the flags the run was
    given; a count past 2,000 modules is a floor."""
    answer = _answer([], next_cursor=RESUME, remaining=1_991, remaining_lower_bound=True)
    server = wired(ScriptedServer(code_draft_doc=[answer, answer]))
    flags = ("--again", "--replace-edits")
    _, out, _ = docs(capsys, "from-code", "services", "--tree", "--repo", "acme/shop", *flags)
    assert out == (
        "1,991+ modules left: loom docs from-code services --tree --repo acme/shop --again "
        "--replace-edits --resume c-91e2\n"
    )
    _, out, _ = docs(capsys, "from-code", "services", "--tree", "--repo", "acme/shop", "--again")
    assert out.endswith(" --again --resume c-91e2\n")
    first, second = server.sent("code.draft_doc")
    assert (first["again"], first["replace_edits"]) == (True, True)
    assert (second["again"], second["replace_edits"]) == (True, False)


def test_an_unknown_outcome_prints_as_its_own_word(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer(code_draft_doc=[_answer([_row("code-doc:src", "deferred")])]))
    assert docs(capsys, "from-code", "src", "--tree", "--repo", "acme/shop") == (
        0,
        "deferred   code-doc:src\n",
        "",
    )


def test_stopped_lines(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    rows = [_row("code-doc:services/auth", "unchanged")]
    answer = _answer(rows, next_cursor=RESUME, remaining=12, stopped="author_drafts_max")
    server = wired(ScriptedServer(code_draft_doc=[answer]))
    code, out, _ = docs(
        capsys, "from-code", "services", "--tree", "--repo", "acme/shop", "--resume", "c-0"
    )
    assert code == 0
    assert out.splitlines()[1:] == [
        "stopped: 20 drafts by you wait for review in code-shop, the most one author may have.",
        "Publish or reject some (loom docs drafts --namespace code-shop), then run: loom docs "
        "from-code services --tree --repo acme/shop --resume c-91e2",
    ]
    assert server.sent("code.draft_doc")[0]["cursor"] == "c-0"


def test_the_index_page_left_and_a_done_tree(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    left = _answer([_row("code-doc:services/auth", "unchanged")], next_cursor=RESUME)
    index = _row("code-doc-index:services", "draft", draft_id=DRAFT_ID, purpose_from="none")
    done = _answer([index], next_cursor=None)
    wired(ScriptedServer(code_draft_doc=[left, done]))
    _, out, _ = docs(capsys, "from-code", "services", "--tree", "--repo", "acme/shop")
    assert out.splitlines()[-1] == (
        "the index page is left: loom docs from-code services --tree --repo acme/shop "
        "--resume c-91e2"
    )
    _, out, _ = docs(capsys, "from-code", "services", "--tree", "--repo", "acme/shop")
    assert out == "drafted    code-doc-index:services   the index of the modules\n"


def test_namespace_flag_outside_the_trunk(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    uri = "code-doc:github.com/acme/shop/src"
    row = _row(uri, "draft", path="src", draft_id=DRAFT_ID, facts=3, purpose_from="none")
    tree = _answer([row], namespace="team-arch", next_cursor=RESUME, remaining=4)
    one = _answer([row], namespace="team-arch")
    server = wired(ScriptedServer(code_draft_doc=[one, tree]))
    _, out, _ = docs(capsys, "from-code", "src", "--repo", "acme/shop", "--namespace", "team-arch")
    assert out.splitlines()[1:3] == [
        "Held as a draft; nobody's search returns it until a writer of team-arch publishes it.",
        f"Review:  loom docs diff 7f3a9c1e --uri knowledge:team-arch/{uri}",
    ]
    assert server.sent("code.draft_doc")[0]["namespace"] == "team-arch"
    _, out, _ = docs(
        capsys, "from-code", "src", "--tree", "--repo", "acme/shop", "--namespace", "team-arch"
    )
    assert out.splitlines()[-1] == (
        "4 modules left: loom docs from-code src --tree --repo acme/shop --namespace team-arch "
        "--resume c-91e2"
    )


def test_a_resume_with_no_rows_repeats_the_namespace(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tree call can answer no rows (it passed over every module it considered); its
    cursor is bound to the namespace written to, so the command names it again."""
    answer = _answer([], namespace="team-arch", next_cursor=RESUME)
    wired(ScriptedServer(code_draft_doc=[answer]))
    _, out, _ = docs(
        capsys, "from-code", "src", "--tree", "--repo", "acme/shop", "--namespace", "team-arch"
    )
    assert out == (
        "the index page is left: loom docs from-code src --tree --repo acme/shop --namespace "
        "team-arch --resume c-91e2\n"
    )


def test_the_publisher_follows_the_address_and_path(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """A trunk's address is the row's path, even a path that reads as host/owner/name;
    anywhere else the repository comes before it, `repo:<id>` without a remote."""
    trunk = _row("code-doc:src/acme/shop", "draft", draft_id=DRAFT_ID, purpose_from="none")
    by_id = _row("code-doc:repo:a1b2c3d4e5/src", "draft", path="src", draft_id=DRAFT_ID)
    wired(
        ScriptedServer(code_draft_doc=[_answer([trunk]), _answer([by_id], namespace="team-arch")])
    )
    _, out, _ = docs(
        capsys, "from-code", "src/acme/shop", "--repo", "acme/shop", "--namespace", "code-shop"
    )
    assert "a maintainer of acme/shop" in out.splitlines()[1]
    _, out, _ = docs(capsys, "from-code", "src", "--repo", "acme/shop", "--namespace", "team-arch")
    assert "a writer of team-arch" in out.splitlines()[1]


def test_older_server(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    wired(ScriptedServer())
    assert docs(capsys, "from-code", "src", "--repo", "acme/shop") == (
        2,
        "",
        "this server does not draft documents from code yet; update it\n",
    )


def test_a_refusal_prints_the_servers_sentence(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    message = (
        "You can't add documents to acme/shop: that needs maintainer. Pass --namespace "
        "<a namespace you write>, or ask a maintainer of acme/shop."
    )
    refused = (
        403,
        {"detail": {"code": "AUTH_INSUFFICIENT", "message": message, "reason": "namespace_role"}},
    )
    wired(ScriptedServer(code_draft_doc=[refused]))
    assert docs(capsys, "from-code", "src", "--repo", "acme/shop") == (
        2,
        "",
        f"loom docs from-code: {message} (namespace_role)\n",
    )


@pytest.mark.parametrize(
    "typed",
    [
        "https://ci:made-up@git.example/acme/api.git",
        "ci:made-up@git.example/acme/api",
        "ci@git.example:acme/api.git",
    ],
)
@pytest.mark.parametrize("named", ["origin", "--repo"])
def test_a_repository_with_a_login_is_sent_and_printed_as_its_host_owner_and_name(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    typed: str,
    named: str,
) -> None:
    """Fails when a `--repo` or an origin that holds a login is sent as `repo` of
    `code.draft_doc` otherwise than as its `host/owner/name` alone, or when the command
    printed to continue a tree names the repository otherwise than as it was sent."""
    answer = _answer([_row("code-doc:services/auth", "unchanged")], next_cursor=RESUME, remaining=3)
    server = wired(ScriptedServer(code_draft_doc=[answer]))
    if named == "origin":
        checkout(tmp_path / "api", typed, {"services/a.py": "x = 1\n"})
        monkeypatch.chdir(tmp_path / "api")
    given = ("--repo", typed) if named == "--repo" else ()
    code, out, err = docs(capsys, "from-code", "services", "--tree", *given)
    assert (code, err) == (0, "")
    (sent,) = server.sent("code.draft_doc")
    assert sent["repo"] == "git.example/acme/api"
    assert out.endswith(
        "3 modules left: loom docs from-code services --tree --repo "
        "git.example/acme/api --resume c-91e2\n"
    )
    assert not holds_user_info(server, out, err)


@pytest.mark.parametrize(("typed", "sent"), SENT)
@pytest.mark.parametrize("named", ["origin", "--repo"])
def test_a_repository_is_sent_and_printed_as_a_text_both_builds_read_as_the_one_given(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    typed: str,
    sent: str | None,
    named: str,
) -> None:
    """Fails when a `--repo` or an origin written `host:path` whose path holds a `:` is
    sent as `repo` of `code.draft_doc` as its host and path, a text the two builds that
    serve during an upgrade read as two repositories, so a draft is written under the
    repository each reads in the value; or when the command printed to continue a tree
    names the repository otherwise than as it was sent. Such a value goes as read, and
    one that holds an `@` is sent nowhere and ends the command with the line that names
    what `--repo` takes."""
    answer = _answer([_row("code-doc:services/auth", "unchanged")], next_cursor=RESUME, remaining=3)
    server = wired(ScriptedServer(code_draft_doc=[answer]))
    if named == "origin":
        checkout(tmp_path / "api", typed, {"services/a.py": "x = 1\n"})
        monkeypatch.chdir(tmp_path / "api")
    given = ("--repo", typed) if named == "--repo" else ()
    code, out, err = docs(capsys, "from-code", "services", "--tree", *given)
    if sent is None:
        assert (code, out, err) == (2, "", NOT_NAMED_LINE) and server.bodies == {}
        return
    assert (code, err) == (0, "")
    assert [body["repo"] for body in server.sent("code.draft_doc")] == [sent]
    assert reads_alike(typed, sent)
    assert out.endswith(
        f"3 modules left: loom docs from-code services --tree --repo {sent} --resume c-91e2\n"
    )


@pytest.mark.parametrize("named", ["origin", "--repo"])
@pytest.mark.parametrize("option", [(), ("--json",)], ids=("text", "json"))
def test_a_repository_whose_path_has_more_than_two_parts_is_sent_and_printed_by_every_part(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    named: str,
    option: tuple[str, ...],
) -> None:
    """Fails when a `--repo` or an origin whose path has more than two parts is sent as
    `repo` of `code.draft_doc`, or printed in the command that continues a tree,
    without a part of its path (the server matches a name by its last two parts) or
    with a part of its login, on standard output, on standard error or under `--json`."""
    typed = "https://ci:made-up@git.example/acme/platform/api.git"
    answer = _answer([_row("code-doc:services/auth", "unchanged")], next_cursor=RESUME, remaining=3)
    server = wired(ScriptedServer(code_draft_doc=[answer]))
    if named == "origin":
        checkout(tmp_path / "api", typed, {"services/a.py": "x = 1\n"})
        monkeypatch.chdir(tmp_path / "api")
    given = ("--repo", typed) if named == "--repo" else ()
    code, out, err = docs(capsys, "from-code", "services", "--tree", *given, *option)
    assert (code, err) == (0, "")
    (sent,) = server.sent("code.draft_doc")
    assert sent["repo"] == "git.example/acme/platform/api"
    if not option:
        assert out.endswith(
            "3 modules left: loom docs from-code services --tree --repo "
            "git.example/acme/platform/api --resume c-91e2\n"
        )
    assert not holds_user_info(server, out, err)


@pytest.mark.parametrize(
    "reference",
    [
        "https://made/up@git.example/acme/api.git",
        "ci:made-up@git.example/api",
        "https://git.example/acme/api.git?name=made-up",
        "git.example/acme/api#made-up",
    ],
)
@pytest.mark.parametrize("named", ["origin", "--repo"])
@pytest.mark.parametrize("option", [(), ("--json",), ("--tree",)], ids=("text", "json", "tree"))
def test_a_reference_that_names_no_host_owner_and_name_is_not_sent_or_printed(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reference: str,
    named: str,
    option: tuple[str, ...],
) -> None:
    """Fails when `loom docs from-code`, for a `--repo` or an origin that holds `://`, an
    `@`, a `?` or a `#` and names no `host/owner/name`, sends a request, prints a part
    of the value on standard output, on standard error or under `--json`, or ends
    otherwise than with exit 2 and the line that names what `--repo` takes."""
    server = wired(ScriptedServer(code_draft_doc=[_answer([])]))
    if named == "origin":
        checkout(tmp_path / "api", reference, {"services/a.py": "x = 1\n"})
        monkeypatch.chdir(tmp_path / "api")
    given = ("--repo", reference) if named == "--repo" else ()
    assert docs(capsys, "from-code", "services", *option, *given) == (
        2,
        "",
        "loom docs from-code: --repo, or without it the origin of this checkout, names no "
        "repository; pass --repo with the host and path of the repository (no @, ? or #), "
        "its repo:<id> or its code namespace\n",
    )
    assert server.bodies == {}


def test_no_repository_outside_a_checkout(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = wired(ScriptedServer())
    code, out, err = docs(capsys, "from-code", "src")
    assert (code, out) == (2, "")
    assert "name the repository with --repo" in err
    assert server.sent("code.draft_doc") == []


def test_degraded_parts_print_a_line_each(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    row = _row("code-doc:src", "draft", draft_id=DRAFT_ID, facts=3, purpose_from="none")
    degraded = [
        "purpose_model_skipped",
        "called_by_unread",
        "files_truncated",
        "protected_skipped",
        "paths_refused_skipped",
        "new_part",
    ]
    answer = _answer([row], degraded=degraded, ignored_args=["replace_edits"])
    wired(ScriptedServer(code_draft_doc=[answer]))
    _, out, err = docs(capsys, "from-code", "src", "--repo", "acme/shop")
    # Worded once, on standard output; of the notes only the fields not applied
    assert err == "not applied by the server: replace_edits\n"
    assert out.splitlines()[4:] == [
        "purpose: no model wrote it this time (the namespace's daily cost cap is reached, or "
        "the model call failed); the next run asks again.",
        "Called by: the code index did not answer; redraft to fill it.",
        "files: only the first 5,000 files under the path were read.",
        "protected: a person protected some of these documents against agents' writes; "
        "they were passed over.",
        "paths: some modules' paths cannot be written as a document's paths entry; they were "
        "passed over.",
        "new_part: left out this time.",
    ]


def test_single_path_unchanged_with_a_waiting_draft_prints_review(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    waiting = _row("code-doc:src", "unchanged", draft_id=DRAFT_ID)
    alone = _row("code-doc:src", "unchanged")
    wired(ScriptedServer(code_draft_doc=[_answer([waiting]), _answer([alone])]))
    _, out, _ = docs(capsys, "from-code", "src", "--repo", "acme/shop")
    assert out == (
        "unchanged  code-doc:src\n"
        "Held as a draft; nobody's search returns it until a maintainer of acme/shop "
        "publishes it.\n"
        "Review:  loom docs diff 7f3a9c1e --uri knowledge:code-shop/code-doc:src\n"
    )
    _, out, _ = docs(capsys, "from-code", "src", "--repo", "acme/shop")
    assert out == "unchanged  code-doc:src\n"


def test_json_prints_the_answer(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    answer = _answer([_row("code-doc:src", "unchanged")])
    wired(ScriptedServer(code_draft_doc=[answer]))
    code, out, _ = docs(capsys, "from-code", "src", "--repo", "acme/shop", "--json")
    assert code == 0 and json.loads(out) == answer
