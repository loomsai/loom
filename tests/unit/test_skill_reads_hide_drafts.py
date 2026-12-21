"""A draft of a namespace's skill is answered only to a caller who may write to the
namespace.

A draft, its count and its existence are its writers' to read. These tests fail when a
reader below WRITER gets the row of a skill with nothing published, a count of one, a
draft's description through `query`, or a `found=true` for a revision that was never
published, from any field of `skill.list` or `skill.get`; and when a caller with no
role on the namespace gets anything of it at all.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.identity.api.models_skills import SkillGetInput, SkillGetOutput, SkillListInput
from server.identity.app import skills
from server.identity.app.skill_save import handle_skill_save
from server.settings import settings
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
# A writer of another namespace, who holds no role on this one.
OUTSIDER = principal("writer", namespaces=("elsewhere",), subject="oscar@example.com")
BELOW_WRITER = [VIEWER, OUTSIDER]
IDS = ["a viewer of the namespace", "a writer of another namespace"]


@pytest.fixture()
async def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    """One skill with a draft alone, and one published and drafted again."""
    store = skill_store.install(monkeypatch)
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder("deploy-notes", "canary-draft-text")))
        served = await handle_skill_save(save_input(folder("runbook", "canary-served-text")))
    store.add("runbook", 2, "publish", 1, served.content_sha256, description="canary-served")
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder("runbook", "canary-next-draft"), 1))
    return store


async def _list(auth: AuthInfo | None, **fields: Any) -> dict[str, Any]:
    with acting_as(auth):
        out = await skills.handle_skill_list(SkillListInput(org=ORG, namespace=NAMESPACE, **fields))
    assert out.coverage is not None
    assert [(leg.leg, leg.state) for leg in out.coverage.legs] == [("skills", "searched")]
    return out.model_dump(exclude={"coverage"})


async def _get(auth: AuthInfo | None, **fields: Any) -> SkillGetOutput:
    with acting_as(auth):
        return await skills.handle_skill_get(SkillGetInput(org=ORG, namespace=NAMESPACE, **fields))


# Each listing with how many of the namespace's skills a viewer may see in it: the
# published one, by its served description, and never a draft's.
LISTS: list[tuple[dict[str, Any], int]] = [
    ({"kind": "team"}, 1),
    ({"kind": "team", "state": "all"}, 1),
    ({"kind": "team", "state": "unpublished"}, 0),
    ({"kind": "team", "state": "all", "open_draft_only": True}, 0),
    # Every saved description holds "deploys"; the served row's does not.
    ({"kind": "team", "state": "all", "query": "deploys"}, 0),
    ({"kind": "team", "state": "all", "query": "canary-served"}, 1),
    ({"kind": "team", "state": "all", "namespace_scope": "this"}, 1),
    ({"kind": "team", "state": "all", "count_only": True}, 1),
    ({"kind": "team", "state": "all", "open_draft_only": True, "count_only": True}, 0),
]
LIST_IDS = [str(sorted(fields.items())) for fields, _ in LISTS]


@pytest.mark.parametrize(("fields", "_seen"), LISTS, ids=LIST_IDS)
async def test_a_caller_with_no_role_lists_no_team_row_and_no_count(
    store: Skills, fields: dict[str, Any], _seen: int
) -> None:
    answer = await _list(OUTSIDER, **fields)
    assert answer == {
        "skills": [],
        "total": 0,
        "next_cursor": "",
        "namespaces_not_listed": [],
    }


@pytest.mark.parametrize(("fields", "seen"), LISTS, ids=LIST_IDS)
async def test_a_viewer_lists_the_published_revision_and_no_draft(
    store: Skills, fields: dict[str, Any], seen: int
) -> None:
    answer = await _list(VIEWER, **fields)
    assert answer["total"] == seen
    rows = [] if fields.get("count_only") else answer["skills"]
    assert [s["name"] for s in rows] == ["runbook"] * (seen if rows else 0)
    for row in rows:
        # The served revision alone: no later number and no open draft.
        assert (row["published_revision"], row["latest_revision"]) == (1, 1)
        assert (row["open_draft"], row["description"]) == (None, "canary-served")
    # The same listing answers the namespace's writer a row, so there was one to hide
    # wherever the viewer is answered none.
    assert (await _list(ALICE, **fields))["total"] >= max(seen, 1)


async def test_a_caller_below_writer_lists_the_built_in_skills_and_what_is_published(
    store: Skills,
) -> None:
    builtins = [("builtin", "loom"), ("builtin", "loom-code"), ("builtin", "loom-memory")]
    outsider = await _list(OUTSIDER, state="all")
    assert [(s["kind"], s["name"]) for s in outsider["skills"]] == builtins
    viewer = await _list(VIEWER, state="all")
    assert [(s["kind"], s["name"]) for s in viewer["skills"]] == [("team", "runbook"), *builtins]
    assert (outsider["total"], viewer["total"]) == (3, 4)


# Reads no caller below WRITER is answered: a skill with a draft alone, a draft of a
# published skill, the history, and a name nobody saved.
GETS: list[dict[str, Any]] = [
    {"name": "deploy-notes"},
    {"name": "deploy-notes", "revision": 1},
    {"name": "deploy-notes", "revision": 1, "include_files": True},
    {"name": "deploy-notes", "history": True},
    {"name": "deploy-notes", "path": "reference.md"},
    {"name": "runbook", "revision": 2},
    {"name": "runbook", "history": True},
    {"name": "runbook", "revision": 1, "history": True},
    {"name": "no-such-skill"},
]
# The published revision, which a viewer of the namespace reads and nobody outside it.
PUBLISHED_GETS: list[dict[str, Any]] = [{"name": "runbook"}, {"name": "runbook", "revision": 1}]


@pytest.mark.parametrize("auth", BELOW_WRITER, ids=IDS)
@pytest.mark.parametrize("fields", GETS, ids=[str(sorted(f.items())) for f in GETS])
async def test_a_caller_below_writer_reads_the_one_missing_body(
    store: Skills, auth: AuthInfo, fields: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "build_commit", "abc1234")
    answer = await _get(auth, **fields)
    assert answer.model_dump_json() == SkillGetOutput().model_dump_json()
    assert "canary" not in answer.model_dump_json()
    # The namespace's writer is answered, so there was something to hide.
    assert (await _get(ALICE, **fields)).found is (fields["name"] != "no-such-skill")


@pytest.mark.parametrize("fields", PUBLISHED_GETS, ids=["the served one", "by its number"])
async def test_a_caller_with_no_role_reads_no_published_revision(
    store: Skills, fields: dict[str, Any]
) -> None:
    answer = await _get(OUTSIDER, **fields)
    assert answer.model_dump_json() == SkillGetOutput().model_dump_json()
    viewer = await _get(VIEWER, **fields)
    assert viewer.found and "canary-served-text" in viewer.content
    # A viewer is told of no draft: the next revision is not named on any field.
    assert viewer.open_draft is None and viewer.history == []
    assert "canary-next-draft" not in viewer.model_dump_json()


async def test_with_sign_in_required_and_no_principal_nothing_is_read(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    assert (await _list(None, kind="team", state="all"))["total"] == 0
    assert (await _get(None, name="deploy-notes")).found is False
    assert (await _get(None, name="runbook")).found is False
