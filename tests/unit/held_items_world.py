"""A fake store for `knowledge.source.held`: the held rows, the namespace's mirror, the
fleet, the legal holds, the document head, the rewrite funnel, the document purge, the
journal and the audit log, each recording what the handler sent, in the order it sent
it."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import LegalHoldError
from server.knowledge.app import held_items as app
from server.knowledge.app import removal_audit, writes
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import document_purge
from server.knowledge.store import held_items as store
from server.knowledge.store.document_purge import PurgeResult
from server.knowledge.store.documents import DocumentRow
from server.settings import settings

URI = "kb://acme/runbook.md"
VALUE = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
PLACEHOLDER = "[secret held: github_token 0a1b2c3d]"
HELD_AT = datetime(2026, 11, 2, 10, 0)


def source(**over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "docs",
        "name": "wiki",
        "kind": "gdrive",
        "source_id": "s1",
    }
    return KnowledgeSource(**{**fields, **over})


MIRROR = "docs~mirror"


def mirrored() -> KnowledgeSource:
    """A mirrored source as the registry reads it: naming no mirror."""
    return source(access=MIRRORED_ACCESS)


def row(n: int = 1, *, uri: str = URI, revision: int = 2, **over: Any) -> dict[str, Any]:
    """A held row as `held_items.item` reads it, `version` included."""
    return {
        "org": "acme",
        "namespace": "docs",
        "source_uri": uri,
        "item_id": f"{n:024x}",
        "revision": revision,
        "chunk_idx": 0,
        "char_starts": [],
        "preview": f"deploy with {PLACEHOLDER}",
        "state": "held",
        "decided_by": "",
        "decided_at": None,
        "removed": 0,
        "match_hmac": f"{n:064x}",
        "placeholder_ref": "0a1b2c3d",
        "kind": "github_token",
        "source_name": "wiki",
        "sealed_span": "sealed",
        "held_at": HELD_AT,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "user:alice",
        "source_class": "asserted",
        "version": 10,
        **over,
    }


def head(content: str, *, revision: int = 2, uri: str = URI) -> DocumentRow:
    return DocumentRow(
        org="acme",
        namespace="docs",
        source_uri=uri,
        doc_id="d1",
        title="Runbook",
        content=content,
        version=50,
        revision=revision,
        actor="user:alice",
        ingested_at=HELD_AT,
    )


class World:
    def __init__(self) -> None:
        self.src = source()
        self.rows: dict[str, dict[str, Any]] = {}
        self.pages: list[list[dict[str, Any]]] = []
        self.labels: dict[str, dict[str, Any]] = {}
        self.heads: dict[str, DocumentRow] = {}
        self.mirror = ""  # the namespace's live mirror
        self.plan = ReadPlan("acme")  # a mirrored source's admission check
        self.readable: set[str] = set()  # the addresses that check admits
        self.fleet_behind: set[int] = set()  # migrations a live replica has not reached
        self.on_hold = False  # a legal hold covers every document
        self.version = 100
        self.log: list[tuple[str, Any]] = []
        self.upsert_error: BaseException | None = None
        self.sealed_opens = True

    def events(self, kind: str) -> list[Any]:
        return [v for k, v in self.log if k == kind]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> World:
        async def source_or_404(org: str, namespace: str, name: str) -> KnowledgeSource:
            return self.src

        async def require_open() -> None:
            return None

        async def mirrors_of(org: str, namespaces: list[str], **_: Any) -> dict[str, str]:
            self.log.append(("mirrors_of", list(namespaces)))
            return {self.mirror: namespaces[0]} if self.mirror else {}

        async def fleet_at(client: Any, migration: int) -> bool:
            self.log.append(("fleet", migration))
            return migration not in self.fleet_behind

        async def assert_not_held(org: str, ns: str, uris: list[str], **kwargs: Any) -> None:
            self.log.append(("holds", (ns, list(uris), kwargs["verb"])))
            if self.on_hold:
                raise LegalHoldError("on hold", namespace=ns, held=list(uris))

        async def item(org: str, ns: str, name: str, item_id: str, **_: Any) -> Any:
            self.log.append(("item", (ns, name, item_id)))
            found = self.rows.get(item_id)
            return dict(found) if found and found["source_name"] == name else None

        async def insert_held(rows: Any, **_: Any) -> int:
            if not rows:
                return 0
            self.version += 1
            self.log.append(("insert", [dict(r) for r in rows]))
            return self.version

        async def listed(org: str, ns: str, name: str, after: Any, *, limit: int, **_: Any) -> Any:
            self.log.append(("listed", (ns, after, limit)))
            return self.pages.pop(0) if self.pages else []

        async def drop_superseded(org: str, ns: str, uri: str, key: str, v: int, **_: Any) -> None:
            self.log.append(("drop", (uri, key, v)))

        async def head_labels(org: str, ns: str, uris: list[str], **_: Any) -> Any:
            self.log.append(("labels", (ns, sorted(uris))))
            return {u: self.labels[u] for u in uris if u in self.labels}

        async def get_many(org: str, ns: str, uris: list[str], **_: Any) -> Any:
            return [self.heads[u] for u in uris if u in self.heads]

        async def turn_maps(org: str, ns: str, pairs: Any) -> Any:
            return {}

        async def upsert(body: Any, **kwargs: Any) -> Any:
            self.log.append(("upsert", (body, kwargs)))
            if self.upsert_error is not None:
                raise self.upsert_error
            return SimpleNamespace(written=True, revision=self.heads[body.source_uri].revision + 1)

        async def purge(org: str, ns: str, uris: Any, **kwargs: Any) -> PurgeResult:
            self.log.append(("purge", (list(uris), kwargs)))
            return PurgeResult(done=list(uris), left=[], statements=1)

        async def audit_removed(rows: Any, **kwargs: Any) -> None:
            self.log.append(("audit_removed", (list(rows), kwargs)))

        @contextlib.asynccontextmanager
        async def removal(path: str, **kwargs: Any) -> AsyncIterator[list[str]]:
            self.log.append(("removal", (path, kwargs)))
            yield []
            self.log.append(("removal_end", path))

        async def emit(event: str, **kwargs: Any) -> str:
            self.log.append(("audit", (event, kwargs)))
            return ""

        def unseal(purpose: str, enc: str, **_: Any) -> str:
            return VALUE if enc and self.sealed_opens else ""

        m = monkeypatch.setattr
        m(app.source_ops, "_source_or_404", source_or_404)
        m(app.screening, "require_open", require_open)
        m(app.mirrors, "mirrors_of", mirrors_of)
        m(app.machines, "fleet_at", fleet_at)
        m(app.legal_holds, "assert_not_held", assert_not_held)
        m(settings, "jwt_secret", "unit-test-secret")
        m(store, "item", item)
        m(store, "insert_held", insert_held)
        m(store, "listed", listed)
        m(store, "drop_superseded", drop_superseded)
        m(app.documents_repo, "head_labels", head_labels)
        m(app.documents_repo, "get_many_by_uris", get_many)
        m(app.discussion_reads, "turn_maps", turn_maps)
        m(writes, "handle_knowledge_upsert", upsert)
        m(document_purge, "purge_documents", purge)
        m(removal_audit, "audit_removed", audit_removed)
        m(app.governance_journal, "removal", removal)
        m(app.audit, "emit", emit)
        m(app, "unseal", unseal)
        m(app.metrics, "record_secrets", lambda action, n=1: self.log.append(("metric", action)))
        m(app, "writer_actor", lambda fallback="": "user:admin")
        return self
