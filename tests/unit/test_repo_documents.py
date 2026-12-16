"""A repository's Markdown files as documents: the documents leg of the code ingest pass
(`server.code.app.index.repo_documents`) and `code.repo.set_documents`.

The leg runs against a real git repository in a temporary directory and an in-memory
document store that stands in for the knowledge plane's reads and writes: each write
goes through the real `authorship` and `folded_metadata`, so a document here holds the
actor, class, link and date the stored row would.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app.index import gitrepo
from server.code.app.index import repo_documents as leg
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.domain.index import repo_documents as docs
from server.code.domain.index import repos
from server.core.errors import ValidationError
from server.knowledge.app import address_copies, writes
from server.knowledge.store.documents import StoredCopy
from server.observability import audit
from server.operations.base import Role
from server.settings import settings

pytestmark = pytest.mark.asyncio

ORG = "acme"
NS = "code-handbook"
REMOTE = "https://github.com/acme/handbook.git"
RID = docs.repo_id(REMOTE, "acme/handbook")
TEMPLATE = "https://github.com/acme/handbook/blob/{commit}/{path}"
# The committer time of the n-th commit a test makes, one day apart.
_FIRST_DAY = 1_709_294_400  # 2024-03-01T12:00:00Z


def _uri(path: str) -> str:
    return docs.address(RID, path)


class _Budget:
    """A pass budget that ends after `units` checks; None never ends."""

    def __init__(self, units: int | None = None) -> None:
        self.left = units

    def exhausted(self) -> bool:
        if self.left is None:
            return False
        self.left -= 1
        return self.left < 0


class World:
    """One repository, its mirror, the state rows of its code namespace and the
    documents of that namespace."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.src = tmp_path / "src"
        self.src.mkdir()
        self.commits = 0
        self._git("init", "-q", "-b", "main")
        self.cfg = repos.RepoConfig(
            org=ORG,
            namespace=NS,
            repo="acme/handbook",
            git_dir=str(self.src / ".git"),
            git_remote=REMOTE,
            git_branch="main",
            path_prefixes=("",),
            github_token="",
        )
        self.members = [self.cfg]
        self.state: dict[str, dict[str, str]] = {}
        self.docs: dict[str, SimpleNamespace] = {}
        self.calls: Counter[str] = Counter()
        self.pages: list[tuple[str, int]] = []
        self.written: list[str] = []
        self.retired: list[str] = []
        self.audits: list[tuple[str, str, Any]] = []
        self.owed = False
        monkeypatch.setattr(leg, "repo_members", lambda org, repo: self.members)
        for name in ("ls_tree_blobs", "show_file", "last_commit"):
            monkeypatch.setattr(gitrepo, name, self._counted(name, getattr(gitrepo, name)))
        monkeypatch.setattr(address_copies, "page", self._page)
        monkeypatch.setattr(address_copies, "held", self._held)
        monkeypatch.setattr(address_copies, "owed", self._owed)
        monkeypatch.setattr(writes, "handle_knowledge_upsert", self._upsert)
        monkeypatch.setattr(writes, "handle_knowledge_delete", self._delete)
        monkeypatch.setattr(audit, "emit", self._audit)

    # ---- the repository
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
            ["git", *args], cwd=self.src, env=env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        """Write (or, for None, delete) `files` and commit; the new head."""
        for path, text in files.items():
            target = self.src / path
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", f"commit {self.commits}")
        self.commits += 1
        return self.head

    @property
    def head(self) -> str:
        return self._git("rev-parse", "HEAD")

    def blob(self, path: str) -> str:
        return self._git("rev-parse", f"HEAD:{path}")

    # ---- the state rows
    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, str]]:
        assert (org, ns) == (ORG, self.cfg.namespace)
        return {k: dict(v) for k, v in self.state.items()}

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        assert (org, ns) == (ORG, self.cfg.namespace)
        self.state[key] = {"value": value, "detail": detail}

    def option(self, enabled: bool = True, paths: tuple[str, ...] = docs.DEFAULT_PATHS, **kw: Any):
        options = docs.Options(enabled=enabled, paths=paths, **kw)
        self.state[docs.STATE_KEY] = {
            "value": "on" if enabled else "off",
            "detail": options.detail(),
        }

    def digest(self, options: docs.Options) -> str:
        """What the head row records of a pass under `options` and the entry's rules."""
        return options.digest(leg._entry_rules(self.cfg))

    @property
    def brought(self) -> docs.Brought:
        row = self.state.get(docs.HEAD_KEY) or {}
        return docs.brought(row.get("value"), row.get("detail"))

    # ---- the document store
    def _counted(self, name: str, real: Any) -> Any:
        async def call(*args: Any, **kw: Any) -> Any:
            self.calls[name] += 1
            return await real(*args, **kw)

        return call

    async def _page(self, org: str, ns: str, prefix: str, after: str, limit: int) -> list[Any]:
        assert (org, ns) == (ORG, self.cfg.namespace)
        self.calls["page"] += 1
        self.pages.append((after, limit))
        uris = sorted(u for u in self.docs if u.startswith(prefix) and u > after)[:limit]
        out = []
        for uri in uris:
            held = json.loads(self.docs[uri].metadata)
            out.append(
                StoredCopy(
                    source_uri=uri,
                    actor=self.docs[uri].actor,
                    revision=str(held.get("source_revision") or ""),
                    link=str(held.get("source_link") or ""),
                    commit=str(held.get("repo_commit") or ""),
                )
            )
        return out

    async def _held(self, org: str, ns: str, uri: str) -> Any:
        self.calls["held"] += 1
        return self.docs.get(uri)

    async def _owed(self, org: str, ns: str, prefix: str, actor: str) -> bool:
        assert actor == leg.ACTOR and prefix == docs.address_prefix(RID)
        return self.owed

    async def _upsert(
        self, request: Any, *, duplicate_hints: bool = True, review_route: str = "", **kw: Any
    ) -> Any:
        # the mirror writes through its own route, which no text-owner verdict refuses
        assert duplicate_hints is False and review_route == "internal:repo-documents" and not kw
        assert (request.org, request.namespace) == (ORG, self.cfg.namespace)
        stamp = writes.authorship(request)
        self.docs[request.source_uri] = SimpleNamespace(
            source_uri=request.source_uri,
            content=request.content,
            title=request.title,
            tags=list(request.tags),
            metadata=json.dumps(writes.folded_metadata(request)),
            **stamp,
        )
        self.written.append(request.source_uri)
        return SimpleNamespace()

    async def _delete(self, request: Any, **_: Any) -> Any:
        self.retired.append(request.source_uri)
        return SimpleNamespace(deleted=self.docs.pop(request.source_uri, None) is not None)

    async def _audit(self, event: str, **kw: Any) -> str:
        self.audits.append((event, kw["actor"], kw["subject"]))
        return ""

    def caller_document(self, path: str, text: str = "a person's own note") -> None:
        """A document some other writer holds at the address of the file at `path`."""
        self.docs[_uri(path)] = SimpleNamespace(
            source_uri=_uri(path),
            content=text,
            title=path,
            tags=[],
            metadata="{}",
            actor="human:alice@example.com",
            source_class="asserted",
            user_id="-",
        )

    def metadata(self, path: str) -> dict[str, Any]:
        return json.loads(self.docs[_uri(path)].metadata)

    async def run(self, budget: _Budget | None = None) -> CodeIngestResult:
        result = CodeIngestResult()
        self.calls.clear()
        self.written.clear()
        self.retired.clear()
        self.pages.clear()
        await leg.run(self.cfg, self, self.head, budget or _Budget(), result)  # type: ignore[arg-type]
        return result


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    return World(tmp_path, monkeypatch)


_TREE = {
    "README.md": "# Handbook\n\nHow the team works.\n",
    "docs/runbook.md": "# Runbook\n\nRestart the worker, then read its log.\n",
    "docs/design/storage.md": "# Storage\n\nOne table a tenant.\n",
    "src/main.py": "print('not a document')\n",
}


async def test_an_unchanged_head_reads_nothing(world: World) -> None:
    """Fails when a pass at the commit and option the head row records lists the tree,
    reads a stored document or reads a file."""
    world.commit(_TREE)
    world.option()
    await world.run()
    assert sorted(world.docs) == sorted(_uri(p) for p in _TREE if p.endswith(".md"))
    assert world.brought == docs.Brought(
        head=world.head, count=3, left_out=0, digest=world.digest(docs.Options(enabled=True))
    )

    await world.run()
    assert not world.calls and not world.written and not world.retired

    # The leg reads none of the anchor switches: changing them repeats nothing.
    world.option(auto_anchors=False, auto_anchor_exclude=("docs/**",), body_marks="label")
    await world.run()
    assert not world.calls and not world.written and not world.retired

    # A repository whose option was never set costs the one state read and no more.
    world.state.clear()
    world.docs.clear()
    await world.run()
    assert not world.calls and not world.docs and docs.HEAD_KEY not in world.state


async def test_only_files_whose_blob_changed_are_written(world: World) -> None:
    """Fails when a new commit rewrites a file it did not change, or leaves the changed
    file's document at its old text and revision."""
    world.commit(_TREE)
    world.option()
    await world.run()
    untouched = world.docs[_uri("README.md")]

    head = world.commit({"docs/runbook.md": "# Runbook\n\nDrain the queue first.\n"})
    await world.run()

    assert world.written == [_uri("docs/runbook.md")]
    assert world.calls["ls_tree_blobs"] == 1 and world.calls["show_file"] == 1
    assert world.docs[_uri("README.md")] is untouched
    doc = world.docs[_uri("docs/runbook.md")]
    assert doc.content == "# Runbook\n\nDrain the queue first.\n" and doc.title == "Runbook"
    assert doc.actor == leg.ACTOR and doc.source_class == "imported" and doc.user_id == "-"
    assert doc.tags == ["source-kind:repo_file", f"repo:{RID}"]
    assert world.metadata("docs/runbook.md") == {
        "source_kind": "repo_file",
        "source_revision": world.blob("docs/runbook.md"),
        "repo_path": "docs/runbook.md",
        "repo_commit": head,
        # the commit that last changed the file, and its author
        "repo_commit_changed": head,
        "repo_commit_author": "t",
        "media_type": "text/markdown",
        "source_modified_at": datetime.fromtimestamp(_FIRST_DAY + 86_400, UTC).isoformat(),
    }
    assert world.brought.head == head and world.brought.count == 3


async def test_a_pass_a_token_started_still_writes_as_the_leg(world: World) -> None:
    """Fails when a pass that `code.refresh` runs under its caller's token authors the
    documents as that caller, or as that end user."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    set_current_auth(
        AuthInfo(
            subject="alice@example.com",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
            read_user_id="alice",
        )
    )
    try:
        await world.run()
    finally:
        set_current_auth(None)
    doc = world.docs[_uri("README.md")]
    assert (doc.actor, doc.source_class, doc.user_id) == (leg.ACTOR, "imported", "-")


async def test_a_file_gone_from_the_tree_is_retired_only_if_the_leg_wrote_it(
    world: World,
) -> None:
    """Fails when a deleted file's document stays, when a document another writer holds
    under the prefix is retired with it, or when the retirement leaves no audit row."""
    world.commit(_TREE)
    world.option()
    await world.run()
    world.caller_document("notes/kept.md")

    world.commit({"docs/runbook.md": None})
    await world.run()

    assert world.retired == [_uri("docs/runbook.md")] and not world.written
    assert _uri("docs/runbook.md") not in world.docs
    assert world.docs[_uri("notes/kept.md")].actor == "human:alice@example.com"
    assert world.audits == [
        ("knowledge.delete", leg.ACTOR, {"source_uri": _uri("docs/runbook.md")})
    ]
    assert world.brought.count == 2

    # A path the globs no longer select is retired as a deleted one is.
    world.option(paths=("docs/**/*.md",))
    await world.run()
    assert world.retired == [_uri("README.md")]
    assert sorted(world.docs) == [_uri("docs/design/storage.md"), _uri("notes/kept.md")]


async def test_a_path_the_entrys_deny_rules_refuse_is_not_a_document(world: World) -> None:
    """Fails when a selected Markdown file under a line of the entry's ignore file or
    under one of its `exclude` globs becomes or stays a document, when an `exclude` glob
    added at an unchanged commit waits for the next commit, or when the entry's path
    prefixes keep a file outside them from being a document."""
    world.cfg = world.members[0] = dataclasses.replace(world.cfg, path_prefixes=("src/",))
    world.commit(
        {
            **_TREE,
            "drafts/idea.md": "# Idea\n\nNot ready.\n",
            "vendor/lib/README.md": "# A vendored library\n\nText.\n",
        }
    )
    world.option()
    await world.run()
    everything = sorted(_uri(p) for p in (*_TREE, "drafts/idea.md", "vendor/lib/README.md"))
    assert sorted(world.docs) == [u for u in everything if u.endswith(".md")]
    assert world.calls["show_file"] == 5  # no ignore file in the tree: none is read

    # The repository's own lever: a line of its ignore file at the commit.
    world.commit({".loomignore": "# not for readers\ndrafts/\n"})
    await world.run()
    assert world.retired == [_uri("drafts/idea.md")] and not world.written
    assert world.brought.count == 4

    # The operator's lever: an `exclude` glob of the entry, at the same commit.
    world.cfg = world.members[0] = dataclasses.replace(world.cfg, exclude=("vendor/",))
    await world.run()
    assert world.retired == [_uri("vendor/lib/README.md")] and not world.written
    assert sorted(world.docs) == sorted(_uri(p) for p in _TREE if p.endswith(".md"))
    assert world.brought == docs.Brought(
        head=world.head, count=3, digest=world.digest(docs.Options(enabled=True))
    )
    await world.run()
    assert not world.calls

    # A refused path is never written, and is not one of the paths left out.
    world.commit({"vendor/lib/CHANGES.md": "# Changes\n\nText.\n", "drafts/b.md": "# B\n"})
    await world.run()
    assert not world.written and not world.retired and world.brought.left_out == 0


async def test_the_link_comes_from_the_template_with_encoded_segments_and_is_dropped_when_not_https(
    world: World,
) -> None:
    """Fails when a space or `#` of a path reaches the link unencoded, when a `/` of the
    path is encoded, or when a template that is not https stores a link."""
    path = "docs/on call #1.md"
    head = world.commit({path: "# On call\n\nWho to page.\n"})
    world.option(link_template=TEMPLATE)
    await world.run()
    assert world.metadata(path)["source_link"] == (
        f"https://github.com/acme/handbook/blob/{head}/docs/on%20call%20%231.md"
    )
    assert docs.link(
        "https://example.com/{branch}/{path}", branch="release/1.2", path=path, commit=head
    ) == ("https://example.com/release/1.2/docs/on%20call%20%231.md")

    # A changed template is a changed link: the document is written again, once.
    world.option(link_template="http://example.com/{path}")
    await world.run()
    assert world.written == [_uri(path)] and "source_link" not in world.metadata(path)
    await world.run()
    assert not world.calls and not world.written
    for template in ("", "ftp://example.com/{path}", "https:///{path}", "https://u@h/{path}"):
        assert docs.link(template, branch="main", path=path, commit=head) is None


async def test_a_link_template_set_later_reaches_the_documents_already_written(
    world: World,
) -> None:
    """Fails when documents written before the template was set keep no link until
    their file changes, or when the second pass after the change writes them again."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    await world.run()
    assert "source_link" not in world.metadata("README.md")

    head = world.commit({"src/main.py": "print('code only')\n"})
    world.option(link_template=TEMPLATE)
    await world.run()
    assert world.written == [_uri("README.md")]
    assert world.metadata("README.md")["source_link"] == (
        f"https://github.com/acme/handbook/blob/{head}/README.md"
    )

    # The link names the commit the file was read at: a later commit that leaves the
    # file alone leaves its document alone.
    world.commit({"src/main.py": "print('again')\n"})
    await world.run()
    assert not world.written and world.calls["show_file"] == 0


async def test_the_date_is_the_paths_last_commit(world: World) -> None:
    """Fails when a document is dated by the head commit, not by the commit that last
    changed its path."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    head = world.commit({"docs/new.md": "# New\n\nAdded a day later.\n"})
    world.option()
    await world.run()
    first = datetime.fromtimestamp(_FIRST_DAY, UTC).isoformat()
    second = datetime.fromtimestamp(_FIRST_DAY + 86_400, UTC).isoformat()
    assert world.metadata("README.md")["source_modified_at"] == first
    assert world.metadata("docs/new.md")["source_modified_at"] == second
    git_dir = world.cfg.git_dir
    readme = await gitrepo.last_commit(git_dir, head, "README.md")
    added = await gitrepo.last_commit(git_dir, head, "docs/new.md")
    assert readme is not None and readme.time == _FIRST_DAY
    assert added is not None and added.time == _FIRST_DAY + 86_400 and added.sha == head
    assert world.metadata("docs/new.md")["repo_commit_changed"] == head
    assert world.metadata("docs/new.md")["repo_commit_author"] == added.author
    assert await gitrepo.last_commit(git_dir, head, "absent.md") is None
    # A path is a name, never a pattern: `*.md` names no file here.
    assert await gitrepo.last_commit(git_dir, head, "*.md") is None


async def test_a_callers_document_at_the_address_is_not_overwritten(world: World) -> None:
    """Fails when the leg writes over, or retires, a document another writer holds at a
    file's address, whether the page read or the read before the write finds it."""
    world.commit(_TREE)
    world.caller_document("README.md")
    world.option()
    await world.run()
    assert world.docs[_uri("README.md")].content == "a person's own note"
    assert _uri("README.md") not in world.written and world.calls["show_file"] == 2
    assert world.brought.count == 2  # the caller's document is not one of the leg's

    # Taken between the page read and the write: the read before the write refuses.
    world.commit({"docs/late.md": "# Late\n\nText.\n"})
    real_page = address_copies.page

    async def page_then_take(*args: Any) -> list[Any]:
        copies = await real_page(*args)
        world.caller_document("docs/late.md")
        return [c for c in copies if c.source_uri != _uri("docs/late.md")]

    address_copies.page = page_then_take  # type: ignore[assignment]
    try:
        await world.run()
    finally:
        address_copies.page = real_page  # type: ignore[assignment]
    assert world.docs[_uri("docs/late.md")].content == "a person's own note"
    assert not world.written

    # Off: the leg's documents go, the callers' stay.
    world.option(enabled=False)
    await world.run()
    assert sorted(world.docs) == [_uri("README.md"), _uri("docs/late.md")]


async def test_turning_it_off_retires_the_legs_documents(world: World) -> None:
    """Fails when documents stay after the option is turned off, when the tree is read
    to retire them, or when a later pass reads anything."""
    world.commit(_TREE)
    world.option()
    await world.run()
    assert len(world.docs) == 3

    world.option(enabled=False)
    await world.run()
    assert not world.docs and len(world.retired) == 3
    assert world.calls["ls_tree_blobs"] == 0 and world.calls["show_file"] == 0
    assert world.brought == docs.Brought(digest=world.digest(docs.Options(enabled=False)))

    await world.run()
    assert not world.calls

    # An entry that is no longer its repository's trunk keeps no documents either.
    world.option()
    await world.run()
    assert len(world.docs) == 3
    world.members = [SimpleNamespace(namespace="code-handbook-main"), world.cfg]
    await world.run()
    assert not world.docs and world.brought.head == ""


async def test_removing_the_repository_retires_them(world: World) -> None:
    """Fails when the documents or the two state rows are in a namespace or a table the
    purge `code.repo.remove` starts does not cover: the removal erases the repository's
    namespace, and the leg writes nowhere else."""
    from server.erasure.store import census

    world.commit(_TREE)
    world.option()
    await world.run()
    assert {u.split(":", 2)[0] for u in world.docs} == {"repo-doc"}
    # `_upsert` and `set_state` assert the namespace of every write: the entry's own.
    assert {docs.STATE_KEY, docs.HEAD_KEY} <= set(world.state)
    covered = set(census.census_tables("namespace_list"))
    assert {"loom.documents", "loom.chunks"} <= covered
    assert "loom.code_index_state" in census.CODE_INDEX_TABLES


async def test_files_over_the_cap_are_left_out_and_counted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when more files than a source's document bound become documents, when the
    ones left out are not the last in path order, or when their count is not kept."""
    world.commit({f"docs/{name}.md": f"# {name}\n\nText.\n" for name in "abcde"})
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 3)
    world.option()
    await world.run()
    assert sorted(world.docs) == [_uri(f"docs/{name}.md") for name in "abc"]
    assert (world.brought.count, world.brought.left_out) == (3, 2)

    # A file that sorts first takes a place: the last one kept before is retired.
    world.commit({"docs/_first.md": "# First\n\nText.\n"})
    await world.run()
    assert world.written == [_uri("docs/_first.md")] and world.retired == [_uri("docs/c.md")]
    assert (world.brought.count, world.brought.left_out) == (3, 3)


async def test_the_comparison_reads_copies_in_keyset_pages(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the stored documents are read in one unbounded statement, when a page
    starts anywhere but past the last address of the one before, or when a document
    past the first page is compared as missing and written again."""
    world.commit({f"docs/{name}.md": f"# {name}\n\nText.\n" for name in "abcde"})
    world.option()
    await world.run()
    monkeypatch.setattr(leg, "COPIES_PAGE", 2)
    world.commit({"docs/e.md": "# e\n\nChanged.\n"})
    await world.run()
    assert world.pages == [
        ("", 2),
        (_uri("docs/b.md"), 2),
        (_uri("docs/d.md"), 2),
    ]
    assert world.written == [_uri("docs/e.md")] and not world.retired


async def test_the_op_is_audited_and_needs_the_admin_role(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `code.repo.set_documents` is callable below admin, leaves no audit
    row, writes another row than the trunk's `repo_documents`, or stores an option the
    leg cannot run."""
    from server.code.api.models_repos import CodeRepoSetDocumentsInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["code.repo.set_documents"]
    assert op.required_role == Role.ADMIN and op.audit and not op.read_only
    assert op.maturity == "experimental" and op.input_model is CodeRepoSetDocumentsInput
    with pytest.raises(ValueError, match="paths"):
        CodeRepoSetDocumentsInput(org=ORG, namespace=NS, enabled=True, paths=["*.md"] * 21)

    branch = repos.RepoConfig(
        org=ORG,
        namespace="code-handbook-1-2",
        repo="acme/handbook",
        git_dir=world.cfg.git_dir,
        git_remote=REMOTE,
        git_branch="1.2",
        path_prefixes=("",),
        github_token="",
    )

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repos, "configured_repos", lambda: [branch, world.cfg])
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: world)

    def ask(**kw: Any) -> Any:
        return repo_admin.handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=ORG, namespace=NS, **kw)
        )

    out = await ask(enabled=True)
    assert (out.enabled, out.paths, out.link_template) == (True, ["**/*.md"], "")
    assert (out.previous_enabled, out.previous_paths) == (False, ["**/*.md"])
    assert list(world.state) == [docs.STATE_KEY]
    assert world.state[docs.STATE_KEY]["value"] == "on"
    assert docs.parse(world.state[docs.STATE_KEY]["detail"]) == docs.Options(enabled=True)
    out = await ask(enabled=False, paths=[" docs/**/*.md "], link_template=TEMPLATE)
    assert (out.enabled, out.paths, out.link_template) == (False, ["docs/**/*.md"], TEMPLATE)
    assert out.previous_enabled is True
    assert docs.parse(world.state[docs.STATE_KEY]["detail"]) == docs.Options(
        enabled=False, paths=("docs/**/*.md",), link_template=TEMPLATE
    )

    stored = dict(world.state)
    for refused in (
        {"paths": [""]},
        {"paths": ["/abs/*.md"]},
        {"paths": ["x" * 257]},
        {"link_template": "http://example.com/{path}"},
    ):
        with pytest.raises(ValidationError):
            await ask(enabled=True, **refused)
    with pytest.raises(ValidationError, match="trunk code namespace, code-handbook"):
        await repo_admin.handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=ORG, namespace="code-handbook-1-2", enabled=True)
        )
    with pytest.raises(ValidationError) as e:
        await repo_admin.handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=ORG, namespace="code-nope", enabled=True)
        )
    assert e.value.to_detail()["code"] == "NOT_A_REPO"
    assert world.state == stored


async def test_the_listing_row_carries_the_option_and_what_the_pass_left(world: World) -> None:
    """Fails when `code.repos` shows another option than the stored one, another count
    than the last pass left, or the trunk's rows to a caller who cannot read the trunk."""
    from server.code.app.repos import _documents

    world.commit(_TREE)
    world.option(link_template=TEMPLATE)
    await world.run()
    from server.knowledge.domain import mark_notes

    block = _documents(NS, world.state, repo_id=RID, can_enable=False)
    assert block is not None and block.model_dump() == {
        "enabled": True,
        "paths": ["**/*.md"],
        "link_template": TEMPLATE,
        "namespace": NS,
        "count": 3,
        "head": world.head,
        "left_out": 0,
        "auto_anchors": True,
        "auto_anchor_exclude": list(docs.DEFAULT_AUTO_ANCHOR_EXCLUDE),
        "body_marks": "demote",
        "repo_id": RID,
        "can_enable": False,
        "notice": "",
        "enable_effects": mark_notes.documents_enable_effects(NS),
    }
    never_set = _documents(NS, {}, repo_id=RID, can_enable=False)
    assert never_set is not None and never_set.model_dump() == {
        "enabled": False,
        "paths": ["**/*.md"],
        "link_template": "",
        "namespace": NS,
        "count": 0,
        "head": "",
        "left_out": 0,
        "auto_anchors": True,
        "auto_anchor_exclude": list(docs.DEFAULT_AUTO_ANCHOR_EXCLUDE),
        "body_marks": "demote",
        "repo_id": RID,
        "can_enable": False,
        "notice": mark_notes.documents_off_notice(NS, can_enable=False),
        "enable_effects": mark_notes.documents_enable_effects(NS),
    }
    assert _documents(NS, None, repo_id=RID, can_enable=False) is None


async def test_a_glob_selects_markdown_files_by_whole_path() -> None:
    """Fails when `**/` does not match a file at the root, when `*` crosses a directory,
    when a glob matches without regard to case, or when it selects a file that is not
    Markdown."""
    tree = {
        p: "b"
        for p in ("README.md", "docs/a.md", "docs/x/b.MD", "docs/c.txt", "d.markdown", "src/e.md")
    }
    assert list(docs.selected(tree, ("**/*.md",), 10)[0]) == ["README.md", "docs/a.md", "src/e.md"]
    assert list(docs.selected(tree, ("docs/*.md",), 10)[0]) == ["docs/a.md"]
    assert list(docs.selected(tree, ("docs/**",), 10)[0]) == ["docs/a.md", "docs/x/b.MD"]
    assert list(docs.selected(tree, ("*.markdown", "src/?.md"), 10)[0]) == [
        "d.markdown",
        "src/e.md",
    ]
    assert docs.selected(tree, ("**/*",), 2) == ({"README.md": "b", "d.markdown": "b"}, 3)
    assert docs.selected(tree, (), 10) == ({}, 0)


async def test_a_replica_without_the_mirror_clones_again_and_writes_nothing_twice(
    world: World, tmp_path: Path
) -> None:
    """Fails when a pass on a mirror cloned again rewrites or retires a document the
    stored copies already hold: the cache directory is emptied between two passes."""
    world.commit(_TREE)
    cache = tmp_path / "cache"

    def clone() -> None:
        cache.mkdir()
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(world.src), str(cache / "handbook.git")],
            check=True,
            capture_output=True,
        )

    clone()
    world.cfg = world.members[0] = repos.RepoConfig(
        org=ORG,
        namespace=NS,
        repo="acme/handbook",
        git_dir=str(cache / "handbook.git"),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
    )
    world.option()
    await world.run()
    before = dict(world.docs)
    assert len(before) == 3

    # The same commit on a fresh clone, with the head row lost too: the comparison
    # alone decides, and it finds every document current.
    shutil.rmtree(cache)
    clone()
    del world.state[docs.HEAD_KEY]
    await world.run()
    assert not world.written and not world.retired and world.calls["show_file"] == 0
    assert world.docs == before and world.brought.head == world.head

    # A new commit on a mirror cloned once more: only the file it changed is written.
    shutil.rmtree(cache)
    world.commit({"README.md": "# Handbook\n\nNew text.\n"})
    clone()
    await world.run()
    assert world.written == [_uri("README.md")] and not world.retired
    assert {u: d for u, d in world.docs.items() if u != _uri("README.md")} == {
        u: d for u, d in before.items() if u != _uri("README.md")
    }


async def test_a_pass_cut_by_its_budget_resumes_by_comparison(world: World) -> None:
    """Fails when a pass its budget cut advances the head row, when the next pass
    writes a document the cut pass already wrote, or when it never finishes."""
    world.commit({f"docs/{name}.md": f"# {name}\n\nText.\n" for name in "abcde"})
    world.option()

    # One check before the page read, then one before each write: two files land.
    result = await world.run(_Budget(units=3))
    assert world.written == [_uri("docs/a.md"), _uri("docs/b.md")]
    assert result.partial and result.resume == f"{ORG}/{NS}:documents@2/5"
    assert docs.HEAD_KEY not in world.state

    result = await world.run()
    assert world.written == [_uri(f"docs/{name}.md") for name in "cde"]
    assert not result.partial and world.brought.head == world.head and world.brought.count == 5

    # Cut before the page read: nothing is written and the head stays.
    world.commit({"docs/f.md": "# f\n\nText.\n"})
    result = await world.run(_Budget(units=0))
    assert result.partial and not world.written and world.brought.count == 5
    await world.run()
    assert world.written == [_uri("docs/f.md")] and world.brought.count == 6


async def test_the_head_waits_for_a_commit_still_to_be_published(world: World) -> None:
    """Fails when the head row advances while a commit of the leg has not reached
    ClickHouse under the Postgres authority: a page read then would not hold it, and the
    next pass would take the tree as brought over."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    world.owed = True
    await world.run()
    assert world.written == [_uri("README.md")] and docs.HEAD_KEY not in world.state

    world.owed = False
    await world.run()
    assert not world.written and world.brought.head == world.head and world.brought.count == 1


async def test_the_pass_gives_the_leg_the_entries_that_hold_the_option(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry that holds the option is not given to the leg, when one that
    never set it is, when the leg runs before the walk, or when a pass its budget cut
    before the leg names an entry that holds no option."""
    import server.code.store.index as store
    from server.code.app.index import bootstrap, registry, tier_lags
    from server.code.app.index import ingest_pass as w
    from server.code.app.index.pass_budget import RepoPass
    from tests.unit.test_code_ingest_pass_budget import _cfg, _Clock, _wire_run

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    async def fetched(*a: Any, **k: Any) -> bool:
        return True

    class _Repo:
        async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
            assert keys == ["git_head", docs.STATE_KEY]  # one statement reads both rows
            return {k: world.state[k]["value"] for k in keys if k in world.state}

    monkeypatch.setattr(registry, "ensure_registered", nothing)
    monkeypatch.setattr(bootstrap, "restrict_if_restricted", nothing)
    monkeypatch.setattr(w, "fetch_entry", fetched)
    monkeypatch.setattr(w, "_publish_clone_head", nothing)
    monkeypatch.setattr(tier_lags, "publish", nothing)
    monkeypatch.setattr(store, "CodeRepo", _Repo)
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.state["git_head"] = {"value": world.head, "detail": ""}

    async def plan() -> RepoPass:
        made = await w._run_repo(world.cfg, CodeIngestResult())
        assert made is not None
        return made

    assert not (await plan()).documents  # never set
    world.option()
    assert (await plan()).documents
    world.option(enabled=False)
    assert (await plan()).documents  # off: the leg still has documents to retire

    # The pass: the leg after the walk, for the entry that holds the option only.
    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 1000)
    monkeypatch.setattr(settings, "code_ingest_pass_budget_fraction", 0.5)  # 500 s
    monkeypatch.setattr(settings, "code_ingest_walk_budget_share", 0.0)  # one budget
    a, b = _cfg("code-a"), _cfg("code-b")
    plans: dict[str, RepoPass | None] = {
        "code-a": RepoPass(a, object(), "h", "w", False, walk=True),
        "code-b": RepoPass(b, object(), "h", "w", False, walk=True, documents=True),
    }

    async def documents(plan: Any, result: Any, budget: Any) -> None:
        order.append(f"documents:{plan.cfg.namespace}")

    order = _wire_run(monkeypatch, [a, b], plans, _Clock(), cost=100.0)
    monkeypatch.setattr(w, "_documents_leg", documents)
    result = await w.run_pass()
    assert order == [
        "commits:code-a",
        "commits:code-b",
        "walk:code-a",
        "walk:code-b",
        "documents:code-b",
        "post:code-a",
        "post:code-b",
    ]
    assert not result.partial and not result.errors

    # Each unit costs 150 s: the budget ends in the walk, so the leg of the one entry
    # that holds the option is what the next pass is told to continue.
    order = _wire_run(monkeypatch, [a, b], plans, _Clock(), cost=150.0)
    monkeypatch.setattr(w, "_documents_leg", documents)
    result = await w.run_pass()
    assert "documents:code-b" not in order
    assert result.partial and result.resume == "o/code-b:documents"
