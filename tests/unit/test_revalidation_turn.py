"""The revalidation pass as the last phase of a whole sync turn, over the page store kind's
unit world with a revalidator registered for that kind: it runs after a turn that ended ok,
in a draw scope of its own on the turn's budget, under the turn's query tag with
`knowledge.revalidation` appended, writes a changed record through the
sync's own write path as a new version, retires nothing and records its rotation in the
sync state; a budget store outage during the pass ends the pass, not the turn; a turn that
failed runs none."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.clients import upstream_draw
from server.core import ch, upstream_budget
from server.knowledge.app import revalidation, source_draw, source_sync
from server.knowledge.app.revalidation import (
    RevalidateResult,
    RevalidationCopy,
    RevalidationRun,
)
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_notion_source_sync import NS, ORG, PAGE, _detail, _run, _Store, _uri
from tests.unit.test_notion_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
TAG = "source:wiki"


class _PageChanges:
    """The page store's revalidator: rewrites the first copy it is handed with a changed
    child record, and notes the scope and the query tag each call ran under. With
    `outage`, the budget store stops answering before its first call, which ends it rate
    limited."""

    kind = "notion"

    def __init__(self) -> None:
        self.handed: list[list[str]] = []
        self.scopes: list[upstream_draw.DrawScope | None] = []
        self.tags: list[str] = []
        self.outage: FakeBudgets | None = None

    def selects(self, copy: RevalidationCopy) -> bool:
        return True

    async def revalidate(
        self, src: KnowledgeSource, copies: Sequence[RevalidationCopy], run: RevalidationRun
    ) -> RevalidateResult:
        self.handed.append([c.source_uri for c in copies])
        self.scopes.append(upstream_draw.current())
        self.tags.append(ch.current_query_tag())
        if self.outage is not None:
            self.outage.down = True
            try:
                await upstream_draw.draw()
            except upstream_budget.Unavailable:
                return RevalidateResult(stopped="rate_limited")
        first = copies[0]
        f = {"id": first.file_id, "name": "Design notes", "modifiedTime": first.revision}
        await source_sync.write_document(
            src, f, first.source_uri, "Design notes.\n\nA reply edited.", ingested_format="markdown"
        )
        return RevalidateResult(checked=len(copies), changed=1)


@pytest.fixture
def pages(world: _Store, monkeypatch: pytest.MonkeyPatch) -> _PageChanges:
    """A revalidator registered for the page store kind, over the world's copies, each
    written a month ago."""
    rv = _PageChanges()
    monkeypatch.setattr(revalidation, "_REGISTRY", {})
    revalidation.register(rv)
    monkeypatch.setattr(revalidation, "_now", lambda: NOW)

    async def page(
        org: str, namespace: str, tag: str, after: str, limit: int, *, ch: Any = None
    ) -> tuple[list[dict[str, Any]], str]:
        assert (org, namespace, tag) == (ORG, NS, TAG)
        uris = sorted(u for u, d in world.docs.items() if tag in d["tags"] and u > after)[:limit]
        rows = [
            {
                "source_uri": u,
                "file_id": world.docs[u]["metadata"]["ingested_from"],
                "revision": world.docs[u]["metadata"]["source_revision"],
                "link": "",
                "ingested_at": (NOW - timedelta(days=30)).replace(tzinfo=None),
                "metadata": json.dumps(world.docs[u]["metadata"]),
            }
            for u in uris
        ]
        return rows, uris[-1] if uris else ""

    monkeypatch.setattr(revalidation.store, "revalidation_page", page)
    return rv


def test_a_turn_ends_with_the_pass_in_its_draw_scope_and_retires_nothing(
    world: _Store, pages: _PageChanges
) -> None:
    out = _run()
    assert (out.synced, out.failed, out.removed) == (1, 0, 0)
    copies = sorted(world.docs)
    assert pages.handed == [copies]
    [scope] = pages.scopes
    # The turn's budget: its class, credential and upstream.
    assert scope is not None and scope.cls == "sync"
    assert (scope.credential_id, scope.upstream) == source_draw.key_parts(world.sources[0])
    # The turn's tag, its op and turn id, with the pass's word after them.
    [tag] = pages.tags
    assert re.match(
        r"^worker\.knowledge_source_sync\.turn st_[0-9a-f]{32} knowledge\.revalidation$", tag
    )
    # The changed record is a new version of the first copy; every copy stays.
    assert world.upserts == 4 and sorted(world.docs) == copies
    assert "A reply edited." in world.docs[copies[0]]["input"].content
    detail = _detail(world)
    assert detail["status"] == "ok"
    entry = detail[revalidation.STATE_KEY]
    assert entry["last"] == {
        "pass": "complete",
        "checked": 3,
        "changed": 1,
        "skipped": 0,
        "gone": 0,
        "moved": 0,
    }
    assert entry["previous_rotation_ended_at"] == NOW.isoformat(timespec="seconds")


def test_a_budget_store_outage_during_the_pass_leaves_the_turn_ok(
    world: _Store, pages: _PageChanges, upstream_budgets: FakeBudgets
) -> None:
    pages.outage = upstream_budgets
    out = _run()
    assert (out.synced, out.failed) == (1, 0)
    detail = _detail(world)
    assert detail["status"] == "ok"
    assert detail[revalidation.STATE_KEY]["last"]["pass"] == "partial"
    assert world.upserts == 3  # the turn's own writes; the pass wrote none


def test_a_turn_that_failed_runs_no_pass(world: _Store, pages: _PageChanges) -> None:
    world.answers[f"/pages/{PAGE}"] = httpx.Response(401)
    _run()
    detail = _detail(world)
    assert detail["status"] != "ok"
    assert pages.handed == [] and revalidation.STATE_KEY not in detail
    assert _uri(world, PAGE) not in world.docs
