"""Documents drafted from code, in process against ClickHouse: every write through
`write_code_draft` waits as a draft, a person's and the first version too; a draft of a
new address is open while nothing is live there, so it is counted, listed and never
expired, and once a document is live there it is none of these; on a repository's trunk
its maintainers list it and its readers read it by id, without what publishing it does,
and no other draft; and its publish creates the document with the metadata it was
drafted with."""

from __future__ import annotations

import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("codedrafts")
PERSON, MAINTAINER, READER, AGENT = (
    "it@example.com",
    "lead@example.com",
    "reader@example.com",
    "ci-bot",
)
URI = "code-doc:src"
TITLE = "src"
EDITED = "runbooks/deploy.md"


@contextmanager
def acting(
    subject: str, namespace: str, role: str = "writer", *, http: bool = True
) -> Iterator[None]:
    """In-process calls in this block act as `subject`'s token on `namespace` with `role`
    (`viewer`, `writer` or `admin`): a person's, or a service account's for `AGENT`; over
    HTTP unless `http` is off."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.observability import invocation
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=ORG,
            namespaces=(namespace,),
            roles=(Role[role.upper()],),
            is_service_account=subject == AGENT,
        )
    )
    try:
        if http:
            with invocation.http_call({}, "knowledge.draft_decide"):
                yield
        else:
            yield
    finally:
        set_current_auth(before)


@pytest.fixture
async def signed_in(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that requires sign-in, whose fleet runs this build."""
    from server.core.ch import get_client
    from server.knowledge.app import document_rules
    from server.settings import settings

    await get_client().connect()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: True)

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)


@pytest.fixture
async def trunk(signed_in: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A repository's trunk namespace in the registry, with a release branch beside it."""
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.settings import settings

    namespace = f"code-shop-{uuid.uuid4().hex[:8]}"
    entries = [
        RepoConfig(
            org=ORG,
            namespace=ns,
            repo=f"acme/{namespace}",
            git_dir=str(tmp_path / "shop.git"),
            git_remote="https://github.com/acme/shop.git",
            git_branch=branch,
            path_prefixes=("",),
            github_token="",
            source="registry",
        )
        for ns, branch in ((namespace, "main"), (f"{namespace}-release", "release"))
    ]
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    set_registry_repos(entries, frozenset())
    yield namespace
    set_registry_repos([], frozenset())


def _fresh() -> str:
    return f"docs-{uuid.uuid4().hex[:8]}"


def _text(word: str = "") -> str:
    return f"# src\n\nThe source tree. {word}\n"


async def _draft(namespace: str, text: str, **fields: Any) -> Any:
    from server.core.hashing import sha256_document_text
    from server.knowledge.app.code_drafts import write_code_draft
    from server.knowledge.domain.code_doc_meta import CodeDocMeta, meta_json

    meta = CodeDocMeta(
        digest="a" * 64,
        commit="b" * 12,
        drafted_sha256=sha256_document_text(f"{TITLE}\n{text}"),
        paths=("src",),
        tree_root="",
        purpose="The source tree.",
    )
    return await write_code_draft(
        ORG,
        namespace,
        URI,
        title=TITLE,
        content=text,
        tags=["code-doc"],
        metadata=meta_json(meta),
        change_note="drafted from code",
        expected_draft_sha256=fields.get("expected"),
    )


async def _get(namespace: str, uri: str = URI, **fields: Any) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app.document_reads import handle_knowledge_get

    return await handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=namespace, source_uri=uri, **fields)
    )


async def _listed(namespace: str) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeListInput
    from server.knowledge.app.document_reads import handle_knowledge_list

    return await handle_knowledge_list(
        KnowledgeListInput(org=ORG, namespace=namespace, has_open_draft=True)
    )


async def _upsert(namespace: str, uri: str, text: str, **fields: Any) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    return await handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=ORG, namespace=namespace, source_uri=uri, content=text, title="Deploy", **fields
        )
    )


async def test_a_persons_code_draft_waits_and_search_does_not_return_it(signed_in: None) -> None:
    """AC 5: a person's write drafted from code waits as a draft with the review policy
    off; the search finds none of its text; the list of documents with a draft answers
    it as a new document drafted from code."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import handle_knowledge_search

    namespace = _fresh()
    word = f"zq{uuid.uuid4().hex[:12]}"
    with acting(PERSON, namespace):
        held = await _draft(namespace, _text(word))
        again = await _draft(namespace, _text(word), expected=held.content_sha256)
        found = await handle_knowledge_search(
            KnowledgeSearchInput(org=ORG, namespace=namespace, query=word)
        )
        live = await _get(namespace)
        listed = await _listed(namespace)
    assert (held.outcome, held.base_revision, len(held.content_sha256)) == ("draft", 0, 64)
    assert held.review_url.endswith(f"&draft={held.draft_id}")
    assert again.draft_id == held.draft_id
    assert word not in found.model_dump_json()
    assert live.found is False
    (draft,) = listed.drafts
    assert (draft.draft_id, draft.state, draft.creates, draft.drafted_from) == (
        held.draft_id,
        "open",
        True,
        "code",
    )
    assert (draft.author, draft.base_revision) == (f"human:{PERSON}", 0)


async def test_an_open_code_draft_is_counted_listed_and_never_expired(signed_in: None) -> None:
    """The SQL twins of the draft's effective state read a new address's code draft as
    open: it is counted on its requester, listed with its drafter, and the expiry leaves it
    while it waits."""
    from server.core.datetimes import naive_utc_now_ms
    from server.knowledge.domain.drafts import CODE_DRAFT_AGENT
    from server.knowledge.store import document_drafts

    namespace = _fresh()
    with acting(PERSON, namespace):
        held = await _draft(namespace, _text())
    counts = await document_drafts.open_counts(ORG, [namespace], actor=f"human:{PERSON}")
    rows = await document_drafts.open_rows(ORG, [namespace], limit=10)
    expired = await document_drafts.expired(ORG, naive_utc_now_ms() + timedelta(days=31))
    assert (counts[namespace].total, counts[namespace].mine) == (1, 1)
    assert [(r.draft_id, r.agent, r.base_revision) for r in rows] == [
        (held.draft_id, CODE_DRAFT_AGENT, 0)
    ]
    assert held.draft_id not in expired


async def test_a_code_draft_under_a_live_document_is_not_counted_listed_or_kept(
    signed_in: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new address's code draft does not hold while a document is live at its address,
    even stored open because the outdating missed it: the SQL twins neither count nor list
    it, and the expiry deletes it."""
    from server.core.datetimes import naive_utc_now_ms
    from server.knowledge.app import drafts as drafts_app
    from server.knowledge.store import document_drafts

    async def missed(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(drafts_app, "outdate_after", missed)
    namespace = _fresh()
    with acting(PERSON, namespace):
        held = await _draft(namespace, _text())
    with acting(MAINTAINER, namespace):
        written = await _upsert(namespace, URI, "# src\n\nWritten by hand.\n")
    (stored,) = await document_drafts.full_rows(ORG, [(namespace, URI, held.draft_id)])
    counts = await document_drafts.open_counts(ORG, [namespace], actor=f"human:{PERSON}")
    rows = await document_drafts.open_rows(ORG, [namespace], limit=10)
    expired = await document_drafts.expired(ORG, naive_utc_now_ms() + timedelta(days=31))
    assert (written.outcome, written.revision, stored.state) == ("published", 1, "open")
    assert counts == {}
    assert rows == []
    assert held.draft_id in expired


async def test_a_trunk_code_draft_is_listed_to_a_maintainer_not_to_a_reader(trunk: str) -> None:
    """AC 5, N3.14: a maintainer of the repository lists the code draft; a reader lists no
    draft and no document for it, and reads the draft by its id with its text, without
    what publishing it does or the other drafts."""
    with acting(MAINTAINER, trunk, "admin"):
        held = await _draft(trunk, _text())
        maintained = await _listed(trunk)
    with acting(READER, trunk, "viewer"):
        read = await _listed(trunk)
        got = await _get(trunk, draft_id=held.draft_id)
    assert [d.draft_id for d in maintained.drafts] == [held.draft_id]
    assert read.drafts == []
    assert URI not in [r.source_uri for r in read.rows]
    draft = got.draft
    assert draft is not None and draft.draft_id == held.draft_id
    assert (draft.content, draft.drafted_from, draft.creates) == (_text(), "code", True)
    assert (draft.review, got.drafts) == (None, None)


async def test_a_trunk_reader_reads_no_other_draft(trunk: str) -> None:
    """Only a code draft on a repository's trunk is read by its readers: an agent's edit
    held there reads as an unknown id to them, and so does a code draft in a namespace
    that indexes no repository."""
    from server.knowledge.app import document_rules

    with acting(MAINTAINER, trunk, "admin"):
        await _upsert(trunk, EDITED, "# Deploy\n\nRoll the replicas.\n")
        change = await document_rules.rules_change(
            ORG,
            document_repo=None,
            document_auto_anchors=None,
            protected_prefixes=None,
            document_review="agent_drafts",
        )
        assert change is not None
        await document_rules.set_namespace_rules(
            ORG, trunk, change, actor=f"human:{MAINTAINER}", channel="http"
        )
    with acting(AGENT, trunk, http=False):
        edit = await _upsert(trunk, EDITED, "# Deploy\n\nRoll, then wait.\n", expected_revision=1)
    assert edit.outcome == "draft", edit.note
    with acting(READER, trunk, "viewer"):
        other = await _get(trunk, EDITED, draft_id=edit.draft_id)
    assert (other.draft, other.drafts) == (None, None)

    namespace = _fresh()
    with acting(PERSON, namespace):
        held = await _draft(namespace, _text())
    with acting(READER, namespace, "viewer"):
        got = await _get(namespace, draft_id=held.draft_id)
    assert (got.draft, got.drafts) == (None, None)


async def test_publishing_a_code_draft_creates_revision_one(trunk: str) -> None:
    """A maintainer publishes the code draft: the document is created at revision 1, and
    the metadata it was drafted with names its live text as the drafted text."""
    from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
    from server.knowledge.app.drafts import handle_knowledge_draft_decide
    from server.knowledge.domain.code_doc_meta import meta_of

    with acting(MAINTAINER, trunk, "admin"):
        held = await _draft(trunk, _text())
        out = await handle_knowledge_draft_decide(
            KnowledgeDraftDecideInput(
                org=ORG,
                namespace=trunk,
                source_uri=URI,
                draft_id=held.draft_id,
                decision="publish",
                approved_sha256=held.content_sha256,
            )
        )
        live = await _get(trunk)
    assert (out.outcome, out.revision) == ("published", 1)
    assert (live.found, live.revision, live.content_sha256) == (True, 1, held.content_sha256)
    meta = meta_of(live.metadata)
    assert meta is not None and meta.drafted_sha256 == live.content_sha256
