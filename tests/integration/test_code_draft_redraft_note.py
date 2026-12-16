"""The mark notes of a document drafted from code, in process against ClickHouse: while
its live text is the drafted text, a code mark's note names the command that drafts it
again, in the trunk or with `--namespace` outside it; once a person edits the text, the
note names knowledge.upsert. The decision mark's half is written after a named skip,
which goes once decision marks are opened. Skips without LOOM_CH_HOST (house rule)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.integration.test_code_draft_doc import (
    MAINTAINER,
    ORG,
    _decide,
    _live,
    _one,
    _Repo,
    _Space,
    acting,
)
from tests.integration.test_code_draft_doc import space as space  # the fixture
from tests.integration.test_code_draft_targets import NESTED

pytestmark = pytest.mark.asyncio

S3 = "src/pkg/storage/s3.py"


async def _publish_then_change(r: _Repo, namespace: str) -> Any:
    """Draft src/pkg/storage into `namespace`, publish it, then change the signature of a
    function it lists and follow the commit: the draft's row."""
    from server.knowledge.app.anchor_pass import follow_repository

    row = await _one(
        r, "src/pkg/storage", **({} if namespace == r.trunk else {"namespace": namespace})
    )
    await _decide(namespace, row, "publish")
    await r.commit({S3: "def put(data, retries=1):\n    return data\n"})
    result = await follow_repository(ORG, r.trunk)
    assert result is not None and not result.errors, result
    return row


async def _notes(namespace: str, source_uri: str) -> list[str]:
    got = await _live(namespace, source_uri)
    assert got.stale_sections, got
    return [m.note for m in got.stale_sections if m.cause == "code"]


async def _covering_notes(r: _Repo, namespace: str) -> list[str]:
    from server.knowledge.api.models_covering import KnowledgeCoveringInput
    from server.knowledge.app.covering import handle_knowledge_covering

    out = await handle_knowledge_covering(
        KnowledgeCoveringInput(org=ORG, namespace=namespace, path=S3, repo=r.trunk)
    )
    return [row.mark.note for row in out.rows if row.mark is not None and row.mark.cause == "code"]


async def test_a_code_mark_names_the_redraft_until_people_edit(space: _Space) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    r = await space.repo(NESTED)
    redraft = f"redraft it with `loom docs from-code src/pkg/storage --repo {r.trunk}`"
    with acting(MAINTAINER, r.trunk):
        row = await _publish_then_change(r, r.trunk)
        drafted = await _notes(r.trunk, row.source_uri)
        covering = await _covering_notes(r, r.trunk)
        live = await _live(r.trunk, row.source_uri)
        written = await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=r.trunk,
                source_uri=row.source_uri,
                content=f"{live.content}\nA person's line.\n",
                tags=live.tags or [],
                metadata=live.metadata or {},
                expected_revision=live.revision,
            )
        )
        edited = await _notes(r.trunk, row.source_uri)
    assert drafted and all(redraft in n for n in drafted), drafted
    assert covering and all(redraft in n for n in covering), covering
    assert written.written, written
    assert edited and all("redraft" not in n for n in edited), edited
    assert all("fix it with knowledge.upsert" in n for n in edited), edited


async def test_outside_the_trunk_names_the_namespace(space: _Space) -> None:
    r = await space.repo(NESTED)
    team = f"team-arch-{uuid.uuid4().hex[:6]}"
    with acting(MAINTAINER, r.trunk, team, role="writer"):
        row = await _publish_then_change(r, team)
        notes = await _notes(team, row.source_uri)
    command = f"loom docs from-code src/pkg/storage --repo {r.trunk} --namespace {team}`"
    assert notes and all(command in n for n in notes), notes


async def test_decision_mark_names_the_redraft(space: _Space) -> None:
    pytest.skip("decision marks are not opened yet")
    from server.knowledge.app import decision_link_pass
    from tests.integration.test_code_draft_doc import _record

    r = await space.repo(NESTED)
    key = await _record(r.trunk, "How uploads are stored", files=(S3,))
    with acting(MAINTAINER, r.trunk):
        row = await _one(r, "src/pkg/storage")
        await _decide(r.trunk, row, "publish")
    # Deciding the same scenario again revises the listed decision under its key: the
    # redraft lists it as it is now, and its part asks for a confirm after publishing.
    revised = await _record(
        r.trunk, "How uploads are stored", outcome="In S3, retried", files=(S3,)
    )
    assert revised == key
    await decision_link_pass.run()
    with acting(MAINTAINER, r.trunk):
        got = await _live(r.trunk, row.source_uri)
    notes = [m.note for m in got.stale_sections or [] if m.cause == "decision"]
    assert notes and all(
        n.endswith(
            f"redraft it with `loom docs from-code src/pkg/storage --repo {r.trunk}`;"
            " publish it, then confirm it is still accurate"
        )
        for n in notes
    ), notes
