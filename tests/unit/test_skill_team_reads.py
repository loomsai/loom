"""skill.list and skill.get answer a namespace's skills to its writers.

A writer reads any revision that is not void by number. The text of a revision that is
not published never comes under `content` or `files`. These tests fail when a draft's
text is answered where a reader looks for a skill to follow, when a void or unsaved
revision is answered, when a filter or `total` disagrees with the rows, or when the
order is not team rows first.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.identity.api.models_skills import SkillGetInput, SkillGetOutput, SkillListInput
from server.identity.app import skills
from server.identity.app.skill_save import handle_skill_save
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
ROBOT = principal("writer", subject="sa:robot")
BUILTINS = ["loom", "loom-code", "loom-memory"]


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


async def _save(auth: AuthInfo, name: str, body: str, expected: int = 0, **fields: Any) -> str:
    with acting_as(auth):
        out = await handle_skill_save(save_input(folder(name, body), expected, **fields))
    assert out.written, out
    return out.content_sha256


async def _list(**fields: Any) -> dict[str, Any]:
    with acting_as(ALICE):
        out = await skills.handle_skill_list(SkillListInput(org=ORG, namespace=NAMESPACE, **fields))
    return out.model_dump()


async def _get(name: str, **fields: Any) -> SkillGetOutput:
    with acting_as(ALICE):
        return await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name=name, **fields)
        )


def _names(answer: dict[str, Any]) -> list[str]:
    return [s["name"] for s in answer["skills"]]


async def test_a_saved_draft_is_listed_with_its_open_draft(store: Skills) -> None:
    sha = await _save(ROBOT, "deploy-notes", "one", source_class="derived")
    [row] = (await _list(kind="team", state="all"))["skills"]
    assert row == {
        "namespace": NAMESPACE,
        "name": "deploy-notes",
        "kind": "team",
        "description": "How this team deploys.",
        "state": "unpublished",
        "published_revision": 0,
        "latest_revision": 1,
        "content_sha256": "",
        "listed": True,
        "open_draft": {
            "revision": 1,
            "content_sha256": sha,
            "author": "process:sa:robot",
            "source_class": "derived",
            "saved_at": store.rows[0]["at"],
        },
        "updated_at": store.rows[0]["at"],
    }


async def test_the_default_state_lists_published_skills_and_the_filters_follow_the_fold(
    store: Skills,
) -> None:
    await _save(ALICE, "draft-only", "one")
    served = await _save(ALICE, "served", "one")
    store.add("served", 2, "publish", 1, served, description="The served text.")
    stopped = await _save(ALICE, "stopped", "one")
    store.add("stopped", 2, "publish", 1, stopped)
    store.add("stopped", 3, "archive", 1, stopped)
    await _save(ALICE, "stopped", "two", 1)

    assert _names(await _list(kind="team")) == ["served"]
    assert _names(await _list(kind="team", state="unpublished")) == ["draft-only"]
    assert _names(await _list(kind="team", state="archived")) == ["stopped"]
    assert _names(await _list(kind="team", state="all")) == ["draft-only", "served", "stopped"]
    drafts = await _list(kind="team", state="all", open_draft_only=True)
    assert _names(drafts) == ["draft-only", "stopped"] and drafts["total"] == 2
    counted = await _list(kind="team", state="all", open_draft_only=True, count_only=True)
    assert (counted["skills"], counted["total"]) == ([], 2)

    [row] = (await _list(kind="team"))["skills"]
    # The served revision's values, from the deciding row.
    assert (row["state"], row["published_revision"], row["content_sha256"]) == (
        "published",
        1,
        served,
    )
    assert row["description"] == "The served text." and row["open_draft"] is None
    # A query matches the description the row answers, never an older revision's.
    assert _names(await _list(kind="team", state="all", query="SERVED TEXT")) == ["served"]
    assert (await _list(kind="team", query="How this team"))["total"] == 0


async def test_team_rows_come_first_in_the_fan_outs_order_and_built_ins_last(
    store: Skills,
) -> None:
    alice = principal(
        "writer",
        namespaces=(NAMESPACE, "zeta", "alpha", "readonly"),
        subject="alice@example.com",
        service_account=False,
    )
    store.others, store.skipped = ["zeta", "alpha"], ["cut-by-the-cap"]
    for namespace, name in [("alpha", "b"), ("zeta", "c"), (NAMESPACE, "z"), (NAMESPACE, "a")]:
        store.add(name, 1, "save", 1, "a" * 64, namespace=namespace)

    async def listing(**fields: Any) -> dict[str, Any]:
        with acting_as(alice):
            out = await skills.handle_skill_list(
                SkillListInput(org=ORG, namespace=NAMESPACE, state="all", **fields)
            )
        return out.model_dump()

    everything = await listing()
    assert [(s["namespace"], s["name"]) for s in everything["skills"]] == [
        (NAMESPACE, "a"),
        (NAMESPACE, "z"),
        ("zeta", "c"),
        ("alpha", "b"),
        *[("", name) for name in BUILTINS],
    ]
    [leg] = everything["coverage"]["legs"]
    assert (leg["leg"], leg["state"], leg["reason"], leg["namespaces"]) == (
        "skills",
        "partial",
        "fanout_limit",
        ["cut-by-the-cap"],
    )
    # Pages follow the same order and neither lose nor repeat a row.
    seen: list[tuple[str, str]] = []
    cursor = ""
    for _ in range(8):
        page = await listing(limit=2, cursor=cursor)
        seen += [(s["namespace"], s["name"]) for s in page["skills"]]
        assert page["total"] == 7
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == [(s["namespace"], s["name"]) for s in everything["skills"]]
    this = await listing(namespace_scope="this", kind="team")
    assert _names(this) == ["a", "z"]
    assert [(leg["leg"], leg["state"]) for leg in this["coverage"]["legs"]] == [
        ("skills", "searched")
    ]


async def test_a_fan_out_namespace_the_caller_only_reads_lists_no_row(store: Skills) -> None:
    store.others = ["elsewhere"]
    store.add("theirs", 1, "save", 1, "a" * 64, namespace="elsewhere")
    assert (await _list(kind="team", state="all"))["total"] == 0


async def test_a_draft_is_read_by_number_with_its_text_unserved(store: Skills) -> None:
    files = folder("deploy-notes", "one")
    source = {
        "repo": "https://example.test/team/skills",
        "path": "deploy-notes",
        "commit": "c0ffee",
    }
    sha = await _save(ALICE, "deploy-notes", "one", note="first", source=source)
    got = await _get("deploy-notes", revision=1, include_files=True)
    assert (got.found, got.namespace, got.name, got.kind) == (
        True,
        NAMESPACE,
        "deploy-notes",
        "team",
    )
    assert (got.revision, got.content_sha256) == (1, sha)
    assert (got.state, got.revision_state) == ("unpublished", "draft")
    # Nothing where a reader looks for a skill to follow.
    assert (got.content, got.files, got.frontmatter) == ("", [], {})
    assert got.unserved_content == files[0].text
    [beside] = got.unserved_files
    assert (beside.path, beside.text, beside.bytes) == (
        "reference.md",
        files[1].text,
        len(files[1].text.encode()),
    )
    assert "not reviewed" in got.notice
    assert got.description == "How this team deploys."
    assert (got.author, got.contributors) == ("human:alice@example.com", ["alice@example.com"])
    assert got.origin.source.model_dump() == source
    assert got.open_draft is not None and got.open_draft.revision == 1
    [named] = got.operations
    assert (named.name, named.kind, named.known, named.path, named.line) == (
        "memory.search",
        "op",
        True,
        "",
        0,
    )
    assert got.history == []
    # Without `include_files` a file answers its size and digest alone.
    assert [f.text for f in (await _get("deploy-notes", revision=1)).unserved_files] == [""]
    only = await _get("deploy-notes", revision=1, path="no-such-file.md")
    assert only.found and only.unserved_files == []


async def test_revision_zero_with_nothing_published_answers_the_skill_and_no_text(
    store: Skills,
) -> None:
    await _save(ALICE, "deploy-notes", "one")
    got = await _get("deploy-notes", include_files=True, history=True)
    assert (got.found, got.state, got.revision, got.revision_state) == (True, "unpublished", 0, "")
    assert (got.content, got.files, got.unserved_content, got.unserved_files) == ("", [], "", [])
    assert (got.description, got.notice, got.author, got.contributors) == ("", "", "", [])
    assert got.open_draft is not None and got.open_draft.revision == 1
    assert [(h.act, h.revision) for h in got.history] == [("save", 1)]


async def test_a_published_revision_is_answered_as_text_and_the_draft_over_it_is_not(
    store: Skills,
) -> None:
    files = folder("runbook", "one")
    served = await _save(ALICE, "runbook", "one")
    store.add("runbook", 2, "publish", 1, served, actor="human:bob@example.com", note="ok")
    draft = await _save(ALICE, "runbook", "two", 1)
    got = await _get("runbook", include_files=True, history=True)
    assert (got.revision, got.state, got.revision_state) == (1, "published", "published")
    assert got.content == files[0].text and got.unserved_content == ""
    assert [f.text for f in got.files] == [files[1].text] and got.unserved_files == []
    assert got.frontmatter == {"name": "runbook", "description": "How this team deploys."}
    assert "not reviewed" not in got.notice
    assert got.open_draft is not None
    assert (got.open_draft.revision, got.open_draft.content_sha256) == (2, draft)
    assert [(h.act, h.revision, h.actor, h.note) for h in got.history] == [
        ("save", 1, "human:alice@example.com", ""),
        ("publish", 1, "human:bob@example.com", "ok"),
        ("save", 2, "human:alice@example.com", ""),
    ]
    second = await _get("runbook", revision=2)
    assert (second.revision_state, second.content) == ("draft", "")
    assert second.unserved_content == folder("runbook", "two")[0].text


async def test_a_void_or_unsaved_revision_reads_as_a_missing_skill(store: Skills) -> None:
    first = await _save(ALICE, "deploy-notes", "one")
    await _save(ALICE, "deploy-notes", "two", 1)
    # Rows a later build writes: revision 1 is deleted, its save row not yet removed.
    store.add("deploy-notes", 3, "delete", 1, first, note="removed")
    missing = SkillGetOutput().model_dump_json()
    for fields in ({"revision": 1}, {"revision": 3}, {"revision": 1, "history": True}):
        assert (await _get("deploy-notes", **fields)).model_dump_json() == missing
    kept = await _get("deploy-notes", revision=2, history=True)
    assert kept.found and kept.revision == 2
    # The deleted revision's own rows are not answered; its delete row is the record.
    assert [(h.act, h.revision, h.note) for h in kept.history] == [
        ("save", 2, ""),
        ("delete", 1, "removed"),
    ]
    # Every revision void: the skill does not exist for a read or a listing.
    store.add("deploy-notes", 4, "delete", 2, "")
    assert (await _get("deploy-notes")).model_dump_json() == missing
    assert (await _list(kind="team", state="all"))["total"] == 0


async def test_a_revision_whose_text_the_table_does_not_hold_reads_as_missing(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _save(ALICE, "deploy-notes", "one")
    assert (await _get("deploy-notes", revision=1)).found is True

    async def no_body(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(skills.repo, "body", no_body)
    got = await _get("deploy-notes", revision=1)
    assert got.model_dump_json() == SkillGetOutput().model_dump_json()
