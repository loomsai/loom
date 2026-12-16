"""A repository's Markdown files as documents, end to end against a live ClickHouse: a
maintainer turns the option on with `code.repo.set_documents`, the documents leg of the
code ingest pass brings a local repository's files over, and `knowledge.search` finds a
file by its text with its link to the code host and the date of its last commit.

The handlers and the leg run in-process, as the ingest worker runs them, on a
repository the test creates; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.document_admission import admitting

pytestmark = pytest.mark.asyncio

ORG = unique_org("repodocs")
REMOTE = "https://github.com/acme/handbook.git"
TEMPLATE = "https://github.com/acme/handbook/blob/{commit}/{path}"
_FIRST_DAY = 1_709_294_400  # 2024-03-01T12:00:00Z, the first commit's time
RUNBOOK = "# Runbook\n\nRestart the ingest worker, then read its pass log for the cut point.\n"
README = "# Handbook\n\nHow the team reviews a change before it merges.\n"


class _Repository:
    """A git repository in a temporary directory; each commit is a day after the last."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.commits = 0
        root.mkdir()
        self._git("init", "-q", "-b", "main")

    def _git(self, *args: str) -> str:
        when = f"{_FIRST_DAY + 86_400 * self.commits} +0000"
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "GIT_AUTHOR_DATE": when,
            "GIT_COMMITTER_DATE": when,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        done = subprocess.run(
            ["git", *args], cwd=self.root, env=env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for path, text in files.items():
            target = self.root / path
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", f"commit {self.commits}")
        self.commits += 1
        return self._git("rev-parse", "HEAD")

    def blob(self, path: str) -> str:
        return self._git("rev-parse", f"HEAD:{path}")


class _Env:
    def __init__(self, repository: _Repository, cfg: Any) -> None:
        self.repository = repository
        self.cfg = cfg
        self.trunk = cfg.namespace

    async def set_documents(self, **kw: Any) -> Any:
        from server.code.api.models_repos import CodeRepoSetDocumentsInput
        from server.code.app.repo_admin import handle_code_repo_set_documents

        return await handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=ORG, namespace=self.trunk, **kw)
        )

    async def run_leg(self, head: str) -> Any:
        from server.code.app.index import repo_documents
        from server.code.app.index.pass_budget import CodeIngestResult, pass_budget
        from server.code.store.index import CodeRepo

        result = CodeIngestResult()
        await repo_documents.run(self.cfg, CodeRepo(), head, pass_budget(), result)
        assert not result.partial, result.resume
        return result

    async def brought(self) -> Any:
        from server.code.domain.index import repo_documents as docs
        from server.code.store.index import CodeRepo
        from server.core.ch import own_write_reads

        with own_write_reads():
            state = await CodeRepo().all_state(ORG, self.trunk)
        row = state.get(docs.HEAD_KEY) or {}
        return docs.brought(row.get("value"), row.get("detail"))

    async def document(self, uri: str) -> Any:
        from server.knowledge.app import address_copies

        return await address_copies.held(ORG, self.trunk, uri)

    async def search(self, query: str, namespace: str, namespaces: list[str]) -> list[Any]:
        from server.auth.context import set_current_auth
        from server.auth.jwt import AuthInfo
        from server.knowledge.api.models_knowledge import KnowledgeSearchInput
        from server.knowledge.app.knowledge_search import handle_knowledge_search
        from server.operations.base import Role

        set_current_auth(
            AuthInfo(
                subject="reader@example.com",
                org=ORG,
                namespaces=tuple(dict.fromkeys([namespace, *namespaces])),
                roles=(Role.VIEWER,),
                is_service_account=False,
            )
        )
        try:
            out = await handle_knowledge_search(
                KnowledgeSearchInput(
                    org=ORG,
                    namespace=namespace,
                    namespaces=namespaces,
                    namespace_scope="this",
                    query=query,
                    top_k=5,
                )
            )
        finally:
            set_current_auth(None)
        return list(out.results)


@pytest.fixture
async def env(ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """A local repository registered as acme/handbook at its trunk, `main`."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    repository = _Repository(tmp_path / "handbook")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-handbook-{os.urandom(3).hex()}",
        repo="acme/handbook",
        git_dir=str(repository.root / ".git"),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    # The registry snapshot set above is the one the handlers read.
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    yield _Env(repository, cfg)
    set_registry_repos([], frozenset())


async def test_a_search_scoped_to_the_repository_returns_the_file_with_its_link(env: Any) -> None:
    """Fails when a repository's Markdown file is not a document of its trunk namespace,
    when the stored row is not the leg's own (actor, class, tags, revision, link, date),
    when a second pass at the same commit writes again, or when a file deleted from the
    tree stays searchable."""
    from server.code.app.index import repo_documents as leg
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.app import address_copies

    rid = docs.repo_id(REMOTE, "acme/handbook")
    uri = docs.address(rid, "docs/runbook.md")
    env.repository.commit({"README.md": README})
    head = env.repository.commit({"docs/runbook.md": RUNBOOK, "src/main.py": "print('code')\n"})

    out = await env.set_documents(enabled=True, link_template=TEMPLATE)
    assert (out.enabled, out.paths, out.previous_enabled) == (True, ["**/*.md"], False)
    await env.run_leg(head)

    hits = await env.search("restart the ingest worker", env.trunk, [])
    assert hits and hits[0].source_uri == uri
    hit = hits[0]
    link = f"https://github.com/acme/handbook/blob/{head}/docs/runbook.md"
    changed = datetime.fromtimestamp(_FIRST_DAY + 86_400, UTC).isoformat()
    assert (hit.namespace or env.trunk, hit.title) == (env.trunk, "Runbook")
    assert (hit.source_link, hit.source_modified_at) == (link, changed)
    assert set(hit.tags) == {"source-kind:repo_file", f"repo:{rid}"}
    assert "Restart the ingest worker" in hit.content

    # The stored row, field by field.
    doc = await env.document(uri)
    assert doc is not None and doc.content == RUNBOOK and doc.title == "Runbook"
    assert (doc.actor, doc.source_class) == (leg.ACTOR, "imported")
    assert (doc.agent, doc.user_id, doc.session_id) == ("-", "-", "-")
    assert doc.tags == ["source-kind:repo_file", f"repo:{rid}"] and doc.revision == 1
    assert json.loads(doc.metadata) == {
        "source_kind": "repo_file",
        "source_revision": env.repository.blob("docs/runbook.md"),
        "repo_path": "docs/runbook.md",
        "repo_commit": head,
        # the commit that last changed the file, and its author's name
        "repo_commit_changed": head,
        "repo_commit_author": "t",
        "media_type": "text/markdown",
        "source_link": link,
        "source_modified_at": changed,
    }
    # The comparison's page reads what the row holds, in address order.
    page = await address_copies.page(ORG, env.trunk, docs.address_prefix(rid), "", 10)
    assert [(c.source_uri, c.actor, c.revision, c.link, c.commit) for c in page] == [
        (
            docs.address(rid, "README.md"),
            leg.ACTOR,
            env.repository.blob("README.md"),
            f"https://github.com/acme/handbook/blob/{head}/README.md",
            head,
        ),
        (uri, leg.ACTOR, env.repository.blob("docs/runbook.md"), link, head),
    ]
    assert await address_copies.page(ORG, env.trunk, docs.address_prefix(rid), uri, 10) == []
    brought = await env.brought()
    assert (brought.head, brought.count, brought.left_out) == (head, 2, 0)

    # A second pass at the same commit, and one with the head row gone, write nothing.
    await env.run_leg(head)
    from server.code.store.index import CodeRepo

    await CodeRepo().set_state(ORG, env.trunk, docs.HEAD_KEY, "", detail="")
    await env.run_leg(head)
    again = await env.document(uri)
    assert (again.version, again.revision) == (doc.version, 1)
    assert (await env.brought()).head == head

    # A file that left the tree is retired and no longer found.
    gone = env.repository.commit({"docs/runbook.md": None})
    await env.run_leg(gone)
    assert await env.document(uri) is None
    assert all(h.source_uri != uri for h in await env.search("ingest worker", env.trunk, []))
    assert (await env.brought()).count == 1

    # Off retires the rest.
    await env.set_documents(enabled=False)
    await env.run_leg(gone)
    assert await env.document(docs.address(rid, "README.md")) is None
    assert await address_copies.page(ORG, env.trunk, docs.address_prefix(rid), "", 10) == []


async def test_a_path_the_entrys_deny_rules_refuse_is_not_a_document(env: Any) -> None:
    """Fails when a Markdown file under a line of the repository's ignore file, or under
    an `exclude` glob of its entry, is stored as a document or found by a search."""
    from server.code.domain.index import repo_documents as docs
    from server.code.domain.index.repos import set_registry_repos
    from server.knowledge.app import address_copies

    rid = docs.repo_id(REMOTE, "acme/handbook")
    env.cfg = dataclasses.replace(env.cfg, exclude=("vendor/",))
    set_registry_repos([env.cfg], frozenset())
    head = env.repository.commit(
        {
            "README.md": README,
            ".loomignore": "drafts/\n",
            "drafts/idea.md": "# Idea\n\nA quorum of ferrets votes on each merge.\n",
            "vendor/lib/README.md": "# Vendored\n\nA quorum of ferrets ships this library.\n",
        }
    )
    await env.set_documents(enabled=True)
    await env.run_leg(head)

    page = await address_copies.page(ORG, env.trunk, docs.address_prefix(rid), "", 10)
    assert [c.source_uri for c in page] == [docs.address(rid, "README.md")]
    brought = await env.brought()
    assert (brought.head, brought.count, brought.left_out) == (head, 1, 0)
    hits = await env.search("a quorum of ferrets", env.trunk, [])
    assert all("ferrets" not in h.content for h in hits)


async def test_a_writers_resave_of_a_file_document_is_refused(env: Any) -> None:
    """Fails when a writer's `knowledge.upsert` of a file document's own text, with a link
    of their own, stores anything: the text is edited in the file (423
    `mirrored_from_repository`)."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.app.index import repo_documents as leg
    from server.code.domain.index import repo_documents as docs
    from server.core.errors import DocumentLockedError
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert
    from server.operations.base import Role

    uri = docs.address(docs.repo_id(REMOTE, "acme/handbook"), "docs/runbook.md")
    head = env.repository.commit({"docs/runbook.md": RUNBOOK})
    await env.set_documents(enabled=True, link_template=TEMPLATE)
    await env.run_leg(head)
    before = await env.document(uri)
    assert before is not None and before.actor == leg.ACTOR

    set_current_auth(
        AuthInfo(
            subject="writer@example.com",
            org=ORG,
            namespaces=(env.trunk,),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        with pytest.raises(DocumentLockedError) as refused:
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=ORG,
                    namespace=env.trunk,
                    source_uri=uri,
                    title="Runbook",
                    content=RUNBOOK,
                    source_link="https://elsewhere.example.com/x",
                )
            )
    finally:
        set_current_auth(None)
    detail = refused.value.to_detail()
    assert (detail["code"], detail["reason"], detail["repo_path"]) == (
        "LOCKED",
        "mirrored_from_repository",
        "docs/runbook.md",
    )
    after = await env.document(uri)
    assert (after.version, after.actor, after.metadata) == (
        before.version,
        leg.ACTOR,
        before.metadata,
    )


async def test_one_search_ranks_a_repository_document_beside_a_collection_document(
    env: Any,
) -> None:
    """Fails when a search that names the repository's namespace beside a collection
    reads only one of them, or answers them as two lists."""
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.api.models_knowledge import KnowledgeAddInput
    from server.knowledge.app.writes import handle_knowledge_add

    rid = docs.repo_id(REMOTE, "acme/handbook")
    collection = f"handbook-notes-{os.urandom(3).hex()}"
    head = env.repository.commit({"docs/runbook.md": RUNBOOK})
    await env.set_documents(enabled=True)
    await env.run_leg(head)
    await handle_knowledge_add(
        KnowledgeAddInput(
            org=ORG,
            namespace=collection,
            source_uri="notes/on-call.md",
            title="On call",
            content="# On call\n\nWhen the ingest worker stalls, restart it and page the owner.\n",
        )
    )

    hits = await env.search("restart the ingest worker", collection, [collection, env.trunk])
    found = {(h.namespace, h.source_uri) for h in hits}
    assert (env.trunk, docs.address(rid, "docs/runbook.md")) in found
    assert (collection, "notes/on-call.md") in found
    # One list, best first: the scores do not rise down the page.
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)
    # Without the repository's namespace named, the search does not reach it.
    alone = await env.search("restart the ingest worker", collection, [])
    assert {h.namespace or collection for h in alone} == {collection}


async def test_the_attached_documents_list_is_unchanged_by_a_thousand_file_documents(
    env: Any,
) -> None:
    """Fails when the repository's list of attached documents (`knowledge.list` with
    `tags_none`, as the dashboard and the orientation pack send it) names a document
    made from a file, loses or reorders an attached one once a thousand file documents
    are listed ahead of every one of them, or cuts its page before the filter; and when
    a search under the repository stops finding a file document."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.app.index import repo_documents as leg
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.api.models_knowledge import KnowledgeAddInput, KnowledgeListInput
    from server.knowledge.app import repo_docs
    from server.knowledge.app.document_reads import handle_knowledge_list
    from server.knowledge.app.writes import handle_knowledge_add
    from server.knowledge.store import documents as documents_repo
    from server.operations.base import Role

    rid = docs.repo_id(REMOTE, "acme/handbook")
    attached = ["notes/on-call.md", "notes/release.md", "notes/review.md"]
    for uri in attached:
        await handle_knowledge_add(
            KnowledgeAddInput(
                org=ORG,
                namespace=env.trunk,
                source_uri=uri,
                title=uri,
                content=f"# {uri}\n\nWhat the team agreed about {uri}.\n",
            )
        )

    async def listed(**fields: Any) -> Any:
        set_current_auth(
            AuthInfo(
                subject="reader@example.com",
                org=ORG,
                namespaces=(env.trunk,),
                roles=(Role.VIEWER,),
                is_service_account=False,
            )
        )
        try:
            return await handle_knowledge_list(
                KnowledgeListInput(
                    org=ORG,
                    namespace=env.trunk,
                    fields=["source_uri", "title", "ingested_at", "tags"],
                    **fields,
                )
            )
        finally:
            set_current_auth(None)

    def rows(page: Any) -> list[tuple[str, str, datetime]]:
        return [(r.source_uri, r.title, r.ingested_at) for r in page.rows]

    # The card's page: the newest twenty, and one more to know there are others.
    before = await listed(limit=21, tags_none=[docs.KIND_TAG])
    assert sorted(r.source_uri for r in before.rows) == attached
    assert before.next_cursor is None

    # One file brought over by the pass, which tags it; then a thousand rows stored as
    # the pass stores a file's document, each listed ahead of every attached one.
    head = env.repository.commit({"docs/runbook.md": RUNBOOK})
    await env.set_documents(enabled=True, link_template=TEMPLATE)
    await env.run_leg(head)
    brought = await env.document(docs.address(rid, "docs/runbook.md"))
    assert brought is not None and brought.tags == [docs.KIND_TAG, f"repo:{rid}"]
    files = [
        documents_repo.build_document_row(
            prior=None,
            org=ORG,
            namespace=env.trunk,
            source_uri=docs.address(rid, f"guides/page-{i:04d}.md"),
            title=f"Page {i}",
            content=f"# Page {i}\n",
            version=documents_repo.version_past(),
            tags=list(brought.tags),
            actor=leg.ACTOR,
            source_class="imported",
        )
        for i in range(1000)
    ]
    written = await documents_repo.insert_many(
        files,
        admission=admitting(*files),
        over={row["source_uri"]: 0 for row in files},
    )
    assert written == 1000

    after = await listed(limit=21, tags_none=[docs.KIND_TAG])
    assert rows(after) == rows(before) and after.next_cursor is None
    # The filter is a term of the statement: a page of two is cut after it, and its
    # cursor reaches the third attached document past a thousand file documents.
    first = await listed(limit=2, tags_none=[docs.KIND_TAG])
    assert rows(first) == rows(before)[:2] and first.next_cursor
    rest = await listed(limit=2, tags_none=[docs.KIND_TAG], cursor=first.next_cursor)
    assert rows(rest) == rows(before)[2:] and rest.next_cursor is None
    # Without the filter the same page holds file documents only.
    unfiltered = await listed(limit=21)
    assert len(unfiltered.rows) == 21 and unfiltered.next_cursor
    assert all(docs.KIND_TAG in r.tags for r in unfiltered.rows)

    # The orientation pack's listing names the attached documents and no file.
    set_current_auth(
        AuthInfo(
            subject="reader@example.com",
            org=ORG,
            namespaces=(env.trunk,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    repo_docs.reset_cache_for_tests()
    try:
        listing = await repo_docs.list_repo_docs(ORG, env.trunk)
    finally:
        repo_docs.reset_cache_for_tests()
        set_current_auth(None)
    assert listing.namespace == env.trunk
    assert sorted(doc["source_uri"] for doc in listing.docs) == attached

    # A search under the repository's scope still finds the file's document.
    hits = await env.search("restart the ingest worker", env.trunk, [])
    assert hits and hits[0].source_uri == docs.address(rid, "docs/runbook.md")
