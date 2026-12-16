"""`loom history revisions` and `loom history compare` (the Python SDK's commands), and
`--also-namespace` of `loom history run`: the revisions of one item that reads were
served, two of them compared by their runs, and what a run was served from other
namespaces.

These tests fail when a flag is sent under another field or with a default nobody gave,
when a version is sent as a number, when a task-set field typed without `task_set.` is
sent as the call's own identity, when a token overrides a flag or names another scope,
when a line of a listing or a comparison loses a count or a mark, when a stored control
character reaches the terminal, when an answer that names no item or no version exits
0, when a list the server made without the namespaces named is printed, when a refusal
exits 0 or hides the server's code, and when a note of the answer reaches standard
output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pydantic
import pytest
from loom import cli, cli_history, cli_history_served, cli_output

from server.tasks.api.models_revision import (
    RunCompareRevisionsCost,
    RunCompareRevisionsInput,
    RunCompareRevisionsInterval,
    RunCompareRevisionsOutput,
    RunCompareRevisionsSide,
    RunCompareRevisionsSideValues,
    RunCompareRevisionsValue,
    RunCompareRevisionsValues,
    RunRevisionRunsInput,
    RunRevisionRunsOutput,
    RunRevisionRunsReport,
    RunRevisionRunsReports,
    RunRevisionRunsRevision,
)
from server.tasks.api.models_run import (
    RunRelianceInput,
    RunRelianceItem,
    RunRelianceOutput,
    RunRelianceRevision,
)
from tests.unit.cli_commands import parsed, session_of
from tests.unit.test_cli_curator import _wired
from tests.unit.test_cli_history import COVERAGE

BEARER = "private-admin-bearer"
SCOPE = {"org": "acme", "namespace": "team"}
# What `agent.call` stamps on a call; `run.reliance` is sent by the run client, bare.
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
REVISIONS, COMPARE = cli_history_served.REVISIONS_OP, cli_history_served.COMPARE_OP
RELIANCE = "run.reliance"
SINCE, UNTIL = "2030-01-01T00:00:00Z", "2030-02-01T00:00:00Z"
FIRST, LAST = "2030-01-02T08:00:00Z", "2030-01-09T17:30:00Z"
SERVED_AT = f"served {FIRST} to {LAST}"
V1, V2, V3 = "1893402000000000000", "1893488400000000000", "1893488400000000256"
V4 = "1893574800000000000"
LISTED = "3 revisions of deploy_window were served in the window."
COMPARED = "The baseline passed 8 of 10 graded runs and the compared revision 3 of 6."
NOTE = "A difference between the two sides is an association, not a cause."
RUN_SUMMARY = "Receipts as recorded now in namespace team: complete."
NOT_READ = (
    "loom history run: the server did not read namespaces, so this is not an answer for "
    "what was asked\n"
)
VERSIONS = (
    "loom history compare: BASELINE and COMPARED are versions of 1 to 20 digits, as a "
    "line of loom history revisions prints them\n"
)


def _revision(*versions: str, **more: Any) -> RunRevisionRunsRevision:
    """One served revision of a listing: five runs, three of them graded pass."""
    fields = {
        "versions": list(versions),
        "comparable": bool(versions),
        "revision_recorded": True,
        "first_served_at": FIRST,
        "last_served_at": LAST,
        "receipts": 12,
        "unlabelled_receipts": 0,
        "runs": 5,
        "runs_readable": 5,
        "grades": {"pass": 3, "fail": 1, "ungraded": 1},
        "session_runs": 0,
        "readers": 2,
        "statement": "Served 12 times to 5 runs.",
        **more,
    }
    return RunRevisionRunsRevision(**fields)


def _values(*top: tuple[str, int], other: int = 0) -> RunCompareRevisionsValues:
    held = [RunCompareRevisionsValue(value=value, runs=runs) for value, runs in top]
    return RunCompareRevisionsValues(top=held, other=other)


def _side(
    *versions: str,
    grades: tuple[int, int, int],
    share: tuple[float, float, float] | None,
    model: RunCompareRevisionsValues,
) -> RunCompareRevisionsSide:
    """One side of a comparison: its runs by grade (pass, fail, ungraded), its pass share
    with the interval's bounds, and the models of its runs."""
    return RunCompareRevisionsSide(
        versions=list(versions),
        runs=sum(grades),
        grades=dict(zip(("pass", "fail", "ungraded"), grades, strict=True)),
        pass_share=share[0] if share else None,
        pass_share_interval=(
            RunCompareRevisionsInterval(low=share[1], high=share[2]) if share else None
        ),
        values=RunCompareRevisionsSideValues(
            agent=_values(("support", sum(grades))),
            environment=_values(),
            model=model,
            consumer=_values(),
        ),
        runs_examined=sum(grades),
        cost=RunCompareRevisionsCost(),
    )


BASELINE_SIDE = _side(
    V2,
    grades=(8, 2, 2),
    share=(0.8, 0.4902, 0.9433),
    model=_values(("m-large", 9), ("m-small", 2), other=1),
)
COMPARED_SIDE = _side(
    V4,
    "1893574800000000256",
    grades=(3, 3, 3),
    share=(0.5, 0.1876, 0.8124),
    model=_values(("m-large", 5), ("", 4)),
)
UNGRADED = {"grades": (0, 0, 4), "share": None, "model": _values(("m-large", 4))}


def _item(namespace: str, **more: Any) -> RunRelianceItem:
    fields = {
        "kind": "memory",
        "key": "deploy_window",
        "state": "returned",
        "revisions": [RunRelianceRevision(versions=[V2])],
        "last_served_at": "2029-12-30T10:00:05.000Z",
        **more,
    }
    return RunRelianceItem(namespace=namespace, **fields)


ITEM_LINE = (
    f"memory  deploy_window  returned{{}}  versions {V2}  last served 2029-12-30T10:00:05.000Z"
)


class _Server:
    """A deployment's `run.revision_runs`, `run.compare_revisions` and `run.reliance`.
    Each body is read through the operation's input model and kept, and each answer is
    its output model's. `listing` and `comparison` lay fields over the answers of the
    first two, which name the item the call named; `items` is what `run.reliance`
    lists and `run_namespace` the namespace its coverage names, the run's as the server
    resolved it; `extra` holds the keys the transport adds to an answer (`ignored_args`,
    `degraded`); `refusal` refuses every call."""

    def __init__(self) -> None:
        self.listing: dict[str, Any] = {}
        self.comparison: dict[str, Any] = {}
        self.items: list[RunRelianceItem] = []
        self.run_namespace = "team"
        self.extra: dict[str, Any] = {}
        self.refusal: tuple[int, Any] | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: list[dict[str, Any]] = []

    def _answer(self, op: str, body: dict[str, Any]) -> pydantic.BaseModel:
        window = {"since": SINCE, "until": UNTIL}
        if op == REVISIONS:
            asked = RunRevisionRunsInput.model_validate(body)
            item = {"kind": asked.kind, "key": asked.key}
            fields = {"found": True, **item, **window, "statement": LISTED, **self.listing}
            return RunRevisionRunsOutput(**fields)
        if op == COMPARE:
            named = RunCompareRevisionsInput.model_validate(body)
            fields = {
                "found": True,
                "kind": named.kind,
                "key": named.key,
                **window,
                "baseline": BASELINE_SIDE,
                "compared": COMPARED_SIDE,
                "cost_not_included": ["extraction"],
                "shared_preparation": "not attributed",
                "statement": COMPARED,
                "note": NOTE,
                **self.comparison,
            }
            return RunCompareRevisionsOutput(**fields)
        assert op == RELIANCE, op
        RunRelianceInput.model_validate(body)
        return RunRelianceOutput(found=True, items=self.items)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        if op != RELIANCE:
            # The session's own identity rides a call of `agent.call`; the rest is what
            # the command sent.
            session = {name: body.pop(name) for name in SESSION}
            assert session == SESSION, session
        self.calls.append((op, body))
        if self.refusal:
            return httpx.Response(self.refusal[0], json={"detail": self.refusal[1]})
        answer = self._answer(op, body).model_dump(mode="json")
        if op == RELIANCE:
            covered = {"namespace": self.run_namespace, "summary": RUN_SUMMARY}
            answer["coverage"] = {**COVERAGE, **covered}
        self.answers.append({**answer, **self.extra})
        return httpx.Response(200, json=self.answers[-1])


def _run(
    capsys: pytest.CaptureFixture[str], *args: str, tail: tuple[str, ...] = ()
) -> tuple[int, str, str]:
    """Run `loom history <args> --namespace team --org acme <tail>`."""
    code = cli.main(["history", *args, "--namespace", "team", "--org", "acme", *tail])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    return _wired(monkeypatch, tmp_path, _Server())


def test_revisions_sends_each_flag_as_its_field(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a flag nobody gave is sent with a default, when a flag reaches the op
    under another field, or when a report is sent beside a key or a kind."""
    code, _, err = _run(capsys, "revisions", "deploy_window")
    assert (code, err) == (0, "")
    assert server.calls == [(REVISIONS, {**SCOPE, "key": "deploy_window"})]

    window = ("--since", SINCE, "--until", UNTIL, "--limit", "20")
    others = ("--run-namespace", "alice-home", "--run-namespace", "@me")
    code, _, err = _run(
        capsys, "revisions", "doc://runbook", "--kind", "document", *window, *others
    )
    assert (code, err) == (0, "")
    assert server.calls[-1] == (
        REVISIONS,
        {
            **SCOPE,
            "key": "doc://runbook",
            "kind": "document",
            "since": SINCE,
            "until": UNTIL,
            "limit": 20,
            "run_namespaces": ["alice-home", "@me"],
        },
    )

    server.listing = {"kind": "memory", "key": "deploy_window"}
    code, _, err = _run(capsys, "revisions", "--report", "r1")
    assert (code, err) == (0, "")
    assert server.calls[-1] == (REVISIONS, {**SCOPE, "report_id": "r1"})


def test_revisions_prints_one_line_a_revision(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a line loses a count, when a revision with no version is printed as
    one that can be compared, when `elsewhere` or `ambiguous` is printed at 0 or left out
    above it, when a control character of a stored key reaches the terminal, or when the
    statement is not the last line."""
    both = _revision(V2, V3, runs=7, runs_elsewhere=2)
    one = _revision(V1, receipts=4, runs=3, grades={"pass": 1, "ungraded": 1}, runs_ambiguous=1)
    by_content = _revision(receipts=2, runs=1, grades={"pass": 0, "fail": 0, "ungraded": 1})
    unrecorded = _revision(revision_recorded=False, receipts=1, runs=0, grades={})
    server.listing = {"revisions": [both, one, by_content, unrecorded], "revisions_total": 4}

    code, out, err = _run(capsys, "revisions", "deploy\nwindow")

    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "memory  deploy\\nwindow",
        f"{V2}+{V3}  reads 12  runs 7  pass 3  fail 1  ungraded 1  elsewhere 2  {SERVED_AT}",
        f"{V1}  reads 4  runs 3  pass 1  fail 0  ungraded 1  ambiguous 1  {SERVED_AT}",
        f"by content  reads 2  runs 1  pass 0  fail 0  ungraded 1  {SERVED_AT}",
        f"not recorded  reads 1  runs 0  pass 0  fail 0  ungraded 0  {SERVED_AT}",
        "compare two: loom history compare 'deploy\\nwindow' BASELINE COMPARED --namespace team "
        "--org acme",
        LISTED,
        "",
    ]

    # A document's command names its kind.
    _, out, _ = _run(capsys, "revisions", "doc://runbook", "--kind", "document")
    assert out.splitlines()[0] == "document  doc://runbook"
    assert out.splitlines()[-2] == (
        "compare two: loom history compare doc://runbook BASELINE COMPARED --namespace team "
        "--kind document --org acme"
    )
    # One revision with a version has nothing to be compared with.
    server.listing = {"revisions": [both, by_content, unrecorded], "revisions_total": 3}
    _, out, _ = _run(capsys, "revisions", "deploy_window")
    assert len(out.splitlines()) == 5 and "compare two" not in out


def test_revisions_marks_the_reported_and_the_resolving_revision(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the revision a report names or the one that resolved it is not marked,
    when a version two listed revisions hold marks one of them, when the tie the op made
    by content is passed over for the version, or when a listing by key is marked."""
    item = {"kind": "memory", "key": "deploy_window"}
    report = RunRevisionRunsReport(
        report_id="r1", state="resolved", target_version=V1, resolution_revision=V3
    )
    server.listing = {**item, "report": report, "revisions": [_revision(V2, V3), _revision(V1)]}
    code, out, err = _run(capsys, "revisions", "--report", "r1")
    assert (code, err) == (0, "")
    assert out.splitlines()[:3] == [
        "memory  deploy_window",
        f"{V2}+{V3}  reads 12  runs 5  pass 3  fail 1  ungraded 1  {SERVED_AT}  resolved here",
        f"{V1}  reads 12  runs 5  pass 3  fail 1  ungraded 1  {SERVED_AT}  reported",
    ]

    # Two listed revisions hold the version the report named: neither is marked.
    server.listing["revisions"] = [_revision(V1, V3), _revision(V1)]
    _, out, _ = _run(capsys, "revisions", "--report", "r1")
    assert [line.endswith("reported") for line in out.splitlines()[1:3]] == [False, False]
    assert out.splitlines()[1].endswith("  resolved here")

    # The op tied the report to a revision by its content: that revision is marked, not
    # the one that holds the version the report named.
    tied = RunRevisionRunsReports(open=1, closed=0, ids=["r0", "r1"])
    server.listing["revisions"] = [_revision(V2, reports=tied), _revision(V1)]
    _, out, _ = _run(capsys, "revisions", "--report", "r1")
    assert [line.endswith("  reported") for line in out.splitlines()[1:3]] == [True, False]

    # A listing by key names no report, whatever its revisions hold.
    server.listing = {"revisions": [_revision(V2, reports=tied), _revision(V1)]}
    _, out, _ = _run(capsys, "revisions", "deploy_window")
    assert "reported" not in out and "resolved here" not in out


def test_a_report_that_opens_no_item_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a report that names no item prints an empty listing and exits 0, or
    when the op's sentence is lost."""
    said = "No problem report with this id is readable here."
    for reason in ("report_not_found", "report_names_no_item", "report_names_a_mirrored_copy"):
        server.listing = {
            "found": False,
            "kind": "",
            "key": "",
            "reason": reason,
            "statement": said,
        }
        code, out, err = _run(capsys, "revisions", "--report", "r1")
        assert (code, out, err) == (1, "", f"loom history revisions: {said}\n")
        code, out, err = _run(capsys, "revisions", "--report", "r1", "--json")
        assert (code, err) == (1, f"loom history revisions: {said}\n")
        assert json.loads(out) == server.answers[-1] and json.loads(out)["reason"] == reason


def test_an_item_with_no_served_read_prints_the_statement_and_exits_0(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an item the record holds no read of is an error, or prints a head
    line that says the item exists."""
    said = "The record holds no served read of deploy_window in the window."
    server.listing = {"found": False, "statement": said}
    code, out, err = _run(capsys, "revisions", "deploy_window")
    assert (code, out, err) == (0, said + "\n", "")


def test_a_cut_listing_says_how_to_reach_the_rest(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a listing that leaves revisions out reads as the whole of them."""
    ten = [_revision(str(int(V1) + n)) for n in range(10)]
    server.listing = {"revisions": ten, "revisions_total": 14, "truncated": True}
    code, out, err = _run(capsys, "revisions", "deploy_window")
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert len(lines) == 14 and lines[-1] == LISTED and lines[-2].startswith("compare two: ")
    assert lines[11] == (
        "4 more revisions were served in this window: raise --limit (at most 50), or name "
        "an earlier --until"
    )
    server.listing["revisions_total"] = 11
    _, out, _ = _run(capsys, "revisions", "deploy_window")
    assert out.splitlines()[11].startswith("1 more revision was served in this window: ")

    # More revisions than one read counts.
    server.listing["revisions_total"] = None
    _, out, _ = _run(capsys, "revisions", "deploy_window")
    assert out.splitlines()[11] == (
        "more revisions were served in this window than one read takes: name a shorter "
        "window with --since and --until"
    )
    # A listing that holds every revision says neither.
    server.listing["revisions_total"] = 10
    _, out, _ = _run(capsys, "revisions", "deploy_window")
    assert len(out.splitlines()) == 13 and "more revision" not in out


def test_revisions_usage_errors_send_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a call the op refuses for how it names the item is sent."""
    neither = "loom history revisions: name the item by KEY, or a report by --report\n"
    both = (
        "loom history revisions: name the item by KEY and --kind, or a report by --report, "
        "not both\n"
    )
    assert _run(capsys, "revisions") == (2, "", neither)
    assert _run(capsys, "revisions", "--kind", "skill") == (2, "", neither)
    assert _run(capsys, "revisions", "deploy_window", "--report", "r1") == (2, "", both)
    assert _run(capsys, "revisions", "--report", "r1", "--kind", "document") == (2, "", both)
    assert server.calls == []


def test_compare_sends_the_versions_as_text_and_the_task_set_from_tokens(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a version is sent as a number, which a JSON reader rounds, when a
    task-set token is not appended to its list, when an empty value is dropped, or when
    a call with no token sends a task set."""
    named = ("compare", "metric/active-users", V2, V4)
    tokens = ("task_set.model=m-large", "task_set.model=m-small", "task_set.agent=")
    code, _, err = _run(capsys, *named, tail=tokens)
    assert (code, err) == (0, "")
    sent = {**SCOPE, "key": "metric/active-users", "baseline": V2, "compared": V4}
    assert server.calls == [
        (COMPARE, {**sent, "task_set": {"model": ["m-large", "m-small"], "agent": [""]}})
    ]

    window = ("--since", SINCE, "--until", UNTIL)
    others = ("--run-namespace", "alice-home", "--run-namespace", "@me")
    code, _, err = _run(capsys, *named, "--kind", "document", *window, *others)
    assert (code, err) == (0, "")
    assert server.calls[-1] == (
        COMPARE,
        {
            **sent,
            "kind": "document",
            "since": SINCE,
            "until": UNTIL,
            "run_namespaces": ["alice-home", "@me"],
        },
    )
    # The parser names the op its tokens belong to.
    args = cli.build_parser("loom").parse_args(["history", *named, "--namespace", "team"])
    assert args.tokens_op == COMPARE


def test_compare_prints_both_sides_and_what_differs(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a side loses a count, its share or its interval, when a field the op
    says differs is not printed with each side's values, when the runs that recorded no
    value or the runs of other values are left out, or when the note is not the last
    line."""
    server.comparison = {"differs": ["model"]}
    code, out, err = _run(capsys, "compare", "metric/active-users", V2, V4)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "memory  metric/active-users",
        f"baseline  {V2}  runs 12  pass 8  fail 2  ungraded 2  pass share 0.8 (0.4902 to 0.9433)",
        f"compared  {V4}+1893574800000000256  runs 9  pass 3  fail 3  ungraded 3  "
        "pass share 0.5 (0.1876 to 0.8124)",
        "differs in model  baseline: m-large 9, m-small 2, other 1  "
        "compared: m-large 5, (none recorded) 4",
        COMPARED,
        NOTE,
        "",
    ]
    # The command prints the op's numbers and adds none: no difference of the shares.
    assert "0.3" not in out

    # A stored value never drives the terminal.
    hostile = _side(V4, grades=(1, 0, 0), share=(1.0, 0.2065, 1.0), model=_values(("m\x1b[31m", 1)))
    server.comparison = {"differs": ["model"], "compared": hostile, "key": "k\x07"}
    _, out, _ = _run(capsys, "compare", "metric/active-users", V2, V4)
    assert "\x1b" not in out and "\x07" not in out and "m\\x1b[31m 1" in out


def test_compare_says_when_a_side_has_no_graded_run(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a side with no graded run prints a share, or when the reader is not
    told that the two shares cannot be compared."""
    server.comparison = {"compared": _side(V4, **UNGRADED)}
    code, out, err = _run(capsys, "compare", "deploy_window", V2, V4)
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[2] == f"compared  {V4}  runs 4  pass 0  fail 0  ungraded 4  no pass share"
    assert lines[3:] == ["no pass share to compare: compared has no graded run", COMPARED, NOTE]

    server.comparison = {"baseline": _side(V2, **UNGRADED), "compared": _side(V4, **UNGRADED)}
    _, out, _ = _run(capsys, "compare", "deploy_window", V2, V4)
    lines = out.splitlines()
    assert lines[1].endswith("  no pass share") and lines[2].endswith("  no pass share")
    assert lines[3] == "no pass share to compare: neither side has a graded run"

    server.comparison = {}
    _, out, _ = _run(capsys, "compare", "deploy_window", V2, V4)
    assert "no pass share" not in out and len(out.splitlines()) == 5


def test_compare_of_a_version_the_record_does_not_hold_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a comparison of a version no served read holds exits 0, prints a
    comparison, or does not say how to list the versions."""
    said = f"The record holds no read of version {V4} of deploy_window in the window."
    missing = {"found": False, "baseline": None, "compared": None, "missing": ["compared"]}
    server.comparison = {**missing, "statement": said}
    listing = (
        "  list the versions with: loom history revisions deploy_window --namespace team --org acme"
    )
    code, out, err = _run(capsys, "compare", "deploy_window", V2, V4)
    assert (code, out) == (1, "")
    assert err.splitlines() == [f"loom history compare: {said}", listing]
    code, out, err = _run(capsys, "compare", "deploy_window", V2, V4, "--json")
    assert code == 1 and json.loads(out) == server.answers[-1]
    assert err.splitlines() == [f"loom history compare: {said}", listing]
    _, _, err = _run(capsys, "compare", "doc://runbook", "3", "4", "--kind", "document")
    assert err.splitlines()[1] == (
        "  list the versions with: loom history revisions doc://runbook --namespace team "
        "--kind document --org acme"
    )


def test_the_commands_of_revisions_and_compare_carry_the_session_options(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the `compare` command a listing names, or the `revisions` command a
    refused comparison names, leaves out the `--org` and `--server` the run was given:
    copied, it reads the served record of the default session's server and org. Fails
    too when a renderer or a run given no session option prints one."""
    given = ("acme", "https://loom.example", None)
    tail = ("--server", "https://loom.example")
    both = _revision(V2, V3, runs=7, runs_elsewhere=2)
    one = _revision(V1, receipts=4, runs=3, grades={"pass": 1, "ungraded": 1})
    server.listing = {"revisions": [both, one], "revisions_total": 2}
    _, out, _ = _run(capsys, "revisions", "deploy_window", tail=tail)
    compare = out.splitlines()[-2].removeprefix("compare two: ")
    assert compare == (
        "loom history compare deploy_window BASELINE COMPARED --namespace team "
        "--org acme --server https://loom.example"
    )
    assert session_of(compare) == given
    plain = cli_history_served.render_served(server.answers[-1], "team")[-2]
    assert (
        plain
        == "compare two: loom history compare deploy_window BASELINE COMPARED --namespace team"
    )

    missing = {"found": False, "baseline": None, "compared": None, "missing": ["compared"]}
    server.comparison = {**missing, "statement": "The record holds no read of that version."}
    _, _, err = _run(capsys, "compare", "deploy_window", V2, V4, tail=tail)
    listing = parsed(err.splitlines()[1].partition("with: ")[2])
    assert (listing.key, listing.namespace) == ("deploy_window", "team")
    assert (listing.org, listing.server, listing.profile) == given
    # A run given no session option.
    assert cli.main(["history", "compare", "deploy_window", V2, V4, "--namespace", "team"]) == 1
    assert capsys.readouterr().err.splitlines()[1] == (
        "  list the versions with: loom history revisions deploy_window --namespace team"
    )


def test_compare_usage_errors_send_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a token overrides a flag or names another scope than the flags name,
    when a task-set field typed without `task_set.` is sent as the call's own agent or
    consumer and the comparison counts every run, or when a token typed where a version
    belongs is sent as the version."""
    named = ("compare", "deploy_window", V2, V4)
    for flags, token, field in (
        (("--kind", "document"), "kind=memory", "kind"),
        ((), "namespace=other", "namespace"),
        ((), "key=x", "key"),
        ((), "org=other", "org"),
        ((), "agent=support", "task_set.agent=<value>"),
        ((), "consumer=cli", "task_set.consumer=<value>"),
    ):
        code, out, err = _run(capsys, *named, *flags, tail=(token,))
        assert (code, out) == (2, ""), token
        assert err.startswith("loom history compare: ") and field in err, err

    assert _run(capsys, "compare", "k", "3", "task_set.model=x") == (2, "", VERSIONS)
    assert _run(capsys, "compare", "k", "3", "v4") == (2, "", VERSIONS)
    assert _run(capsys, "compare", "k", "3", "1" * 21) == (2, "", VERSIONS)
    # Digits of another script are no version.
    assert _run(capsys, "compare", "k", "3", "٤") == (2, "", VERSIONS)

    # The token grammar and the parser refuse these themselves.
    for argv, said in (
        ((*named, "task_set.modle=x"), "did you mean 'task_set.model'?"),
        ((*named, "model=x"), "has no field 'model'"),
        (("compare", "k", "3"), "COMPARED"),
    ):
        with pytest.raises(SystemExit) as refused:
            _run(capsys, *argv[:4], tail=argv[4:])
        assert refused.value.code == 2
        assert said in capsys.readouterr().err
    assert server.calls == []


def test_history_run_also_namespace_sends_the_names_and_says_where_an_item_is_held(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the namespaces named do not reach the op, when a call without the
    flag sends the field, or when an item held by another namespace prints as one of
    the run's."""
    server.items = [_item("team"), _item("alice-home"), _item("")]
    named = ("--also-namespace", "alice-home", "--also-namespace", "@me")
    code, out, err = _run(capsys, "run", "r1", *named, "--key", "deploy_window")
    assert (code, err) == (0, "")
    sent = {**SCOPE, "run_id": "r1", "namespaces": ["alice-home", "@me"]}
    assert server.calls == [(RELIANCE, {**sent, "keys": ["deploy_window"]})]
    assert out.splitlines() == [
        ITEM_LINE.format(""),
        ITEM_LINE.format("  in alice-home"),
        # A build that names no namespace on an item: the item is the run's.
        ITEM_LINE.format(""),
        RUN_SUMMARY,
    ]

    code, out, err = _run(capsys, "run", "r1")
    assert (code, err) == (0, "")
    assert server.calls[-1] == (RELIANCE, {**SCOPE, "run_id": "r1"})
    assert out.splitlines()[1] == ITEM_LINE.format("  in alice-home")
    # The cell stands after the state and before the version a report named, and a
    # control character in the namespace is shown escaped.
    held = _item("bob\x1bhome", state="reported", reported_version=V1).model_dump(mode="json")
    answer = {"found": True, "items": [held]}
    text = cli_history.render_run(answer, content=False, namespace="team")
    assert text.startswith(
        f"memory  deploy_window  reported  in bob\\x1bhome  reported version {V1}  versions "
    )


def test_a_run_of_the_personal_collection_marks_only_what_another_namespace_holds(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run read under `--namespace @me`, which the server resolves to the
    collection's own name, prints its own items as held by another namespace."""
    server.run_namespace = "alice-home"
    server.items = [_item("alice-home"), _item("team")]
    argv = ["history", "run", "r1", "--namespace", "@me", "--org", "acme"]
    code = cli.main([*argv, "--also-namespace", "team"])
    printed = capsys.readouterr()
    assert (code, printed.err) == (0, "")
    sent = {"org": "acme", "namespace": "@me", "run_id": "r1", "namespaces": ["team"]}
    assert server.calls == [(RELIANCE, sent)]
    assert printed.out.splitlines() == [
        ITEM_LINE.format(""),
        ITEM_LINE.format("  in team"),
        RUN_SUMMARY,
    ]


def test_also_namespace_goes_with_a_run_id_alone(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a combination the op refuses, or one `run.list` has no field for, is
    sent."""
    said = (
        "loom history run: --also-namespace goes with RUN_ID alone, not with --request-id, "
        "--served-key or --content\n"
    )
    for argv in (("--request-id", "q1"), ("--served-key", "deploy_window"), ("r1", "--content")):
        assert _run(capsys, "run", *argv, "--also-namespace", "alice-home") == (2, "", said)
    assert server.calls == []


def test_a_server_that_did_not_read_the_namespaces_is_not_an_answer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a list made of the run's own namespace alone is printed as what the
    run was served in the namespaces named."""
    server.items = [_item("")]
    server.extra = {"ignored_args": ["namespaces"]}
    for more in ((), ("--json",), ("--fail-incomplete",)):
        code, out, err = _run(capsys, "run", "r1", "--also-namespace", "alice-home", *more)
        assert (code, out, err) == (1, "", NOT_READ)
    # The same answer to a call that named none is the run's list.
    code, out, _ = _run(capsys, "run", "r1")
    assert code == 0 and out.splitlines() == [ITEM_LINE.format(""), RUN_SUMMARY]


def test_a_refusal_prints_the_servers_code_and_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refused call exits 0, hides the server's code, or prints the
    bearer."""
    server.refusal = (403, {"code": "AUTH_INSUFFICIENT", "message": "viewer on other is needed"})
    code, out, err = _run(capsys, "revisions", "deploy_window", "--run-namespace", "other")
    assert (code, out) == (1, "")
    assert err == "loom history: [AUTH_INSUFFICIENT] viewer on other is needed\n"
    code, out, err = _run(capsys, "run", "r1", "--also-namespace", "other")
    assert (code, out) == (1, "")
    assert err == "loom history: [AUTH_INSUFFICIENT] viewer on other is needed\n"

    wide = {"loc": ["since"], "msg": "a window spans at most 190 days"}
    refused = {"code": "VALIDATION_FAILED", "message": "the window is refused", "errors": [wide]}
    server.refusal = (422, refused)
    code, out, err = _run(capsys, "compare", "deploy_window", V2, V4, "--since", "2029-01-01")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "loom history: [VALIDATION_FAILED] the window is refused",
        "  since: a window spans at most 190 days",
    ]
    assert BEARER not in err
    assert [op for op, _ in server.calls] == [REVISIONS, RELIANCE, COMPARE]


def test_notes_go_to_standard_error_and_json_prints_none(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a field the server did not apply or a part the answer is missing is
    not said, is printed among the lines a script reads, or is said twice with
    `--json`, whose answer holds it."""
    server.items = [_item("team")]
    server.listing = {"revisions": [_revision(V2)]}
    server.extra = {"ignored_args": ["run_namespaces"]}
    code, out, err = _run(capsys, "revisions", "deploy_window", "--run-namespace", "alice-home")
    assert code == 0 and out.splitlines()[-1] == LISTED
    assert err.splitlines() == cli_output.notes(server.answers[-1])
    assert err == "not applied by the server: run_namespaces\n"
    code, out, err = _run(capsys, "compare", "deploy_window", V2, V4)
    assert (code, err) == (0, "not applied by the server: run_namespaces\n")
    assert out.splitlines()[-1] == NOTE

    server.extra = {"degraded": ["receipts: partial \x1b[31m"]}
    code, out, err = _run(capsys, "run", "r1")
    assert code == 0 and out.splitlines() == [ITEM_LINE.format(""), RUN_SUMMARY]
    assert err == "degraded: receipts: partial \\x1b[31m\n"

    for argv in (
        ("revisions", "deploy_window"),
        ("compare", "deploy_window", V2, V4),
        ("run", "r1"),
    ):
        code, out, err = _run(capsys, *argv, "--json")
        assert (code, err) == (0, "")
        assert json.loads(out) == server.answers[-1]
    # A refused listing says its own line first, then the notes.
    said = "No problem report with this id is readable here."
    server.listing = {"found": False, "reason": "report_not_found", "statement": said}
    server.extra = {"ignored_args": ["run_namespaces"]}
    code, out, err = _run(capsys, "revisions", "--report", "r1")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        f"loom history revisions: {said}",
        "not applied by the server: run_namespaces",
    ]
