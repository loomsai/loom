"""`skill.check` and `skill.save` report a folder that writes its namespace's name out.

The finding `literal_namespace` names the first five lines that hold the checked
namespace's own name as a whole word. It refuses nothing. The test says in its
docstring which defect fails it.
"""

from __future__ import annotations

import pytest

from server.identity.api.models_skills import SkillCheckInput, SkillFile, SkillNote
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_check
from server.identity.domain.skill_format import NAMESPACE_TOKEN, check_package
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
FRONT = "---\nname: deploy-notes\ndescription: How this team deploys.\n---\n\n"
CODE = "literal_namespace"
LEAVE_IT = ". Where the word on this line is not the namespace, nothing needs to change"


def _skill(body: str) -> SkillFile:
    return SkillFile(path="SKILL.md", text=FRONT + body)


def _places(notes: list[SkillNote]) -> list[tuple[str, int]]:
    return [(n.path, n.line) for n in notes if n.code == CODE]


async def _check(files: list[SkillFile], namespace: str = NAMESPACE) -> list[SkillNote]:
    out = await handle_skill_check(SkillCheckInput(org=ORG, namespace=namespace, files=files))
    assert out.ok and out.refusals == [], out
    return out.findings


async def test_skill_literal_namespace_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the name inside a longer word or inside the token is reported, a
    whole-word occurrence is missed, the finding refuses a save, its message does not
    say that a line where the word means something else needs no change, or a
    three-character name is searched."""
    assert len(NAMESPACE) == 4
    longer = _skill(
        f"The work{NAMESPACE} keeps {NAMESPACE}ping lists, a {NAMESPACE}-floor, "
        f"a {NAMESPACE}_id and the eu-{NAMESPACE}.\n"
    )
    assert _places(await _check([longer])) == []

    whole = [
        # Sent out of order: the places follow `SKILL.md` first, then the paths.
        SkillFile(path="b.md", text=f"{NAMESPACE}\n{NAMESPACE}\n"),
        SkillFile(path="a.md", text=f"({NAMESPACE})\n\n`{NAMESPACE}/deploys`\n"),
        _skill(f"Save the tag to {NAMESPACE}.\nNothing here.\n{NAMESPACE}: {NAMESPACE}\n"),
    ]
    found = [n for n in await _check(whole) if n.code == CODE]
    # One place a line, and the first five of the six lines that hold the name.
    assert _places(found) == [
        ("SKILL.md", 6),
        ("SKILL.md", 8),
        ("a.md", 1),
        ("a.md", 3),
        ("b.md", 1),
    ]
    assert found[0].message.startswith("SKILL.md line 6: ")
    assert all(NAMESPACE_TOKEN in n.message and NAMESPACE not in n.message for n in found)
    # A namespace's name is often a word of the text too: the finding says when to leave it.
    assert all(n.message.endswith(LEAVE_IT) for n in found)

    # The token, and no name written out: nothing to report.
    assert await _check([_skill(f"Save the tag to {NAMESPACE_TOKEN}.\n")]) == []
    # The token spells `loom` as a whole word. In the namespace of that name the token is
    # no place, and the name written out beside it on the line is one.
    in_loom = _skill(f"Save the tag to {NAMESPACE_TOKEN}.\nNot to loom, to {NAMESPACE_TOKEN}.\n")
    assert _places(await _check([in_loom], namespace="loom")) == [("SKILL.md", 7)]
    # A name under four characters is too often a word of its own.
    assert _places(await _check([_skill("Ask ops before you deploy.\n")], namespace="ops")) == []
    # The rules alone name no namespace, so they report none.
    assert CODE not in {n.code for n in check_package([(f.path, f.text) for f in whole]).findings}

    skill_store.install(monkeypatch)
    with acting_as(ALICE):
        saved = await handle_skill_save(save_input(whole))
    assert (saved.written, saved.revision, saved.refusals) == (True, 1, [])
    assert _places(saved.findings) == _places(found)
