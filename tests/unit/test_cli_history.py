"""`loom history get` (the Python SDK's command): the arguments it sends, what it prints
and its exit codes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_history_restore

from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.test_cli_curator import _wired

COVERAGE: dict[str, Any] = {
    "clock": "record",
    "known_as_of": "2030-01-01T09:00:00Z",
    "record_defaulted": False,
    "as_of": None,
    "namespace": "team",
    "complete": True,
    "gaps": [],
    "summary": "Record time 2030-01-01T09:00:00Z in team: complete.",
}
ANSWER: dict[str, Any] = {
    "found": True,
    "verdict": "value",
    "value": "ship on Tuesday\nafter the freeze",
    "version": 1893488400000000000,
    "since": "changed",
    "recorded_at": "2029-12-30T10:00:00Z",
    "superseded_at": "2030-01-02T08:00:00Z",
    "coverage": COVERAGE,
}


class _Wire:
    """A server that answers every call with one reply and keeps what it was sent."""

    def __init__(self, reply: Any, status: int = 200) -> None:
        self.reply, self.status = reply, status
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        self.calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(self.status, json=self.reply)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["history", "get", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_a_record_time_read_prints_the_coverage_sentence_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(
        capsys, "deploy_window", "--namespace", "team", "--known-as-of", "2030-01-01T09:00:00Z"
    )
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/memory.get"
    assert (body["org"], body["namespace"], body["memory_key"]) == ("acme", "team", "deploy_window")
    assert body["agent"] == "*" and body["known_as_of"] == "2030-01-01T09:00:00Z"
    assert "as_of" not in body and "version" not in body and "stated_dates_only" not in body
    lines = out.splitlines()
    assert lines[0] == COVERAGE["summary"]
    assert lines[1] == "verdict: value  version 1893488400000000000  since: changed"
    assert "  recorded: 2029-12-30T10:00:00Z" in lines
    assert "  superseded: 2030-01-02T08:00:00Z" in lines
    assert lines[-2:] == ["ship on Tuesday", "after the freeze"]


def test_the_identity_the_world_time_and_the_stated_switch_are_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, err = _run(
        capsys,
        "deploy_window",
        "--namespace",
        "team",
        "--agent",
        "bot",
        "--user-id",
        "u-1",
        "--session-id",
        "s-1",
        "--as-of",
        "2029-06-01",
        "--stated-only",
    )
    assert (code, err) == (0, "")
    [(_, body)] = wire.calls
    assert (body["agent"], body["user_id"], body["session_id"]) == ("bot", "u-1", "s-1")
    assert body["as_of"] == "2029-06-01" and body["stated_dates_only"] is True
    assert "known_as_of" not in body


def test_an_id_is_read_by_id_and_a_version_by_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    memory_id = "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11"
    code, _, err = _run(capsys, memory_id, "--id", "--known-as-of", "2030-01-01")
    assert (code, err) == (0, "")
    code, _, err = _run(capsys, "deploy_window", "--namespace", "team", "--version", "42")
    assert (code, err) == (0, "")
    (by_id_path, by_id), (by_key_path, by_key) = wire.calls
    assert by_id_path == "/v1/memory.get_by_id" and by_id["memory_id"] == memory_id
    assert "memory_key" not in by_id and "version" not in by_id
    assert by_key_path == "/v1/memory.get" and by_key["version"] == 42


def test_no_time_field_exits_2_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, "deploy_window", "--namespace", "team")
    assert (code, out) == (2, "") and "--known-as-of, --as-of or --version" in err
    code, _, err = _run(capsys, "deploy_window", "--as-of", "2029-06-01")
    assert code == 2 and "--namespace" in err
    code, _, err = _run(capsys, "an-id", "--id", "--version", "42")
    assert code == 2 and "--version reads a key" in err
    assert wire.calls == []


def test_an_answer_without_coverage_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that does not read memory at another time answers today's state, with
    no coverage: the command prints none of it."""
    _wired(monkeypatch, tmp_path, _Wire({"found": True, "value": "today's text"}))
    code, out, err = _run(capsys, "deploy_window", "--namespace", "team", "--as-of", "2029-06-01")
    assert (code, out) == (1, "")
    assert "carries no coverage" in err and "today's text" not in err
    # With --fail-incomplete an answer without coverage is not a complete one: exit 3.
    code, out, err = _run(
        capsys, "deploy_window", "--namespace", "team", "--as-of", "2029-06-01", "--fail-incomplete"
    )
    assert (code, out) == (3, "")
    assert "carries no coverage" in err and "today's text" not in err


def test_a_refusal_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {"detail": {"code": "KNOWN_AS_OF_IN_FUTURE", "message": "known_as_of is after now"}}
    _wired(monkeypatch, tmp_path, _Wire(refusal, status=422))
    code, out, err = _run(capsys, "k", "--namespace", "team", "--known-as-of", "2999-01-01")
    assert (code, out) == (1, "") and "known_as_of is after now" in err


def test_fail_incomplete_exits_3_and_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gaps = [{"kind": "memory", "reason": "date_not_stated", "count": 1}]
    incomplete = {
        "found": False,
        "verdict": "no_recorded_assertion",
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(incomplete))
    args = ("deploy_window", "--namespace", "team", "--as-of", "2029-06-01")
    code, out, err = _run(capsys, *args)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "Incomplete.",
        "  not covered: date_not_stated (1)",
        "verdict: no_recorded_assertion",
    ]
    code, out, _ = _run(capsys, *args, "--fail-incomplete", "--json")
    assert code == 3 and json.loads(out) == incomplete
    wire.reply = ANSWER
    code, _, _ = _run(capsys, *args, "--fail-incomplete")
    assert code == 0


def test_a_withheld_or_redacted_version_prints_no_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    withheld = {**ANSWER, "value": None, "withheld": "refused"}
    wire = _wired(monkeypatch, tmp_path, _Wire(withheld))
    _, out, _ = _run(capsys, "k", "--namespace", "team", "--version", "7")
    assert "  text withheld: refused" in out.splitlines()
    redacted = {
        "found": True,
        "verdict": "redacted",
        "redacted_at": "2030-01-01T00:00:00Z",
        "redaction_reason": "pii\nx",
        "coverage": COVERAGE,
    }
    wire.reply = redacted
    _, out, _ = _run(capsys, "k", "--namespace", "team", "--version", "7")
    assert out.splitlines()[1:] == [
        "verdict: redacted",
        "  redacted: 2030-01-01T00:00:00Z",
        "  redaction reason: pii\\nx",
    ]


# ------------------------------------------------------------------ loom history list

ENTRY: dict[str, Any] = {
    "memory_key": "deploy/window",
    "verdict": "value",
    "value": "ship on Tuesday\nafter the freeze",
    "recorded_at": "2029-12-30T10:00:00Z",
    "since": "changed",
}


class _Pages:
    """A server that answers each call with the next page and keeps what it was sent."""

    def __init__(self, *pages: Any) -> None:
        self.pages = list(pages)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/memory.list"
        self.calls.append(json.loads(request.content))
        page = self.pages[len(self.calls) - 1]
        # A page given as a response is one the server refuses.
        return page if isinstance(page, httpx.Response) else httpx.Response(200, json=page)


def _run_list(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["history", "list", "--namespace", "team", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_history_list_prints_coverage_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One line an entry and the coverage sentence last; a page that is not complete
    names its gaps and, with `--fail-incomplete`, exits 3. A list that printed today's
    rows for a server with no coverage, or exited 0 on a gap, fails."""
    gaps = [{"kind": "memory", "reason": "retention_window", "count": 2}]
    withheld = {**ENTRY, "memory_key": "deploy/secret", "value": None, "withheld": "refused"}
    page = {
        "entries": [ENTRY, withheld],
        "truncated": True,
        "next_cursor": "c-2",
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    args = ("--known-as-of", "2030-01-01T09:00:00Z", "--prefix", "deploy/", "--tag", "ops")
    wire = _wired(monkeypatch, tmp_path, _Pages(page, page, {"entries": []}))
    code, out, err = _run_list(capsys, *args, "--type", "semantic", "--limit", "2")
    assert (code, err) == (0, "")
    [body] = wire.calls
    assert (body["org"], body["namespace"], body["agent"]) == ("acme", "team", "*")
    assert (body["prefix"], body["tags"], body["limit"]) == ("deploy/", ["ops"], 2)
    assert body["memory_type"] == "semantic" and body["known_as_of"] == "2030-01-01T09:00:00Z"
    assert "cursor" not in body and "as_of" not in body and "stated_dates_only" not in body
    assert out.splitlines() == [
        "deploy/window  2029-12-30T10:00:00Z  changed  ship on Tuesday\\nafter the freeze",
        "deploy/secret  2029-12-30T10:00:00Z  changed  (text withheld: refused)",
        "  not covered: retention_window (2)",
        "more: --cursor c-2",
        "Incomplete.",
    ]
    code, out, _ = _run_list(capsys, *args, "--fail-incomplete", "--json")
    assert code == 3 and [json.loads(line) for line in out.splitlines()] == [page]
    # An answer with no coverage is not an answer for the time asked.
    code, out, err = _run_list(capsys, *args)
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, _, err = _run_list(capsys)
    assert code == 2 and "--known-as-of or --as-of" in err


def test_history_list_all_follows_the_cursor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--all` sends each page's cursor with the same times and filters until a page
    has none; a follow that dropped a time field would read today's rows."""
    covered = {"coverage": COVERAGE}
    first = {"entries": [ENTRY], "truncated": True, "next_cursor": "c-2", **covered}
    second = {"entries": [], "truncated": True, "next_cursor": "c-3", **covered}
    last = {"entries": [{**ENTRY, "memory_key": "z"}], "truncated": False, **covered}
    wire = _wired(monkeypatch, tmp_path, _Pages(first, second, last))
    code, out, err = _run_list(
        capsys, "--as-of", "2029-06-01", "--stated-only", "--cursor", "c-1", "--all"
    )
    assert (code, err) == (0, "")
    assert [call.get("cursor") for call in wire.calls] == ["c-1", "c-2", "c-3"]
    for call in wire.calls:
        assert call["as_of"] == "2029-06-01" and call["stated_dates_only"] is True
    lines = out.splitlines()
    assert [line.split("  ")[0] for line in lines[:2]] == ["deploy/window", "z"]
    assert lines[2:] == [COVERAGE["summary"]]


def test_history_list_all_prints_each_page_as_it_arrives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A page is printed when it arrives, with its own gaps under it: a third page the
    server refuses leaves the first two printed and the cursor to resume from. A list
    that printed after the last page would lose both."""
    gaps = [{"kind": "memory", "reason": "pending", "count": 1}]
    behind = {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."}
    first = {"entries": [ENTRY], "next_cursor": "c-2", "coverage": behind}
    second = {"entries": [{**ENTRY, "memory_key": "m"}], "next_cursor": "c-3", "coverage": COVERAGE}
    refused = httpx.Response(
        422, json={"error": {"code": "VALIDATION_FAILED", "message": "narrow it"}}
    )
    args = ("--known-as-of", "2030-01-01T09:00:00Z", "--all")
    last = {"entries": [], "coverage": COVERAGE}
    run = (first, second, refused)
    _wired(monkeypatch, tmp_path, _Pages(*run, *run, first, second, last))
    code, out, _ = _run_list(capsys, *args)
    assert code == 1
    lines = out.splitlines()
    assert [line.split("  ")[0] for line in lines[:1]] == ["deploy/window"]
    assert lines[1:] == [
        "  not covered: pending (1)",
        "m  2029-12-30T10:00:00Z  changed  ship on Tuesday\\nafter the freeze",
        "more: --cursor c-3",
    ]
    # Each page's answer on its own line; the last one printed carries the cursor.
    code, out, _ = _run_list(capsys, *args, "--json")
    assert code == 1 and [json.loads(line) for line in out.splitlines()] == [first, second]
    # Every page answered: the sentence of the page that is not complete comes last.
    code, out, err = _run_list(capsys, *args, "--fail-incomplete")
    assert (code, err) == (3, "")
    assert out.splitlines()[-1] == "Incomplete." and "more:" not in out


class _Ops:
    """A server that answers each operation with its next reply and keeps what it was
    sent, by operation."""

    def __init__(self, **replies: list[Any]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/memory.")
        self.calls.append((op, json.loads(request.content)))
        return httpx.Response(200, json=self.replies[op].pop(0))


def _run_history(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["history", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


CHANGE: dict[str, Any] = {
    "memory_key": "deploy/window",
    "agent": "bot",
    "user_id": "-",
    "session_id": "-",
    "kind": "revised",
    "version_before": 1893400000000000000,
    "version_after": 1893488400000000000,
    "changed_at": "2029-12-30T10:00:00Z",
    "actor": "human:ana",
    "source_class": "direct",
    "source_trace": "",
    "text_changed": True,
}
COUNTS = {"added": 1, "revised": 1, "retired": 0, "deleted": 0, "restored": 0}


def test_history_changes_prints_counts_and_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The counts first, one line a change with no text, the coverage sentence last.
    An unset axis is not sent, so the list is not narrowed to the command's own agent;
    `--all` follows the cursor with the same bounds, and `--fail-incomplete` exits 3
    for a gap other than `cut` and 0 for a list that is only cut."""
    cut = {**COVERAGE, "complete": False, "gaps": [{"kind": "memory", "reason": "cut", "count": 1}]}
    added = {**CHANGE, "memory_key": "deploy/freeze", "kind": "added", "version_before": None}
    first = {"changes": [added], "counts": COUNTS, "truncated": True, "next_cursor": "c-2"}
    last = {"changes": [CHANGE], "counts": COUNTS, "truncated": False, "coverage": COVERAGE}
    pages = [{**first, "coverage": cut}, last]
    wire = _wired(monkeypatch, tmp_path, _Ops(changes=[*pages, *pages, pages[0]]))
    bounds = ("--since", "2029-12-01", "--until", "2030-01-01T09:00:00Z")
    code, out, err = _run_history(capsys, "changes", *bounds, "--kind", "added", "--all")
    assert (code, err) == (0, "")
    for op, body in wire.calls:
        assert op == "changes" and (body["org"], body["namespace"]) == ("acme", "team")
        assert (body["since"], body["until"]) == ("2029-12-01", "2030-01-01T09:00:00Z")
        assert body["kinds"] == ["added"] and body["limit"] == 500
        assert not {"agent", "user_id", "session_id"} & set(body)
    assert [body.get("cursor") for _, body in wire.calls] == [None, "c-2"]
    assert out.splitlines() == [
        "added: 1  revised: 1  retired: 0  deleted: 0  restored: 0",
        "added  deploy/freeze  2029-12-30T10:00:00Z  human:ana",
        "revised  deploy/window  2029-12-30T10:00:00Z  human:ana",
        COVERAGE["summary"],
    ]
    # Every page read and only `cut` on the way: the read is complete.
    code, out, _ = _run_history(capsys, "changes", *bounds, "--all", "--fail-incomplete", "--json")
    assert code == 0 and [json.loads(line) for line in out.splitlines()] == pages
    # One page of a longer list: it names what it left out and how to continue.
    code, out, _ = _run_history(capsys, "changes", *bounds, "--user-id", "u-1", "--fail-incomplete")
    assert code == 3 and wire.calls[-1][1]["user_id"] == "u-1"
    assert out.splitlines()[2:4] == ["  not covered: cut (1)", "more: --cursor c-2"]
    code, out, err = _run_history(capsys, "changes")
    assert (code, out) == (2, "") and "--since" in err


def test_history_changes_ignored_bound_is_a_failed_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An answer that names a bound in `ignored_args`, or carries no coverage, or lists
    a gap other than `cut` under `--fail-incomplete`, is not printed as a clean read."""
    page = {"changes": [CHANGE], "counts": COUNTS, "truncated": False, "coverage": COVERAGE}
    gaps = [{"kind": "memory", "reason": "retention_window", "count": None}]
    removed = {**page, "coverage": {**COVERAGE, "complete": False, "gaps": gaps}}
    bare = {k: v for k, v in page.items() if k != "coverage"}
    history = {"rows": [], "ignored_args": ["since", "until"]}
    replies = [{**page, "ignored_args": ["until"]}, bare, removed]
    _wired(monkeypatch, tmp_path, _Ops(changes=replies, history=[history, {"rows": []}]))
    bounds = ("--since", "2029-12-01", "--until", "2030-01-01T09:00:00Z")
    code, out, err = _run_history(capsys, "changes", *bounds)
    assert (code, out) == (1, "") and "did not read until" in err
    code, out, err = _run_history(capsys, "changes", *bounds)
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, _ = _run_history(capsys, "changes", *bounds, "--fail-incomplete")
    assert code == 3 and "  not covered: retention_window" in out.splitlines()
    code, out, err = _run_history(capsys, "versions", "deploy/window", *bounds)
    assert (code, out) == (1, "") and "did not read since, until" in err
    # No period asked: an answer that names none is the newest revisions, as asked.
    assert _run_history(capsys, "versions", "deploy/window") == (0, "", "")


def test_versions_diff_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`versions` prints one line a revision with the period it stood for; `--diff`
    reads the two versions and prints who wrote each and a unified diff, or says which
    side has no text to serve instead of printing one."""
    older, newer = 1893400000000000000, 1893488400000000000
    row = {
        "version": newer,
        "version_text": str(newer),
        "written_at": "2029-12-30T10:00:00Z",
        "actor": "human:ana",
        "status": "active",
        "held_for": {"start": "2029-12-30T10:00:00Z", "end": None},
    }
    before = {**row, "version": older, "version_text": str(older), "tombstoned_at": "2029-12-30"}
    before["held_for"] = {"start": "2029-12-29T09:26:40Z", "end": "2029-12-30T10:00:00Z"}
    a = {**ANSWER, "value": "ship on Monday\nafter the freeze", "actor": "agent:bot"}
    b = {**ANSWER, "actor": "human:ana"}
    hidden = {**b, "value": None, "verdict": "redacted"}
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Ops(history=[{"rows": [row, before], "next_cursor": "c-2"}], get=[a, b, a, hidden]),
    )
    code, out, err = _run_history(
        capsys, "versions", "deploy/window", "--since", "2029-12-01", "--limit", "2"
    )
    assert (code, err) == (0, "")
    [(op, body)] = wire.calls
    assert op == "history" and (body["memory_key"], body["agent"]) == ("deploy/window", "*")
    assert (body["since"], body["limit"]) == ("2029-12-01", 2) and "until" not in body
    assert out.splitlines() == [
        f"{newer}  2029-12-30T10:00:00Z  human:ana  active  held 2029-12-30T10:00:00Z to now",
        f"{older}  2029-12-30T10:00:00Z  human:ana  deleted"
        "  held 2029-12-29T09:26:40Z to 2029-12-30T10:00:00Z",
        "more: --cursor c-2",
    ]
    diff = ("versions", "deploy/window", "--agent", "bot", "--diff", str(older), str(newer))
    code, out, err = _run_history(capsys, *diff)
    assert (code, err) == (0, "")
    assert [(op, body["version"], body["agent"]) for op, body in wire.calls[1:]] == [
        ("get", older, "bot"),
        ("get", newer, "bot"),
    ]
    assert out.splitlines() == [
        f"version {older}  recorded 2029-12-30T10:00:00Z  by agent:bot",
        f"version {newer}  recorded 2029-12-30T10:00:00Z  by human:ana",
        f"--- version {older}",
        f"+++ version {newer}",
        "@@ -1,2 +1,2 @@",
        "-ship on Monday",
        "+ship on Tuesday",
        " after the freeze",
    ]
    code, out, _ = _run_history(capsys, *diff)
    assert code == 0 and out.splitlines()[1] == (
        f"version {newer}  recorded 2029-12-30T10:00:00Z  by human:ana  (redacted)"
    )
    assert "@@" not in out and "ship on Monday" not in out


def test_versions_prints_why_a_revision_was_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The line of a rejected revision ends with the reason the server answers, named as
    the rejection's, on one terminal line, and `--json` prints the answer as served. A
    delete of the rejected key copies the reason, and its line names it the same way.
    Fails when the reason is not printed, when its label reads as the delete's reason,
    when a line break in it starts a new line, or when a revision with no reason gains
    the label."""
    stamp = 1893488400000000000
    row = {
        "version": stamp,
        "version_text": str(stamp),
        "written_at": "2029-12-30T10:00:00Z",
        "actor": "human:ana",
        "status": "rejected",
        "held_for": {"start": "2029-12-30T10:00:00Z", "end": None},
        "rejection_reason": "the board withdrew it\nsee the minutes",
    }
    deleted = {**row, "tombstoned_at": "2029-12-30T10:00:00Z"}
    bare = {**row, "rejection_reason": None}
    answer = {"rows": [deleted, row, bare]}
    _wired(monkeypatch, tmp_path, _Ops(history=[answer, answer]))
    code, out, err = _run_history(capsys, "versions", "deploy/window")
    assert (code, err) == (0, "")
    line = f"{stamp}  2029-12-30T10:00:00Z  human:ana  rejected  held 2029-12-30T10:00:00Z to now"
    named = "rejection reason: the board withdrew it\\nsee the minutes"
    assert out.splitlines() == [
        f"{line.replace('rejected', 'deleted')}  {named}",
        f"{line}  {named}",
        line,
    ]
    code, out, _ = _run_history(capsys, "versions", "deploy/window", "--json")
    assert code == 0 and json.loads(out) == answer


def test_versions_prints_the_world_period_and_the_marks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A revision's line names the world-time period it holds for with where its start
    came from, that it amends a past period, when and why it was redacted and why its
    text is withheld, between the status and the record-time period. Fails when a mark
    is missing, when a line break in a redaction reason starts a new line, when the
    rejection reason is no longer last, or when a row with none of the fields changes."""
    stamp, written = 1893488400000000000, "2029-12-30T10:00:00Z"
    row: dict[str, Any] = {
        "version": stamp,
        "version_text": str(stamp),
        "written_at": written,
        "actor": "human:ana",
        "status": "active",
        "held_for": {"start": written, "end": None},
    }
    start, end, redacted = "2029-12-01T00:00:00Z", "2030-01-01T00:00:00Z", "2030-01-03T08:00:00Z"
    stated = {"valid_from": start, "valid_basis": "stated"}
    rows = [
        {**row, **stated, "valid_to": end},
        {**row, "valid_from": written, "valid_basis": "first_write", "amend": True},
        {**row, "valid_from": None, "valid_to": end},
        {**row, "redacted_at": redacted, "redaction_reason": "an address\nsee the request"},
        {**row, "redacted_at": redacted, "redaction_reason": ""},
        {**row, "withheld": "refused"},
        {**row, **stated, "status": "rejected", "rejection_reason": "the board withdrew it"},
        row,
    ]
    answer = {"rows": rows}
    _wired(monkeypatch, tmp_path, _Ops(history=[answer, answer]))
    code, out, err = _run_history(capsys, "versions", "deploy/window")
    assert (code, err) == (0, "")
    head, held = f"{stamp}  {written}  human:ana  active", f"held {written} to now"
    assert out.splitlines() == [
        f"{head}  holds from {start} (stated) to {end}  {held}",
        f"{head}  holds from {written} (first_write)  amended  {held}",
        f"{head}  holds until {end}  {held}",
        f"{head}  redacted {redacted} (an address\\nsee the request)  {held}",
        f"{head}  redacted {redacted}  {held}",
        f"{head}  text withheld: refused  {held}",
        f"{head.replace('active', 'rejected')}  holds from {start} (stated)  {held}"
        "  rejection reason: the board withdrew it",
        f"{head}  {held}",
    ]
    assert cli_history_restore.version_marks({}) == []
    code, out, _ = _run_history(capsys, "versions", "deploy/window", "--json")
    assert code == 0 and json.loads(out) == answer


def test_versions_and_get_print_the_servers_notes_on_standard_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """What an answer is missing is printed after the text, on standard error, by
    `versions` and by `get` of a key: standard output is the same with it and without.
    `--json` prints no note, since the answer holds it. Fails when either command drops
    the note or writes it where a script reads the text."""
    missing = {"degraded": ["recall counts not read"]}
    row = {
        "version": 1893488400000000000,
        "written_at": "2029-12-30T10:00:00Z",
        "actor": "human:ana",
        "status": "active",
        "held_for": {"start": "2029-12-30T10:00:00Z", "end": None},
    }
    whole, partial = {"rows": [row]}, {"rows": [row], **missing}
    read = {**ANSWER, **missing}
    _wired(monkeypatch, tmp_path, _Ops(history=[whole, partial, partial], get=[ANSWER, read, read]))
    note = ["degraded: recall counts not read"]
    for command in (
        ("versions", "deploy/window"),
        ("get", "deploy/window", "--known-as-of", "2030-01-01T09:00:00Z"),
    ):
        code, text, err = _run_history(capsys, *command)
        assert (code, err) == (0, "")
        code, out, err = _run_history(capsys, *command)
        assert (code, out, err.splitlines()) == (0, text, note)
        code, out, err = _run_history(capsys, *command, "--json")
        assert (code, err) == (0, "") and json.loads(out)["degraded"] == missing["degraded"]


class _Coverage:
    """A server that answers namespace.history_coverage with its next reply and keeps
    what it was sent."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/namespace.history_coverage"
        self.calls.append(json.loads(request.content))
        return httpx.Response(200, json=self.replies.pop(0))


KINDS: list[dict[str, Any]] = [
    {"kind": "memory", "level": "exact", "retained_from": "2029-11-02T08:30:00Z", "reason": None},
    {
        "kind": "graph",
        "level": "today_only",
        "retained_from": None,
        "reason": "the graph is read as projected today",
    },
    {
        "kind": "documents",
        "level": "none",
        "retained_from": None,
        "reason": "this kind is not read at a past time",
    },
]


def test_history_coverage_command_prints_kinds_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One line a kind, what each end of a period leaves out, the five counts, and the
    two sentences last, the end's after the start's. `--fail-incomplete` exits 3 when
    either block is incomplete, and an answer without `coverage` exits 1. Fails when a
    period's start is not judged, or when a text of the answer is printed out of order."""
    end = {**COVERAGE, "kinds": KINDS}
    gap = {"kind": "memory", "reason": "before_retained_history", "count": None}
    start = {**end, "complete": False, "gaps": [gap], "summary": "The start: incomplete."}
    period = {"coverage": end, "coverage_start": start, "changes": COUNTS}
    instant = {"coverage": end, "coverage_start": None, "changes": None}
    wire = _wired(
        monkeypatch, tmp_path, _Coverage(period, period, instant, {"changes": None}, period)
    )
    bounds = ("--since", "2029-12-01", "--until", "2030-01-01T09:00:00Z")
    code, out, err = _run_history(capsys, "coverage", *bounds)
    assert (code, err) == (0, "")
    assert wire.calls[0] == {
        "org": "acme",
        "namespace": "team",
        "since": "2029-12-01",
        "until": "2030-01-01T09:00:00Z",
    }
    assert out.splitlines() == [
        "memory  exact  2029-11-02T08:30:00Z  -",
        "graph  today_only  -  the graph is read as projected today",
        "documents  none  -  this kind is not read at a past time",
        "  not covered at the start: before_retained_history",
        "added: 1  revised: 1  retired: 0  deleted: 0  restored: 0",
        "The start: incomplete.",
        COVERAGE["summary"],
    ]
    # The end is complete and the start is not: the period is not.
    code, _, _ = _run_history(capsys, "coverage", *bounds, "--fail-incomplete")
    assert code == 3
    code, out, _ = _run_history(
        capsys, "coverage", "--known-as-of", "2030-01-01T09:00:00Z", "--fail-incomplete"
    )
    assert code == 0 and out.splitlines()[-1] == COVERAGE["summary"]
    assert wire.calls[-1]["known_as_of"] == "2030-01-01T09:00:00Z"
    code, out, err = _run_history(capsys, "coverage", *bounds, "--fail-incomplete")
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, _ = _run_history(capsys, "coverage", *bounds, "--json")
    assert code == 0 and json.loads(out) == period


def test_history_coverage_without_a_time_field_means_now(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No time field is a question about now: the command sends no time field and exits
    0, where `get`, `list` and `changes` exit 2 without one."""
    now = {**COVERAGE, "record_defaulted": True, "kinds": KINDS[:1]}
    wire = _wired(
        monkeypatch, tmp_path, _Coverage({"coverage": now, "coverage_start": None, "changes": None})
    )
    code, out, err = _run_history(capsys, "coverage")
    assert (code, err) == (0, "")
    assert wire.calls == [{"org": "acme", "namespace": "team"}]
    assert out.splitlines() == ["memory  exact  2029-11-02T08:30:00Z  -", COVERAGE["summary"]]


# ------------------------------------------------------------------ loom history search

HIT: dict[str, Any] = {
    "memory_key": "deploy/window",
    "content_excerpt": "ship on Tuesday\nafter the freeze",
    "recorded_at": "2029-12-30T10:00:00Z",
    "matched_on": "words",
    "since": "changed",
    "withheld": None,
}


def test_history_search_prints_hits_and_coverage_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One line a hit and the coverage sentence last; an incomplete answer names its
    gaps and, with `--fail-incomplete`, exits 3. A search that printed today's hits
    for a server with no coverage, or with no time named, fails."""
    gaps = [{"kind": "memory", "reason": "cut", "count": None}]
    withheld = {**HIT, "memory_key": "secret", "content_excerpt": "", "withheld": "refused"}
    answer = {
        "results": [{**HIT, "matched_on": "vector", "since": "current"}, withheld],
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    args = ("deploy window", "--known-as-of", "2030-01-01T09:00:00Z", "--tag", "ops")
    code, out, err = _run_history(capsys, "search", *args, "--type", "semantic", "--top-k", "3")
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/memory.search"
    assert (body["org"], body["namespace"], body["agent"]) == ("acme", "team", "*")
    assert (body["query"], body["tags"], body["top_k"]) == ("deploy window", ["ops"], 3)
    assert body["memory_type"] == "semantic" and body["known_as_of"] == "2030-01-01T09:00:00Z"
    assert "as_of" not in body and "stated_dates_only" not in body
    assert out.splitlines() == [
        "deploy/window  2029-12-30T10:00:00Z  vector  current  ship on Tuesday\\nafter the freeze",
        "secret  2029-12-30T10:00:00Z  words  changed  (text withheld: refused)",
        "  not covered: cut",
        "Incomplete.",
    ]
    code, out, _ = _run_history(capsys, "search", *args, "--fail-incomplete", "--json")
    assert code == 3 and json.loads(out) == answer
    code, _, err = _run_history(capsys, "search", "deploy window")
    assert code == 2 and "--known-as-of or --as-of" in err
    # An answer with no coverage is not an answer for the time asked.
    wire.reply = {"results": [HIT]}
    code, out, err = _run_history(capsys, "search", *args)
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, err = _run_history(capsys, "search", *args, "--fail-incomplete")
    assert (code, out) == (3, "")


def test_history_search_shared_sends_the_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--shared` searches the namespace's shared copies alone, and a shared copy is
    marked after its key whichever scope returned it. `--shared` beside `--answer` is
    refused before any call: memory.ask has no scope. Fails when the flag sends no
    scope: the search then returns the caller's own rows too."""
    copy = {**HIT, "memory_key": "team/runbook", "agent": "_shared", "since": "deleted"}
    answer = {"results": [copy, {**HIT, "agent": "bot"}], "coverage": COVERAGE}
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    args = ("deploy window", "--known-as-of", "2030-01-01T09:00:00Z")
    code, out, err = _run_history(capsys, "search", *args, "--shared")
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert (path, body["scope"]) == ("/v1/memory.search", "shared")
    assert out.splitlines()[:2] == [
        "team/runbook (shared)  2029-12-30T10:00:00Z  words  deleted  "
        "ship on Tuesday\\nafter the freeze",
        "deploy/window  2029-12-30T10:00:00Z  words  changed  ship on Tuesday\\nafter the freeze",
    ]
    wire.calls.clear()
    code, _, _ = _run_history(capsys, "search", *args)
    assert code == 0 and "scope" not in wire.calls[0][1]
    wire.calls.clear()
    code, out, err = _run_history(capsys, "search", *args, "--shared", "--answer")
    assert (code, out, wire.calls) == (2, "", []) and "--shared" in err


def test_history_search_answer_asks_and_prints_the_answer_above_the_hits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--answer` calls memory.ask with the same times and prints the answer, or that
    it abstained, above the hits it read."""
    answer = {
        "answer": "It ships on Tuesday.",
        "abstain": False,
        "results": [HIT],
        "coverage": COVERAGE,
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    args = ("when does it ship", "--as-of", "2029-06-01", "--stated-only", "--answer")
    code, out, err = _run_history(capsys, "search", *args, "--fail-incomplete")
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/memory.ask"
    assert (body["query"], body["as_of"]) == ("when does it ship", "2029-06-01")
    assert body["stated_dates_only"] is True and "known_as_of" not in body
    assert out.splitlines() == [
        "It ships on Tuesday.",
        "",
        "deploy/window  2029-12-30T10:00:00Z  words  changed  ship on Tuesday\\nafter the freeze",
        COVERAGE["summary"],
    ]
    wire.reply = {
        "answer": "",
        "abstain": True,
        "abstain_reason": "nothing recorded at the time asked matches the query",
        "results": [],
        "coverage": COVERAGE,
    }
    code, out, _ = _run_history(capsys, "search", *args)
    assert code == 0 and out.splitlines() == [
        "no answer: nothing recorded at the time asked matches the query",
        "",
        COVERAGE["summary"],
    ]


_THEN = ("--namespace", "team", "--known-as-of", "2030-01-01T09:00:00Z")


def test_history_get_skill_heads_unserved_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--skill` reads skill.get at the record time. Text the skill no longer serves is
    printed under "not served now", served text is not, and the coverage sentence is
    last. Fails when old text is printed as the skill to follow, or when the command
    reads a memory key."""
    answer = {
        "found": True,
        "revision": 1,
        "revision_state": "superseded",
        "since": "changed",
        "recorded_at": "2029-12-30T10:00:00Z",
        "superseded_at": "2030-01-02T08:00:00Z",
        "content": "",
        "unserved_content": "Roll back with the last tag.\nThen page the owner.",
        "coverage": COVERAGE,
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    code, out, err = _run(capsys, "--skill", "deploy-notes", *_THEN)
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/skill.get"
    assert body == {
        "org": "acme",
        "namespace": "team",
        "name": "deploy-notes",
        "known_as_of": "2030-01-01T09:00:00Z",
    }
    assert out.splitlines() == [
        "revision 1  since: changed  state now: superseded",
        "  recorded: 2029-12-30T10:00:00Z",
        "  superseded: 2030-01-02T08:00:00Z",
        "",
        "not served now:",
        "Roll back with the last tag.",
        "Then page the owner.",
        COVERAGE["summary"],
    ]
    # The revision that is still the published one is printed with no heading.
    wire.reply = {
        **answer,
        "revision_state": "published",
        "since": "current",
        "superseded_at": None,
        "content": "Roll back with the last tag.",
        "unserved_content": "",
    }
    code, out, _ = _run(capsys, "--skill", "deploy-notes", *_THEN)
    assert code == 0 and "not served now:" not in out
    assert out.splitlines()[-2:] == ["Roll back with the last tag.", COVERAGE["summary"]]
    # A revision deleted since has no text to print.
    wire.reply = {"found": False, "since": "deleted", "coverage": COVERAGE}
    code, out, _ = _run(capsys, "--skill", "deploy-notes", *_THEN)
    assert code == 0 and out.splitlines() == [
        "the revision published then was deleted since",
        COVERAGE["summary"],
    ]
    # A skill has a record time only, and is not read beside a key.
    for extra in (("--as-of", "2029-06-01"), ("deploy_window",), ("--version", "7")):
        code, out, err = _run(capsys, "--skill", "deploy-notes", *_THEN, *extra)
        assert (code, out) == (2, "") and "--known-as-of" in err
    code, _, err = _run(capsys, "--skill", "deploy-notes", "--namespace", "team")
    assert code == 2 and "--known-as-of" in err


def test_history_get_guide_prints_coverage_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--guide` reads namespace.guide_get at the record time and prints the coverage
    sentence last, after each gap. `--fail-incomplete` exits 3 on an incomplete answer,
    and an answer with no coverage is not one for the time asked. Fails when today's
    guide from a server that did not read the time is printed."""
    gaps = [{"kind": "guides", "reason": "below_precision", "count": 1}]
    answer = {
        "found": True,
        "revision": 2,
        "content": "Keys: acct/<id>/plan.",
        "updated_at": "2029-12-30T10:00:00Z",
        "since": "changed",
        "superseded_at": "2030-01-02T08:00:00Z",
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    code, out, err = _run(capsys, "--guide", *_THEN)
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/namespace.guide_get"
    assert body == {"org": "acme", "namespace": "team", "known_as_of": "2030-01-01T09:00:00Z"}
    assert out.splitlines() == [
        "revision 2  since: changed",
        "  recorded: 2029-12-30T10:00:00Z",
        "  superseded: 2030-01-02T08:00:00Z",
        "",
        "Keys: acct/<id>/plan.",
        "  not covered: below_precision (1)",
        "Incomplete.",
    ]
    code, out, _ = _run(capsys, "--guide", *_THEN, "--fail-incomplete", "--json")
    assert code == 3 and json.loads(out) == answer
    # No guide then, and a revision that cleared it.
    wire.reply = {"found": False, "revision": 0, "coverage": COVERAGE}
    code, out, _ = _run(capsys, "--guide", *_THEN, "--fail-incomplete")
    assert code == 0 and out.splitlines() == ["no guide", COVERAGE["summary"]]
    wire.reply = {"found": False, "revision": 3, "since": "current", "coverage": COVERAGE}
    code, out, _ = _run(capsys, "--guide", *_THEN)
    assert out.splitlines()[:2] == [
        "revision 3  since: current",
        "  this revision cleared the guide",
    ]
    # An answer with no coverage is not an answer for the time asked.
    wire.reply = {"found": True, "revision": 5, "content": "today's guide"}
    code, out, err = _run(capsys, "--guide", *_THEN)
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, _ = _run(capsys, "--guide", *_THEN, "--fail-incomplete")
    assert (code, out) == (3, "")
    # A key, a skill or the guide: one of them.
    code, _, err = _run(capsys, "--namespace", "team", "--known-as-of", "2030-01-01")
    assert code == 2 and "MEMORY_KEY, --skill NAME or --guide" in err


def test_history_list_records_prints_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--records SCHEMA` reads memory.record.query at the time asked: one line a
    record, a line when more matched than the limit, and the coverage sentence last,
    after each gap. `--fail-incomplete` exits 3 on an incomplete answer, and an answer
    with no coverage is not one for the time asked. Fails when the command lists memory
    keys, drops a filter or a time, or prints today's records from a server that did
    not read the time."""
    gaps = [{"kind": "memory", "reason": "date_not_stated", "count": 1}]
    answer = {
        "rows": [
            {
                "record_id": "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
                "memory_key": "svc/billing",
                "record": {"tier": "gold", "owner": "ana"},
                "status": "superseded",
                "recorded_at": "2029-12-30T10:00:00Z",
                "since": "changed",
            },
            {
                "record_id": "0b0e5c0a-7c3d-4a51-8d0e-1f6f3f1f9a20",
                "memory_key": "",
                "record": {"tier": "gold", "owner": "bo"},
                "recorded_at": "2029-12-29T10:00:00Z",
                "since": "current",
            },
        ],
        "truncated": True,
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    args = ("--records", "service_owner", "--as-of", "2029-06-01", "--filter", "tier=gold")
    code, out, err = _run_list(capsys, *args, "--filter", "note=a=b", "--limit", "2")
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/memory.record.query"
    assert body == {
        "org": "acme",
        "namespace": "team",
        "schema_name": "service_owner",
        "limit": 2,
        "filters": {"tier": "gold", "note": "a=b"},
        "as_of": "2029-06-01",
    }
    assert out.splitlines() == [
        'svc/billing  2029-12-30T10:00:00Z  changed  {"owner": "ana", "tier": "gold"}',
        "0b0e5c0a-7c3d-4a51-8d0e-1f6f3f1f9a20  2029-12-29T10:00:00Z  current  "
        '{"owner": "bo", "tier": "gold"}',
        "more records matched than --limit",
        "  not covered: date_not_stated (1)",
        "Incomplete.",
    ]
    code, out, _ = _run_list(capsys, *args, "--fail-incomplete", "--json")
    assert code == 3 and json.loads(out) == answer
    # The record time is sent as it is given, with no filter when none is named.
    wire.calls.clear()
    wire.reply = {"rows": [], "truncated": False, "coverage": COVERAGE}
    code, out, _ = _run_list(capsys, "--records", "service_owner", *_THEN[2:], "--fail-incomplete")
    assert code == 0 and out.splitlines() == [COVERAGE["summary"]]
    assert wire.calls[0][1] == {
        "org": "acme",
        "namespace": "team",
        "schema_name": "service_owner",
        "limit": 100,
        "known_as_of": "2030-01-01T09:00:00Z",
    }
    # An answer with no coverage is not an answer for the time asked.
    wire.reply = {"rows": answer["rows"], "truncated": False}
    code, out, err = _run_list(capsys, *args)
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, _ = _run_list(capsys, *args, "--fail-incomplete")
    assert (code, out) == (3, "")
    # Nor is one whose block is null.
    wire.reply = {"rows": answer["rows"], "truncated": False, "coverage": None}
    code, out, err = _run_list(capsys, *args)
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, err = _run_list(capsys, *args, "--fail-incomplete")
    assert (code, out) == (3, "") and "carries no coverage" in err
    # No time, a flag that selects memory keys, or a filter that names no value: nothing
    # is sent.
    wire.calls.clear()
    code, _, err = _run_list(capsys, "--records", "service_owner")
    assert code == 2 and "--known-as-of or --as-of" in err
    code, _, err = _run_list(capsys, *args, "--prefix", "svc/", "--all")
    assert code == 2 and "without --prefix, --all" in err
    code, _, err = _run_list(capsys, *args, "--filter", "tier")
    assert code == 2 and "FIELD=VALUE, not tier" in err
    code, _, err = _run_list(capsys, *_THEN[2:], "--filter", "tier=gold")
    assert code == 2 and "with --records" in err
    assert wire.calls == []


def test_history_list_definitions_prints_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--definitions` reads memory.definitions.list at the record time: one line a
    definition, the count against the ceiling, and the coverage sentence last, after
    each gap. `--fail-incomplete` exits 3 on an incomplete answer, and an answer with no
    coverage is not one for the time asked. Fails when the command lists memory keys,
    prints a term for an entry whose text is withheld, or prints today's definitions
    from a server that did not read the time."""
    gaps = [{"kind": "shared", "reason": "pending", "count": 1}]
    promoted = "2029-12-30T10:00:00Z"
    answer = {
        "count": 4,
        "ceiling": 3,
        "definitions": [
            {
                "memory_key": "definition/arr",
                "promoted_at": promoted,
                "term": "ARR",
                "verdict": "governed",
                "lapse_reason": None,
            },
            {
                "memory_key": "definition/mrr",
                "promoted_at": promoted,
                "term": "MRR",
                "verdict": "lapsed",
                "lapse_reason": "changed",
            },
            {"memory_key": "definition/vault", "promoted_at": promoted, "verdict": None},
            {"memory_key": "definition/late", "promoted_at": promoted, "capped": True},
        ],
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    code, out, err = _run_list(capsys, "--definitions", *_THEN[2:])
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/memory.definitions.list"
    assert body == {"org": "acme", "namespace": "team", "known_as_of": "2030-01-01T09:00:00Z"}
    assert out.splitlines() == [
        f"definition/arr  ARR  governed  {promoted}",
        f"definition/mrr  MRR  lapsed (changed)  {promoted}",
        f"definition/vault  (text withheld)    {promoted}",
        f"definition/late  (over the ceiling)    {promoted}",
        "4 of at most 3",
        "  not covered: pending (1)",
        "Incomplete.",
    ]
    code, out, _ = _run_list(capsys, "--definitions", *_THEN[2:], "--fail-incomplete", "--json")
    assert code == 3 and json.loads(out) == answer
    wire.reply = {"count": 0, "ceiling": 3, "definitions": [], "coverage": COVERAGE}
    code, out, _ = _run_list(capsys, "--definitions", *_THEN[2:], "--fail-incomplete")
    assert code == 0 and out.splitlines() == ["0 of at most 3", COVERAGE["summary"]]
    # An answer with no coverage is not an answer for the time asked.
    wire.reply = {"count": 1, "ceiling": 3, "definitions": answer["definitions"][:1]}
    code, out, err = _run_list(capsys, "--definitions", *_THEN[2:])
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, _ = _run_list(capsys, "--definitions", *_THEN[2:], "--fail-incomplete")
    assert (code, out) == (3, "")
    # Nor is one whose block is null.
    wire.reply = {**wire.reply, "coverage": None}
    code, out, err = _run_list(capsys, "--definitions", *_THEN[2:])
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, out, err = _run_list(capsys, "--definitions", *_THEN[2:], "--fail-incomplete")
    assert (code, out) == (3, "") and "carries no coverage" in err
    # Definitions have a record time only, and take no filter and no schema.
    wire.calls.clear()
    code, _, err = _run_list(capsys, "--definitions", "--as-of", "2029-06-01")
    assert code == 2 and "name a time with --known-as-of, without --as-of" in err
    code, _, err = _run_list(capsys, "--definitions", *_THEN[2:], "--records", "service_owner")
    assert code == 2 and "without --definitions" in err
    assert wire.calls == []


def _history(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["history", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_history_document_prints_marks_and_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`loom history document` reads knowledge.get at the record time and prints the
    title, the marks, the passages and the coverage sentence last. Fails when a
    document changed or restored since is printed unmarked, when today's title is not
    named as today's, or when an answer with no block is printed."""
    block = {**COVERAGE, "complete": False, "summary": "Documents: incomplete."}
    block["gaps"] = [{"kind": "documents", "reason": "todays", "count": 1}]
    answer = {
        "found": True,
        "title": "Runbook",
        "revision": 1,
        "as_recorded": "identified",
        "since": "changed",
        "restored_since": True,
        "recorded_at": "2029-12-30T10:00:00Z",
        "superseded_at": "2030-01-02T08:00:00Z",
        "content": None,
        "passages": [
            {"chunk_idx": 0, "content": "Roll back with the last tag.", "doc_version": 7},
            {"chunk_idx": 1, "content": "Then page the owner.", "doc_version": 7},
        ],
        "history_coverage": block,
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    then = ("--namespace", "team", "--known-as-of", "2030-01-01T09:00:00Z")
    code, out, err = _history(capsys, "document", "doc://runbook", *then)
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/knowledge.get"
    assert body == {
        "org": "acme",
        "namespace": "team",
        "source_uri": "doc://runbook",
        "known_as_of": "2030-01-01T09:00:00Z",
    }
    assert out.splitlines() == [
        "Runbook  revision 1  [changed since, may have been deleted then]",
        "  recorded: 2029-12-30T10:00:00Z",
        "  superseded: 2030-01-02T08:00:00Z",
        "  the title and tags are today's",
        "",
        "passage 0:",
        "Roll back with the last tag.",
        "",
        "passage 1:",
        "Then page the owner.",
        "  not covered: todays (1)",
        "Documents: incomplete.",
    ]
    code, out, _ = _history(capsys, "document", "doc://runbook", *then, "--fail-incomplete")
    assert code == 3
    # An unchanged document is its text, unmarked; a revision is asked by number.
    wire.calls.clear()
    wire.reply = {
        "found": True,
        "title": "Runbook",
        "revision": 2,
        "as_recorded": "exact",
        "since": "current",
        "content": "Roll forward.",
        "history_coverage": COVERAGE,
    }
    code, out, _ = _history(
        capsys, "document", "doc://runbook", "--namespace", "team", "--revision", "2"
    )
    assert code == 0 and wire.calls[0][1]["revision"] == 2
    assert "known_as_of" not in wire.calls[0][1]
    assert out.splitlines() == ["Runbook  revision 2", "", "Roll forward.", COVERAGE["summary"]]
    wire.reply = {"found": False, "history_coverage": COVERAGE}
    code, out, _ = _history(capsys, "document", "doc://runbook", *then, "--fail-incomplete")
    assert code == 0 and out.splitlines() == ["no document", COVERAGE["summary"]]
    # An answer with no block is today's document from a server that read no time.
    wire.reply = {"found": True, "title": "Runbook", "content": "today's text"}
    code, out, err = _history(capsys, "document", "doc://runbook", *then)
    assert (code, out) == (1, "") and "carries no coverage" in err
    # One of the three is named.
    code, out, err = _history(capsys, "document", "doc://runbook", "--namespace", "team")
    assert (code, out) == (2, "") and "--known-as-of" in err
    code, _, err = _history(capsys, "document", "doc://runbook", *then, "--revision", "1")
    assert code == 2


def test_history_document_revisions_lists_the_ingestions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--revisions` reads knowledge.inspect for the one document and prints an
    ingestion a line, newest first. Fails when a retired ingestion reads as live."""
    report = {
        "listed": [
            {
                "source_uri": "doc://runbook",
                "title": "Runbook",
                "deleted_at": None,
                "revisions": [
                    {
                        "doc_version": 9,
                        "revision": 2,
                        "recorded_at": "2030-01-02T08:00:00Z",
                        "retired_at": None,
                        "passages": 3,
                    },
                    {
                        "doc_version": 7,
                        "revision": 1,
                        "recorded_at": "2029-12-30T10:00:00Z",
                        "retired_at": "2030-01-02T08:00:00Z",
                        "passages": 2,
                    },
                ],
            }
        ],
        "skipped": [],
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(report))
    code, out, err = _history(
        capsys, "document", "doc://runbook", "--namespace", "team", "--revisions"
    )
    assert (code, err) == (0, "")
    assert wire.calls == [
        (
            "/v1/knowledge.inspect",
            {"org": "acme", "namespace": "team", "source_uri": "doc://runbook"},
        )
    ]
    assert out.splitlines() == [
        "Runbook  live",
        "  revision 2  recorded 2030-01-02T08:00:00Z  live  3 passages",
        "  revision 1  recorded 2029-12-30T10:00:00Z  retired 2030-01-02T08:00:00Z  2 passages",
    ]
    wire.reply = {"listed": [], "skipped": []}
    _, out, _ = _history(capsys, "document", "doc://none", "--namespace", "team", "--revisions")
    assert out.splitlines() == ["no document"]


def test_history_search_documents_exits_3_when_incomplete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`loom history search --documents` sends the query to knowledge.search with the
    record time and prints a hit a line, the coverage sentence last. Fails when an
    incomplete or missing block exits 0 under `--fail-incomplete`, or when the command
    searches memory."""
    block = {**COVERAGE, "complete": False, "summary": "Documents: incomplete."}
    block["gaps"] = [{"kind": "documents", "reason": "pending", "count": None}]
    answer = {
        "results": [
            {
                "source_uri": "doc://runbook",
                "content": "Roll back with the last tag.",
                "recorded_at": "2029-12-30T10:00:00Z",
                "since": "changed",
                "restored_since": False,
            },
            {
                "source_uri": "doc://oncall",
                "content": "Page the owner.",
                "recorded_at": "2029-12-29T10:00:00Z",
                "since": "current",
                "restored_since": True,
            },
        ],
        "coverage": block,
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    asked = ("search", "roll back", "--documents", "--namespace", "team")
    then = ("--known-as-of", "2030-01-01T09:00:00Z")
    code, out, err = _history(capsys, *asked, *then, "--top-k", "3")
    assert (code, err) == (0, "")
    assert wire.calls == [
        (
            "/v1/knowledge.search",
            {
                "org": "acme",
                "namespace": "team",
                "query": "roll back",
                "top_k": 3,
                "known_as_of": "2030-01-01T09:00:00Z",
            },
        )
    ]
    assert out.splitlines() == [
        "doc://runbook  2029-12-30T10:00:00Z  changed since  Roll back with the last tag.",
        "doc://oncall  2029-12-29T10:00:00Z  may have been deleted then  Page the owner.",
        "  not covered: pending",
        "Documents: incomplete.",
    ]
    code, _, _ = _history(capsys, *asked, *then, "--fail-incomplete")
    assert code == 3
    # A server that read no time answers today's hits with no block.
    wire.reply = {"results": answer["results"]}
    code, out, err = _history(capsys, *asked, *then, "--fail-incomplete")
    assert (code, out) == (3, "") and "carries no coverage" in err
    # Documents have a record time only.
    code, out, err = _history(capsys, *asked)
    assert (code, out) == (2, "") and "--known-as-of" in err
    code, out, err = _history(capsys, *asked, *then, "--as-of", "2029-06-01")
    assert (code, out) == (2, "") and "--as-of" in err
    # A document has no shared copy.
    code, out, err = _history(capsys, *asked, *then, "--shared")
    assert (code, out) == (2, "") and "--shared" in err


AMENDED: dict[str, Any] = {
    "amended": True,
    "reason": "",
    "memory_id": "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
    "memory_key": "oncall/owner",
    "correction_version": 1893542400000000000,
    "head_version": 1893542400000000002,
    "content_sha256": "ab" * 32,
    "head_valid_from": "2030-01-15T00:00:00Z",
}


def test_history_amend_sends_the_span_and_prints_both_versions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command does not send the period and the text as given, prints
    other than the two versions, or reports a moved start for a head that kept its own."""
    text = tmp_path / "corrected.txt"
    text.write_text("the on-call owner was B", encoding="utf-8")
    kept = {**AMENDED, "head_valid_from": "2029-06-01T00:00:00Z"}
    wire = _wired(monkeypatch, tmp_path, _Ops(amend=[AMENDED, kept, {**AMENDED, "amended": False}]))
    span = ("--from", "2030-01-05", "--to", "2030-01-15")
    code, out, err = _run_history(
        capsys,
        "amend",
        "oncall/owner",
        *span,
        "--value-file",
        str(text),
        "--agent",
        "bot",
        "--reason",
        "roster fix",
        "--if-match",
        "cd" * 32,
    )
    assert (code, err) == (0, "")
    [(op, body)] = wire.calls
    assert op == "amend"
    assert (body["org"], body["namespace"], body["memory_key"]) == ("acme", "team", "oncall/owner")
    assert (body["valid_from"], body["valid_to"]) == ("2030-01-05", "2030-01-15")
    assert (body["value"], body["agent"]) == ("the on-call owner was B", "bot")
    assert (body["reason"], body["if_match_sha256"]) == ("roster fix", "cd" * 32)
    # "-" narrows by neither.
    assert (body["user_id"], body["session_id"]) == ("-", "-")
    assert out.splitlines() == [
        "amended oncall/owner",
        "  correction: version 1893542400000000000",
        "  current text: version 1893542400000000002",
        "  current text now holds from: 2030-01-15T00:00:00Z",
    ]
    code, out, err = _run_history(capsys, "amend", "oncall/owner", *span, "--value", "B")
    assert (code, err) == (0, "") and len(out.splitlines()) == 3 and "holds from" not in out
    assert wire.calls[-1][1]["agent"] == "*"
    code, out, err = _run_history(capsys, "amend", "oncall/owner", *span, "--value", "B")
    assert (code, out) == (1, "") and "no live row carries 'oncall/owner'" in err


def test_history_amend_takes_no_fail_incomplete(capsys: pytest.CaptureFixture[str]) -> None:
    """A write answers no coverage: the flag of the reads is refused, and so is a call
    with no text or with two."""
    span = ("--from", "2030-01-05", "--to", "2030-01-15")
    for extra in (("--value", "B", "--fail-incomplete"), (), ("--value", "B", "--value-file", "f")):
        with pytest.raises(SystemExit) as refused:
            _run_history(capsys, "amend", "oncall/owner", *span, *extra)
        assert refused.value.code == 2
        capsys.readouterr()


RUN_COVERAGE: dict[str, Any] = {
    **COVERAGE,
    "complete": False,
    "gaps": [{"kind": "memory", "reason": "not_recorded", "count": 1}],
    "summary": "Receipts as recorded at 2030-01-01 09:00:00 UTC in namespace team: incomplete.",
}
RUN_ANSWER: dict[str, Any] = {
    "found": True,
    "truncated": False,
    "coverage": RUN_COVERAGE,
    "items": [
        {
            "namespace": "team",
            "kind": "memory",
            "key": "deploy_window",
            "state": "reported_and_served",
            "last_served_at": "2029-12-30T10:00:05.000Z",
            "revisions": [
                {
                    "versions": ["1893488400000000000"],
                    "past_time": True,
                    "match": "hash",
                    "served": {"value": "ship on Tuesday", "since": "changed", "withheld": ""},
                }
            ],
            "now": {"found": True, "version": "1893574800000000000", "value": "ship on Friday"},
        },
        {
            "namespace": "team",
            "kind": "memory",
            "key": "freeze",
            "state": "returned",
            "last_served_at": "2029-12-30T10:00:06.000Z",
            "revisions": [
                {"versions": ["1893488400000000001"], "past_time": False, "match": "none"}
            ],
            "now": {"found": False},
        },
        {
            "namespace": "team",
            "kind": "memory",
            "key": "rota",
            "state": "returned",
            "last_served_at": "2029-12-30T10:00:07.000Z",
            # The receipts name no revision: neither a version nor a hash.
            "revisions": [{"versions": [], "past_time": False, "match": "none"}],
            "now": {"found": True, "version": "1893574800000000002"},
        },
    ],
}


def _history_run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["history", "run", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_history_run_prints_coverage_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the content flags do not reach the op, when the text a run was served
    is printed without what the item says now, when the coverage sentence is not the
    last line, or when an incomplete answer exits 0 under `--fail-incomplete`."""
    wire = _wired(monkeypatch, tmp_path, _Wire(RUN_ANSWER))
    code, out, err = _history_run(
        capsys, "r1", "--content", "--key", "deploy_window", "--key", "freeze", "--fail-incomplete"
    )
    assert (code, err) == (3, "")
    [(path, body)] = wire.calls
    assert path == "/v1/run.reliance"
    assert body == {
        "org": "acme",
        "namespace": "team",
        "run_id": "r1",
        "include_content": True,
        "keys": ["deploy_window", "freeze"],
    }
    lines = out.splitlines()
    assert lines[0] == (
        "memory  deploy_window  reported_and_served  versions 1893488400000000000 "
        "(past-time read)  last served 2029-12-30T10:00:05.000Z  as served, changed since"
    )
    assert lines[1:3] == ["      ship on Tuesday", "    now: ship on Friday"]
    assert lines[3].endswith("  not retained") and lines[4] == "    now: not served"
    # An item whose receipts name no revision is not printed as one held by its hash.
    assert lines[5] == (
        "memory  rota  returned  versions not recorded  last served 2029-12-30T10:00:07.000Z"
        "  not retained"
    )
    assert lines[-2:] == ["  not covered: not_recorded (1)", RUN_COVERAGE["summary"]]

    # A request id is sent in place of the run, and a complete answer exits 0.
    complete = {**RUN_ANSWER, "coverage": {**RUN_COVERAGE, "complete": True, "gaps": []}}
    wire.reply = complete
    code, out, _ = _history_run(capsys, "--request-id", "q1", "--fail-incomplete")
    assert code == 0
    assert wire.calls[-1][1] == {"org": "acme", "namespace": "team", "request_id": "q1"}
    assert "ship on Tuesday" not in out  # no text without --content

    # An answer with no coverage is not an answer to the fields sent.
    wire.reply = {"found": True, "items": [], "truncated": False}
    code, out, err = _history_run(capsys, "r1", "--content", "--fail-incomplete")
    assert (code, out) == (3, "") and "carries no coverage" in err
    assert _history_run(capsys, "r1", "--request-id", "q1")[0] == 2


def test_history_run_of_a_run_id_alone_prints_an_answer_with_no_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build one release behind answers a run id alone with the whole list and no
    `coverage`. Fails when the command prints nothing for that answer or exits 1, which
    fails a plain read of a run while replicas of both builds serve, or when
    `--fail-incomplete` takes an answer that names no coverage as complete."""
    older = {k: v for k, v in RUN_ANSWER.items() if k != "coverage"}
    wire = _wired(monkeypatch, tmp_path, _Wire(older))

    code, out, err = _history_run(capsys, "r1")
    assert code == 0 and "carries no coverage" in err
    assert wire.calls[-1][1] == {"org": "acme", "namespace": "team", "run_id": "r1"}
    lines = out.splitlines()
    assert [line.split("  ")[1] for line in lines] == ["deploy_window", "freeze", "rota"]

    code, out, err = _history_run(capsys, "r1", "--fail-incomplete")
    assert code == 3 and "carries no coverage" in err
    assert len(out.splitlines()) == 3

    code, out, _ = _history_run(capsys, "r1", "--json")
    assert code == 0 and json.loads(out) == older


def test_history_run_prints_the_version_a_report_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a `reported` item whose report names a version the run was not served
    prints the line of one whose report names none, or when an item with no named
    version prints one."""
    served = {
        "namespace": "team",
        "kind": "memory",
        "state": "reported",
        "last_served_at": "2029-12-30T10:00:05.000Z",
        "revisions": [{"versions": ["1893488400000000000"], "past_time": False}],
    }
    answer = {
        **RUN_ANSWER,
        "items": [
            {**served, "key": "named", "reported_version": "1893488400000000256"},
            {**served, "key": "unnamed", "reported_version": ""},
            # A build one release behind sends no such field.
            {**served, "key": "older"},
        ],
    }
    _wired(monkeypatch, tmp_path, _Wire(answer))

    code, out, err = _history_run(capsys, "r1")

    assert (code, err) == (0, "")
    served_at = "  versions 1893488400000000000  last served 2029-12-30T10:00:05.000Z"
    assert out.splitlines()[:3] == [
        "memory  named  reported  reported version 1893488400000000256" + served_at,
        "memory  unnamed  reported" + served_at,
        "memory  older  reported" + served_at,
    ]


def test_history_run_served_key_lists_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the item is not sent to `run.list`, when a run of the answer is not
    printed with the coverage sentence last, or when a list that leaves runs out prints
    as the whole list and exits 0 under `--fail-incomplete`."""
    listed = {
        "runs": [
            {
                "run_id": "r1",
                "status": "completed",
                "started_at": "2029-12-30T10:00:00Z",
                "goal": "ship",
            }
        ],
        "total": 1,
        "coverage": {
            **COVERAGE,
            "summary": "Receipts as recorded now in namespace team: complete.",
        },
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(listed))
    code, out, err = _history_run(capsys, "--served-key", "doc://runbook", "--kind", "document")
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/run.list"
    assert (body["served_key"], body["served_kind"]) == ("doc://runbook", "document")
    assert out.splitlines() == [
        "r1  completed  2029-12-30T10:00:00Z  ship",
        "Receipts as recorded now in namespace team: complete.",
    ]
    # The item was served to more runs than one page lists.
    wire.reply = {**listed, "total": 500}
    code, out, err = _history_run(capsys, "--served-key", "doc://runbook", "--fail-incomplete")
    assert (code, err) == (3, "")
    assert out.splitlines() == [
        "r1  completed  2029-12-30T10:00:00Z  ship",
        "499 more runs not shown",
        "Receipts as recorded now in namespace team: complete.",
    ]
    code, _, _ = _history_run(capsys, "--served-key", "doc://runbook")
    assert code == 0
    wire.reply = {**listed, "total": 2}
    _, out, _ = _history_run(capsys, "--served-key", "doc://runbook")
    assert out.splitlines()[1] == "1 more run not shown"


# --- what an answer says the server did not apply or could not read ---

_AT = "2030-01-01T09:00:00Z"
_SPAN = ("--from", "2030-01-05", "--to", "2030-01-15", "--value", "B")
# A command that makes one call and prints its answer as text, with that answer.
_ONE_CALL: list[tuple[tuple[str, ...], dict[str, Any]]] = [
    (("list", "--records", "service_owner", "--known-as-of", _AT), {"rows": []}),
    (("list", "--definitions", "--known-as-of", _AT), {"definitions": [], "count": 0}),
    (("search", "deploy window", "--known-as-of", _AT), {"results": []}),
    (("search", "who owns billing", "--known-as-of", _AT, "--answer"), {"answer": "B"}),
    (("search", "deploy window", "--known-as-of", _AT, "--documents"), {"results": []}),
    (("coverage", "--known-as-of", _AT), {}),
    (("document", "docs/a.md", "--known-as-of", _AT), {"found": False}),
    (("document", "docs/a.md", "--revisions"), {"listed": []}),
    (("amend", "oncall/owner", *_SPAN), {"amended": True, "memory_key": "oncall/owner"}),
    (("get", "--skill", "deploy-notes", "--known-as-of", _AT), {"found": False}),
    (("get", "--guide", "--known-as-of", _AT), {"revision": 0}),
]


@pytest.mark.parametrize(
    ("command", "fields"),
    _ONE_CALL,
    ids=[" ".join(t for t in c if t == c[0] or t.startswith("--")) for c, _ in _ONE_CALL],
)
def test_a_text_command_prints_the_notes_after_its_text_and_json_prints_none(
    command: tuple[str, ...],
    fields: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the command prints an answer that names a field the server did not
    apply and a part it could not read without those two lines on standard error, when
    they change standard output or the exit code, or when `--json`, which prints the
    answer, prints a note."""
    answer = {**fields, "coverage": COVERAGE, "history_coverage": COVERAGE}
    wire = _wired(monkeypatch, tmp_path, _Wire(answer))
    code, text, err = _run_history(capsys, *command)
    assert (code, err) == (0, "") and text
    wire.reply = {**answer, **NOTED}
    assert _run_history(capsys, *command) == (0, text, NOTES)
    code, out, err = _run_history(capsys, *command, "--json")
    assert (code, err) == (0, "") and json.loads(out) == wire.reply


def test_list_prints_the_notes_of_every_page_once_after_the_sentence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--all` over two pages that name the same part: each line once, after the
    coverage sentence. Fails when a line is printed for each page or between the rows,
    when the notes change standard output, or when `--json`, which prints each page's
    answer, prints a note."""
    covered = {"coverage": COVERAGE}
    first = {"entries": [ENTRY], "next_cursor": "c-2", **covered}
    last = {"entries": [{**ENTRY, "memory_key": "z"}], **covered}
    noted = [{**first, **NOTED}, {**last, "degraded": ["zz_part", "zz_other"]}]
    _wired(monkeypatch, tmp_path, _Pages(first, last, *noted, *noted))
    args = ("--known-as-of", _AT, "--all")
    code, text, err = _run_list(capsys, *args)
    assert (code, err) == (0, "") and text.endswith(COVERAGE["summary"] + "\n")
    assert _run_list(capsys, *args) == (0, text, NOTES + "degraded: zz_other\n")
    code, out, err = _run_list(capsys, *args, "--json")
    assert (code, err) == (0, "") and [json.loads(line) for line in out.splitlines()] == noted


def test_list_prints_the_notes_read_before_a_page_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second page is refused: the notes of the first, which is printed, follow the
    cursor to resume from and come before the refusal. Fails when the page that was
    printed loses its notes with the failure, or when `--json` prints them."""
    first = {"entries": [ENTRY], "next_cursor": "c-2", "coverage": COVERAGE, **NOTED}
    refused = httpx.Response(
        422, json={"error": {"code": "VALIDATION_FAILED", "message": "narrow it"}}
    )
    _wired(monkeypatch, tmp_path, _Pages(first, refused, first, refused))
    code, out, err = _run_list(capsys, "--known-as-of", _AT, "--all")
    assert code == 1 and out.splitlines()[-1] == "more: --cursor c-2"
    assert err.startswith(NOTES) and "narrow it" in err.removeprefix(NOTES)
    code, out, err = _run_list(capsys, "--known-as-of", _AT, "--all", "--json")
    assert code == 1 and "zz_part" not in err and "narrow it" in err


def test_changes_prints_the_notes_of_every_page_once_after_the_sentence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`changes --all` over two pages that name the same part: each line once, after
    the coverage sentence; `--json` prints each page's answer and no note."""
    cut = {**COVERAGE, "complete": False, "gaps": [{"kind": "memory", "reason": "cut", "count": 1}]}
    first = {"changes": [CHANGE], "counts": COUNTS, "next_cursor": "c-2", "coverage": cut}
    last = {"changes": [CHANGE], "counts": COUNTS, "coverage": COVERAGE}
    noted = [{**first, **NOTED}, {**last, "degraded": ["zz_part", "zz_other"]}]
    _wired(monkeypatch, tmp_path, _Ops(changes=[first, last, *noted, *noted]))
    args = ("changes", "--since", "2029-12-01", "--all")
    code, text, err = _run_history(capsys, *args)
    assert (code, err) == (0, "") and text.endswith(COVERAGE["summary"] + "\n")
    assert _run_history(capsys, *args) == (0, text, NOTES + "degraded: zz_other\n")
    code, out, err = _run_history(capsys, *args, "--json")
    assert (code, err) == (0, "") and [json.loads(line) for line in out.splitlines()] == noted


def test_versions_diff_prints_the_notes_of_both_reads_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`versions --diff` reads two versions: a line both reads name is printed once,
    after the diff; `--json` prints both answers and no note."""
    a = {**ANSWER, "value": "ship on Monday", "actor": "agent:bot"}
    b = {**ANSWER, "actor": "human:ana"}
    noted = [{**a, **NOTED}, {**b, "degraded": ["zz_part", "zz_other"]}]
    _wired(monkeypatch, tmp_path, _Ops(get=[a, b, *noted, *noted]))
    args = ("versions", "deploy/window", "--diff", "1893400000000000000", "1893488400000000000")
    code, text, err = _run_history(capsys, *args)
    assert (code, err) == (0, "") and "+ship on Tuesday" in text
    assert _run_history(capsys, *args) == (0, text, NOTES + "degraded: zz_other\n")
    code, out, err = _run_history(capsys, *args, "--json")
    assert (code, err) == (0, "") and json.loads(out) == {"a": noted[0], "b": noted[1]}


def test_a_refusal_made_from_an_answer_follows_the_notes_of_that_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`amend` that amended nothing and `coverage` of the instant now whose answer
    carries no coverage end in a refusal made from the answer: its notes come first,
    then the refusal, exit 1. Under `--json` the amend's answer is on standard output,
    so no note is printed; the coverage's answer is printed in neither mode, so its
    notes are in both."""
    wire = _wired(monkeypatch, tmp_path, _Wire({"amended": False, **NOTED}))
    no_row = "loom history amend: no live row carries 'oncall/owner' in 'team'\n"
    assert _run_history(capsys, "amend", "oncall/owner", *_SPAN) == (1, "", NOTES + no_row)
    code, out, err = _run_history(capsys, "amend", "oncall/owner", *_SPAN, "--json")
    assert (code, err) == (1, no_row) and json.loads(out) == wire.reply
    wire.reply = {"changes": None, **NOTED}
    for mode in ((), ("--json",)):
        code, out, err = _run_history(capsys, "coverage", *mode)
        assert (code, out) == (1, "") and err.startswith(NOTES + "loom history coverage: ")


def test_document_without_a_time_names_docs_cat(capsys: pytest.CaptureFixture[str]) -> None:
    """The hint of a `document` run that names no time is the command that reads today's
    state, not the bare op."""
    code, out, err = _run_history(capsys, "document", "docs/a.md")
    assert (code, out) == (2, "")
    assert "(`loom docs cat` reads today's state)" in err and "loom call" not in err
