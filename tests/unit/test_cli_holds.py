"""`loom holds` (the Python SDK's command): what each subcommand sends and prints, the
command a dry run prints to apply itself, the confirm and hash of a change that lets
something run, and a refusal's exit."""

from __future__ import annotations

import argparse
import base64
import json
import shlex
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import _checkout, cli, cli_holds

from server.cli.login import SDK_COMMANDS
from server.core.errors import ValidationError
from server.knowledge.domain.legal_holds import Target, normalized_targets
from tests.unit.cli_commands import parsed
from tests.unit.test_checkout import IDENTITIES, TYPED, read_one_release_behind
from tests.unit.test_cli_curator import _wired

HOLD = {
    "hold_id": "H-7",
    "namespace": "legal",
    "state": "active",
    "reason": "Matter 2026-14",
    "targets": [
        {"kind": "source", "value": "weekly-planning", "source_state": "live", "title": ""},
        {"kind": "document", "value": "docs://acme-msa.pdf", "title": "Acme MSA"},
    ],
    "placed_by": "human:ana@acme.com",
    "placed_at": "2026-12-03T09:30:00Z",
    "released_by": "",
    "released_at": None,
    "coverage": [
        {"target": "source:weekly-planning", "documents": 31},
        {"target": "document:docs://acme-msa.pdf", "documents": 1},
    ],
    "documents": 32,
}
NOTHING = {
    "deferred_deletions": {},
    "erasures": [],
    "documents_let_go": 32,
    "let_go_kept": [],
    "preview_sha256": "",
}
WAITING = {
    "deferred_deletions": {"retention": 3, "source_retired": 2},
    "erasures": [],
    "documents_let_go": 32,
    "let_go_kept": [{"hold_id": "H-9", "documents": 2}],
    "preview_sha256": "c" * 64,
}


class _Wire:
    """A server that answers each op from a queue of (status, body) and keeps what it got."""

    def __init__(self, *replies: tuple[int, Any]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path.removeprefix("/v1/"), json.loads(request.content)))
        status, body = self.replies.pop(0)
        return httpx.Response(status, json=body)


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["holds", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def wire(*replies: tuple[int, Any]) -> _Wire:
        return _wired(monkeypatch, tmp_path, _Wire(*replies))

    return wire


def test_holds_is_listed_among_the_sdk_commands() -> None:
    assert "holds" in SDK_COMMANDS
    assert ("holds", cli_holds) in cli.FAMILIES


def test_show_prints_the_hold_and_how_to_list_its_documents(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired((200, {"hold": HOLD, "documents": [], "next_cursor": None}))
    code, out, err = _run(capsys, "show", "h-7", "--namespace", "legal", "--org", "acme")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "H-7 · legal · Matter 2026-14 · active · placed by ana@acme.com on 2026-12-03 09:30 UTC",
        "Targets: source weekly-planning (live) · 31 documents; "
        "document Acme MSA (docs://acme-msa.pdf) · 1 document",
        "Covers 32 documents",
        "List the documents with: loom holds show H-7 --namespace legal --documents --org acme",
    ]
    op, body = wire.calls[0]
    assert op == "knowledge.legal_hold.get" and body["hold_id"] == "h-7"


def test_show_prints_what_the_server_left_out_after_the_hold(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The text goes to stdout and the answer's notes to stderr after it; under --json
    the notes stay in the answer."""
    degraded = ["identity: holds_unverified"]
    answer = {"hold": HOLD, "documents": [], "next_cursor": None, "degraded": degraded}
    wired((200, answer), (200, answer))
    code, out, err = _run(capsys, "show", "h-7", "--namespace", "legal")
    assert code == 0 and out.startswith("H-7 · legal · Matter 2026-14")
    assert err.splitlines() == ["degraded: identity: holds_unverified"]
    code, out, err = _run(capsys, "show", "h-7", "--namespace", "legal", "--json")
    assert (code, err) == (0, "") and json.loads(out)["degraded"] == degraded


def test_a_release_with_nothing_waiting_applies_at_once(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired((200, {"released": True, "would_run": NOTHING, "hold": HOLD}))
    code, out, _ = _run(capsys, "release", "H-7", "--namespace", "legal")
    assert code == 0
    assert (
        out.strip()
        == "Released H-7 in legal. It no longer preserves its 32 documents. Nothing waited on it."
    )
    assert "confirm" not in wire.calls[0][1]


def test_a_dry_run_prints_the_command_that_applies_it(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, {"released": False, "would_run": WAITING, "hold": HOLD}))
    code, out, _ = _run(
        capsys, "release", "H-7", "--namespace", "legal", "--dry-run", "--org", "acme"
    )
    assert code == 0
    lines = out.splitlines()
    assert lines[0] == (
        "Releasing H-7 (legal, Matter 2026-14) stops preserving its 32 documents; "
        "H-9 still preserves 2 of them."
    )
    assert "  5 documents deleted (retention passed 3, source retired 2)" in lines
    assert "    2 of them can be restored for 89 days; the other 3 are deleted for good" in lines
    command = lines[-1].strip()
    assert command == (
        f"loom holds release H-7 --namespace legal --org acme --confirm H-7 --preview-sha256 {'c' * 64}"
    )
    assert "--dry-run" not in shlex.split(command)


def test_confirm_and_hash_go_together(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wire = wired()
    code, _, err = _run(capsys, "release", "H-7", "--namespace", "legal", "--confirm", "H-7")
    assert code == 2 and "go together" in err and wire.calls == []


def test_off_a_terminal_a_change_that_needs_confirming_changes_nothing(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    refusal = {
        "detail": {
            "code": "CONFIRM_REQUIRED",
            "message": "confirm",
            "would_run": {**WAITING, "preview_sha256": ""},
        }
    }
    wire = wired((422, refusal))
    code, out, _ = _run(capsys, "release", "H-7", "--namespace", "legal")
    assert code == 1 and out.splitlines()[-1] == cli_holds._OFF_TERMINAL
    assert len(wire.calls) == 1


def test_at_a_terminal_the_person_types_the_hold_id(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "h-7")
    refusal = {"detail": {"code": "CONFIRM_REQUIRED", "message": "confirm", "would_run": WAITING}}
    wire = wired(
        (422, refusal),
        (200, {"released": False, "would_run": WAITING, "hold": HOLD}),
        (200, {"released": True, "would_run": WAITING, "hold": HOLD}),
    )
    code, out, _ = _run(capsys, "release", "H-7", "--namespace", "legal")
    assert code == 0
    sent = wire.calls[2][1]
    assert sent["confirm"] == "H-7" and sent["preview_sha256"] == "c" * 64
    assert out.splitlines()[-1] == "Released H-7 in legal. The deletions start within 15 minutes."


def test_at_a_terminal_the_previews_notes_come_before_the_prompt(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the server could not read for the preview is shown before the person types
    the hold id, not only after the change is applied."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _typed("H-7"))
    refusal = {"detail": {"code": "CONFIRM_REQUIRED", "message": "confirm", "would_run": WAITING}}
    preview = {
        "released": False,
        "would_run": WAITING,
        "hold": HOLD,
        "degraded": ["example: preview_part_unread"],
    }
    wired(
        (422, refusal),
        (200, preview),
        (200, {"released": True, "would_run": WAITING, "hold": HOLD}),
    )
    code, out, err = _run(capsys, "release", "H-7", "--namespace", "legal", "--json")
    assert code == 0 and json.loads(out)["released"] is True
    # Under --json every line for a person is on stderr, in the order it was printed.
    assert err.index("degraded: example: preview_part_unread") < err.index("Type H-7")


STALE = {
    "detail": {
        "code": "PRECONDITION_FAILED",
        "reason": "preview_stale",
        "message": "stale",
        "would_run": WAITING,
    }
}


def test_at_a_terminal_a_stale_confirm_prints_the_new_counts(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "H-7")
    refusal = {"detail": {"code": "CONFIRM_REQUIRED", "message": "confirm", "would_run": WAITING}}
    wired(
        (422, refusal),
        (200, {"released": False, "would_run": WAITING, "hold": HOLD}),
        (409, STALE),
    )
    code, out, err = _run(capsys, "release", "H-7", "--namespace", "legal")
    fresh = [*cli_holds.run_lines(WAITING), cli_holds._STALE]
    assert (code, err) == (1, "") and out.splitlines()[-len(fresh) :] == fresh


def _typed(answer: str) -> Any:
    """`input` as Python runs it off a console: the prompt written to sys.stdout."""

    def typed(prompt: str = "") -> str:
        sys.stdout.write(prompt)
        return answer

    return typed


def test_at_a_terminal_json_prints_the_answer_alone_on_stdout(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _typed("H-7"))
    refusal = {"detail": {"code": "CONFIRM_REQUIRED", "message": "confirm", "would_run": WAITING}}
    done = {"released": True, "would_run": WAITING, "hold": HOLD}
    wired(
        (422, refusal), (200, {"released": False, "would_run": WAITING, "hold": HOLD}), (200, done)
    )
    code, out, err = _run(capsys, "release", "H-7", "--namespace", "legal", "--json")
    assert code == 0 and json.loads(out) == done
    assert "Type H-7 to release it: " in err and cli_holds.run_lines(WAITING)[0] in err


@pytest.mark.parametrize("tty", [True, False], ids=["terminal", "script"])
def test_json_keeps_a_refusals_lines_off_stdout(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tty: bool
) -> None:
    """At a terminal a stale confirm, off one a change that needs confirming: the lines
    for a person go to stderr, and stdout stays empty."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    monkeypatch.setattr("builtins.input", _typed("H-7"))
    refusal = {"detail": {"code": "CONFIRM_REQUIRED", "message": "confirm", "would_run": WAITING}}
    wired(
        (422, refusal), (200, {"released": False, "would_run": WAITING, "hold": HOLD}), (409, STALE)
    )
    code, out, err = _run(capsys, "release", "H-7", "--namespace", "legal", "--json")
    last = cli_holds._STALE if tty else cli_holds._OFF_TERMINAL
    assert (code, out) == (1, "") and err.splitlines()[-1] == last


def test_the_help_names_where_the_sources_are(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["holds", "--help"])
    assert e.value.code == 0
    assert "loom knowledge source list --namespace" in capsys.readouterr().out


def test_a_stale_preview_prints_the_new_counts(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((409, STALE))
    code, out, _ = _run(
        capsys,
        "release",
        "H-7",
        "--namespace",
        "legal",
        "--confirm",
        "H-7",
        "--preview-sha256",
        "d" * 64,
    )
    assert code == 1 and out.splitlines()[-1] == cli_holds._STALE


def test_a_refusal_exits_1_with_the_servers_code(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {
        "detail": {
            "code": "PRECONDITION_FAILED",
            "reason": "holds_not_in_release",
            "message": "not placed here",
        }
    }
    wire = wired((409, refusal))
    code, _, err = _run(
        capsys,
        "place",
        "--namespace",
        "legal",
        "--reason",
        "Matter 2026-14",
        "--source",
        "weekly-planning",
    )
    assert code == 1 and err.strip() == "loom holds: PRECONDITION_FAILED: not placed here"
    op, body = wire.calls[0]
    assert op == "knowledge.legal_hold.place"
    assert body["targets"] == [{"kind": "source", "value": "weekly-planning"}]


def test_list_every_namespace_says_when_some_were_left_out(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired(
        (
            200,
            {"holds": [HOLD], "next_cursor": None, "partial": True, "placement": "not_in_release"},
        )
    )
    code, out, _ = _run(capsys, "list", "--namespace", "legal", "--all-namespaces")
    assert code == 0 and out.splitlines()[-1] == cli_holds._PARTIAL
    assert wire.calls[0][1]["namespaces"] == ["*"]


def _signed_in(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, default: str) -> _Wire:
    """A token of org acme whose default namespace the server names as `default` ("" for
    none), and a server that answers one listing."""
    listing = (200, {"holds": [HOLD], "next_cursor": None, "placement": "open"})
    wire = _Wire(listing)

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/me/default-namespace":
            return httpx.Response(200, json={"org": "acme", "namespace": default, "readable": []})
        return wire(request)

    _wired(monkeypatch, tmp_path, server)
    claims = base64.urlsafe_b64encode(json.dumps({"org": "acme"}).encode()).decode()
    monkeypatch.setenv("LOOM_API_KEY", f"e30.{claims.rstrip('=')}.sig")
    return wire


def test_list_every_namespace_needs_no_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `list --all-namespaces` needs `--namespace`, sends no namespace for the
    server's admin check, or says it read one namespace."""
    wire = _signed_in(monkeypatch, tmp_path, "legal")
    code, out, err = _run(capsys, "list", "--all-namespaces")
    assert (code, err) == (0, "") and "H-7" in out
    [(op, body)] = wire.calls
    assert (op, body["namespace"], body["namespaces"]) == (
        "knowledge.legal_hold.list",
        "legal",
        ["*"],
    )


def test_list_every_namespace_with_no_default_namespace_asks_for_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _signed_in(monkeypatch, tmp_path, "")
    assert _run(capsys, "list", "--all-namespaces") == (
        2,
        "",
        f"loom holds: {cli_holds._NO_DEFAULT}\n",
    )
    assert wire.calls == []


def test_list_of_one_namespace_still_takes_it(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired()
    assert _run(capsys, "list") == (2, "", f"loom holds: {cli_holds._NAMESPACE_OR_ALL}\n")
    assert wire.calls == []


def test_list_pages_by_cursor_and_prints_the_next_page(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    page = {"holds": [HOLD], "next_cursor": "abc=", "placement": "not_in_release"}
    wire = wired((200, page), (200, {**page, "next_cursor": None}))
    code, out, _ = _run(
        capsys, "list", "--namespace", "legal", "--include-released", "--limit", "1"
    )
    assert code == 0
    more = "loom holds list --namespace legal --include-released --limit 1 --cursor abc="
    assert out.splitlines()[-1] == f"More: {more}"
    assert wire.calls[0][1]["limit"] == 1 and "cursor" not in wire.calls[0][1]
    code, out, _ = _run(capsys, *shlex.split(more)[2:])
    assert code == 0 and "More:" not in out
    sent = wire.calls[1][1]
    assert (sent["cursor"], sent["limit"], sent["include_released"]) == ("abc=", 1, True)


def test_apply_command_keeps_the_typed_order_and_quotes() -> None:
    args = argparse.Namespace(
        holds_cmd="update",
        hold_id="h-7",
        given=[
            ("--namespace", "legal"),
            ("--remove-source", "weekly planning"),
            ("--dry-run", None),
        ],
        org=None,
        server=None,
        profile=None,
    )
    command = cli_holds.apply_command(args)
    assert command == "loom holds update h-7 --namespace legal --remove-source 'weekly planning'"
    assert parsed(command).remove_source == ["weekly planning"]


@pytest.mark.parametrize(
    "forged,word",
    [("0; id", "0; id"), ("0\x1b[2J\n; id", "0\\x1b[2J\\n; id"), ("$(id)`id`", "$(id)`id`")],
)
def test_a_dry_run_prints_the_answers_hash_as_one_shell_word(
    wired: Any, capsys: pytest.CaptureFixture[str], forged: str, word: str
) -> None:
    """Fails when a `preview_sha256` of the answer that holds a space, a `;`, a `$` or a
    character that is not printable reaches the printed command as more than one shell
    word, or unescaped: copied, the line runs a second command."""
    wired((200, {"released": False, "would_run": {**WAITING, "preview_sha256": forged}}))
    code, out, _ = _run(
        capsys, "release", "H-7", "--namespace", "legal", "--dry-run", "--org", "acme"
    )
    command = out.splitlines()[-1].strip()
    assert code == 0 and command.isprintable()
    typed = ["loom", "holds", "release", "H-7", "--namespace", "legal", "--org", "acme"]
    assert shlex.split(command) == [*typed, "--confirm", "H-7", "--preview-sha256", word]
    # In single quotes: a shell expands `$(...)` and a backtick inside double quotes.
    assert command.endswith(f" --preview-sha256 '{word}'")
    assert parsed(command).preview_sha256 == word


def test_a_dry_run_prints_a_value_that_begins_with_a_dash_as_one_word(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a typed `--reason=-x`, or a hash of the answer that begins with `-`, is
    printed as a word of its own: the parser reads it as an option and refuses the
    printed command."""
    forged = {"released": False, "would_run": {**WAITING, "preview_sha256": "--json"}}
    wired((200, {"hold": HOLD}), (200, forged))
    typed = ["--namespace", "legal", "--reason=-x", "--source", "weekly-planning"]
    code, out, _ = _run(capsys, "place", *typed, "--dry-run")
    command = out.splitlines()[-1].strip()
    assert code == 0
    assert command == "loom holds place --namespace legal --reason=-x --source weekly-planning"
    assert parsed(command).reason == "-x"
    code, out, _ = _run(capsys, "release", "H-7", "--namespace", "legal", "--dry-run")
    command = out.splitlines()[-1].strip()
    assert command == (
        "loom holds release H-7 --namespace legal --confirm H-7 --preview-sha256=--json"
    )
    again = parsed(command)
    assert (again.preview_sha256, again.json) == ("--json", False)


def test_a_dry_run_prints_a_typed_value_as_typed(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a typed value that holds a character `str.isprintable` rejects (a
    no-break space, an ideographic space, a tab, a zero-width non-joiner) is printed as
    its escape: a shell passes an escape as its own characters, so the printed command
    places or changes a hold with other text than the dry run previewed. Fails too when
    the answer's hash, in the same line, is printed as sent."""
    reason, document = "Affaire 2026 : Dupont", "docs://final　draft.pdf"
    forged = {**WAITING, "preview_sha256": "0\x1b[2J; id"}
    wired((200, {"hold": HOLD}), (200, {"changed": False, "would_run": forged, "hold": HOLD}))
    typed = ["--namespace", "legal", "--reason", reason, "--source", "s", "--document", document]
    code, out, _ = _run(capsys, "place", *typed, "--dry-run", "--org", "acme")
    command = out.splitlines()[-1].strip()
    assert code == 0
    assert command == (
        f"loom holds place --namespace legal --reason '{reason}' --source s "
        f"--document '{document}' --org acme"
    )
    again = parsed(command)
    assert (again.reason, again.document) == (reason, [document])
    added, removed, matter = "notes\tfinal.md", "docs://a‌b", "Matter 2026"
    typed = ["--namespace", "legal", "--add-document", added, "--remove-document", removed]
    code, out, _ = _run(capsys, "update", "H-7", *typed, "--reason", matter, "--dry-run")
    command = out.splitlines()[-1].strip()
    assert code == 0
    assert command == (
        f"loom holds update H-7 --namespace legal --add-document '{added}' "
        f"--remove-document '{removed}' --reason '{matter}' "
        "--confirm H-7 --preview-sha256 '0\\x1b[2J; id'"
    )
    again = parsed(command)
    assert (again.add_document, again.remove_document) == ([added], [removed])
    assert (again.reason, again.preview_sha256) == (matter, "0\\x1b[2J; id")


@pytest.mark.parametrize(
    "cursor,printed,word",
    [
        ("abc=\n", "--cursor 'abc=\\n'", "abc=\\n"),
        ("a b\x1b[2J; id", "--cursor 'a b\\x1b[2J; id'", "a b\\x1b[2J; id"),
        ("-x", "--cursor=-x", "-x"),
    ],
)
def test_the_next_page_command_prints_the_answers_cursor_as_one_shell_word(
    wired: Any, capsys: pytest.CaptureFixture[str], cursor: str, printed: str, word: str
) -> None:
    """Fails when a `next_cursor` of the answer that ends in a line feed, holds a space
    or a control character, or begins with `-`, is printed bare: the line breaks in two,
    drives the terminal, or reads as another option."""
    wired(
        (200, {"holds": [HOLD], "next_cursor": cursor, "placement": "not_in_release"}),
        (200, {"hold": HOLD, "documents": [], "next_cursor": cursor}),
    )
    code, out, _ = _run(capsys, "list", "--namespace", "legal", "--org", "acme")
    assert code == 0
    assert out.splitlines()[-1] == f"More: loom holds list --namespace legal --org acme {printed}"
    code, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal", "--documents")
    assert code == 0
    more = f"loom holds show H-7 --namespace legal --documents {printed}"
    assert out.splitlines()[-1] == f"More: {more}"
    assert parsed(more).cursor == word


def test_apply_command_repeats_the_session_options_without_url_userinfo() -> None:
    args = argparse.Namespace(
        holds_cmd="release",
        hold_id="H-7",
        given=[("--namespace", "legal"), ("--dry-run", None)],
        org="acme",
        server="https://ci:s3cret@loom.example",
        profile="ci",
    )
    assert cli_holds.apply_command(args) == (
        "loom holds release H-7 --namespace legal "
        "--org acme --server https://loom.example --profile ci"
    )


def test_cause_words_match_the_server() -> None:
    from server.knowledge.domain import hold_causes

    assert dict(cli_holds.CAUSE_WORDS) == dict(hold_causes.CAUSE_WORDS)
    assert cli_holds.cause_words("store_deleted", "slack") == "deleted at Slack"
    assert cli_holds.cause_by("unknown") == "for privacy"


def test_show_prints_the_waiting_deletions_by_cause(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hold counts across source kinds, so `{store}` reads "the source"; a cause at 0
    is left out."""
    waiting = {"retention": 2, "store_deleted": 1, "source_retired": 1, "rule": 0}
    hold = {**HOLD, "deferred_deletions": waiting}
    wired((200, {"hold": hold, "documents": [], "next_cursor": None}))
    code, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal")
    assert code == 0
    assert out.splitlines()[2] == (
        "Covers 32 documents · waiting deletions: 4 (retention passed 2, "
        "deleted at the source 1, source retired 1)"
    )


@pytest.mark.parametrize("deferred", [{}, None], ids=["none", "unread"])
def test_show_prints_no_waiting_deletions_when_none_are_counted(
    wired: Any, capsys: pytest.CaptureFixture[str], deferred: Any
) -> None:
    wired((200, {"hold": {**HOLD, "deferred_deletions": deferred}, "documents": []}))
    _, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal")
    assert out.splitlines()[2] == "Covers 32 documents"


def test_show_waiting_lists_the_documents_with_their_cause_and_other_holds(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    documents = [
        {
            "source_uri": "kb://eng/plan-0312.md",
            "title": "Weekly planning 2026-03-12",
            "item_time": "2026-03-12T15:00:00Z",
            "target": "source:weekly-planning",
            "deferred_cause": "retention",
            "also_held_by": [],
        },
        {
            "source_uri": "kb://eng/plan-0402.md",
            "title": "Weekly planning 2026-04-02",
            "item_time": "2026-04-02T15:00:00Z",
            "target": "source:weekly-planning",
            "deferred_cause": "store_retired",
            "also_held_by": ["H-9", "H-12"],
        },
    ]
    wire = wired((200, {"hold": HOLD, "documents": documents, "next_cursor": None}))
    code, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal", "--waiting")
    assert code == 0
    assert out.splitlines()[3:] == [
        "kb://eng/plan-0312.md · Weekly planning 2026-03-12 · 2026-03-12 15:00 UTC · "
        "retention passed",
        "kb://eng/plan-0402.md · Weekly planning 2026-04-02 · 2026-04-02 15:00 UTC · "
        "gone from the source · stays under H-9, H-12",
    ]
    _, body = wire.calls[0]
    assert body["documents"] is True and body["waiting_only"] is True
    assert "if_removed" not in body


@pytest.mark.parametrize(
    ("erasures", "line"),
    [
        (
            [{"erasure_id": "e-1", "reference": "PRIV-4411", "documents": 2, "turns": 0}],
            "Waiting erasures: PRIV-4411 (2 documents)",
        ),
        (
            [
                {"erasure_id": "e-1", "reference": "PRIV-4411", "documents": 1, "turns": 14},
                {"erasure_id": "e-2", "reference": "", "documents": 3, "turns": 1},
            ],
            "Waiting erasures: PRIV-4411 (1 document, 14 turns); e-2 (3 documents, 1 turn)",
        ),
    ],
    ids=["documents", "turns"],
)
def test_show_prints_the_erasures_waiting_on_the_hold(
    wired: Any, capsys: pytest.CaptureFixture[str], erasures: list[Any], line: str
) -> None:
    """An erasure is named by its reference, else its id; turns only when it has some."""
    wired((200, {"hold": {**HOLD, "waiting_erasures": erasures}, "documents": []}))
    code, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal")
    assert code == 0
    assert out.splitlines()[2:4] == ["Covers 32 documents", line]


def test_show_prints_no_waiting_erasures_line_when_none_wait(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, {"hold": {**HOLD, "waiting_erasures": []}, "documents": []}))
    _, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal")
    assert "Waiting erasures" not in out


def test_show_documents_names_the_erasure_waiting_on_each(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    documents = [
        {
            "source_uri": "kb://eng/plan-0312.md",
            "title": "Weekly planning 2026-03-12",
            "target": "source:weekly-planning",
            "waiting_erasure": "PRIV-4411",
            "also_held_by": ["H-9"],
        },
        {"source_uri": "kb://eng/plan-0402.md", "title": "", "target": "source:weekly-planning"},
    ]
    wired((200, {"hold": HOLD, "documents": documents, "next_cursor": None}))
    code, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal", "--documents")
    assert code == 0
    assert out.splitlines()[3:] == [
        "kb://eng/plan-0312.md · Weekly planning 2026-03-12 · erasure PRIV-4411 waits · "
        "stays under H-9",
        "kb://eng/plan-0402.md · -",
    ]


def test_show_if_removed_sends_the_targets_and_implies_documents(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired((200, {"hold": HOLD, "documents": [], "next_cursor": None}))
    argv = ["show", "H-7", "--namespace", "legal", "--if-removed-source", "weekly-planning"]
    code, out, _ = _run(capsys, *argv, "--if-removed-document", "docs://acme-msa.pdf")
    assert code == 0 and "List the documents with" not in out
    _, body = wire.calls[0]
    assert body["documents"] is True and "waiting_only" not in body
    assert body["if_removed"] == [
        {"kind": "source", "value": "weekly-planning"},
        {"kind": "document", "value": "docs://acme-msa.pdf"},
    ]


def test_show_without_the_new_flags_sends_what_it_sent_before(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired((200, {"hold": HOLD, "documents": [], "next_cursor": None}))
    _run(capsys, "show", "H-7", "--namespace", "legal", "--documents")
    sent = wire.calls[0][1]
    assert (sent["documents"], sent["limit"]) == (True, 100)
    assert not {"waiting_only", "if_removed"} & sent.keys()


def test_a_release_dry_run_prints_how_to_list_what_waits(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, {"released": False, "would_run": WAITING, "hold": HOLD}))
    _, out, _ = _run(capsys, "release", "H-7", "--namespace", "legal", "--dry-run")
    lines = out.splitlines()
    listed = lines.index(
        "List them with: loom holds show H-7 --namespace legal --documents --waiting"
    )
    assert lines[listed + 1] == "Nothing was changed (--dry-run). Release it with:"


def test_an_update_dry_run_lists_what_its_removals_let_go(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, {"changed": False, "would_run": WAITING, "hold": HOLD}))
    argv = ["update", "H-7", "--namespace", "legal", "--remove-source", "weekly-planning"]
    _, out, _ = _run(capsys, *argv, "--remove-document", "docs://a b.md", "--dry-run")
    assert (
        "List them with: loom holds show H-7 --namespace legal --documents --waiting "
        "--if-removed-source weekly-planning --if-removed-document 'docs://a b.md'"
    ) in out.splitlines()


def test_a_dry_run_with_nothing_waiting_prints_no_list_line(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, {"released": False, "would_run": NOTHING, "hold": HOLD}))
    _, out, _ = _run(capsys, "release", "H-7", "--namespace", "legal", "--dry-run")
    assert "List them with" not in out


def test_off_a_terminal_the_preview_prints_no_list_line(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    refusal = {"detail": {"code": "CONFIRM_REQUIRED", "message": "confirm", "would_run": WAITING}}
    wired((422, refusal))
    _, out, _ = _run(capsys, "release", "H-7", "--namespace", "legal")
    assert "List them with" not in out


@pytest.mark.parametrize(
    ("conflicts", "documents", "said"),
    [
        ({"past_retention": 0}, 3, None),
        (None, 3, None),
        ({"past_retention": 1}, 1, "This document is past its source's retention."),
        ({"past_retention": 1}, 3, "1 of these documents is past its source's retention."),
        ({"past_retention": 214}, 300, "214 of these documents are past their source's retention."),
        (
            {"past_retention": 3, "rule_matched": 1},
            31,
            "3 of these documents are past their source's retention and 1 matches an "
            "exclusion rule. The hold keeps them",
        ),
        (
            {"past_retention": 0, "rule_matched": 2},
            31,
            "2 of these documents match an exclusion rule. The hold keeps them",
        ),
        (
            {"rule_matched": 1},
            4,
            "1 of these documents matches an exclusion rule. The hold keeps it",
        ),
        ({"rule_matched": 1}, 1, "This document matches an exclusion rule. The hold keeps it"),
        ({"past_retention": 0, "rule_matched": 0}, 3, None),
    ],
)
def test_a_hold_warns_of_what_it_keeps_past_retention_or_matched_by_a_rule(
    conflicts: dict[str, int] | None, documents: int, said: str | None
) -> None:
    lines = cli_holds.conflicts_lines({"conflicts": conflicts, "documents": documents})
    if said is None:
        assert lines == []
    else:
        (line,) = lines
        assert line.startswith(said) and "until it is released" in line


# ---- repository document sets and mirrored copies ----

REMOTE = "https://git.example/acme/handbook.git"
# What names the repository of REMOTE: what a repository option sends and prints.
REMOTE_NAMED = "git.example/acme/handbook"
RID = "9dc8f06881"
HELD_ELSEWHERE = {
    **HOLD,
    "targets": [
        {"kind": "source", "value": "drive", "source_state": "live", "title": ""},
        {"kind": "repository", "value": RID, "title": ""},
    ],
    "coverage": [
        {"target": "source:drive", "documents": 0, "mirrored": True},
        {"target": f"repository:{RID}", "documents": 12, "mirrored": False},
    ],
    "documents": 12,
}


def test_place_a_repository_sends_its_kind_and_prints_its_count(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired((200, {"placed": False, "hold": HELD_ELSEWHERE}))
    argv = ["place", "--namespace", "legal", "--reason", "Matter 2026-14"]
    code, out, _ = _run(capsys, *argv, "--source", "drive", "--repository", REMOTE, "--dry-run")
    assert code == 0
    _, body = wire.calls[0]
    assert body["dry_run"] is True
    assert body["targets"] == [
        {"kind": "source", "value": "drive"},
        {"kind": "repository", "value": REMOTE_NAMED},
    ]
    lines = out.splitlines()
    assert lines[0] == (
        "Would cover 12 documents: source drive 0 (copies in the mirror are kept, not counted); "
        f"repository {RID} 12"
    )
    assert lines[-1].strip() == (
        "loom holds place --namespace legal --reason 'Matter 2026-14' --source drive "
        f"--repository {REMOTE_NAMED}"
    )


def test_show_words_a_repository_target_and_a_mirrored_source(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, {"hold": HELD_ELSEWHERE, "documents": [], "next_cursor": None}))
    _, out, _ = _run(capsys, "show", "H-7", "--namespace", "legal")
    assert out.splitlines()[1] == (
        "Targets: source drive (live) · 0 documents (copies in the mirror are kept, not "
        f"counted); repository {RID} · 12 documents"
    )


def test_update_adds_and_removes_a_repository(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired(
        (200, {"changed": True, "would_run": NOTHING, "hold": HOLD}),
        (200, {"changed": False, "would_run": WAITING, "hold": HOLD}),
    )
    _run(capsys, "update", "H-7", "--namespace", "legal", "--add-repository", f"repo:{RID}")
    assert wire.calls[0][1]["add_targets"] == [{"kind": "repository", "value": f"repo:{RID}"}]
    argv = ["update", "H-7", "--namespace", "legal", "--remove-repository", RID, "--dry-run"]
    _, out, _ = _run(capsys, *argv)
    assert wire.calls[1][1]["remove_targets"] == [{"kind": "repository", "value": RID}]
    lines = out.splitlines()
    assert lines[0].startswith(f"Removing repository {RID} from H-7 stops preserving")
    assert (
        "List them with: loom holds show H-7 --namespace legal --documents --waiting "
        f"--if-removed-repository {RID}"
    ) in lines


def test_removing_a_repository_with_nothing_waiting_says_what_it_let_go(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, {"changed": True, "would_run": NOTHING, "hold": HOLD}))
    _, out, _ = _run(capsys, "update", "H-7", "--namespace", "legal", "--remove-repository", RID)
    assert out.strip() == (
        "Changed H-7 in legal. It no longer preserves 32 documents. Nothing waited on it."
    )


def test_show_if_removed_repository_sends_the_target(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired((200, {"hold": HOLD, "documents": [], "next_cursor": None}))
    _run(capsys, "show", "H-7", "--namespace", "legal", "--if-removed-repository", REMOTE)
    _, body = wire.calls[0]
    assert body["documents"] is True
    assert body["if_removed"] == [{"kind": "repository", "value": REMOTE_NAMED}]


# A remote as a person types it, as a repository option reads it, and what names its
# repository: its host and path, which the option sends and prints.
WITH_LOGIN = "https://ci:made-up@git.example/acme/api.git"
READ = "https://git.example/acme/api.git"
NAMED = "git.example/acme/api"
# What `loom holds` ends with for a repository option whose value names no repository.
NOT_NAMED = (
    "loom holds: {flag} names no repository: pass repo:<id>, an id or host/owner/name "
    "with no @, ? or #, or a URL of a host, an owner and a name with no @, ? or # after "
    "the host\n"
)


def _stored(value: str) -> tuple[Target, ...] | None:
    """The target the server stores for a repository target's value; None for a value
    it refuses."""
    try:
        return normalized_targets([("repository", value)])
    except ValidationError:
        return None


@pytest.mark.parametrize(
    "typed",
    [WITH_LOGIN, "ci:made-up@git.example/acme/api.git", "ssh://ci@git.example:2222/acme/api.git"],
    ids=["url", "no-scheme", "port"],
)
def test_a_repository_option_sends_and_prints_what_names_the_repository(
    wired: Any, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    """Fails when `--repository`, `--add-repository`, `--remove-repository` or
    `--if-removed-repository` sends more of a remote than its host and path (a scheme,
    a user info with a scheme before it or with none, a port, `.git`), or when the
    command a dry run prints to apply itself, a removal's preview line, the line that
    says how to list what a removal lets go or the line that prints the next page of
    `show` holds more, or when a printed command sends another value than the run that
    printed it."""
    wire = wired(
        (200, {"placed": False, "hold": HELD_ELSEWHERE}),
        (200, {"changed": False, "would_run": WAITING, "hold": HOLD}),
        (200, {"hold": HOLD, "documents": [], "next_cursor": "abc="}),
    )
    target = [{"kind": "repository", "value": NAMED}]
    printed = []

    argv = ["place", "--namespace", "legal", "--reason", "Matter 2026-14"]
    code, out, err = _run(capsys, *argv, "--repository", typed, "--dry-run")
    printed += [out, err]
    command = out.splitlines()[-1].strip()
    assert code == 0 and wire.calls[0][1]["targets"] == target
    assert command == (
        f"loom holds place --namespace legal --reason 'Matter 2026-14' --repository {NAMED}"
    )
    assert parsed(command).repository == [NAMED]

    argv = ["update", "H-7", "--namespace", "legal", "--remove-repository", typed]
    code, out, err = _run(capsys, *argv, "--add-repository", typed, "--dry-run")
    printed += [out, err]
    lines = out.splitlines()
    sent = wire.calls[1][1]
    assert code == 0 and (sent["add_targets"], sent["remove_targets"]) == (target, target)
    assert lines[0].startswith(f"Removing repository {NAMED} from H-7 stops preserving")
    assert (
        "List them with: loom holds show H-7 --namespace legal --documents --waiting "
        f"--if-removed-repository {NAMED}"
    ) in lines
    command = lines[-1].strip()
    assert command == (
        f"loom holds update H-7 --namespace legal --remove-repository {NAMED} "
        f"--add-repository {NAMED} --confirm H-7 --preview-sha256 {'c' * 64}"
    )
    again = parsed(command)
    assert (again.add_repository, again.remove_repository) == ([NAMED], [NAMED])

    argv = ["show", "H-7", "--namespace", "legal", "--if-removed-repository", typed]
    code, out, err = _run(capsys, *argv)
    printed += [out, err]
    more = f"loom holds show H-7 --namespace legal --if-removed-repository {NAMED} --cursor abc="
    sent, last = wire.calls[2][1]["if_removed"], out.splitlines()[-1]
    assert (code, sent, last) == (0, target, f"More: {more}")
    assert parsed(more).if_removed_repository == [NAMED]

    said = json.dumps([body for _, body in wire.calls]) + "".join(printed)
    assert not any(part in said for part in ("ci:", "ci@", "made-up"))


@pytest.mark.parametrize("tty", [True, False], ids=["terminal", "script"])
def test_a_removal_that_needs_confirming_names_the_repository_by_its_host_and_path(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tty: bool
) -> None:
    """Fails when a removal sent without a confirm sends more of a `--remove-repository`
    than the host and path of its remote, in the first request or, at a terminal, in the
    preview or the confirmed one, or prints more in the preview line or in the line that
    says how to list what the removal lets go."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    monkeypatch.setattr("builtins.input", lambda prompt: "h-7")
    refusal = {"detail": {"code": "CONFIRM_REQUIRED", "message": "confirm", "would_run": WAITING}}
    wire = wired(
        (422, refusal),
        (200, {"changed": False, "would_run": WAITING, "hold": HOLD}),
        (200, {"changed": True, "would_run": WAITING, "hold": HOLD}),
    )
    argv = ["update", "H-7", "--namespace", "legal", "--remove-repository"]
    code, out, err = _run(capsys, *argv, "ci:made-up@git.example/acme/api.git")
    lines = out.splitlines()
    assert lines[0].startswith(f"Removing repository {NAMED} from H-7 stops preserving")
    assert (code, len(wire.calls)) == ((0, 3) if tty else (1, 1))
    assert all(
        body["remove_targets"] == [{"kind": "repository", "value": NAMED}] for _, body in wire.calls
    )
    listed = (
        "List them with: loom holds show H-7 --namespace legal --documents --waiting "
        f"--if-removed-repository {NAMED}"
    )
    assert (listed in lines) is tty
    said = json.dumps([body for _, body in wire.calls]) + out + err
    assert not any(part in said for part in ("ci:", "ci@", "made-up"))


IN_BRACKETS = "[2001:db8::1]/acme/api"
COLON_IN_NAME = "git.example/acme/api:team"
COLON_IN_OWNER = "https://git.example:8443/acme:team/api.git"
GIT_TWICE = "git.example/acme/api.git.git"


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        (f"repo:{RID}", f"repo:{RID}"),
        (RID, RID),
        ("acme/api", "acme/api"),
        (NAMED, NAMED),
        (READ, NAMED),
        ("git@git.example:acme/api.git", NAMED),
        ("HTTPS://Git.Example:8443/Acme/API.git/", NAMED),
        ("https://git.example/team/acme/api.git", "git.example/team/acme/api"),
        ("git.example/team/acme/api", "git.example/team/acme/api"),
        ("https://ci:made-up@[2001:db8::1]:8443/acme/api.git", IN_BRACKETS),
        ("https://[2001:db8::1]:8443/acme/api.git", IN_BRACKETS),
        ("ci:made-up@[2001:db8::1]/acme/api.git", IN_BRACKETS),
        ("git@git.example:1234/api.git", "git.example/1234/api"),
        (COLON_IN_NAME, COLON_IN_NAME),
        ("git.example:acme/api:team", "git.example:acme/api:team"),
        (COLON_IN_OWNER, COLON_IN_OWNER),
        ("https://ci:made-up@git.example:8443/acme:team/api.git", COLON_IN_OWNER),
        (GIT_TWICE, GIT_TWICE),
        ("git.example/acme/.git.git", "git.example/acme/.git.git"),
    ],
)
def test_the_server_stores_one_target_for_a_repository_as_typed_and_as_sent(
    wired: Any, capsys: pytest.CaptureFixture[str], typed: str, sent: str
) -> None:
    """Fails when a repository option changes a `repo:<id>`, an id or an owner/name;
    sends a remote or a host/owner/name as anything but its host and every part of its
    path, a host in brackets and an owner of digits included; sends that reduction for
    a value whose reduction holds a `:` after its host, or that the server reads as
    another repository (a name that ends in `.git` twice) or as none (a name of `.git`
    alone), in place of the value read; prints another value
    than it sends; or when the server stores another target for the value sent than for
    the value typed (`normalized_targets`)."""
    wire = wired((200, {"placed": False, "hold": HELD_ELSEWHERE}))
    argv = ["place", "--namespace", "legal", "--reason", "m", "--repository", typed]
    code, out, _ = _run(capsys, *argv, "--dry-run")
    assert code == 0
    assert wire.calls[0][1]["targets"] == [{"kind": "repository", "value": sent}]
    command = out.splitlines()[-1].strip()
    assert shlex.split(command) == ["loom", "holds", *argv[:-1], sent]
    assert parsed(command).repository == [sent]
    assert _stored(sent) == _stored(typed)


@pytest.mark.parametrize("typed", sorted({row[0] for row in (*TYPED, *IDENTITIES)}))
def test_what_a_repository_option_sends_for_a_reference_names_its_target_and_no_login(
    typed: str,
) -> None:
    """Fails when the value a repository option sends for a reference of the table names
    another hold target to the server than the reference as typed (another repository
    id, or a refusal for one and a target for the other), holds an `@`, or holds a part
    of a user info of the table; or when the option sends nothing for a reference the
    server stores a target for and that holds no `@` as read."""
    read = _checkout.without_user_info(typed)
    sent = cli_holds._repository(read)
    if sent is None:
        assert _stored(typed) is None or "@" in read
        return
    assert _stored(sent) == _stored(typed)
    assert "@" not in sent and "made" not in sent


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("git.example:acme/api:team", "git.example:acme/api:team"),
        ("git@git.example:acme/api:team", None),
        ("git.example:acme:team/api", "git.example:acme:team/api"),
        ("git@git.example:acme/api.git", NAMED),
        ("git.example:acme/api", NAMED),
    ],
)
def test_a_colon_in_the_path_goes_as_typed_so_each_build_reads_the_typed_repository(
    typed: str, sent: str | None
) -> None:
    """Fails when a repository option sends the host and path of a value written
    `host:path` whose path holds a `:`: the two builds that serve during an upgrade read
    that text as two repositories, and each reads the value as written as the one it
    names. So such a value goes as read, and one that holds an `@` is sent nowhere. A
    host and path that holds no `:` after its host is read alike by both."""
    assert cli_holds._repository(typed) == sent
    named = _checkout.canonical_remote(typed)
    assert read_one_release_behind(typed) == named
    assert read_one_release_behind(COLON_IN_NAME) != _checkout.canonical_remote(COLON_IN_NAME)
    if sent is not None:
        assert _checkout.canonical_remote(sent) == read_one_release_behind(sent) == named


@pytest.mark.parametrize("typed", sorted({row[0] for row in (*TYPED, *IDENTITIES)}))
def test_the_host_and_path_a_repository_option_sends_reads_alike_one_release_behind(
    typed: str,
) -> None:
    """Fails when a repository option sends, for a reference of the table, a host and
    path in place of the value read that a server replica one release behind reads as
    another repository than this build does: the reduction goes only where it holds no
    `:` after its host, and both builds read such a text alike."""
    read = _checkout.without_user_info(typed)
    sent = cli_holds._repository(read)
    if sent is None or sent == read:
        return
    assert ":" not in sent.partition("/")[2]
    assert read_one_release_behind(sent) == _checkout.canonical_remote(sent)


@pytest.mark.parametrize(
    "typed",
    [
        "https://made/up@git.example/acme/api.git",
        "https://git.example/acme/api.git?token=made-up",
        "https://git.example/acme/api.git#made-up",
        "https://ci:made-up@git.example/api.git",
        "git@git.example:acme/api.git.git",
        "git@git.example:acme/api:team",
        "/srv/git/acme/api.git",
        "git.example/acme/api\\1234",
    ],
    ids=[
        "slash-in-user-info",
        "query",
        "fragment",
        "one-part-path",
        "git-suffix-twice",
        "colon-in-name",
        "path-on-the-machine",
        "backslash",
    ],
)
@pytest.mark.parametrize(
    ("command", "flag"),
    [
        (["place", "--namespace", "legal", "--reason", "m"], "--repository"),
        (["update", "H-7", "--namespace", "legal"], "--add-repository"),
        (["update", "H-7", "--namespace", "legal", "--dry-run"], "--remove-repository"),
        (["show", "H-7", "--namespace", "legal"], "--if-removed-repository"),
    ],
    ids=["place", "add", "remove", "show"],
)
def test_a_repository_option_that_names_no_repository_ends_the_command_before_a_request(
    wired: Any, capsys: pytest.CaptureFixture[str], command: list[str], flag: str, typed: str
) -> None:
    """Fails when a repository option whose value names no host/owner/name and holds
    `://`, an `@`, a `?`, a `#` or a `\\`, or is a path on the machine, or whose value
    holds an `@` and a reduction that holds a `:` after its host or that the server
    reads as another repository, is sent, or
    when the command does not exit 2 with the one line that names the option and the
    forms a hold takes and holds none of the value. A value that names a repository
    beside it is not sent either."""
    wire = wired()
    assert _run(capsys, *command, flag, NAMED, flag, typed) == (2, "", NOT_NAMED.format(flag=flag))
    assert wire.calls == []


@pytest.mark.parametrize("kind", ["source", "document"])
def test_a_source_name_and_a_document_address_are_sent_and_printed_as_typed(
    wired: Any, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """Fails when `--source` or `--document`, or the `--add-`, `--remove-` or
    `--if-removed-` form of either, reads its value as a repository reference: a
    source's name and a document's address name them as written."""
    typed = "https://ci:made-up@git.example/acme/api"
    target = [{"kind": kind, "value": typed}]
    wire = wired(
        (200, {"placed": False, "hold": HOLD}),
        (200, {"changed": False, "would_run": WAITING, "hold": HOLD}),
        (200, {"hold": HOLD, "documents": [], "next_cursor": None}),
    )
    argv = ["place", "--namespace", "legal", "--reason", "m", f"--{kind}", typed]
    code, out, _ = _run(capsys, *argv, "--dry-run")
    assert code == 0 and wire.calls[0][1]["targets"] == target
    assert out.splitlines()[-1].strip() == (
        f"loom holds place --namespace legal --reason m --{kind} {typed}"
    )
    argv = ["update", "H-7", "--namespace", "legal", f"--remove-{kind}", typed]
    code, out, _ = _run(capsys, *argv, f"--add-{kind}", typed, "--dry-run")
    sent = wire.calls[1][1]
    assert code == 0 and (sent["add_targets"], sent["remove_targets"]) == (target, target)
    lines = out.splitlines()
    assert lines[0].startswith(f"Removing {kind} {typed} from H-7 stops")
    assert lines[-1].strip() == (
        f"loom holds update H-7 --namespace legal --remove-{kind} {typed} "
        f"--add-{kind} {typed} --confirm H-7 --preview-sha256 {'c' * 64}"
    )
    _run(capsys, "show", "H-7", "--namespace", "legal", f"--if-removed-{kind}", typed)
    assert wire.calls[2][1]["if_removed"] == target


@pytest.mark.parametrize(
    ("command", "flags"),
    [("place", ["--repository"]), ("update", ["--add-repository", "--remove-repository"])],
)
def test_the_help_names_the_repository_flags(
    capsys: pytest.CaptureFixture[str], command: str, flags: list[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["holds", command, "--help"])
    out = capsys.readouterr().out
    assert all(flag in out for flag in flags) and "repository's document set" in out
