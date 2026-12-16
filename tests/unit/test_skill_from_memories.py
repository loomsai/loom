"""`skill.check` with `from_memories`: the template and the handler.

These tests fail when the template drifts from the text below, when the built text
does not pass the package check, when the evidence names a key or another row's id,
when a memory the caller cannot read answers another note than one that does not
exist, when a row labelled `high`, filed under a user or past its expiry reaches a
draft, when a name the YAML parser cannot load raises, when one refused memory still
builds a draft, when a namespace is read twice or one the caller cannot read is read
at all, or when an answer that carries no draft records an exposure.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.paths import REPO_ROOT
from server.identity.api.models_skills import SkillCheckInput, SkillCheckOutput
from server.identity.app import skill_from_memories
from server.identity.app.skills import handle_skill_check
from server.identity.domain import skill_format
from server.identity.domain.skill_from_memories import render
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal
from tests.unit.skill_store import Skills

READER = principal("viewer", org="dev", namespaces=("team", "ops"), subject="reader@example.com")
NAME = "deploy-rules"
# A colon: a bare description would not load as YAML.
DESCRIPTION = "Deploys: what to check before and after"
MEMORIES: list[tuple[str, Any]] = [
    ("deploy/procedure", "1. Freeze the queue.\n2. Tag the build.\n3. Watch the canary.\n"),
    ("rule/no-friday-deploys", "No deploy starts after noon on a Friday."),
    (
        "rule/rollback",
        {
            "steps": ["stop the rollout", "restore the last tag"],
            "max_minutes": 15,
            "page_owner": True,
            "ticket": None,
        },
    ),
]
TEXT = """---
name: deploy-rules
description: "Deploys: what to check before and after"
---

## deploy/procedure

1. Freeze the queue.
2. Tag the build.
3. Watch the canary.

## rule/no-friday-deploys

No deploy starts after noon on a Friday.

## rule/rollback

```json
{
  "steps": [
    "stop the rollout",
    "restore the last tag"
  ],
  "max_minutes": 15,
  "page_owner": true,
  "ticket": null
}
```
"""


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


def _ask(*pairs: str, **fields: Any) -> SkillCheckInput:
    refs = [dict(zip(("namespace", "key"), pair.split("/", 1), strict=True)) for pair in pairs]
    body = {"name": NAME, "description": DESCRIPTION, **fields}
    return SkillCheckInput(org="dev", namespace="team", files=[], from_memories=refs, **body)


async def _check(*pairs: str, **fields: Any) -> SkillCheckOutput:
    with acting_as(READER):
        return await handle_skill_check(_ask(*pairs, **fields))


def _three(store: Skills) -> list[str]:
    return [store.remember("team", key, value) for key, value in MEMORIES]


def test_from_memory_builds_the_expected_text() -> None:
    assert render(NAME, DESCRIPTION, MEMORIES) == TEXT


def test_a_value_that_is_no_string_is_a_fenced_json_block() -> None:
    """Keys keep their stored order and a character outside ASCII is written as it is."""
    text = render("n", "d", [("k", {"b": "é", "a": [1]})])
    assert text.endswith('## k\n\n```json\n{\n  "b": "é",\n  "a": [\n    1\n  ]\n}\n```\n')


def test_an_empty_value_and_an_empty_label_write_the_bare_line() -> None:
    assert render("", "", [("a", ""), ("b", "x  \n\n")]) == (
        "---\nname:\ndescription:\n---\n\n## a\n\n## b\n\nx\n"
    )


async def test_the_built_text_passes_the_package_check(store: Skills) -> None:
    ids = _three(store)
    answer = await _check(*(f"team/{key}" for key, _ in MEMORIES))
    assert (answer.ok, answer.refusals) == (True, [])
    assert answer.draft == TEXT
    assert (answer.name, answer.description) == (NAME, DESCRIPTION)
    assert answer.content_sha256 == skill_format.content_sha256([("SKILL.md", TEXT)])
    # One entry a memory, by the id of the row read, in the order named.
    assert [e.model_dump() for e in answer.evidence] == [
        {"kind": "memory", "namespace": "team", "id": id} for id in ids
    ]
    # One read of the namespace, and the exposure of what the answer carried.
    assert store.keys_asked == [("team", [key for key, _ in MEMORIES])]
    assert store.exposed == [("team", [key for key, _ in MEMORIES])]
    assert store.rows == []


async def test_a_key_is_everything_after_the_namespace(store: Skills) -> None:
    store.remember("team", "service/billing/limits", "Cap at ten.")
    answer = await _check("team/service/billing/limits")
    assert "## service/billing/limits\n\nCap at ten.\n" in answer.draft


async def test_an_unreadable_and_a_missing_memory_answer_the_same_note(store: Skills) -> None:
    """`private` holds the key and the caller cannot read it; `team` does not hold it."""
    store.remember("private", "plan", "Not this caller's.")
    store.remember("team", "kept", "Readable.")
    answer = await _check("team/kept", "private/plan", "team/plan")
    assert (answer.ok, answer.draft, answer.evidence) == (False, "", [])
    assert [(n.code, n.message) for n in answer.refusals] == [
        ("memory_not_found", "no memory private/plan that this token reads"),
        ("memory_not_found", "no memory team/plan that this token reads"),
    ]
    # The namespace the caller cannot read was not read, and nothing was exposed.
    assert [namespace for namespace, _ in store.keys_asked] == ["team"]
    assert store.exposed == []


@pytest.mark.parametrize(
    ("row", "code", "said"),
    [
        ({"sensitivity": "high"}, "memory_sensitivity_high", "is labelled high"),
        ({"user_id": "u-17"}, "memory_filed_under_user", "is filed under a user"),
    ],
)
async def test_a_high_row_and_a_users_row_fill_no_draft(
    store: Skills, row: dict[str, str], code: str, said: str
) -> None:
    store.remember("team", "kept", "Readable.")
    store.remember("team", "held", "Not for a skill.", **row)
    answer = await _check("team/kept", "team/held")
    assert (answer.ok, answer.draft, answer.evidence) == (False, "", [])
    ((note,),) = (answer.refusals,)
    assert note.code == code and note.message.startswith(f"team/held {said}")
    assert "Not for a skill" not in answer.model_dump_json()
    assert store.exposed == []


async def test_a_memory_past_its_expiry_answers_as_a_missing_one(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`memory.get` reads an expired row as gone. Fails if a draft copies one that the
    expiry sweep has not removed yet."""
    now = datetime(2030, 1, 1, 12)
    monkeypatch.setattr(skill_from_memories, "naive_utc_now", lambda: now)
    store.remember("team", "kept", "Readable.", expires_at=now + timedelta(seconds=1))
    store.remember("team", "lapsed", "Past its window.", expires_at=now)
    answer = await _check("team/kept", "team/lapsed")
    assert (answer.ok, answer.draft, answer.evidence) == (False, "", [])
    assert [(n.code, n.message) for n in answer.refusals] == [
        ("memory_not_found", "no memory team/lapsed that this token reads"),
    ]
    assert store.exposed == []
    # A row inside its window fills a draft.
    assert (await _check("team/kept")).draft.endswith("## kept\n\nReadable.\n")


async def test_memories_of_two_namespaces_are_one_read_each(store: Skills) -> None:
    store.remember("team", "a", "A.")
    store.remember("ops", "b", "B.")
    store.remember("team", "c", "C.")
    answer = await _check("team/a", "ops/b", "team/c")
    assert answer.draft.index("## a") < answer.draft.index("## b") < answer.draft.index("## c")
    assert [e.namespace for e in answer.evidence] == ["team", "ops", "team"]
    assert store.keys_asked == [("team", ["a", "c"]), ("ops", ["b"])]
    assert store.scopes_asked == ["team", "ops"]


@pytest.mark.parametrize("name", ["yes", "on", "null", "1"])
async def test_a_name_yaml_reads_as_no_string_is_the_skills_name(store: Skills, name: str) -> None:
    """Each is a name the package rules accept. Fails if the frontmatter loads it as a
    flag, a null or a number, which the rules refuse."""
    store.remember("team", "a", "A.")
    answer = await _check("team/a", name=name)
    assert (answer.ok, answer.name) == (True, name)
    assert answer.draft.startswith(f'---\nname: "{name}"\n')


async def test_a_name_with_a_comment_mark_names_no_other_skill(store: Skills) -> None:
    """Fails if the text after ` #` is read as a comment and the draft is checked as the
    skill `deploy`."""
    store.remember("team", "a", "A.")
    answer = await _check("team/a", name="deploy #rules")
    assert (answer.ok, answer.name) == (False, "")
    assert [n.code for n in answer.refusals] == ["name_invalid"]


async def test_a_name_of_nested_brackets_is_answered_with_its_refusal(store: Skills) -> None:
    """The YAML parser raises `RecursionError` on the plain line. Fails if that leaves
    the op in place of a report."""
    name = "[" * 512
    assert render(name, "d", []).startswith('---\nname: "[[[')
    store.remember("team", "a", "A.")
    answer = await _check("team/a", name=name)
    assert (answer.ok, answer.name) == (False, "")
    assert [n.code for n in answer.refusals] == ["name_invalid"]


async def test_a_draft_named_as_a_builtin_skill_carries_that_finding(store: Skills) -> None:
    """Fails when a built text skips a finding the check makes on a folder's text."""
    store.remember("team", "rule/one", "Tag the build.")
    answer = await _check("team/rule/one", name="loom-memory")
    assert answer.ok and answer.draft.startswith("---\nname: loom-memory\n")
    assert [n.code for n in answer.findings if n.code.startswith("builtin_")] == ["builtin_name"]


def test_the_save_input_keeps_its_evidence_type_in_the_rust_sdk() -> None:
    """The Rust generator writes one struct for a model a request sends and another for
    the same model in an answer, and qualifies the second name. Fails if the answer of
    `skill.check` shares the model of `evidence` on `skill.save`, which renames the type
    a caller of the save builds."""
    generated = (REPO_ROOT / "sdk/rust/src/wire_models.rs").read_text(encoding="utf-8")
    assert "pub fn evidence(mut self, evidence: Vec<SkillEvidence>) -> Self {" in generated
    assert "SkillSaveInputSkillEvidence" not in generated


async def test_a_text_the_package_rules_refuse_is_answered_with_its_refusal(store: Skills) -> None:
    """The caller reads the text a refusal names a line of."""
    store.remember("team", "a", "A.")
    answer = await _check("team/a", name="Not A Name")
    assert not answer.ok and [n.code for n in answer.refusals] == ["name_invalid"]
    assert answer.draft.startswith("---\nname: Not A Name\n")


async def test_a_text_over_the_size_of_a_file_is_not_answered(store: Skills) -> None:
    store.remember("team", "a", "x" * (skill_format.FILE_BYTES_MAX + 1))
    answer = await _check("team/a")
    assert "file_too_large" in [n.code for n in answer.refusals]
    assert (answer.draft, answer.evidence, store.exposed) == ("", [], [])


async def test_a_failed_read_raises(store: Skills) -> None:
    store.remember("team", "a", "A.")
    store.keys_fail = True
    with pytest.raises(RuntimeError, match="the memory read failed"):
        await _check("team/a")


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"files": [{"path": "SKILL.md", "text": "x"}]}, "files or from_memories, not both"),
        ({"from_memories": [{"namespace": "team", "key": "a"}] * 2}, "names a memory twice"),
        ({"from_memories": [], "name": "n"}, "go with from_memories"),
        ({"from_memories": [{"namespace": "team", "key": f"k{n}"} for n in range(51)]}, "50"),
    ],
)
def test_a_request_that_mixes_the_two_forms_is_refused(fields: dict[str, Any], said: str) -> None:
    body: dict[str, Any] = {"org": "dev", "namespace": "team", "files": []}
    body["from_memories"] = [{"namespace": "team", "key": "a"}]
    with pytest.raises(ValidationError, match=said):
        SkillCheckInput(**{**body, **fields})
