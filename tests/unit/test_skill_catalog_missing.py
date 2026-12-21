"""A skill.get that finds nothing answers one body, whatever was asked.

An unknown built-in name, and a `kind="team"` read of a name the namespace does not
hold, answer `found=false` with every other field empty. The body echoes no argument
and carries no fact of the server, so a reader learns nothing from it. These tests fail
when any such read answers anything else.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.identity.api.models_skills import SkillGetInput, SkillGetOutput
from server.identity.app import skills
from server.settings import settings
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal

# A writer of the namespace: the caller a team read answers.
WRITER = principal("writer", org="o", namespaces=("n",))

MISSING = {
    "found": False,
    "namespace": "",
    "name": "",
    "kind": "",
    "description": "",
    "listing_line": "",
    "frontmatter": {},
    "notice": "",
    "binding": {"namespace": "", "writable": False},
    "content": "",
    "files": [],
    "origin": {"source": {"repo": "", "path": "", "commit": ""}},
    "build_commit": "",
    "revision": 0,
    "content_sha256": "",
    "state": "",
    "revision_state": "",
    "unserved_content": "",
    "unserved_files": [],
    "author": "",
    "approved_by": "",
    "published_at": None,
    "contributors": [],
    "open_draft": None,
    "operations": [],
    "history": [],
    # Filled for a draft alone; a missing skill waits for nobody, and nobody publishes it.
    "no_publisher": "",
    "self_publish": False,
    # A forked revision's provenance; a missing skill is no fork.
    "forked": False,
    "forked_from": None,
    # Filled by a read that asks for evidence alone; a missing skill names none.
    "evidence_count": 0,
    "evidence": [],
    "evidence_withheld": False,
    # Filled by a read at a record time alone.
    "recorded_at": None,
    "since": "",
    "superseded_at": None,
    "coverage": None,
}

READS: list[dict[str, Any]] = [
    # An unknown built-in name.
    {"name": "no-such-skill", "kind": "builtin"},
    {"name": "", "kind": "builtin"},
    {"name": "LOOM", "kind": "builtin"},
    {"name": "loom/reference.md", "kind": "builtin"},
    # A skill the repository tracks and the image does not hold.
    {"name": "loom-status", "kind": "builtin", "include_files": True},
    {"name": "no-such-skill", "kind": "builtin", "path": "reference.md"},
    # A team read of a name the namespace does not hold, a built-in's included.
    {"name": "loom", "kind": "team"},
    {"name": "loom-memory", "kind": "team", "include_files": True},
    {"name": "loom-code", "kind": "team", "path": "reference.md"},
    {"name": "deploy-notes", "kind": "team"},
    {"name": "deploy-notes", "kind": "team", "revision": 3, "history": True},
    # The default kind is `team`.
    {"name": "loom"},
]


@pytest.fixture(autouse=True)
def _a_build_with_a_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    # A found skill carries the commit, so an empty one below is the missing body's own.
    monkeypatch.setattr(settings, "build_commit", "abc1234")
    # The namespace holds one skill, under another name than any read below asks for.
    skill_store.install(monkeypatch).add("held", 1, "save", 1, "a" * 64, org="o", namespace="n")


def _get(**fields: Any) -> SkillGetOutput:
    async def read() -> SkillGetOutput:
        with acting_as(WRITER):
            return await skills.handle_skill_get(SkillGetInput(org="o", namespace="n", **fields))

    return asyncio.run(read())


@pytest.mark.parametrize("fields", READS, ids=[str(sorted(r.items())) for r in READS])
def test_a_read_that_finds_nothing_answers_the_one_empty_body(fields: dict[str, Any]) -> None:
    assert _get(**fields).model_dump() == MISSING


def test_every_missing_answer_is_the_same_bytes() -> None:
    assert {_get(**fields).model_dump_json() for fields in READS} == {
        SkillGetOutput().model_dump_json()
    }
    assert set(MISSING) == set(SkillGetOutput.model_fields)


def test_the_skill_the_namespace_holds_is_found_so_the_missing_reads_had_one_to_miss() -> None:
    assert _get(name="held").found is True


def test_the_default_kind_is_team_so_a_name_alone_never_reads_a_built_in() -> None:
    assert SkillGetInput(org="o", namespace="n", name="loom").kind == "team"
    assert _get(name="loom", kind="builtin").found is True
    assert _get(name="loom").found is False
