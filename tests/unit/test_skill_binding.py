"""`skill.get` says which namespace the namespace token names and whether the caller
may write there.

The token is text: the server stores and serves it as written. A team skill answers
`binding`, and its `notice` gains one sentence when the revision's text holds the
token. The test says in its docstring which defect fails it.
"""

from __future__ import annotations

import pytest

from server.auth.jwt import AuthInfo
from server.identity.api.models_skills import (
    SkillBinding,
    SkillDecideInput,
    SkillFile,
    SkillGetInput,
    SkillGetOutput,
)
from server.identity.app import skills
from server.identity.app.skill_decide import handle_skill_decide
from server.identity.app.skill_save import handle_skill_save
from server.identity.domain.skill_format import NAMESPACE_TOKEN
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
BOB = principal("admin", subject="bob@example.com", service_account=False)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
NAMES = f"`{NAMESPACE_TOKEN}` in its text names `{NAMESPACE}`"
READ_ONLY = "may not write to it"


def _folder(name: str, body: str, beside: str = "# Reference\n") -> list[SkillFile]:
    text = f"---\nname: {name}\ndescription: How this team deploys.\n---\n\n{body}\n"
    return [SkillFile(path="SKILL.md", text=text), SkillFile(path="reference.md", text=beside)]


async def _publish(files: list[SkillFile]) -> str:
    with acting_as(ALICE):
        saved = await handle_skill_save(save_input(files))
    assert saved.written, saved
    with acting_as(BOB):
        await handle_skill_decide(
            SkillDecideInput(
                org=ORG,
                namespace=NAMESPACE,
                name=saved.name,
                decision="publish",
                revision=saved.revision,
                approved_sha256=saved.content_sha256,
            )
        )
    return saved.content_sha256


async def _get(auth: AuthInfo, name: str, **fields: object) -> SkillGetOutput:
    with acting_as(auth):
        return await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name=name, **fields)
        )


async def test_skill_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a reader without WRITER gets `writable=true`, when the sentence is
    absent for text that holds the token or present for text that does not, when a
    built-in or a missing skill answers a binding, or when the served bytes differ
    from the stored ones."""
    store: Skills = skill_store.install(monkeypatch)
    files = _folder("runbook", f"Save the tag with `memory.set` to {NAMESPACE_TOKEN}.")
    sha = await _publish(files)
    await _publish(_folder("in-a-file", "Read the file.", f"Write to {NAMESPACE_TOKEN}.\n"))
    await _publish(_folder("plain", "Roll back with the last tag."))

    reader = await _get(VIEWER, "runbook", include_files=True)
    assert reader.binding == SkillBinding(namespace=NAMESPACE, writable=False)
    assert NAMES in reader.notice and READ_ONLY in reader.notice
    # The reviewed bytes: the token is served as written, under the hash that was approved.
    stored = next(r for r in store.rows if r["name"] == "runbook" and r["act"] == "save")
    assert reader.content == stored["content"] == files[0].text
    assert NAMESPACE_TOKEN in reader.content and reader.content_sha256 == sha
    assert [(f.path, f.text) for f in reader.files] == [("reference.md", files[1].text)]

    writer = await _get(ALICE, "runbook")
    assert writer.binding == SkillBinding(namespace=NAMESPACE, writable=True)
    assert NAMES in writer.notice and READ_ONLY not in writer.notice
    assert writer.content == reader.content

    # The token in a file beside `SKILL.md` counts, whether or not the file's text is asked.
    beside = await _get(VIEWER, "in-a-file")
    assert NAMES in beside.notice and READ_ONLY in beside.notice
    assert [f.text for f in beside.files] == [""]

    plain = await _get(VIEWER, "plain")
    assert plain.binding == SkillBinding(namespace=NAMESPACE, writable=False)
    assert plain.notice == "Revision 1 is the published revision of this skill."

    # A draft a writer reads to review it says what the token names too.
    with acting_as(ALICE):
        draft = await handle_skill_save(save_input(_folder("plain", NAMESPACE_TOKEN), 1))
    unserved = await _get(ALICE, "plain", revision=draft.revision)
    assert "not reviewed" in unserved.notice and NAMES in unserved.notice
    assert unserved.binding.writable is True

    for unbound in (
        await _get(VIEWER, "no-such-skill"),
        await _get(VIEWER, "loom", kind="builtin"),
        await _get(ALICE, "loom-memory", kind="builtin"),
    ):
        assert unbound.binding == SkillBinding() == SkillBinding(namespace="", writable=False)
        assert NAMESPACE_TOKEN not in unbound.notice
