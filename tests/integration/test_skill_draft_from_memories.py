"""`skill.check` with `from_memories` against a running server: the server builds a
draft's `SKILL.md` from memories its caller names, and writes nothing.

These tests fail when the text is not built from the stored values, when the evidence
names another row than the one read, when a save of the answer is not a draft that
cites those rows, when the render stores a skill row, when a memory in a namespace the
caller cannot read answers another note than a memory that does not exist, when a row
labelled `high` or filed under a user reaches a draft, when a memory past its expiry
fills a draft, when a token narrowed to one user builds a draft, or when the values an
answer carried leave no exposure row.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from tests.integration._consolidation import AGENT, Call, caller
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

PROCEDURE = "1. Freeze the queue.\n2. Tag the build.\n3. Watch the canary.\n"
FRIDAY = "No deploy starts after noon on a Friday."
ROLLBACK = {"steps": ["stop the rollout", "restore the last tag"], "max_minutes": 15}
DESCRIPTION = "Deploys: what to check before and after"
TEXT = f"""---
name: {{name}}
description: "{DESCRIPTION}"
---

## deploy/procedure

1. Freeze the queue.
2. Tag the build.
3. Watch the canary.

## rule/no-friday-deploys

{FRIDAY}

## rule/rollback

```json
{{{{
  "steps": [
    "stop the rollout",
    "restore the last tag"
  ],
  "max_minutes": 15
}}}}
```
"""


@dataclass
class _Bench:
    """One org: the namespace that holds the skill, the namespace that holds the
    memories, and a namespace the author cannot read."""

    org: str
    home: str
    cited: str
    private: str
    author: Call
    owner: Call
    token: Any
    name: str

    async def ok(self, call: Call, op: str, **body: Any) -> dict[str, Any]:
        r = await call(op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def memory(self, key: str, value: Any, *, namespace: str = "", **fields: Any) -> str:
        """A memory written by the org's owner; its id."""
        body = {"namespace": namespace or self.cited, "agent": AGENT, "memory_key": key}
        body |= {"memory_type": "semantic", "value": value, **fields}
        return str((await self.ok(self.owner, "memory.set", **body))["memory_id"])

    async def draft(self, call: Call, *pairs: tuple[str, str], **fields: Any) -> dict[str, Any]:
        refs = [{"namespace": namespace, "key": key} for namespace, key in pairs]
        body = {"namespace": self.home, "files": [], "from_memories": refs, "name": self.name}
        return await self.ok(call, "skill.check", **{**body, "description": DESCRIPTION, **fields})

    def skill_rows(self, ch_client: Any) -> int:
        found = ch_client.query(
            "SELECT count() FROM loom.skills WHERE org = {org:String}",
            parameters={"org": self.org},
        )
        return int(found.result_rows[0][0])

    def exposed(self, ch_client: Any) -> list[tuple[str, list[str]]]:
        """The namespace and keys of each exposure row `skill.check` left in the org."""
        found = ch_client.query(
            "SELECT namespace, returned_keys FROM loom.memory_exposures "
            "WHERE org = {org:String} AND operation = 'skill.check' ORDER BY namespace",
            parameters={"org": self.org},
        )
        return [(str(namespace), list(keys)) for namespace, keys in found.result_rows]


@pytest.fixture
def bench(control_plane_url: str) -> _Bench:
    from server.auth.jwt import mint_token

    org, tag = unique_org("skill-from-memories"), uuid.uuid4().hex[:8]
    home, cited, private = f"skills-{tag}", f"journal-{tag}", f"private-{tag}"

    def token(subject: str, namespaces: list[str], roles: list[str], **claims: Any) -> Call:
        minted = mint_token(
            subject=subject, org=org, namespaces=namespaces, roles=roles, ttl_seconds=900, **claims
        )
        return caller(control_plane_url, minted, org)

    return _Bench(
        org=org,
        home=home,
        cited=cited,
        private=private,
        author=token("sa:skill-author", [home, cited], ["writer"]),
        owner=token("sa:owner", [home, cited, private], ["writer"]),
        token=token,
        name=f"deploy-rules-{tag}",
    )


async def test_a_procedure_and_two_rules_become_a_draft_that_cites_them(
    bench: _Bench, ch_client: Any
) -> None:
    """Fails if the text differs from the stored values under the template, if the
    evidence is not the ids of the rows read in the order named, if the render stores a
    skill row, or if a save of the answer is not a draft with that evidence."""
    values = {
        "deploy/procedure": PROCEDURE,
        "rule/no-friday-deploys": FRIDAY,
        "rule/rollback": ROLLBACK,
    }
    ids = [await bench.memory(key, value) for key, value in values.items()]
    # A sentinel write has landed in the namespace before the render is asked.
    await bench.memory("unrelated", "Not named by the draft.")

    answer = await bench.draft(bench.author, *((bench.cited, key) for key in values))
    assert answer["ok"] is True and answer["refusals"] == []
    assert answer["draft"] == TEXT.format(name=bench.name)
    assert answer["evidence"] == [
        {"kind": "memory", "namespace": bench.cited, "id": id} for id in ids
    ]
    assert (answer["name"], answer["description"]) == (bench.name, DESCRIPTION)
    assert bench.skill_rows(ch_client) == 0

    async def exposure() -> list[tuple[str, list[str]]]:
        return bench.exposed(ch_client)

    assert await eventually(exposure, description="the render's exposure row") == [
        (bench.cited, list(values))
    ]

    saved = await bench.ok(
        bench.author,
        "skill.save",
        namespace=bench.home,
        files=[{"path": "SKILL.md", "text": answer["draft"]}],
        evidence=answer["evidence"],
        source_class="derived",
    )
    assert (saved["written"], saved["revision"], saved["revision_state"]) == (True, 1, "draft")
    assert saved["content_sha256"] == answer["content_sha256"]
    got = await bench.ok(
        bench.author,
        "skill.get",
        namespace=bench.home,
        name=bench.name,
        revision=1,
        include_evidence=True,
    )
    assert got["unserved_content"] == answer["draft"]
    assert [(e["id"], e["available"]) for e in got["evidence"]] == [(id, True) for id in ids]
    stored = ch_client.query(
        "SELECT source_class FROM loom.skills WHERE org = {org:String} AND name = {name:String}",
        parameters={"org": bench.org, "name": bench.name},
    )
    assert stored.result_rows == [("derived",)]


async def test_an_unreadable_and_a_missing_memory_answer_the_same_note(
    bench: _Bench, ch_client: Any
) -> None:
    """`private` holds `plan`, and the author has no role on it. Fails if the two notes
    differ in code or wording beyond the pair the caller sent, if the answer is a 403,
    or if one readable memory still builds a draft."""
    await bench.memory("plan", "Not the author's to read.", namespace=bench.private)
    await bench.memory("kept", "Readable.")
    asked = [(bench.cited, "kept"), (bench.private, "plan"), (bench.cited, "plan")]
    answer = await bench.draft(bench.author, *asked)
    assert (answer["ok"], answer["draft"], answer["evidence"]) == (False, "", [])
    assert [(n["code"], n["message"]) for n in answer["refusals"]] == [
        ("memory_not_found", f"no memory {bench.private}/plan that this token reads"),
        ("memory_not_found", f"no memory {bench.cited}/plan that this token reads"),
    ]
    assert "Not the author's" not in str(answer)
    # The owner reads both namespaces: the same call builds from the row.
    built = await bench.draft(bench.owner, (bench.cited, "kept"), (bench.private, "plan"))
    assert "## plan\n\nNot the author's to read.\n" in built["draft"]
    assert bench.skill_rows(ch_client) == 0


async def test_a_high_row_and_a_users_row_fill_no_draft(bench: _Bench) -> None:
    """Fails if a value labelled `high` or filed under a user is copied into a draft,
    or if the refusal carries the value."""
    await bench.memory("kept", "Readable.")
    await bench.memory("held", "The door code is 4417.", sensitivity="high")
    await bench.memory("mine", "Prefers the night shift.", user_id="u-17")
    answer = await bench.draft(
        bench.author, (bench.cited, "kept"), (bench.cited, "held"), (bench.cited, "mine")
    )
    assert (answer["ok"], answer["draft"], answer["evidence"]) == (False, "", [])
    assert [n["code"] for n in answer["refusals"]] == [
        "memory_sensitivity_high",
        "memory_filed_under_user",
    ]
    high, users = (n["message"] for n in answer["refusals"])
    assert high == f"{bench.cited}/held is labelled high: a skill draft does not copy it"
    assert users.startswith(f"{bench.cited}/mine is filed under a user: ")
    assert "4417" not in str(answer) and "night shift" not in str(answer)


async def test_a_memory_past_its_expiry_fills_no_draft(bench: _Bench) -> None:
    """`memory.get` reads a row past its expiry as gone, also before the expiry sweep
    removes it. Fails if a draft copies such a row, or if its refusal differs from a
    missing memory's."""
    await bench.memory("kept", "Readable.")
    await bench.memory("lapsed", "Valid for one second.", ttl_seconds=1)
    asked = [(bench.cited, "kept"), (bench.cited, "lapsed")]

    async def refused() -> dict[str, Any] | None:
        answer = await bench.draft(bench.author, *asked)
        return answer if answer["refusals"] else None

    answer = await eventually(refused, description="the memory's expiry")
    assert (answer["ok"], answer["draft"], answer["evidence"]) == (False, "", [])
    assert [(n["code"], n["message"]) for n in answer["refusals"]] == [
        ("memory_not_found", f"no memory {bench.cited}/lapsed that this token reads"),
    ]
    assert "Valid for one second" not in str(answer)


async def test_a_token_narrowed_to_a_user_builds_no_draft(bench: _Bench) -> None:
    """The token reads the rows of `u-17` alone, and `skill.check` serves no narrowed
    token. Fails if the call builds from the namespace's shared row, from another
    user's or from its own."""
    await bench.memory("shared", "For every reader.")
    await bench.memory("theirs", "Another user's.", user_id="u-99")
    await bench.memory("mine", "Prefers the night shift.", user_id="u-17")
    narrowed = bench.token(
        "sa:narrowed",
        [bench.home, bench.cited],
        ["viewer"],
        read_scope="own_user",
        read_user_id="u-17",
    )
    refs = [{"namespace": bench.cited, "key": key} for key in ("shared", "theirs", "mine")]
    body = {"namespace": bench.home, "files": [], "from_memories": refs}
    r = await narrowed("skill.check", {**body, "name": bench.name, "description": DESCRIPTION})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    for value in ("For every reader", "Another user's", "night shift"):
        assert value not in r.text


async def test_a_request_with_files_and_memories_is_a_422(bench: _Bench) -> None:
    body = {"namespace": bench.home, "name": bench.name, "description": DESCRIPTION}
    body |= {"from_memories": [{"namespace": bench.cited, "key": "kept"}]}
    r = await bench.author("skill.check", {**body, "files": [{"path": "SKILL.md", "text": "x"}]})
    assert r.status_code == 422, r.text
