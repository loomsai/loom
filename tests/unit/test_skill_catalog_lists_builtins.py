"""skill.list catalogs the skills the server image holds.

The image holds three built-in skills: the agent guide and the two the MCP transport
serves. These tests list under a namespace that holds no skill, and fail when a listing
omits a built-in, when `kind="team"` answers a row, when `total` is not the number of
rows the query matches, or when a page boundary loses or repeats a row.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import pydantic
import pytest
import yaml

from server.core.errors import ValidationError
from server.core.paths import AGENT_GUIDE_DIR, SERVED_SKILLS_DIR
from server.identity.api.models_skills import SkillListInput
from server.identity.app import skills
from server.identity.domain import skill_catalog
from server.identity.domain.read_scope import honours_read_scope
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit import skill_store

BUILTINS = ["loom", "loom-code", "loom-memory"]
FOLDERS = {
    "loom": AGENT_GUIDE_DIR,
    "loom-code": SERVED_SKILLS_DIR / "loom-code",
    "loom-memory": SERVED_SKILLS_DIR / "loom-memory",
}
EMPTY = {
    "skills": [],
    "total": 0,
    "next_cursor": "",
    "namespaces_not_listed": [],
}


@pytest.fixture(autouse=True)
def _a_namespace_that_holds_no_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    skill_store.install(monkeypatch)


def _list(**fields: Any) -> dict[str, Any]:
    """The answer without its coverage, which names one `skills` leg searched in full."""
    out = asyncio.run(skills.handle_skill_list(SkillListInput(org="o", namespace="n", **fields)))
    assert out.coverage is not None and out.coverage.complete
    assert [(leg.leg, leg.state) for leg in out.coverage.legs] == [("skills", "searched")]
    return out.model_dump(exclude={"coverage"})


def _names(answer: dict[str, Any]) -> list[str]:
    return [s["name"] for s in answer["skills"]]


def _description(name: str) -> str:
    """The description as the file on disk states it, read without the catalog's loader."""
    front = (FOLDERS[name] / "SKILL.md").read_text(encoding="utf-8").split("\n---\n")[0]
    return str(yaml.safe_load(front.removeprefix("---\n"))["description"])


@pytest.mark.parametrize("kind", ["all", "builtin"])
def test_all_and_builtin_list_the_three_built_in_skills_by_name(kind: str) -> None:
    answer = _list(kind=kind)
    assert _names(answer) == BUILTINS
    assert answer["total"] == 3 and answer["next_cursor"] == ""
    for skill in answer["skills"]:
        # A built-in belongs to no namespace, whatever namespace the caller lists under.
        assert (skill["namespace"], skill["kind"]) == ("", "builtin")
        assert skill["description"] == _description(skill["name"])
        # A built-in is served as it is: published, with no revision and no draft.
        del skill["namespace"], skill["name"], skill["kind"], skill["description"]
        assert skill == {
            "state": "published",
            "published_revision": 0,
            "latest_revision": 0,
            "content_sha256": "",
            "listed": True,
            "open_draft": None,
            "updated_at": None,
        }


def test_the_default_kind_is_all() -> None:
    assert _list() == _list(kind="all")
    assert SkillListInput(org="o", namespace="n").limit == 50


def test_team_answers_no_row_for_a_namespace_that_holds_no_skill() -> None:
    assert _list(kind="team") == EMPTY
    assert _list(kind="team", query="loom") == EMPTY
    assert _list(kind="team", count_only=True) == EMPTY
    assert _list(kind="team", state="all", namespace_scope="this") == EMPTY


def test_a_built_in_is_published_and_never_a_draft() -> None:
    assert _names(_list(state="published")) == _names(_list(state="all")) == BUILTINS
    for fields in ({"state": "unpublished"}, {"state": "archived"}, {"open_draft_only": True}):
        assert _list(**fields) == EMPTY, fields


@pytest.mark.parametrize(
    "query",
    [
        "",
        "loom",
        "LOOM-C",
        "memory",
        "GREP",
        "Use before",
        "persist across sessions",
        "no such skill",
        "é",
        "ｌｏｏｍ",
    ],
)
def test_total_is_the_number_of_rows_the_query_matches(query: str) -> None:
    folded = query.casefold()
    expected = [n for n in BUILTINS if folded in n or folded in _description(n).casefold()]
    answer = _list(query=query)
    assert _names(answer) == expected
    assert answer["total"] == len(expected)
    assert _list(query=query, count_only=True) == {**EMPTY, "total": len(expected)}


def test_a_query_matches_a_name_or_a_description_in_any_case() -> None:
    assert _names(_list(query="LOOM-C")) == ["loom-code"]
    # Only this description holds the word.
    assert _names(_list(query="GREP")) == ["loom-code"]
    # A query in another script matches nothing: an empty list, never an error.
    assert _list(query="é") == EMPTY
    assert _list(query="ｌｏｏｍ") == EMPTY


def test_the_match_folds_case_beyond_ascii() -> None:
    assert skill_catalog.matches("STRASSE", "notes", "Die Straße entlang")
    assert skill_catalog.matches("école", "ÉCOLE-notes", "")
    assert not skill_catalog.matches("ecole", "école", "une école")
    assert skill_catalog.matches("", "any", "")


def test_count_only_answers_the_total_and_no_row() -> None:
    assert _list(count_only=True) == {**EMPTY, "total": 3}
    assert _list(count_only=True, limit=1) == {**EMPTY, "total": 3}


def test_pages_follow_the_cursor_without_a_gap_or_a_repeat() -> None:
    first = _list(limit=2)
    assert _names(first) == BUILTINS[:2] and first["total"] == 3 and first["next_cursor"]
    second = _list(limit=2, cursor=first["next_cursor"])
    assert _names(second) == BUILTINS[2:] and second["total"] == 3
    assert second["next_cursor"] == ""
    seen, cursor = [], ""
    for _ in BUILTINS:
        answer = _list(limit=1, cursor=cursor)
        seen += _names(answer)
        cursor = answer["next_cursor"]
    assert seen == BUILTINS and cursor == ""
    # A page that ends on the last row names no next page.
    assert _list(limit=3)["next_cursor"] == ""
    # The cursor keeps its place under a query: the rows before it stay out.
    filtered = _list(limit=1, query="loom-")
    assert _names(filtered) == ["loom-code"] and filtered["total"] == 2
    assert _names(_list(limit=1, query="loom-", cursor=filtered["next_cursor"])) == ["loom-memory"]


def test_a_cursor_the_op_did_not_issue_is_the_callers_error() -> None:
    other = base64.urlsafe_b64encode(b'["builtin","loom"]').decode()
    for cursor in ("not-a-cursor", "é", other, base64.urlsafe_b64encode(b"\xff").decode()):
        with pytest.raises(ValidationError, match="cursor is not one this op issued"):
            _list(cursor=cursor)
    # `count_only` reads no page, so it reads no cursor.
    assert _list(cursor="not-a-cursor", count_only=True)["total"] == 3


def test_the_request_bounds_keep_a_query_short_and_a_page_small() -> None:
    for fields in ({"query": "x" * 129}, {"limit": 0}, {"limit": 201}, {"kind": "plugin"}):
        with pytest.raises(pydantic.ValidationError):
            SkillListInput(org="o", namespace="n", **fields)  # type: ignore[arg-type]
    assert SkillListInput(org="o", namespace="n", query="x" * 128, limit=200).limit == 200


@pytest.mark.parametrize("name", ["skill.list", "skill.get"])
def test_both_ops_are_reads_gated_on_the_namespace(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert op.read_only and op.required_role == Role.VIEWER and not op.audit
    assert op.maturity == "experimental"
    # A built-in is read under the caller's namespace too: the transport runs its gate.
    assert not (op.skip_namespace_authz or op.deployment_scoped or op.row_scoped)
    # A token bounded below its namespace is refused at admission.
    assert not honours_read_scope(name)


def test_neither_op_is_on_an_mcp_roster() -> None:
    from server.operations.toolsets import hidden_from_mcp, op_toolsets

    for name in ("skill.list", "skill.get"):
        assert op_toolsets(name) == []
        assert not hidden_from_mcp(name, code_upload_tools=False)
