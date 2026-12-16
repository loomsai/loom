"""skill.get and namespace.guide_get at a past record time, end to end against the
running control plane.

A skill's acts and a guide's revisions are written straight into their tables with
times hours in the past, so the instants asked lie outside the settle window and every
answer is final. The answers are read through the ops.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._skills import Space, folder, manifest_sha

_ACT_COLUMNS = [
    "org",
    "namespace",
    "name",
    "seq",
    "act",
    "revision",
    "content_sha256",
    "description",
    "content",
    "actor",
    "source_class",
    "at",
]
_GUIDE_COLUMNS = [
    "org",
    "namespace",
    "revision",
    "content",
    "summary",
    "note",
    "updated_by",
    "updated_at",
]
# Only an answer for another time carries these.
_PAST_FIELDS = ("coverage", "since", "superseded_at", "recorded_at")


# One reading of the clock for the module: every time a test names is this many hours
# before it, so a row's time and the time asked never straddle a second.
_NOW = datetime.now(UTC).replace(microsecond=0)


def _hours_ago(hours: float) -> datetime:
    return _NOW - timedelta(hours=hours)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _at(answer_time: str) -> datetime:
    return datetime.fromisoformat(answer_time.replace("Z", "+00:00")).astimezone(UTC)


class _Skill:
    """One skill of a test's namespace, its acts written with the times the test names."""

    def __init__(self, space: Space, ch: Any) -> None:
        self.space, self.ch, self.name, self.seq = space, ch, space.name(), 0
        self.sha: dict[int, str] = {}

    def act(self, act: str, revision: int, at: datetime, text: str = "") -> None:
        self.seq += 1
        files = folder(self.name, text) if act == "save" else []
        if files:
            self.sha[revision] = manifest_sha(files)
        row = [
            self.space.org,
            self.space.ns,
            self.name,
            self.seq,
            act,
            revision,
            self.sha.get(revision, "") if act != "archive" else "",
            "How this team deploys.",
            files[0]["text"] if files else "",
            "human:reviewer@example.test" if act != "save" else "process:sa:writer",
            "asserted",
            at,
        ]
        self.ch.insert("loom.skills", [row], column_names=_ACT_COLUMNS)

    def published(self, revision: int, saved: datetime, decided: datetime, text: str) -> None:
        self.act("save", revision, saved, text)
        self.act("publish", revision, decided)

    def get(self, token: str, **fields: Any) -> dict[str, Any]:
        if "known_as_of" in fields:
            fields["known_as_of"] = _iso(fields["known_as_of"])
        return self.space.ok("skill.get", token, name=self.name, **fields)


@pytest.fixture
def space(control_plane_url: str) -> Space:
    return Space(control_plane_url, "past-skills")


@pytest.fixture
def skill(space: Space, ch_client: Any) -> _Skill:
    return _Skill(space, ch_client)


def _guide(space: Space, ch: Any, revision: int, text: str, at: datetime) -> None:
    row = [space.org, space.ns, revision, text, "", "", "process:sa:writer", at]
    ch.insert("loom.namespace_guides", [row], column_names=_GUIDE_COLUMNS)


def _guide_get(space: Space, token: str, **fields: Any) -> dict[str, Any]:
    if "known_as_of" in fields:
        fields["known_as_of"] = _iso(fields["known_as_of"])
    return space.ok("namespace.guide_get", token, **fields)


def _gaps(answer: dict[str, Any]) -> list[tuple[str, str, int | None]]:
    return [(g["kind"], g["reason"], g["count"]) for g in answer["coverage"]["gaps"]]


def _missing(space: Space, token: str, k: datetime) -> dict[str, Any]:
    """What a skill that does not exist answers at `k`."""
    name = f"no-such-{uuid.uuid4().hex[:8]}"
    return space.ok("skill.get", token, name=name, known_as_of=_iso(k))


def test_skill_at_k(space: Space, skill: _Skill) -> None:
    """Revision 1 is published, then revision 2. A read between the two answers revision
    1, with its text as unserved text and the time revision 2 replaced it; a read after
    answers revision 2 as served text. Fails when a read at a time answers today's
    revision, or serves the old text where a reader looks for a skill to follow."""
    writer = space.token("sa:writer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")

    then = skill.get(writer, known_as_of=_hours_ago(6))
    assert (then["found"], then["revision"], then["since"]) == (True, 1, "changed")
    assert "old runbook" in then["unserved_content"] and then["content"] == ""
    assert _at(then["superseded_at"]) == _hours_ago(4)
    assert _at(then["recorded_at"]) == _hours_ago(8)
    assert (then["state"], then["revision_state"]) == ("published", "superseded")
    assert then["open_draft"] is None

    block = then["coverage"]
    assert (block["clock"], block["complete"], block["gaps"]) == ("record", True, [])
    assert (block["as_of"], block["retention_days"]) == (None, None)
    assert block["todays"] == ["access", "state"] and block["namespace"] == space.ns
    first, *others = block["kinds"]
    assert (first["kind"], first["level"]) == ("skills", "exact")
    assert _at(first["retained_from"]) == _hours_ago(9)
    assert {k["level"] for k in others} == {"none"} and len(others) == 9
    assert block["summary"].startswith("Skills as recorded at ")

    after = skill.get(writer, known_as_of=_hours_ago(1))
    assert (after["revision"], after["since"], after["superseded_at"]) == (2, "current", None)
    assert "new runbook" in after["content"] and after["unserved_content"] == ""
    assert _at(after["recorded_at"]) == _hours_ago(4)

    # With `history`, the acts recorded by the time asked and none after it.
    acts = skill.get(writer, known_as_of=_hours_ago(6), history=True)["history"]
    assert [(a["act"], a["revision"]) for a in acts] == [("save", 1), ("publish", 1)]


def test_a_viewer_reads_what_was_published_and_no_time_of_a_draft(
    space: Space, skill: _Skill
) -> None:
    """A viewer of a skill that serves now reads the superseded revision of then as
    unserved text, as by its number. Its block is dated from the first publish, and an
    act it may not read (a draft's save) is neither its history's start nor flagged in
    the second asked. Fails when a viewer's answer tells when a draft was saved, or
    answers `history`."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    skill.act("save", 3, _hours_ago(3), "Deploy with the draft runbook.")

    then = skill.get(viewer, known_as_of=_hours_ago(6))
    assert (then["found"], then["revision"], then["since"]) == (True, 1, "changed")
    assert "old runbook" in then["unserved_content"] and then["open_draft"] is None
    assert _at(then["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(8)
    assert then["coverage"]["complete"] is True
    assert skill.get(viewer, known_as_of=_hours_ago(6), history=True) == _missing(
        space, viewer, _hours_ago(6)
    )

    # Between the first save and its publish: before the history a viewer may learn of.
    k = _hours_ago(8.5)
    early = skill.get(viewer, known_as_of=k)
    assert early["found"] is False
    assert _gaps(early) == [("skills", "before_retained_history", None)]
    assert _at(early["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(8)
    drafted = skill.get(writer, known_as_of=k)
    assert drafted["found"] is False and _gaps(drafted) == []
    assert _at(drafted["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(9)

    # The second the draft was saved in: flagged to its writers alone.
    k = _hours_ago(3)
    assert _gaps(skill.get(viewer, known_as_of=k)) == []
    assert _gaps(skill.get(writer, known_as_of=k)) == [("skills", "below_precision", 1)]
    assert "draft runbook" not in str(skill.get(viewer, known_as_of=k))


def test_skill_by_revision(space: Space, skill: _Skill) -> None:
    """A read by number is the read it was: it carries no field of a read at a time.
    A time together with a number names the revision twice and is refused, as is a time
    that has not come. Fails when the time field changes a read that does not send it."""
    writer = space.token("sa:writer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")

    for asked in ({"revision": 1}, {}):
        answer = skill.get(writer, **asked)
        assert answer["found"] is True
        assert [answer[f] for f in _PAST_FIELDS] == [None, "", None, None], answer

    both = space.post(
        "skill.get", writer, name=skill.name, revision=1, known_as_of=_iso(_hours_ago(6))
    )
    assert both.status_code == 422 and both.json()["detail"]["code"] == "AS_OF_AMBIGUOUS"
    ahead = _iso(datetime.now(UTC) + timedelta(hours=1))
    future = space.post("skill.get", writer, name=skill.name, known_as_of=ahead)
    assert future.status_code == 422
    assert future.json()["detail"]["code"] == "KNOWN_AS_OF_IN_FUTURE"


def test_skill_archived_since_is_returned_to_a_writer_and_empty_to_a_viewer(
    space: Space, skill: _Skill
) -> None:
    """A skill that was published at the time asked and archived since: a writer reads
    the revision of then as unserved text; a viewer, whose access is today's, gets the
    answer of a skill that does not exist. Fails when a viewer reads a revision of a
    skill that serves nothing now, or learns from the block that the skill exists."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the retired runbook.")
    skill.act("archive", 0, _hours_ago(3))
    k = _hours_ago(6)

    seen = skill.get(writer, known_as_of=k)
    assert (seen["found"], seen["revision"], seen["since"]) == (True, 1, "changed")
    assert (seen["state"], seen["revision_state"]) == ("archived", "withdrawn")
    assert "retired runbook" in seen["unserved_content"] and seen["content"] == ""
    assert _at(seen["superseded_at"]) == _hours_ago(3)

    hidden = skill.get(viewer, known_as_of=k)
    assert hidden["found"] is False and "retired runbook" not in str(hidden)
    assert hidden == _missing(space, viewer, k)


def test_skill_removed_since_marked(space: Space, skill: _Skill) -> None:
    """The revision served at the time asked was deleted since. Its `save` row is still
    in the table, as it is until the removal runs. Fails when its text is answered, or
    when the answer does not say it was deleted."""
    writer = space.token("sa:writer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the withdrawn runbook.")
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    skill.act("delete", 1, _hours_ago(2))

    gone = skill.get(writer, known_as_of=_hours_ago(6))
    assert (gone["found"], gone["since"]) == (False, "deleted")
    assert "withdrawn runbook" not in str(gone)
    assert (gone["revision"], gone["content"], gone["unserved_content"]) == (0, "", "")
    assert _at(gone["superseded_at"]) == _hours_ago(4)
    assert gone["coverage"]["kinds"][0]["level"] == "exact"
    # A time before the delete is not answered as complete, whether or not the removal
    # has run: the answer does not change with its progress.
    assert _gaps(gone) == [("skills", "before_retained_history", None)]
    assert _at(gone["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(2)


def test_skill_removed_since_reads_as_incomplete_once_its_rows_are_gone(
    space: Space, skill: _Skill
) -> None:
    """A delete's removal has run: the `save` and `publish` rows of the deleted revision
    are not in the table. A read at a time before the delete folds the rows that are
    left, so its block says the time is before the retained history, dated from the
    delete. Fails when such a read answers another revision, or nothing published, as
    the complete record of that time."""
    writer = space.token("sa:writer")
    # Revision 2 was published 4 hours ago and deleted 2 hours ago, which also stopped
    # the skill being served. What is left: revision 1, the `delete` row, the `archive`.
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.seq += 2
    skill.sha[2] = manifest_sha(folder(skill.name, "Deploy with the withdrawn runbook."))
    skill.act("delete", 2, _hours_ago(2))
    skill.act("archive", 2, _hours_ago(2))

    then = skill.get(writer, known_as_of=_hours_ago(3))
    assert (then["found"], then["revision"], then["since"]) == (True, 1, "changed")
    assert _gaps(then) == [("skills", "before_retained_history", None)]
    assert then["coverage"]["complete"] is False
    assert _at(then["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(2)
    # From the delete on, the rows left are the whole record.
    after = skill.get(writer, known_as_of=_hours_ago(1))
    assert after["found"] is False and after["coverage"]["complete"] is True
    assert _at(after["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(2)

    # Revision 1 was published 8 hours ago and deleted 2 hours ago; revision 2 was
    # saved meanwhile and published 4 hours ago. What is left: revision 2 and the
    # `delete` row.
    other = _Skill(space, skill.ch)
    other.seq = 2
    other.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    other.sha[1] = manifest_sha(folder(other.name, "Deploy with the withdrawn runbook."))
    other.act("delete", 1, _hours_ago(2))

    empty = other.get(writer, known_as_of=_hours_ago(4.5))
    assert (empty["found"], empty["since"]) == (False, "")
    assert _gaps(empty) == [("skills", "before_retained_history", None)]
    assert empty["coverage"]["complete"] is False
    assert _at(empty["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(2)


@pytest.mark.parametrize("removed", [False, True], ids=["rows-kept", "rows-removed"])
def test_a_draft_deleted_before_the_first_publish_dates_no_viewers_history(
    space: Space, skill: _Skill, removed: bool
) -> None:
    """Revision 1 was saved and deleted as a draft, then revision 2 was saved and
    published; the draft's `save` row is in the table or its removal has run. A viewer
    is dated from the publish, and a time before it is before their history. A writer
    is dated from the delete. Fails when a viewer's block, of the skill or of the
    namespace, holds the time the draft was deleted, or reads a time between the delete
    and the publish as complete."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    saved, deleted, published = _hours_ago(9), _hours_ago(8), _hours_ago(5)
    if removed:
        skill.seq += 1
        skill.sha[1] = manifest_sha(folder(skill.name, "Deploy with the draft runbook."))
    else:
        skill.act("save", 1, saved, "Deploy with the draft runbook.")
    skill.act("delete", 1, deleted)
    skill.published(2, _hours_ago(6), published, "Deploy with the new runbook.")

    def start(answer: dict[str, Any]) -> datetime:
        return _at(answer["coverage"]["kinds"][0]["retained_from"])

    after = skill.get(viewer, known_as_of=_hours_ago(1))
    assert (after["found"], after["revision"], after["since"]) == (True, 2, "current")
    assert start(after) == published and after["coverage"]["complete"] is True
    # Before the delete, and between it and the publish: nothing a viewer may learn of.
    for k in (_hours_ago(8.5), _hours_ago(7)):
        early = skill.get(viewer, known_as_of=k)
        assert (early["found"], early["since"], early["revision"]) == (False, "", 0)
        assert _gaps(early) == [("skills", "before_retained_history", None)]
        assert start(early) == published
        assert "draft runbook" not in str(early)

    seen = skill.get(writer, known_as_of=_hours_ago(1))
    assert (seen["revision"], start(seen), _gaps(seen)) == (2, deleted, [])
    between = skill.get(writer, known_as_of=_hours_ago(7))
    assert (between["found"], start(between), _gaps(between)) == (False, deleted, [])
    before = skill.get(writer, known_as_of=_hours_ago(8.5))
    assert _gaps(before) == [("skills", "before_retained_history", None)]
    assert start(before) == deleted

    def namespace_start(token: str) -> datetime:
        cover = space.ok("namespace.history_coverage", token)
        return _at(
            next(c for c in cover["coverage"]["kinds"] if c["kind"] == "skills")["retained_from"]
        )

    assert namespace_start(viewer) == published
    assert namespace_start(writer) == (deleted if removed else saved)


def test_a_published_revision_deleted_since_dates_a_viewers_history(
    space: Space, skill: _Skill
) -> None:
    """Revision 1 was published, replaced by revision 2 and deleted after that. The
    delete is later than the oldest publish a viewer may read, so it dates their
    history as it dates a writer's: rows before it may be gone. Fails when a viewer
    reads a time before the delete as complete."""
    viewer = space.token("sa:viewer", "viewer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the withdrawn runbook.")
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    skill.act("delete", 1, _hours_ago(2))

    then = skill.get(viewer, known_as_of=_hours_ago(3))
    assert (then["found"], then["revision"]) == (True, 2)
    assert _gaps(then) == [("skills", "before_retained_history", None)]
    assert _at(then["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(2)
    after = skill.get(viewer, known_as_of=_hours_ago(1))
    assert after["coverage"]["complete"] is True
    assert _at(after["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(2)


def test_nothing_published_at_k_is_empty(space: Space, skill: _Skill) -> None:
    """A draft saved before the time asked and published after it: nothing was served
    then. Fails when a read at a time answers a revision that was a draft then."""
    writer = space.token("sa:writer")
    skill.published(1, _hours_ago(9), _hours_ago(4), "Deploy with the first runbook.")

    then = skill.get(writer, known_as_of=_hours_ago(6))
    assert then["found"] is False and "first runbook" not in str(then)
    assert (then["since"], then["revision"]) == ("", 0)
    assert then["coverage"]["complete"] is True, then["coverage"]
    assert _at(then["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(9)


def test_same_second_revisions_flagged(space: Space, skill: _Skill) -> None:
    """Two publishes recorded in the second asked: both are counted, so the later one is
    answered, and the block says the time asked is finer than the record. Fails when the
    answer reads as complete."""
    writer = space.token("sa:writer")
    k = _hours_ago(4)
    skill.act("save", 1, _hours_ago(9), "Deploy with the first runbook.")
    skill.act("save", 2, _hours_ago(8), "Deploy with the second runbook.")
    skill.act("publish", 1, k)
    skill.act("publish", 2, k)

    then = skill.get(writer, known_as_of=k + timedelta(milliseconds=250))
    assert then["revision"] == 2
    assert _gaps(then) == [("skills", "below_precision", 1)]
    assert then["coverage"]["complete"] is False
    # A second later no act shares the second asked.
    assert _gaps(skill.get(writer, known_as_of=k + timedelta(seconds=1))) == []


def test_an_archive_in_the_second_asked_is_flagged_to_a_viewer(space: Space, skill: _Skill) -> None:
    """Revision 1 was published, the skill was archived, and revision 2 was published
    after that. A read in the second of the `archive` counts it and answers nothing
    served, so its block says the time asked is finer than the record, for a viewer as
    for a writer. Fails when a viewer reads that answer as complete."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    k = _hours_ago(6)
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.act("archive", 0, k)
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")

    for token in (viewer, writer):
        then = skill.get(token, known_as_of=k + timedelta(milliseconds=250))
        assert (then["found"], then["since"], then["revision"]) == (False, "", 0)
        assert _gaps(then) == [("skills", "below_precision", 1)]
        assert then["coverage"]["complete"] is False
    # A second later the archive is in force and no act shares the second asked.
    after = skill.get(viewer, known_as_of=k + timedelta(seconds=1))
    assert after["found"] is False and after["coverage"]["complete"] is True


def _published_between_and_deleted(skill: _Skill, decided: datetime, deleted: datetime) -> None:
    """Revision 2 published at `decided`, between revisions 1 and 3, and deleted at
    `deleted`, after revision 3 was published."""
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.published(2, _hours_ago(7), decided, "Deploy with the withdrawn runbook.")
    skill.published(3, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    skill.act("delete", 2, deleted)


def test_a_deleted_revisions_publish_in_the_second_asked_is_flagged_to_a_viewer(
    space: Space, skill: _Skill
) -> None:
    """A read in the second a revision deleted since was published in counts that
    `publish` and answers that the revision was deleted, so its block says the time
    asked is finer than the record, for a viewer as for a writer. Fails when a viewer
    reads that answer without the gap."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    decided = _hours_ago(6)
    _published_between_and_deleted(skill, decided, _hours_ago(2))

    for token in (viewer, writer):
        gone = skill.get(token, known_as_of=decided)
        assert (gone["found"], gone["since"]) == (False, "deleted")
        assert _gaps(gone) == [
            ("skills", "before_retained_history", None),
            ("skills", "below_precision", 1),
        ]


def test_the_delete_that_dates_the_block_in_the_second_asked_is_flagged_to_a_viewer(
    space: Space, skill: _Skill
) -> None:
    """A read in the second of the `delete` its block is dated from counts that
    `delete`: the time asked may be before it, where the record is not whole. The block
    says the time asked is finer than the record, for a viewer as for a writer. Fails
    when a viewer reads that answer as complete."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    deleted = _hours_ago(2)
    _published_between_and_deleted(skill, _hours_ago(6), deleted)

    for token in (viewer, writer):
        dated = skill.get(token, known_as_of=deleted)
        assert (dated["found"], dated["revision"]) == (True, 3)
        assert _at(dated["coverage"]["kinds"][0]["retained_from"]) == deleted
        assert _gaps(dated) == [("skills", "below_precision", 1)]
        assert dated["coverage"]["complete"] is False


def test_a_drafts_acts_in_the_second_asked_are_flagged_to_its_writers_alone(
    space: Space, skill: _Skill
) -> None:
    """Revision 1 was saved and deleted as a draft, revision 2 was saved and published,
    and revision 3 was saved and rejected. None of a draft's acts decides what is
    served, and the `delete` is older than the first publish a viewer may read, so a
    viewer's block lists no act in the second of any of them; a writer's does. Fails
    when a viewer's block tells when a draft was saved, rejected or deleted."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    deleted, saved, published, rejected = (_hours_ago(h) for h in (8, 6, 5, 2))
    skill.act("save", 1, _hours_ago(9), "Deploy with the draft runbook.")
    skill.act("delete", 1, deleted)
    skill.published(2, saved, published, "Deploy with the new runbook.")
    skill.act("save", 3, _hours_ago(3), "Deploy with the refused runbook.")
    skill.act("reject", 3, rejected)

    before = [("skills", "before_retained_history", None)]
    for k, hidden in ((deleted, before), (saved, before), (rejected, [])):
        seen = skill.get(viewer, known_as_of=k)
        assert _gaps(seen) == hidden, k
        assert _at(seen["coverage"]["kinds"][0]["retained_from"]) == published
        assert _gaps(skill.get(writer, known_as_of=k)) == [("skills", "below_precision", 1)], k


def test_builtin_refused(space: Space) -> None:
    """A built-in skill is the serving build's file: a read of it at a time is refused,
    never answered with today's text."""
    r = space.post(
        "skill.get",
        space.token("sa:writer"),
        name="loom-memory",
        kind="builtin",
        known_as_of=_iso(_hours_ago(1)),
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "PAST_TIME_UNSUPPORTED"


def test_guide_at_k(space: Space, ch_client: Any) -> None:
    """Two revisions of a guide. A read between them answers the first with the time the
    second replaced it; a read after answers the second as current; a read by number
    carries no field of a read at a time. Fails when a read at a time answers today's
    guide."""
    writer = space.token("sa:writer")
    _guide(space, ch_client, 1, "Keys: acct/<id>/plan.", _hours_ago(8))
    _guide(space, ch_client, 2, "Keys: account/<id>/plan.", _hours_ago(4))

    then = _guide_get(space, writer, known_as_of=_hours_ago(6))
    assert (then["found"], then["revision"], then["since"]) == (True, 1, "changed")
    assert then["content"] == "Keys: acct/<id>/plan."
    assert _at(then["updated_at"]) == _hours_ago(8)
    assert _at(then["superseded_at"]) == _hours_ago(4)
    block = then["coverage"]
    assert (block["clock"], block["complete"], block["todays"]) == ("record", True, ["access"])
    assert (block["kinds"][0]["kind"], block["kinds"][0]["level"]) == ("guides", "exact")
    assert _at(block["kinds"][0]["retained_from"]) == _hours_ago(8)
    assert block["summary"].startswith("Guides as recorded at ")

    after = _guide_get(space, writer, known_as_of=_hours_ago(1))
    assert (after["revision"], after["since"], after["superseded_at"]) == (2, "current", None)

    for asked in ({"revision": 1}, {}):
        answer = _guide_get(space, writer, **asked)
        assert [answer[f] for f in _PAST_FIELDS[:3]] == [None, "", None], answer
    both = space.post("namespace.guide_get", writer, revision=1, known_as_of=_iso(_hours_ago(6)))
    assert both.status_code == 422 and both.json()["detail"]["code"] == "AS_OF_AMBIGUOUS"


def test_guide_cleared_at_k_is_not_found(space: Space, ch_client: Any) -> None:
    """The revision current at the time asked cleared the guide: the answer names that
    revision and holds no guide, though an earlier and a later revision hold text."""
    writer = space.token("sa:writer")
    _guide(space, ch_client, 1, "Keys: acct/<id>/plan.", _hours_ago(8))
    _guide(space, ch_client, 2, "", _hours_ago(6))
    _guide(space, ch_client, 3, "Keys: account/<id>/plan.", _hours_ago(2))

    then = _guide_get(space, writer, known_as_of=_hours_ago(4))
    assert (then["found"], then["revision"], then["content"]) == (False, 2, "")
    assert then["since"] == "changed" and then["coverage"]["complete"] is True


def test_guide_same_millisecond_flagged(space: Space, ch_client: Any) -> None:
    """A revision stamped in the millisecond asked is counted and flagged. Fails when
    the answer reads as complete."""
    writer = space.token("sa:writer")
    k = _hours_ago(4) + timedelta(milliseconds=123)
    _guide(space, ch_client, 1, "Keys: acct/<id>/plan.", _hours_ago(8))
    _guide(space, ch_client, 2, "Keys: account/<id>/plan.", k)

    then = _guide_get(space, writer, known_as_of=k + timedelta(microseconds=400))
    assert then["revision"] == 2
    assert _gaps(then) == [("guides", "below_precision", 1)]
    assert _gaps(_guide_get(space, writer, known_as_of=k + timedelta(milliseconds=1))) == []


def test_before_first_revision_is_before_retained_history(
    space: Space, skill: _Skill, ch_client: Any
) -> None:
    """A time before the first stored act of a skill, or the first stored revision of a
    guide, answers nothing and says the time is before the retained history: rows that
    were removed cannot be told from rows that never were."""
    writer = space.token("sa:writer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the first runbook.")
    _guide(space, ch_client, 1, "Keys: acct/<id>/plan.", _hours_ago(8))
    k = _hours_ago(12)

    early = skill.get(writer, known_as_of=k)
    assert early["found"] is False
    assert _gaps(early) == [("skills", "before_retained_history", None)]
    assert _at(early["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(9)

    guide = _guide_get(space, writer, known_as_of=k)
    assert (guide["found"], guide["revision"]) == (False, 0)
    assert _gaps(guide) == [("guides", "before_retained_history", None)]
    assert _at(guide["coverage"]["kinds"][0]["retained_from"]) == _hours_ago(8)

    # A namespace that never had a guide answers the same gap, with no start.
    other = Space(space.base, "past-skills")
    none = _guide_get(other, other.token("sa:writer"), known_as_of=k)
    assert none["found"] is False and _gaps(none) == [("guides", "before_retained_history", None)]
    assert none["coverage"]["kinds"][0]["retained_from"] is None


def _ledger(ch: Any, space: Space, erasure_id: str, status: str, version: int) -> None:
    done = "now()" if status == "completed" else "NULL"
    ch.command(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status,"
        " requested_at, completed_at, version) SELECT {id:UUID}, {org:String}, 'namespace',"
        f" {{ns:String}}, 'ops@loom.test', {{s:String}}, now() - INTERVAL 1 HOUR, {done},"
        " {n:UInt64}",
        parameters={"id": erasure_id, "org": space.org, "ns": space.ns, "s": status, "n": version},
    )


def test_namespace_erasure_then_read(space: Space, skill: _Skill, ch_client: Any) -> None:
    """While an erasure of the namespace is unfinished, and after one completed, a read
    of the skill and of the guide at a time before it answers as a namespace that
    holds neither. Fails when a read at a time answers rows an erasure is removing,
    or says where their history started."""
    admin = space.token("sa:admin", "admin")
    space.ok("namespace.register", admin, owner_email="sa:admin")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the erased runbook.")
    _guide(space, ch_client, 1, "Keys: erased/<id>/plan.", _hours_ago(8))
    k = _hours_ago(6)
    assert skill.get(admin, known_as_of=k)["revision"] == 1
    assert _guide_get(space, admin, known_as_of=k)["revision"] == 1

    def empty() -> None:
        got = skill.get(admin, known_as_of=k)
        assert got == _missing(space, admin, k) and "erased runbook" not in str(got)
        guide = _guide_get(space, admin, known_as_of=k)
        assert (guide["found"], guide["revision"], guide["content"]) == (False, 0, "")
        assert _gaps(guide) == [("guides", "before_retained_history", None)]
        assert guide["coverage"]["kinds"][0]["retained_from"] is None
        cover = space.ok("namespace.history_coverage", admin, known_as_of=_iso(k))
        dated = {c["kind"]: c["retained_from"] for c in cover["coverage"]["kinds"]}
        assert (dated["skills"], dated["guides"]) == (None, None)

    erasure_id = str(uuid.uuid4())
    _ledger(ch_client, space, erasure_id, "in_progress", 1)
    try:
        empty()
    finally:
        _ledger(ch_client, space, erasure_id, "completed", 2)

    erased = space.ok(
        "erasure.request", admin, scope_type="namespace", scope_value=space.ns, requester="ops"
    )
    assert erased["status"] == "completed", erased
    empty()


def test_history_coverage_dates_skills_and_guides(
    space: Space, skill: _Skill, ch_client: Any
) -> None:
    """namespace.history_coverage names both kinds at `exact` from the namespace's oldest
    stored act and revision. A viewer is dated from the oldest publish: the time of a
    draft is its writers' to read."""
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    skill.published(1, _hours_ago(9), _hours_ago(7), "Deploy with the first runbook.")
    _guide(space, ch_client, 1, "Keys: acct/<id>/plan.", _hours_ago(8))

    def kinds(token: str) -> dict[str, dict[str, Any]]:
        cover = space.ok("namespace.history_coverage", token)
        return {c["kind"]: c for c in cover["coverage"]["kinds"]}

    seen = kinds(writer)
    assert (seen["skills"]["level"], seen["guides"]["level"]) == ("exact", "exact")
    assert _at(seen["skills"]["retained_from"]) == _hours_ago(9)
    assert _at(seen["guides"]["retained_from"]) == _hours_ago(8)
    assert _at(kinds(viewer)["skills"]["retained_from"]) == _hours_ago(7)


def test_history_coverage_gives_a_viewer_no_skills_date_before_a_publish(
    space: Space, skill: _Skill
) -> None:
    """A namespace whose skills were saved and never published dates `skills` for a
    writer and not for a viewer: a date would say it holds acts the viewer may not
    read."""
    skill.act("save", 1, _hours_ago(9), "Deploy with the draft runbook.")

    def skills(token: str) -> dict[str, Any]:
        cover = space.ok("namespace.history_coverage", token)
        return next(c for c in cover["coverage"]["kinds"] if c["kind"] == "skills")

    assert _at(skills(space.token("sa:writer"))["retained_from"]) == _hours_ago(9)
    assert skills(space.token("sa:viewer", "viewer"))["retained_from"] is None


def test_a_read_at_a_time_leaves_a_receipt_of_the_revision_it_answers(
    space: Space, skill: _Skill, ch_client: Any
) -> None:
    """A read at a time notes a receipt of the revision whose text it answers: the one
    served then, whether or not it is the published one now. A read that answers no
    text notes none."""
    writer = space.token("sa:writer")
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")

    assert skill.get(writer, known_as_of=_hours_ago(10))["found"] is False
    assert skill.get(writer, known_as_of=_hours_ago(6))["revision"] == 1
    assert skill.get(writer, known_as_of=_hours_ago(1))["revision"] == 2
    assert sorted(space.receipts(ch_client, skill.name, 2)) == [
        (1, skill.sha[1], "skill.get"),
        (2, skill.sha[2], "skill.get"),
    ]
