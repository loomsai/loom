"""`loom audit document` (the Python SDK's command): the verdict, timeline and day groups
over the shared fixtures, what it sends, what it prints and its exit codes."""

from __future__ import annotations

import ast
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_audit, cli_holds

from server.cli.login import SDK_COMMANDS
from tests.unit.test_cli_curator import _wired

FIXTURES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "document_verdicts.json").read_text()
)
CASES = FIXTURES["cases"]
DAY = FIXTURES["day"]
NOW = datetime.fromisoformat(FIXTURES["now"])


def _wire_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows as `audit.list` serves them: each subject as JSON text."""
    return [{**r, "subject": json.dumps(r["subject"])} for r in rows]


def _entry(e: dict[str, str]) -> dict[str, str]:
    return {k: e[k] for k in ("label", "actor", "cause", "item_type", "item_time")}


def _sentence(want: dict[str, Any]) -> str:
    """A fixture sentence as the command prints it: `{until}` is a UTC day, YYYY-MM-DD."""
    return want["sentence"].replace("{until}", want.get("until", ""))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_verdict_and_timeline_of_each_fixture(case: dict[str, Any]) -> None:
    """Fails when an exclusion call that excluded one document and let another back in
    words both alike (the hashes `audit.list` matched tell them apart), or when a delete
    past its restore window reads restorable."""
    rows = _wire_rows(case["rows"])
    kinds = case.get("kinds", FIXTURES["kinds"])
    known = frozenset(case.get("matched", ()))
    verdict = cli_audit._verdict(rows, kinds, known, when=lambda ts: "{when}", now=NOW)
    if case["sentence"] is None:
        assert verdict is None
    else:
        assert verdict is not None and verdict[1] == _sentence(case)
        assert verdict[0]["ts"] == case.get("verdict_ts", rows[0]["ts"])
    entries = cli_audit.timeline(rows, kinds, known)
    assert [_entry(e) for e in entries] == case["timeline"]


def test_the_day_groups_of_the_fixture() -> None:
    """Fails when a purge or a release-leg row joins no transcript, or the groups come in
    another order than their meetings."""
    rows = _wire_rows(DAY["rows"])
    groups = cli_audit._day_groups(rows)
    assert [(h, t) for h, t, _ in groups] == [
        (g["address_sha256"], g["item_time"]) for g in DAY["groups"]
    ]
    for (address, _, members), want in zip(groups, DAY["groups"], strict=True):
        known = frozenset({address})
        verdict = cli_audit._verdict(
            members, FIXTURES["kinds"], known, when=lambda ts: "{when}", now=NOW
        )
        assert verdict is not None and verdict[1] == _sentence(want)
        entries = cli_audit.timeline(members, FIXTURES["kinds"], known)
        assert [_entry(e) for e in entries] == want["timeline"]


@pytest.mark.parametrize(("link", "zoom"), FIXTURES["zoom_links"])
def test_a_zoom_link_is_told_apart(link: str, zoom: bool) -> None:
    assert cli_audit._is_zoom_link(link) is zoom


def test_the_cause_words_are_the_holds_commands() -> None:
    """Fails when cli_audit.py defines cause text of its own instead of importing
    `cause_by` and `cause_words` from loom.cli_holds."""
    assert cli_audit.cause_by is cli_holds.cause_by
    assert cli_audit.cause_words is cli_holds.cause_words
    literals = {
        node.value
        for node in ast.walk(ast.parse(Path(cli_audit.__file__).read_text()))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    words = {*cli_holds.CAUSE_WORDS.values(), *cli_holds.CAUSE_BY.values()}
    assert not {w for w in words if any(w in text for text in literals)}


def test_audit_is_an_sdk_command() -> None:
    assert "audit" in SDK_COMMANDS
    assert ("audit", cli_audit) in cli.FAMILIES


# ---------------------------------------------------------------- the command


class _Wire:
    """A server that answers each op from a queue of (status, body) and keeps what it got."""

    def __init__(self, *replies: tuple[int, Any]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path.removeprefix("/v1/"), json.loads(request.content)))
        status, body = self.replies.pop(0)
        return httpx.Response(status, json=body)


SOURCES = (200, {"sources": [{"name": "board-calls", "kind": "recording"}]})
REFUSED = (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "Needs an admin."}})
DRIVE = "https://drive.google.com/file/d/1AbC/view?usp=sharing"


def _page(rows: list[dict[str, Any]], **more: Any) -> tuple[int, dict[str, Any]]:
    return 200, {"rows": _wire_rows(rows), "next_cursor": None, **more}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def wire(*replies: tuple[int, Any]) -> _Wire:
        return _wired(monkeypatch, tmp_path, _Wire(*replies))

    return wire


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["audit", "document", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _case(name: str) -> list[dict[str, Any]]:
    return next(c["rows"] for c in CASES if c["name"] == name)


def test_a_found_document_prints_its_sentence_then_its_rows(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """One source list before the audit read, and its kinds reach the words: fails when
    the kind map is read after the rows or not at all."""
    wire = wired(SOURCES, _page(_case("removed then purged, a recording source")))
    code, out, err = _run(capsys, DRIVE, "--namespace", "legal")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "Deleted for good after deletion at Zoom on 2026-12-03 14:12 UTC, pass p_9f2c41d07a3e.",
        "  2026-12-03 14:12 UTC · Purged · worker:knowledge-document-purge · deleted at Zoom · "
        "meeting transcript · 2026-11-04 15:00 UTC",
        "  2026-12-02 02:00 UTC · Deleted for good · worker:knowledge-source-sync · "
        "deleted at Zoom · meeting transcript · 2026-11-04 15:00 UTC",
    ]
    assert [op for op, _ in wire.calls] == ["knowledge.source.list", "audit.list"]
    body = wire.calls[1][1]
    assert (body["namespace"], body["document"], body["limit"]) == ("legal", DRIVE, 100)
    assert "document_source" not in body and "document_day" not in body


def test_a_refused_source_list_still_checks(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wired(REFUSED, _page(_case("removed then purged, a recording source")))
    code, out, _ = _run(capsys, DRIVE, "--namespace", "legal")
    assert code == 0
    assert out.startswith("Deleted for good after deletion at the source on 2026-12-03 14:12 UTC")


def test_no_row_exits_1(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wired(SOURCES, _page([]))
    code, out, _ = _run(capsys, DRIVE, "--namespace", "legal")
    assert (code, out.strip()) == (1, "No deletion recorded for this document.")


def test_a_zoom_link_with_no_row_says_to_check_by_day(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(SOURCES, _page([]), SOURCES, _page([]))
    code, out, _ = _run(capsys, "https://acme.zoom.us/rec/share/abc", "--namespace", "legal")
    assert code == 1
    assert out.strip() == (
        "Zoom links can't be matched to a stored transcript. Check by meeting day instead: "
        "loom audit document --source NAME --day YYYY-MM-DD --namespace NS"
    )
    # The command to run instead carries the session options the run was given.
    link = "https://acme.zoom.us/rec/share/abc"
    code, out, _ = _run(capsys, link, "--namespace", "legal", "--org", "acme")
    assert out.strip().endswith("--namespace NS --org acme")


def test_a_server_that_ignores_the_document_exits_2(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server a release behind answers every row, unfiltered: printing a verdict from
    them would name another document's deletion. The SDK raises `NotAppliedError` on such
    a page (`APPLIED_FIELDS`), and the command prints why."""
    rows = _case("deleted by a person")
    wired(SOURCES, _page(rows, ignored_args=["document"]))
    code, out, err = _run(capsys, DRIVE, "--namespace", "legal")
    assert (code, out) == (2, "")
    assert err.strip() == "This server can't check documents yet. Try again after the upgrade."


def test_a_refused_check_exits_2(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wired(SOURCES, REFUSED)
    code, out, err = _run(capsys, DRIVE, "--namespace", "legal")
    assert (code, out) == (2, "")
    assert err.strip() == "loom audit document: Needs an admin. (AUTH_INSUFFICIENT)"


def test_pages_are_followed_up_to_500_rows(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    row = _case("deleted by a person")[0]
    page = (200, {"rows": _wire_rows([row] * 100), "next_cursor": "c"})
    wire = wired(SOURCES, *[page] * 5)
    code, out, err = _run(capsys, DRIVE, "--namespace", "legal")
    assert code == 0 and len(out.splitlines()) == 501
    assert err.strip() == "Only the newest 500 matching rows are listed."
    assert [b.get("cursor") for op, b in wire.calls[1:]] == [None, "c", "c", "c", "c"]


def test_json_prints_the_rows(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    """The rows alone on standard output; a page's degraded notes on standard error."""
    rows = _case("deleted by a person")
    wired(SOURCES, _page(rows, degraded=["audit_rows_partial"]))
    code, out, err = _run(capsys, DRIVE, "--namespace", "legal", "--json")
    assert code == 0 and json.loads(out) == _wire_rows(rows)
    assert err == "degraded: audit_rows_partial\n"


def test_json_exits_1_when_no_row_changed_the_document(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--json` exits 0 on a refused restore alone, which the text mode reads
    as no deletion recorded."""
    refused = _case("a refused restore after a delete")[0]
    wired(SOURCES, _page([refused]))
    code, out, _ = _run(capsys, DRIVE, "--namespace", "legal", "--json")
    assert code == 1 and json.loads(out) == _wire_rows([refused])


def test_a_delete_past_its_restore_window_says_so(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command words every restorable delete as restorable, whatever its
    age: the window is counted from the row's time to the clock's."""
    wired(SOURCES, _page(_case("deleted by a person a day past its restore window")))
    code, out, _ = _run(capsys, DRIVE, "--namespace", "legal")
    assert code == 0
    assert out.splitlines()[0] == (
        "Deleted on 2026-09-17 18:00 UTC by ana@acme.com; no longer restorable."
    )


def test_the_sentence_and_timeline_name_the_actor_as_the_cli_does(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command names actors its own way instead of `cli_text.actor_text`:
    a process prints as "<subject> (process)", as in `loom review` and `loom erasure`."""
    moved = {**_case("moved")[0], "actor": "process:ci-bot"}
    wired(SOURCES, _page([moved]))
    code, out, _ = _run(capsys, DRIVE, "--namespace", "legal")
    sentence, line = out.splitlines()
    assert code == 0 and sentence.endswith(" by ci-bot (process).")
    assert " · ci-bot (process)" in line


def test_by_day_prints_one_sentence_per_transcript(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired(SOURCES, _page(DAY["rows"]))
    code, out, _ = _run(
        capsys, "--source", "board-calls", "--day", "2026-11-04", "--namespace", "legal"
    )
    assert code == 0
    lines = out.splitlines()
    assert [line for line in lines if line.startswith("Meeting at")] == [
        "Meeting at 2026-11-04 09:30 UTC",
        "Meeting at 2026-11-04 15:00 UTC",
    ]
    assert lines[1].startswith("Deleted after its legal hold was released on 2026-12-03 09:00")
    body = wire.calls[1][1]
    assert (body["document_source"], body["document_day"]) == ("board-calls", "2026-11-04")
    assert "document" not in body


def test_by_day_with_nothing_found(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wired(SOURCES, _page([]))
    code, out, _ = _run(
        capsys, "--source", "weekly-planning", "--day", "2026-11-04", "--namespace", "legal"
    )
    assert code == 1
    assert out.strip() == (
        "No deletion recorded for a transcript of weekly-planning that started on 2026-11-04 (UTC)."
    )


def test_a_full_day_says_it_shows_the_first_100(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    removed = DAY["rows"][2]
    rows = [
        {**removed, "subject": {**removed["subject"], "address_sha256": f"{i:064x}"}}
        for i in range(100)
    ]
    wired(SOURCES, _page(rows))
    code, out, _ = _run(
        capsys, "--source", "board-calls", "--day", "2026-11-04", "--namespace", "x"
    )
    assert code == 0 and out.splitlines()[-1] == "Showing the first 100 transcripts of that day."


@pytest.mark.parametrize(
    "argv",
    [
        (DRIVE, "--source", "board-calls", "--day", "2026-11-04"),
        ("--source", "board-calls"),
        ("--day", "2026-11-04"),
        (),
        ("",),
        ("  ",),
        ("--source", " ", "--day", "2026-11-04"),
    ],
    ids=[
        "address and day",
        "source alone",
        "day alone",
        "nothing",
        "empty address",
        "blank address",
        "blank source",
    ],
)
def test_a_usage_error_exits_2_before_a_request(
    wired: Any, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    wire = wired()
    code, out, err = _run(capsys, *argv, "--namespace", "legal")
    assert (code, out, wire.calls) == (2, "", [])
    assert err.startswith("loom audit document: ")


def test_a_day_that_is_not_one_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["audit", "document", "--source", "a", "--day", "2026-11-4", "--namespace", "x"])
    assert e.value.code == 2
    assert "a day as YYYY-MM-DD" in capsys.readouterr().err
