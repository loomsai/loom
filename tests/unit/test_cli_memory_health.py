"""`loom memory health`, `consolidations` and `extractions` (the Python SDK's commands):
a namespace's health report and its out-of-date list, its consolidation runs and its
deferred extraction batches, each printed from one op's answer.

These tests fail when a flag is sent under another field or when nobody gave it, when a
token overrides a flag or names another scope, when a list the server did not compute
reads as an empty one or exits 0, when a row of the report is printed from a count the
answer does not hold, when a stored line break reaches the terminal, when a cut list
does not say so, when `extractions` reads the batches of one agent only, when a command
line of the out-of-date list names another org, server or profile than the list was read
in, and when a note of the answer reaches standard output.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
from loom import cli, cli_memory_health, cli_output
from loom.cli_memory_health import BATCHES_OP, HEALTH_OP, RUNS_OP

from server.code.domain.event_coverage import EventCoverage
from server.memory.api.models_admin import (
    ConsolidationRunRow,
    ConsolidationsListInput,
    ConsolidationsListOutput,
    EventStaleSample,
    MemoryHealthInput,
    MemoryHealthOutput,
    MemoryHealthStaleness,
    MemoryHealthStoreWrites,
    MemoryHealthTopRow,
    MemoryHealthTypeRow,
)
from server.memory.api.models_bulk import (
    MemoryExtractionStatusInput,
    MemoryExtractionStatusOutput,
)
from tests.unit.test_cli_curator import _wired

SCOPE = {"org": "acme", "namespace": "team"}
# What the session stamps on every call; a body that names another value keeps it.
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
_INPUTS = {
    HEALTH_OP: MemoryHealthInput,
    RUNS_OP: ConsolidationsListInput,
    BATCHES_OP: MemoryExtractionStatusInput,
}
ID_A = "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11"
ID_B = "7a2d0c1e-5d0b-4d5e-9a57-2a1c8a3f7b12"
NIL = "00000000-0000-0000-0000-000000000000"
ON = EventCoverage(repo="github.com/acme/app", repo_tag="repo:0123456789", state="on", line="on")
PARTIAL_LINE = (
    "partial: out-of-date checks for github.com/acme/app (merged PRs only) — no GitHub "
    "token; the Loom operator sets LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)"
)
PARTIAL = EventCoverage(
    repo="github.com/acme/app",
    repo_tag="repo:0123456789",
    state="partial",
    cause="no_github_token",
    reason="no GitHub token",
    setting="LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)",
    line=PARTIAL_LINE,
)
BEHIND = (
    "loom memory health: this server is a release behind and cannot list out-of-date "
    "memories yet. Try again after the upgrade."
)
UNREAD = "loom memory health: the out-of-date memories could not be read; try again"
SIGN = (
    "Read a memory before you sign it: `still true` attests the text of that read, named "
    "by its content_sha256, and the label goes. One that no longer holds is rewritten "
    "(memory.update_by_id) or deleted (memory.delete)."
)
CUT = "; --limit N lists up to 500"
_OPS = {"health": HEALTH_OP, "consolidations": RUNS_OP, "extractions": BATCHES_OP}


class _Server:
    """A server that answers each op with the reply set for it, under `status`, and keeps
    each call's op and body in order; every body is one the op's input model accepts."""

    def __init__(self, **replies: Any) -> None:
        self.replies = {_OPS[name]: reply for name, reply in replies.items()}
        self.status = 200
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        _INPUTS[op].model_validate(body)
        self.calls.append((op, body))
        return httpx.Response(self.status, json=self.replies[op])

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [body for _, body in self.calls]


def _run(
    capsys: pytest.CaptureFixture[str], command: str, *args: str, org: bool = True
) -> tuple[int, str, str]:
    """`loom memory <command>` on `acme/team` with `args`: the exit code and what it
    printed. `org=False` leaves `--org` out."""
    scope = ["--namespace", "team", *(["--org", "acme"] if org else [])]
    code = cli.main(["memory", command, *scope, *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _report(**more: Any) -> dict[str, Any]:
    """A namespace's report, as `memory.health` serves it."""
    fields: dict[str, Any] = {
        "live": 1204,
        "recalled_ever": 812,
        "used_ever": 240,
        "harmed_ever": 3,
        "silent": 392,
        "silent_older": 210,
        "silent_share": 0.3256,
        "silent_after_days": 30,
        "by_type": [
            MemoryHealthTypeRow(memory_type="semantic", live=900, recalled=700),
            MemoryHealthTypeRow(memory_type="procedural", live=304, recalled=112),
        ],
        "top_recalled": [
            MemoryHealthTopRow(
                memory_key="deploy/window",
                memory_type="semantic",
                recall_count=120,
                used_count=30,
                harm_count=1,
                last_recalled_at=datetime(2029, 12, 1, 10),
            ),
            MemoryHealthTopRow(
                memory_key="oncall", memory_type="procedural", recall_count=80, used_count=0
            ),
        ],
        "staleness": MemoryHealthStaleness(expiring_7d=12, event_flagged=3, event_coverage=[ON]),
        "conflicted": 5,
        "store_writes": MemoryHealthStoreWrites(sessions=12, loom=30, native=10, native_share=0.25),
    }
    return MemoryHealthOutput(**{**fields, **more}).model_dump(mode="json")


REPORT = [
    "team: 1204 live memories, window 30 days",
    "  recalled             812 (67%)",
    "  used                 240",
    "  harmed               3",
    "  silent               392 (33%)  not recalled in 30 days",
    "  silent whole window  210 (17%)  older than 30 days and not recalled in them",
    "  expiring in 7 days   12",
    "  conflicted           5",
    "  out of date          3  (--out-of-date lists them)",
    "  saved outside Loom   25% of the coding agents' saves, over 12 sessions",
    "by type",
    "  semantic    900 live, 700 recalled",
    "  procedural  304 live, 112 recalled",
    "most recalled",
    "  deploy/window  semantic  recalled 120, used 30, harmed 1, last 2029-12-01T10:00:00",
    "  oncall  procedural  recalled 80, used 0, harmed 0, last -",
]


def _stale(memory_id: str, key: str, phrase: str, by: str) -> EventStaleSample:
    return EventStaleSample(
        memory_key=key,
        memory_id=memory_id,
        ref="#4127",
        kind="pr",
        state="merged",
        event_at=datetime(2029, 12, 9),
        cue="until",
        by=by,
        phrase=phrase,
    )


_STALE = [
    _stale(ID_A, "deploy/freeze", "PR #4127 merged 2029-12-09", "human:ana"),
    _stale(ID_B, "auth/tokens", "branch feat/auth-tokens merged in PR #4127 2029-12-09", ""),
]


def _events(**staleness: Any) -> dict[str, Any]:
    """The answer to `events_only`: the event fields of `staleness` and zeros elsewhere.
    Without `staleness`, two out-of-date memories and one repository checked in part."""
    fields: dict[str, Any] = staleness or {
        "event_flagged": 2,
        "event_flagged_rows": _STALE,
        "event_coverage": [PARTIAL],
    }
    return MemoryHealthOutput(
        live=0,
        recalled_ever=0,
        used_ever=0,
        silent=0,
        silent_older=0,
        silent_share=0.0,
        silent_after_days=30,
        staleness=MemoryHealthStaleness(**fields),
        conflicted=5,
    ).model_dump(mode="json")


def _listed(session: str = " --org acme") -> list[str]:
    """The out-of-date list of `_events()`, each command line ending in `session`."""
    lines = ["2 out of date in team"]
    for memory_id, head in (
        (ID_A, "deploy/freeze  PR #4127 merged 2029-12-09  by human:ana"),
        (ID_B, "auth/tokens  branch feat/auth-tokens merged in PR #4127 2029-12-09  by -"),
    ):
        named = f"memory_id={memory_id}"
        lines += [
            head,
            f"  read it:     loom call memory.get_by_id {named}{session}",
            f"  still true:  loom call memory.verify {named} if_match_sha256=<content_sha256>"
            f"{session}",
        ]
    return [*lines, "not every repository is checked:", f"  {PARTIAL_LINE}", SIGN]


def _ran(
    ran_at: str, status: str, size: int, key: str = "", memory_id: str = NIL, reason: str = ""
) -> ConsolidationRunRow:
    return ConsolidationRunRow(
        run_id=f"run-{ran_at}",
        memory_type="semantic",
        source_memory_ids=[f"id-{i}" for i in range(size)],
        source_memory_keys=[f"city/src/{i}" for i in range(size)],
        cluster_size=size,
        cluster_cohesion=0.91,
        output_memory_id=memory_id,
        output_memory_key=key,
        llm_provider="fake",
        llm_model="fake",
        tokens_in=10,
        tokens_out=5,
        duration_ms=12,
        status=status,
        failure_reason=reason,
        ran_at=ran_at,
    )


_RAN = [
    _ran("2029-12-30 10:00:00", "written", 3, "city/1", ID_A),
    _ran("2029-12-30 09:58:12", "failed", 2, reason="merge lost distinguishing values: 2029-12-01"),
    _ran(
        "2029-12-29 08:00:00",
        "skipped",
        2,
        reason="checks_required: a required regression suite covers city/9",
    ),
    # A written run that left a merged memory live serves its reason, and one a build a
    # release behind recorded serves the nil id.
    _ran(
        "2029-12-28 08:00:00",
        "written",
        2,
        "city/2",
        reason="merged rows left live: changed since the read",
    ),
]
RUN_LINES = [
    f"2029-12-30 10:00:00  written  3 memories -> city/1  {ID_A}",
    "2029-12-30 09:58:12  failed  2 memories: merge lost distinguishing values: 2029-12-01",
    "2029-12-29 08:00:00  skipped  2 memories: checks_required: a required regression suite "
    "covers city/9",
    "2029-12-28 08:00:00  written  2 memories -> city/2: merged rows left live: changed since "
    "the read",
]


def _runs(count: int = 4) -> dict[str, Any]:
    return ConsolidationsListOutput(rows=_RAN[:count]).model_dump(mode="json")


def _batch(queue_id: str, status: str, **more: Any) -> dict[str, Any]:
    fields = {
        "queue_id": queue_id,
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "status": status,
        "attempts": 1,
        "message_count": 40,
        "content_chars": 9000,
        "written": 6,
        "last_error": "",
        "enqueued_at": datetime(2029, 12, 30, 9),
    }
    return {**fields, **more}


_FAILED = _batch(
    "q-1",
    "failed",
    user_id="u-1",
    attempts=3,
    message_count=12,
    written=0,
    # Only the first line of an error is printed.
    last_error="unreachable: ProviderError\n  at provider.call",
    enqueued_at=datetime(2029, 12, 30, 10),
)
BATCH_LINES = [
    "2029-12-30T10:00:00  failed  q-1  bot, user u-1  attempts 3, 12 messages, 0 written: "
    "unreachable: ProviderError",
    "2029-12-30T09:00:00  done  q-2  bot  attempts 1, 40 messages, 6 written",
]


def _batches(*batches: dict[str, Any], pending: int = 0, failed: int = 0) -> dict[str, Any]:
    return MemoryExtractionStatusOutput(
        batches=list(batches), pending=pending, failed=failed
    ).model_dump(mode="json")


_QUEUE = _batches(_FAILED, _batch("q-2", "done"), failed=1)


def test_health_sends_the_namespace_and_only_what_was_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A flag nobody gave sends no field, so the window and the list size stay the op's
    defaults; each flag is sent under its own field."""
    wire = _wired(monkeypatch, tmp_path, _Server(health=_report()))
    assert _run(capsys, "health")[0] == 0
    assert _run(capsys, "health", "--window-days", "90")[0] == 0
    assert _run(capsys, "health", "--out-of-date")[0] == 0
    assert wire.calls == [
        (HEALTH_OP, {**SCOPE, **SESSION}),
        (HEALTH_OP, {**SCOPE, **SESSION, "silent_after_days": 90}),
        (HEALTH_OP, {**SCOPE, **SESSION, "events_only": True}),
    ]


def test_health_prints_the_counts_the_types_and_the_most_recalled_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Server(health=_report()))
    code, out, err = _run(capsys, "health")
    assert (code, err) == (0, "")
    assert out.split("\n") == [*REPORT, ""]
    # A key is its writer's text: a line break in it stays on the key's line.
    broken = _report()
    broken["top_recalled"][1]["memory_key"] = "on\ncall"
    wire.replies[HEALTH_OP] = broken
    code, out, _ = _run(capsys, "health")
    assert code == 0
    assert out.split("\n")[-2] == "  on\\ncall  procedural  recalled 80, used 0, harmed 0, last -"


def test_health_of_an_empty_namespace_prints_zeros_and_no_section(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No live row divides nothing: each share is 0%, and a heading with no entry is not
    printed. One memory and one day are singular."""
    empty = {"live": 0, "recalled_ever": 0, "used_ever": 0, "silent": 0, "silent_older": 0}
    bare = MemoryHealthOutput(**empty, silent_share=0.0, silent_after_days=30)
    wire = _wired(monkeypatch, tmp_path, _Server(health=bare.model_dump(mode="json")))
    code, out, err = _run(capsys, "health")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "team: 0 live memories, window 30 days",
        "  recalled             0 (0%)",
        "  used                 0",
        "  harmed               0",
        "  silent               0 (0%)  not recalled in 30 days",
        "  silent whole window  0 (0%)  older than 30 days and not recalled in them",
        "  expiring in 7 days   0",
        "",
    ]
    one = MemoryHealthOutput(**{**empty, "live": 1}, silent_share=0.0, silent_after_days=1)
    wire.replies[HEALTH_OP] = one.model_dump(mode="json")
    code, out, _ = _run(capsys, "health")
    assert code == 0
    assert out.split("\n")[0] == "team: 1 live memory, window 1 day"
    assert "  silent               0 (0%)  not recalled in 1 day" in out.split("\n")


def test_health_leaves_out_what_the_server_did_not_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A count that could not be read is not printed as 0, and 0 out-of-date memories
    beside a repository that is not checked says so."""
    unread = _report(conflicted=None, store_writes=None, staleness=MemoryHealthStaleness())
    wire = _wired(monkeypatch, tmp_path, _Server(health=unread))
    code, out, _ = _run(capsys, "health")
    assert code == 0
    for label in ("conflicted", "out of date", "saved outside Loom"):
        assert label not in out
    # Sessions that measured no share of saves print no share.
    wire.replies[HEALTH_OP] = _report(store_writes=MemoryHealthStoreWrites(sessions=3))
    assert "saved outside Loom" not in _run(capsys, "health")[1]
    unchecked = MemoryHealthStaleness(event_flagged=0, event_coverage=[ON, PARTIAL])
    wire.replies[HEALTH_OP] = _report(staleness=unchecked)
    assert (
        "  out of date          0  (not every repository is checked: --out-of-date says which)"
        in _run(capsys, "health")[1].split("\n")
    )
    checked = MemoryHealthStaleness(event_flagged=0, event_coverage=[ON])
    wire.replies[HEALTH_OP] = _report(staleness=checked)
    assert "  out of date          0" in _run(capsys, "health")[1].split("\n")
    bound = MemoryHealthStaleness(
        event_flagged=1000, event_flagged_lower_bound=True, event_coverage=[ON]
    )
    wire.replies[HEALTH_OP] = _report(staleness=bound)
    assert "  out of date          1000+  (--out-of-date lists them)" in _run(capsys, "health")[
        1
    ].split("\n")


def test_health_takes_any_other_field_as_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token is typed from the op's body, and a name a flag set is refused before any
    request: a token never names another window or another scope than the flags."""
    wire = _wired(monkeypatch, tmp_path, _Server(health=_report()))
    assert _run(capsys, "health", "top_k=20", "correction_weeks=4")[0] == 0
    assert wire.bodies == [{**SCOPE, **SESSION, "top_k": 20, "correction_weeks": 4}]
    for args, field in (
        (("--window-days", "90", "silent_after_days=30"), "silent_after_days"),
        (("--out-of-date", "events_only=false"), "events_only"),
        (("namespace=other",), "namespace"),
        (("org=other",), "org"),
    ):
        code, out, err = _run(capsys, "health", *args)
        assert (code, out) == (2, "")
        assert err.startswith("loom memory health: ") and field in err
    with pytest.raises(SystemExit) as ei:
        _run(capsys, "health", "tok_k=1")
    assert ei.value.code == 2
    assert len(wire.calls) == 1


def test_out_of_date_lists_each_memory_with_its_two_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The flag and the token print the same list, and the two commands of a row read the
    org, the server and the profile the list was read in. No memory's text is printed."""
    wire = _wired(monkeypatch, tmp_path, _Server(health=_events()))
    code, out, err = _run(capsys, "health", "--out-of-date")
    assert (code, err) == (0, "")
    assert out.split("\n") == [*_listed(), ""]
    code, out, err = _run(capsys, "health", "events_only=true")
    assert (code, err) == (0, "")
    assert out.split("\n") == [*_listed(), ""]
    code, out, _ = _run(capsys, "health", "--out-of-date", "--server", "http://example.invalid")
    assert code == 0
    assert out.split("\n") == [*_listed(" --org acme --server http://example.invalid"), ""]
    # An org named by a token is the org the list was read in.
    code, out, _ = _run(capsys, "health", "--out-of-date", "org=acme", org=False)
    assert code == 0
    assert wire.bodies[-1] == {**SCOPE, **SESSION, "events_only": True}
    assert out.split("\n") == [*_listed(), ""]
    # A run with `--profile` needs a stored session, so the lines are rendered directly.
    args = argparse.Namespace(namespace="team", server=None, profile="my work")
    lines = cli_memory_health.render_out_of_date(_events(), args, {"events_only": True})
    assert lines == _listed(" --profile 'my work'")


def test_out_of_date_says_how_many_it_shows_of_how_many(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The count is the server's, a lower bound marked, and a list shorter than it says
    it is cut."""
    cut = _events(
        event_flagged=1000,
        event_flagged_lower_bound=True,
        event_flagged_rows=_STALE,
        event_coverage=[ON],
    )
    _wired(monkeypatch, tmp_path, _Server(health=cut))
    code, out, _ = _run(capsys, "health", "--out-of-date")
    lines = out.split("\n")
    assert code == 0
    assert lines[0] == "1000+ out of date in team, showing the newest 2"
    # Every repository is checked: the list ends with the fixed line alone.
    assert "not every repository is checked:" not in lines and lines[-2] == SIGN


def test_no_out_of_date_memory_says_what_was_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty list says whether anything was checked: no reference to a readable
    repository, every repository checked, or one that is not."""
    wire = _wired(monkeypatch, tmp_path, _Server(health=_events(event_flagged=0)))
    code, out, err = _run(capsys, "health", "--out-of-date")
    assert (code, err) == (0, "")
    assert out == "No memory in team names a PR or issue in a repository you can read.\n"
    wire.replies[HEALTH_OP] = _events(event_coverage=[ON])
    code, out, err = _run(capsys, "health", "--out-of-date")
    assert (code, out, err) == (0, "No memory in team is out of date.\n", "")
    wire.replies[HEALTH_OP] = _events(event_coverage=[ON, PARTIAL])
    code, out, err = _run(capsys, "health", "--out-of-date")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "No memory in team was found out of date, and not every repository is checked:",
        f"  {PARTIAL_LINE}",
        "",
    ]


def test_a_server_a_release_behind_does_not_read_as_nothing_out_of_date(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that did not apply `events_only` answers its report, with no event field:
    the command says the list is not served and exits 1, with `--json` too."""
    older = _report()
    for name in ("conflicted", "store_writes", "user_corrections"):
        del older[name]
    for name in [n for n in older["staleness"] if n.startswith(("event_", "upstream_"))]:
        del older["staleness"][name]
    older["ignored_args"] = ["events_only"]
    _wired(monkeypatch, tmp_path, _Server(health=older))
    code, out, err = _run(capsys, "health", "--out-of-date")
    assert (code, out) == (1, "")
    assert err.split("\n") == [BEHIND, "not applied by the server: events_only", ""]
    code, out, err = _run(capsys, "health", "--out-of-date", "--json")
    assert (code, err) == (1, f"{BEHIND}\n")
    assert json.loads(out) == older


def test_out_of_date_memories_that_could_not_be_read_exit_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read of the events that failed leaves the event fields at their defaults: that
    is not an empty list."""
    unread = _events(event_flagged=0)
    unread["degraded"] = ["memory.health: events_unread (TimeoutError)"]
    _wired(monkeypatch, tmp_path, _Server(health=unread))
    code, out, err = _run(capsys, "health", "--out-of-date")
    assert (code, out) == (1, "")
    assert err.split("\n") == [
        UNREAD,
        "degraded: memory.health: events_unread (TimeoutError)",
        "",
    ]


def test_consolidations_prints_one_line_a_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run's reason is printed whenever it has one, a written run's included; the nil
    id of a run that wrote no summary is not printed; a list as long as the limit sent
    says it may be cut."""
    wire = _wired(monkeypatch, tmp_path, _Server(consolidations=_runs()))
    code, out, err = _run(capsys, "consolidations")
    assert (code, err) == (0, "")
    assert out.split("\n") == [*RUN_LINES, "4 runs", ""]
    code, out, _ = _run(capsys, "consolidations", "--limit", "100")
    assert (code, out.split("\n")[-2]) == (0, "4 runs")
    code, out, _ = _run(capsys, "consolidations", "--limit", "4")
    assert (code, out.split("\n")[-2]) == (0, f"the newest 4 runs{CUT}")
    assert wire.calls == [(RUNS_OP, {**SCOPE, **SESSION, "limit": limit}) for limit in (50, 100, 4)]
    wire.replies[RUNS_OP] = _runs(1)
    code, out, _ = _run(capsys, "consolidations")
    assert (code, out.split("\n")) == (0, [RUN_LINES[0], "1 run", ""])
    # The command takes no field token: its op has no other field the handler reads.
    with pytest.raises(SystemExit) as ei:
        _run(capsys, "consolidations", "limit=5")
    assert ei.value.code == 2
    assert len(wire.calls) == 4


def test_no_consolidation_run_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server(consolidations=_runs(0)))
    code, out, err = _run(capsys, "consolidations")
    assert (code, out, err) == (0, "No consolidation has run in team.\n", "")


def test_extractions_lists_every_agents_batches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The session's own agent name would keep the list to that agent's batches: the
    command asks for every agent's. Of an error only its first line is printed."""
    wire = _wired(monkeypatch, tmp_path, _Server(extractions=_QUEUE))
    code, out, err = _run(capsys, "extractions")
    assert (code, err) == (0, "")
    assert wire.calls == [(BATCHES_OP, {**SCOPE, **SESSION, "agent": "*", "limit": 50})]
    assert out.split("\n") == [*BATCH_LINES, "2 batches: 0 waiting, 1 failed", ""]
    waiting = _batch("q-3", "pending", session_id="s-9", attempts=0, written=0, enqueued_at=None)
    wire.replies[BATCHES_OP] = _batches(waiting, pending=1)
    code, out, _ = _run(capsys, "extractions")
    assert code == 0
    assert out.split("\n") == [
        "-  pending  q-3  bot, session s-9  attempts 0, 40 messages, 0 written",
        "1 batch: 1 waiting, 0 failed",
        "",
    ]


def test_extractions_filters_by_status_and_takes_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token names one agent or one batch and is sent in place of `*`; a name set by a
    flag and by a token is refused before any request."""
    wire = _wired(monkeypatch, tmp_path, _Server(extractions=_QUEUE))
    assert _run(capsys, "extractions", "--status", "failed")[0] == 0
    assert _run(capsys, "extractions", "queue_id=q-1", "agent=bot")[0] == 0
    code, out, _ = _run(capsys, "extractions", "--limit", "2")
    assert code == 0
    assert out.split("\n")[-2] == f"the newest 2 batches: 0 waiting, 1 failed{CUT}"
    listing = {**SCOPE, **SESSION, "agent": "*", "limit": 50}
    assert wire.bodies == [
        {**listing, "status": "failed"},
        {**listing, "queue_id": "q-1", "agent": "bot"},
        {**listing, "limit": 2},
    ]
    with pytest.raises(SystemExit) as ei:
        _run(capsys, "extractions", "--status", "nosuch")
    assert ei.value.code == 2
    capsys.readouterr()
    for args, field in (
        (("--status", "failed", "status=done"), "status"),
        (("--limit", "5", "limit=6"), "limit"),
    ):
        code, out, err = _run(capsys, "extractions", *args)
        assert (code, out) == (2, "")
        assert err.startswith("loom memory extractions: ") and field in err
    assert len(wire.calls) == 3
    wire.replies[BATCHES_OP] = _batches()
    for narrowed in (("--status", "failed"), ("queue_id=q-9",), ("agent=bot",), ("user_id=u-1",)):
        code, out, err = _run(capsys, "extractions", *narrowed)
        assert (code, out, err) == (0, "No extraction batch matches.\n", "")
    code, out, err = _run(capsys, "extractions")
    assert (code, err) == (0, "")
    assert out == "No transcript was queued for extraction in team.\n"


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("health", ()),
        ("health", ("--out-of-date",)),
        ("consolidations", ()),
        ("extractions", ()),
    ],
)
def test_json_prints_the_answer_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    args: tuple[str, ...],
) -> None:
    replies = {"health": _events() if args else _report()}
    replies |= {"consolidations": _runs(), "extractions": _QUEUE}
    _wired(monkeypatch, tmp_path, _Server(**replies))
    code, out, err = _run(capsys, command, *args, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == replies[command]


@pytest.mark.parametrize("command", ["health", "consolidations", "extractions"])
def test_the_servers_notes_go_to_standard_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """What the server did not apply and what it could not read follow the text, on
    standard error; `--json` prints none, since the answer holds them."""
    replies = {"health": _report(), "consolidations": _runs(), "extractions": _QUEUE}
    wire = _wired(monkeypatch, tmp_path, _Server(**replies))
    _, plain, _ = _run(capsys, command)
    noted = {
        **replies[command],
        "ignored_args": ["correction_weeks"],
        "degraded": ["memory.health: store_writes_unread (TimeoutError)"],
    }
    wire.replies[_OPS[command]] = noted
    code, out, err = _run(capsys, command)
    assert (code, out) == (0, plain)
    assert err.split("\n") == [
        "not applied by the server: correction_weeks",
        "degraded: memory.health: store_writes_unread (TimeoutError)",
        "",
    ]
    assert err.split("\n")[:-1] == cli_output.notes(noted)
    code, out, err = _run(capsys, command, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == noted


def test_a_refusal_is_printed_as_the_server_words_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused call exits 1 with the server's code and message and, for a field out of
    its bounds, the field and what the server says of it."""
    wire = _wired(monkeypatch, tmp_path, _Server(health=_report(), consolidations=_runs()))
    wire.status = 403
    wire.replies[HEALTH_OP] = {
        "detail": {"code": "FORBIDDEN", "message": "viewer role required on acme/team"}
    }
    code, out, err = _run(capsys, "health")
    assert (code, out) == (1, "")
    assert err.startswith("loom memory: ") and "viewer role required on acme/team" in err
    wire.status = 422
    wire.replies[RUNS_OP] = {
        "detail": {
            "code": "VALIDATION_FAILED",
            "message": "request body failed validation",
            "errors": [
                {
                    "type": "less_than_equal",
                    "loc": ["limit"],
                    "msg": "Input should be less than or equal to 500",
                }
            ],
        }
    }
    code, out, err = _run(capsys, "consolidations", "--limit", "500")
    assert (code, out) == (1, "")
    assert err.startswith("loom memory: ")
    assert "limit: Input should be less than or equal to 500" in err


def test_the_help_names_the_three_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "health", "--help"])
    printed = " ".join(capsys.readouterr().out.split())
    assert ei.value.code == 0
    assert "loom memory health --namespace team --out-of-date" in printed
    assert "loom memory consolidations --namespace team --limit 100" in printed
    assert "loom memory extractions --namespace team --status failed" in printed
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "--help"])
    printed = " ".join(capsys.readouterr().out.split())
    assert ei.value.code == 0
    for sentence in (
        "print a namespace's memory health report, or with --out-of-date its out-of-date memories",
        "list a namespace's consolidation runs, newest first",
        "list a namespace's deferred extraction batches, newest first",
    ):
        assert sentence in printed


def test_the_fields_the_commands_read_are_fields_of_the_ops() -> None:
    """A field the wire renames fails here, where the command that reads it is named."""
    (batch,) = get_args(MemoryExtractionStatusOutput.model_fields["batches"].annotation)
    read: list[tuple[Any, tuple[str, ...]]] = [
        (
            MemoryHealthOutput,
            (
                "live",
                "recalled_ever",
                "used_ever",
                "harmed_ever",
                "silent",
                "silent_older",
                "silent_share",
                "silent_after_days",
                "by_type",
                "top_recalled",
                "staleness",
                "conflicted",
                "store_writes",
            ),
        ),
        (
            MemoryHealthStaleness,
            (
                "expiring_7d",
                "event_flagged",
                "event_flagged_lower_bound",
                "event_flagged_rows",
                "event_coverage",
            ),
        ),
        (MemoryHealthTypeRow, ("memory_type", "live", "recalled")),
        (
            MemoryHealthTopRow,
            ("memory_key", "memory_type", "recall_count", "used_count", "harm_count")
            + ("last_recalled_at",),
        ),
        (MemoryHealthStoreWrites, ("native_share", "sessions")),
        (EventStaleSample, ("memory_key", "memory_id", "phrase", "by")),
        (EventCoverage, ("state", "line")),
        (ConsolidationsListOutput, ("rows",)),
        (
            ConsolidationRunRow,
            ("ran_at", "status", "cluster_size", "output_memory_key", "output_memory_id")
            + ("failure_reason",),
        ),
        (MemoryExtractionStatusOutput, ("batches", "pending", "failed")),
        (
            batch,
            ("enqueued_at", "status", "queue_id", "agent", "user_id", "session_id")
            + ("attempts", "message_count", "written", "last_error"),
        ),
        (MemoryHealthInput, ("silent_after_days", "events_only")),
        (ConsolidationsListInput, ("limit",)),
        (MemoryExtractionStatusInput, ("status", "limit", "agent")),
    ]
    for model, names in read:
        assert set(names) <= set(model.model_fields), model.__name__
