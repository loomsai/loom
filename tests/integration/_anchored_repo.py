"""A repository indexed commit by commit with one document anchored to its code, for
in-process tests of the `code_doc_anchors` worker: `anchored_repo` registers the
repository, turns the worker on and records every model completion; `Anchored` writes
the document, or brings the repository's own Markdown files over as the ingest pass's
documents leg does, runs the follow pass on the trunk and reads a document's open
marks; `episodes` reads a document's mark episodes."""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration._indexed_repo import Repo, index_commit


@dataclasses.dataclass
class Anchored:
    org: str
    repo: Repo
    trunk: str  # the repository's trunk code namespace
    rid: str  # the repository's id
    ns: str  # the document's namespace
    uri: str  # the document
    head: str = ""  # the indexed commit
    model_calls: list[str] = dataclasses.field(default_factory=list)

    async def commit(self, files: dict[str, str | None]) -> str:
        sha = self.repo.commit(files)
        await self.index(sha, list(files))
        return sha

    async def index(self, sha: str, paths: list[str]) -> None:
        """What the ingest worker does for commit `sha`, which changed `paths`: a commit
        made earlier is indexed as it was, so a push of several is indexed one by one."""
        self.head = sha
        await index_commit(self.org, self.trunk, self.repo, sha, paths)

    async def documents_on(self) -> None:
        """Turn the repository's documents on: each Markdown file becomes a document of the
        trunk namespace (`repo_doc`), anchored at the commit its text was read at."""
        from server.code.api.models_repos import CodeRepoSetDocumentsInput
        from server.code.app.repo_admin import handle_code_repo_set_documents

        await handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=self.org, namespace=self.trunk, enabled=True)
        )

    async def bring(self, tip: str) -> None:
        """The documents leg of an ingest pass that fetched to `tip`: the files there, and
        the documents head the anchor worker's gate reads."""
        from server.code.app.index import repo_documents
        from server.code.app.index.pass_budget import CodeIngestResult, pass_budget
        from server.code.domain.index.repos import repo_for_namespace
        from server.code.store.index import CodeRepo

        result = CodeIngestResult()
        cfg = repo_for_namespace(self.org, self.trunk)
        await repo_documents.run(cfg, CodeRepo(), tip, pass_budget(), result)
        assert not result.partial, result.resume

    def repo_doc(self, path: str) -> tuple[str, str]:
        """The (namespace, source_uri) the documents leg writes the file at `path` to."""
        from server.code.domain.index import repo_documents as docs

        return self.trunk, docs.address(self.rid, path)

    @contextlib.contextmanager
    def writer(self, *more: str, user: str = "") -> Iterator[None]:
        """In-process calls in this block act as a person's writer token on the
        document's namespace, the trunk and `more`, pinned to end user `user` when
        given (the user a document it writes is stored for)."""
        from server.auth.context import current_auth, set_current_auth
        from server.auth.jwt import AuthInfo
        from server.operations.base import Role

        before = current_auth()
        set_current_auth(
            AuthInfo(
                subject="it@example.com",
                org=self.org,
                namespaces=(self.ns, self.trunk, *more),
                roles=(Role.WRITER,),
                is_service_account=False,
                read_user_id=user,
            )
        )
        try:
            yield
        finally:
            set_current_auth(before)

    async def write(self, text: str, *, user: str = "", uri: str = "") -> None:
        """`knowledge.upsert` of `text` at `uri` (the document by default), scoped to the
        repository by its tag, as end user `user` when given."""
        from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
        from server.knowledge.app.writes import handle_knowledge_upsert

        with self.writer(user=user):
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=self.org,
                    namespace=self.ns,
                    source_uri=uri or self.uri,
                    content=text,
                    title="Guide",
                    tags=[f"repo:{self.rid}"],
                )
            )

    async def follow(self) -> Any:
        """The follow pass on the trunk, as `code.refresh` runs it; it must not fail."""
        from server.knowledge.app.anchor_pass import follow_repository

        result = await follow_repository(self.org, self.trunk)
        assert result is not None
        assert not result.errors, result.errors
        return result

    async def marks(self, doc: tuple[str, str] | None = None) -> dict[str, Any]:
        """The open marks of `doc` ((namespace, source_uri); the written document by
        default) by their section's last heading."""
        from server.knowledge.store import document_marks

        doc = doc or (self.ns, self.uri)
        found = await document_marks.open_of_documents(self.org, [doc])
        return {m.section_path[-1]: m for m in found.get(doc, [])}


async def episodes(org: str, ns: str, uri: str) -> list[Any]:
    """The mark episodes of the document `uri` in `ns`, newest first, read from the
    episode table."""
    from server.core.ch import get_client
    from server.knowledge.store import document_marks

    rows = await get_client().query_all(
        f"SELECT * FROM {document_marks.EPISODES} FINAL WHERE org = {{org:String}}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} ORDER BY opened_at DESC",
        {"org": org, "ns": ns, "uri": uri},
    )
    return [document_marks.mark_of(r) for r in rows]


@contextlib.asynccontextmanager
async def anchored_repo(
    org: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str | None]
) -> AsyncIterator[Anchored]:
    """acme/widgets-<tag> registered at its trunk with `files` indexed and the worker on.
    A model completion is recorded and refused, and the block fails if one was asked."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.llm.client import llm_is_fake
    from server.llm.fake import FakeLLMClient
    from server.settings import settings

    assert llm_is_fake(), "the suite runs with LOOM_LLM_PROVIDER=fake"
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    remote = f"https://github.com/acme/widgets-{tag}.git"
    repo = Repo(tmp_path / "widgets")
    cfg = RepoConfig(
        org=org,
        namespace=f"code-widgets-{tag}",
        repo=f"acme/widgets-{tag}",
        git_dir=str(repo.root / ".git"),
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    # The snapshot set above is the registry the handlers read.
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    env = Anchored(
        org,
        repo,
        cfg.namespace,
        repo_tag(remote).removeprefix("repo:"),
        f"km-{tag}",
        f"doc://guide-{tag}",
    )

    async def refused(self: Any, system: str, user: str, **kw: Any) -> Any:
        env.model_calls.append(system)
        raise AssertionError("a living-documents path called a model")

    monkeypatch.setattr(FakeLLMClient, "complete", refused)
    await env.commit(files)
    try:
        yield env
    finally:
        set_registry_repos([], frozenset())
    assert env.model_calls == []
