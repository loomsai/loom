"""`loom knowledge source inspect|check`: the request each sends, the lines its text form
prints, what stays on standard error, and its exit code."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest

from server.cli import knowledge_source_inspect as inspect_cli
from server.knowledge.api.models_knowledge import DocumentChecksHeld
from server.knowledge.api.models_sources import (
    KnowledgeSourceAccessRule,
    KnowledgeSourceAssignment,
    KnowledgeSourceCheckOutput,
    KnowledgeSourceDocument,
    KnowledgeSourceExclusion,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceSync,
    KnowledgeSourceWorker,
)
from server.knowledge.store.sources import DOCUMENTS_LIMIT
from tests.unit.test_cli_knowledge_source import RECORD_RESULTS, _answers, _run

SCOPE = ["--namespace", "docs", "--org", "acme"]
INSPECT = ["inspect", *SCOPE, "--name", "notes"]
CHECK = ["check", *SCOPE, "--name", "decks"]
DIGEST = "ab" * 32
PREFIX = "source-doc:11111111-2222-4333-8444-555555555555:"
EXCLUDED = PREFIX + "cd" * 32
PRIVATE = "This answer holds text from a private source."
HELD = (
    "HELD notes: 12 of 40 documents are no longer listed and were not retired. Check the "
    "source, then accept the loss: loom knowledge source sync-now --namespace docs "
    "--name notes --accept-absent --server-url http://x --org acme"
)
# A newline, a carriage return, an escape, a tab, a C1 control and the two Unicode
# separators, and the line a terminal may print for them.
HOSTILE = "Tide\ntables\r\x1b[2Jlamp\troom\x9bK\u2028log\u2029book"
CALMED = "Tide tables  [2Jlamp room K log book"


def _assigned(**changed: Any) -> dict[str, Any]:
    """An assigned source that holds a retirement, as its registrant is answered it:
    every field not named here is the server's default."""
    sync = KnowledgeSourceSync(
        status="failed",
        reason="rate_limited",
        last_full_at="2026-03-01T08:00:00+00:00",
        absent_held=12,
        copies=40,
        copies_withheld_at="2026-03-08T08:00:00+00:00",
        copies_delete_at="2026-03-15T08:00:00+00:00",
        verified_gap_seconds=129600,
        outside_bound="withhold",
        next_due_at="2026-03-01T12:30:00+00:00",
    )
    fields: dict[str, Any] = {
        "name": "notes",
        "kind": "mcp",
        "credential_mode": "worker",
        "created_at": "2026-01-05T09:00:00+00:00",
        "worker_subject": "sa:fleet:scout",
        "reader": "pages",
        "managed_by": "sa:host-control",
        "max_documents": 2000,
        "uri_prefix": PREFIX,
        "access_rule": KnowledgeSourceAccessRule(
            reader_policy="collection_wide", stores_copy=True, later_matches=True
        ),
        "sync": sync,
        "assignment": KnowledgeSourceAssignment(
            ref="notes-1",
            generation=3,
            profile_digest=DIGEST,
            selection="listed",
            changed_since=True,
        ),
        "items": [{"id": "page-1"}],
        "exclusions": [KnowledgeSourceExclusion(source_uri=EXCLUDED, title="Old handbook")],
    }
    return KnowledgeSourceInspectOutput(**(fields | changed)).model_dump(mode="json")


def _plain(**changed: Any) -> dict[str, Any]:
    """A source with nothing but a name and a kind, as the server dumps it."""
    fields = {"name": "decks", "kind": "gdrive"} | changed
    return KnowledgeSourceInspectOutput(**fields).model_dump(mode="json")


def _documents(count: int) -> list[KnowledgeSourceDocument]:
    return [
        KnowledgeSourceDocument(
            source_uri=f"drive/{n}.md", title=f"Deck {n}", ingested_at="2026-02-01T00:00:00+00:00"
        )
        for n in range(count)
    ]


def _shown(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: dict[str, Any],
    argv: list[str] = INSPECT,
) -> list[str]:
    """The lines a 200 answer prints on standard output."""
    _answers(monkeypatch, 200, answer)
    assert _run(argv) == 0
    return capsys.readouterr().out.split("\n")[:-1]


def test_inspect_prints_each_section_of_an_assigned_source(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the request carries more than the scope and the name, when a line of
    the source's settings, rule, sync state, assignment, items or exclusions is missing,
    reordered or worded otherwise, when a default the server dumps (an empty text, a
    zero, an empty list, `silent: false`, `config`) prints a line, or when the held
    retirement is not named on standard error."""
    sent = _answers(monkeypatch, 200, _assigned())
    assert _run(INSPECT) == 0
    assert sent == [
        {"op": "knowledge.source.inspect", "org": "acme", "namespace": "docs", "name": "notes"}
    ]
    printed = capsys.readouterr()
    assert printed.out.split("\n") == [
        "name: notes",
        "kind: mcp",
        "credential_mode: worker",
        "owned_by_caller: no",
        "paused: no",
        "access: namespace",
        "created_at: 2026-01-05T09:00:00+00:00",
        "worker_subject: sa:fleet:scout",
        "reader: pages",
        "managed_by: sa:host-control",
        "max_documents: 2000",
        f"uri_prefix: {PREFIX}",
        "mine_decisions: no",
        "discover_org_wide: no",
        "access_rule:",
        "  reader_policy: collection_wide",
        "  stores_copy: yes",
        "  later_matches: yes",
        "  capped: no",
        "sync:",
        "  status: failed",
        "  reason: rate_limited",
        "  last_full_at: 2026-03-01T08:00:00+00:00",
        "  absent_held: 12",
        "  copies: 40",
        "  copies_withheld_at: 2026-03-08T08:00:00+00:00",
        "  copies_delete_at: 2026-03-15T08:00:00+00:00",
        "  verified_gap_seconds: 129600",
        "  outside_bound: withhold",
        "  next_due_at: 2026-03-01T12:30:00+00:00",
        "assignment:",
        "  ref: notes-1",
        "  generation: 3",
        f"  profile_digest: {DIGEST}",
        "  selection: listed",
        "  changed_since: yes",
        "items: 1",
        '  {"id": "page-1"}',
        "exclusions: 1",
        f"  {EXCLUDED}\tOld handbook",
        "",
    ]
    assert printed.err.splitlines() == [HELD]


def test_the_decisions_mined_from_the_source_print_as_their_blocks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the counts of the decisions mined from the source's documents print as
    one JSON object, or when a zero count prints a line."""
    answer = _plain(
        cascade={"retired": 3, "deleted": 0, "kept": 1}, decisions={"unfrozen": 5, "frozen": 0}
    )
    lines = _shown(monkeypatch, capsys, answer)
    assert lines[-5:] == ["cascade:", "  retired: 3", "  kept: 1", "decisions:", "  unfrozen: 5"]


def test_an_admin_s_declared_rate_and_budget_print_as_their_blocks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = _plain(
        rate_budget={"declared_rps": 0.5, "classes": {"users.info": 1.0}},
        rate={
            "state": "paused",
            "declared_rps": 0.5,
            "rate_rps": 0.5,
            "paused_until": "2026-03-02T12:01:30+00:00",
            "rate_limited_24h": 2,
        },
    )
    lines = _shown(monkeypatch, capsys, answer)
    assert lines[-9:] == [
        "rate_budget:",
        "  declared_rps: 0.5",
        '  classes: {"users.info": 1.0}',
        "rate:",
        "  state: paused",
        "  declared_rps: 0.5",
        "  rate_rps: 0.5",
        "  paused_until: 2026-03-02T12:01:30+00:00",
        "  rate_limited_24h: 2",
    ]


def test_an_admin_s_retirements_print_as_their_block(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the retirements print as one JSON object, a count is not named by its
    mechanism and its cause in words, a record of no mechanism is not marked, a digest
    prints whole, or an answer with no retirement prints none."""
    at = "2026-12-01T09:30:00+00:00"
    retirements = {
        "days": 30,
        "counts": [
            {"mechanism": "", "cause": "retention", "count": 1, "last_at": at},
            {"mechanism": "listing", "cause": "store_retired", "count": 3, "last_at": at},
        ],
        "last_listing": {
            "at": at,
            "pass_id": "p_1",
            "listing_count": 40,
            "listing_digest": "cd" * 32,
            "profile_digest": "",
            "retired": 3,
        },
    }
    lines = _shown(monkeypatch, capsys, _plain(retirements=retirements))
    assert lines[-4:] == [
        "retirements (30 days):",
        f"  -\tretention passed\t1\tlast {at}",
        f"  listing\tgone from Google Drive\t3\tlast {at}",
        f"last listing: {at}, 40 items listed, digest cdcdcdcd, profile -, 3 retired",
    ]
    quiet = _shown(monkeypatch, capsys, _plain(retirements={"days": 30}))
    assert quiet[-2:] == ["retirements (30 days):", "  none"]
    assert not any("retirements" in line for line in _shown(monkeypatch, capsys, _plain()))


def test_a_list_prints_its_first_50_rows_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a list of 50 rows says it was cut, when a longer one prints more than
    50 rows or does not count the rest, when the header counts the printed rows only,
    when 200 answered documents read as the whole source, when a row is not its cells
    joined by tabs with the trailing empty ones dropped, or when a row that is no object
    is printed or counted."""
    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(50)))
    section = lines[lines.index("documents: 50") :]
    assert section[1] == "  drive/0.md\tDeck 0\t2026-02-01T00:00:00+00:00"
    assert len(section) == 51 and section[-1].startswith("  drive/49.md\t")

    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(51)))
    section = lines[lines.index("documents: 51") :]
    assert len(section) == 52 and section[-2:] == [
        "  drive/49.md\tDeck 49\t2026-02-01T00:00:00+00:00",
        "  and 1 more",
    ]

    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(200)))
    section = lines[lines.index("documents: 200") :]
    assert len(section) == 53 and section[-2:] == [
        "  and 150 more",
        "  the answer holds the 200 ingested last; the source may hold more",
    ]
    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(199)))
    assert lines[-1] == "  and 149 more"

    excluded = [KnowledgeSourceExclusion(source_uri=f"drive/{n}.md") for n in range(51)]
    lines = _shown(monkeypatch, capsys, _plain(exclusions=excluded))
    section = lines[lines.index("exclusions: 51") :]
    assert section[1] == "  drive/0.md" and section[-2:] == ["  drive/49.md", "  and 1 more"]

    rows = [
        {"source_uri": "drive/a.md", "ingested_at": "2026-02-01T00:00:00+00:00"},
        "drive/b.md",
        {"source_uri": "drive/c.md", "title": "", "ingested_at": ""},
    ]
    lines = _shown(monkeypatch, capsys, {"name": "decks", "documents": rows})
    assert lines == [
        "name: decks",
        "documents: 2",
        "  drive/a.md\t\t2026-02-01T00:00:00+00:00",
        "  drive/c.md",
    ]


def test_a_value_that_is_empty_absent_or_zero_prints_no_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a default the server dumps prints a line or a `sync:` header, when
    `silent` or a withheld count of 0 is dropped, when `false` outside `sync` prints
    nothing, when a field a newer server adds is not printed, or when `config` or
    `mirrored` prints a line."""
    assert _shown(monkeypatch, capsys, {"name": "decks", "kind": "gdrive"}) == [
        "name: decks",
        "kind: gdrive",
    ]
    defaults = [
        "name: decks",
        "kind: gdrive",
        "credential_mode: shared",
        "owned_by_caller: no",
        "paused: no",
        "access: namespace",
        "mine_decisions: no",
        "discover_org_wide: no",
    ]
    # The empty `sync` a caller without the source's details is answered holds
    # `silent: false`: it prints no header.
    assert _shown(monkeypatch, capsys, _plain()) == defaults
    silent = _plain(sync=KnowledgeSourceSync(silent=True))
    assert _shown(monkeypatch, capsys, silent) == [*defaults, "sync:", "  silent: yes"]
    # 0 withheld copies is a withheld source that holds none; null is one not withheld.
    withheld = _plain(sync=KnowledgeSourceSync(copies_withheld=0))
    assert _shown(monkeypatch, capsys, withheld) == [*defaults, "sync:", "  copies_withheld: 0"]

    rule = KnowledgeSourceAccessRule(reader_policy="unavailable", stores_copy=False)
    assert _shown(monkeypatch, capsys, _plain(access_rule=rule)) == [
        *defaults,
        "access_rule:",
        "  reader_policy: unavailable",
        "  stores_copy: no",
        "  capped: no",
    ]

    newer = {
        "mirrored": True,
        "name": "decks",
        "config": {"folder_ids": ["1Ab"]},
        "listing_mode": "paged",
        "retries": 2,
        "labels": {"team": "sales"},
        "nothing": None,
        "pairs": [["a", 1]],
    }
    assert _shown(monkeypatch, capsys, newer) == [
        "name: decks",
        "listing_mode: paged",
        "retries: 2",
        'labels: {"team": "sales"}',
    ]


@pytest.mark.parametrize(
    ("argv", "answer", "waiting"),
    [
        (INSPECT, _assigned(), [HELD]),
        (CHECK, KnowledgeSourceCheckOutput(name="decks").model_dump(mode="json"), []),
    ],
)
def test_what_the_answer_is_missing_goes_to_standard_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    answer: dict[str, Any],
    waiting: list[str],
) -> None:
    """Fails when a field the server did not apply or a note of a partial read prints
    among the answer's own lines, is not on standard error after the held retirement, is
    worded otherwise than the SDK package's commands word it, can break its line, or is
    printed beside the JSON, or when the server's guess for a field is left out."""
    from loom.cli_output import notes

    transport = ("ignored_args", "did_you_mean", "degraded")
    missing = {"ignored_args": ["nam"], "degraded": ["knowledge: mirror_unread", "titles: cut"]}
    _answers(monkeypatch, 200, answer | missing)
    assert _run(argv) == 0
    printed = capsys.readouterr()
    assert not any(line.startswith(transport) for line in printed.out.splitlines())
    assert printed.err.splitlines() == [
        *waiting,
        "not applied by the server: nam",
        "degraded: knowledge: mirror_unread",
        "degraded: titles: cut",
    ]
    assert printed.err.splitlines()[len(waiting) :] == notes(answer | missing)

    guessed = {"ignored_args": ["nam"], "did_you_mean": {"nam": "name"}}
    guessed |= {"degraded": ["titles:\ncut"]}
    _answers(monkeypatch, 200, answer | guessed)
    assert _run(argv) == 0
    printed = capsys.readouterr()
    assert not any(line.startswith(transport) for line in printed.out.splitlines())
    assert printed.err.splitlines()[len(waiting) :] == [
        "not applied by the server: nam (did you mean name?)",
        "degraded: titles:\\ncut",
    ]
    assert printed.err.splitlines()[len(waiting) :] == notes(answer | guessed)

    _answers(monkeypatch, 200, answer | missing)
    assert _run([*argv, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer | missing
    assert printed.err.splitlines() == waiting


@pytest.mark.parametrize(
    ("argv", "answer"),
    [
        (INSPECT, {"mirrored": True, "name": "notes", "kind": "gdrive"}),
        (CHECK, {"mirrored": True, "name": "decks", "reachable": True}),
    ],
)
def test_a_marked_answer_says_it_holds_private_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    answer: dict[str, Any],
) -> None:
    """Fails when the text form prints the server's mark as a line of the source, or
    does not say on standard error that the answer holds private text, or when the JSON
    form loses the mark or adds the sentence to it."""
    _answers(monkeypatch, 200, answer)
    assert _run(argv) == 0
    printed = capsys.readouterr()
    assert not any(line.startswith("mirrored") for line in printed.out.splitlines())
    assert printed.out.splitlines()[0] == f"name: {answer['name']}"
    assert printed.err.splitlines()[-1] == PRIVATE
    assert _run([*argv, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer and printed.err == ""


def test_a_registration_prints_its_worker_block_and_its_resources(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a registration's owner does not read the worker it runs on, its
    account and its selected resources, when the resources print inside the block as
    well, when a source that answers no document prints a `documents` section, or when
    a connected source's permission evidence is not printed."""
    worker, connection = UUID(int=1), UUID(int=2)
    registration = KnowledgeSourceWorker(
        mode="selected_refresh",
        interval_seconds=900,
        resource_count=2,
        worker_id=worker,
        profile_digest=DIGEST,
        connection_id=connection,
        connection_generation="7",
        status="ok",
        last_synced_at="2026-02-01T00:00:00+00:00",
        requested_at="",
        hinted_at="",
        resources=["doc:one", "doc:two"],
        source_id=UUID(int=3),
        team_access=False,
    )
    lines = _shown(monkeypatch, capsys, _plain(kind="mcp", worker=registration))
    assert lines[lines.index("worker:") :] == [
        "worker:",
        "  mode: selected_refresh",
        "  interval_seconds: 900",
        "  resource_count: 2",
        f"  worker_id: {worker}",
        f"  profile_digest: {DIGEST}",
        f"  connection_id: {connection}",
        "  connection_generation: 7",
        "  status: ok",
        "  last_synced_at: 2026-02-01T00:00:00+00:00",
        f"  source_id: {UUID(int=3)}",
        "  team_access: no",
        "resources: 2",
        "  doc:one",
        "  doc:two",
    ]
    assert not any(line.startswith("documents") for line in lines)

    connected = _plain(credential_mode="connected", permission_evidence="stale")
    assert "permission_evidence: stale" in _shown(monkeypatch, capsys, connected)


def test_inspect_json_prints_the_answer_whole(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--json` drops or rewords a field of the answer, or when the held
    retirement is missing from standard error or mixed into the JSON."""
    answer = _assigned(documents=_documents(60))
    _answers(monkeypatch, 200, answer)
    assert _run([*INSPECT, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    assert printed.err.splitlines() == [HELD]


def test_files_a_suite_holds_are_named_with_the_command_that_records_results(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the text form does not name, on standard error, the files a required
    regression suite holds, the ones past the listed ones, and the command that records
    results, or when it prints the held files among the source's own lines."""
    sha = "51" * 32
    held = DocumentChecksHeld(
        source_uri="drive/refunds.md",
        suite="finance",
        revision=3,
        state="missing",
        content_sha256=sha,
    )
    sync = KnowledgeSourceSync(status="ok", checks_held=[held], checks_held_total=4)
    _answers(monkeypatch, 200, _plain(name="notes", sync=sync))
    assert _run(INSPECT) == 0
    printed = capsys.readouterr()
    assert printed.err.splitlines() == [
        "notes: 4 file(s) held by a required regression suite",
        f"  drive/refunds.md  {sha}  suite finance revision 3  missing",
        "  and 3 more",
        RECORD_RESULTS,
    ]
    sync_lines = printed.out[printed.out.index("sync:") :].splitlines()
    assert sync_lines == ["sync:", "  status: ok", "  checks_held_total: 4"]


def test_text_a_source_sent_stays_on_its_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a title or a summary the source sent can break its line, move the
    cursor or start an escape sequence in a document row, an exclusion row, a probe's
    summary or a sampled title."""
    answer = _plain(
        documents=[KnowledgeSourceDocument(source_uri="drive/a.md", title=HOSTILE)],
        exclusions=[KnowledgeSourceExclusion(source_uri="drive/b.md", title=HOSTILE)],
    )
    lines = _shown(monkeypatch, capsys, answer)
    assert lines[-4:] == [
        "documents: 1",
        f"  drive/a.md\t{CALMED}",
        "exclusions: 1",
        f"  drive/b.md\t{CALMED}",
    ]
    # A field a newer server adds is printed by its name, which is the server's text too.
    assert _shown(monkeypatch, capsys, {"name": "decks", "odd\nkey": HOSTILE}) == [
        "name: decks",
        f"odd key: {CALMED}",
    ]
    probe = KnowledgeSourceCheckOutput(name="decks", summary=HOSTILE, sample=[HOSTILE])
    lines = _shown(monkeypatch, capsys, probe.model_dump(mode="json"), CHECK)
    assert lines == [
        "name: decks",
        "reachable: yes",
        "more: no",
        "sampled: no",
        f"summary: {CALMED}",
        "sample: 1",
        f"  {CALMED}",
    ]


def test_a_refused_inspect_prints_the_code_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a name the namespace lacks exits 0, prints a line on standard output,
    or loses the refusal's code."""
    refusal = {"detail": {"code": "SOURCE_NOT_FOUND", "message": "no document source 'notes'"}}
    _answers(monkeypatch, 404, refusal)
    assert _run(INSPECT) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.splitlines() == [
        "knowledge.source.inspect → HTTP 404 SOURCE_NOT_FOUND: no document source 'notes'"
    ]


def test_check_prints_the_probe_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the request carries more than the scope and the name, when a field of
    the probe is missing or reordered, when the sampled titles are not one a row, or
    when a reached source does not exit 0."""
    titles = ["Pricing", "Roadmap", "Launch plan", "Renewals", "Hiring"]
    probe = KnowledgeSourceCheckOutput(
        name="decks",
        documents=120,
        more=True,
        sample=titles,
        checked=20,
        sampled=True,
        summary="120+ documents listed",
        checked_at="2026-03-01T08:00:00+00:00",
    ).model_dump(mode="json")
    sent = _answers(monkeypatch, 200, probe)
    assert _run(CHECK) == 0
    assert sent == [
        {"op": "knowledge.source.check", "org": "acme", "namespace": "docs", "name": "decks"}
    ]
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "name: decks",
        "reachable: yes",
        "documents: 120",
        "more: yes",
        "checked: 20",
        "sampled: yes",
        "summary: 120+ documents listed",
        "checked_at: 2026-03-01T08:00:00+00:00",
        "sample: 5",
        *(f"  {title}" for title in titles),
    ]
    assert printed.err == ""
    assert _run([*CHECK, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == probe and printed.err == ""


def test_check_exits_1_when_the_source_was_not_reached(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a probe that did not reach the source exits 0 in either form, or when
    its answer, the server's reason included, is not on standard output."""
    summary = "credential_invalid: the stored credential no longer opens; rotate it"
    probe = KnowledgeSourceCheckOutput(
        name="decks", reachable=False, summary=summary, checked_at="2026-03-01T08:00:00+00:00"
    ).model_dump(mode="json")
    _answers(monkeypatch, 200, probe)
    assert _run(CHECK) == 1
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "name: decks",
        "reachable: no",
        "more: no",
        "sampled: no",
        f"summary: {summary}",
        "checked_at: 2026-03-01T08:00:00+00:00",
    ]
    assert printed.err == ""
    assert _run([*CHECK, "--json"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == probe and printed.err == ""


@pytest.mark.parametrize("reached", [None, "true", 1])
def test_check_exits_1_when_the_answer_does_not_say_it_was_reached(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reached: Any
) -> None:
    """Fails when an answer with no `reachable`, or one that is not the boolean true,
    reads as a reached source in either form."""
    answer = {"name": "decks", "summary": "listed"}
    if reached is not None:
        answer["reachable"] = reached
    _answers(monkeypatch, 200, answer)
    assert _run(CHECK) == 1
    assert capsys.readouterr().out.splitlines()[0] == "name: decks"
    assert _run([*CHECK, "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == answer


@pytest.mark.parametrize(
    ("status", "answer", "line"),
    [
        (
            422,
            {"detail": {"code": "SOURCE_WORKER_OWNED", "message": "'notes' is a worker source"}},
            "knowledge.source.check → HTTP 422 SOURCE_WORKER_OWNED: 'notes' is a worker source",
        ),
        (
            403,
            {"detail": {"code": "AUTH_INSUFFICIENT", "message": "an administrator is required"}},
            "knowledge.source.check → HTTP 403 AUTH_INSUFFICIENT: an administrator is required",
        ),
        (
            0,
            {"detail": "URLError: refused"},
            "knowledge.source.check → no Loom answer: URLError: refused",
        ),
    ],
)
@pytest.mark.parametrize("form", [[], ["--json"]])
def test_a_refused_check_prints_the_code_and_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    answer: dict[str, Any],
    line: str,
    form: list[str],
) -> None:
    """Fails when a refused probe, or one no server answered, exits 0, prints a line on
    standard output, or loses the refusal's code."""
    _answers(monkeypatch, status, answer)
    assert _run([*CHECK, *form]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.splitlines() == [line]


@pytest.mark.parametrize("command", ["inspect", "check"])
def test_both_commands_need_a_name_and_a_namespace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Fails when a command with no `--name` or no `--namespace` sends a request, or
    does not name the flag left out."""
    sent = _answers(monkeypatch, 200, {"name": "notes"})
    for given, missing in (
        (["--namespace", "docs"], "--name"),
        (["--name", "notes"], "--namespace"),
    ):
        with pytest.raises(SystemExit) as refused:
            _run([command, *given])
        assert refused.value.code == 2 and sent == []
        assert f"the following arguments are required: {missing}" in capsys.readouterr().err


def test_the_documents_bound_is_the_stores() -> None:
    """Fails when the op answers another number of documents than the command says."""
    assert inspect_cli.DOCUMENTS_ANSWERED == DOCUMENTS_LIMIT


def test_the_confirm_bound_is_the_ops() -> None:
    """Fails when inspect and update name more channels a run than the op confirms."""
    from server.cli.knowledge_source import CONFIRM_CHANNELS
    from server.knowledge.domain.sources import MAX_CONFIRM_CHANNELS

    assert CONFIRM_CHANNELS == MAX_CONFIRM_CHANNELS


def test_a_slack_source_prints_its_channels_and_its_window(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.knowledge.api.models_sources import KnowledgeSourceChannel

    read_from = "2026-12-13T10:00:00+00:00"
    channels = [
        KnowledgeSourceChannel(
            id="C0123ABCD",
            name="design",
            read_from=read_from,
            read_floor="2016-12-15",
            oldest_seen="2025-12-13",
            beyond_api_window=25,
        ),
        KnowledgeSourceChannel(
            id="C0123ABCE",
            name="",
            status="channel_private",
            read_from=read_from,
            read_floor="2016-12-15",
        ),
    ]
    entry = _plain(kind="slack", channels=channels, backfill_days=3650, read_floor_days=3650)
    lines = _shown(monkeypatch, capsys, entry)
    assert "backfill_days: 3650" in lines and "read_floor_days: 3650" in lines
    at = lines.index("channels: 2")
    assert lines[at + 1 : at + 3] == [
        f"  C0123ABCD\tdesign\tok\t{read_from}\t2016-12-15\t2025-12-13\t25",
        f"  C0123ABCE\t\tchannel_private\t{read_from}\t2016-12-15",
    ]
    assert not any(line.startswith("channels:") for line in _shown(monkeypatch, capsys, _plain()))


def test_a_slack_source_names_its_waiting_channels_and_the_command_that_confirms_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import shlex

    from server.cli.knowledge_source import CONFIRM_CHANNELS
    from server.cli.knowledge_source_inspect import SETTLE_UNREAD
    from server.core.hashing import sha256_text
    from server.knowledge.api.models_sources import KnowledgeSourceChannel
    from tests.unit.test_cli_knowledge_source import _command

    since = "2026-12-14T09:00:00+00:00"
    waiting = [
        KnowledgeSourceChannel(
            id=f"C{n:08d}", name=f"eng-{n}", follow="pending_notice", pending_since=since
        )
        for n in range(CONFIRM_CHANNELS + 2)
    ]
    read = KnowledgeSourceChannel(id="C0000READ", name="eng-api", follow="reading")
    notice = "Loom now reads the public messages of this channel."
    entry = _plain(kind="slack", name="notes", channels=[read, *waiting], notice=notice)
    _answers(monkeypatch, 200, entry)
    assert _run(INSPECT) == 0
    err = capsys.readouterr().err.strip().split("\n")
    assert err[0] == f"#eng-0 (C00000000) waits for its notice since {since}"
    assert err[CONFIRM_CHANNELS] == "and 2 more" and err[-1] == SETTLE_UNREAD
    said, _, command = err[-2].partition("Post the notice in each, then run: ")
    assert said == ""
    again = _command(shlex.split(command)[1:])
    assert again.confirm_channel == [f"C{n:08d}" for n in range(CONFIRM_CHANNELS)]
    assert (again.notice_sha256, again.members_notified) == (sha256_text(notice), True)
    # Without a notice, no command; nothing waits, no line.
    _answers(monkeypatch, 200, _plain(kind="slack", name="notes", channels=waiting[:1]))
    assert _run(INSPECT) == 0
    err = capsys.readouterr().err.strip().split("\n")
    assert err[-2] == "Loom could not build the notice. Check again."
    _answers(monkeypatch, 200, _plain(kind="slack", name="notes", channels=[read]))
    assert _run(INSPECT) == 0
    assert "waits for its notice" not in capsys.readouterr().err


def test_a_recording_source_without_the_participants_scope_says_which_it_lacks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scope = "meeting:read:list_past_participants:admin"
    probe = KnowledgeSourceCheckOutput(
        name="decks", documents=3, participants="unavailable", missing_scope=scope
    ).model_dump(mode="json")
    _answers(monkeypatch, 200, probe)
    assert _run(CHECK) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "participants: unavailable" in lines and f"missing_scope: {scope}" in lines
    shown = _shown(
        monkeypatch,
        capsys,
        _plain(kind="recording", participants="unavailable", missing_scope=scope),
    )
    assert "participants: unavailable" in shown and f"missing_scope: {scope}" in shown
    # A recording source says its links are off; every other kind answers false and
    # prints no line.
    assert "recording_links: no" in shown
    drive = _shown(monkeypatch, capsys, _plain(kind="gdrive", recording_links=False))
    assert not any(line.startswith("recording_links") for line in drive)
    on = _shown(monkeypatch, capsys, _plain(kind="recording", recording_links=True))
    assert "recording_links: yes" in on


def test_a_meeting_source_prints_its_turn_times_and_each_document_s(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the counts by time precision print as one JSON object or print a line
    for 0, sit after the mined decisions, or when a document's row drops its precision and
    item time."""
    document = KnowledgeSourceDocument(
        source_uri="zoom:85746065432/abc",
        title="Planner sync",
        ingested_at="2026-02-01T00:00:00+00:00",
        time_precision="turn",
        item_time="2026-01-30T15:00:00+00:00",
    )
    answer = _plain(
        kind="recording",
        documents=[document],
        time_precision_counts={"turn": 1012, "marker": 0, "section": 6, "pending": 12},
        cascade={"retired": 3, "deleted": 0, "kept": 0},
    )
    lines = _shown(monkeypatch, capsys, answer)
    at = lines.index("time_precision_counts:")
    assert lines[at : at + 6] == [
        "time_precision_counts:",
        "  turn: 1012",
        "  section: 6",
        "  pending: 12",
        "cascade:",
        "  retired: 3",
    ]
    assert lines[lines.index("documents: 1") + 1] == (
        "  zoom:85746065432/abc\tPlanner sync\t2026-02-01T00:00:00+00:00\tturn"
        "\t2026-01-30T15:00:00+00:00"
    )
    # A source with no meeting or chat answers {} and prints no block.
    assert "time_precision_counts:" not in _shown(monkeypatch, capsys, _plain())


def test_a_slack_source_prints_its_opt_out_reaction(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shown = _shown(monkeypatch, capsys, _plain(kind="slack", optout_reaction="no_entry_sign"))
    assert "optout_reaction: no_entry_sign" in shown
    unset = _shown(monkeypatch, capsys, _plain(kind="slack"))
    assert not any(line.startswith("optout_reaction") for line in unset)
