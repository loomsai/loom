"""What `skill.usage` counts as a fetch, what it calls stale, and what its sentences say.

The handler runs over the in-memory skills and ledger of `tests/unit/skill_store.py`,
whose ledger read applies the hashes and times it is given as the statement does; the
statement itself is read as text here and run on clickhouse-local. Each test says in
its docstring which defect fails it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pydantic
import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError
from server.core.paths import REPO_ROOT
from server.identity.api.models_skills import SkillOperation, SkillUsageInput
from server.identity.app import skill_usage, skills
from server.identity.domain import skill_usage as usage
from server.identity.store import skill_fetches
from server.identity.store import skills as repo
from server.observability.consumer import (
    ASSISTANT_CONSUMER,
    CLI_INSPECT_CONSUMER,
    INSPECTOR_CONSUMERS,
    UI_CONSUMER,
)
from server.settings import settings
from tests.unit import skill_store
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills

WRITER = principal("writer", subject="alice@example.com", service_account=False)
ADMIN = principal("admin", subject="bob@example.com", service_account=False)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
NAME = "runbook"
NOW = datetime(2030, 3, 1, 12, 0, 0)
A, B, C, D = (letter * 64 for letter in "abcd")
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _ago(**span: float) -> datetime:
    return NOW - timedelta(**span)


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    monkeypatch.setattr(skill_usage, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "retention_agent_events_days", 0)
    return skill_store.install(monkeypatch)


def _history(store: Skills, name: str = NAME) -> None:
    """Revision 1 published 20 days ago and superseded by 2 ten days ago, 3 rejected,
    4 an open draft saved a day ago."""
    store.add(name, 1, "save", 1, A, at=_ago(days=21))
    store.add(name, 2, "publish", 1, A, at=_ago(days=20))
    store.add(name, 3, "save", 2, B, at=_ago(days=11))
    store.add(name, 4, "publish", 2, B, at=_ago(days=10))
    store.add(name, 5, "save", 3, C, at=_ago(days=5))
    store.add(name, 6, "reject", 3, C, at=_ago(days=4))
    store.add(name, 7, "save", 4, D, at=_ago(days=1))


async def _usage(auth: AuthInfo | None, **fields: Any) -> dict[str, Any]:
    with acting_as(auth):
        out = await skill_usage.handle_skill_usage(
            SkillUsageInput(org=ORG, namespace=NAMESPACE, **fields)
        )
    return out.model_dump()


async def test_skill_usage_counts(store: Skills) -> None:
    """Fails when rows are grouped by anything but the hash, an inspector read is
    counted as a fetch or dropped from `inspector_fetches`, a `-` or a blank session
    counts as a session, a read before the revision's publish counts, or a revision
    that was never published has an entry."""
    _history(store)
    # Revision 1: one session twice over MCP, the same session once over HTTP, a second
    # session, a read that named no session and one that named a blank one, three looks,
    # and a read before its publish.
    store.fetched(A, _ago(days=19), session_id="s1", subject="alice")
    store.fetched(A, _ago(days=18), session_id="s1", subject="alice")
    store.fetched(A, _ago(days=17), session_id="s1", subject="alice", transport="http")
    store.fetched(A, _ago(days=16), session_id="s2", subject="bob", transport="http")
    store.fetched(A, _ago(days=15), subject="carol", transport="http")
    store.fetched(A, _ago(days=15, hours=1), session_id="", subject="carol", transport="http")
    for consumer in INSPECTOR_CONSUMERS:
        store.fetched(A, _ago(days=2), session_id="looking", subject="dana", consumer=consumer)
    store.fetched(A, _ago(days=20, hours=1), session_id="early", subject="erin")
    # A publish row's time is in whole seconds: a read in its second may be of the draft.
    store.fetched(A, _ago(days=20) + timedelta(milliseconds=400), session_id="e2", subject="erin")
    # Revision 2: one session. Revisions 3 and 4 were never published.
    store.fetched(B, _ago(days=3), session_id="s3", subject="alice")
    store.fetched(C, _ago(days=3), session_id="s4", subject="frank")
    store.fetched(D, _ago(hours=2), session_id="s5", subject="gina")

    answer = await _usage(WRITER)

    [skill] = answer["skills"]
    assert (skill["namespace"], skill["name"]) == (NAMESPACE, NAME)
    assert (skill["published_revision"], skill["published_at"]) == (2, _ago(days=10))
    assert skill["fetches"] == [
        {
            "revision": 2,
            "content_sha256": B,
            "sessions": 1,
            "subjects": 1,
            "last_at": _ago(days=3),
            "inspector_fetches": 0,
        },
        {
            "revision": 1,
            "content_sha256": A,
            "sessions": 2,
            "subjects": 3,
            "last_at": _ago(days=15),
            "inspector_fetches": 3,
        },
    ]
    assert skill["statement"] == (
        "Revision 2 was fetched by at least 1 session of at least 1 principal in the last "
        "30 days. Revision 1 was fetched by at least 2 sessions of at least 3 principals "
        "in the last 30 days."
    )
    # The read was asked for the published hashes alone, each from the second after
    # its publish.
    [asked] = store.ledger_asked
    second = timedelta(seconds=1)
    assert asked["published"] == {A: _ago(days=20) + second, B: _ago(days=10) + second}
    assert asked["since"] == _ago(days=30)


async def test_only_looks_are_shown_and_never_counted(store: Skills) -> None:
    """Fails when a skill only inspectors read is said to be fetched, or when its looks
    are left out of the answer."""
    store.add(NAME, 1, "save", 1, A, at=_ago(days=3))
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=2))
    store.fetched(A, _ago(days=1), session_id="s", subject="dana", consumer=UI_CONSUMER)
    store.fetched(A, _ago(hours=5), subject="dana", consumer=CLI_INSPECT_CONSUMER)
    store.fetched(A, _ago(hours=4), subject="dana", consumer=ASSISTANT_CONSUMER)

    [skill] = (await _usage(VIEWER))["skills"]

    assert skill["fetches"] == [
        {
            "revision": 1,
            "content_sha256": A,
            "sessions": 0,
            "subjects": 0,
            "last_at": None,
            "inspector_fetches": 3,
        }
    ]
    assert skill["statement"].startswith("Not fetched from Loom in the last 30 days.")


async def test_skill_usage_window_and_statement(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `window_days` exceeds the kept days, the cut sentence is missing,
    `days=91` is accepted, or a skill with no fetch lacks its sentence or gains a stale
    code for it."""
    store.add(NAME, 1, "save", 1, A, at=_ago(days=40), description="How we deploy.")
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=39), description="How we deploy.")
    store.add("quiet", 1, "save", 1, B, at=_ago(days=40), listed=0, description="By name.")
    store.add("quiet", 2, "publish", 1, B, at=_ago(days=39), listed=0, description="By name.")

    whole = await _usage(VIEWER)
    assert whole["window_days"] == 30
    assert whole["statement"] == (
        "Counts cover the last 30 days and are lower bounds: the request ledger can drop a "
        "row, so each number reads as at least that many. Loom does not record which "
        "sessions were shown the listing: a fetch counts a session that asked for the "
        "skill's text. A session's listing can carry 1 skill of this namespace: it takes "
        "one skill of each namespace in turn, each namespace's by name."
    )
    not_fetched = (
        "Not fetched from Loom in the last 30 days. A copy pulled to a folder is read "
        "without a fetch, so the skill may still be read from one."
    )
    assert [(s["name"], s["statement"], s["stale"]) for s in whole["skills"]] == [
        ("quiet", not_fetched, []),
        (NAME, not_fetched, []),
    ]

    # The namespace's own retention cuts the window, and the statement says so.
    store.retention_days = 7
    cut = await _usage(VIEWER, days=30)
    assert cut["window_days"] == 7
    assert cut["statement"].endswith("Fetches are kept for 7 days, so older ones are not counted.")
    assert store.ledger_asked[-1]["since"] == _ago(days=7)
    assert "in the last 7 days" in cut["skills"][0]["statement"]
    # A window inside the kept days is not cut.
    assert "are kept for" not in (await _usage(VIEWER, days=7))["statement"]
    # With no retention of its own, the namespace's ledger is kept as the table is.
    store.retention_days = 0
    monkeypatch.setattr(settings, "retention_agent_events_days", 1)
    table = await _usage(VIEWER, days=90)
    assert table["window_days"] == 1
    assert table["statement"].endswith("Fetches are kept for 1 day, so older ones are not counted.")

    for days in (0, 91):
        with pytest.raises(pydantic.ValidationError):
            SkillUsageInput(org=ORG, namespace=NAMESPACE, days=days)
    assert SkillUsageInput(org=ORG, namespace=NAMESPACE, days=90).days == 90


async def test_an_empty_namespace_answers_no_skill_and_the_statement(store: Skills) -> None:
    """Fails when a namespace with no skill answers an error or no statement, or asks
    the ledger for a hash."""
    answer = await _usage(VIEWER)
    assert answer["skills"] == [] and answer["window_days"] == 30
    assert "can carry 0 skills of this namespace" in answer["statement"]
    assert store.ledger_asked == [{"since": _ago(days=30), "published": {}, "limit": 10_001}]


async def test_a_cut_ledger_read_says_so(store: Skills, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a read the limit cut is answered as a whole one: the statement must
    name the limit, the row past it must not be counted, and a skill whose fetches are
    all past it must not be said to have none in the window."""
    monkeypatch.setattr(usage, "FETCH_GROUPS_MAX", 2)
    store.add(NAME, 1, "save", 1, A, at=_ago(days=3))
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=2))
    store.add("older", 1, "save", 1, B, at=_ago(days=3))
    store.add("older", 2, "publish", 1, B, at=_ago(days=2))
    store.add("draft-only", 1, "save", 1, C, at=_ago(days=1))
    store.fetched(B, _ago(days=1), session_id="old", subject="p")
    for n in range(3):
        store.fetched(A, _ago(hours=n + 1), session_id=f"s{n}", subject=f"p{n}")

    cut = await _usage(WRITER)

    assert store.ledger_asked[-1]["limit"] == 3
    assert cut["statement"].endswith(
        "The ledger read stopped at 2 rows, the most recent, so older fetches in the "
        "window are not counted."
    )
    by_name = {s["name"]: s for s in cut["skills"]}
    assert by_name[NAME]["fetches"][0]["sessions"] == 2
    # Every fetch of `older` is past the cut: the read holds none, the window may.
    pulled = (
        "A copy pulled to a folder is read without a fetch, so the skill may still be "
        "read from one."
    )
    assert by_name["older"]["fetches"] == []
    assert by_name["older"]["statement"] == (
        "No fetch is among the 2 ledger rows read, the most recent, so an older fetch in "
        f"the last 30 days may exist. {pulled}"
    )
    # The read asked for no hash of a skill that never published, so it hides none.
    not_fetched = f"Not fetched from Loom in the last 30 days. {pulled}"
    assert by_name["draft-only"]["statement"] == not_fetched
    # A read that fits is not said to be cut, and a skill with no fetch in it has none.
    del store.ledger[:2]
    whole = await _usage(WRITER)
    assert "stopped at" not in whole["statement"]
    assert {s["name"]: s["statement"] for s in whole["skills"]}["older"] == not_fetched


async def test_a_failed_ledger_read_fails_the_op(store: Skills) -> None:
    """Fails when a ledger read that raised is answered as no fetch."""
    store.add(NAME, 1, "save", 1, A, at=_ago(days=3))
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=2))
    store.ledger_fails = True
    with pytest.raises(RuntimeError, match="the ledger read failed"):
        await _usage(VIEWER)


async def test_skill_usage_stale_codes(store: Skills, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a code is missing for its case, a viewer gets `draft_waiting`, a draft
    inside the bound is called stale, the closed set holds another code than a waiting
    draft, an unknown operation and the two of a fork's original, or the registry is
    asked once a skill."""
    asked: list[list[str]] = []
    stored_operations = skills.stored_operations

    def against_registry(names: Sequence[str]) -> list[SkillOperation]:
        asked.append(list(names))
        return stored_operations(names)

    monkeypatch.setattr(skills, "stored_operations", against_registry)
    # `runbook`: published text that names an operation no build serves, and a draft
    # saved 15 days ago. `notes`: a known operation and a draft saved 13 days ago.
    store.add(NAME, 1, "save", 1, A, at=_ago(days=30), op_names=["memory.search", "memory.gone"])
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=29))
    store.add(NAME, 3, "save", 2, B, at=_ago(days=15))
    store.add("notes", 1, "save", 1, C, at=_ago(days=30), op_names=["memory.search", "loom_op"])
    store.add("notes", 2, "publish", 1, C, at=_ago(days=29))
    store.add("notes", 3, "save", 2, D, at=_ago(days=13))

    as_writer = {s["name"]: s for s in (await _usage(WRITER))["skills"]}
    assert as_writer[NAME]["stale"] == ["draft_waiting", "unknown_operation"]
    assert as_writer["notes"]["stale"] == []
    # One read of the registry a report, over the names of every served revision.
    assert asked == [["loom_op", "memory.gone", "memory.search"]]
    assert as_writer[NAME]["statement"].endswith(
        "A draft has waited for review for more than 14 days. The published revision "
        "names an operation this server does not serve."
    )
    # A draft is its writers' to read: a viewer learns the published text's code alone.
    as_viewer = {s["name"]: s for s in (await _usage(VIEWER))["skills"]}
    assert as_viewer[NAME]["stale"] == ["unknown_operation"]
    assert "draft" not in as_viewer[NAME]["statement"]
    assert as_viewer["notes"]["stale"] == []
    # The closed set of this build: each code has its sentence, and no other has one.
    assert set(usage._STALE_SENTENCE) == {
        usage.DRAFT_WAITING,
        usage.DRAFT_EVIDENCE_GONE,
        usage.UNKNOWN_OPERATION,
        usage.FORK_ORIGINAL_CHANGED,
        usage.FORK_ORIGINAL_GONE,
    }
    assert set(usage._STALE_SENTENCE) == {
        "draft_waiting",
        "draft_evidence_gone",
        "unknown_operation",
        "fork_original_changed",
        "fork_original_gone",
    }
    assert usage.DRAFT_WAITING_DAYS == 14


NOTES = "journal"
MEMORY_ID = "0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11"
RUN_ID = "run-2f4d8f0c"
GONE_SENTENCE = (
    "A draft names evidence that no longer exists, so it cannot be published. Save it "
    "again without that evidence."
)


def _cites(*entries: tuple[str, str]) -> str:
    """The `origin` of a save that names `entries`, each a kind and an id in `NOTES`."""
    return json.dumps(
        {"evidence": [{"kind": kind, "namespace": NOTES, "id": id} for kind, id in entries]}
    )


def _cited_draft(store: Skills) -> None:
    """`runbook`: revision 1 published, revision 2 an open draft saved a day ago that
    names a run and a memory, which both exist."""
    store.weak_reads = True
    store.runs.add((NOTES, RUN_ID))
    store.memories.add((NOTES, MEMORY_ID))
    store.add(NAME, 1, "save", 1, A, at=_ago(days=30))
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=29))
    origin = _cites(("run", RUN_ID), ("memory", MEMORY_ID))
    store.add(NAME, 3, "save", 2, B, at=_ago(days=1), origin=origin)


async def test_usage_marks_the_draft_whose_evidence_is_gone(store: Skills) -> None:
    """Fails when a draft that names a deleted row has no code, a draft whose rows all
    exist has one, the open draft's row is not part of the report's one point read, or
    the rows are read with sequential consistency."""
    _cited_draft(store)
    store.add("notes", 1, "save", 1, C, at=_ago(days=1), origin=_cites(("run", RUN_ID)))

    before = {s["name"]: s["stale"] for s in (await _usage(WRITER))["skills"]}
    assert before == {NAME: [], "notes": []}
    assert store.origins_asked == [[("notes", 1), (NAME, 3)]]

    store.memories.clear()
    after = {s["name"]: s["stale"] for s in (await _usage(WRITER))["skills"]}
    assert after == {NAME: ["draft_evidence_gone"], "notes": []}
    # Each distinct row once, in one call of each reader, not sequential.
    assert store.runs_asked[-1] == [(NOTES, RUN_ID)]
    assert store.memories_asked[-1] == [(NOTES, MEMORY_ID)]
    assert store.strong_asked == [False, False]
    assert usage.DRAFT_EVIDENCE_GONE == "draft_evidence_gone"


async def test_usage_clears_the_code_after_the_same_text_is_saved_without_the_entry(
    store: Skills,
) -> None:
    """Fails when the code stays on a skill whose draft was saved again, with the same
    files, without the entry that is gone."""
    _cited_draft(store)
    store.memories.clear()
    [blocked] = (await _usage(WRITER))["skills"]
    assert blocked["stale"] == ["draft_evidence_gone"]

    store.add(NAME, 4, "save", 3, B, at=_ago(hours=1), origin=_cites(("run", RUN_ID)))

    [cleared] = (await _usage(WRITER))["skills"]
    assert cleared["stale"] == [] and "evidence" not in cleared["statement"]
    assert store.origins_asked[-1] == [(NAME, 4)]


async def test_usage_withholds_the_code_below_writer(store: Skills) -> None:
    """Fails when a viewer is answered the code or its sentence, or when the open
    drafts' rows are asked for or a liveness read runs for that caller."""
    _cited_draft(store)
    store.memories.clear()

    [skill] = (await _usage(VIEWER))["skills"]

    assert skill["stale"] == [] and "evidence" not in skill["statement"]
    assert store.origins_asked == [] and store.evidence_reads == []
    # An administrator writes the namespace and is told.
    [as_admin] = (await _usage(ADMIN))["skills"]
    assert as_admin["stale"] == ["draft_evidence_gone"]


async def test_usage_checks_open_drafts_only(store: Skills) -> None:
    """Fails when a published revision whose evidence was deleted later, or a rejected
    draft, gets the code or costs a liveness read."""
    store.weak_reads = True
    origin = _cites(("memory", MEMORY_ID))
    store.add(NAME, 1, "save", 1, A, at=_ago(days=30), origin=origin)
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=29))
    store.add("notes", 1, "save", 1, B, at=_ago(days=3), origin=origin)
    store.add("notes", 2, "reject", 1, B, at=_ago(days=2))
    store.add("zeta", 1, "save", 1, C, at=_ago(days=1), origin=origin)

    answer = await _usage(WRITER)

    assert {s["name"]: s["stale"] for s in answer["skills"]} == {
        NAME: [],
        "notes": [],
        "zeta": ["draft_evidence_gone"],
    }
    # The open draft's row alone is asked for, and its one memory read.
    assert store.origins_asked == [[("zeta", 1)]]
    assert store.evidence_reads == [("memory", False)]


async def test_a_namespace_without_a_draft_or_an_import_adds_no_statement(store: Skills) -> None:
    """Fails when a namespace with no open draft and no imported save pays the point
    read of an `origin`, or when a namespace whose drafts cite nothing pays a liveness
    read."""
    store.add(NAME, 1, "save", 1, A, at=_ago(days=30))
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=29))

    await _usage(WRITER)
    assert store.origins_asked == [] and store.evidence_reads == []

    # A draft that cites nothing: the one point read, and no liveness read.
    store.add(NAME, 3, "save", 2, B, at=_ago(days=1))
    [skill] = (await _usage(WRITER))["skills"]
    assert skill["stale"] == []
    assert store.origins_asked == [[(NAME, 3)]] and store.evidence_reads == []


async def test_the_code_has_its_sentence_in_the_skills_statement(store: Skills) -> None:
    """Fails when the statement of a skill with the code lacks the sentence, the code is
    not answered after `draft_waiting` and before `unknown_operation`, or the sentence
    names a namespace or an id."""
    store.weak_reads = True
    store.add(NAME, 1, "save", 1, A, at=_ago(days=30), op_names=["memory.gone"])
    store.add(NAME, 2, "publish", 1, A, at=_ago(days=29))
    store.add(NAME, 3, "save", 2, B, at=_ago(days=15), origin=_cites(("memory", MEMORY_ID)))

    [skill] = (await _usage(WRITER))["skills"]

    assert skill["stale"] == ["draft_waiting", "draft_evidence_gone", "unknown_operation"]
    assert skill["statement"].endswith(
        f"A draft has waited for review for more than 14 days. {GONE_SENTENCE} The "
        "published revision names an operation this server does not serve."
    )
    assert usage._STALE_SENTENCE[usage.DRAFT_EVIDENCE_GONE] == GONE_SENTENCE
    assert NOTES not in skill["statement"] and MEMORY_ID not in skill["statement"]


async def test_a_reader_is_reported_only_the_skills_it_lists(store: Skills) -> None:
    """Fails when a caller below WRITER is answered a skill with nothing published, an
    archived one, or a revision that was never published, or when a writer loses one."""
    _history(store)
    store.add("draft-only", 1, "save", 1, C, at=_ago(days=2))
    store.add("stopped", 1, "save", 1, D, at=_ago(days=20))
    store.add("stopped", 2, "publish", 1, D, at=_ago(days=19))
    store.add("stopped", 3, "archive", 1, D, at=_ago(days=18))
    store.fetched(D, _ago(days=18, hours=12), session_id="s", subject="alice")

    assert [s["name"] for s in (await _usage(VIEWER))["skills"]] == [NAME]
    for name in ("draft-only", "stopped", "no-such-skill"):
        named = await _usage(VIEWER, name=name)
        assert named["skills"] == [], name
        assert named["statement"] == (await _usage(VIEWER))["statement"]
    [named] = (await _usage(VIEWER, name=NAME))["skills"]
    assert named["name"] == NAME and named["published_revision"] == 2
    # A viewer's read asks the ledger for no hash of a skill it is not listed.
    assert set(store.ledger_asked[-1]["published"]) == {A, B}

    as_writer = {s["name"]: s for s in (await _usage(WRITER))["skills"]}
    assert sorted(as_writer) == ["draft-only", NAME, "stopped"]
    assert as_writer["draft-only"]["fetches"] == [] and not as_writer["draft-only"]["stale"]
    assert as_writer["draft-only"]["published_revision"] == 0
    # An archived skill serves nothing; its fetches while it was served are a writer's.
    assert as_writer["stopped"]["published_at"] is None
    assert [f["revision"] for f in as_writer["stopped"]["fetches"]] == [1]


async def test_skill_usage_by_subject(store: Skills, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a caller below ADMIN gets subjects, when they are answered unasked,
    or when an inspector's rows are left out of them."""
    _history(store)
    store.fetched(A, _ago(days=19), session_id="s1", subject="alice")
    store.fetched(A, _ago(days=12), session_id="s2", subject="alice")
    store.fetched(B, _ago(days=3), session_id="s3", subject="alice", transport="http")
    store.fetched(B, _ago(days=2), session_id="s4", subject="dana", consumer=UI_CONSUMER)

    for auth in (VIEWER, WRITER):
        with pytest.raises(AuthInsufficientError, match="needs admin"):
            await _usage(auth, by_subject=True)
    assert (await _usage(ADMIN))["skills"][0]["subjects"] == []

    [skill] = (await _usage(ADMIN, by_subject=True))["skills"]
    assert skill["subjects"] == [
        {
            "subject": "alice",
            "revision": 2,
            "transport": "http",
            "consumer": "user",
            "first_at": _ago(days=3),
            "last_at": _ago(days=3),
        },
        {
            "subject": "dana",
            "revision": 2,
            "transport": "mcp",
            "consumer": UI_CONSUMER,
            "first_at": _ago(days=2),
            "last_at": _ago(days=2),
        },
        {
            "subject": "alice",
            "revision": 1,
            "transport": "mcp",
            "consumer": "user",
            "first_at": _ago(days=19),
            "last_at": _ago(days=12),
        },
    ]
    # With sign-in off every namespace is the one user's; with it on, no principal is
    # nobody's administrator.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert (await _usage(None, by_subject=True))["skills"][0]["subjects"]
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    with pytest.raises(AuthInsufficientError):
        await _usage(None, by_subject=True)


class _Recording:
    """A client that keeps what it was sent and answers no row."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, params or {}))
        return []


async def test_skill_usage_statement_shape() -> None:
    """Fails when the ledger statement lacks the `(org, namespace)` prefix, the `ts`
    bound or the `LIMIT`, formats a value into its text, is sent with no hash to look
    for, or when either read selects skill text."""
    ch = _Recording()
    since, at = NOW - timedelta(days=30), NOW - timedelta(days=2)
    assert await skill_fetches.fetch_groups(ORG, NAMESPACE, since, {}, 7, ch=ch) == []
    assert ch.sent == []
    await skill_fetches.fetch_groups(ORG, NAMESPACE, since, {A: at}, 7, ch=ch)
    await repo.usage_acts(ORG, NAMESPACE, ch=ch)
    (ledger, ledger_params), (acts, acts_params) = ch.sent

    assert (
        "WHERE org = {org:String} AND namespace = {ns:String} AND ts >= {since:DateTime64(3)} "
        "AND operation = 'skill.get' AND kind != 'worker' AND success" in ledger
    )
    assert ledger.endswith("LIMIT {limit:UInt32}")
    assert "has({hashes:Array(String)}, content_sha256)" in ledger
    assert "loom.agent_events" in ledger and "loom.skills" not in ledger
    assert not any(value in ledger for value in (ORG, NAMESPACE, A))
    assert ledger_params == {
        "org": ORG,
        "ns": NAMESPACE,
        "since": since,
        "hashes": [A],
        "published": [at],
        "limit": 7,
    }
    # The ledger keeps the hash a read answered, never its text.
    selected = ledger.split(" FROM ", 1)[0]
    assert selected == (
        "SELECT content_sha256, session_id, subject, consumer, transport, "
        "count() AS fetches, min(ts) AS first_at, max(ts) AS last_at"
    )

    columns = acts.split(" FROM ", 1)[0].removeprefix("SELECT ").split(", ")
    assert "op_names" in columns and not {"content", "files", "origin", "note"} & set(columns)
    assert "WHERE org = {org:String} AND namespace = {ns:String} " in acts
    assert acts_params == {"org": ORG, "ns": NAMESPACE} and NAMESPACE not in acts


def _event(ts: datetime, sha: str, **fields: Any) -> str:
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NAMESPACE,
        "session_id": "-",
        "subject": "alice",
        "consumer": "user",
        "transport": "mcp",
        "operation": "skill.get",
        "kind": "",
        "success": 1,
    }
    row |= fields
    plain = ", ".join(f"'{row[name]}'" for name in sorted(row) if name != "success")
    names = ", ".join(name for name in sorted(row) if name != "success")
    args = f"map('out_content_sha256', '{sha}', 'out_found', 'true')"
    return (
        f"INSERT INTO loom.agent_events (ts, {names}, success, agent, user_id, request_id, "
        f"latency_ms, args) VALUES ('{ts:%Y-%m-%d %H:%M:%S}', {plain}, {row['success']}, "
        f"'a', '-', 'r', 1, {args})"
    )


@needs_clickhouse
def test_the_ledger_statement_counts_a_fetch_from_its_publish_on() -> None:
    """Fails when the statement answers a read before the hash's publish or the
    window, a read of a hash not asked for, a failed call, a worker's row, another
    operation or another namespace, or when it groups two sessions as one."""
    since, at = NOW - timedelta(days=30), NOW - timedelta(days=10)
    setup = [
        ddl("agent_events"),
        ddl("agent_events_private"),
        _event(NOW - timedelta(days=9), A, session_id="s1"),
        _event(NOW - timedelta(days=8), A, session_id="s1"),
        _event(NOW - timedelta(days=7), A, session_id="s2", transport="http"),
        _event(NOW - timedelta(days=6), A, session_id="s3", subject="dana", consumer=UI_CONSUMER),
        # None of these is a fetch of `A`.
        _event(NOW - timedelta(days=11), A, session_id="before-publish"),
        _event(NOW - timedelta(days=5), B, session_id="other-hash"),
        _event(NOW - timedelta(days=5), A, session_id="failed", success=0),
        _event(NOW - timedelta(days=5), A, session_id="worker", kind="worker"),
        _event(NOW - timedelta(days=5), A, session_id="other-op", operation="skill.check"),
        _event(NOW - timedelta(days=5), A, session_id="other-ns", namespace="elsewhere"),
        _event(NOW - timedelta(days=5), A, session_id="other-org", org="other"),
    ]
    params = {
        "org": ORG,
        "ns": NAMESPACE,
        "since": since,
        "hashes": [A],
        "published": [at],
        "limit": 10,
    }
    rows = run(setup, skill_fetches.FETCHES, params)
    assert [(r["session_id"], r["consumer"], r["transport"], int(r["fetches"])) for r in rows] == [
        ("s3", UI_CONSUMER, "mcp", 1),
        ("s2", "user", "http", 1),
        ("s1", "user", "mcp", 2),
    ]
    assert {r["content_sha256"] for r in rows} == {A}
    # The window bounds the read whatever the publish time, and the limit cuts it.
    late = run(setup, skill_fetches.FETCHES, {**params, "since": NOW - timedelta(days=7, hours=1)})
    assert [r["session_id"] for r in late] == ["s3", "s2"]
    assert len(run(setup, skill_fetches.FETCHES, {**params, "limit": 1})) == 1


def test_the_dashboard_says_what_a_stale_code_means_in_the_servers_sentence() -> None:
    """Fails when the dashboard's meaning of a stale code is not the sentence the server
    appends to a skill's statement for it, or a code has no label there."""
    labels = (REPO_ROOT / "frontend/src/views/skills/stale.tsx").read_text(encoding="utf-8")
    for code, sentence in usage._STALE_SENTENCE.items():
        assert f"  {code}: {{" in labels, code
        assert sentence in labels, code


def test_the_op_is_a_read_of_the_namespace_and_experimental() -> None:
    """Fails when the op is declared a write, audited, stable, or below VIEWER."""
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["skill.usage"]
    assert op.read_only and op.idempotent and not op.audit
    assert op.maturity == "experimental" and op.required_role is Role.VIEWER
