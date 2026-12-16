"""`rebase_sections`: a save's revision of the brief it read, replayed onto the head another
save wrote meanwhile, so both saves' history survives. Pure; no store."""

from __future__ import annotations

from server.memory.domain import session_brief as sb


def _brief(
    decisions: tuple[str, ...] = (),
    dead_ends: tuple[str, ...] = (),
    done: tuple[str, ...] = (),
    **state: object,
) -> sb.BriefSections:
    return sb.BriefSections(
        decisions=[sb.BriefDecision(what=w, why="w") for w in decisions],
        dead_ends=[sb.BriefDeadEnd(tried=t, why_not="n") for t in dead_ends],
        done=[sb.BriefDone(what=d) for d in done],
        **state,
    )


def _rebased(
    head: sb.BriefSections, base: sb.BriefSections | None, ours: sb.BriefSections
) -> sb.BriefSections:
    """A save whose revision came from events, which wrote no `files` list."""
    return sb.rebase_sections(head, base, ours, files_written=False)


def _history(s: sb.BriefSections) -> tuple[list[str], list[str], list[str]]:
    return (
        [d.what for d in s.decisions],
        [d.tried for d in s.dead_ends],
        [d.what for d in s.done],
    )


def test_history_sections_keep_both_saves_additions_in_order() -> None:
    base = _brief(["keep the schema"], ["a trigger"], ["migrated"])
    head = _brief(["keep the schema", "theirs 1"], ["a trigger", "theirs 2"], ["migrated", "t3"])
    ours = _brief(["keep the schema", "ours 1"], ["a trigger", "ours 2"], ["migrated", "o3"])
    out = _rebased(head, base, ours)
    assert _history(out) == (
        ["keep the schema", "theirs 1", "ours 1"],
        ["a trigger", "theirs 2", "ours 2"],
        ["migrated", "t3", "o3"],
    )


def test_a_missing_base_appends_every_item_of_ours() -> None:
    head = _brief(["theirs"], ["their dead end"], ["their done"])
    ours = _brief(["ours", "theirs"], ["our dead end"], ["our done"])
    out = _rebased(head, None, ours)
    # An item both wrote is kept once, at the head's place.
    assert _history(out) == (
        ["theirs", "ours"],
        ["their dead end", "our dead end"],
        ["their done", "our done"],
    )


def test_files_constraints_and_pointers_union_with_ours_first() -> None:
    base = _brief()
    head = _brief(
        files=[sb.BriefFile(path="a.py", role="head"), sb.BriefFile(path="b.py")],
        constraints=["never merge on Friday"],
        pointers=["PR #12"],
    )
    ours = _brief(
        files=[sb.BriefFile(path="c.py"), sb.BriefFile(path="a.py/", role="ours")],
        constraints=["keep the API", "Never merge on Friday!"],
        pointers=["#99"],
    )
    out = _rebased(head, base, ours)
    assert [(f.path, f.role) for f in out.files] == [
        ("c.py", ""),
        ("a.py/", "ours"),
        ("b.py", ""),
    ]
    assert out.constraints == ["keep the API", "Never merge on Friday!"]
    assert out.pointers == ["#99", "PR #12"]


def test_only_what_ours_added_goes_ahead_of_the_heads_files_constraints_and_pointers() -> None:
    old = [f"rule {i}" for i in range(sb.LIST_CAPS["constraints"])]
    base = _brief(constraints=old, pointers=["PR #1"], files=[sb.BriefFile(path="a.py", role="r")])
    # Each save added one rule to a full list, whose cap dropped the oldest. Ours repeats
    # the rest of base, and the head's rule must not fall off behind that copy.
    head = _brief(
        constraints=["h1", *old[:-1]],
        pointers=["#2", "PR #1"],
        files=[sb.BriefFile(path="b.py"), sb.BriefFile(path="a.py", role="r")],
    )
    ours = _brief(
        constraints=["o1", *old[:-1]],
        pointers=["PR #1", "#3"],
        files=[sb.BriefFile(path="a.py", role="rewritten"), sb.BriefFile(path="c.py")],
    )
    out = _rebased(head, base, ours)
    assert out.constraints == ["o1", "h1", *old[:-2]]
    assert out.pointers == ["#3", "#2", "PR #1"]
    # A file whose role ours rewrote replaces the head's entry for its path.
    assert [(f.path, f.role) for f in out.files] == [
        ("a.py", "rewritten"),
        ("c.py", ""),
        ("b.py", ""),
    ]


def test_a_file_ours_removed_from_base_leaves_the_heads_files() -> None:
    def paths(*names: str) -> list[sb.BriefFile]:
        return [sb.BriefFile(path=n) for n in names]

    # A written `files` replaces the list: ours dropped a.py and b.py, the head added h.py.
    out = sb.rebase_sections(
        _brief(files=paths("h.py", "a.py", "b.py")),
        _brief(files=paths("a.py", "b.py")),
        _brief(files=paths("x.py")),
        files_written=True,
    )
    assert [f.path for f in out.files] == ["x.py", "h.py"]


def test_a_file_the_cap_pushed_out_of_ours_keeps_the_heads_entry() -> None:
    old = [sb.BriefFile(path=f"b{i}.py") for i in range(sb.LIST_CAPS["files"])]
    # Ours merged x.py into a full list and the cap dropped the last file, which the head
    # had just named again: a merge removes no file on purpose.
    head = _brief(files=[sb.BriefFile(path=old[-1].path, role="edited"), *old[:-1]])
    ours = _brief(files=[sb.BriefFile(path="x.py"), *old[:-1]])
    out = sb.rebase_sections(head, _brief(files=old), ours, files_written=False)
    assert [(f.path, f.role) for f in out.files][:2] == [("x.py", ""), (old[-1].path, "edited")]


def test_a_state_section_takes_ours_where_it_changed_from_base_else_the_heads() -> None:
    def state(tag: str) -> sb.BriefSections:
        return _brief(
            goal=f"{tag} goal",
            status=f"{tag} status",
            verification=f"{tag} check",
            open_questions=[f"{tag} question"],
            next_steps=[f"{tag} step"],
        )

    def fields(s: sb.BriefSections) -> tuple[object, ...]:
        return (s.goal, s.status, s.verification, s.open_questions, s.next_steps)

    base, head = state("A"), state("B")
    # Ours repeats the base where the save left a section alone: the head's change stays.
    assert fields(_rebased(head, base, state("A"))) == fields(head)
    assert fields(_rebased(head, base, state("C"))) == fields(state("C"))
    # A section ours emptied was changed too.
    cleared = _rebased(head, base, state("A").model_copy(update={"next_steps": []}))
    assert (cleared.status, cleared.next_steps) == ("B status", [])
    # With no base, a filled section is ours and an empty one the head's.
    assert fields(_rebased(head, None, state("C"))) == fields(state("C"))
    assert fields(_rebased(head, None, _brief())) == fields(head)


def test_the_client_summary_takes_ours_only_when_it_changed_from_base() -> None:
    base = _brief(client_summary="old", client_summary_at="t1")
    head = _brief(client_summary="theirs", client_summary_at="t2")
    kept = _rebased(head, base, _brief(client_summary="old", client_summary_at="t1"))
    assert (kept.client_summary, kept.client_summary_at) == ("theirs", "t2")
    changed = _rebased(head, base, _brief(client_summary="ours", client_summary_at="t3"))
    assert (changed.client_summary, changed.client_summary_at) == ("ours", "t3")


def test_caps_drop_the_oldest_history() -> None:
    cap = sb.LIST_CAPS["decisions"]
    head = _brief(tuple(f"theirs {i}" for i in range(cap)))
    ours = _brief(("ours 1", "ours 2"))
    out = _rebased(head, None, ours)
    whats = [d.what for d in out.decisions]
    assert len(whats) == cap
    assert whats[:2] == ["theirs 2", "theirs 3"] and whats[-2:] == ["ours 1", "ours 2"]
