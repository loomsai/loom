"""The refs a memory's text names, the state of their items and the mark
(`server.memory.domain.event_refs`)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.hashing import hash_text
from server.memory.domain.event_refs import (
    _CUES,
    CUE_CLASSES,
    MAX_REFS,
    NEAR_CUES,
    EventFlag,
    Found,
    ItemState,
    branch_state,
    closed_after_write,
    extract,
    instruction,
    item_state,
    marks,
    phrase,
    slot_line,
)

URL = "https://github.com/acme/widgets"

# (text, the (ref, cue) pairs extract finds in it)
POSITIVES = [
    ("Keep the old reader until #12 lands.", [("12", "until")]),
    ("Keep the gate off until #12 is merged.", [("12", "until")]),
    ("Re-enable the check once #12 is fixed.", [("12", "until")]),
    ("Turn the flag on after #12 is merged.", [("12", "until")]),
    ("Turn the flag on after #12 lands.", [("12", "until")]),
    ("Blocked until #12 lands.", [("12", "until")]),
    (
        "Keep the gate off until #12, #13 or PR #14 land.",
        [("12", "until"), ("13", "until"), ("14", "until")],
    ),
    ("In progress on PR #77.", [("77", "in_progress")]),
    ("WIP in PR#77.", [("77", "in_progress")]),
    ("PR 77 is not merged yet.", [("77", "not_merged")]),
    ("PR 77 hasn't landed.", [("77", "not_merged")]),
    ("Draft PR #77 adds the loader.", [("77", "draft")]),
    ("Gate is off; once #12 has merged, re-enable it.", [("12", "")]),
    ("A work in progress: once #12 has merged, re-enable it.", [("12", "in_progress")]),
    ("Keep it until #0012 lands.", [("12", "until")]),
    (  # a near cue counts from each of its matches, not only the first
        "The deploy waits until the infra team approves it today and the migration until #12 "
        "lands.",
        [("12", "until")],
    ),
]
NEGATIVES = [
    ("Fixed in #12.", [("12", "")]),
    ("#12 was merged last week.", [("12", "")]),
    ("#12 has been merged.", [("12", "")]),
    ("Draft work resolved by #12.", [("12", "")]),
    ("See PR #12 for why.", [("12", "")]),
    ("Keep it until #4127 lands, see #4090.", [("4127", "until"), ("4090", "")]),
    ("This is the #1 priority.", [("1", "")]),
    ("The entity &#123; renders a brace.", []),
    ("Open page#12 in the guide.", []),
    ("Tag #12abc names no item.", []),
    ("Colours #ff0000 and #00ff00 stay.", []),
    ("Waiting on #000.", []),
    ("Nothing here names an item.", []),
    # "waiting", "blocked", "open" and "TODO" wording cues nothing
    ("Auth refactor waiting on PR #4127.", [("4127", "")]),
    ("Waiting for #12 to be merged.", [("12", "")]),
    ("The fix is pending review in PR #31.", [("31", "")]),
    ("The loader depends on #20.", [("20", "")]),
    ("Blocked by #12 and #13.", [("12", ""), ("13", "")]),
    ("Blocked by #12, #13 or PR #14.", [("12", ""), ("13", ""), ("14", "")]),
    ("issue#9 is still open.", [("9", "")]),
    ("pull request #9 remains open.", [("9", "")]),
    ("TODO: drop the shim after issue #9.", [("9", "")]),
    ("Follow-up in #55 moves the cleanup.", [("55", "")]),
]
# (text, the (ref, cue) pairs extract finds in it): "waiting", "blocked", "open" or "TODO"
# wording beside a cue's wording takes that cue
KEPT_BESIDE_DROPPED = [
    ("Auth refactor in progress, waiting on PR #4127.", [("4127", "in_progress")]),
    ("Blocked by #12, still a draft.", [("12", "draft")]),
    ("The fix is pending review, PR #31 is not merged yet.", [("31", "not_merged")]),
    ("Blocked by #12 until the vendor ships.", [("12", "until")]),
]
URLS = [
    (
        f"Keep it until {URL}/pull/4127 lands.",
        [Found("4127", "until", URL)],
    ),
    (
        f"Hold it until {URL}/issues/12 is fixed, see #13 too.",
        [Found("12", "until", URL), Found("13", "", "")],
    ),
    (
        f"Read {URL}/pull/4127#discussion_r1 first.",
        [Found("4127", "", URL)],
    ),
    (
        "Until https://git.example.com:8443/acme/widgets/pull/5 lands, keep it.",
        [Found("5", "until", "https://git.example.com:8443/acme/widgets")],
    ),
    (  # a URL cited as done takes no sentence-wide cue
        f"Fixed in {URL}/pull/12, the draft docs follow.",
        [Found("12", "", URL)],
    ),
    (  # a number cited as done leaves another repository's item of that number cued
        "#12 was merged, but https://github.com/acme/gears/pull/12 is still a draft.",
        [Found("12", "", ""), Found("12", "draft", "https://github.com/acme/gears")],
    ),
]
# (text, the (ref, cue) pairs extract finds in it): the branches a text names
BRANCHES = [
    ("Auth work in progress on branch feat/x, no PR yet.", [("feat/x", "in_progress")]),
    ("The `fix/login-race` branch is a draft.", [("fix/login-race", "draft")]),
    ("Keep the shim until the work on feat/auth-tokens lands.", [("feat/auth-tokens", "until")]),
    ("Not merged yet, branch 'spike_parser'.", [("spike_parser", "not_merged")]),
    ("WIP on origin/feat-z.", [("feat-z", "in_progress")]),  # the remote is dropped
    ("Keep it until #12 and branch feat/y land.", [("12", "until"), ("feat/y", "until")]),
    ("See branch feat/x for the old reader.", [("feat/x", "")]),
    ("Branch: feat/x, in progress.", [("feat/x", "in_progress")]),
    ("Work in progress on the feat/x branch.", [("feat/x", "in_progress")]),
    # a path, a file, a plain word, a date, the trunk and a release line name no branch
    ("Blocked on server/auth/ for now.", []),
    ("WIP on server/auth/tokens.py.", []),
    ("Work in progress on the reader.", []),
    ("Merged on 2026-12-09, follow-up pending.", []),
    ("Rebased on origin/main, WIP.", []),
    ("Draft on release/26.3 and branch release-1.0.", []),
    ("Waiting on -n to pass.", []),
    # "on" or a trailing "branch" with a name of no `/` is prose: "read-only", "user_id"
    ("TODO: add an index on user_id.", []),
    ("Runs on read-only replicas until #12 lands.", [("12", "until")]),
    ("Builds on x86_64 only.", []),
    ("Keep the long-lived branch as it is, WIP.", []),
]
# (text, its ref's cue): a near class near its number, then far from it or past a clause
# break, then the other classes far from it
NEAR_AND_FAR = [
    ("Until #12 lands keep it.", "until"),
    ("Keep the old path until the nightly migration has finished everywhere, see #12.", ""),
    ("Keep it until the release, unlike #12.", ""),
    (
        "We are waiting for a reply from the platform team about #12, work in progress.",
        "in_progress",
    ),
    ("Work in progress across many teams and many repositories and also in #12.", "in_progress"),
    ("A draft that touches many modules across the whole repository is #12.", "draft"),
    (
        "Several reviews across many teams are still needed, so it is not merged yet: #12.",
        "not_merged",
    ),
]


def _pairs(found: list[Found]) -> list[tuple[str, str]]:
    return [(f.ref, f.cue) for f in found]


@pytest.mark.parametrize(("text", "want"), POSITIVES + NEGATIVES)
def test_extraction_fixture(text: str, want: list[tuple[str, str]]) -> None:
    assert _pairs(extract(text)) == want


@pytest.mark.parametrize(("text", "want"), KEPT_BESIDE_DROPPED)
def test_a_kept_class_wins_over_dropped_wording(text: str, want: list[tuple[str, str]]) -> None:
    assert _pairs(extract(text)) == want


@pytest.mark.parametrize(("text", "want"), BRANCHES)
def test_branch_forms(text: str, want: list[tuple[str, str]]) -> None:
    assert _pairs(extract(text)) == want


def test_a_branch_name_is_never_a_number() -> None:
    """A branch ref and a number ref share the ref column: a kept name always holds a
    letter and a separator, so it never reads as digits."""
    assert all(not f.ref.isdigit() for f in extract("Draft on fix/12 and branch 12_b."))


@pytest.mark.parametrize(("text", "want"), URLS)
def test_url_forms(text: str, want: list[Found]) -> None:
    assert extract(text) == want


@pytest.mark.parametrize(("text", "cue"), NEAR_AND_FAR)
def test_near_cues_count_only_near_the_number(text: str, cue: str) -> None:
    assert _pairs(extract(text)) == [("12", cue)]


def test_a_cued_mention_wins_over_an_uncued_one() -> None:
    assert _pairs(extract("See #12 for why. Keep it until #12 lands.")) == [("12", "until")]
    assert _pairs(extract("Keep it until #12 lands. See #12 for why.")) == [("12", "until")]


def test_extraction_keeps_at_most_max_refs() -> None:
    text = " ".join(f"#{n}" for n in range(1, 60))
    assert [f.ref for f in extract(text)] == [str(n) for n in range(1, MAX_REFS + 1)]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "until #12 lands " * 1_250_000,  # 20 MB
        json.dumps({"status": "until #12 lands", "items": [{"pr": "#13"}]}),
        bytes(range(256)).decode("latin-1") * 4,
        "#" * 50_000,
        "until a b c d e f g h #1 a b c d e f g h " * 2_000,  # every cue far from its ref
    ],
)
def test_extraction_is_total(text: str) -> None:
    start = time.monotonic()
    extract(text)
    assert time.monotonic() - start < 2


# --- item state ------------------------------------------------------------------------

T0 = datetime(2026, 12, 1, tzinfo=UTC)
EPOCH = datetime(1970, 1, 1)


def _gh(**fields: Any) -> dict[str, Any]:
    row = {
        "src": "gh",
        "is_pr": 1,
        "state": "open",
        "state_reason": "",
        "opened_at": T0,
        "merged_at": None,
        "closed_at": None,
        "title": "Rewrite the reader",
    }
    return row | fields


def _pr(**fields: Any) -> dict[str, Any]:
    return {
        "src": "pr",
        "opened_at": T0,
        "merged_at": T0 + timedelta(days=2),
        "title": "PR",
    } | fields


DAY2, DAY3 = T0 + timedelta(days=2), T0 + timedelta(days=3)


@pytest.mark.parametrize(
    ("rows", "want"),
    [
        ([], ItemState.UNKNOWN),
        (
            [_gh(state="closed", merged_at=DAY2, closed_at=DAY2)],
            ItemState("pr", "merged", "", T0, DAY2, "Rewrite the reader"),
        ),
        (  # a stale open row beside the merged PR's history row: the merge wins
            [_gh(), _pr()],
            ItemState("pr", "merged", "", T0, DAY2, "Rewrite the reader"),
        ),
        ([_pr(title="")], ItemState("pr", "merged", "", T0, DAY2, "")),
        ([_pr()], ItemState("pr", "merged", "", T0, DAY2, "PR")),
        (
            [_gh(state="closed", closed_at=DAY3)],
            ItemState("pr", "closed", "", T0, DAY3, "Rewrite the reader"),
        ),
        (
            [_gh(is_pr=0, state="closed", state_reason="completed", closed_at=DAY3)],
            ItemState("issue", "closed", "completed", T0, DAY3, "Rewrite the reader"),
        ),
        (
            [_gh(is_pr=0, state="closed", state_reason="not_planned", closed_at=DAY3)],
            ItemState("issue", "closed", "not_planned", T0, DAY3, "Rewrite the reader"),
        ),
        (  # reopened: an open issue that once closed
            [_gh(is_pr=0, state="open", state_reason="reopened", closed_at=DAY2)],
            ItemState("issue", "open", "reopened", T0, None, "Rewrite the reader"),
        ),
        (  # an old anonymous history row holds the epoch for times it does not know
            [_pr(opened_at=EPOCH, merged_at=EPOCH)],
            ItemState("pr", "merged", "", None, None, "PR"),
        ),
        (  # naive mirror times are UTC
            [_pr(opened_at=T0.replace(tzinfo=None), merged_at=DAY2.replace(tzinfo=None))],
            ItemState("pr", "merged", "", T0, DAY2, "PR"),
        ),
    ],
)
def test_item_state_truth_table(rows: list[dict[str, Any]], want: ItemState) -> None:
    assert item_state(rows) == want


@pytest.mark.parametrize(
    ("row", "want"),
    [
        (None, ItemState.UNKNOWN),
        ({"pr": 7, "last_merged_at": DAY2}, ItemState("branch", "merged", "", None, DAY2, "", 7)),
        (  # naive mirror times are UTC
            {"pr": 7, "last_merged_at": DAY2.replace(tzinfo=None)},
            ItemState("branch", "merged", "", None, DAY2, "", 7),
        ),
    ],
)
def test_branch_state(row: dict[str, Any] | None, want: ItemState) -> None:
    assert branch_state(row) == want


# --- the mark --------------------------------------------------------------------------

WRITTEN = T0 + timedelta(days=1)
MERGED = ItemState("pr", "merged", "", T0, DAY2, "Rewrite the reader")


def _ref(**fields: Any) -> dict[str, Any]:
    row = {
        "ref": "4127",
        "cue": "in_progress",
        "code_namespace": "code-widgets",
        "inputs_hash": "inputs-1",
        "written_at": WRITTEN,
    }
    return row | fields


def _head(**fields: Any) -> dict[str, Any]:
    row = {"status": "active", "tombstoned_at": None, "sha": "text-sha"}
    return row | fields


@pytest.mark.parametrize(
    ("ref", "item", "want"),
    [
        (_ref(), MERGED, True),
        (_ref(), ItemState("pr", "open", "", T0), False),
        (_ref(), ItemState.UNKNOWN, False),
        (_ref(written_at=DAY3), MERGED, False),  # text written after the event
        (_ref(written_at=DAY2), MERGED, False),  # at the event
        (_ref(written_at=None), MERGED, False),
        (_ref(written_at=WRITTEN.replace(tzinfo=None)), MERGED, True),
        (_ref(), ItemState("pr", "merged", "", None, DAY2), False),  # opening unknown
        (_ref(), ItemState("pr", "merged", "", DAY2, DAY3), False),  # opened after the write
        (_ref(), ItemState("pr", "merged", "", T0, None), False),
        (_ref(), ItemState("branch", "merged", "", None, DAY2, pr=7), True),
        (_ref(), ItemState("issue", "closed", "duplicate", T0, DAY2), False),
        (_ref(), ItemState("issue", "closed", "not_planned", T0, DAY2), True),
        (_ref(), ItemState("issue", "closed", "completed", T0, DAY2), True),
        (_ref(), ItemState("issue", "open", "reopened", T0, None), False),
    ],
)
def test_closed_after_write_truth_table(ref: dict[str, Any], item: ItemState, want: bool) -> None:
    assert closed_after_write(ref, item) is want


def _attested(by: str, at: datetime, sha: str = "text-sha") -> dict[str, Any]:
    return _head(verified_by=by, verified_sha256=hash_text(sha), verified_at=at)


@pytest.mark.parametrize(
    ("ref", "head", "want"),
    [
        (_ref(), _head(), True),
        (_ref(), _head(status="conflicted"), True),
        (_ref(), {"status": "active", "content_sha256": "text-sha"}, True),
        (_ref(cue=""), _head(), False),
        (_ref(code_namespace="repo:2b362b4d78"), _head(), False),  # a tag row: coverage only
        (_ref(inputs_hash="inputs-0"), _head(), False),  # made from older text
        (_ref(written_at=DAY3), _head(), False),
        (_ref(), _head(status="archived"), False),
        (_ref(), _head(status="duplicate"), False),
        (_ref(), _head(tombstoned_at=DAY3), False),
        (_ref(), _attested("human:ada", DAY3), False),  # a person kept it after the event
        (_ref(), _attested("process:ci-bot", DAY3), False),  # and so did a service account
        (_ref(), _attested("human:ada", DAY2), False),  # at the event
        (_ref(), _attested("human:ada", WRITTEN), True),  # before the event
        (_ref(), _attested("human:ada", DAY3, sha="older-sha"), True),  # of older text
        (_ref(), _head(verified_by="human:ada", verified_sha256="", verified_at=DAY3), True),
        (
            _ref(),
            _head(verified_by="", verified_sha256=hash_text("text-sha"), verified_at=DAY3),
            True,
        ),
    ],
)
def test_marks_truth_table(ref: dict[str, Any], head: dict[str, Any], want: bool) -> None:
    assert marks(ref, MERGED, head, "inputs-1") is want


@pytest.mark.parametrize("cue", sorted(CUE_CLASSES))
def test_every_cue_class_marks(cue: str) -> None:
    assert marks(_ref(cue=cue), MERGED, _head(), "inputs-1")


def test_extraction_and_reads_know_the_same_classes() -> None:
    """A class dropped from extraction is dropped from the honoured set too, and the
    reverse, in the same `CUE_VERSION` bump."""
    assert {cue for cue, _ in _CUES} == CUE_CLASSES
    assert NEAR_CUES <= CUE_CLASSES


@pytest.mark.parametrize(
    ("cue", "text"),
    [
        ("waiting", "Waiting on PR #4127."),
        ("blocked", "Blocked by #12."),
        ("open", "issue#9 is still open."),
        ("todo", "TODO: drop the shim after issue #9."),
    ],
)
def test_dropped_class_never_marks(cue: str, text: str) -> None:
    """A class extraction does not know: its wording cues nothing, and a row an older
    build wrote under it, which stays until the event backfill extracts the memory
    again, never marks."""
    assert [f.cue for f in extract(text)] == [""]
    assert not marks(_ref(cue=cue), MERGED, _head(), "inputs-1")


def test_an_unknown_class_never_marks() -> None:
    """A row a newer build wrote under a class this build does not know never marks."""
    assert not marks(_ref(cue="stalled"), MERGED, _head(), "inputs-1")


def test_text_written_after_event_is_not_marked() -> None:
    assert not marks(_ref(written_at=DAY3), MERGED, _head(), "inputs-1")


def test_a_branch_merged_after_the_write_marks() -> None:
    """A branch has no opening time: its PR merging after the text was written marks."""
    merged = branch_state({"pr": 7, "last_merged_at": DAY2})
    assert marks(_ref(ref="feat/x"), merged, _head(), "inputs-1")
    assert not marks(_ref(ref="feat/x", written_at=DAY3), merged, _head(), "inputs-1")


# --- what a read serves ----------------------------------------------------------------

AT = datetime(2026, 12, 9, 23, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("fields", "want"),
    [
        ({"ref": "#4127", "kind": "pr", "state": "merged"}, "PR #4127 merged 2026-12-09"),
        (
            {"ref": "#4127", "kind": "pr", "state": "closed"},
            "PR #4127 closed without merging 2026-12-09",
        ),
        (
            {"ref": "#12", "kind": "issue", "state": "closed", "state_reason": "completed"},
            "issue #12 closed 2026-12-09",
        ),
        (
            {"ref": "#12", "kind": "issue", "state": "closed", "state_reason": "not_planned"},
            "issue #12 closed as not planned 2026-12-09",
        ),
        (
            {"ref": "feat/reader", "kind": "branch", "state": "merged", "pr": 7},
            "branch feat/reader merged in PR #7 2026-12-09",
        ),
    ],
)
def test_phrase(fields: dict[str, Any], want: str) -> None:
    flag = EventFlag(at=AT, cue="in_progress", **fields)
    assert phrase(flag) == want
    assert phrase(flag.model_dump()) == want
    assert phrase(flag.model_dump(mode="json")) == want


def test_phrase_dates_in_utc() -> None:
    at = datetime(2026, 12, 10, 1, 0, tzinfo=UTC).astimezone(datetime.now().astimezone().tzinfo)
    flag = EventFlag(ref="#1", kind="pr", state="merged", at=at, cue="in_progress")
    assert phrase(flag) == "PR #1 merged 2026-12-10"


FLAG = EventFlag(ref="#4127", kind="pr", state="merged", at=AT, cue="in_progress")


def test_slot_line_fits_and_reads() -> None:
    line = slot_line("project/status/auth", "Auth refactor\nwaiting on PR #4127.", FLAG)
    assert line == (
        'Out of date: project/status/auth "Auth refactor waiting on PR #4127."'
        " — PR #4127 merged 2026-12-09."
    )


def test_slot_line_cuts_long_text() -> None:
    line = slot_line("project/status/auth", "word " * 500, FLAG)
    assert len(line) == 128
    assert '…" — PR #4127 merged 2026-12-09.' in line


def test_slot_line_cuts_long_keys() -> None:
    line = slot_line("k" * 300, "Auth refactor waiting on PR #4127 to land soon.", FLAG)
    assert len(line) <= 128
    key, excerpt = line.removeprefix("Out of date: ").split(' "', 1)
    assert key.endswith("…")
    assert len(excerpt.split('"')[0]) == 24


def test_instruction_names_process_actor_without_sign_in() -> None:
    """Slot 1's line under its items says when to ask, keeps by memory_id and
    content_sha256, and names `actor "process:you"` only on a server without sign-in,
    where an MCP call carries no token. It fits the section's budget (64 tokens)."""
    for single_user in (False, True):
        for n in (1, 2):
            text = instruction(single_user, n, verify=True)
            assert text.startswith("Before relying on ")
            assert "memory_id and content_sha256" in text
            assert text.endswith("change nothing without an answer.")
            assert ('actor "process:you"' in text) is single_user
            assert len(text) <= (256 if single_user else 232)
    one, two = instruction(False, 1, verify=True), instruction(True, 2, verify=True)
    assert "relying on it," in one and "or keep it (" in one
    assert "relying on these," in two and "or keep each (" in two
    assert one == (
        "Before relying on it, or at the end of the task, ask the user once whether to update, "
        "delete or keep it (keep: loom_op memory.verify with the memory_id and content_sha256 "
        "from loom_memory_get); change nothing without an answer."
    )


def test_instruction_without_a_keep_names_no_operation() -> None:
    """For a request narrowed to one user or session the line says when to ask and what
    to offer, and names no keep operation (a token narrowed that way is refused
    `memory.verify`); the request's scope decides for every form."""
    assert instruction(False, 2, verify=False) == (
        "Before relying on these, or at the end of the task, ask the user once whether to "
        "update, delete or keep each; change nothing without an answer."
    )
    assert instruction(False, 1, verify=False) == (
        "Before relying on it, or at the end of the task, ask the user once whether to "
        "update, delete or keep it; change nothing without an answer."
    )
    for single_user in (False, True):
        text = instruction(single_user, 2, verify=False)
        assert not any(word in text for word in ("memory.verify", "loom_op", "loom_memory_get"))
        assert "process:you" not in text
