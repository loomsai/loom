"""`loom memory` (the Python SDK's command). `loom memory consolidate` and `loom memory
copy` are tested in the last two sections of this file.

`loom memory apply`: a preview that prints how many of
the selected rows are pinned, verified or carry file rules and, with `--out`, saves the
rows that would apply as a plan file; and the apply form, which sends exactly the rows of
a plan file with `--from FILE --apply`.

These tests fail when the totals are not the first line, a narrowing flag is sent as
anything but its boolean or sent when it was not given, a preview sends `dry_run: false`,
`--apply` sends anything it did not read from a plan file, the plan holds a refused row,
a memory's text or a version as a number, a plan of another org or namespace or a
malformed one sends a request, the same file sends another idempotency key, two previews
send the same one, and a refused or failed row or an unanswered call exits 0.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_memory
from loom.cli_apply import APPLY_HINT

from server.cli.login import SDK_COMMANDS
from server.memory.api.models_admin import (
    ConsolidateApplyResult,
    ConsolidateMember,
    MemoryConsolidateApplyInput,
    MemoryConsolidateInput,
    MemoryConsolidateOutput,
    MemoryConsolidateResult,
)
from server.memory.api.models_apply import MemoryApplyInput, MemoryApplyOutput
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCopyToOutput
from tests.unit.cli_commands import parsed
from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.test_cli_curator import _wired

_BIG = 2**53 + 1  # a version a JSON number in JavaScript rounds
_ROWS = [
    {"memory_key": "note/a", "status": "would_apply", "version": _BIG},
    {"memory_key": "note/pinned", "status": "would_apply", "pinned": True, "version": 12},
    {
        "memory_key": "note/every\nmark",
        "status": "refused",
        "version": 13,
        "detail": "locked no_delete: audit",
        "pinned": True,
        "verified": True,
        "has_files": True,
    },
]
ANSWER: dict[str, Any] = MemoryApplyOutput(
    action="expire",
    dry_run=True,
    target="filter",
    matched=3,
    would_apply=2,
    refused=1,
    protected={"pinned": 2, "verified": 1, "has_files": 1},
    rows=_ROWS,
).model_dump()
HINT = "dry run: nothing was written; add --out <file> to save the plan"


class _Wire:
    """A server that answers a dry run of `memory.apply` with `reply` and an enforcing
    call with `write`, and keeps the bodies and the idempotency keys it was sent, each
    body one the op's input model accepts. While `lost` is set a send is recorded and
    then fails as a connection that could not be made."""

    def __init__(self, reply: Any, status: int = 200, write: Any = None) -> None:
        self.reply, self.status, self.write = reply, status, write
        self.bodies: list[dict[str, Any]] = []
        self.keys: list[str] = []
        self.lost = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/memory.apply"
        body = json.loads(request.content)
        MemoryApplyInput.model_validate(body)
        self.bodies.append(body)
        self.keys.append(request.headers.get("Idempotency-Key", ""))
        if self.lost:
            raise httpx.ConnectError("connection refused", request=request)
        writing = self.write is not None and body["dry_run"] is False
        return httpx.Response(self.status, json=self.write if writing else self.reply)


_EXPIRE = ("--action", "expire", "--expire-ttl-seconds", "86400", "--reason", "cleanup")


def _cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """`loom memory apply` on `acme/team` with `args`: the exit code and what it printed."""
    code = cli.main(["memory", "apply", "--namespace", "team", "--org", "acme", *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """The preview form for the agent `bot`."""
    return _cli(capsys, "--agent", "bot", *args)


def test_the_command_is_in_both_command_lists() -> None:
    assert "memory" in cli.COMMANDS and "memory" in SDK_COMMANDS


def test_the_dry_run_prints_the_totals_line_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "3 match: 2 pinned, 1 verified, 1 with file rules",
        "  would_apply note/a",
        "  would_apply note/pinned [pinned]",
        # A key is its writer's text: a line break in it stays on the row's line.
        "  refused note/every\\nmark [pinned, verified, files]: locked no_delete: audit",
        HINT,
        "",
    ]
    [body] = wire.bodies
    assert body == {
        "org": "acme",
        "namespace": "team",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "target": {"filter": {"tags_all": ["old"]}},
        "action": "expire",
        "expire": {"ttl_seconds": 86400},
        "reason": "cleanup",
        "limit": 100,
        "dry_run": True,
    }


def test_a_truncated_answer_says_more_match_than_the_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire({**ANSWER, "truncated": True}))
    code, out, _ = _run(capsys, "--tag", "old", "--limit", "3", *_EXPIRE)
    assert code == 0 and wire.bodies[0]["limit"] == 3
    assert out.split("\n")[0] == (
        "3 match: 2 pinned, 1 verified, 1 with file rules; more match than --limit 3"
    )


def test_nothing_matching_prints_zero_totals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = MemoryApplyOutput(action="delete", dry_run=True, target="filter").model_dump()
    _wired(monkeypatch, tmp_path, _Wire(empty))
    code, out, err = _run(capsys, "--tag", "old", "--action", "delete", "--reason", "cleanup")
    assert (code, err) == (0, "")
    assert out.split("\n") == ["0 match: 0 pinned, 0 verified, 0 with file rules", HINT, ""]


def test_the_three_flags_send_the_three_predicates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, err = _run(
        capsys, "--tag", "old", "--pinned", "no", "--verified", "no", "--has-files", "yes", *_EXPIRE
    )
    assert (code, err) == (0, "")
    assert wire.bodies[0]["target"] == {
        "filter": {"tags_all": ["old"], "pinned": False, "verified": False, "has_files": True}
    }


def test_no_flag_sends_no_predicate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A flag left out sends no predicate: `false` would leave the marked rows out of a
    selection whose caller did not ask for that."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, _ = _run(
        capsys,
        "--tag",
        "old",
        "--tag",
        "infra",
        "--any-tag",
        "q3",
        "--type",
        "semantic",
        "--key-prefix",
        "note/",
        "--created-before",
        "2030-01-01T00:00:00Z",
        "--created-after",
        "2029-01-01",
        "--confidence-lte",
        "0.4",
        "--source-trace",
        "import:7",
        "--user-id",
        "u1",
        "--session-id",
        "s1",
        *_EXPIRE,
    )
    assert code == 0
    [body] = wire.bodies
    # Every selecting flag under its predicate, times as they were given.
    assert body["target"] == {
        "filter": {
            "tags_all": ["old", "infra"],
            "tags_any": ["q3"],
            "memory_type": "semantic",
            "key_prefix": "note/",
            "created_before": "2030-01-01T00:00:00Z",
            "created_after": "2029-01-01",
            "confidence_lte": 0.4,
            "source_trace": "import:7",
        }
    }
    assert (body["user_id"], body["session_id"]) == ("u1", "s1")


def test_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == ANSWER and HINT not in out


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (("--tag", "old", "--action", "expire", "--reason", "r"), "--action expire needs"),
        (("--tag", "old", "--action", "lock", "--reason", "r"), "--action lock needs --spec"),
        (("--tag", "old", "--action", "label", "--reason", "r"), "--action label needs --spec"),
        (("--tag", "old", "--action", "demote", "--reason", "r"), "--action demote needs --spec"),
        (
            ("--tag", "old", "--action", "label", "--reason", "r", "--spec", '["ops"]'),
            "--spec takes a JSON object",
        ),
        (
            ("--tag", "old", "--action", "label", "--reason", "r", "--spec", "{tags"),
            "--spec takes a JSON object",
        ),
        (
            ("--tag", "old", *_EXPIRE, "--expire-until", "2031-01-01"),
            "one of --expire-ttl-seconds and --expire-until",
        ),
        (
            ("--tag", "old", *_EXPIRE, "--spec", '{"ttl_seconds": 60}'),
            "--spec replaces --expire-ttl-seconds and --expire-until",
        ),
        (
            ("--tag", "old", "--action", "delete", "--reason", "r", "--spec", "{}"),
            "--action delete takes no --spec",
        ),
        (
            ("--tag", "old", "--action", "delete", "--reason", "r", "--expire-until", "2031-01-01"),
            "apply to --action expire",
        ),
    ],
)
def test_an_action_without_a_usable_block_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    message: str,
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, *flags)
    assert (code, out) == (1, "")
    assert message in err
    assert wire.bodies == []


@pytest.mark.parametrize(
    ("flags", "sent"),
    [
        (("--action", "delete"), {}),
        (
            ("--action", "expire", "--expire-until", "2031-01-01T00:00:00Z"),
            {"expire": {"until": "2031-01-01T00:00:00Z"}},
        ),
        (
            ("--action", "expire", "--spec", '{"ttl_seconds": 60, "on_expire": "demote"}'),
            {"expire": {"ttl_seconds": 60, "on_expire": "demote"}},
        ),
        (
            ("--action", "lock", "--spec", '{"mode": "no_delete"}'),
            {"lock": {"mode": "no_delete"}},
        ),
        (
            ("--action", "label", "--spec", '{"tags": ["ops"], "mode": "add"}'),
            {"label": {"tags": ["ops"], "mode": "add"}},
        ),
        (
            ("--action", "demote", "--spec", '{"confidence_factor": 0.5}'),
            {"demote": {"confidence_factor": 0.5}},
        ),
    ],
)
def test_each_action_sends_its_block_under_its_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    sent: dict[str, Any],
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, err = _run(capsys, "--tag", "old", "--reason", "r", *flags)
    assert (code, err) == (0, "")
    [body] = wire.bodies
    blocks = {k: v for k, v in body.items() if k in ("expire", "lock", "label", "demote")}
    assert blocks == sent and body["action"] == flags[1]


def test_an_answer_without_protected_says_the_server_does_not_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind answers no `protected` and no mark on a row. That is
    printed as not stated, never as rows that carry no mark."""
    older = {k: v for k, v in ANSWER.items() if k != "protected"}
    older["rows"] = [
        {k: v for k, v in row.items() if k not in ("pinned", "verified", "has_files")}
        for row in ANSWER["rows"]
    ]
    _wired(monkeypatch, tmp_path, _Wire(older))
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "3 match; this server does not mark protected rows",
        "  would_apply note/a",
        "  would_apply note/pinned",
        "  refused note/every\\nmark: locked no_delete: audit",
        HINT,
        "",
    ]


_DEMOTE = ("--action", "demote", "--spec", '{"confidence_factor": 0.5}', "--reason", "r")
_DEMOTED: dict[str, Any] = MemoryApplyOutput(
    action="demote",
    dry_run=True,
    target="filter",
    matched=4,
    would_apply=3,
    refused=1,
    protected={"pinned": 1, "verified": 0, "has_files": 0},
    rows=[
        {
            "memory_key": "note/a",
            "status": "would_apply",
            "version": 11,
            "confidence": 0.8,
            "confidence_after": 0.4,
        },
        {
            "memory_key": "note/pinned",
            "status": "would_apply",
            "version": 12,
            "pinned": True,
            "confidence": 1.0,
            "confidence_after": 0.5,
        },
        {
            "memory_key": "note/floor",
            "status": "would_apply",
            "version": 13,
            "confidence": 0.05,
            "confidence_after": 0.05,
        },
        {
            "memory_key": "note/locked",
            "status": "refused",
            "version": 14,
            "detail": "locked read_only: hold",
        },
    ],
).model_dump()


def test_a_demote_row_prints_its_confidence_before_and_after(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row that states both confidences prints them with two decimals, after its marks
    and before its detail; a refused row states none and prints as it does for any
    action. `--json` prints the answer as sent, and a plan row holds no confidence."""
    _wired(monkeypatch, tmp_path, _Wire(_DEMOTED))
    code, out, err = _run(capsys, "--tag", "old", *_DEMOTE)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "4 match: 1 pinned, 0 verified, 0 with file rules",
        "  would_apply note/a confidence 0.80 -> 0.40",
        "  would_apply note/pinned [pinned] confidence 1.00 -> 0.50",
        "  would_apply note/floor confidence 0.05 -> 0.05",
        "  refused note/locked: locked read_only: hold",
        HINT,
        "",
    ]
    code, out, err = _run(capsys, "--tag", "old", *_DEMOTE, "--json")
    assert (code, err) == (0, "") and json.loads(out) == _DEMOTED

    out_file = tmp_path / "plan.jsonl"
    assert _run(capsys, "--tag", "old", *_DEMOTE, "--out", str(out_file))[0] == 0
    head, *rows = [json.loads(line) for line in out_file.read_text(encoding="utf-8").splitlines()]
    assert (head["action"], head["demote"]) == ("demote", {"confidence_factor": 0.5})
    assert [row["memory_key"] for row in rows] == ["note/a", "note/pinned", "note/floor"]
    marks = {"memory_key", "version", "pinned", "verified", "has_files"}
    assert all(set(row) == marks for row in rows)


@pytest.mark.parametrize(
    "stated",
    [
        {},  # a server one release behind sends neither key
        {"confidence": None, "confidence_after": None},
        {"confidence": 0.8},
        {"confidence": "0.8", "confidence_after": "0.4"},
        {"confidence": True, "confidence_after": True},
    ],
)
def test_a_row_without_two_numbers_prints_no_confidence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    stated: dict[str, Any],
) -> None:
    """The words appear only for two numbers: a row that states no confidence, one of
    them, text or booleans prints its status and key alone."""
    reply = {
        "matched": 1,
        "protected": {"pinned": 0, "verified": 0, "has_files": 0},
        "rows": [{"memory_key": "note/a", "status": "would_apply", **stated}],
    }
    _wired(monkeypatch, tmp_path, _Wire(reply))
    code, out, err = _run(capsys, "--tag", "old", *_DEMOTE)
    assert (code, err) == (0, "")
    assert out.split("\n")[1] == "  would_apply note/a"


def test_a_refusal_is_printed_as_the_server_words_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that does not know a narrowing predicate refuses it with 422: the
    command prints the refusal with the path it names and exits 1."""
    refusal = {
        "detail": {
            "code": "VALIDATION_FAILED",
            "message": "request body failed validation",
            "errors": [
                {
                    "type": "extra_forbidden",
                    "loc": ["target", "filter", "pinned"],
                    "msg": "Extra inputs are not permitted",
                }
            ],
        }
    }
    _wired(monkeypatch, tmp_path, _Wire(refusal, status=422))
    code, out, err = _run(capsys, "--tag", "old", "--pinned", "no", *_EXPIRE)
    assert (code, out) == (1, "")
    assert err.startswith("loom memory: ")
    assert "target.filter.pinned: Extra inputs are not permitted" in err


@pytest.mark.parametrize("limit", ["0", "1001", "many"])
def test_a_limit_outside_the_ops_bounds_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], limit: str
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    with pytest.raises(SystemExit) as ei:
        _run(capsys, "--tag", "old", "--limit", limit, *_EXPIRE)
    assert ei.value.code == 2 and wire.bodies == []
    assert "--limit" in capsys.readouterr().err


@pytest.mark.parametrize("weeks", ["0", "13", "many"])
def test_user_corrections_weeks_outside_1_to_12_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], weeks: str
) -> None:
    """`loom memory user-corrections list --weeks` is checked by argparse, before any
    credential is read or call made."""
    sent: list[httpx.Request] = []
    _wired(monkeypatch, tmp_path, lambda request: sent.append(request) or httpx.Response(500))
    argv = ["memory", "user-corrections", "list", "--namespace", "team", "--weeks", weeks]
    with pytest.raises(SystemExit) as ei:
        cli.main(argv)
    assert ei.value.code == 2 and sent == []
    assert "--weeks" in capsys.readouterr().err


def test_user_corrections_prints_the_notes_after_its_text_and_json_prints_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`list`, `dismiss` and `undecline`: fails when the listing or the one-line message
    made from an answer that names a field the server did not apply and a part it could
    not read is printed without those two lines on standard error, when they change
    standard output or the exit code, or when `--json`, which prints the answer, prints
    a note."""
    answers: dict[str, dict[str, Any]] = {
        "list": {"corrections": 2, "turns": 40, "counting": True, "shown": "mine", "events": []},
        "dismiss": {"dismissed": 1},
        "undecline": {"undeclined": 0},
    }
    noted: dict[str, Any] = {}

    def wire(request: httpx.Request) -> httpx.Response:
        command = request.url.path.removeprefix("/v1/memory.user_corrections.")
        return httpx.Response(200, json={**answers[command], **noted})

    _wired(monkeypatch, tmp_path, wire)
    for command, target, exit_code in (
        ("list", [], 0),
        ("dismiss", ["package_manager"], 0),
        ("undecline", ["package_manager"], 1),
    ):
        argv = ["memory", "user-corrections", command, *target, "--namespace", "team"]
        noted.clear()
        assert cli.main(argv) == exit_code
        plain = capsys.readouterr()
        assert plain.out and plain.err == ""
        noted.update(NOTED)
        assert cli.main(argv) == exit_code
        printed = capsys.readouterr()
        assert (printed.out, printed.err) == (plain.out, NOTES)
        assert cli.main([*argv, "--json"]) == exit_code
        printed = capsys.readouterr()
        assert printed.err == "" and json.loads(printed.out) == {**answers[command], **NOTED}


def test_the_help_says_the_two_forms_with_one_example_each(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preview's dry run is a request, so `--dry-run` says it asks the server; only
    `--from` without `--apply` sends nothing."""
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "apply", "--help"])
    printed = " ".join(capsys.readouterr().out.split())
    assert ei.value.code == 0
    assert '--reason "old notes" --out plan.jsonl' in printed
    assert "loom memory apply --namespace team --from plan.jsonl --apply" in printed
    assert "ask the server which rows the target selects and write nothing" in printed
    assert "with --from, print what --apply would send and send nothing (the default)" in printed


# --- the preview form and its plan file ---

_VERSION = 1765000000000000000  # a nanosecond version, above 2^53
_HEAD: dict[str, Any] = {
    "plan": "memory.apply",
    "org": "acme",
    "namespace": "team",
    "agent": "bot",
    "user_id": "-",
    "session_id": "-",
    "action": "expire",
    "reason": "cleanup",
    "expire": {"ttl_seconds": 86400},
}
_PLAN_ROWS = [
    {"memory_key": "note/a", "version": str(_BIG)},
    {"memory_key": "note/pinned", "version": "12"},
]


def _preview_of(count: int, refused: int | None = None) -> dict[str, Any]:
    """A dry run's answer over `count` rows `note/<i>`, each at its own version, the row
    at index `refused` refused by a lock; every row carries a `value` no answer of the
    op has, which a plan must not copy."""
    rows = [
        {
            "memory_key": f"note/{i}",
            "status": "refused" if i == refused else "would_apply",
            "version": _VERSION + i,
            "detail": "locked no_delete: audit" if i == refused else "",
            "pinned": i == 1,
        }
        for i in range(count)
    ]
    answer = MemoryApplyOutput(
        action="expire", dry_run=True, target="filter", matched=count, rows=rows
    ).model_dump()
    for row in answer["rows"]:
        row["value"] = f"the text of {row['memory_key']}"
    return answer


def _plan_file(tmp_path: Path, *rows: dict[str, Any] | str, **head: Any) -> Path:
    """A plan file: the head with `head` over it (a field set to None is left out), then
    `rows`, the two usual ones unless given; a row given as text is written as it is."""
    first = {name: value for name, value in {**_HEAD, **head}.items() if value is not None}
    lines = [first, *(rows or _PLAN_ROWS)]
    text = "".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines)
    path = tmp_path / "plan.jsonl"
    path.write_bytes(text.encode("utf-8"))
    return path


def _written(rows: list[dict[str, Any]], **counts: int) -> dict[str, Any]:
    """An enforcing call's answer over `rows`."""
    return MemoryApplyOutput(
        action="expire", dry_run=False, target="rows", matched=len(rows), rows=rows, **counts
    ).model_dump()


_APPLIED = _written(
    [
        {"memory_key": "note/a", "status": "applied", "version": _BIG + 5},
        {"memory_key": "note/pinned", "status": "noop", "version": 12, "pinned": True},
    ],
    applied=1,
    noop=1,
)


def test_a_preview_writes_the_rows_that_would_apply_with_their_versions_as_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Five rows, one refused by a lock: the file holds the head with the action's block
    and the four rows that would apply, in the answer's order, each with its version as
    decimal text and its marks. The refused row, a version as a number, a memory's text,
    a head without the block or a head without the id drawn for this preview fails."""
    _wired(monkeypatch, tmp_path, _Wire(_preview_of(5, refused=2)))
    out_file = tmp_path / "plan.jsonl"
    out_file.write_text("an older plan\n", encoding="utf-8")
    code, out, err = _run(
        capsys, "--tag", "old", "--user-id", "u1", *_EXPIRE, "--out", str(out_file)
    )
    assert (code, err) == (0, "")
    lines = [json.loads(line) for line in out_file.read_bytes().decode("utf-8").splitlines()]
    assert re.fullmatch(r"[0-9a-f]{32}", lines[0].get("preview_id", ""))
    assert lines == [
        {**_HEAD, "preview_id": lines[0]["preview_id"], "user_id": "u1"},
        *(
            {
                "memory_key": f"note/{i}",
                "version": str(_VERSION + i),
                "pinned": i == 1,
                "verified": False,
                "has_files": False,
            }
            for i in (0, 1, 3, 4)
        ),
    ]
    assert "the text of" not in out_file.read_text(encoding="utf-8")
    assert out.split("\n")[-4:] == [
        "  would_apply note/4",
        f"wrote 4 rows to {out_file}",
        "dry run: nothing was written; apply this plan with `loom memory apply "
        f"--namespace team --from {out_file} --apply --org acme`",
        "",
    ]
    assert "  refused note/2: locked no_delete: audit" in out


def test_the_apply_command_of_a_preview_carries_the_session_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command a preview with `--out` prints leaves out the `--org` and
    `--server` the preview was read with: copied, it applies the plan on the server and
    org of the default session. Fails too when a plan file whose path holds a space
    reaches the next run as two words, or when a preview given neither option prints
    one."""
    _wired(monkeypatch, tmp_path, _Wire(_preview_of(5, refused=2)))
    folder = tmp_path / "my plans"
    folder.mkdir()
    out_file = folder / "plan.jsonl"
    flags = ("--out", str(out_file), "--server", "https://loom.example")
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE, *flags)
    assert code == 0
    again = parsed(out.split("`")[1])
    assert (again.memory_command, again.namespace, again.plan) == ("apply", "team", str(out_file))
    assert again.dry_run is False
    assert (again.org, again.server, again.profile) == ("acme", "https://loom.example", None)
    # A run given no session option, with a plan file whose path is one plain word.
    plain = tmp_path / "plan.jsonl"
    preview = ["memory", "apply", "--namespace", "team", "--agent", "bot", "--tag", "old"]
    assert cli.main([*preview, *_EXPIRE, "--out", str(plain)]) == 0
    assert capsys.readouterr().out.split("`")[1] == (
        f"loom memory apply --namespace team --from {plain} --apply"
    )


def test_a_delete_plan_has_no_block_in_its_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(_preview_of(1)))
    out_file = tmp_path / "plan.jsonl"
    flags = ("--key", "note/0", "--action", "delete", "--reason", "cleanup")
    assert _run(capsys, *flags, "--out", str(out_file))[0] == 0
    head = json.loads(out_file.read_text(encoding="utf-8").split("\n")[0])
    del head["preview_id"]
    assert head == {k: v for k, v in {**_HEAD, "action": "delete"}.items() if k != "expire"}


def test_a_preview_is_always_a_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    assert _run(capsys, "--tag", "old", *_EXPIRE)[0] == 0
    assert _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(tmp_path / "plan.jsonl"))[0] == 0
    assert _run(capsys, "--tag", "old", *_EXPIRE, "--dry-run")[0] == 0
    assert [body["dry_run"] for body in wire.bodies] == [True, True, True]


def test_apply_without_from_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    out_file = tmp_path / "plan.jsonl"
    for more in ((), ("--out", str(out_file))):
        code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--apply", *more)
        assert (code, out) == (1, "")
        assert "--apply sends a plan file: preview with --out <file>, then run --from" in err
    assert wire.bodies == [] and not out_file.exists()


def test_key_and_query_targets_are_sent_as_keys_and_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    assert _run(capsys, "--key", "note/a", "--key", "note/b", *_EXPIRE)[0] == 0
    assert _run(capsys, "--query", "stale notes", "--min-score", "0.6", *_EXPIRE)[0] == 0
    assert _run(capsys, "--query", "stale notes", "--limit", "7", *_EXPIRE)[0] == 0
    by_keys, scored, plain = wire.bodies
    assert by_keys["target"] == {"keys": ["note/a", "note/b"]} and "limit" not in by_keys
    assert scored["target"] == {"search": {"query": "stale notes", "min_score": 0.6}}
    assert (scored["limit"], plain["limit"]) == (100, 7)
    assert plain["target"] == {"search": {"query": "stale notes"}}


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ((), "name one target: --key, the filter flags, or --query"),
        (("--pinned", "no"), "name one target: --key, the filter flags, or --query"),
        (("--key", "k", "--tag", "old"), "name one target"),
        (("--key", "k", "--pinned", "no"), "name one target"),
        (("--key", "k", "--query", "q"), "name one target"),
        (("--query", "q", "--source-trace", "import:7"), "name one target"),
        (("--tag", "old", "--min-score", "0.5"), "--min-score applies to --query"),
        (("--key", "k", "--limit", "5"), "--limit applies to the filter flags and --query"),
        (
            tuple(part for i in range(501) for part in ("--key", f"k{i}")),
            "--key names at most 500 memories",
        ),
    ],
)
def test_two_kinds_of_target_are_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    message: str,
) -> None:
    """No target, two kinds, a narrowing flag with no selecting flag, and a flag of
    another kind of target send nothing."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, *flags, *_EXPIRE)
    assert (code, out) == (1, "")
    assert message in err and wire.bodies == []


@pytest.mark.parametrize("flag", ["--agent", "--action", "--reason"])
def test_a_preview_without_agent_action_or_reason_is_refused_with_the_flags_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    given = {"--agent": "bot", "--action": "delete", "--reason": "cleanup"}
    flags = [part for name, value in given.items() if name != flag for part in (name, value)]
    code, out, err = _cli(capsys, "--tag", "old", *flags)
    assert (code, out) == (1, "")
    assert f"a preview needs {flag}" in err and wire.bodies == []


def test_a_preview_without_versions_writes_no_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind answers a dry run with no `version_text`: `--out`
    says so, exits 1 and leaves no file; without `--out` the preview is printed."""
    versionless = {
        **ANSWER,
        "rows": [
            {name: value for name, value in row.items() if name != "version_text"}
            for row in ANSWER["rows"]
        ],
    }
    _wired(monkeypatch, tmp_path, _Wire(versionless))
    out_file = tmp_path / "plan.jsonl"
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(out_file))
    assert (code, out) == (1, "")
    assert "this server's preview carries no versions: a plan cannot be written" in err
    assert not out_file.exists()
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE)
    assert code == 0 and out.split("\n")[-2] == HINT


def test_json_prints_the_answer_alone_and_out_still_writes_the_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    out_file = tmp_path / "plan.jsonl"
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--json", "--out", str(out_file))
    assert (code, err) == (0, "") and json.loads(out) == ANSWER
    assert len(out_file.read_text(encoding="utf-8").splitlines()) == 3
    code, out, err = _cli(capsys, "--from", str(out_file), "--apply", "--json")
    assert (code, err) == (0, "") and json.loads(out) == _APPLIED


# --- the apply form ---


def test_from_without_apply_prints_what_would_be_sent_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    # The file's text is its writer's: a line break in it stays on its line.
    plan = _plan_file(
        tmp_path,
        {"memory_key": "note/a\nb", "version": str(_BIG), "pinned": True},
        _PLAN_ROWS[1],
        reason="clean\tup",
        user_id="u1",
    )
    for more in ((), ("--dry-run",)):
        code, out, err = _cli(capsys, "--from", str(plan), *more)
        assert (code, err) == (0, "")
        assert out.split("\n") == [
            "would send: expire of 2 rows in acme/team as agent bot (user u1, session -); "
            "reason: clean\\tup",
            f"  note/a\\nb @ {_BIG}",
            "  note/pinned @ 12",
            APPLY_HINT,
            "",
        ]
    assert wire.bodies == []


def test_from_with_json_and_no_apply_prints_the_request_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Standard output holds the request `--apply` would send, as JSON alone; the hint
    that nothing was sent goes to standard error."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    code, out, err = _cli(capsys, "--from", str(_plan_file(tmp_path)), "--json")
    assert code == 0
    request = json.loads(out)
    assert request["target"] == {"rows": _PLAN_ROWS} and request["dry_run"] is False
    assert err == APPLY_HINT + "\n"
    assert wire.bodies == []


def test_apply_sends_the_rows_of_the_plan_file_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One enforcing call: the head's identity, action, block and reason over the file's
    rows at their versions. A filter, a `limit`, a row not in the file, a mark or
    another identity than the head's in the body fails."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(
        tmp_path,
        {**_PLAN_ROWS[0], "pinned": False, "verified": True, "has_files": False},
        _PLAN_ROWS[1],
        agent="other-bot",
        user_id="u1",
        session_id="s1",
    )
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, err) == (0, "")
    assert wire.bodies == [
        {
            "org": "acme",
            "namespace": "team",
            "agent": "other-bot",
            "user_id": "u1",
            "session_id": "s1",
            "run_id": "-",
            "target": {"rows": _PLAN_ROWS},
            "action": "expire",
            "expire": {"ttl_seconds": 86400},
            "reason": "cleanup",
            "dry_run": False,
        }
    ]
    assert out.split("\n") == [
        "  applied note/a",
        "  noop note/pinned [pinned]",
        "applied 1, refused 0, unchanged 1, failed 0",
        "",
    ]


def test_an_applied_plan_prints_each_demoted_rows_confidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A demote plan applied: a written row prints the confidence it had and the one
    written, a row left unchanged the same value twice."""
    written = _written(
        [
            {
                "memory_key": "note/a",
                "status": "applied",
                "version": _BIG + 5,
                "confidence": 0.8,
                "confidence_after": 0.4,
            },
            {
                "memory_key": "note/pinned",
                "status": "noop",
                "version": 12,
                "pinned": True,
                "confidence": 0.05,
                "confidence_after": 0.05,
            },
        ],
        applied=1,
        noop=1,
    )
    wire = _wired(monkeypatch, tmp_path, _Wire(_DEMOTED, write={**written, "action": "demote"}))
    plan = _plan_file(tmp_path, action="demote", expire=None, demote={"confidence_factor": 0.5})
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "  applied note/a confidence 0.80 -> 0.40",
        "  noop note/pinned [pinned] confidence 0.05 -> 0.05",
        "applied 1, refused 0, unchanged 1, failed 0",
        "",
    ]
    [body] = wire.bodies
    assert (body["action"], body["demote"]) == ("demote", {"confidence_factor": 0.5})


def test_from_dash_reads_the_plan_from_standard_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    data = _plan_file(tmp_path).read_bytes()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    code, _, err = _cli(capsys, "--from", "-", "--apply")
    assert (code, err) == (0, "")
    assert wire.bodies[0]["target"] == {"rows": _PLAN_ROWS}
    assert wire.keys == [f"plan-{hashlib.sha256(data).hexdigest()}"]


@pytest.mark.parametrize(
    "flags",
    [
        ("--agent", "bot"),
        ("--action", "expire"),
        ("--reason", "cleanup"),
        ("--expire-ttl-seconds", "60"),
        ("--expire-until", "2031-01-01"),
        ("--spec", "{}"),
        ("--user-id", "u1"),
        ("--session-id", "s1"),
        ("--key", "note/a"),
        ("--query", "notes"),
        ("--min-score", "0.5"),
        ("--tag", "old"),
        ("--any-tag", "old"),
        ("--type", "semantic"),
        ("--key-prefix", "note/"),
        ("--created-before", "2030-01-01"),
        ("--created-after", "2029-01-01"),
        ("--confidence-lte", "0.4"),
        ("--source-trace", "import:7"),
        ("--pinned", "no"),
        ("--verified", "no"),
        ("--has-files", "yes"),
        ("--limit", "100"),
        ("--out", "other.jsonl"),
    ],
)
def test_a_flag_beside_from_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, str],
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path)
    for more in ((), ("--apply",)):
        code, out, err = _cli(capsys, "--from", str(plan), *flags, *more)
        assert (code, out) == (1, "")
        assert (
            "--from takes the action, the identity, the reason and the rows from the file: "
            "name no other" in err
        )
    assert wire.bodies == []


@pytest.mark.parametrize(
    ("head", "org", "message"),
    [
        ({"namespace": "other"}, ("--org", "acme"), "this plan is for acme/other, not acme/team"),
        ({"org": "globex"}, ("--org", "acme"), "this plan is for globex/team, not acme/team"),
        # With no --org the org is the token's; the test's token names none, which the
        # command reads as `dev`.
        ({}, (), "this plan is for acme/team, not dev/team"),
    ],
)
def test_a_plan_file_of_another_namespace_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: dict[str, str],
    org: tuple[str, ...],
    message: str,
) -> None:
    """A plan of another namespace, of another org than `--org`, and of another org than
    the token's send nothing, with rows or without."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path, **head)
    for more in ((), ("--apply",)):
        code = cli.main(
            ["memory", "apply", "--namespace", "team", *org, "--from", str(plan), *more]
        )
        printed = capsys.readouterr()
        assert (code, printed.out) == (1, "")
        assert message in printed.err
    assert wire.bodies == []


def test_the_tokens_org_applies_a_plan_of_that_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path, org="dev")
    code = cli.main(["memory", "apply", "--namespace", "team", "--from", str(plan), "--apply"])
    assert code == 0 and wire.bodies[0]["org"] == "dev"


_ROW = json.dumps(_PLAN_ROWS[0])


@pytest.mark.parametrize(
    ("head", "rows", "message"),
    [
        ({}, ("not json",), "line 2: not a JSON object"),
        ({}, ('["note/a", "12"]',), "line 2: not a JSON object"),
        (
            {"plan": "memory.clear"},
            (),
            'line 1: not a plan\'s head: it has no "plan": "memory.apply"',
        ),
        ({"plan": None}, (), "line 1: not a plan's head"),
        ({"org": None}, (), "line 1: the head has no `org`"),
        ({"namespace": None}, (), "line 1: the head has no `namespace`"),
        ({"agent": ""}, (), "line 1: the head has no `agent`"),
        ({"action": None}, (), "line 1: the head has no `action`"),
        ({"reason": None}, (), "line 1: the head has no `reason`"),
        ({"user_id": 7}, (), "line 1: the head's `user_id` is not text"),
        ({"action": "purge"}, (), "line 1: the head's action is not one of delete, expire"),
        ({"expire": None}, (), "line 1: the head has no `expire` block"),
        ({"action": "lock"}, (), "line 1: the head has no `lock` block"),
        ({}, ('{"version": "12"}',), "line 2: a row needs a `memory_key` as text"),
        ({}, ('{"memory_key": 7, "version": "12"}',), "line 2: a row needs a `memory_key`"),
        ({}, (_ROW, '{"memory_key": "b"}'), "line 3: a row's `version` is decimal digits"),
        ({}, ('{"memory_key": "b", "version": 12}',), "line 2: a row's `version` is decimal"),
        ({}, ('{"memory_key": "b", "version": "1e3"}',), "line 2: a row's `version` is decimal"),
        ({}, ('{"memory_key": "b", "version": "-1"}',), "line 2: a row's `version` is decimal"),
        ({}, (_ROW, "", _ROW), "line 4: its key is on an earlier line"),
        (
            {},
            tuple(json.dumps({"memory_key": f"k{i}", "version": "1"}) for i in range(1001)),
            "holds 1001 rows: a plan holds at most 1000",
        ),
    ],
)
def test_a_malformed_or_oversized_plan_file_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: dict[str, Any],
    rows: tuple[str, ...],
    message: str,
) -> None:
    """Each way a file is not a plan, and 1,001 rows: the refusal names the file and,
    where one is at fault, its line, with `--apply` and without, and nothing is sent."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path, *(rows or (_ROW,)), **head)
    for more in ((), ("--apply",)):
        code, out, err = _cli(capsys, "--from", str(plan), *more)
        assert (code, out) == (1, "")
        assert str(plan) in err and message in err
    assert wire.bodies == []


def test_a_file_that_is_not_a_plan_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty file, bytes that are not UTF-8 and a file that does not exist."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = tmp_path / "plan.jsonl"
    for data, message in ((b"\n\n", "has no head line"), (b"\xff\xfe{", "is not UTF-8 text")):
        plan.write_bytes(data)
        code, out, err = _cli(capsys, "--from", str(plan), "--apply")
        assert (code, out) == (1, "")
        assert f"{plan} {message}" in err
    code, out, err = _cli(capsys, "--from", str(tmp_path / "absent.jsonl"), "--apply")
    assert (code, out) == (1, "") and "absent.jsonl" in err
    assert wire.bodies == []


def test_an_empty_plan_sends_nothing_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A preview with no row to change writes a plan of its head alone, and applying it
    sends nothing."""
    wire = _wired(monkeypatch, tmp_path, _Wire(_preview_of(1, refused=0), write=_APPLIED))
    plan = tmp_path / "plan.jsonl"
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(plan))
    assert code == 0 and f"wrote 0 rows to {plan}" in out
    for more in ((), ("--apply",)):
        code, out, err = _cli(capsys, "--from", str(plan), *more)
        assert (code, out, err) == (0, "the plan holds no row: nothing to send\n", "")
        # With --json, standard output holds JSON or nothing.
        code, out, err = _cli(capsys, "--from", str(plan), "--json", *more)
        assert (code, out, err) == (0, "", "the plan holds no row: nothing to send\n")
    assert [body["dry_run"] for body in wire.bodies] == [True]


@pytest.mark.parametrize(
    ("status", "detail", "counts", "code"),
    [
        ("refused", "PRECONDITION_FAILED: the row changed since the preview", {"refused": 1}, 1),
        ("refused", "NOT_FOUND: no live row", {"refused": 1}, 1),
        ("failed", "TimeoutError: see the server log", {"failed": 1}, 1),
        ("noop", "", {"noop": 1}, 0),
    ],
)
def test_the_exit_code_is_non_zero_when_a_row_was_refused_or_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
    detail: str,
    counts: dict[str, int],
    code: int,
) -> None:
    """One row applied and one refused, failed or unchanged: each is printed with its
    status and why, and only an answer of applied and unchanged rows exits 0."""
    rows = [
        {"memory_key": "note/a", "status": "applied", "version": _BIG + 5},
        {"memory_key": "note/pinned", "status": status, "version": 12, "detail": detail},
    ]
    _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_written(rows, applied=1, **counts)))
    got, out, err = _cli(capsys, "--from", str(_plan_file(tmp_path)), "--apply")
    assert (got, err) == (code, "")
    count = {"refused": 0, "noop": 0, "failed": 0, **counts}
    assert out.split("\n") == [
        "  applied note/a",
        f"  {status} note/pinned" + (f": {detail}" if detail else ""),
        f"applied 1, refused {count['refused']}, unchanged {count['noop']}, "
        f"failed {count['failed']}",
        "",
    ]


def test_a_refused_call_is_printed_as_the_server_words_it_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind refuses `target.rows`."""
    refusal = {
        "detail": {
            "code": "VALIDATION_FAILED",
            "message": "request body failed validation",
            "errors": [
                {
                    "type": "extra_forbidden",
                    "loc": ["target", "rows"],
                    "msg": "Extra inputs are not permitted",
                }
            ],
        }
    }
    _wired(monkeypatch, tmp_path, _Wire(refusal, status=422))
    code, out, err = _cli(capsys, "--from", str(_plan_file(tmp_path)), "--apply")
    assert (code, out) == (1, "")
    assert "target.rows: Extra inputs are not permitted" in err


def test_the_same_file_sends_the_same_idempotency_key_and_an_edited_file_another(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path)
    data = plan.read_bytes()
    for _ in range(2):
        assert _cli(capsys, "--from", str(plan), "--apply")[0] == 0
    # One row's line deleted: another file, so another request.
    plan.write_bytes(b"".join(data.splitlines(keepends=True)[:2]))
    assert _cli(capsys, "--from", str(plan), "--apply")[0] == 0
    first, second, edited = wire.keys
    assert first == second == f"plan-{hashlib.sha256(data).hexdigest()}"
    assert edited == f"plan-{hashlib.sha256(plan.read_bytes()).hexdigest()}" != first
    assert wire.bodies[0] == wire.bodies[1]
    assert wire.bodies[2]["target"] == {"rows": _PLAN_ROWS[:1]}


def test_two_previews_of_the_same_rows_send_two_idempotency_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A plan whose rows all failed is applied again from a new preview: the second
    preview of the same answer is another file, so its apply is another request and not
    the stored answer of the first. One file applied twice is one request."""
    rows = [{"memory_key": "note/0", "status": "failed", "detail": "TimeoutError: see the log"}]
    wire = _wired(monkeypatch, tmp_path, _Wire(_preview_of(1), write=_written(rows, failed=1)))
    plans = [tmp_path / "first.jsonl", tmp_path / "second.jsonl"]
    for plan in plans:
        assert _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(plan))[0] == 0
        assert _cli(capsys, "--from", str(plan), "--apply")[0] == 1
    assert _cli(capsys, "--from", str(plans[1]), "--apply")[0] == 1
    # In the order sent: a preview and its apply, twice, then the second file again.
    assert [body["dry_run"] for body in wire.bodies] == [True, False, True, False, False]
    first, second, again = wire.keys[1], wire.keys[3], wire.keys[4]
    assert first != second == again
    assert [key.startswith("plan-") for key in (first, second)] == [True, True]
    assert wire.bodies[1] == wire.bodies[3] == wire.bodies[4]


def test_a_connection_lost_during_the_apply_exits_non_zero_and_a_rerun_finishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every send of the first run fails before an answer: the run exits 1 and says to
    run the same command again. The rerun sends the same key and body and prints each
    row's status."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path)
    wire.lost = True
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, out) == (1, "")
    assert (
        "the call did not answer; run the same command again: it sends the same request, "
        "and rows already changed are reported, not changed twice" in err
    )
    lost = len(wire.bodies)
    assert lost >= 1
    wire.lost = False
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, err) == (0, "")
    assert len(wire.bodies) == lost + 1
    assert set(wire.keys) == {f"plan-{hashlib.sha256(plan.read_bytes()).hexdigest()}"}
    assert all(body == wire.bodies[-1] for body in wire.bodies)
    assert out.split("\n")[:2] == ["  applied note/a", "  noop note/pinned [pinned]"]


def test_a_plan_of_a_thousand_rows_round_trips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """1,000 rows written by a preview and sent back from its file: a row lost or
    reordered, or a version off by one digit, fails."""
    rows = [{"memory_key": f"note/{i}", "version": str(_VERSION + i)} for i in range(1000)]
    done = _written([{**row, "status": "applied"} for row in rows], applied=1000)
    wire = _wired(monkeypatch, tmp_path, _Wire(_preview_of(1000), write=done))
    plan = tmp_path / "plan.jsonl"
    code, out, _ = _run(capsys, "--tag", "old", "--limit", "1000", *_EXPIRE, "--out", str(plan))
    assert code == 0 and f"wrote 1000 rows to {plan}" in out
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, err) == (0, "")
    preview, sent = wire.bodies
    assert preview["dry_run"] is True and sent["dry_run"] is False
    assert sent["target"] == {"rows": rows}
    assert out.split("\n")[-2] == "applied 1000, refused 0, unchanged 0, failed 0"


# --- `loom memory consolidate`: a preview to a file, and the clusters chosen by hash ---
#
# These tests fail when a preview is sent without `dry_run: true`, the file differs from
# the answer or is readable by another user, a cluster that was not named or a member's
# text is sent, anything is sent with no `--only`, a file or a hash that cannot be applied
# sends a request, a cluster not reached is not sent again, and a cluster left unmerged
# exits 0.


def test_apply_prints_the_notes_after_its_lines_and_json_prints_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the preview or the apply of a plan prints an answer that names a field
    the server did not apply and a part it could not read without those two lines on
    standard error, when the notes change standard output, or when `--json`, which
    prints the answer, prints a note."""
    plan = str(_plan_file(tmp_path))
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    for run, args in ((_run, ("--tag", "old", *_EXPIRE)), (_cli, ("--from", plan, "--apply"))):
        wire.reply, wire.write = ANSWER, _APPLIED
        code, plain, err = run(capsys, *args)
        assert err == ""
        wire.reply, wire.write = {**ANSWER, **NOTED}, {**_APPLIED, **NOTED}
        assert run(capsys, *args) == (code, plain, NOTES)
        code, out, err = run(capsys, *args, "--json")
        assert err == "" and {name: json.loads(out)[name] for name in NOTED} == NOTED


def test_a_dry_run_of_a_plan_file_prints_no_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--from FILE` without `--apply` sends nothing, so it holds no answer: a note
    printed there would be of a call that was not made."""
    wire = _wired(monkeypatch, tmp_path, _Wire({**ANSWER, **NOTED}))
    code, _, err = _cli(capsys, "--from", str(_plan_file(tmp_path)))
    assert (code, wire.bodies) == (0, []) and "not applied by the server" not in err


_CLAIM_HELD = "another merge of these memories is being applied; retry shortly"


def _hash(i: int) -> str:
    return f"{i:064x}"


def _cluster(i: int) -> dict[str, Any]:
    """Cluster `i` of a preview: two memories `city/<i>/<m>` merged into `city/<i>`."""
    keys = [f"city/{i}/{m}" for m in range(2)]
    return MemoryConsolidateResult(
        canonical_key=f"city/{i}",
        canonical_value=f"Lives in city {i}.",
        merged_keys=keys,
        cluster_size=2,
        cluster_hash=_hash(i),
        members=[
            ConsolidateMember(
                memory_key=key,
                memory_id=f"id-{i}-{m}",
                content_sha256=f"{m + 1:064x}",
                value=f"the text of {key}",
            )
            for m, key in enumerate(keys)
        ],
    ).model_dump()


def _previewed(count: int, **counts: int) -> dict[str, Any]:
    """A dry run's answer with clusters 1 to `count`."""
    return MemoryConsolidateOutput(
        consolidated=[_cluster(i) for i in range(1, count + 1)],
        examined=40,
        **{"clusters_found": count, **counts},
    ).model_dump()


def _result(sent: dict[str, Any], status: str = "applied", reason: str = "") -> dict[str, Any]:
    """The answer to one cluster sent: applied with every member retired unless told."""
    done = status in ("applied", "already_applied")
    return ConsolidateApplyResult(
        cluster_hash=sent["cluster_hash"],
        status=status,
        reason=reason,
        canonical_key=sent["canonical_key"] if done else "",
        retired_keys=[m["memory_key"] for m in sent["members"]] if status == "applied" else [],
    ).model_dump()


def _claim_held() -> httpx.Response:
    """The 503 of an apply while another one holds the identity's claim."""
    detail = {"code": "OVERLOADED", "message": _CLAIM_HELD, "retry_after_s": 5}
    return httpx.Response(503, headers={"Retry-After": "5"}, json={"detail": detail})


class _Merges:
    """A server that answers `memory.consolidate` with `preview` and each
    `memory.consolidate_apply` with what `apply` makes of the clusters sent, and keeps
    each call's op, body and read timeout; every body is one its op's input model
    accepts."""

    def __init__(self, preview: Any = None, apply: Any = None) -> None:
        self.preview = preview
        self.apply = apply or (lambda clusters: [_result(c) for c in clusters])
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.timeouts: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        if op == "memory.consolidate":
            MemoryConsolidateInput.model_validate(body)
        else:
            assert op == "memory.consolidate_apply"
            MemoryConsolidateApplyInput.model_validate(body)
        self.calls.append((op, body))
        self.timeouts.append(request.extensions["timeout"]["read"])
        if op == "memory.consolidate":
            return httpx.Response(200, json=self.preview)
        answer = self.apply(body["clusters"])
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json={"clusters": answer})

    @property
    def sent(self) -> list[list[str]]:
        """The hashes of each apply sent, in order."""
        return [
            [c["cluster_hash"] for c in body["clusters"]]
            for op, body in self.calls
            if op == "memory.consolidate_apply"
        ]


def _merge(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """`loom memory consolidate` for the agent `bot` on `acme/team`."""
    argv = ["memory", "consolidate", "--namespace", "team", "--org", "acme", "--agent", "bot"]
    code = cli.main([*argv, *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _file(tmp_path: Path, answer: Any) -> str:
    """A cluster file that holds `answer`; text is written as it is."""
    path = tmp_path / "clusters.json"
    path.write_text(answer if isinstance(answer, str) else json.dumps(answer), encoding="utf-8")
    return str(path)


def _only(*numbers: int) -> list[str]:
    return [part for i in numbers for part in ("--only", _hash(i))]


def test_the_help_line_names_both_sub_commands() -> None:
    assert "apply a plan file" in SDK_COMMANDS["memory"]
    assert "merge the clusters named by hash" in SDK_COMMANDS["memory"]


def test_consolidate_out_sends_a_dry_run_and_writes_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One dry run with the identity and the op's defaults, under the long bound. The
    file holds the answer as it was sent and is its owner's alone, also when a file of
    that name was readable by everyone."""
    answer = _previewed(2)
    wire = _wired(monkeypatch, tmp_path, _Merges(answer))
    out_file = tmp_path / "clusters.json"
    out_file.write_text("an older preview", encoding="utf-8")
    out_file.chmod(0o644)
    code, _, _ = _merge(capsys, "--user-id", "u1", "--out", str(out_file))
    assert code == 0
    assert wire.calls == [
        (
            "memory.consolidate",
            {
                "org": "acme",
                "namespace": "team",
                "agent": "bot",
                "user_id": "u1",
                "session_id": "-",
                "run_id": "-",
                "dry_run": True,
            },
        )
    ]
    assert wire.timeouts == [600]
    assert json.loads(out_file.read_text(encoding="utf-8")) == answer
    assert out_file.stat().st_mode & 0o777 == 0o600


_PREVIEW_OPTIONS = (
    ("--limit", "500"),
    ("--min-age-seconds", "0"),
    ("--similarity-threshold", "0.9"),
)


def test_consolidate_out_sends_the_preview_options_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each option is sent under its own field beside the dry run, a 0 included: an age
    of 0 seconds is a value, not a flag left out."""
    wire = _wired(monkeypatch, tmp_path, _Merges(_previewed(1)))
    options = [word for option in _PREVIEW_OPTIONS for word in option]
    code, _, _ = _merge(capsys, "--out", str(tmp_path / "clusters.json"), *options)
    assert code == 0
    assert wire.calls == [
        (
            "memory.consolidate",
            {
                "org": "acme",
                "namespace": "team",
                "agent": "bot",
                "user_id": "-",
                "session_id": "-",
                "run_id": "-",
                "dry_run": True,
                "limit": 500,
                "min_age_seconds": 0,
                "similarity_threshold": 0.9,
            },
        )
    ]


@pytest.mark.parametrize("option", _PREVIEW_OPTIONS)
def test_the_preview_options_are_refused_beside_apply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    option: tuple[str, str],
) -> None:
    """An apply writes each cluster as previewed, so an option of the preview beside it
    is refused, not dropped: before the file is read and before any request."""
    wire = _wired(monkeypatch, tmp_path, _Merges(_previewed(1)))
    refusal = (
        "loom memory: --limit, --min-age-seconds and --similarity-threshold are flags of the "
        "preview: use them with --out\n"
    )
    for path in (_file(tmp_path, _previewed(1)), str(tmp_path / "absent.json")):
        code, out, err = _merge(capsys, "--apply", path, *option, *_only(1))
        assert (code, out, err) == (1, "", refusal)
    assert wire.calls == []


@pytest.mark.parametrize(
    "option",
    [
        ("--similarity-threshold", "1.5"),
        ("--similarity-threshold", "nan"),
        ("--limit", "many"),
        ("--min-age-seconds", "1.5"),
    ],
)
def test_a_preview_option_that_is_no_number_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    option: tuple[str, str],
) -> None:
    """A value that cannot be sent as the field's type is refused by the parser. A whole
    number outside the operation's bounds is the server's to refuse."""
    wire = _wired(monkeypatch, tmp_path, _Merges(_previewed(1)))
    with pytest.raises(SystemExit) as ei:
        _merge(capsys, "--out", str(tmp_path / "clusters.json"), *option)
    assert ei.value.code == 2 and wire.calls == []
    assert f"argument {option[0]}: " in capsys.readouterr().err


def test_consolidate_out_says_what_the_preview_costs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Merges(_previewed(1)))
    code, out, err = _merge(capsys, "--out", str(tmp_path / "clusters.json"))
    assert code == 0
    assert err == (
        "Previewing: one model call for each cluster of near-duplicates found. "
        "Nothing is written to memory.\n"
    )
    assert "Previewing" not in out


@pytest.mark.parametrize(
    ("counts", "totals"),
    [
        ({}, "2 clusters previewed from 40 memories; 0 could not be merged"),
        (
            {"clusters_found": 5, "clusters_failed": 3, "clusters_refused_lossy": 1},
            "2 clusters previewed from 40 memories; 3 could not be merged "
            "(1 because the merge lost a detail)",
        ),
        (
            {"clusters_found": 3, "clusters_checks_required": 1},
            "2 clusters previewed from 40 memories; 0 could not be merged; 1 left alone "
            "because a required regression suite covers a key",
        ),
    ],
)
def test_consolidate_out_prints_one_line_for_each_cluster_and_the_totals(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    counts: dict[str, int],
    totals: str,
) -> None:
    answer = _previewed(2, **counts)
    # A key is its writer's text: a line break in it stays on the cluster's line.
    answer["consolidated"][1]["canonical_key"] = "city/2\nb"
    _wired(monkeypatch, tmp_path, _Merges(answer))
    code, out, _ = _merge(capsys, "--out", str(tmp_path / "clusters.json"))
    assert code == 0
    assert out.split("\n") == [
        f"{_hash(1)}  2 memories -> city/1",
        f"{_hash(2)}  2 memories -> city/2\\nb",
        totals,
        "",
    ]


def test_a_preview_with_no_cluster_says_so_and_still_writes_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No cluster found reads as no near-duplicates; clusters found that could not be
    merged are counted, not read as none."""
    out_file = tmp_path / "clusters.json"
    wire = _wired(monkeypatch, tmp_path, _Merges(_previewed(0)))
    code, out, _ = _merge(capsys, "--out", str(out_file))
    assert (code, out) == (0, "No near-duplicates among 40 memories.\n")
    assert json.loads(out_file.read_text(encoding="utf-8")) == _previewed(0)
    wire.preview = _previewed(0, clusters_found=2, clusters_failed=2)
    code, out, _ = _merge(capsys, "--out", str(out_file))
    assert (code, out) == (0, "0 clusters previewed from 40 memories; 2 could not be merged\n")


def test_a_preview_without_hashes_says_nothing_can_be_applied_from_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind answers clusters with no `cluster_hash`: the file is
    written, and the command says it cannot be applied and exits 1."""
    older = _previewed(2)
    for cluster in older["consolidated"]:
        del cluster["cluster_hash"], cluster["members"]
    _wired(monkeypatch, tmp_path, _Merges(older))
    out_file = tmp_path / "clusters.json"
    code, out, err = _merge(capsys, "--out", str(out_file))
    assert (code, out) == (1, "")
    assert "This server's preview carries no hashes, so nothing can be applied from it" in err
    assert json.loads(out_file.read_text(encoding="utf-8")) == older


def test_apply_only_sends_the_chosen_clusters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One call, one attempt, under a 120 s bound: the identity and the two clusters
    named, in the order named, each with its hash, key, text and members by key, id and
    content hash. A cluster not named, a member's text or a hash sent twice fails."""
    wire = _wired(monkeypatch, tmp_path, _Merges())
    preview = _previewed(3)
    code, out, err = _merge(
        capsys, "--user-id", "u1", "--apply", _file(tmp_path, preview), *_only(3, 1, 3)
    )
    assert (code, err) == (0, "")
    third, first = preview["consolidated"][2], preview["consolidated"][0]
    assert wire.calls == [
        (
            "memory.consolidate_apply",
            {
                "org": "acme",
                "namespace": "team",
                "agent": "bot",
                "user_id": "u1",
                "session_id": "-",
                "run_id": "-",
                "clusters": [
                    {
                        "cluster_hash": c["cluster_hash"],
                        "canonical_key": c["canonical_key"],
                        "canonical_value": c["canonical_value"],
                        "members": [
                            {k: m[k] for k in ("memory_key", "memory_id", "content_sha256")}
                            for m in c["members"]
                        ],
                    }
                    for c in (third, first)
                ],
            },
        )
    ]
    assert wire.timeouts == [120]
    assert "the text of" not in json.dumps(wire.calls)
    assert out.split("\n") == [
        f"applied: {_hash(3)} -> city/3, 2 retired",
        f"applied: {_hash(1)} -> city/1, 2 retired",
        "applied 2, already applied 0, skipped 0, failed 0",
        "",
    ]


def test_apply_without_only_lists_the_hashes_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Merges())
    code, out, err = _merge(capsys, "--apply", _file(tmp_path, _previewed(2)))
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"{_hash(1)}  2 memories -> city/1",
        f"{_hash(2)}  2 memories -> city/2",
        "Nothing was sent; name the clusters to merge with --only <hash>",
        "",
    ]
    assert wire.calls == []


def test_a_hash_the_file_does_not_hold_is_refused_before_sending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hash of another preview, and a prefix of one the file holds: named, not sent."""
    wire = _wired(monkeypatch, tmp_path, _Merges())
    path = _file(tmp_path, _previewed(2))
    for unknown in (_hash(9), _hash(1)[:12]):
        code, out, err = _merge(capsys, "--apply", path, *_only(1), "--only", unknown)
        assert (code, out) == (1, "")
        assert f"{path} holds no cluster {unknown}" in err
    assert wire.calls == []


def test_out_and_apply_together_are_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both forms and neither are usage errors; `--only` with a preview is refused."""
    wire = _wired(monkeypatch, tmp_path, _Merges(_previewed(1)))
    path = _file(tmp_path, _previewed(1))
    for flags in (("--out", str(tmp_path / "other.json"), "--apply", path), ()):
        with pytest.raises(SystemExit) as ei:
            _merge(capsys, *flags)
        assert ei.value.code == 2
        capsys.readouterr()
    code, out, err = _merge(capsys, "--out", str(tmp_path / "other.json"), *_only(1))
    assert (code, out) == (1, "") and "--only names clusters of --apply <file>" in err
    # A file that could not be written is refused before the model calls are paid for.
    code, out, err = _merge(capsys, "--out", str(tmp_path / "absent" / "other.json"))
    assert (code, out) == (1, "") and "does not exist" in err
    code, out, err = _merge(capsys, "--out", str(tmp_path))
    assert (code, out) == (1, "") and "cannot be written" in err
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    if os.geteuid():  # the superuser writes to a folder of any mode
        code, out, err = _merge(capsys, "--out", str(locked / "other.json"))
        assert (code, out) == (1, "") and "cannot be written" in err
    assert wire.calls == [] and not (tmp_path / "other.json").exists()


def test_out_that_is_a_link_is_checked_in_the_folder_of_the_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The write replaces a symbolic link with the file, so the folder that must be
    writable is the link's: the folder of the link's target is not read."""
    answer = _previewed(1)
    wire = _wired(monkeypatch, tmp_path, _Merges(answer))
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "kept.json").write_text("kept", encoding="utf-8")
    (locked / "link.json").symlink_to(tmp_path / "elsewhere.json")
    locked.chmod(0o500)
    link = tmp_path / "latest.json"
    link.symlink_to(locked / "kept.json")
    code, _, _ = _merge(capsys, "--out", str(link))
    assert code == 0 and len(wire.calls) == 1
    assert not link.is_symlink() and json.loads(link.read_text(encoding="utf-8")) == answer
    assert (locked / "kept.json").read_text(encoding="utf-8") == "kept"
    if os.geteuid():  # the superuser writes to a folder of any mode
        code, out, err = _merge(capsys, "--out", str(locked / "link.json"))
        assert (code, out) == (1, "") and "cannot be written" in err
        assert len(wire.calls) == 1 and not (tmp_path / "elsewhere.json").exists()


@pytest.mark.parametrize(
    ("status", "reason", "line", "counts"),
    [
        ("already_applied", "", "already_applied: {h} -> city/2, 0 retired", (1, 1, 0, 0)),
        ("skipped", "unsafe_merge", "skipped (unsafe_merge): {h} -> city/2, 0 retired", None),
        ("skipped", "checks_required", "skipped (checks_required): {h} -> city/2, 0 retired", None),
        ("failed", "key_taken", "failed (key_taken): {h} -> city/2, 0 retired", (1, 0, 0, 1)),
    ],
)
def test_any_cluster_not_applied_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
    reason: str,
    line: str,
    counts: tuple[int, int, int, int] | None,
) -> None:
    """One cluster applied and one answered `status`: each has its line, and only
    `applied` and `already_applied` exit 0. A cluster with no summary is named by the
    key it was previewed under."""

    def apply(clusters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [_result(clusters[0]), _result(clusters[1], status, reason)]

    _wired(monkeypatch, tmp_path, _Merges(apply=apply))
    code, out, err = _merge(capsys, "--apply", _file(tmp_path, _previewed(2)), *_only(1, 2))
    applied, already, skipped, failed = counts or (1, 0, 1, 0)
    assert (code, err) == (0 if status == "already_applied" else 1, "")
    assert out.split("\n") == [
        f"applied: {_hash(1)} -> city/1, 2 retired",
        line.format(h=_hash(2)),
        f"applied {applied}, already applied {already}, skipped {skipped}, failed {failed}",
        "",
    ]


def test_all_changed_says_the_hash_binds_the_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every chosen cluster `changed` is what another `--agent` or `--user-id` than the
    preview's gets; one cluster `changed` beside an applied one is not."""
    binds = (
        "A hash binds the namespace, agent and user id of its preview: pass the same ones, "
        "or preview again."
    )
    changed = _Merges(apply=lambda clusters: [_result(c, "skipped", "changed") for c in clusters])
    _wired(monkeypatch, tmp_path, changed)
    path = _file(tmp_path, _previewed(2))
    code, out, _ = _merge(capsys, "--apply", path, *_only(1, 2))
    assert code == 1
    assert out.split("\n") == [
        f"skipped (changed): {_hash(1)} -> city/1, 0 retired",
        f"skipped (changed): {_hash(2)} -> city/2, 0 retired",
        "applied 0, already applied 0, skipped 2, failed 0",
        binds,
        "",
    ]
    changed.apply = lambda clusters: [
        _result(clusters[0]),
        _result(clusters[1], "skipped", "changed"),
    ]
    code, out, _ = _merge(capsys, "--apply", path, *_only(1, 2))
    assert code == 1 and binds not in out


def test_consolidate_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Standard output holds the op's answer alone: the preview's, with the file written,
    and the apply's."""
    preview = _previewed(2)
    _wired(monkeypatch, tmp_path, _Merges(preview))
    out_file = tmp_path / "clusters.json"
    code, out, _ = _merge(capsys, "--out", str(out_file), "--json")
    assert code == 0 and json.loads(out) == preview
    assert json.loads(out_file.read_text(encoding="utf-8")) == preview
    code, out, err = _merge(capsys, "--apply", str(out_file), *_only(2), "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == {"clusters": [_result(preview["consolidated"][1])]}


def test_a_file_from_a_server_without_hashes_says_to_preview_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Merges())
    older = _previewed(2)
    older["consolidated"][1]["cluster_hash"] = ""
    path = _file(tmp_path, older)
    for more in ([], _only(1)):
        code, out, err = _merge(capsys, "--apply", path, *more)
        assert (code, out) == (1, "")
        assert "the file comes from a server without hashes: preview again" in err
    assert wire.calls == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "is not JSON"),
        ('["a", "b"]', "is not a preview: it has no `consolidated` list"),
        ('{"consolidated": {}}', "is not a preview: it has no `consolidated` list"),
        ('{"consolidated": ["a"]}', "is not a preview: a cluster in it is not an object"),
        (None, "clusters.json"),
    ],
)
def test_an_unparsable_file_is_refused_before_sending(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
    message: str,
) -> None:
    """A file that is not JSON, not a preview's answer, or not there: with `--only` and
    without, named and not sent."""
    wire = _wired(monkeypatch, tmp_path, _Merges())
    path = str(tmp_path / "clusters.json") if content is None else _file(tmp_path, content)
    for more in ([], _only(1)):
        code, out, err = _merge(capsys, "--apply", path, *more)
        assert (code, out) == (1, "")
        assert path in err and message in err
    assert wire.calls == []


def test_a_503_prints_the_retry_time_and_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another apply holds the claim: one request is made, and the server's wait is
    printed."""
    wire = _wired(monkeypatch, tmp_path, _Merges(apply=lambda clusters: _claim_held()))
    code, out, err = _merge(capsys, "--apply", _file(tmp_path, _previewed(2)), *_only(1, 2))
    assert (code, out) == (1, "")
    assert err == "loom memory: another merge of these memories is being applied; retry in 5 s\n"
    assert len(wire.calls) == 1


def test_fifty_chosen_clusters_are_sent_in_one_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fifty clusters go in one request, in the order named; a 51st is refused before
    anything is sent."""
    wire = _wired(monkeypatch, tmp_path, _Merges())
    path = _file(tmp_path, _previewed(60))
    code, out, err = _merge(capsys, "--apply", path, *_only(*range(1, 52)))
    assert (code, out) == (1, "")
    assert "at most 50 clusters in one call: run again with the rest" in err
    assert wire.calls == []
    code, out, err = _merge(capsys, "--apply", path, *_only(*range(50, 0, -1)))
    assert (code, err) == (0, "")
    assert wire.sent == [[_hash(i) for i in range(50, 0, -1)]]
    assert out.split("\n")[-2] == "applied 50, already applied 0, skipped 0, failed 0"


def test_clusters_not_reached_are_sent_again_until_none_is_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A call answers its first two clusters and the rest `not_reached`: the rest are
    sent again, and only they, until every cluster has an answer. The lines are in the
    order named and the counts are of the whole run."""

    def apply(clusters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            _result(c) if i < 2 else _result(c, "skipped", "not_reached")
            for i, c in enumerate(clusters)
        ]

    wire = _wired(monkeypatch, tmp_path, _Merges(apply=apply))
    code, out, err = _merge(capsys, "--apply", _file(tmp_path, _previewed(5)), *_only(*range(1, 6)))
    assert code == 0
    assert wire.sent == [
        [_hash(i) for i in (1, 2, 3, 4, 5)],
        [_hash(i) for i in (3, 4, 5)],
        [_hash(5)],
    ]
    assert out.split("\n") == [
        *(f"applied: {_hash(i)} -> city/{i}, 2 retired" for i in range(1, 6)),
        "applied 5, already applied 0, skipped 0, failed 0",
        "",
    ]
    assert err.split("\n") == [
        "3 clusters not reached in this call: sending them again",
        "1 cluster not reached in this call: sending it again",
        "",
    ]


def test_a_call_that_reaches_no_cluster_ends_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second call reaches none of the clusters it was sent: no third call is made,
    the clusters left read `not_reached`, and the run exits 1."""
    calls = 0

    def apply(clusters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return [
            _result(c) if calls == 1 and i == 0 else _result(c, "skipped", "not_reached")
            for i, c in enumerate(clusters)
        ]

    wire = _wired(monkeypatch, tmp_path, _Merges(apply=apply))
    code, out, _ = _merge(capsys, "--apply", _file(tmp_path, _previewed(3)), *_only(1, 2, 3))
    assert code == 1
    assert wire.sent == [[_hash(1), _hash(2), _hash(3)], [_hash(2), _hash(3)]]
    assert out.split("\n") == [
        f"applied: {_hash(1)} -> city/1, 2 retired",
        f"skipped (not_reached): {_hash(2)} -> city/2, 0 retired",
        f"skipped (not_reached): {_hash(3)} -> city/3, 0 retired",
        "applied 1, already applied 0, skipped 2, failed 0",
        "Run the command again with the clusters not reached.",
        "",
    ]


def test_a_claim_taken_between_two_calls_keeps_the_answers_of_the_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first call applies one cluster and the second is refused with 503: the applied
    cluster keeps its line, and the refusal and its wait are printed."""

    def apply(clusters: list[dict[str, Any]]) -> Any:
        if len(clusters) == 1:
            return _claim_held()
        return [_result(clusters[0]), _result(clusters[1], "skipped", "not_reached")]

    wire = _wired(monkeypatch, tmp_path, _Merges(apply=apply))
    code, out, err = _merge(capsys, "--apply", _file(tmp_path, _previewed(2)), *_only(1, 2))
    assert code == 1 and len(wire.calls) == 2
    assert out.split("\n")[:2] == [
        f"applied: {_hash(1)} -> city/1, 2 retired",
        f"skipped (not_reached): {_hash(2)} -> city/2, 0 retired",
    ]
    assert "another merge of these memories is being applied; retry in 5 s" in err


def test_consolidate_out_prints_the_notes_after_the_clusters_and_json_prints_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the preview's text ends without the two notes of its answer, when they
    change standard output, or when `--json`, which prints the answer, prints a note."""
    out_file = str(tmp_path / "clusters.json")
    wire = _wired(monkeypatch, tmp_path, _Merges(_previewed(2)))
    code, plain, err = _merge(capsys, "--out", out_file)
    assert (code, err) == (0, cli_memory.PREVIEW_COST + "\n")
    wire.preview = {**_previewed(2), **NOTED}
    assert _merge(capsys, "--out", out_file) == (0, plain, err + NOTES)
    code, out, said = _merge(capsys, "--out", out_file, "--json")
    assert said == err and {name: json.loads(out)[name] for name in NOTED} == NOTED


def test_a_preview_without_hashes_prints_the_notes_before_its_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exit for a cluster without a hash prints nothing of the answer on standard
    output in either mode, so the notes come before its line in both. Fails when they
    are missing, or printed after the refusal."""
    older = {**_previewed(2), **NOTED}
    for cluster in older["consolidated"]:
        del cluster["cluster_hash"], cluster["members"]
    _wired(monkeypatch, tmp_path, _Merges(older))
    refusal = f"loom memory: {cli_memory.NO_HASHES}\n"
    for mode in ((), ("--json",)):
        code, out, err = _merge(capsys, "--out", str(tmp_path / "clusters.json"), *mode)
        assert (code, out) == (1, "")
        assert err == cli_memory.PREVIEW_COST + "\n" + NOTES + refusal


def test_consolidate_apply_prints_the_notes_of_every_call_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two calls whose answers name the same field and part: each line is printed once,
    after the results, in text and under `--json`, whose object the command builds.
    When the second call is refused, the notes of the first are still printed. Fails
    when a line is missing or repeated, or when the notes change standard output."""
    refuse_second = False

    def apply(noted: dict[str, Any]) -> Any:
        def answer(clusters: list[dict[str, Any]]) -> httpx.Response:
            if len(clusters) == 1 and refuse_second:
                return _claim_held()
            results = [_result(clusters[0])]
            results += [_result(c, "skipped", "not_reached") for c in clusters[1:]]
            return httpx.Response(200, json={"clusters": results, **noted})

        return answer

    path = _file(tmp_path, _previewed(2))
    again = "1 cluster not reached in this call: sending it again\n"
    wire = _wired(monkeypatch, tmp_path, _Merges())
    for mode in ((), ("--json",)):
        wire.apply = apply({})
        code, plain, err = _merge(capsys, "--apply", path, *_only(1, 2), *mode)
        assert (code, err) == (0, again)
        wire.apply = apply(NOTED)
        assert _merge(capsys, "--apply", path, *_only(1, 2), *mode) == (0, plain, again + NOTES)
    assert len(wire.sent) == 8
    refuse_second = True
    code, out, err = _merge(capsys, "--apply", path, *_only(1, 2))
    assert code == 1 and out.startswith(f"applied: {_hash(1)} -> city/1, 2 retired\n")
    assert err.startswith(again + NOTES + "loom memory: another merge of these memories")


def test_consolidate_apply_prints_the_notes_of_a_call_that_answers_no_cluster(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A call that answers for no cluster prints no result, and its notes still, in text
    and under `--json`. Fails when an answer that printed nothing loses them."""
    wire = _wired(monkeypatch, tmp_path, _Merges())
    wire.apply = lambda clusters: httpx.Response(200, json={"clusters": [], **NOTED})
    path = _file(tmp_path, _previewed(1))
    for mode in ((), ("--json",)):
        assert _merge(capsys, "--apply", path, *_only(1), *mode) == (1, "", NOTES)


def test_consolidate_apply_without_only_prints_no_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--apply FILE` alone reads the file and sends nothing: the notes a preview wrote
    into the file are not of a call this run made."""
    wire = _wired(monkeypatch, tmp_path, _Merges())
    code, _, err = _merge(capsys, "--apply", _file(tmp_path, {**_previewed(1), **NOTED}))
    assert (code, wire.calls) == (0, []) and "not applied by the server" not in err


def test_the_consolidate_help_names_the_three_forms(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "consolidate", "--help"])
    printed = " ".join(capsys.readouterr().out.split())
    assert ei.value.code == 0
    assert "loom memory consolidate --namespace team --agent bot --out clusters.json" in printed
    assert "--apply clusters.json --only <hash>" in printed
    assert "The command has no form that merges every cluster." in printed
    # The preview's options are flags of the command: the help sends nobody to `loom call`.
    assert "--out clusters.json \\ --limit 1000 --similarity-threshold 0.9" in printed
    assert "--min-age-seconds N" in printed and "--similarity-threshold X" in printed
    assert "loom call memory.consolidate" not in printed


# --- `loom memory copy`: one memory copied into another namespace ---

COPY_ID = "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11"


class _Copies:
    """A server that answers `memory.copy_to`, or refuses it with `refusal`, and keeps each
    body, one the op's input model accepts."""

    def __init__(self) -> None:
        self.refusal: tuple[int, dict[str, Any]] | None = None
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/memory.copy_to"
        body = json.loads(request.content)
        sent = MemoryCopyToInput.model_validate(body)
        self.bodies.append(body)
        if self.refusal is not None:
            status, detail = self.refusal
            return httpx.Response(status, json={"detail": detail})
        answer = MemoryCopyToOutput(
            copied=True,
            target_memory_id=COPY_ID,
            target_namespace=sent.to_namespace,
            target_key=sent.target_key or sent.memory_key,
        )
        return httpx.Response(200, json=answer.model_dump())


def _copy(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """`loom memory copy deploy/runbook` from `acme/team` with `args`."""
    code = cli.main(
        ["memory", "copy", "deploy/runbook", "--namespace", "team", "--org", "acme", *args]
    )
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_copy_sends_the_source_and_the_target_and_names_the_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Copies())
    code, out, err = _copy(capsys, "--to", "ops")
    assert (code, err) == (0, "")
    assert out == f"Copied deploy/runbook from team to ops as deploy/runbook (memory {COPY_ID}).\n"
    (body,) = wire.bodies
    sent = {k: body.get(k) for k in ("from_org", "from_namespace", "memory_key", "to_namespace")}
    assert sent == {
        "from_org": "acme",
        "from_namespace": "team",
        "memory_key": "deploy/runbook",
        "to_namespace": "ops",
    }
    # The source's writer is any agent unless named; the copy's key is the source's.
    assert body["from_agent"] == "*" and "target_key" not in body and "rationale" not in body


def test_copy_takes_a_new_key_a_reason_and_the_writer_to_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Copies())
    given = ("--to", "ops", "--as", "ops/runbook", "--reason", "ops runs deploys", "--agent", "bot")
    code, out, _ = _copy(capsys, *given, "--user-id", "u1", "--session-id", "s1")
    assert code == 0 and out.endswith(f"as ops/runbook (memory {COPY_ID}).\n")
    (body,) = wire.bodies
    assert (body["target_key"], body["rationale"]) == ("ops/runbook", "ops runs deploys")
    assert (body["from_agent"], body["from_user_id"], body["from_session_id"]) == (
        "bot",
        "u1",
        "s1",
    )


@pytest.mark.parametrize("agent", [(), ("--agent", "*")], ids=["no_agent", "any_agent"])
def test_a_copy_narrowed_by_user_and_session_under_any_agent_sends_them(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    agent: tuple[str, ...],
) -> None:
    """Without `--agent`, or with `--agent '*'`, the source is read under any writer, of
    the user and the session named: the server keeps both under the `*` agent."""
    wire = _wired(monkeypatch, tmp_path, _Copies())
    narrowing = ("--user-id", "alice", "--session-id", "s1")
    code, _, err = _copy(capsys, "--to", "ops", *agent, *narrowing)
    assert (code, err) == (0, "")
    (body,) = wire.bodies
    assert (body["from_agent"], body["from_user_id"], body["from_session_id"]) == (
        "*",
        "alice",
        "s1",
    )


def test_a_copy_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Copies())
    code, out, err = _copy(capsys, "--to", "ops", "--json")
    assert (code, err) == (0, "") and json.loads(out)["target_memory_id"] == COPY_ID


def test_a_copy_of_no_live_memory_exits_1_with_the_server_s_words(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server refuses a source it does not hold with 404: the command prints its words
    and exits 1, for text and `--json` alike."""
    wire = _wired(monkeypatch, tmp_path, _Copies())
    why = "source memory 'deploy/runbook' not found in acme/team"
    wire.refusal = (404, {"code": "NOT_FOUND", "message": why})
    for mode in ((), ("--json",)):
        code, out, err = _copy(capsys, "--to", "ops", *mode)
        assert (code, out) == (1, "")
        assert err == f"loom memory: [NOT_FOUND] {why}\n"


def test_copy_needs_a_target(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "copy", "deploy/runbook", "--namespace", "team"])
    assert ei.value.code == 2 and "--to" in capsys.readouterr().err
