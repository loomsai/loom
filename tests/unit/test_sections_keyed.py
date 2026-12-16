"""`sections.keyed`: a section keeps its key across renames, moves, level changes and
edits while it is recognisably the same section. CH-free."""

from __future__ import annotations

from server.knowledge.domain.sections import (
    DOCUMENT_KEY,
    PREAMBLE_ADDRESS,
    PREAMBLE_KEY,
    DocSection,
    SectionLookup,
    changed_keys,
    first_key,
    from_record,
    keyed,
    resolve_address,
    to_record,
)

URI = "doc://guide.md"


def _keys(text: str, previous: list[DocSection] | None = None, **kw: str) -> list[DocSection]:
    return keyed(URI, text, previous or [], **kw)


def _by_title(sections: list[DocSection]) -> dict[str, str]:
    return {s.path[-1] if s.path else "": s.key for s in sections}


V1 = "intro\n# Install\nrun the installer\n# Use\ncall the api\n# Limits\nat most ten\n"


def test_first_keys_are_stable_and_distinct() -> None:
    first = _keys(V1)
    assert [s.key for s in first] == [s.key for s in _keys(V1)]
    assert first[0].key == PREAMBLE_KEY
    assert first[1].key == first_key(URI, ("Install",), 1)
    assert len({s.key for s in first}) == len(first)


def test_a_renamed_heading_keeps_its_key_by_its_body() -> None:
    before = _keys(V1)
    after = _keys(V1.replace("# Use", "# Usage"), before)
    assert _by_title(after)["Usage"] == _by_title(before)["Use"]


def test_a_moved_section_keeps_its_key() -> None:
    before = _keys(V1)
    moved = "intro\n# Limits\nat most ten\n# Install\nrun the installer\n# Use\ncall the api\n"
    assert _by_title(_keys(moved, before)) == _by_title(before)


def test_a_level_change_keeps_the_key() -> None:
    before = _keys(V1)
    after = _keys(V1.replace("# Limits", "## Limits"), before)
    assert _by_title(after)["Limits"] == _by_title(before)["Limits"]


def test_an_edited_body_under_the_same_heading_keeps_the_key() -> None:
    before = _keys(V1)
    after = _keys(V1.replace("call the api", "call the api twice"), before)
    assert _by_title(after) == _by_title(before)


def test_two_swapped_headings_keep_their_bodies_keys() -> None:
    before = _keys(V1)
    swapped = (
        V1.replace("# Install", "# TMP").replace("# Use", "# Install").replace("# TMP", "# Use")
    )
    after = _by_title(_keys(swapped, before))
    # "Install" now heads the api body, which was "Use"'s.
    assert after["Install"] == _by_title(before)["Use"]
    assert after["Use"] == _by_title(before)["Install"]


def test_a_renamed_and_edited_section_carries_by_similar_words_only_with_its_text() -> None:
    v1 = "# Setup\none two three four five six seven eight nine ten\n# Other\nunrelated\n"
    v2 = "# Getting started\none two three four five six seven eight nine eleven\n# Other\nunrelated\n"
    before = _keys(v1)
    carried = _by_title(_keys(v2, before, previous_text=v1))
    assert carried["Getting started"] == _by_title(before)["Setup"]
    # Without the exact previous text, no word comparison: a first key.
    fresh = _by_title(_keys(v2, before))
    assert fresh["Getting started"] == first_key(URI, ("Getting started",), 1)


def test_duplicate_titles_key_by_ordinal_and_a_taken_key_gets_a_suffix() -> None:
    text = "# A\nx\n# A\ny\n"
    first, second = _keys(text)
    assert first.key != second.key
    assert second.key == first_key(URI, ("A",), 2)
    # "Old" keeps its place's key, which is the key "B" would get: "B" takes `~2`.
    held = DocSection(first_key(URI, ("B",), 1), ("Old",), 1, 1, 0, 0, "f" * 64)
    old, b = _keys("# Old\nzz\n# B\nnew body\n", [held])
    assert (old.key, b.key) == (held.key, f"{held.key}~2")


def test_a_removed_title_loses_only_its_own_key() -> None:
    before = _keys(V1)
    after = _by_title(_keys(V1.replace("# Use\ncall the api\n", ""), before))
    assert "Use" not in after
    assert after["Install"] == _by_title(before)["Install"]
    assert after["Limits"] == _by_title(before)["Limits"]


def test_a_document_wide_promotion_keeps_every_key() -> None:
    v1 = "# Guide\n## Install\nrun\n## Use\ncall\n"
    v2 = "# Install\nrun\n# Use\ncall\n"
    before = _keys(v1)
    after = _by_title(_keys(v2, before))
    assert after["Install"] == _by_title(before)["Install"]
    assert after["Use"] == _by_title(before)["Use"]


def test_an_explicit_id_carries_whatever_the_heading_says() -> None:
    before = _keys("# Install {#setup}\nrun\n# Other\nx\n")
    after = _keys("# Getting going {#setup}\ncompletely new words\n# Other\nx\n", before)
    assert after[0].key == before[0].key


def test_empty_bodied_headings_never_carry_by_their_empty_body() -> None:
    before = _keys("# A\n# B\ntext\n")
    after = _keys("# C\n# B\ntext\n", before)
    # "C" did not take "A"'s key from the shared empty body hash.
    assert after[0].key == first_key(URI, ("C",), 1)


def test_the_preamble_never_carries_to_a_heading() -> None:
    before = _keys("some intro words\n# A\nx\n")
    after = _keys("# Intro\nsome intro words\n# A\nx\n", before)
    assert after[0].key != PREAMBLE_KEY


def test_record_round_trip() -> None:
    sections = _keys(V1)
    assert from_record(to_record(sections)) == sections


def test_addresses() -> None:
    sections = _keys("pre\n# A\nx\n## B\ny\n# C\n## B\nz\n## B\nw\n")
    where = SectionLookup(sections)
    names = [where.address(s.key) for s in sections]
    assert names == [PREAMBLE_ADDRESS, "A", "A > B", "C", "C > B", "C > B [2]"]
    assert where.address(DOCUMENT_KEY) == where.address("no-such-key") == ""
    for s, name in zip(sections, names, strict=True):
        assert resolve_address(name, sections) == s
    assert resolve_address("C › B [2]", sections) == sections[-1]
    assert resolve_address("B", sections) is None  # ambiguous
    assert resolve_address("", sections) is None


def test_the_section_an_offset_falls_in_and_changed_keys() -> None:
    text = "pre\n# A\nbody a\n# B\nbody b\n"
    sections = _keys(text)
    where = SectionLookup(sections)
    assert where.at(text.index("body a")) == sections[1]
    assert where.at(len(text) - 1) == sections[2]
    assert where.at(0) is None  # above the first heading
    assert where.at(text.index("# B")) is None  # a heading line is no body
    hashes = {s.key: s.body_sha256 for s in sections}
    edited = _keys(text.replace("body b", "body bb"), sections)
    assert changed_keys(hashes, edited) == {sections[2].key}


def test_the_subsections_an_empty_bodied_heading_holds() -> None:
    """Fails when an empty-bodied heading's subsections stop at a deeper heading, run past
    the next heading at its depth or above, or when a section with a body of its own, the
    document level or an unknown key holds any."""
    sections = _keys("pre\n# A\n## B\nb\n### C\nc\n## D\nd\n# G\ng\n# E\n## F\nf\n")
    pre, a, b, c, d, g, e, f = sections
    where = SectionLookup(sections)
    assert where.subsections(a.key) == (b, c, d)
    assert where.subsections(e.key) == (f,)  # runs to the end of the document
    for key in (pre.key, b.key, g.key, DOCUMENT_KEY, "no-such-key"):
        assert where.subsections(key) == ()
