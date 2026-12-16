"""`loom workers status`: the lines it prints from the status route's answer (the
server's state, the last pass and what it counted), the retirement worker's two readings,
what `--failing` lists, and what it answers a refusal or a missing worker."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import workers_cmd as cli
from server.cli._client import AGENT_SOURCE
from server.knowledge.app.source_retirements import WORKER as RETIRE
from server.workers import status_store
from server.workers.status import PUBLIC_COUNTS

COUNTS = {"expired_silent": 2, "expired_waiting": 1, "silent_over_day": 4}
READING = {
    "silent_over_day_max": 6,
    "expired_silent": 9,
    "expired_waiting": 3,
    "passes": 2688,
    "days": 28,
    "first_pass_at": "2026-02-01T00:00:00+00:00",
}
RAN = {"effective": True, "last_run_at": "2026-03-01T12:00:00+00:00"}
OK = {**RAN, "state": "healthy", "last_pass_status": "ok"}
NO_COUNTS = {"items_done": 0, "items_planned": 0, "rows_written": 0, "llm_calls": 0}
ANSWER: dict[str, Any] = {
    "workers": {
        RETIRE: {
            **OK,
            "source": "store",
            "detail": json.dumps(COUNTS),
            "counts": COUNTS,
            "counts_28d": READING,
        },
        "consolidator": {
            **RAN,
            "state": "degraded",
            "last_pass_status": "failed",
            "consecutive_failures": 4,
            "last_error": "DEGRADED — 4 consecutive failures; boom",
            "last_error_kind": "RuntimeError",
            "source": "store",
            "detail": "",
            **NO_COUNTS,
        },
        "aging": {"effective": True, "state": "waiting", "last_run_at": None},
        "audit_verifier": {
            **OK,
            "source": "store",
            "detail": json.dumps({"lag_seconds": 0, "pending_windows": 2, "windows_closed": 3}),
            **NO_COUNTS,
            "items_done": 3,
            "items_planned": 3,
            "spent_usd": 0.0,
            "partial_failures": 0,
        },
        "pg_delivery": {
            "effective": False,
            "state": "disabled",
            "last_run_at": None,
            "disabled_reason": "disabled_by_setting",
            "disabled_detail": "Runs only under the Postgres memory authority; this deployment "
            "runs under the ClickHouse memory authority.",
        },
    },
    "store": {"table": "loom.worker_status", "rows": 3},
}
# What the command prints for `ANSWER`.
LINES = [
    "aging: waiting",
    "audit_verifier: healthy, last run 2026-03-01T12:00:00+00:00, pass ok",
    "  counted: items_done 3, items_planned 3",
    "  outcome: pending_windows 2, windows_closed 3",
    "consolidator: degraded, last run 2026-03-01T12:00:00+00:00, pass failed",
    "  failures in a row: 4",
    "  last error: RuntimeError: DEGRADED — 4 consecutive failures; boom",
    f"{RETIRE}: healthy, last run 2026-03-01T12:00:00+00:00, pass ok",
    "  last pass: 2 expired (worker stopped), 1 expired (waiting for a person), "
    "4 not verified for over a day",
    "  last 28 days: at most 6 not verified for over a day in one pass; 9 and 3 "
    "expired; 2688 passes since 2026-02-01T00:00:00+00:00",
    "pg_delivery: disabled",
    "  disabled_by_setting: Runs only under the Postgres memory authority; this deployment "
    "runs under the ClickHouse memory authority.",
]
NO_STATE_NOTE = (
    "state unknown: the server answered no state (a server one release behind answers none)"
)


def _answering(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> list[tuple[str, str]]:
    """Answer every request of the command with `answer`; the requests it made."""
    seen: list[tuple[str, str]] = []

    def get_json(url: str, token: str, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
        seen.append((url, token))
        return 200, json.loads(json.dumps(answer))

    monkeypatch.setattr(cli, "get_json", get_json)
    monkeypatch.setattr(cli, "connect", lambda args: (args.token or "", "--token"))
    return seen


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The requests the command made; each is answered `ANSWER`."""
    return _answering(monkeypatch, ANSWER)


def _args(**kw: Any) -> SimpleNamespace:
    base = {
        "worker": None,
        "failing": False,
        "json": False,
        "server_url": "http://loom.test/",
        "token": "t",
    }
    return SimpleNamespace(**(base | kw))


def test_the_command_names_the_worker_that_declares_counts() -> None:
    """Fails when the command prints the readings under another worker than the one
    whose pass declares them."""
    assert cli.RETIRE_WORKER == RETIRE and RETIRE in PUBLIC_COUNTS


def test_the_lines_are_the_example(asked: list[Any], capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a worker's first line misses the server's state, its last run or its
    pass status, when a line under it is missing, misordered or printed with nothing to
    say, or when the workers are not sorted."""
    assert cli._cmd_status(_args()) == 0
    assert asked == [("http://loom.test/v1/admin/workers.status", "t")]
    shown = capsys.readouterr()
    assert shown.out.splitlines() == LINES and shown.err == ""
    # One worker alone, and a name the answer does not hold.
    assert cli._cmd_status(_args(worker="consolidator")) == 0
    assert capsys.readouterr().out.splitlines() == LINES[4:7]
    assert cli._cmd_status(_args(worker="no_such_worker")) == 1
    shown = capsys.readouterr()
    assert shown.out == "" and shown.err.strip() == "unknown worker: no_such_worker"


def test_the_state_is_the_servers_never_derived() -> None:
    """Fails when the command computes a state from the row's other fields: a worker the
    server calls healthy would print as disabled or failed."""
    off = {"effective": False, "last_run_at": None, "state": "healthy"}
    assert cli.worker_lines("aging", off) == ["aging: healthy"]
    failed = {**RAN, "last_pass_status": "failed", "state": "healthy"}
    assert cli.worker_lines("aging", failed) == [
        "aging: healthy, last run 2026-03-01T12:00:00+00:00, pass failed"
    ]
    # A state this build does not know prints as sent.
    assert cli.worker_lines("aging", {**RAN, "state": "paused"})[0].startswith("aging: paused,")


def test_a_row_without_state_prints_state_unknown_and_says_why_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row with no state prints a state the command made up, when the reason
    is printed once per worker or on standard output, or when `--json` prints it."""
    for row in (RAN, {**RAN, "state": None}, {**RAN, "state": ""}, {**RAN, "state": 3}):
        assert cli.worker_lines("aging", {**row, "last_pass_status": "ok"}) == [
            "aging: state unknown, last run 2026-03-01T12:00:00+00:00, pass ok"
        ]
    behind = {"workers": {"aging": RAN, "consolidator": {**RAN, "state": None}, "tidy": OK}}
    _answering(monkeypatch, behind)
    assert cli._cmd_status(_args()) == 0
    shown = capsys.readouterr()
    assert [line.split(",")[0] for line in shown.out.splitlines()] == [
        "aging: state unknown",
        "consolidator: state unknown",
        "tidy: healthy",
    ]
    assert shown.err.splitlines() == [NO_STATE_NOTE]
    # A worker with a state, alone: no note.
    assert cli._cmd_status(_args(worker="tidy")) == 0
    assert capsys.readouterr().err == ""
    assert cli._cmd_status(_args(json=True)) == 0
    shown = capsys.readouterr()
    assert json.loads(shown.out) == behind and shown.err == ""


def test_the_error_line_names_the_kind_once() -> None:
    """Fails when the error line repeats a kind the text already starts with, drops the
    kind of a text without it, prints nothing for a kind alone, or spreads a text of
    several lines over several."""

    def under(**row: Any) -> list[str]:
        return cli.worker_lines("aging", {**RAN, "state": "degraded", **row})[1:]

    assert under(last_error="boom", last_error_kind="RuntimeError") == [
        "  last error: RuntimeError: boom"
    ]
    assert under(last_error="RuntimeError: boom", last_error_kind="RuntimeError") == [
        "  last error: RuntimeError: boom"
    ]
    assert under(last_error=None, last_error_kind="timeout") == ["  last error: timeout"]
    assert under(last_error="boom", last_error_kind=None) == ["  last error: boom"]
    assert under(last_error="first line\n   second\tline\n", last_error_kind="ValueError") == [
        "  last error: ValueError: first line second line"
    ]
    assert under(last_error=None, last_error_kind=None) == []
    # A streak prints only as an integer above 0.
    assert under(consecutive_failures=2) == ["  failures in a row: 2"]
    assert under(consecutive_failures=0) == [] and under(consecutive_failures=True) == []


def test_counted_and_outcome_print_what_is_not_zero() -> None:
    """Fails when a zero or a false flag is printed, the keys change order, a float is
    printed unrounded, the outcome is read from the wrong field for the row's source, a
    `detail` that is no JSON object prints a line, or a string of an outcome is printed."""

    def under(**row: Any) -> list[str]:
        return cli.worker_lines("aging", {**OK, **row})[1:]

    counts = {
        "partial_failures": 1,
        "spent_usd": 0.00212345678,
        "llm_calls": 3,
        "rows_written": 0,
        "items_planned": 40,
        "items_done": 38,
    }
    assert under(**counts) == [
        "  counted: items_done 38, items_planned 40, llm_calls 3, spent_usd 0.002123, "
        "partial_failures 1"
    ]
    # A count that is no number, and a float that rounds to nothing, are left out.
    assert under(items_done=True, items_planned="7", spent_usd=0.0000001, llm_calls=None) == []
    outcome = {
        "zeta": 2,
        "alpha": 1.5,
        "skipped": 0,
        "resumed": True,
        "capped": False,
        "namespace": "acme-billing",
        "nested": {"read": 4},
        "none": None,
    }
    line = "  outcome: alpha 1.5, resumed true, zeta 2"
    # A stored row's outcome is its `detail`; `last_outcome` is this process's older pass.
    stored = {"source": "store", "detail": json.dumps(outcome), "last_outcome": {"stale": 9}}
    assert under(**stored) == [line]
    for source in ("registry", None):
        assert under(source=source, last_outcome=outcome, detail='{"stale": 9}') == [line]
    # A `detail` cut at its limit, a JSON list, and an outcome of zeros.
    assert under(source="store", detail=json.dumps(outcome)[:-9]) == []
    assert under(source="store", detail="[1, 2]") == []
    assert under(source="store", detail="") == []
    assert under(source="registry", last_outcome={"read": 0, "capped": False}) == []
    assert under(source="registry", last_outcome=None) == []
    # Counts come before the outcome.
    assert under(items_done=2, source="store", detail='{"read": 4}') == [
        "  counted: items_done 2",
        "  outcome: read 4",
    ]


def test_the_retirement_worker_keeps_its_two_readings_and_prints_no_outcome_line() -> None:
    """Fails when the retirement worker's two sentences misname a count, when an entry
    with neither key prints a sentence of zeros (it would read as passes that ran and
    counted nothing), when one key hides the other, or when its outcome line repeats the
    counts its sentences already say."""
    entry = ANSWER["workers"][RETIRE]
    assert cli.worker_lines(RETIRE, entry) == LINES[7:10]
    bare = {**OK, "source": "store", "detail": json.dumps(COUNTS)}
    assert cli.worker_lines(RETIRE, bare) == [
        f"{RETIRE}: healthy, last run 2026-03-01T12:00:00+00:00, pass ok",
        "  no counts recorded",
    ]
    # Its row's own counts print above the sentences.
    assert cli.worker_lines(RETIRE, {**entry, "items_done": 3})[1] == "  counted: items_done 3"
    assert cli.count_lines({"counts": None, "counts_28d": "x"}) == ["no counts recorded"]
    only_reading = cli.count_lines({"counts_28d": {**READING, "first_pass_at": None}})
    assert only_reading == [
        "last 28 days: at most 6 not verified for over a day in one pass; 9 and 3 "
        "expired; 2688 passes"
    ]
    assert len(cli.count_lines({"counts": COUNTS})) == 1
    # No other worker prints the sentences.
    assert cli.worker_lines("aging", {**OK, "counts": COUNTS}) == [
        "aging: healthy, last run 2026-03-01T12:00:00+00:00, pass ok"
    ]


def test_a_refusal_exits_one_with_the_servers_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal, an unreachable server or another server's page exits 0,
    prints an answer, or echoes a page that is not Loom's."""
    monkeypatch.setattr(cli, "connect", lambda args: ("t", "--token"))
    refusal = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "platform admin required"}}
    monkeypatch.setattr(cli, "get_json", lambda url, token: (403, refusal))
    assert cli._cmd_status(_args()) == 1
    shown = capsys.readouterr()
    assert shown.out == ""
    assert shown.err.strip() == (
        "workers.status → HTTP 403 AUTH_INSUFFICIENT: platform admin required"
    )
    monkeypatch.setattr(cli, "get_json", lambda url, token: (0, {"detail": "URLError: refused"}))
    assert cli._cmd_status(_args()) == 1
    assert "no Loom answer" in capsys.readouterr().err
    monkeypatch.setattr(cli, "get_json", lambda url, token: (502, {"detail": "<html>proxy"}))
    assert cli._cmd_status(_args()) == 1
    shown = capsys.readouterr()
    assert "proxy" not in shown.err and "HTTP 502" in shown.err
    # An agent without a token is refused before any request.
    monkeypatch.setattr(cli, "connect", lambda args: ("", AGENT_SOURCE))
    monkeypatch.setattr(cli, "get_json", lambda url, token: pytest.fail("a request was made"))
    assert cli._cmd_status(_args(token=None)) == 2


def test_json_prints_the_answer(asked: list[Any], capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when `--json` prints anything but the route's answer, or `--worker` with it
    keeps another worker's entry."""
    assert cli._cmd_status(_args(json=True)) == 0
    assert json.loads(capsys.readouterr().out) == ANSWER
    assert cli._cmd_status(_args(json=True, worker=RETIRE)) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {**ANSWER, "workers": {RETIRE: ANSWER["workers"][RETIRE]}}


def test_anchor_repositories_print_under_the_worker() -> None:
    """Each repository the document anchor worker follows prints on its own line under
    it: its state, gate, lag, why it was skipped or failed, and a day's marks."""
    row = {
        **RAN,
        "last_pass_status": "ok",
        "repositories": [
            {
                "org": "acme",
                "code_namespace": "acme-billing",
                "state": "failed",
                "lag_s": 90,
                "baselined_at_head": 2,
                "error": "boom",
                "raised_24h": 3,
                "cleared_24h": 1,
            },
            {
                "org": "acme",
                "code_namespace": "acme-web",
                "state": "skipped",
                "skipped_reason": "no git mirror on this host",
                "gate": "documents",
            },
        ],
    }
    first, *repos = cli.worker_lines(cli.ANCHOR_WORKER, row)
    assert first.startswith("code_doc_anchors: ")
    assert repos == [
        "  acme/acme-billing: failed, 90 s behind, 2 baselines taken at the head: boom;"
        " 3 marks raised, 1 cleared in a day",
        "  acme/acme-web: skipped, gate documents (no git mirror on this host);"
        " 0 marks raised, 0 cleared in a day",
    ]


def test_a_tokenless_401_says_to_sign_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a 401 to a call sent without a token prints the refusal alone, or a
    refused token is told to sign in."""
    refusal = {"detail": {"code": "AUTH_REQUIRED", "message": "a token is required"}}
    monkeypatch.setattr(cli, "get_json", lambda url, token: (401, refusal))
    line = "workers.status → HTTP 401 AUTH_REQUIRED: a token is required"
    monkeypatch.setattr(cli, "connect", lambda args: ("", "none"))
    assert cli._cmd_status(_args(token=None)) == 1
    shown = capsys.readouterr()
    hint = "not signed in; run `loom login --server http://loom.test/`"
    assert shown.err.splitlines() == [line, hint] and shown.out == ""
    monkeypatch.setattr(cli, "connect", lambda args: ("t", "--token"))
    assert cli._cmd_status(_args()) == 1
    assert capsys.readouterr().err.splitlines() == [line]


ANCHOR_REPOSITORIES = [
    {"org": "acme", "code_namespace": "acme-billing", "state": "failed", "error": "boom"},
    {"org": "acme", "code_namespace": "acme-web", "state": "ok", "raised_24h": 2},
]


def test_the_anchor_worker_prints_its_outcome_above_its_repositories(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the document anchor worker loses its outcome line or prints it under its
    repositories, or when `--failing` reads a repository's state as the worker's."""
    row = {
        **OK,
        "source": "store",
        "detail": json.dumps({"repositories": 2, "sections_marked": 5, "failed": 1}),
        "repositories": ANCHOR_REPOSITORIES,
    }
    assert cli.worker_lines(cli.ANCHOR_WORKER, row) == [
        "code_doc_anchors: healthy, last run 2026-03-01T12:00:00+00:00, pass ok",
        "  outcome: failed 1, repositories 2, sections_marked 5",
        *(f"  {cli.repository_line(r)}" for r in ANCHOR_REPOSITORIES),
    ]
    assert "acme/acme-billing: failed: boom" in cli.repository_line(ANCHOR_REPOSITORIES[0])
    _answering(monkeypatch, {"workers": {cli.ANCHOR_WORKER: row}})
    assert cli._cmd_status(_args(failing=True)) == 0
    assert capsys.readouterr().out.splitlines() == ["no worker is degraded or stalled"]


FAILING: dict[str, Any] = {
    "workers": {
        "aging": {**RAN, "state": "stalled", "last_pass_status": "ok"},
        "consolidator": ANSWER["workers"]["consolidator"],
        "from_behind": {**RAN, "last_pass_status": "ok"},
        "idle": {"effective": True, "state": "waiting", "last_run_at": None},
        "off": {"effective": False, "state": "disabled", "last_run_at": None},
        "tidy": OK,
    },
    "store": {"table": "loom.worker_status", "rows": 4},
}


def test_failing_lists_degraded_stalled_and_stateless_workers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--failing` lists a healthy, waiting or disabled worker, or leaves out a
    degraded one, a stalled one or one the server gave no state: against a server that
    answers no state an empty list would read as nothing failing."""
    _answering(monkeypatch, FAILING)
    assert cli._cmd_status(_args(failing=True)) == 0
    shown = capsys.readouterr()
    assert [line.split(",")[0] for line in shown.out.splitlines() if line[0] != " "] == [
        "aging: stalled",
        "consolidator: degraded",
        "from_behind: state unknown",
    ]
    assert shown.err.splitlines() == [NO_STATE_NOTE]
    # It applies after `--worker`, and an unknown worker stays a failure.
    assert cli._cmd_status(_args(failing=True, worker="aging")) == 0
    assert capsys.readouterr().out.splitlines() == [
        "aging: stalled, last run 2026-03-01T12:00:00+00:00, pass ok"
    ]
    assert cli._cmd_status(_args(failing=True, worker="no_such_worker")) == 1
    assert capsys.readouterr().out == ""


def test_failing_with_nothing_to_list_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--failing` with no worker to list prints nothing, exits non-zero, or
    prints its sentence into the JSON form."""
    calm = {"workers": {"tidy": OK, "off": FAILING["workers"]["off"]}, "store": {"rows": 1}}
    _answering(monkeypatch, calm)
    assert cli._cmd_status(_args(failing=True)) == 0
    shown = capsys.readouterr()
    assert shown.out.splitlines() == ["no worker is degraded or stalled"] and shown.err == ""
    assert cli._cmd_status(_args(failing=True, worker="tidy")) == 0
    assert capsys.readouterr().out.splitlines() == ["no worker is degraded or stalled"]
    assert cli._cmd_status(_args(failing=True, json=True)) == 0
    shown = capsys.readouterr()
    assert json.loads(shown.out) == {**calm, "workers": {}} and shown.err == ""


def test_failing_narrows_the_json_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--failing --json` keeps a worker the text form leaves out, changes an
    entry it keeps, or prints on standard error."""
    _answering(monkeypatch, FAILING)
    assert cli._cmd_status(_args(failing=True, json=True)) == 0
    shown = capsys.readouterr()
    kept = {name: FAILING["workers"][name] for name in ("aging", "consolidator", "from_behind")}
    assert json.loads(shown.out) == {**FAILING, "workers": kept} and shown.err == ""


def test_the_failing_states_are_states_of_the_server() -> None:
    """Fails when `--failing` filters by a word the server never answers."""
    assert set(cli.FAILING_STATES) <= set(status_store.WORKER_STATES)
    assert cli.FAILING_STATES == ("degraded", "stalled")
