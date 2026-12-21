"""`loom sources held` over a scripted server: every page of the list followed by its
cursor, as lines or one JSON array; an unconfirmed release or purge describes the item,
asks at a terminal and sends `confirm` on a yes, and elsewhere prints the command that
confirms and exits 1; with `--json` a refusal prints its detail for a script; the parser
refuses `--release` with `--purge`."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import pytest
from loom import cli

from tests.unit.docs_cli import ScriptedServer, Wire, terminal, wiring

HELD = "knowledge.source.held"
ID = "0123456789abcdef01234567"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    return wiring(monkeypatch, tmp_path)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(
        ["sources", "held", "--name", "wiki", "--namespace", "eng", "--org", "acme", *args]
    )
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _item(n: int) -> dict[str, Any]:
    return {
        "item_id": f"{n:024x}",
        "source_uri": f"kb://acme/{n}.md",
        "title": f"Doc {n}",
        "kind": "api_key",
        "revision": 2,
        "chunk_idx": 0,
        "preview": "deploy with [secret held: api_key 0a1b2c3d]\nnext line",
        "held_at": "2026-11-02T10:00:00Z",
    }


def _page(items: list[dict[str, Any]], cursor: str = "") -> dict[str, Any]:
    return {"items": items, "next_cursor": cursor}


def _confirm_required(action: str) -> tuple[int, dict[str, Any]]:
    detail = {
        "code": "CONFIRM_REQUIRED",
        "message": f"Confirm the {action} of this held value: send confirm={ID}.",
        "source": "wiki",
        "document": "Runbook",
        "source_uri": "kb://acme/runbook.md",
        "kind": "api_key",
        "held_at": "2026-11-02T10:00:00",
        "action": action,
    }
    return (422, {"detail": detail})


def test_the_list_follows_every_page_one_line_per_item(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    first = [_item(n) for n in range(1, 201)]
    server = wired(ScriptedServer(knowledge_source_held=[_page(first, "c1"), _page([_item(201)])]))
    code, out, _ = _run(capsys)
    assert code == 0
    assert len(out.splitlines()) == 201
    assert out.splitlines()[0].startswith(f"{1:024x}  api_key  Doc 1  held 2026-11-02 10:00 UTC")
    assert "\\n" in out.splitlines()[0]  # a preview stays on its line
    assert [b.get("cursor", "") for b in server.sent(HELD)] == ["", "c1"]


def test_json_prints_one_array_of_every_page(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    first = [_item(n) for n in range(1, 201)]
    wired(ScriptedServer(knowledge_source_held=[_page(first, "c1"), _page([_item(201)])]))
    code, out, _ = _run(capsys, "--json")
    assert code == 0
    assert [i["item_id"] for i in json.loads(out)] == [f"{n:024x}" for n in range(1, 202)]


def test_an_empty_list_says_so(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    wired(ScriptedServer(knowledge_source_held=[_page([])]))
    assert _run(capsys)[:2] == (0, "No held values.\n")


@pytest.mark.parametrize("action", ["release", "purge"])
def test_off_a_terminal_an_unconfirmed_change_prints_the_command_that_confirms(
    wired: Wire, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    server = wired(ScriptedServer(knowledge_source_held=[_confirm_required(action)]))
    code, out, _ = _run(capsys, f"--{action}", ID)
    assert code == 1
    assert "api_key value held 2026-11-02 10:00 UTC in Runbook (source wiki)" in out
    assert ("deleted for good" in out) == (action == "purge")
    (apply,) = [line.strip() for line in out.splitlines() if line.strip().startswith("loom ")]
    words = shlex.split(apply)
    assert words[:7] == ["loom", "sources", "held", "--namespace", "eng", "--name", "wiki"]
    assert words[7:11] == [f"--{action}", ID, "--confirm", ID]
    assert "--org" in words
    (sent,) = server.sent(HELD)
    assert {k: sent[k] for k in ("name", "action", "item_id")} == {
        "name": "wiki",
        "action": action,
        "item_id": ID,
    }
    assert "confirm" not in sent


def test_at_a_terminal_a_yes_sends_the_confirm(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    done = {
        "items": [],
        "next_cursor": "",
        "item_id": ID,
        "state": "released",
        "rewritten": True,
        "revision": 4,
    }
    server = wired(ScriptedServer(knowledge_source_held=[_confirm_required("release"), done]))
    shown = terminal(monkeypatch, "y")
    code, out, _ = _run(capsys, "--release", ID)
    assert code == 0 and shown == ["Release this value? [y/N] "]
    assert server.sent(HELD)[1]["confirm"] == ID
    assert "Released as revision 4." in out


def test_at_a_terminal_a_no_changes_nothing(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(ScriptedServer(knowledge_source_held=[_confirm_required("purge")]))
    terminal(monkeypatch, "n")
    code, out, _ = _run(capsys, "--purge", ID)
    assert code == 1 and "Nothing was changed." in out
    assert len(server.sent(HELD)) == 1


def test_a_confirmed_change_with_json_prints_the_answer(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    done = {
        "items": [],
        "next_cursor": "",
        "item_id": ID,
        "state": "purged",
        "rewritten": False,
        "revision": 2,
    }
    server = wired(ScriptedServer(knowledge_source_held=[done]))
    code, out, err = _run(capsys, "--purge", ID, "--confirm", ID, "--json")
    assert code == 0 and json.loads(out)["state"] == "purged"
    assert "Purged; the next write of this document applies it." in err
    assert server.sent(HELD)[0]["confirm"] == ID


def test_a_refusal_exits_1_with_the_servers_words(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = (422, {"detail": {"code": "VALIDATION_FAILED", "message": "This item was purged."}})
    wired(ScriptedServer(knowledge_source_held=[refused]))
    code, _, err = _run(capsys, "--release", ID, "--confirm", ID)
    assert code == 1 and "VALIDATION_FAILED: This item was purged." in err


def test_with_json_an_unconfirmed_change_prints_its_refusal_for_a_script(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Off a terminal: the refusal and its detail on standard output, the words and the
    command that confirms on standard error."""
    wired(ScriptedServer(knowledge_source_held=[_confirm_required("purge")]))
    code, out, err = _run(capsys, "--purge", ID, "--json")
    assert code == 1
    assert json.loads(out) == _confirm_required("purge")[1]["detail"]
    assert "Nothing was changed. Confirm it with:" in err and f"--confirm {ID}" in err


def test_with_json_a_refusal_prints_its_code_and_detail(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    detail = {"code": "VALIDATION_FAILED", "message": "Purged.", "reason": "held_item_purged"}
    wired(ScriptedServer(knowledge_source_held=[(422, {"detail": detail})]))
    code, out, err = _run(capsys, "--release", ID, "--confirm", ID, "--json")
    assert code == 1 and json.loads(out) == detail
    assert "VALIDATION_FAILED: Purged." in err


@pytest.mark.parametrize(
    "flags", [["--release", ID, "--purge", ID], ["--confirm", ID]], ids=["both", "confirm alone"]
)
def test_flags_that_do_not_go_together_exit_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    wired(ScriptedServer())
    try:
        code = cli.main(["sources", "held", "--name", "wiki", *flags])
    except SystemExit as e:
        code = int(e.code or 0)
    assert code == 2
