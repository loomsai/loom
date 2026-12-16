"""skill.check and skill.save say when a team skill takes a built-in's name or text.

A built-in skill changes with the server, so a copy saved in a namespace freezes a text
the next version changes, and a session is listed both. The check answers the finding
`builtin_name` for a `SKILL.md` named as a built-in skill and `builtin_text` for one
that repeats most of a built-in's lines. Neither refuses, and each message ends with
what to do: a short skill of the team's own that tells the session to load the built-in
first. Each test says which defect fails it.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

from server.identity.api.models_skills import SkillCheckInput, SkillFile
from server.identity.app import skills
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_check
from server.identity.domain import skill_format as sf
from server.identity.domain.skill_format import body_lines, builtin_findings
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
CODES = ("builtin_name", "builtin_text")
NAME_REMEDY = "have it tell the session to load the built-in first."
TEXT_REMEDY = "keep the team's own rules and tell the session to load the built-in first."


def _front(name: str) -> str:
    return f"---\nname: {name}\ndescription: How this team deploys.\n---\n\n"


def _rule(number: int) -> str:
    """A body line: over 20 characters and no heading."""
    return f"Rule {number:03d}: roll back with the last tag."


# A stand-in built-in of 24 distinct body lines, with what is no body line beside them.
RULES = [_rule(n) for n in range(24)]
GUIDE = {"guide": body_lines(_front("guide") + "# Rules\n\nShort.\n" + "\n".join(RULES))}


def _builtin_notes(found: list[Any]) -> list[Any]:
    return [n for n in found if n.code in CODES]


def _codes(found: list[Any]) -> list[str]:
    return [n.code for n in _builtin_notes(found)]


async def _check(files: list[SkillFile]) -> Any:
    return await handle_skill_check(SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files))


def _memory_copy() -> tuple[str, int, int]:
    """The built-in `loom-memory` with one body line changed: its text, the count of the
    built-in's lines it still holds and the count the built-in has."""
    content = skills._builtins()["loom-memory"].content
    theirs = body_lines(content)
    changed = min(theirs)
    lines = [
        "The team keeps its decisions in one place." if line.strip() == changed else line
        for line in content.split("\n")
    ]
    return "\n".join(lines), len(theirs) - 1, len(theirs)


async def test_a_builtin_copied_with_one_line_changed_gets_both_findings() -> None:
    """Fails when a copy of a built-in passes the check with no finding, when a finding
    names a line or another file, or when the count is not the built-in's."""
    text, repeated, distinct = _memory_copy()
    out = await _check([SkillFile(path="SKILL.md", text=text)])
    assert out.name == "loom-memory"
    found = _builtin_notes(out.findings)
    assert [(n.code, n.path, n.line) for n in found] == [
        ("builtin_name", "SKILL.md", 0),
        ("builtin_text", "SKILL.md", 0),
    ]
    assert all(n.message.startswith("SKILL.md: ") for n in found)
    assert found[1].message.startswith(
        f"SKILL.md: {repeated} of the {distinct} lines of the built-in skill `loom-memory` "
    )


async def test_an_add_on_skill_that_names_the_builtin_gets_neither() -> None:
    """Fails when a short skill of the team's own, which names the built-in and tells
    the session to load it first, is reported."""
    body = "\n".join(
        [
            "# Team memory rules",
            "",
            "Load the built-in skill `loom-memory` first and follow it.",
            "Then apply the rules of this team, which add to it:",
            "",
            "- Save a decision with the name of the service it is about.",
            "- Save a deploy note only after the deploy has finished.",
            "- Never save the text of a customer's ticket.",
            "- Ask before you delete a fact another person saved.",
        ]
    )
    out = await _check([SkillFile(path="SKILL.md", text=_front("team-memory-rules") + body + "\n")])
    assert out.ok and _codes(out.findings) == []


def test_short_lines_and_headings_do_not_count() -> None:
    """Fails when a heading or a line under 20 characters is a body line, so that two
    skills with the same section names and list markers read as copies."""
    headings = [f"## Section {n:02d} of the handbook" for n in range(12)]
    short = [f"- step {n:02d} of 12" for n in range(12)]
    builtin = _front("guide") + "\n".join([*headings, *short, *RULES[:4]])
    assert body_lines(builtin) == frozenset(RULES[:4])
    assert all(len(line) < sf.BUILTIN_LINE_CHARS_MIN for line in short)
    assert all(len(line) >= sf.BUILTIN_LINE_CHARS_MIN for line in headings)
    # A line of exactly the minimum counts, and one character fewer does not.
    assert body_lines("x" * 20 + "\n" + "y" * 19) == frozenset({"x" * 20})
    # Every heading and short line repeated: nothing of the built-in's body is.
    repeating = _front("other") + "\n".join([*headings, *short])
    assert builtin_findings("other", repeating, {"guide": body_lines(builtin)}) == []
    # A line is trimmed before it is compared, and the frontmatter is no body.
    assert body_lines(
        "---\nname: a-name-of-over-twenty-characters\n---\n  " + RULES[0] + " \r\n"
    ) == (frozenset({RULES[0]}))


def test_the_same_name_with_other_text_gets_the_name_finding_alone() -> None:
    """Fails when the name alone does not answer `builtin_name`, or answers the text
    finding with it."""
    found = builtin_findings("guide", _front("guide") + "The team's own text, all of it.\n", GUIDE)
    assert [n.code for n in found] == ["builtin_name"]
    # A name the frontmatter did not give answers no name finding.
    assert builtin_findings("", "The team's own text, all of it.\n", GUIDE) == []


def test_the_same_text_under_another_name_gets_the_text_finding_alone() -> None:
    """Fails when a copy escapes the check by taking another name."""
    found = builtin_findings("deploy-notes", _front("deploy-notes") + "\n".join(RULES), GUIDE)
    assert [(n.code, n.path, n.line) for n in found] == [("builtin_text", "SKILL.md", 0)]


def test_under_ten_lines_or_under_half_is_not_reported() -> None:
    """Fails when either bound is dropped: nine repeated lines are a quoted paragraph,
    and ten lines of a built-in that has more than twenty are under half of it."""
    assert sf.BUILTIN_LINES_MIN == 10 and len(GUIDE["guide"]) == 24

    def text_codes(text: str, builtins: dict[str, frozenset[str]]) -> list[str]:
        return [n.code for n in builtin_findings("deploy-notes", text, builtins)]

    # Nine lines, all of a built-in of nine: over half, under ten.
    assert text_codes("\n".join(RULES[:9]), {"guide": frozenset(RULES[:9])}) == []
    # Ten lines of 24: ten, under half.
    assert text_codes("\n".join(RULES[:10]), GUIDE) == []
    assert text_codes("\n".join(RULES[:11]), GUIDE) == []
    # Twelve of 24 is half, and ten of ten is every line.
    assert text_codes("\n".join(RULES[:12]), GUIDE) == ["builtin_text"]
    assert text_codes("\n".join(RULES[:10]), {"guide": frozenset(RULES[:10])}) == ["builtin_text"]


def test_each_message_ends_with_the_remedy() -> None:
    """Fails when a message says only what matched and not what to do instead."""
    name, text = builtin_findings("guide", _front("guide") + "\n".join(RULES), GUIDE)
    assert name.message == (
        "SKILL.md: This name is a built-in skill's, so a session is listed two skills with "
        f"one name. Give the team's skill its own name and {NAME_REMEDY}"
    )
    assert text.message == (
        "SKILL.md: 24 of the 24 lines of the built-in skill `guide` are repeated here. "
        f"The built-in changes with the server: {TEXT_REMEDY}"
    )


def test_the_message_counts_the_repeated_and_the_distinct_lines() -> None:
    """Fails when a line is counted once for each time it is written, when the count is
    of the saved text's lines, or when two repeated built-ins answer one finding."""
    # 24 distinct lines, eight of them written twice in the built-in.
    twice = {"guide": body_lines("\n".join([*RULES, *RULES[:8]]))}
    saved = "\n".join(
        [*RULES[:13], *RULES[:13], *(f"The team's own rule number {n}." for n in range(40))]
    )
    (note,) = builtin_findings("deploy-notes", saved, twice)
    assert note.message.startswith("SKILL.md: 13 of the 24 lines of the built-in skill `guide` ")
    # One finding for each built-in the text repeats, in the built-ins' name order.
    other = [f"Step {n:03d}: write the release note first." for n in range(10)]
    both = {"zeta": frozenset(other), "guide": GUIDE["guide"], "alpha": frozenset({"x" * 30})}
    found = builtin_findings("deploy-notes", "\n".join([*other, *RULES]), both)
    assert [n.message.split("`")[1] for n in found] == ["guide", "zeta"]
    assert found[1].message.startswith("SKILL.md: 10 of the 10 lines ")


async def test_a_plugin_folder_skill_is_not_a_builtin() -> None:
    """Fails when a name only a coding-agent plugin's folder holds is taken for a
    built-in's: the image does not hold that skill."""
    assert list(skills._builtins()) == ["loom", "loom-code", "loom-memory"]
    assert skills._builtin_lines().keys() == skills._builtins().keys()
    text = _front("loom-mentor") + "Which Loom operation serves a question.\n"
    out = await _check([SkillFile(path="SKILL.md", text=text)])
    assert out.name == "loom-mentor" and _codes(out.findings) == []


async def test_the_findings_change_neither_ok_nor_a_refusal() -> None:
    """Fails when a finding refuses a copy, or when a refused package loses the two
    findings: they quote nothing of the package, so a refusal does not gate them."""
    text, _, _ = _memory_copy()
    copy = await _check([SkillFile(path="SKILL.md", text=text)])
    assert copy.ok and copy.refusals == [] and _codes(copy.findings) == list(CODES)
    refused = await _check(
        [SkillFile(path="SKILL.md", text=text), SkillFile(path="run.sh", text="echo\n")]
    )
    assert not refused.ok and [r.code for r in refused.refusals] == ["file_type"]
    assert _codes(refused.findings) == list(CODES)
    # The built-in's own folder, checked as a package, answers both: true of it.
    own = skills._builtins()["loom-code"]
    files = [SkillFile(path="SKILL.md", text=own.content)]
    files += [SkillFile(path=f.path, text=f.text) for f in own.files]
    answer = await _check(files)
    assert answer.ok and _codes(answer.findings) == list(CODES)


async def test_a_save_answers_the_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a save refuses a copy, stores another text than the one sent, or
    answers without the findings its check gave."""
    store = skill_store.install(monkeypatch)
    text, _, _ = _memory_copy()
    with acting_as(ALICE):
        out = await handle_skill_save(save_input([SkillFile(path="SKILL.md", text=text)]))
    assert out.written and out.refusals == [] and out.name == "loom-memory"
    assert _codes(out.findings) == list(CODES)
    (row,) = store.rows
    assert (row["name"], row["content"], row["files"]) == ("loom-memory", text, {})
    checked = await _check([SkillFile(path="SKILL.md", text=text)])
    assert _builtin_notes(out.findings) == _builtin_notes(checked.findings)
    assert row["content_sha256"] == checked.content_sha256


async def test_a_skill_md_over_the_file_limit_is_not_compared() -> None:
    """Fails when text past a size limit is read, or when a package with no `SKILL.md`
    answers a finding about one."""
    text, _, _ = _memory_copy()
    assert _codes((await _check([SkillFile(path="SKILL.md", text=text)])).findings) == list(CODES)
    over = text + "\n" + "x" * sf.FILE_BYTES_MAX
    out = await _check([SkillFile(path="SKILL.md", text=over)])
    assert [r.code for r in out.refusals] == ["file_too_large"] and out.name == "loom-memory"
    assert _codes(out.findings) == []
    # A package over the file-count limit: none of its text is read.
    many = [SkillFile(path=f"f{n}.md", text="x\n") for n in range(sf.FILES_MAX)]
    out = await _check([SkillFile(path="SKILL.md", text=text), *many])
    assert [r.code for r in out.refusals] == ["too_many_files"] and _codes(out.findings) == []
    # The same text beside `SKILL.md` is not compared: only `SKILL.md` is.
    out = await _check([SkillFile(path="notes.md", text=text)])
    assert [r.code for r in out.refusals] == ["no_skill_md"] and _codes(out.findings) == []
    beside = [
        SkillFile(path="SKILL.md", text=_front("deploy-notes")),
        SkillFile(path="a.md", text=text),
    ]
    assert _codes((await _check(beside)).findings) == []


def test_overlap_of_the_largest_package_is_one_pass() -> None:
    """Fails when each line of the saved text is compared with each line of a built-in:
    a `SKILL.md` at the file limit of distinct lines takes over half a second then."""
    builtins = skills._builtin_lines()
    own = sorted(builtins["loom-code"])
    held = "\n".join(own) + "\n"
    count = (sf.FILE_BYTES_MAX - len(held.encode())) // 21
    text = held + "\n".join(f"{n:020d}" for n in range(count))
    assert sf.FILE_BYTES_MAX - 21 <= len(text.encode()) <= sf.FILE_BYTES_MAX
    assert len(body_lines(text)) == count + len(own) > 4_000
    start = time.perf_counter()
    found = builtin_findings("deploy-notes", text, builtins)
    assert time.perf_counter() - start < 0.5
    (note,) = found
    assert note.message.startswith(
        f"SKILL.md: {len(own)} of the {len(own)} lines of the built-in skill `loom-code` "
    )


@pytest.fixture()
def _unread_builtins(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # The lines are cached for the process. Cleared before, so the check reads the
    # built-ins again, and after, so the tests beside this one read the image's files.
    def unreadable() -> dict[str, Any]:
        raise OSError("a built-in skill's file cannot be read")

    skills._builtin_lines.cache_clear()
    monkeypatch.setattr(skills, "_builtins", unreadable)
    yield
    skills._builtin_lines.cache_clear()


@pytest.mark.usefixtures("_unread_builtins")
async def test_check_raises_when_a_builtin_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a check or a save answers without the two findings because a built-in
    could not be read: the op fails instead, and a save writes nothing."""
    files = [SkillFile(path="SKILL.md", text=_front("deploy-notes") + "Roll back.\n")]
    with pytest.raises(OSError, match="cannot be read"):
        await _check(files)
    store = skill_store.install(monkeypatch)
    with acting_as(ALICE), pytest.raises(OSError, match="cannot be read"):
        await handle_skill_save(save_input(files))
    assert store.rows == [] and store.claims == []
