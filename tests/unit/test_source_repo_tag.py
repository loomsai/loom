"""A source's `repo`: what add and update store and echo, a repository the caller cannot
read refused as an unknown one is, and an update that does not name it keeping the
stored one, over the in-memory registry of the source ops' tests. The tag its documents
carry is a card tag (tests/unit/test_catalog_tags.py, test_catalog_retag.py)."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from server.code.app.repo_scope import Repository
from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import (
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import sources as app
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_knowledge_sources import NS, ORG, _add, _after_first_read, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

BILLING = Repository("0123456789", "acme/billing", "acme-billing")
PAYMENTS = Repository("abcdef0123", "acme/payments", "acme-payments")


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> dict[str, Repository]:
    """The repositories the caller reads, by every name `readable_repo` takes."""
    known: dict[str, Repository] = {}

    async def readable_repo(org: str, ref: str) -> Repository | None:
        return known.get(ref)

    monkeypatch.setattr(app, "readable_repo", readable_repo)
    return known


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _stored(fake: _Store) -> KnowledgeSource:
    return fake.rows[(ORG, NS, "design-decks")]


def test_add_and_update_store_the_repository_id_and_echo_it(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    readable.update({BILLING.name: BILLING, PAYMENTS.name: PAYMENTS})
    out = asyncio.run(app.handle_knowledge_source_add(_add(repo=BILLING.name)))
    assert (out.repo, _stored(fake).repo) == (BILLING.repo_id, BILLING.repo_id)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [s.repo for s in listed.sources] == [BILLING.repo_id]
    probes = len(fake.probes)
    moved = asyncio.run(app.handle_knowledge_source_update(_update(repo=PAYMENTS.name)))
    assert (moved.repo, _stored(fake).repo) == (PAYMENTS.repo_id, PAYMENTS.repo_id)
    assert len(fake.probes) == probes  # a switch alone probes nothing
    same = asyncio.run(app.handle_knowledge_source_update(_update(repo=PAYMENTS.name)))
    assert same.repo == PAYMENTS.repo_id  # an update that changes nothing still echoes it
    cleared = asyncio.run(app.handle_knowledge_source_update(_update(repo="")))
    assert (cleared.repo, _stored(fake).repo) == ("", "")


def test_a_repository_the_caller_cannot_read_is_refused_as_an_unknown_one(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add(repo="acme/secret")))
    assert str(refused.value) == (
        "repo: acme/secret is unknown to this server, or you cannot read it"
    )
    assert fake.rows == {}
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(BadConfigError):
        asyncio.run(app.handle_knowledge_source_update(_update(repo="acme/secret")))
    assert _stored(fake).repo == ""


def test_an_update_that_names_no_repository_keeps_the_one_stored_meanwhile(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    """Another call sets `repo` between this update's first read and its write: the
    update writes the source as it found it then, with that repository."""
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def set_repo(org: str, ns: str, name: str) -> None:
        held = fake.rows[(org, ns, name)]
        fake.rows[(org, ns, name)] = dataclasses.replace(held, repo=PAYMENTS.repo_id)

    _after_first_read(fake, set_repo)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert (_stored(fake).repo, _stored(fake).mine_decisions) == (PAYMENTS.repo_id, False)
    assert out.repo == PAYMENTS.repo_id
