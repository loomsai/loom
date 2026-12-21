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
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.document_admission import admitting

pytestmark = pytest.mark.asyncio

ORG = unique_org("repodocs")
REMOTE = "https://github.com/acme/handbook.git"
TEMPLATE = "https://github.com/acme/handbook/blob/{commit}/{path}"
# The remote the entry is edited to: another owner, so another repository id.
MOVED = "https://git.example/acme-renamed/handbook.git"
_FIRST_DAY = 1_709_294_400  # 2024-03-01T12:00:00Z, the first commit's time
RUNBOOK = "# Runbook\n\nRestart the ingest worker, then read its pass log for the cut point.\n"
README = "# Handbook\n\nHow the team reviews a change before it merges.\n"
# Two sections, carriage returns and text outside ASCII: chunks whose places differ.
GUIDE = (
    "# Guide\n\nHow the team ships a change.\n\n## Review\r\n\r\n"
    + "Each change waits for one review before it merges to the trunk. " * 30
    + "\r\n\r\n## Release\n\nThe release café checklist names who signs off on a tag.\n"
)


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

    async def edit(self, uri: str, **switches: bool) -> None:
        """`knowledge.update_metadata` on the trunk's document at `uri`, by a writer of
        the namespace."""
        from server.auth.context import set_current_auth
        from server.auth.jwt import AuthInfo
        from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
        from server.knowledge.app.writes import handle_knowledge_update_metadata
        from server.operations.base import Role

        set_current_auth(
            AuthInfo(
                subject="writer@example.com",
                org=ORG,
                namespaces=(self.trunk,),
                roles=(Role.WRITER,),
                is_service_account=False,
            )
        )
        try:
            await handle_knowledge_update_metadata(
                KnowledgeUpdateMetadataInput(
                    org=ORG, namespace=self.trunk, source_uri=uri, **switches
                )
            )
        finally:
            set_current_auth(None)

    async def add(self, namespace: str, uri: str, content: str) -> None:
        """A document a caller of the API writes, not the leg."""
        from server.knowledge.api.models_knowledge import KnowledgeAddInput
        from server.knowledge.app.writes import handle_knowledge_add

        await handle_knowledge_add(
            KnowledgeAddInput(
                org=ORG, namespace=namespace, source_uri=uri, title=uri, content=content
            )
        )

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

    async def read(self, uri: str, **fields: Any) -> Any:
        """`knowledge.get` of the trunk's document at `uri`, by a reader of the namespace."""
        from server.auth.context import set_current_auth
        from server.auth.jwt import AuthInfo
        from server.knowledge.api.models_knowledge import KnowledgeGetInput
        from server.knowledge.app.document_reads import handle_knowledge_get
        from server.operations.base import Role

        set_current_auth(
            AuthInfo(
                subject="reader@example.com",
                org=ORG,
                namespaces=(self.trunk,),
                roles=(Role.VIEWER,),
                is_service_account=False,
            )
        )
        try:
            return await handle_knowledge_get(
                KnowledgeGetInput(org=ORG, namespace=self.trunk, source_uri=uri, **fields)
            )
        finally:
            set_current_auth(None)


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
        # the commit that added the file
        "source_created_at": changed,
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


async def test_a_repository_files_hits_read_back_by_their_text_ranges(env: Any) -> None:
    """Fails when a hit of a repository file has no `text_range`, or when `knowledge.get`
    with `chars` at that range answers other text than the hit's: a file's sections, its
    carriage returns and its text outside ASCII included."""
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.api.models_knowledge import CharRange

    uri = docs.address(docs.repo_id(REMOTE, "acme/handbook"), "docs/guide.md")
    head = env.repository.commit({"docs/guide.md": GUIDE})
    await env.set_documents(enabled=True, link_template=TEMPLATE)
    await env.run_leg(head)
    queries = ("each change waits for one review", "release café checklist signs off")
    hits = [h for q in queries for h in await env.search(q, env.trunk, []) if h.source_uri == uri]
    assert len({h.text_range.char_start for h in hits if h.text_range}) >= 2, hits
    for hit in hits:
        span = hit.text_range
        assert span is not None, hit
        got = await env.read(uri, chars=CharRange(start=span.char_start, end=span.char_end))
        assert (got.content, got.range.char_start) == (hit.content, span.char_start), hit


async def test_a_changed_remote_leaves_one_document_a_file(env: Any) -> None:
    """Fails when the documents written under the id the entry held before its remote
    changed stay live: a search for a file's text answers the former address at the
    unchanged commit and two documents after the next one. Fails too when the move
    retires a document another writer holds under the former id."""
    from server.code.app.index import repo_documents as leg
    from server.code.domain.index import repo_documents as docs
    from server.code.domain.index.repos import set_registry_repos
    from server.knowledge.app import address_copies

    first = docs.repo_id(REMOTE, "acme/handbook")
    head = env.repository.commit({"README.md": README, "docs/runbook.md": RUNBOOK})
    await env.set_documents(enabled=True)
    await env.run_leg(head)
    theirs = docs.address(first, "notes.md")
    await env.add(env.trunk, theirs, "# Notes\n\nA person's own note on the handbook.\n")

    async def runbooks(text: str) -> list[tuple[str, bool]]:
        """(address, whether it holds `text`) of each hit that is a document of the runbook."""
        hits = await env.search("restart the ingest worker", env.trunk, [])
        return [
            (h.source_uri, text in h.content)
            for h in hits
            if h.source_uri.endswith(":docs/runbook.md")
        ]

    assert await runbooks("pass log") == [(docs.address(first, "docs/runbook.md"), True)]

    env.cfg = dataclasses.replace(env.cfg, git_remote=MOVED)
    set_registry_repos([env.cfg], frozenset())
    rid = docs.repo_id(MOVED, "acme/handbook")
    assert rid and rid != first
    await env.run_leg(head)  # the same commit

    current = [docs.address(rid, "README.md"), docs.address(rid, "docs/runbook.md")]
    assert await runbooks("pass log") == [(current[1], True)]
    # Every document the leg holds in the namespace is under the new id.
    root = docs.ADDRESS_ROOT
    assert await address_copies.outside(ORG, env.trunk, root, "", leg.ACTOR, "", 10) == current
    kept = docs.address_prefix(rid)
    assert await address_copies.outside(ORG, env.trunk, root, kept, leg.ACTOR, "", 10) == []
    for path in ("README.md", "docs/runbook.md"):
        assert await env.document(docs.address(first, path)) is None
    moved = await env.document(current[1])
    assert (moved.actor, moved.tags) == (leg.ACTOR, ["source-kind:repo_file", f"repo:{rid}"])
    person = await env.document(theirs)
    assert person is not None and person.actor != leg.ACTOR and "own note" in person.content
    brought = await env.brought()
    assert (brought.head, brought.count, brought.repo_id) == (head, 2, rid)

    # The next commit changes the file: still one document of it, with the new text.
    changed = env.repository.commit({"docs/runbook.md": RUNBOOK + "\nThen drain the queue.\n"})
    await env.run_leg(changed)
    assert await runbooks("drain the queue") == [(current[1], True)]
    assert await address_copies.outside(ORG, env.trunk, root, "", leg.ACTOR, "", 10) == current


async def test_a_changed_remote_keeps_what_was_set_on_a_files_document(env: Any) -> None:
    """Fails when the document a file gets under the entry's new id loses the `check`
    and `auto_anchors` switches set on its former document, when a file nobody set
    anything on gets one, or when a later pass sets a switch back that was changed on
    the new document."""
    from server.code.domain.index import repo_documents as docs
    from server.code.domain.index.repos import set_registry_repos
    from server.knowledge.store.documents import STICKY_COLUMNS

    def settings_of(doc: Any) -> dict[str, Any]:
        return {c: getattr(doc, c) for c in STICKY_COLUMNS}

    first = docs.repo_id(REMOTE, "acme/handbook")
    head = env.repository.commit({"README.md": README, "docs/runbook.md": RUNBOOK})
    await env.set_documents(enabled=True)
    await env.run_leg(head)
    former = docs.address(first, "docs/runbook.md")
    unset = settings_of(await env.document(former))
    await env.edit(former, check=False, auto_anchors=False)
    held = settings_of(await env.document(former))
    assert held == {**unset, "check_off": 1, "auto_anchors_off": 1}

    env.cfg = dataclasses.replace(env.cfg, git_remote=MOVED)
    set_registry_repos([env.cfg], frozenset())
    rid = docs.repo_id(MOVED, "acme/handbook")
    await env.run_leg(head)  # the same commit

    uri = docs.address(rid, "docs/runbook.md")
    moved = await env.document(uri)
    assert moved is not None and moved.revision == 1 and moved.content == RUNBOOK
    assert settings_of(moved) == held
    assert settings_of(await env.document(docs.address(rid, "README.md"))) == unset
    assert await env.document(former) is None

    # The check is turned on again on the new document, then the file changes: the
    # pass keeps the document's own switches.
    await env.edit(uri, check=True)
    changed = env.repository.commit({"docs/runbook.md": RUNBOOK + "\nThen drain the queue.\n"})
    await env.run_leg(changed)
    again = await env.document(uri)
    assert again is not None and "drain the queue" in again.content
    assert settings_of(again) == {**unset, "auto_anchors_off": 1}


async def test_a_former_document_an_erasure_waits_on_gives_no_setting(env: Any) -> None:
    """Fails when the document a file gets under the entry's new id takes a switch from
    its former document while a waiting row of `loom.erasure_hold_waits` names that
    document and no legal hold covers it, when a file whose former document no erasure
    waits on loses its switch, or when either former document stays once the pass
    ends."""
    from server.code.domain.index import repo_documents as docs
    from server.code.domain.index.repos import set_registry_repos
    from server.erasure.app import hold_waits
    from server.erasure.store import hold_waits as waits_store
    from server.knowledge.store.documents import STICKY_COLUMNS

    def settings_of(doc: Any) -> dict[str, Any]:
        return {c: getattr(doc, c) for c in STICKY_COLUMNS}

    first = docs.repo_id(REMOTE, "acme/handbook")
    head = env.repository.commit({"README.md": README, "docs/runbook.md": RUNBOOK})
    await env.set_documents(enabled=True)
    await env.run_leg(head)
    owed, free = (docs.address(first, path) for path in ("docs/runbook.md", "README.md"))
    unset = settings_of(await env.document(owed))
    for uri in (owed, free):
        await env.edit(uri, check=False)
    # An erasure skipped the runbook's document under a hold that is released since.
    erasure = str(uuid.uuid4())
    held = {owed: (1,)}
    assert await hold_waits.record_waits(ORG, env.trunk, erasure, "user_id", held, reference="")
    try:
        env.cfg = dataclasses.replace(env.cfg, git_remote=MOVED)
        set_registry_repos([env.cfg], frozenset())
        rid = docs.repo_id(MOVED, "acme/handbook")
        await env.run_leg(head)  # the same commit

        new = await env.document(docs.address(rid, "docs/runbook.md"))
        assert new is not None and new.revision == 1 and settings_of(new) == unset
        carried = settings_of(await env.document(docs.address(rid, "README.md")))
        assert carried == {**unset, "check_off": 1}
        assert await env.document(owed) is None and await env.document(free) is None
    finally:  # no release pass of another test finds the row waiting
        rows = await waits_store.stored_rows(ORG, env.trunk, erasure, [owed])
        done = hold_waits._done_row(rows[owed], datetime.now(UTC).replace(tzinfo=None))
        await waits_store.write([done])


@pytest.fixture
def unmerged(ch_client: Any) -> Iterator[Any]:
    """The ClickHouse client, with the background merges of `loom.documents` stopped for
    the test: every version the test writes stays on disk, so a read that picks a row
    before the newest version of its address is chosen sees the older one."""
    ch_client.command("SYSTEM STOP MERGES loom.documents")
    try:
        yield ch_client
    finally:
        ch_client.command("SYSTEM START MERGES loom.documents")


async def test_the_read_outside_a_kept_prefix_lists_the_legs_live_documents_in_pages(
    env: Any, unmerged: Any
) -> None:
    """Fails when the read of the leg's documents outside a kept prefix returns one
    under that prefix, a retired one, one another writer holds or took over, or one of
    another namespace or of another org, when it is not in address order, or when its
    second page does not start past the last address of the first."""
    from server.code.app.index import repo_documents as leg
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import address_copies, writes
    from server.knowledge.store import documents as documents_repo

    rid = docs.repo_id(REMOTE, "acme/handbook")
    other_rid = docs.repo_id(MOVED, "acme/handbook")
    names = ("a", "b", "gone", "taken")
    files = {f"docs/{name}.md": f"# {name}\n\nText of {name}.\n" for name in names}
    head = env.repository.commit({"README.md": README, **files})
    await env.set_documents(enabled=True)
    await env.run_leg(head)
    # Retired by the leg, so its newest version is a tombstone the leg wrote.
    await env.run_leg(env.repository.commit({"docs/gone.md": None}))
    assert await env.document(docs.address(rid, "docs/gone.md")) is None
    # Taken over: the leg's live version, then a newer live one of another writer. The
    # row is built in the store, since a caller's write of new text there is refused.
    taken = docs.address(rid, "docs/taken.md")
    written = await env.document(taken)
    assert written is not None and written.actor == leg.ACTOR
    theirs = documents_repo.build_document_row(
        written,
        version=documents_repo.version_past(written.version),
        actor="human:alice@example.com",
        source_class="asserted",
    )
    await documents_repo.insert_one(theirs, admission=admitting(theirs), over=written.version)
    held = await env.document(taken)
    assert held is not None and held.actor == "human:alice@example.com"
    # Both versions are on disk: the leg's live one under the other writer's.
    stored = unmerged.query(
        "SELECT actor, superseded_at IS NULL FROM loom.documents WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String} ORDER BY version",
        parameters={"org": ORG, "ns": env.trunk, "uri": taken},
    ).result_rows
    assert [tuple(r) for r in stored] == [(leg.ACTOR, 1), ("human:alice@example.com", 1)]
    # Another writer's, under the same id and under another.
    await env.add(env.trunk, docs.address(rid, "notes.md"), "# Notes\n\nA person's note.\n")
    await env.add(env.trunk, docs.address(other_rid, "notes.md"), "# Notes\n\nAnother note.\n")
    # The leg's own, at one of the same addresses: in another namespace of the org, and
    # in the namespace of the same name in another org.
    elsewhere = f"{env.trunk}-elsewhere"
    other_org = unique_org("repodocs-other")
    for org, namespace in ((ORG, elsewhere), (other_org, env.trunk)):
        with leg._as_pipeline():
            await writes.handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=org,
                    namespace=namespace,
                    source_uri=docs.address(rid, "README.md"),
                    content=README,
                    title="Handbook",
                    source_class="imported",
                ),
                duplicate_hints=False,
                review_route="internal:repo-documents",
            )
        there = await address_copies.held(org, namespace, docs.address(rid, "README.md"))
        assert there is not None and there.actor == leg.ACTOR

    async def read(
        keep: str, after: str = "", limit: int = 10, ns: str = env.trunk, org: str = ORG
    ) -> list[str]:
        return await address_copies.outside(
            org, ns, docs.ADDRESS_ROOT, keep, leg.ACTOR, after, limit
        )

    live = [docs.address(rid, path) for path in ("README.md", "docs/a.md", "docs/b.md")]
    assert await read("") == live
    assert await read(docs.address_prefix(other_rid)) == live
    assert await read(docs.address_prefix(rid)) == []
    assert await read(docs.address(rid, "docs/")) == live[:1]  # any prefix is kept whole
    assert await read("", limit=2) == live[:2]
    assert await read("", after=live[1], limit=2) == live[2:]
    assert await read("", after=live[2]) == []
    assert await read("", ns=elsewhere) == [docs.address(rid, "README.md")]
    assert await read("", org=other_org) == [docs.address(rid, "README.md")]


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


async def test_a_window_leaves_out_the_scoped_repositorys_documents_dated_outside_it(
    env: Any,
) -> None:
    """Fails when the repository's documents join a search under a code scope whatever
    its `since` and `until`: `search.query` merges them into its knowledge section, which
    a window keeps to the documents dated inside it, a file's by its last commit."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import repo_docs
    from server.operations.base import Role

    uri = docs.address(docs.repo_id(REMOTE, "acme/handbook"), "docs/runbook.md")
    head = env.repository.commit({"docs/runbook.md": RUNBOOK})
    await env.set_documents(enabled=True)
    await env.run_leg(head)
    home = f"handbook-home-{os.urandom(3).hex()}"
    committed = datetime.fromtimestamp(_FIRST_DAY, UTC)
    day = timedelta(days=1)

    async def found(**window: datetime) -> set[str]:
        set_current_auth(
            AuthInfo(
                subject="reader@example.com",
                org=ORG,
                namespaces=(home, env.trunk),
                roles=(Role.VIEWER,),
                is_service_account=False,
            )
        )
        try:
            out = await repo_docs.knowledge_with_repo_docs(
                KnowledgeSearchInput(
                    org=ORG,
                    namespace=home,
                    query="restart the ingest worker",
                    top_k=5,
                    namespace_scope="this",
                    **window,
                ),
                repo_namespace=env.trunk,
            )
        finally:
            set_current_auth(None)
        return {h.source_uri for h in out.results}

    assert uri in await found()
    assert uri in await found(since=committed - day, until=committed + day)
    assert uri in await found(since=committed, until=committed)
    assert uri not in await found(since=committed + day)
    assert uri not in await found(until=committed - day)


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


async def _collection(env: _Env, name: str) -> str:
    """A collection of the org, created by an admin of the repository's trunk."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.identity.api.models_collections import CollectionCreateInput
    from server.identity.app.collections import handle_collection_create
    from server.operations.base import Role

    col = f"col-{name}-{os.urandom(3).hex()}"
    set_current_auth(
        AuthInfo(
            subject="maintainer@example.com",
            org=ORG,
            namespaces=(col, env.trunk),
            roles=(Role.WRITER, Role.ADMIN),
            is_service_account=False,
        )
    )
    try:
        await handle_collection_create(CollectionCreateInput(org=ORG, namespace=col))
    finally:
        set_current_auth(None)
    return col


SITE = "https://docs.example.com/{doc_path}"
SETUP = "# Setup\n\nInstall the ferret scheduler before the first deploy.\n"


async def test_documents_written_into_a_collection_are_read_there_and_come_back(
    env: Any,
) -> None:
    """Fails when a collection target leaves a document in the trunk, when the collection's
    search does not find a file with its site link, path facets and creation date, when
    clearing the target leaves a document in the collection or none in the trunk, or when
    either move retires another repository's document in the collection."""
    from server.code.app.index import repo_documents as leg
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.app import address_copies

    rid = docs.repo_id(REMOTE, "acme/handbook")
    prefix = docs.address_prefix(rid)
    col = await _collection(env, "handbook")
    other = docs.address("0123456789", "notes.md")
    await env.add(col, other, "# Notes\n\nAnother repository's note on the ferret scheduler.\n")
    env.repository.commit({"README.md": README})
    head = env.repository.commit({"docs/src/a/README.md": RUNBOOK, "docs/src/a/setup.md": SETUP})

    out = await env.set_documents(
        enabled=True,
        link_template=SITE,
        collection=col,
        link_strip_prefix="docs/src/",
        link_extension=".html",
        link_index_names=["README"],
        path_tag_segments=2,
    )
    assert (out.collection, out.previous_collection, out.path_tag_segments) == (col, "", 2)
    await env.run_leg(head)

    assert await address_copies.page(ORG, env.trunk, prefix, "", 10) == []
    placed = await address_copies.page(ORG, col, prefix, "", 10)
    assert [c.source_uri for c in placed] == [
        docs.address(rid, "README.md"),
        docs.address(rid, "docs/src/a/README.md"),
        docs.address(rid, "docs/src/a/setup.md"),
    ]
    hits = await env.search("install the ferret scheduler", col, [])
    (hit,) = [h for h in hits if h.source_uri == docs.address(rid, "docs/src/a/setup.md")]
    assert hit.source_link == "https://docs.example.com/a/setup.html"
    assert set(hit.tags) == {"source-kind:repo_file", f"repo:{rid}", "path:a"}
    held = await address_copies.held(ORG, col, docs.address(rid, "docs/src/a/README.md"))
    assert held is not None and held.actor == leg.ACTOR
    metadata = json.loads(held.metadata)
    assert metadata["source_link"] == "https://docs.example.com/a/index.html"
    added = datetime.fromtimestamp(_FIRST_DAY + 86_400, UTC).isoformat()
    assert (metadata["source_created_at"], metadata["repo_path_segments"]) == (added, "2")
    brought = await env.brought()
    assert (brought.namespace, brought.leaving, brought.dated) == (col, (), True)

    # The target cleared: one pass takes the documents out of the collection and writes
    # them in the trunk, and the other repository's document stays.
    await env.set_documents(enabled=True, link_template=SITE, collection="")
    await env.run_leg(head)
    assert await address_copies.page(ORG, col, prefix, "", 10) == []
    back = await address_copies.page(ORG, env.trunk, prefix, "", 10)
    assert [c.source_uri for c in back] == [c.source_uri for c in placed]
    assert await address_copies.held(ORG, col, other) is not None
    brought = await env.brought()
    assert (brought.namespace, brought.leaving) == ("", ())


async def test_a_repository_with_documents_in_a_collection_is_removed_only_once_they_left(
    env: Any,
) -> None:
    """Fails when `code.repo.remove` retires a repository whose documents are in a
    collection, which its erasure would leave behind, still refuses it once the
    documents are off and a pass took them out, or leaves the set's card in the
    collection for the erasure of its namespace to miss."""
    from server.code.api.models_repos import CodeRepoRemoveInput
    from server.code.app import repo_admin
    from server.code.domain.index import repo_documents as docs
    from server.core.ch import sequential_reads
    from server.core.errors import PreconditionFailedError
    from server.knowledge.app import address_copies
    from server.knowledge.store import catalog as catalog_store

    rid = docs.repo_id(REMOTE, "acme/handbook")
    col = await _collection(env, "removal")
    head = env.repository.commit({"README.md": README})
    await env.set_documents(enabled=True, collection=col, description="The team handbook")
    await env.run_leg(head)
    assert len(await address_copies.page(ORG, col, docs.address_prefix(rid), "", 10)) == 1

    remove = CodeRepoRemoveInput(org=ORG, namespace=env.trunk, confirm=env.trunk)
    with pytest.raises(PreconditionFailedError) as refused:
        await repo_admin.handle_code_repo_remove(remove)
    assert refused.value.to_detail()["code"] == "DOCUMENTS_PLACED"

    # Off: still refused until a pass takes the documents out of the collection.
    await env.set_documents(enabled=False)
    with pytest.raises(PreconditionFailedError):
        await repo_admin.handle_code_repo_remove(remove)
    await env.run_leg(head)
    assert await address_copies.page(ORG, col, docs.address_prefix(rid), "", 10) == []
    assert (await env.brought()).leaving == ()
    await repo_admin._require_retirable(env.cfg)
    await repo_admin._take_back_card(env.cfg)
    here, there = (col, f"repo:{rid}", ""), (env.trunk, f"repo:{rid}", "")
    with sequential_reads():
        cards = await catalog_store.read_cards(ORG, [here, there])
    assert cards[here]["description"] == "" and cards[there]["description"] == "The team handbook"


async def test_a_collection_the_maintainer_does_not_administer_reads_as_a_missing_one(
    env: Any,
) -> None:
    """Fails when `code.repo.set_documents` answers a maintainer of the repository who is
    not an admin of a collection otherwise than it answers a name no collection holds,
    or stores that collection."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.errors import NotFoundError
    from server.operations.base import Role

    col = await _collection(env, "restricted")
    unknown = f"col-unknown-{os.urandom(3).hex()}"
    set_current_auth(
        AuthInfo(
            subject="other-maintainer@example.com",
            org=ORG,
            namespaces=(env.trunk,),
            roles=(Role.WRITER, Role.ADMIN),
            is_service_account=False,
        )
    )
    answers = []
    try:
        for name in (col, unknown):
            with pytest.raises(NotFoundError) as missing:
                await env.set_documents(enabled=True, collection=name)
            answers.append(json.dumps(missing.value.to_detail()).replace(name, "<name>"))
    finally:
        set_current_auth(None)
    assert answers[0] == answers[1]
    assert "<name>" in answers[0]
    assert (await env.set_documents(enabled=False)).collection == ""
