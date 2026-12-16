"""`anchor_plan`: which declarations a revision resolves, and how their rows merge with
the stored ones. CH-free."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain.anchor_grammar import anchor_key
from server.knowledge.domain.anchor_plan import (
    AnchorPlan,
    AnchorRowIn,
    PlanInput,
    Wanted,
    plan,
    to_resolve,
)
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, version_after, version_ns
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection, keyed

URI = "doc://guide.md"
CNS = "acme-billing"
HEAD = "c" * 40
NEXT = "d" * 40
OTHER_ID = "abcdef0123"
OTHER_CNS = "acme-private"
OTHER_HEAD = "e" * 40
OTHER_NEXT = "f" * 40
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)
IDENTITY = {
    "org": "acme",
    "namespace": "docs",
    "source_uri": URI,
    "agent": "writer",
    "user_id": "-",
    "session_id": "-",
    "actor": "ada",
}
TEXT = "# Guide\n\nIntro.\n\n## Billing\n\nCall `charge`.\n"


def _plan(inp: PlanInput, resolved: Sequence[AnchorRowIn], *, at: datetime) -> AnchorPlan:
    return plan(inp, to_resolve(inp), resolved, at=at)


def _sections(text: str = TEXT, previous: Sequence[DocSection] = ()) -> list[DocSection]:
    return keyed(URI, text, previous)


def _key(sections: Sequence[DocSection], title: str) -> str:
    return next(s.key for s in sections if s.path[-1:] == (title,))


def _wanted(section_key: str, declared: str = "#charge", kind: str = "symbol") -> Wanted:
    return Wanted(
        anchor_key(section_key, "inline", declared), section_key, "inline", kind, declared
    )


def _resolved(w: Wanted, sections: Sequence[DocSection], **fields: Any) -> AnchorRowIn:
    section = next((s for s in sections if s.key == w.section_key), None)
    row = AnchorRowIn(
        anchor_key=w.anchor_key,
        section_key=w.section_key,
        section_path=list(section.path) if section else [],
        section_sha256=section.text_hash if section else "",
        channel=w.channel,
        declared_in="",
        kind=w.kind,
        declared=w.declared,
        repo_id="0123456789",
        code_namespace=CNS,
        path="src/billing.py",
        qualified_name="charge",
        start_line=10,
        end_line=20,
        state="fresh",
        reason="",
        resolvable=1,
        tracks=1,
        cited_names=[],
        glob_class="",
        glob_key="",
        glob_re2="",
        glob_rank=0,
        def_kind="leaf",
        head=HEAD,
    )
    return {**row, **fields}  # type: ignore[typeddict-item]


def _input(
    sections: Sequence[DocSection],
    wanted: Sequence[Wanted],
    stored: Sequence[AnchorRow] = (),
    *,
    previous: Sequence[DocSection] | None = None,
    scope: tuple[str, ...] = ("0123456789",),
    previous_scope: tuple[str, ...] | None = ("0123456789",),
    text_changed: bool = False,
    rules_changed: bool = False,
    anchor_commit: dict[str, str] | None = None,
    unread: frozenset[str] = frozenset(),
    held: frozenset[str] = frozenset(),
) -> PlanInput:
    before = sections if previous is None else previous
    return PlanInput(
        identity=IDENTITY,
        sections=sections,
        previous_hashes={s.key: s.text_hash for s in before} if stored else {},
        previous_scope=previous_scope if stored else None,
        scope=scope,
        text_changed=text_changed,
        rules_changed=rules_changed,
        wanted=wanted,
        stored=stored,
        anchor_commit=anchor_commit or {},
        unread=unread,
        held=held,
    )


def _first_write() -> tuple[list[DocSection], Wanted, AnchorPlan]:
    sections = _sections()
    w = _wanted(_key(sections, "Billing"))
    inp = _input(sections, [w])
    assert to_resolve(inp).explicit == (w,)
    return sections, w, _plan(inp, [_resolved(w, sections)], at=T0)


def test_a_new_declaration_is_anchored_at_the_head_it_was_found_at() -> None:
    sections, w, first = _first_write()
    (row,) = first.rows
    assert first.live == (row,)
    assert (row["anchor_key"], row["namespace"], row["actor"]) == (w.anchor_key, "docs", "ada")
    assert (row["checked_commit"], row["anchored_commit"]) == (HEAD, HEAD)
    assert (row["anchored_path"], row["anchored_name"]) == ("src/billing.py", "charge")
    assert row["section_path"] == ["Guide", "Billing"]
    assert row["version"] == version_ns(T0)
    assert row["tombstoned_at"] is None
    assert "head" not in row
    assert first.removed == () and first.reanchored == ()


def test_a_section_that_did_not_change_keeps_its_row_whoever_writes() -> None:
    sections, w, first = _first_write()
    inp = _input(sections, [w], first.rows)
    assert to_resolve(inp).explicit == ()
    kept = _plan(inp, [], at=T1)
    assert kept.rows == () and kept.live == first.rows


@pytest.mark.parametrize("reason", ["not_found", "not_indexed"])
def test_a_text_write_or_new_rules_resolve_again_what_never_resolved(reason: str) -> None:
    """A resolved row stays as it is under new rules."""
    sections, w, first = _first_write()
    assert to_resolve(_input(sections, [w], first.rows, rules_changed=True)).explicit == ()
    unresolved = _plan(
        _input(sections, [w]),
        [_resolved(w, sections, state="unresolved", reason=reason, qualified_name="*")],
        at=T0,
    )
    assert to_resolve(_input(sections, [w], unresolved.rows)).explicit == ()
    assert to_resolve(_input(sections, [w], unresolved.rows, text_changed=True)).explicit == (w,)
    assert to_resolve(_input(sections, [w], unresolved.rows, rules_changed=True)).explicit == (w,)


def test_a_refused_row_and_a_changed_scope_resolve_again() -> None:
    sections, w, first = _first_write()
    refused = _plan(
        _input(sections, [w]),
        [_resolved(w, sections, resolvable=0, reason="repository_unknown", state="unresolved")],
        at=T0,
    )
    assert to_resolve(_input(sections, [w], refused.rows)).explicit == (w,)
    moved_scope = _input(sections, [w], first.rows, scope=("abcdef0123",))
    assert to_resolve(moved_scope).explicit == (w,)


def test_a_row_resolved_in_a_repository_the_writer_cannot_read_is_kept() -> None:
    """Its section changed and the scope moved, but whoever cannot read the repository
    cannot see whether it still holds: the row is kept, and only its section is
    versioned. A refused row there is resolved again."""
    sections, w, first = _first_write()
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` twice."), sections)
    inp = _input(
        edited,
        [w],
        first.rows,
        previous=sections,
        scope=("0123456789", "abcdef0123"),
        unread=frozenset({CNS}),
    )
    assert to_resolve(inp).explicit == ()
    (row,) = _plan(inp, [], at=T1).rows
    assert {k: v for k, v in row.items() if k not in ("section_sha256", "version")} == {
        k: v for k, v in first.rows[0].items() if k not in ("section_sha256", "version")
    }
    refused = _plan(
        _input(sections, [w]),
        [_resolved(w, sections, resolvable=0, reason="repository_unknown", state="unresolved")],
        at=T0,
    )
    assert to_resolve(_input(sections, [w], refused.rows, unread=frozenset({CNS}))).explicit == (w,)


def test_a_changed_section_reanchors_its_rows_and_keeps_their_mark() -> None:
    sections, w, first = _first_write()
    stored = [{**first.rows[0], "mark_id": "m1"}]
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` twice."), sections)
    inp = _input(edited, [w], stored, previous=sections)  # type: ignore[arg-type]
    assert to_resolve(inp).explicit == (w,)
    out = _plan(inp, [_resolved(w, edited, head=NEXT)], at=T1)
    (row,) = out.rows
    assert row["version"] == version_after(stored[0]["version"], T1)
    assert (row["checked_commit"], row["anchored_commit"], row["mark_id"]) == (NEXT, NEXT, "m1")
    assert row["section_sha256"] != stored[0]["section_sha256"]
    assert [(new, cause) for _, new, cause in out.reanchored] == [(row, "section_changed")]


def test_a_definition_that_moved_tombstones_its_old_place() -> None:
    sections, w, first = _first_write()
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` now."), sections)
    inp = _input(edited, [w], first.rows, previous=sections)
    out = _plan(inp, [_resolved(w, edited, path="src/pay.py", head=NEXT)], at=T1)
    old, new = out.rows
    assert (old["path"], old["tombstoned_at"]) == ("src/billing.py", T1)
    assert (new["path"], new["anchored_commit"], new["tombstoned_at"]) == ("src/pay.py", NEXT, None)
    assert out.live == (new,)
    assert out.reanchored == ((first.rows[0], new, "section_changed"),)


def test_a_followed_symbol_whose_definition_is_gone_keeps_its_place_and_says_so() -> None:
    sections, w, first = _first_write()
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` again."), sections)
    inp = _input(edited, [w], first.rows, previous=sections, anchor_commit={CNS: NEXT})
    gone = _resolved(
        w, edited, state="unresolved", reason="not_found", qualified_name="*", head=NEXT
    )
    (row,) = _plan(inp, [gone], at=T1).rows
    assert (row["path"], row["qualified_name"]) == ("src/billing.py", "charge")
    assert (row["state"], row["reason"], row["changed_since"]) == ("missing", "not_found", NEXT)
    assert (row["checked_commit"], row["anchored_commit"]) == (NEXT, HEAD)


@pytest.mark.parametrize(
    ("now", "state", "changed_since"),
    [
        ({"reason": "not_found", "head": NEXT}, "missing", OTHER_NEXT),
        (
            {"reason": "ambiguous", "repo_id": "", "code_namespace": "", "head": ""},
            "unresolved",
            "",
        ),
    ],
    ids=["in_neither", "in_both"],
)
def test_a_lost_definition_takes_the_commit_of_its_own_repository(
    now: dict[str, str], state: str, changed_since: str
) -> None:
    """Followed in the second scope repository, the name is now in neither (resolution
    places it in the first) or in both (in none): the row stays in the second one and
    takes its commit."""
    sections = _sections()
    w = _wanted(_key(sections, "Billing"))
    scope = ("0123456789", OTHER_ID)
    there = {"repo_id": OTHER_ID, "code_namespace": OTHER_CNS, "head": OTHER_HEAD}
    first = _plan(_input(sections, [w], scope=scope), [_resolved(w, sections, **there)], at=T0)
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` again."), sections)
    inp = _input(
        edited,
        [w],
        first.rows,
        previous=sections,
        scope=scope,
        previous_scope=scope,
        anchor_commit={CNS: NEXT, OTHER_CNS: OTHER_NEXT},
    )
    gone = _resolved(w, edited, state="unresolved", qualified_name="*", **now)
    (row,) = _plan(inp, [gone], at=T1).rows
    assert (row["repo_id"], row["code_namespace"]) == (OTHER_ID, OTHER_CNS)
    assert (row["state"], row["changed_since"]) == (state, changed_since)
    assert (row["checked_commit"], row["anchored_commit"]) == (OTHER_NEXT, OTHER_HEAD)


def test_a_renamed_heading_versions_only_the_section_path() -> None:
    sections, w, first = _first_write()
    renamed = _sections(TEXT.replace("## Billing", "## Payments"), sections)
    assert _key(renamed, "Payments") == w.section_key
    inp = _input(renamed, [w], first.rows, previous=sections)
    assert to_resolve(inp).explicit == ()
    (row,) = _plan(inp, [], at=T1).rows
    assert row["section_path"] == ["Guide", "Payments"]
    assert row["anchored_commit"] == HEAD
    assert row["version"] == version_after(first.rows[0]["version"], T1)


def test_removed_rows_are_tombstoned_with_their_cause() -> None:
    sections, w, first = _first_write()
    undeclared = _plan(_input(sections, [], first.rows), [], at=T1)
    assert [cause for _, cause in undeclared.removed] == ["declaration_removed"]
    assert undeclared.rows[0]["tombstoned_at"] == T1 and undeclared.live == ()
    no_section = _sections("# Guide\n\nIntro.\n", sections)
    gone = _plan(_input(no_section, [], first.rows, previous=sections), [], at=T1)
    assert [cause for _, cause in gone.removed] == ["section_removed"]
    rescoped = _plan(_input(sections, [], first.rows, scope=()), [], at=T1)
    assert [cause for _, cause in rescoped.removed] == ["context_changed"]


def test_every_version_a_plan_writes_carries_its_writers_actor() -> None:
    """A tombstone, a renamed heading's version and a lost definition's version are
    written by this write's actor, not by the stored row's."""
    sections, w, first = _first_write()
    theirs = [anchor_row(first.rows[0], version=first.rows[0]["version"], actor="bob")]
    renamed = _sections(TEXT.replace("## Billing", "## Payments"), sections)
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` again."), sections)
    gone = _resolved(
        w, edited, state="unresolved", reason="not_found", qualified_name="*", head=NEXT
    )
    moved = _resolved(w, edited, path="src/pay.py", head=NEXT)
    plans = [
        _plan(_input(sections, [], theirs), [], at=T1),
        _plan(_input(renamed, [w], theirs, previous=sections), [], at=T1),
        _plan(_input(edited, [w], theirs, previous=sections), [gone], at=T1),
        _plan(_input(edited, [w], theirs, previous=sections), [moved], at=T1),
    ]
    assert [len(p.rows) for p in plans] == [1, 1, 1, 2]
    assert {r["actor"] for p in plans for r in p.rows} == {"ada"}


def test_a_row_declared_again_lands_past_its_tombstone() -> None:
    sections, w, first = _first_write()
    ahead = T1 + timedelta(hours=1)  # a writer whose clock runs ahead tombstoned it
    tomb = {**first.rows[0], "tombstoned_at": ahead, "version": version_ns(ahead)}
    out = _plan(_input(sections, [w], [tomb]), [_resolved(w, sections)], at=T1)
    (row,) = out.rows
    assert row["version"] == version_ns(ahead) + 1
    assert row["tombstoned_at"] is None


def test_a_mirror_copy_anchors_at_the_commit_it_was_taken_from() -> None:
    sections = _sections()
    w = _wanted(_key(sections, "Billing"))
    inp = _input(sections, [w], anchor_commit={CNS: NEXT})
    (row,) = _plan(inp, [_resolved(w, sections)], at=T0).rows
    assert (row["checked_commit"], row["anchored_commit"]) == (NEXT, NEXT)


def test_a_document_level_container_resolves_again_when_a_section_changes() -> None:
    sections = _sections()
    w = _wanted(DOCUMENT_KEY, "src/billing.py#Billing")
    first = _plan(_input(sections, [w]), [_resolved(w, sections, def_kind="container")], at=T0)
    edited = _sections(TEXT.replace("Intro.", "Intro, longer."), sections)
    assert to_resolve(_input(edited, [w], first.rows, previous=sections)).explicit == (w,)
    leaf = _plan(_input(sections, [w]), [_resolved(w, sections)], at=T0)
    assert to_resolve(_input(edited, [w], leaf.rows, previous=sections)).explicit == ()


# ------------------------------------------------- marks a write closes (plan_marks)


def _open_mark(
    sections: Sequence[DocSection], *rows: AnchorRow, title: str = "Billing", mark_id: str = "m1"
) -> Any:
    """The section's open code mark with a `changed` part for each of `rows`."""
    from server.knowledge.domain import marks

    section = next(s for s in sections if s.path[-1:] == (title,))
    changes = [
        marks.PartChange(
            key=row["anchor_key"],
            kind="symbol",
            channel="inline",
            declared=row["declared"],
            state="changed",
            change_kind="body",
            commit=NEXT,
            author="ada",
            place=None,
            was=None,
            repo_id=row["repo_id"],
            code_namespace=CNS,
            row_version=row["version"],
        )
        for row in rows
    ]
    m = marks.raise_parts(
        None,
        changes,
        namespace="docs",
        source_uri=URI,
        cause="code",
        section_key=section.key,
        section_path=section.path,
        section_sha256=section.text_hash,
        at=T0,
        mark_id=mark_id,
    )
    assert m is not None
    return m


def _marks_of(
    out: AnchorPlan,
    edited: Sequence[DocSection],
    previous: Sequence[DocSection],
    *marks_: Any,
    held: frozenset[str] = frozenset(),
) -> Any:
    from server.knowledge.domain import marks
    from server.knowledge.domain.anchor_plan import MarkPlanInput, plan_marks

    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=T1)
    return plan_marks(
        MarkPlanInput(
            org="acme",
            namespace="docs",
            source_uri=URI,
            anchor_plan=out,
            sections_after=edited,
            previous_tokens={s.key: s.token_sha256 for s in previous},
            open_marks=list(marks_),
            anchor_commit={},
            close=close,
            doc_version=99,
            held=held,
        ),
        at=T1,
    )


def test_a_raised_mark_closes_text_changed_when_its_section_is_fixed() -> None:
    sections, w, first = _first_write()
    mark = _open_mark(sections, first.rows[0])
    stored = [{**first.rows[0], "mark_id": "m1"}]
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` with a key."), sections)
    out = _plan(
        _input(edited, [w], stored, previous=sections),  # type: ignore[arg-type]
        [_resolved(w, edited, head=NEXT)],
        at=T1,
    )
    ((before, after),) = _marks_of(out, edited, sections, mark).changes
    assert before is mark and not after.open
    assert (after.closed_how, after.closed_by) == ("text_changed", "human:ada")
    (part,) = after.parts
    assert part["format_only"] is False


def test_a_heading_promotion_keeps_the_mark_open() -> None:
    sections, w, first = _first_write()
    mark = _open_mark(sections, first.rows[0])
    stored = [{**first.rows[0], "mark_id": "m1"}]
    promoted = _sections(TEXT.replace("## Billing", "# Billing"), sections)
    assert _key(promoted, "Billing") == w.section_key  # the section keeps its key
    out = _plan(
        _input(promoted, [w], stored, previous=sections, text_changed=True),  # type: ignore[arg-type]
        [],
        at=T1,
    )
    changes = _marks_of(out, promoted, sections, mark).changes
    assert all(after.open for _, after in changes)
    assert [p["closed_at"] for _, after in changes for p in after.parts] in ([], [None])


def test_a_relocated_sections_mark_takes_its_anchors_new_keys() -> None:
    text = "# Guide\n\nIntro.\n\n## Billing\n\nCall `charge`.\n\n## Other\n\nMore.\n"
    sections = _sections(text)
    w = _wanted(_key(sections, "Billing"))
    first = _plan(_input(sections, [w]), [_resolved(w, sections)], at=T0)
    mark = _open_mark(sections, first.rows[0])
    stored = [{**first.rows[0], "mark_id": "m1"}]
    # the section's text moves under a key no previous section carries (keyed afresh)
    moved_text = "# Guide\n\nIntro.\n\n## Other\n\nMore.\n\n## Payments\n\nCall `charge`.\n"
    moved = _sections(moved_text)
    new_key = _key(moved, "Payments")
    assert new_key != w.section_key
    w2 = _wanted(new_key)
    inp = _input(moved, [w2], stored, previous=sections, text_changed=True)  # type: ignore[arg-type]
    assert to_resolve(inp).explicit == (w2,)
    out = _plan(inp, [_resolved(w2, moved)], at=T1)
    assert out.sections_moved.get(w.section_key) == new_key and out.relocated
    ((_, after),) = _marks_of(out, moved, sections, mark).changes
    assert after.open and after.section_key == new_key
    assert [p["key"] for p in after.parts] == [w2.anchor_key]
    assert all(r["mark_id"] == "m1" for r in out.rows if r["anchor_key"] == w2.anchor_key)


def test_two_gone_sections_of_one_text_relocate_neither() -> None:
    """Two removed sections hold the text one new section holds: neither claims it, so
    each mark closes `section_removed` under its own key, and neither mark's close lands
    on the other's open key at the new section."""
    text = "# Guide\n\nIntro.\n\n## Billing\n\nCall `charge`.\n\n## Refunds\n\nCall `charge`.\n"
    sections = _sections(text)
    billing, refunds = _wanted(_key(sections, "Billing")), _wanted(_key(sections, "Refunds"))
    first = _plan(
        _input(sections, [billing, refunds]),
        [_resolved(billing, sections), _resolved(refunds, sections)],
        at=T0,
    )
    row = {r["section_key"]: r for r in first.rows}
    open_marks = [
        _open_mark(sections, row[billing.section_key], title="Billing", mark_id="m1"),
        _open_mark(sections, row[refunds.section_key], title="Refunds", mark_id="m2"),
    ]
    stored = [
        {**row[billing.section_key], "mark_id": "m1"},
        {**row[refunds.section_key], "mark_id": "m2"},
    ]
    moved = _sections("# Guide\n\nIntro.\n\n## Payments\n\nCall `charge`.\n")
    w = _wanted(_key(moved, "Payments"))
    inp = _input(moved, [w], stored, previous=sections, text_changed=True)  # type: ignore[arg-type]
    out = _plan(inp, [_resolved(w, moved)], at=T1)
    assert out.sections_moved == {} and out.relocated == ()
    closed = [after for _, after in _marks_of(out, moved, sections, *open_marks).changes]
    assert sorted((m.mark_id, m.section_key, m.open, m.closed_how) for m in closed) == [
        ("m1", billing.section_key, False, "section_removed"),
        ("m2", refunds.section_key, False, "section_removed"),
    ]


def test_a_part_opens_in_the_sections_code_mark_never_in_its_source_mark() -> None:
    """A section holding an open source mark gets a new code episode for the part a write
    opens; the source mark keeps its parts and its cause."""
    from server.knowledge.domain import marks

    sections, w, first = _first_write()
    billing = next(s for s in sections if s.path[-1:] == ("Billing",))
    source = marks.raise_parts(
        None,
        [
            marks.PartChange(
                key="edge-1",
                kind="derived_from",
                channel="",
                declared="",
                state="revised",
                change_kind="",
                commit="",
                author="",
                place=None,
                was=None,
                revision_used=3,
                revision_now=4,
            )
        ],
        namespace="docs",
        source_uri=URI,
        cause="source",
        section_key=billing.key,
        section_path=billing.path,
        section_sha256=billing.text_hash,
        at=T0,
        mark_id="s1",
    )
    assert source is not None
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` once."), sections)
    gone = _resolved(w, edited, state="unresolved", reason="not_found", qualified_name="*")
    out = _plan(_input(edited, [w], first.rows, previous=sections), [gone], at=T1)
    changes = _marks_of(out, edited, sections, source).changes
    by_cause = {after.cause: (before, after) for before, after in changes}
    before, kept = by_cause["source"]
    assert before is source and [p["key"] for p in kept.parts] == ["edge-1"]
    new_before, opened = by_cause["code"]
    assert new_before is None and opened.mark_id != "s1"
    assert [(p["key"], p["state"]) for p in opened.parts] == [(w.anchor_key, "missing")]


def test_an_edited_paths_entry_closes_anchor_changed() -> None:
    """AC 16: the follow pass found the `paths:` file moved; the writer points the entry at
    where it went, and the old declaration's part closes `anchor_changed`."""
    from dataclasses import replace

    from server.knowledge.domain import marks

    text = "---\npaths: [src/billing.py]\n---\n" + TEXT
    sections = _sections(text)
    w = Wanted(
        anchor_key(DOCUMENT_KEY, "frontmatter", "src/billing.py"),
        DOCUMENT_KEY,
        "frontmatter",
        "file",
        "src/billing.py",
    )
    (row,) = _plan(
        _input(sections, [w]), [_resolved(w, sections, channel="frontmatter", kind="file")], at=T0
    ).rows
    moved = {**row, "state": "moved", "path": "src/payments.py", "mark_id": "m1"}
    change = marks.PartChange(
        key=row["anchor_key"],
        kind="file",
        channel="frontmatter",
        declared=row["declared"],
        state="moved",
        change_kind="",
        commit=NEXT,
        author="ada",
        place=None,
        was=None,
        repo_id=row["repo_id"],
        code_namespace=CNS,
        row_version=row["version"],
    )
    mark = marks.raise_parts(
        None,
        [change],
        namespace="docs",
        source_uri=URI,
        cause="code",
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=T0,
        mark_id="m1",
    )
    edited_text = text.replace("paths: [src/billing.py]", "paths: [src/payments.py]")
    edited = _sections(edited_text, sections)
    w2 = replace(
        w,
        anchor_key=anchor_key(DOCUMENT_KEY, "frontmatter", "src/payments.py"),
        declared="src/payments.py",
    )
    inp = _input(edited, [w2], [moved], previous=sections, text_changed=True)  # type: ignore[list-item]
    found = _resolved(w2, edited, channel="frontmatter", kind="file", path="src/payments.py")
    out = _plan(inp, [found], at=T1)
    assert [(r["anchor_key"], cause) for r, cause in out.removed] == [
        (row["anchor_key"], "declaration_removed")
    ]
    ((before, after),) = _marks_of(out, edited, sections, mark).changes
    assert before is mark and not after.open
    assert (after.closed_how, after.closed_by) == ("anchor_changed", "human:ada")


def _automatic(sections: Sequence[DocSection], name: str = "charge") -> AnchorRowIn:
    key = _key(sections, "Billing")
    w = Wanted(anchor_key(key, "automatic", name), key, "automatic", "symbol", name)
    return _resolved(w, sections, channel="automatic", qualified_name=name)


def test_automatic_anchors_turned_off_close_their_parts_in_the_setters_name() -> None:
    from server.knowledge.domain import marks
    from server.knowledge.domain.anchor_plan import MarkPlanInput, plan_marks

    sections = _sections()
    first = _plan(replace(_input(sections, []), auto=True), [_automatic(sections)], at=T0)
    (row,) = first.rows
    mark = _open_mark(sections, row)
    stored = [{**row, "mark_id": "m1"}]
    off = replace(_input(sections, [], stored), auto=False, previous_auto=True)  # type: ignore[arg-type]
    out = _plan(off, [], at=T1)
    assert [(r["anchor_key"], cause) for r, cause in out.removed] == [
        (row["anchor_key"], "auto_off")
    ]
    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=T1)
    setter = replace(close, how="auto_anchors_off", by="human:bea")
    marked = plan_marks(
        MarkPlanInput(
            org="acme",
            namespace="docs",
            source_uri=URI,
            anchor_plan=out,
            sections_after=sections,
            previous_tokens={s.key: s.token_sha256 for s in sections},
            open_marks=[mark],
            anchor_commit={},
            close=close,
            doc_version=99,
            auto_close=setter,
        ),
        at=T1,
    )
    ((_, after),) = marked.changes
    assert (after.open, after.closed_how, after.closed_by) == (
        False,
        "auto_anchors_off",
        "human:bea",
    )


def test_a_name_that_never_resolved_keeps_the_time_it_started_waiting() -> None:
    sections = _sections()
    waiting = {"state": "pending", "path": "", "qualified_name": "*", "resolvable": 1}
    first = _plan(
        replace(_input(sections, []), auto=True), [{**_automatic(sections), **waiting}], at=T0
    )  # type: ignore[typeddict-item]
    (row,) = first.rows
    assert row["pending_since"] == T0
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` now."), sections)
    again = _plan(
        replace(_input(edited, [], first.rows, previous=sections), auto=True, previous_auto=True),
        [{**_automatic(edited), **waiting}],  # type: ignore[typeddict-item]
        at=T1,
    )
    assert [r["pending_since"] for r in again.live] == [T0]


def _file_anchor(sections: Sequence[DocSection]) -> tuple[Wanted, AnchorRowIn]:
    """A Billing file anchor of src/billing.py tracking `charge`, which its section cites."""
    w = _wanted(_key(sections, "Billing"), "src/billing.py", kind="file")
    r = _resolved(
        w,
        sections,
        qualified_name="",
        start_line=0,
        end_line=0,
        def_kind="",
        cited_names=["charge"],
        tracks=1,
    )
    return w, r


def _companion(sections: Sequence[DocSection]) -> AnchorRowIn:
    """The Billing row of a document-level file anchor of src/refund.py."""
    key, declared = _key(sections, "Billing"), "src/refund.py"
    w = Wanted(anchor_key(key, "frontmatter", declared), key, "frontmatter", "file", declared)
    return _resolved(
        w,
        sections,
        path="src/refund.py",
        qualified_name="",
        def_kind="",
        cited_names=["refund"],
    )


def _closes(out: AnchorPlan, sections: Sequence[DocSection], mark: Any, **kw: Any) -> Any:
    from server.knowledge.domain import marks
    from server.knowledge.domain.anchor_plan import MarkPlanInput, plan_marks

    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=T1)
    return plan_marks(
        MarkPlanInput(
            org="acme",
            namespace="docs",
            source_uri=URI,
            anchor_plan=out,
            sections_after=sections,
            previous_tokens={s.key: s.token_sha256 for s in sections},
            open_marks=[mark],
            anchor_commit={},
            close=close,
            doc_version=99,
            **kw,
        ),
        at=T1,
    )


def test_a_switch_resolves_no_declaration_again_and_finds_every_section_again() -> None:
    sections = _sections()
    w, r = _file_anchor(sections)
    first = _plan(replace(_input(sections, [w]), auto=True), [r], at=T0)
    off = replace(_input(sections, [w], first.rows), previous_auto=True, auto=False)
    need = to_resolve(off)
    assert need.explicit == ()
    assert need.sections == {s.key for s in sections}


def test_a_file_anchor_a_switch_stops_tracking_closes_its_part_as_the_switch() -> None:
    sections = _sections()
    w, r = _file_anchor(sections)
    first = _plan(replace(_input(sections, [w]), auto=True), [r], at=T0)
    (row,) = first.rows
    stored = [{**row, "mark_id": "m1"}]
    off = replace(_input(sections, [w], stored), previous_auto=True, auto=False)  # type: ignore[arg-type]
    out = _plan(off, [{**r, "tracks": 0, "cited_names": []}], at=T1)
    ((_, new, cause),) = out.reanchored
    assert (cause, new["tracks"], new["cited_names"]) == ("auto_off", 0, [])
    ((_, after),) = _closes(out, sections, _open_mark(sections, row)).changes
    assert (after.open, after.closed_how) == (False, "auto_anchors_off")


@pytest.mark.parametrize(
    "previous",
    [{"previous_auto": None, "predates_auto": True}, {"previous_auto": False}],
    ids=["parsed_before_them", "found_none"],
)
def test_a_record_that_found_no_automatic_anchors_is_found_again_quietly(
    previous: dict[str, Any],
) -> None:
    """D-07: what the first parse that finds automatic anchors changes where the text
    stands (a new automatic anchor, a file anchor's narrower names, a per-section row no
    longer cited) closes no part and raises no mark, after a record parsed before them or
    one whose writer read no index; the file anchor keeps its follow state."""
    sections = _sections()
    w, r = _file_anchor(sections)
    v1 = _plan(_input(sections, [w]), [r, _companion(sections)], at=T0)
    stored = [{**row, "mark_id": "m1", "state": "changed"} for row in v1.rows]
    inp = replace(
        _input(sections, [w], stored, anchor_commit={CNS: NEXT}),  # type: ignore[arg-type]
        auto=True,
        **previous,
    )
    assert to_resolve(inp).sections == {s.key for s in sections}
    out = _plan(inp, [{**r, "tracks": 0, "cited_names": []}, _automatic(sections)], at=T1)
    assert out.reanchored == ()
    assert [cause for _, cause in out.removed] == ["reparsed"]
    assert {row["channel"] for row in out.live} == {"inline", "automatic"}
    file_row = next(row for row in out.live if row["channel"] == "inline")
    assert (file_row["state"], file_row["anchored_commit"], file_row["tracks"]) == (
        "changed",
        HEAD,
        0,
    )
    assert _closes(out, sections, _open_mark(sections, stored[0])).changes == []


def _document_file(sections: Sequence[DocSection]) -> tuple[Wanted, AnchorRowIn]:
    """The document-level file anchor of src/refund.py whose Billing row `_companion` is."""
    w = Wanted(
        anchor_key(DOCUMENT_KEY, "frontmatter", "src/refund.py"),
        DOCUMENT_KEY,
        "frontmatter",
        "file",
        "src/refund.py",
    )
    return w, _resolved(w, sections, path="src/refund.py", qualified_name="", def_kind="")


def test_a_derived_row_the_writer_cannot_read_stays_when_its_section_is_found_again() -> None:
    """While its document-level declaration stands: a per-section row whose declaration
    went goes with it, whoever writes."""
    sections = _sections()
    w, parent = _document_file(sections)
    v1 = _plan(_input(sections, [w]), [parent, _companion(sections)], at=T0)
    inp = replace(_input(sections, [w], v1.rows), previous_auto=None, auto=True, predates_auto=True)
    assert [cause for _, cause in _plan(inp, [], at=T1).removed] == ["reparsed"]
    kept = _plan(replace(inp, unread=frozenset({CNS})), [], at=T1)
    assert (kept.rows, kept.removed, kept.live) == ((), (), v1.rows)
    undeclared = replace(inp, wanted=[], unread=frozenset({CNS}))
    assert {r["declared"] for r, _ in _plan(undeclared, [], at=T1).removed} == {"src/refund.py"}
    assert _plan(undeclared, [], at=T1).live == ()


def test_derived_rows_the_writer_cannot_read_stay_while_their_changed_section_names_them() -> None:
    """A writer who cannot read the repository cannot tell whether a derived row of their
    changed section still resolves there: an automatic anchor stays, its section path and
    hash versioned, while the section still names it, and goes once it does not; a
    per-section row stays while its declaration does."""
    sections = _sections()
    w, parent = _document_file(sections)
    v1 = _plan(
        replace(_input(sections, [w]), auto=True),
        [parent, _companion(sections), _automatic(sections)],
        at=T0,
    )
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` twice."), sections)
    billing = _key(edited, "Billing")
    inp = replace(
        _input(edited, [w], v1.rows, previous=sections, unread=frozenset({CNS})),
        auto=True,
        previous_auto=True,
        automatic=frozenset({(billing, "charge")}),
    )
    assert billing in to_resolve(inp).sections
    kept = _plan(inp, [], at=T1)
    assert kept.removed == ()
    assert {(r["channel"], r["section_sha256"]) for r in kept.live} == {
        ("frontmatter", parent["section_sha256"]),
        *(
            (channel, next(s.text_hash for s in edited if s.key == billing))
            for channel in ("frontmatter", "automatic")
        ),
    }
    unnamed = _plan(replace(inp, automatic=frozenset()), [], at=T1)
    assert [(r["channel"], cause) for r, cause in unnamed.removed] == [
        ("automatic", "declaration_removed")
    ]
    assert len(unnamed.live) == 2


def test_a_declaration_removed_over_a_record_parsed_before_automatic_anchors_closes() -> None:
    """Neither markers nor frontmatter change a section's hash, so the first text write
    over a version 1 record that drops a declaration still removes it as a declaration."""
    sections = _sections()
    w, r = _file_anchor(sections)
    v1 = _plan(_input(sections, [w]), [r], at=T0)
    (row,) = v1.rows
    stored = [{**row, "mark_id": "m1"}]
    inp = replace(
        _input(sections, [], stored, text_changed=True),  # type: ignore[arg-type]
        previous_auto=None,
        auto=True,
        predates_auto=True,
    )
    out = _plan(inp, [], at=T1)
    assert [cause for _, cause in out.removed] == ["declaration_removed"]
    ((_, after),) = _closes(out, sections, _open_mark(sections, row)).changes
    assert (after.open, after.closed_how) == (False, "anchor_changed")


def _stored_after(out: AnchorPlan) -> list[AnchorRow]:
    """What the store holds after `out`'s insert: its live rows and its tombstones."""
    return [*out.live, *(r for r in out.rows if r["tombstoned_at"] is not None)]


def test_a_marker_added_or_removed_alone_finds_its_section_again() -> None:
    """A marker line is not part of a section's hash: adding one still removes the
    section's automatic anchors and stops its file anchors tracking, and removing it
    finds them again."""
    sections = _sections()
    billing = _key(sections, "Billing")
    w, r = _file_anchor(sections)
    automatic = _automatic(sections, "refund")
    on = replace(_input(sections, [w]), auto=True)
    first = _plan(on, [r, automatic], at=T0)
    marked = replace(
        _input(sections, [w], first.rows),
        auto=True,
        previous_auto=True,
        auto_off_sections=frozenset({billing}),
    )
    need = to_resolve(marked)
    assert (need.explicit, need.sections) == ((), {billing})
    off = plan(marked, need, [{**r, "tracks": 0, "cited_names": []}], at=T1)
    assert [(row["declared"], cause) for row, cause in off.removed] == [("refund", "auto_off")]
    assert [(new["tracks"], cause) for _, new, cause in off.reanchored] == [(0, "auto_off")]
    unmarked = replace(
        _input(sections, [w], _stored_after(off)),
        auto=True,
        previous_auto=True,
        previous_off=frozenset({billing}),
    )
    need = to_resolve(unmarked)
    assert need.sections == {billing}
    back = plan(unmarked, need, [r, automatic], at=T1 + timedelta(minutes=1))
    assert {(row["declared"], row["tracks"]) for row in back.live} == {
        ("src/billing.py", 1),
        ("refund", 1),
    }


def test_an_inline_anchor_added_or_removed_alone_finds_its_section_again() -> None:
    """A section that now declares a name it anchored automatically keeps one row for
    it, the explicit one; dropping the declaration finds the automatic one again."""
    sections = _sections()
    billing = _key(sections, "Billing")
    automatic = _automatic(sections)
    first = _plan(replace(_input(sections, []), auto=True), [automatic], at=T0)
    w = _wanted(billing)
    declared = replace(_input(sections, [w], first.rows), auto=True, previous_auto=True)
    need = to_resolve(declared)
    assert (need.explicit, need.sections) == ((w,), {billing})
    out = plan(declared, need, [_resolved(w, sections)], at=T1)
    assert [(row["channel"], cause) for row, cause in out.removed] == [
        ("automatic", "declaration_removed")
    ]
    assert [row["channel"] for row in out.live] == ["inline"]
    dropped = replace(_input(sections, [], _stored_after(out)), auto=True, previous_auto=True)
    need = to_resolve(dropped)
    assert (need.explicit, need.sections) == ((), {billing})
    back = plan(dropped, need, [automatic], at=T1 + timedelta(minutes=1))
    assert [row["channel"] for row in back.live] == ["automatic"]


def test_a_record_whose_markers_are_unknown_finds_every_section_again() -> None:
    sections = _sections()
    first = _plan(replace(_input(sections, []), auto=True), [_automatic(sections)], at=T0)
    trailing = replace(
        _input(sections, [], first.rows), auto=True, previous_auto=True, previous_off=None
    )
    assert to_resolve(trailing).sections == {s.key for s in sections}


def _followed(sections: Sequence[DocSection]) -> tuple[Wanted, AnchorRowIn, list[AnchorRow]]:
    """A Billing file anchor and an automatic anchor of `charge`, stored as the follow leg
    left them: `changed` (the automatic one's lines shifted), each part of the open
    mark m1."""
    w, r = _file_anchor(sections)
    v1 = _plan(replace(_input(sections, [w]), auto=True), [r, _automatic(sections)], at=T0)
    followed = {"state": "changed", "changed_since": NEXT, "mark_id": "m1"}
    lines = {"start_line": 14, "end_line": 24}
    stored = [
        {**row, **followed, **(lines if row["channel"] == "automatic" else {})} for row in v1.rows
    ]
    return w, r, stored  # type: ignore[return-value]


def _trailing(sections: Sequence[DocSection], w: Wanted, stored: list[AnchorRow]) -> PlanInput:
    """A re-parse over a record that trails its text, whose markers are then unknown,
    of text that still names `charge` in Billing."""
    return replace(
        _input(sections, [w], stored, anchor_commit={CNS: NEXT}),
        auto=True,
        previous_auto=True,
        previous_off=None,
        automatic=frozenset({(_key(sections, "Billing"), "charge")}),
    )


@pytest.mark.parametrize("found", ["here", "elsewhere", "nothing"])
def test_a_section_found_again_keeps_what_the_follow_leg_found(found: str) -> None:
    """In a section whose text and scope stand, rows found again only because every
    section is keep their place, follow state and marks, wherever resolution at the head
    puts the name now: a code change nobody handled stays marked."""
    sections = _sections()
    w, r, stored = _followed(sections)
    inp = _trailing(sections, w, stored)
    need = to_resolve(inp)
    assert (need.explicit, need.sections) == ((), {s.key for s in sections})
    automatic = {
        "here": [_automatic(sections)],
        "elsewhere": [{**_automatic(sections), "path": "src/pay.py"}],
        "nothing": [],
    }[found]
    out = plan(inp, need, [r, *automatic], at=T1)
    assert (out.rows, out.removed, out.reanchored) == ((), (), ())
    assert sorted(out.live, key=lambda row: row["anchor_key"]) == sorted(
        stored, key=lambda row: row["anchor_key"]
    )
    assert _closes(out, sections, _open_mark(sections, *stored)).changes == []


def test_a_standing_file_anchor_takes_its_new_names_and_owes_its_baseline() -> None:
    """Its fingerprint is of the lines naming what it tracks: new names are fingerprinted
    again at its anchored commit, while its state and mark stay."""
    sections = _sections()
    w, r, stored = _followed(sections)
    out = _plan(_trailing(sections, w, stored), [{**r, "cited_names": ["charge", "key"]}], at=T1)
    (row,) = out.rows
    assert (row["cited_names"], row["fingerprint_version"]) == (["charge", "key"], "")
    assert (row["state"], row["anchored_commit"], row["mark_id"]) == ("changed", HEAD, "m1")
    assert (out.removed, out.reanchored) == ((), ())


def _frontmatter_file(declared: str) -> Wanted:
    return Wanted(
        anchor_key(DOCUMENT_KEY, "frontmatter", declared),
        DOCUMENT_KEY,
        "frontmatter",
        "file",
        declared,
    )


@pytest.mark.parametrize("now", [None, "src/refunds.py"], ids=["removed", "renamed"])
def test_a_per_section_row_goes_with_its_frontmatter_declaration(now: str | None) -> None:
    """Frontmatter is outside every section's hash, so no section is found again; the
    per-section row of a file anchor no longer declared still goes."""
    sections = _sections()
    was = _frontmatter_file("src/refund.py")
    document = _resolved(was, sections, path="src/refund.py", qualified_name="", tracks=0)
    first = _plan(
        replace(_input(sections, [was]), auto=True), [document, _companion(sections)], at=T0
    )
    wanted = [_frontmatter_file(now)] if now else []
    inp = replace(_input(sections, wanted, first.rows), auto=True, previous_auto=True)
    need = to_resolve(inp)
    assert need.sections == frozenset()
    resolved = [_resolved(w, sections, path=now, qualified_name="", tracks=0) for w in wanted]
    out = plan(inp, need, resolved, at=T1)
    assert sorted((row["section_key"], cause) for row, cause in out.removed) == [
        (DOCUMENT_KEY, "declaration_removed"),
        (_key(sections, "Billing"), "declaration_removed"),
    ]
    assert [row["declared"] for row in out.live] == ([now] if now else [])


def test_past_4000_rows_per_section_rows_go_first_then_the_last_automatic_ones() -> None:
    from server.knowledge.domain.anchor_grammar import ANCHOR_ROWS_MAX

    sections = _sections()
    guide, billing = _key(sections, "Guide"), _key(sections, "Billing")

    def automatic(key: str, name: str) -> AnchorRowIn:
        w = Wanted(anchor_key(key, "automatic", name), key, "automatic", "symbol", name)
        return _resolved(w, sections, channel="automatic", qualified_name=name)

    def companion(key: str) -> AnchorRowIn:
        return {**_companion(sections), "anchor_key": f"c-{key}", "section_key": key}

    w = _wanted(billing)
    resolved = [
        _resolved(w, sections),
        companion(guide),
        companion(billing),
        *(automatic(guide, f"g{i}") for i in range(ANCHOR_ROWS_MAX - 2)),
        automatic(billing, "b0"),
        automatic(billing, "b1"),
    ]
    out = _plan(replace(_input(sections, [w]), auto=True), resolved, at=T0)
    assert out.dropped == 3 and len(out.live) == ANCHOR_ROWS_MAX
    kept = [(r["channel"], r["section_key"]) for r in out.live]
    assert kept.count(("inline", billing)) == 1
    assert kept.count(("frontmatter", guide)) + kept.count(("frontmatter", billing)) == 0
    assert kept.count(("automatic", guide)) == ANCHOR_ROWS_MAX - 2
    # a section's last names go first
    assert [
        r["declared"]
        for r in out.live
        if r["channel"] == "automatic" and r["section_key"] == billing
    ] == ["b0"]


def test_a_document_another_one_replaces_opens_no_mark() -> None:
    from server.knowledge.domain import marks
    from server.knowledge.domain.anchor_plan import AnchorPlan, MarkPlanInput, plan_marks

    sections, _, first = _first_write()
    row = first.rows[0]
    lost = anchor_row({**row, "state": "missing"}, version=row["version"] + 1)
    lost_plan = AnchorPlan(
        rows=(lost,),
        removed=(),
        reanchored=((row, lost, "section_changed"),),
        live=(lost,),
        changed_sections=frozenset({row["section_key"]}),
    )
    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=T1)

    def marked(replaced: bool) -> Any:
        return plan_marks(
            MarkPlanInput(
                org="acme",
                namespace="docs",
                source_uri=URI,
                anchor_plan=lost_plan,
                sections_after=sections,
                previous_tokens={s.key: s.token_sha256 for s in sections},
                open_marks=[],
                anchor_commit={},
                close=close,
                doc_version=99,
                replaced=replaced,
            ),
            at=T1,
        )

    opened = marked(False)
    assert opened.opens and [before for before, _ in opened.changes] == [None]
    kept = marked(True)
    assert kept.opens and kept.changes == []


def _marked(row: AnchorRow) -> AnchorRow:
    """`row` as the follow pass leaves it once `charge`'s body changed at NEXT: no longer
    fresh, naming the mark that change opened."""
    return {  # type: ignore[return-value]
        **row,
        "state": "changed",
        "changed_since": NEXT,
        "checked_commit": NEXT,
        "mark_id": "m1",
    }


def test_a_drafts_publish_keeps_the_row_and_mark_of_a_part_it_did_not_address() -> None:
    """D-123: a part opened after the draft, in a section the draft edits. Resolution at
    the head reads `charge` fresh again, yet the publish keeps the row's follow state and
    baselines (versioning only its section hash) and the mark stays open."""
    sections, w, first = _first_write()
    mark = _open_mark(sections, first.rows[0])
    marked = _marked(first.rows[0])
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` with a key."), sections)
    held = frozenset({w.anchor_key})
    inp = _input(edited, [w], [marked], previous=sections, held=held)
    out = _plan(inp, [_resolved(w, edited, head=NEXT)], at=T1)
    assert (out.reanchored, out.removed) == ((), ())
    (row,) = out.rows
    section = next(s for s in edited if s.key == w.section_key)
    assert row == {
        **marked,
        "section_sha256": section.text_hash,
        "version": version_after(marked["version"], T1),
    }
    ((before, after),) = _marks_of(out, edited, sections, mark, held=held).changes
    assert before is mark and after.open and after.mark_id == mark.mark_id


def test_a_held_part_whose_declaration_is_removed_closes_anchor_changed() -> None:
    sections, w, first = _first_write()
    mark = _open_mark(sections, first.rows[0])
    edited = _sections(TEXT.replace("Call `charge`.", "Call nothing."), sections)
    held = frozenset({w.anchor_key})
    inp = _input(edited, [], [_marked(first.rows[0])], previous=sections, held=held)
    out = _plan(inp, [], at=T1)
    ((_, after),) = _marks_of(out, edited, sections, mark, held=held).changes
    assert (after.open, after.closed_how) == (False, "anchor_changed")


def test_a_scope_change_re_anchors_a_held_part() -> None:
    sections, w, first = _first_write()
    mark = _open_mark(sections, first.rows[0])
    held = frozenset({w.anchor_key})
    inp = _input(sections, [w], [_marked(first.rows[0])], previous_scope=("9876543210",), held=held)
    out = _plan(inp, [_resolved(w, sections, head=NEXT)], at=T1)
    assert [cause for _, _, cause in out.reanchored] == ["context_changed"]
    ((_, after),) = _marks_of(out, sections, sections, mark, held=held).changes
    assert (after.open, after.closed_how) == (False, "scope_changed")
