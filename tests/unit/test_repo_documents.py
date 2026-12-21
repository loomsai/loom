"""A repository's Markdown files as documents: the documents leg of the code ingest pass
(`server.code.app.index.repo_documents`) and `code.repo.set_documents`.

The leg runs against a real git repository in a temporary directory and an in-memory
document store that stands in for the knowledge plane's reads and writes: each write
goes through the real `authorship` and `folded_metadata`, so a document here holds the
actor, class, link and date the stored row would, the revision its write numbered and
the settings a text write keeps (`STICKY_COLUMNS`: from the live document at its
address, else from the document the write names as `moved_from`).
With a counter (`counted`), the stand-in writes count as the stores do under the
Postgres authority: the real early refusal before a write, and the real counter
statement's arguments against the statement's own predicate.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import os
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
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
from server.core import instances, org_quota, usage_counts
from server.core.errors import (
    HoldsUnreadableError,
    LegalHoldError,
    QuotaExceededError,
    ValidationError,
)
from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
from server.knowledge.app import address_copies, document_removals, legal_holds, sources, writes
from server.knowledge.domain.legal_holds import EMPTY, HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.sources import MAX_DOCUMENTS_MIGRATION, REPO_DOCUMENTS_ACTOR
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store.documents import STICKY_COLUMNS, StoredCopy
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from server.workers import pass_context
from tests.unit.test_knowledge_delete_looks_again import URI, _upsert
from tests.unit.test_knowledge_write_claims import _Claimed

pytestmark = pytest.mark.asyncio

ORG = "acme"
NS = "code-handbook"
REMOTE = "https://github.com/acme/handbook.git"
RID = docs.repo_id(REMOTE, "acme/handbook")
TEMPLATE = "https://github.com/acme/handbook/blob/{commit}/{path}"
# The remote the entry is edited to, and the id it then holds.
MOVED = "https://git.example/acme-renamed/handbook.git"
MOVED_RID = docs.repo_id(MOVED, "acme/handbook")
# An id the namespace's entry held before, and one it never held.
FORMER_RID = docs.repo_id("https://git.example/acme/handbook.git", "acme/handbook")
OTHER_RID = docs.repo_id("https://git.example/acme/notes.git", "acme/notes")
# The committer time of the n-th commit a test makes, one day apart.
_FIRST_DAY = 1_709_294_400  # 2024-03-01T12:00:00Z
# A document nobody set anything on.
_UNSET: dict[str, Any] = {
    "auto_anchors_off": 0,
    "hidden_visible": [],
    "hidden_visible_by": "",
    "hidden_visible_at": None,
    "hidden_reviewed": [],
    "check_off": 0,
    "protected_by": "",
    "protected_at": None,
    "protected_channel": "",
}
assert tuple(_UNSET) == STICKY_COLUMNS
_SET_AT = datetime(2026, 1, 2, 3, 4, 5)
_PASSAGE = "ab" * 32
# What a person or an agent sets on a document, by setting.
_SETTINGS: dict[str, dict[str, Any]] = {
    "check": {"check_off": 1},
    "auto_anchors": {"auto_anchors_off": 1},
    "protection": {
        "protected_by": "human:alice@example.com",
        "protected_at": _SET_AT,
        "protected_channel": "http",
    },
    "hidden_text": {
        "hidden_visible": [_PASSAGE],
        "hidden_visible_by": "human:alice@example.com",
        "hidden_visible_at": _SET_AT,
        "hidden_reviewed": [_PASSAGE],
    },
}


# The leg's reader of the former documents that give their settings: a `World` stands in
# for it, and a case that runs the reader itself puts it back.
_UNHELD = address_copies.unheld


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


class _Counter:
    """An org's count of live documents under the Postgres authority: the counter
    statement's answer (`usage_counts.USAGE_ANSWER`) for one org, its predicate
    (`usage_counts.apply_ctes`) applied to one sum."""

    def __init__(self) -> None:
        self.n = self.peak = 0

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        [org], _shards, [delta], [cap], retiring, _unit = args
        applied = cap is None or delta - retiring <= 0 or self.n + delta - retiring <= cap
        answer = {
            "org": org,
            "n": self.n,
            "counted_at": datetime(2026, 1, 1, tzinfo=UTC),
            "cap": cap,
            "delta": delta,
            "retiring": retiring,
            "applied": applied,
        }
        if applied:
            self.n += delta
            self.peak = max(self.peak, self.n)
        return [answer]

    async def read(self, org: str, unit: str) -> int | None:
        return self.n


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
        # The state rows of the repository's other entries, by namespace.
        self.states: dict[str, dict[str, dict[str, str]]] = {}
        self.docs: dict[str, SimpleNamespace] = {}
        # The documents of every other namespace, by namespace: the collections.
        self.elsewhere: dict[str, dict[str, SimpleNamespace]] = {}
        # (namespace, address) of each write and each retirement, in order.
        self.where: list[tuple[str, str, str]] = []
        # The collections that take no documents (deleted, inactive, a person's own).
        self.closed: set[str] = set()
        # (namespace, address) a legal hold covers outside the trunk, and the newest
        # version of each such namespace's holds.
        self.holds_in: set[tuple[str, str]] = set()
        self.holds_versions: dict[str, int] = {}
        # (namespace, prefix) of each `owed` read.
        self.owed_reads: list[tuple[str, str]] = []
        self.calls: Counter[str] = Counter()
        self.pages: list[tuple[str, int]] = []
        self.reads: list[list[str]] = []  # the addresses each read before a write names
        self.moved_from: dict[str, str] = {}  # address written -> the one it replaces
        self.versions = itertools.count(1)
        self.written: list[str] = []
        self.retired: list[str] = []
        self.audits: list[tuple[str, str, Any]] = []
        self.owed = False
        self.holds: set[str] = set()  # the addresses a legal hold covers
        self.holds_unread = False  # the namespace's holds cannot be read
        self.holds_version = 0  # the newest version of the namespace's holds
        self.holds_version_reads = 0
        self.held_set_reads = 0
        # the deferral records written: address -> (source name, hold numbers, change id,
        # actor), and the addresses each `deferred_uris` read answered
        self.deferrals: dict[str, tuple[str, tuple[int, ...], str, str]] = {}
        # the same, by (namespace, address), of the records outside the trunk
        self.deferrals_in: dict[tuple[str, str], tuple[str, tuple[int, ...], str, str]] = {}
        self.deferral_reads = 0
        self.counter: _Counter | None = None  # set by `counted`
        # The live processes' heartbeats, or what their read raises: every one runs the
        # documents bound's gate migration unless a test says otherwise.
        self.live: list[dict[str, Any]] | Exception = [{"schema_version": MAX_DOCUMENTS_MIGRATION}]
        self.fleet_reads = 0
        monkeypatch.setattr(instances, "read_live", self._live)
        monkeypatch.setattr(leg, "get_client", lambda: None)
        monkeypatch.setattr(leg, "repo_members", lambda org, repo: self.members)
        for name in ("ls_tree_blobs", "show_file", "last_commit", "first_commits"):
            monkeypatch.setattr(gitrepo, name, self._counted(name, getattr(gitrepo, name)))
        monkeypatch.setattr(sources, "place_refusal", self._place_refusal)
        monkeypatch.setattr(address_copies, "page", self._page)
        monkeypatch.setattr(address_copies, "outside", self._former)
        monkeypatch.setattr(address_copies, "held", self._held)
        monkeypatch.setattr(address_copies, "held_at", self._held_at)
        monkeypatch.setattr(address_copies, "unheld", self._unheld)
        monkeypatch.setattr(address_copies, "owed", self._owed)
        monkeypatch.setattr(writes, "handle_knowledge_upsert", self._upsert)
        monkeypatch.setattr(writes, "handle_knowledge_delete", self._delete)
        monkeypatch.setattr(audit, "emit", self._audit)
        monkeypatch.setattr(legal_holds, "holds_version", self._holds_version)
        monkeypatch.setattr(legal_holds, "held_set", self._held_set)
        monkeypatch.setattr(legal_holds, "held_documents", self._held_documents)
        monkeypatch.setattr(document_removals, "deferred_uris", self._deferred_uris)
        monkeypatch.setattr(document_removals, "defer_restorable", self._defer_restorable)

    async def _live(self, _ch: Any, **_: Any) -> list[dict[str, Any]]:
        self.fleet_reads += 1
        if isinstance(self.live, Exception):
            raise self.live
        return self.live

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

    def commit(self, files: Mapping[str, str | None]) -> str:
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
        assert org == ORG
        state = self.state if ns == self.cfg.namespace else self.states.get(ns, {})
        return {k: dict(v) for k, v in state.items()}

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
    def space(self, ns: str) -> dict[str, SimpleNamespace]:
        """The documents of `ns`: the trunk's are `docs`."""
        return self.docs if ns == self.cfg.namespace else self.elsewhere.setdefault(ns, {})

    def _is_held(self, ns: str, uri: str) -> bool:
        return uri in self.holds if ns == self.cfg.namespace else (ns, uri) in self.holds_in

    async def _place_refusal(self, org: str, ns: str) -> ValidationError | None:
        assert org == ORG
        self.calls["place_refusal"] += 1
        return (
            ValidationError("not active", code="NAMESPACE_INACTIVE") if ns in self.closed else None
        )

    def _counted(self, name: str, real: Any) -> Any:
        async def call(*args: Any, **kw: Any) -> Any:
            self.calls[name] += 1
            return await real(*args, **kw)

        return call

    async def _page(self, org: str, ns: str, prefix: str, after: str, limit: int) -> list[Any]:
        assert org == ORG
        self.calls["page"] += 1
        self.pages.append((after, limit))
        space = self.space(ns)
        uris = sorted(u for u in space if u.startswith(prefix) and u > after)[:limit]
        out = []
        for uri in uris:
            held = json.loads(space[uri].metadata)
            out.append(
                StoredCopy(
                    source_uri=uri,
                    actor=space[uri].actor,
                    revision=str(held.get("source_revision") or ""),
                    link=str(held.get("source_link") or ""),
                    commit=str(held.get("repo_commit") or ""),
                    created=str(held.get("source_created_at") or ""),
                    path_segments=str(held.get(docs.PATH_SEGMENTS_KEY) or ""),
                )
            )
        return out

    async def _former(
        self, org: str, ns: str, prefix: str, keep: str, actor: str, after: str, limit: int
    ) -> list[str]:
        assert org == ORG
        self.calls["former"] += 1
        return sorted(
            uri
            for uri, doc in self.space(ns).items()
            if uri.startswith(prefix)
            and not (keep and uri.startswith(keep))
            and doc.actor == actor
            and uri > after
        )[:limit]

    async def _held(self, org: str, ns: str, uri: str) -> Any:
        self.calls["held"] += 1
        return self.space(ns).get(uri)

    async def _held_at(self, org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        assert org == ORG
        self.calls["held"] += 1
        self.reads.append(list(uris))
        space = self.space(ns)
        return {uri: space[uri] for uri in uris if uri in space}

    async def _unheld(self, org: str, ns: str, uris: list[str]) -> list[str]:
        assert org == ORG
        self.calls["unheld"] += 1
        if self.holds_unread:
            return []
        return [uri for uri in uris if not self._is_held(ns, uri)]

    async def _holds_version(self, org: str, namespaces: Sequence[str]) -> int:
        assert org == ORG
        self.holds_version_reads += 1
        return max(
            self.holds_version if ns == self.cfg.namespace else self.holds_versions.get(ns, 0)
            for ns in namespaces
        )

    async def _held_set(self, org: str, ns: str) -> HeldSet:
        """The namespace's held set, which `_held_documents` answers by `holds` alone."""
        assert org == ORG
        self.held_set_reads += 1
        if self.holds_unread:
            raise HoldsUnreadable("the holds cannot be read")
        return EMPTY

    async def _held_documents(
        self, org: str, ns: str, uris: Sequence[str], **_: Any
    ) -> dict[str, tuple[int, ...]]:
        assert org == ORG
        if self.holds_unread:
            raise HoldsUnreadable("the holds cannot be read")
        return {uri: (3,) for uri in uris if self._is_held(ns, uri)}

    async def _deferred_uris(self, org: str, ns: str, *, source_name: str) -> set[str]:
        self.deferral_reads += 1
        if ns != self.cfg.namespace:
            return {
                u
                for (at, u), (name, *_) in self.deferrals_in.items()
                if (at, name) == (ns, source_name)
            }
        return {uri for uri, (name, *_) in self.deferrals.items() if name == source_name}

    async def _defer_restorable(
        self,
        org: str,
        ns: str,
        held: dict[str, tuple[int, ...]],
        *,
        cause: str,
        source_name: str,
        pass_id: str,
        actor: str,
        decided: Decided,
        change_id: str = "",
    ) -> int:
        assert (org, cause) == (ORG, "store_retired") and pass_id
        # The commit's file listing decided it; its size is not recorded.
        assert decided == Decided("listing")
        for uri, nos in held.items():
            record = (source_name, nos, change_id, actor)
            if ns == self.cfg.namespace:
                self.deferrals[uri] = record
            else:
                self.deferrals_in[(ns, uri)] = record
        return len(held)

    async def _count(self, delta: int, uri: str) -> None:
        """The commit's counter statement, for a write that changes the org's live
        documents by `delta`."""
        if self.counter is not None:
            await usage_counts.apply(self.counter, ORG, org_quota.DOCUMENTS, delta, key=uri)

    async def _owed(self, org: str, ns: str, prefix: str, actor: str) -> bool:
        # in the trunk, a commit under any id the namespace's entry held, not only the
        # current one
        assert actor == leg.ACTOR
        assert prefix == docs.ADDRESS_ROOT if ns == self.cfg.namespace else prefix != ""
        self.owed_reads.append((ns, prefix))
        return self.owed

    async def _upsert(
        self,
        request: Any,
        *,
        duplicate_hints: bool = True,
        review_route: str = "",
        moved_from: Any = None,
        **kw: Any,
    ) -> Any:
        # the mirror writes through its own route, which no text-owner verdict refuses
        assert duplicate_hints is False and review_route == "internal:repo-documents" and not kw
        assert request.org == ORG
        space = self.space(request.namespace)
        stamp = writes.authorship(request)
        prior = space.get(request.source_uri)
        if moved_from is not None:
            self.moved_from[request.source_uri] = moved_from.source_uri
        kept = prior if prior is not None else moved_from  # as `commit_text` keeps them
        if self.counter is not None:  # the early refusal, then the commit's check
            await org_quota.refuse(ORG, org_quota.DOCUMENTS, 0 if prior else 1)
            await self._count(0 if prior else 1, request.source_uri)
        space[request.source_uri] = SimpleNamespace(
            source_uri=request.source_uri,
            content=request.content,
            title=request.title,
            tags=list(request.tags),
            metadata=json.dumps(writes.folded_metadata(request)),
            revision=(prior.revision if prior else 0) + 1,
            version=next(self.versions),
            **(_settings_of(kept) if kept is not None else _UNSET),
            **stamp,
        )
        self.written.append(request.source_uri)
        self.where.append(("write", request.namespace, request.source_uri))
        return SimpleNamespace()

    async def _delete(self, request: Any, **_: Any) -> Any:
        """As `knowledge.delete`: a held document is refused, and one at another live
        revision than the request names is kept and answered as a conflict."""
        uri = request.source_uri
        if self.holds_unread:
            raise HoldsUnreadableError("the holds cannot be read")
        if self._is_held(request.namespace, uri):
            raise LegalHoldError("held", held=[uri], held_count=1)
        space = self.space(request.namespace)
        doc = space.get(uri)
        named = request.expected_revision
        # no value names a live document at revision 0 (`write_outcome.guard`)
        if doc is not None and named is not None and (named == 0 or doc.revision != named):
            return SimpleNamespace(deleted=False, conflict=True)
        self.retired.append(uri)
        self.where.append(("retire", request.namespace, uri))
        if space.pop(uri, None) is None:
            return SimpleNamespace(deleted=False, conflict=False)
        await self._count(-1, uri)
        return SimpleNamespace(deleted=True, conflict=False)

    async def _audit(self, event: str, **kw: Any) -> str:
        self.audits.append((event, kw["actor"], kw["subject"]))
        return ""

    def caller_document(
        self, path: str, text: str = "a person's own note", *, rid: str = RID
    ) -> str:
        """A document some other writer holds at the address of the file at `path`
        under `rid`; its address."""
        uri = docs.address(rid, path)
        self.docs[uri] = SimpleNamespace(
            source_uri=uri,
            content=text,
            title=path,
            tags=[],
            metadata="{}",
            actor="human:alice@example.com",
            source_class="asserted",
            user_id="-",
            revision=1,
            version=next(self.versions),
            **_UNSET,
        )
        return uri

    def leg_document(self, rid: str, path: str, *, ns: str = "") -> str:
        """A document the leg wrote for the file at `path` while the namespace's entry
        held `rid`, in the trunk or in `ns`; its address."""
        uri = docs.address(rid, path)
        self.space(ns or self.cfg.namespace)[uri] = SimpleNamespace(
            source_uri=uri,
            content=f"# {path}\n\nText.\n",
            title=path,
            tags=[docs.KIND_TAG, f"repo:{rid}"],
            metadata="{}",
            actor=leg.ACTOR,
            source_class="imported",
            user_id="-",
            revision=1,
            version=next(self.versions),
            **_UNSET,
        )
        return uri

    def set_on(self, uri: str, *settings: str) -> dict[str, Any]:
        """Store the columns of each of `settings` (keys of `_SETTINGS`) on the document
        at `uri`, as an edit of it does; the nine columns it then holds."""
        for name in settings:
            vars(self.docs[uri]).update(_SETTINGS[name])
        return _settings_of(self.docs[uri])

    def move(self, remote: str) -> str:
        """Replace the entry's remote, as an operator edits it; the id it now holds."""
        self.cfg = self.members[0] = dataclasses.replace(self.cfg, git_remote=remote)
        return docs.repo_id(remote, self.cfg.repo)

    def metadata(self, path: str) -> dict[str, Any]:
        return json.loads(self.docs[_uri(path)].metadata)

    async def run(self, budget: _Budget | None = None) -> CodeIngestResult:
        result = CodeIngestResult()
        self.calls.clear()
        self.written.clear()
        self.retired.clear()
        self.pages.clear()
        self.reads.clear()
        self.moved_from.clear()
        self.where.clear()
        self.owed_reads.clear()
        await leg.run(self.cfg, self, self.head, budget or _Budget(), result)  # type: ignore[arg-type]
        return result


def _settings_of(doc: Any) -> dict[str, Any]:
    """The nine columns a text write keeps, as `doc` holds them."""
    return {c: getattr(doc, c) for c in STICKY_COLUMNS}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    return World(tmp_path, monkeypatch)


@pytest.fixture
def counted(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Counter]:
    """The org as the Postgres authority counts it: every stand-in write runs the early
    refusal and the counter statement, every stand-in delete the statement. The counter
    starts at 0 with no limit; a test sets `org_default_max_documents`."""
    org_quota.reset()
    counter = _Counter()
    monkeypatch.setattr(org_quota, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(org_quota, "counted_usage", counter.read)
    monkeypatch.setattr(settings, "org_default_max_documents", 0)
    world.counter = counter
    yield counter
    org_quota.reset()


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
        head=world.head,
        count=3,
        left_out=0,
        digest=world.digest(docs.Options(enabled=True)),
        repo_id=RID,
        dated=True,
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
    # one statement more than the pages: the leg's documents under another id, none here
    assert world.calls["former"] == 1 and not world.retired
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
        # the commit that added the file, carried from the document it replaces
        "source_created_at": datetime.fromtimestamp(_FIRST_DAY, UTC).isoformat(),
    }
    assert world.brought.head == head and world.brought.count == 3
    assert world.calls["first_commits"] == 0  # every changed file had its date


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
        head=world.head,
        count=3,
        digest=world.digest(docs.Options(enabled=True)),
        repo_id=RID,
        dated=True,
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
    assert world.brought == docs.Brought(
        digest=world.digest(docs.Options(enabled=False)), repo_id=RID
    )

    await world.run()
    assert not world.calls

    # An entry that is no longer its repository's trunk keeps no documents either.
    world.option()
    await world.run()
    assert len(world.docs) == 3
    world.members = [SimpleNamespace(namespace="code-handbook-main"), world.cfg]
    await world.run()
    assert not world.docs and world.brought.head == ""


_FILES = sorted(p for p in _TREE if p.endswith(".md"))


async def test_a_changed_remote_moves_the_documents_to_the_new_id(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the documents written under the id the entry held before its remote
    changed stay live: when the pass at the unchanged head reads nothing, when a file
    has two documents after the next commit, when a former document is retired before
    its file has its document under the new id or only after the next file was
    written, or with no audit row."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    assert sorted(world.docs) == former and world.brought.repo_id == RID

    rid = world.move(MOVED)
    assert rid == MOVED_RID != RID
    current = [docs.address(rid, p) for p in _FILES]
    live_at_retirement: list[list[str]] = []
    delete = writes.handle_knowledge_delete

    async def delete_seeing(request: Any, **kw: Any) -> Any:
        live_at_retirement.append(sorted(world.docs))
        return await delete(request, **kw)

    monkeypatch.setattr(writes, "handle_knowledge_delete", delete_seeing)
    world.audits.clear()
    await world.run()  # at the same head
    assert world.written == current and world.retired == former
    # each former document goes once its own file has its document under the new id,
    # before the next file is written: one document more than before, never two
    assert live_at_retirement == [sorted([*current[: i + 1], *former[i:]]) for i in range(3)]
    assert sorted(world.docs) == current
    assert world.audits == [("knowledge.delete", leg.ACTOR, {"source_uri": u}) for u in former]
    assert world.docs[docs.address(rid, "README.md")].tags == [docs.KIND_TAG, f"repo:{rid}"]
    assert world.brought == docs.Brought(
        head=world.head,
        count=3,
        digest=world.digest(docs.Options(enabled=True)),
        repo_id=rid,
        dated=True,
    )

    await world.run()
    assert not world.calls and not world.written and not world.retired

    # A commit after the move: the changed file has one document, with the new text.
    world.commit({"docs/runbook.md": "# Runbook\n\nDrain the queue first.\n"})
    await world.run()
    assert world.written == [docs.address(rid, "docs/runbook.md")] and not world.retired
    assert [d.content for u, d in world.docs.items() if u.endswith(":docs/runbook.md")] == [
        "# Runbook\n\nDrain the queue first.\n"
    ]
    assert sorted(world.docs) == current


@pytest.mark.parametrize("setting", list(_SETTINGS))
async def test_a_changed_remote_carries_what_was_set_on_the_former_document(
    world: World, setting: str
) -> None:
    """Fails when the document a file gets under the entry's new id starts without what
    was set on its former document, so the setting goes with the retired one; when a
    value is not the stored one (another name or time than its setter's); or when a
    file nobody set anything on gets a setting."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = _uri("docs/runbook.md")
    held = world.set_on(former, setting)
    assert held == {**_UNSET, **_SETTINGS[setting]}

    rid = world.move(MOVED)
    await world.run()
    moved = docs.address(rid, "docs/runbook.md")
    others = [docs.address(rid, p) for p in _FILES if p != "docs/runbook.md"]
    assert _settings_of(world.docs[moved]) == held
    assert all(_settings_of(world.docs[uri]) == _UNSET for uri in others)
    assert world.retired == [_uri(p) for p in _FILES]
    assert sorted(world.docs) == sorted([moved, *others])


async def test_a_move_cut_in_its_writes_carries_for_the_files_the_next_pass_writes(
    world: World,
) -> None:
    """Fails when the pass that resumes a move its budget cut writes the remaining
    files without what was set on their former documents, which are live until the
    retirement that follows each write."""
    world.commit(_TREE)
    world.option()
    await world.run()
    held = world.set_on(_uri(_FILES[-1]), "check", "protection")
    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]

    # One check before the page read, one before the read of the former addresses, one
    # before the first write.
    result = await world.run(_Budget(units=3))
    assert result.partial and world.written == current[:1]

    result = await world.run()
    assert not result.partial and world.written == current[1:]
    assert _settings_of(world.docs[current[-1]]) == held
    assert _settings_of(world.docs[current[1]]) == _UNSET


async def test_of_two_former_documents_the_protected_one_gives_its_settings_else_the_newest(
    world: World,
) -> None:
    """Fails when a file with a document under two former ids takes its settings from
    the older one while neither is protected, from the unprotected one while the other
    holds a protection, from the older of two protected ones, or column by column from
    both."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    uri = _uri("README.md")

    async def moved_from(older: tuple[str, ...], newer: tuple[str, ...]) -> tuple[Any, ...]:
        """One pass over two former documents of the file, the second written last:
        (what the new document holds, what each of the two held)."""
        world.docs.clear()
        world.state.pop(docs.HEAD_KEY, None)
        first = world.leg_document(FORMER_RID, "README.md")
        second = world.leg_document(OTHER_RID, "README.md")
        held = world.set_on(first, *older), world.set_on(second, *newer)
        await world.run()
        assert world.reads == [[uri, *sorted([first, second])]]
        assert world.moved_from[uri] in (first, second) and sorted(world.docs) == [uri]
        return _settings_of(world.docs[uri]), *held

    now, _, newest = await moved_from(("auto_anchors",), ("check",))
    assert now == newest
    now, protected, _ = await moved_from(("protection",), ("check",))
    assert now == protected
    now, _, newest = await moved_from(("protection",), ("protection", "check"))
    assert now == newest


async def test_a_move_reads_each_files_former_document_with_its_own_address(
    world: World,
) -> None:
    """Fails when a moving pass sends a statement more a file to read the document the
    file replaces: for three files the former addresses are read once before the
    writes and once by the sweep, the holds once, and a document three times before
    the writes and three before the retirements, each write's read naming the file's
    address and its former one."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]

    await world.run()
    assert (world.calls["former"], world.calls["held"], world.calls["unheld"]) == (2, 6, 1)
    assert world.reads == [[new, old] for new, old in zip(current, former, strict=True)]
    assert world.moved_from == dict(zip(current, former, strict=True))


async def test_a_pass_under_the_id_its_row_names_reads_one_document_a_changed_file(
    world: World,
) -> None:
    """Fails when a pass under the id its head row names reads the former addresses
    before its writes, the holds, or a second address for the file it writes: a new
    commit costs one document read for each file it writes and no hold read. Fails
    too when that write loses what was set on the document."""
    world.commit(_TREE)
    world.option()
    await world.run()
    uri = _uri("docs/runbook.md")
    held = world.set_on(uri, "check", "protection")

    world.commit({"docs/runbook.md": "# Runbook\n\nDrain the queue first.\n"})
    await world.run()
    assert world.calls == {
        "ls_tree_blobs": 1,
        "page": 1,
        "held": 1,
        "show_file": 1,
        "last_commit": 1,
        "former": 1,
    }
    assert world.reads == [[uri]] and not world.moved_from
    assert world.docs[uri].revision == 2 and _settings_of(world.docs[uri]) == held


async def test_another_writers_document_under_a_former_id_gives_no_setting(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a file's document under the entry's id takes a setting from a
    document another writer holds at the file's address under another id: when the
    read before the write names it, or when the row of one that writer took since the
    addresses were listed is used. Fails too when their document is retired."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    uri = _uri("README.md")
    theirs = world.caller_document("README.md", rid=FORMER_RID)
    kept = world.set_on(theirs, "protection", "check")
    await world.run()
    assert world.reads == [[uri]] and not world.moved_from
    assert _settings_of(world.docs[uri]) == _UNSET
    assert _settings_of(world.docs[theirs]) == kept and theirs not in world.retired

    # Taken between the read of the former addresses and the file's read: the row
    # comes back and is not used.
    del world.docs[uri]
    del world.state[docs.HEAD_KEY]
    late = world.leg_document(OTHER_RID, "README.md")
    listed = address_copies.outside

    async def list_then_take(*args: Any) -> list[str]:
        uris = await listed(*args)
        if late in uris:
            world.caller_document("README.md", rid=OTHER_RID)
            world.set_on(late, "protection")
        return uris

    monkeypatch.setattr(address_copies, "outside", list_then_take)
    await world.run()
    assert world.reads == [[uri, late]] and not world.moved_from
    assert _settings_of(world.docs[uri]) == _UNSET
    assert world.docs[late].actor == "human:alice@example.com" and late not in world.retired


@pytest.mark.parametrize("unread", [False, True], ids=["held", "holds_unread"])
async def test_a_former_document_under_legal_hold_gives_no_setting(
    world: World, unread: bool
) -> None:
    """Fails when a file's document under the entry's id takes a setting from its
    former document while a legal hold covers that one, or while the namespace's holds
    cannot be read: an erasure leaves a person's name on a held document until the
    hold's release, which rewrites the held address alone. Fails too when the held
    document is read before the write, loses a setting or is retired."""
    world.commit(_TREE)
    world.option()
    await world.run()
    held = _uri("docs/runbook.md")
    kept = world.set_on(held, "protection", "hidden_text", "check")
    free = world.set_on(_uri("README.md"), "auto_anchors")
    if unread:
        world.holds_unread = True
    else:
        world.holds.add(held)

    rid = world.move(MOVED)
    await world.run()
    new = docs.address(rid, "docs/runbook.md")
    assert _settings_of(world.docs[new]) == _UNSET and new not in world.moved_from
    assert [new] in world.reads  # its own address alone
    assert _settings_of(world.docs[held]) == kept and held not in world.retired
    # A file whose former document no hold covers carries, unless no hold can be read.
    carried = _settings_of(world.docs[docs.address(rid, "README.md")])
    assert carried == (_UNSET if unread else free)
    assert not unread or (not world.moved_from and all(len(r) == 1 for r in world.reads))


@pytest.mark.parametrize("unread", [False, True], ids=["owed", "waits_unread"])
async def test_a_former_document_a_released_hold_still_owes_an_erasure_gives_no_setting(
    world: World, monkeypatch: pytest.MonkeyPatch, unread: bool
) -> None:
    """Fails when a file's document under the entry's id takes a setting from its
    former document while an erasure waits on that one and no legal hold covers it, or
    while the waiting erasures cannot be read: the erasure replaces a person's name at
    the address it waits on alone. Fails too when that document is read before the
    write, when it stays once every file is written, or when the waiting erasures are
    read more than once for the page. The leg's own reader runs here, over the hold
    store's two reads."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    owed = _uri("docs/runbook.md")
    world.set_on(owed, "protection", "hidden_text", "check")
    free = world.set_on(_uri("README.md"), "auto_anchors")
    asked: list[list[str]] = []

    async def waiting(org: str, nss: Sequence[str], uris: Sequence[str]) -> dict[str, str]:
        assert (org, list(nss)) == (ORG, [NS])
        asked.append(list(uris))
        if unread:
            raise ConnectionError("the read was cut off")
        return {uri: "erasure-1" for uri in uris if uri == owed}

    monkeypatch.setattr(holds_store, "waiting_erasure_of", waiting)
    monkeypatch.setattr(address_copies, "unheld", _UNHELD)

    rid = world.move(MOVED)
    await world.run()
    new = docs.address(rid, "docs/runbook.md")
    assert _settings_of(world.docs[new]) == _UNSET and new not in world.moved_from
    assert [new] in world.reads  # its own address alone
    # Retired after the writes, with the documents the pass replaces no longer.
    assert world.retired[-1] == owed and sorted(world.retired) == former
    assert sorted(world.docs) == [docs.address(rid, p) for p in _FILES]
    # A file whose former document no erasure waits on carries, unless none can be read.
    carried = _settings_of(world.docs[docs.address(rid, "README.md")])
    assert carried == (_UNSET if unread else free)
    assert not unread or (not world.moved_from and all(len(r) == 1 for r in world.reads))
    assert asked == [former]


async def test_a_setting_changed_on_the_new_document_is_kept(world: World) -> None:
    """Fails when a later pass copies the former document's settings onto a document
    that is already live under the entry's id, so a setting removed there since the
    move comes back: at a new commit under a head row that names the id, or under one
    that names none, whose read before the write names the former address too."""
    world.commit(_TREE)
    world.option()
    await world.run()
    world.set_on(_uri("docs/runbook.md"), "check", "auto_anchors")
    rid = world.move(MOVED)
    await world.run()
    new = docs.address(rid, "docs/runbook.md")
    assert (world.docs[new].check_off, world.docs[new].auto_anchors_off) == (1, 1)
    world.docs[new].check_off = 0  # the check is turned on again on the new document
    own = _settings_of(world.docs[new])

    for step, named in enumerate((True, False)):
        # As a pass that retires nothing under another id leaves it.
        old = world.leg_document(RID, "docs/runbook.md")
        world.set_on(old, "check", "protection")
        if not named:
            was = world.brought
            world.state[docs.HEAD_KEY]["detail"] = json.dumps(
                {"count": was.count, "left_out": was.left_out, "options": was.digest},
                sort_keys=True,
            )
            assert world.brought.repo_id is None
        world.commit({"docs/runbook.md": f"# Runbook\n\nStep {step}.\n"})
        await world.run()
        assert world.written == [new] and not world.moved_from
        assert world.reads == ([[new]] if named else [[new, old]])
        assert _settings_of(world.docs[new]) == own
        assert old in world.retired and world.brought.repo_id == rid


async def test_turning_it_off_after_a_changed_remote_retires_the_documents_under_every_id(
    world: World,
) -> None:
    """Fails when turning the option off, or an entry that is no longer its repository's
    trunk, retires the leg's documents under the entry's current id only: the ones under
    an id the entry held before would stay live, and no later pass would read them."""
    world.commit(_TREE)
    world.option()
    await world.run()
    current = [_uri(p) for p in _FILES]
    # As a pass that retires nothing under another id left them.
    former = [world.leg_document(FORMER_RID, p) for p in _FILES]

    world.option(enabled=False)
    await world.run()
    assert not world.docs and sorted(world.retired) == sorted([*current, *former])
    assert world.calls["ls_tree_blobs"] == 0 and world.calls["show_file"] == 0
    assert world.brought == docs.Brought(
        digest=world.digest(docs.Options(enabled=False)), repo_id=RID
    )
    await world.run()
    assert not world.calls

    # On, and the entry no longer its repository's trunk: the same.
    world.option()
    await world.run()
    assert sorted(world.docs) == current
    former = [world.leg_document(FORMER_RID, p) for p in _FILES]
    world.members = [SimpleNamespace(namespace="code-handbook-main"), world.cfg]
    await world.run()
    assert not world.docs and sorted(world.retired) == sorted([*current, *former])
    assert world.calls["ls_tree_blobs"] == 0 and world.brought.head == ""


async def test_another_writers_document_under_any_id_is_kept(world: World) -> None:
    """Fails when the leg retires a document another writer holds at a `repo-doc:`
    address under an id the entry does not hold, whether the read of the former
    addresses or the read before the retirement finds who wrote it."""
    world.commit(_TREE)
    theirs = [
        world.caller_document("README.md"),  # under the id the entry holds first
        world.caller_document("README.md", rid=OTHER_RID),
    ]
    world.option()
    await world.run()
    assert world.brought.count == 2

    rid = world.move(MOVED)
    await world.run()
    assert sorted(world.docs) == sorted([*theirs, *(docs.address(rid, p) for p in _FILES)])
    assert not set(theirs) & set(world.retired) and len(world.retired) == 2

    world.option(enabled=False)
    await world.run()
    assert sorted(world.docs) == sorted(theirs) and not set(theirs) & set(world.retired)
    assert all(world.docs[uri].actor == "human:alice@example.com" for uri in theirs)

    # Taken between the read of the former addresses and the retirement: the read
    # before the delete finds the other writer.
    late = world.leg_document(FORMER_RID, "docs/late.md")
    real_former = address_copies.outside

    async def read_then_take(*args: Any) -> list[str]:
        uris = await real_former(*args)
        world.caller_document("docs/late.md", rid=FORMER_RID)
        return uris

    address_copies.outside = read_then_take  # type: ignore[assignment]
    try:
        world.option()
        await world.run()
    finally:
        address_copies.outside = real_former  # type: ignore[assignment]
    assert world.docs[late].content == "a person's own note" and late not in world.retired


async def test_unread_entries_stop_the_leg_before_it_reads_or_retires(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the leg reads, writes or retires a document while the repository's
    entries are unread, whatever the option says: off, it would retire the documents of
    a namespace without knowing which entry holds it."""
    world.commit(_TREE)
    world.option()
    await world.run()
    world.leg_document(FORMER_RID, "README.md")
    world.commit({"docs/new.md": "# New\n\nText.\n"})  # a pass now has files to compare
    head_row, held = dict(world.state[docs.HEAD_KEY]), dict(world.docs)

    def unread(org: str, repo: str) -> list[Any]:
        raise repos.RegistryUnread("the self-service repository registry is not read yet; retry")

    monkeypatch.setattr(leg, "repo_members", unread)
    for enabled in (True, False):
        world.option(enabled=enabled)
        with pytest.raises(repos.RegistryUnread):
            await world.run()
        assert not world.calls and not world.written and not world.retired
        assert world.state[docs.HEAD_KEY] == head_row and world.docs == held


async def test_a_cut_retirement_of_former_documents_resumes(world: World) -> None:
    """Fails when a pass its budget cut among the former documents advances the head
    row, when the next pass retires one of them twice, or when one stays live."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    former = [world.leg_document(FORMER_RID, f"docs/{name}.md") for name in "abcde"]

    # One check before the page read, one before the read of the former addresses that
    # precedes the writes, one before the write, one before the sweep's read of the
    # former addresses, then one before each retirement: two go.
    result = await world.run(_Budget(units=6))
    assert world.written == [_uri("README.md")] and world.retired == former[:2]
    assert result.partial and result.resume == f"{ORG}/{NS}:documents@former 2/5"
    assert docs.HEAD_KEY not in world.state
    deletes = list(world.retired)

    result = await world.run()
    deletes += world.retired
    assert not result.partial and not world.written
    assert deletes == former and sorted(world.docs) == [_uri("README.md")]
    assert world.brought == docs.Brought(
        head=world.head,
        count=1,
        digest=world.digest(docs.Options(enabled=True)),
        repo_id=RID,
        dated=True,
    )

    # Cut before the sweep's read of the former addresses, under a head row that names
    # the id (no read before the write): nothing is retired, the head stays.
    world.leg_document(FORMER_RID, "docs/f.md")
    world.option(link_template=TEMPLATE)  # a changed option repeats the comparison
    result = await world.run(_Budget(units=2))
    assert result.partial and result.resume == f"{ORG}/{NS}:documents@former 0/0"
    assert world.written == [_uri("README.md")] and not world.retired
    assert world.brought.digest == world.digest(docs.Options(enabled=True))


async def test_a_remote_set_back_before_the_move_ends_leaves_one_document_a_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that starts bringing the documents under another id leaves the
    head row naming the id it recorded: with the remote set back before a pass ended,
    the next pass would read nothing, and a file would keep a document under each id,
    or none under the entry's. Fails too when the row is written again at each cut."""
    world.commit(_TREE)
    world.option()
    await world.run()
    current = [_uri(p) for p in _FILES]
    brought = world.brought
    assert brought.repo_id == RID
    head_rows: list[str | None] = []
    named_at_write: list[str | None] = []
    set_state, upsert = world.set_state, writes.handle_knowledge_upsert

    async def set_seeing(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        head_rows.append(docs.brought(value, detail).repo_id)
        await set_state(org, ns, key, value, detail)

    async def upsert_seeing(request: Any, **kw: Any) -> Any:
        named_at_write.append(world.brought.repo_id)
        return await upsert(request, **kw)

    monkeypatch.setattr(world, "set_state", set_seeing)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert_seeing)

    # Cut after one file moved to the other id (one check before the page read, one
    # before the read of the former addresses, one before its write): the row names no
    # id before that write, and keeps its head, count and digest.
    world.move(MOVED)
    moved = [docs.address(MOVED_RID, p) for p in _FILES]
    result = await world.run(_Budget(units=3))
    assert result.partial and world.written == moved[:1] and world.retired == current[:1]
    assert named_at_write == [None] and head_rows == [None]
    assert world.brought == dataclasses.replace(brought, repo_id=None)

    # A second cut pass reads a row that names no id and writes none.
    result = await world.run(_Budget(units=3))
    assert result.partial and world.written == moved[1:2] and world.retired == current[1:2]
    assert head_rows == [None]

    # The remote is set back: the two files that moved move back, each replacing its
    # copy under the other id.
    assert world.move(REMOTE) == RID
    result = await world.run()
    assert not result.partial and world.written == current[:2] and world.retired == moved[:2]
    assert sorted(world.docs) == current and world.brought == brought
    assert head_rows == [None, RID]
    await world.run()
    assert not world.calls

    # Cut once every file moved, before the sweep's read, and set back: the row still
    # names no id, so the pass compares and every file has its document under the
    # entry's id again.
    world.move(MOVED)
    result = await world.run(_Budget(units=5))
    assert result.resume == f"{ORG}/{NS}:documents@former 0/0"
    assert world.written == moved and world.retired == current
    assert world.move(REMOTE) == RID
    await world.run()
    assert world.written == current and world.retired == moved
    assert sorted(world.docs) == current and world.brought == brought
    assert head_rows == [None, RID, None, RID]


async def test_the_former_addresses_are_read_in_keyset_pages(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the former addresses are read in one unbounded statement, when a page
    starts anywhere but past the last address of the one before, or when a full page of
    documents that stay (here under a legal hold) is read again: the budget is the
    checks the three pages take, before the writes and again in the sweep, so a page
    read once more ends in a cut. Fails too when the holds are read for pages that
    hold no address of a file the pass writes."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    former = [world.leg_document(FORMER_RID, f"docs/{name}.md") for name in "abcde"]
    held = world.holds = set(former[:2])  # the whole first page stays

    reads: list[tuple[str, str, int]] = []
    read = address_copies.outside

    async def read_seeing(org: str, ns: str, prefix: str, keep: str, *rest: Any) -> list[str]:
        reads.append((keep, rest[1], rest[2]))
        return await read(org, ns, prefix, keep, *rest)

    monkeypatch.setattr(address_copies, "outside", read_seeing)
    monkeypatch.setattr(leg, "COPIES_PAGE", 2)
    # One check before the page read, one before each of the three reads of former
    # addresses that precede the write, one before the write, then one before each of
    # the sweep's three reads and each of its five retirements.
    result = await world.run(_Budget(units=13))
    kept = docs.address_prefix(RID)
    pages = [(kept, "", 2), (kept, former[1], 2), (kept, former[3], 2)]
    assert reads == [*pages, *pages] and world.calls["unheld"] == 0
    assert world.retired == former[2:] and not result.partial
    assert sorted(world.docs) == sorted([_uri("README.md"), *held])
    assert world.brought.head == world.head and world.brought.repo_id == RID


async def test_the_addresses_a_move_replaces_are_read_in_pages_before_the_writes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read before the writes is one unbounded statement, when it reads
    the holds for a page with no address of a file the pass writes or for an address
    of another file, or when a pass its budget cut among those pages writes or retires
    anything."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    # The leg's documents of files that are not in the tree, between the others in
    # address order: README.md, docs/a.md | docs/b.md, docs/c.md | the two others.
    left = [world.leg_document(RID, f"docs/{name}.md") for name in "abc"]
    asked: list[list[str]] = []
    unheld = address_copies.unheld

    async def unheld_seeing(org: str, ns: str, uris: list[str]) -> list[str]:
        asked.append(list(uris))
        return await unheld(org, ns, uris)

    monkeypatch.setattr(address_copies, "unheld", unheld_seeing)
    monkeypatch.setattr(leg, "COPIES_PAGE", 2)
    rid = world.move(MOVED)

    # One check before the page read, then one before each page of former addresses:
    # the third is not read.
    result = await world.run(_Budget(units=3))
    assert result.partial and result.resume == f"{ORG}/{NS}:documents"
    assert world.calls["former"] == 2 and not world.written and not world.retired
    assert world.brought.repo_id is None

    asked.clear()
    result = await world.run()
    assert not result.partial and asked == [former[:1], former[1:]]
    # four pages before the writes (the third is full), two in the sweep
    assert world.calls["former"] == 6
    assert world.retired == [*former, *left]
    assert sorted(world.docs) == [docs.address(rid, p) for p in _FILES]


async def test_a_head_row_that_names_no_id_is_compared_once(world: World) -> None:
    """Fails when a head row written without the id is taken as brought over, so the
    documents left under a former id are never read, or when the comparison it causes
    writes or retires a current document, or repeats at the pass after it."""
    world.commit(_TREE)
    world.option()
    await world.run()
    digest = world.digest(docs.Options(enabled=True))
    world.state[docs.HEAD_KEY]["detail"] = json.dumps(
        {"count": 3, "left_out": 0, "options": digest}, sort_keys=True
    )
    assert world.brought == docs.Brought(head=world.head, count=3, digest=digest, repo_id=None)

    await world.run()
    assert (world.calls["ls_tree_blobs"], world.calls["page"], world.calls["former"]) == (1, 1, 1)
    assert not world.written and not world.retired and world.calls["show_file"] == 0
    assert world.brought == docs.Brought(
        head=world.head, count=3, digest=digest, repo_id=RID, dated=True
    )

    await world.run()
    assert not world.calls


async def test_a_held_document_under_a_former_id_is_kept_and_retired_once_free(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a legal hold on a former document stops the move of the others, when
    the held one is deleted, when the head row waits for the hold so every pass
    compares, when the document stays once the hold is released, or when the pass's
    log line counts a document it kept as retired."""
    world.commit(_TREE)
    world.option()
    await world.run()
    held = _uri("docs/runbook.md")
    holds = world.holds = {held}
    world.holds_version = 5
    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]
    with caplog.at_level("INFO", logger=leg.logger.name):
        await world.run()
    assert sorted(world.docs) == sorted([*current, held])
    assert world.retired == [_uri("README.md"), _uri("docs/design/storage.md")]
    assert f"repo document {held} kept: legal hold" in caplog.text
    assert "3 written, 2 retired, 0 unchanged" in caplog.text  # the held one is not counted
    assert (world.brought.head, world.brought.count, world.brought.repo_id) == (world.head, 3, rid)
    read = world.holds_version_reads
    await world.run()
    # the hold repeats no comparison while it is unchanged: one read of its version
    assert not world.calls and world.holds_version_reads == read + 1

    # A held document whose file left the tree is kept, and not counted, as well.
    left = docs.address(rid, "docs/design/storage.md")
    holds.add(left)
    world.commit({"docs/design/storage.md": None})
    caplog.clear()
    with caplog.at_level("INFO", logger=leg.logger.name):
        await world.run()
    assert not world.retired and "0 written, 0 retired, 2 unchanged" in caplog.text

    # Released: the next pass that compares retires both.
    holds.clear()
    world.commit({"src/main.py": "print('again')\n"})
    await world.run()
    assert world.retired == [left, held] and not world.written
    assert sorted(world.docs) == [u for u in current if u != left]


async def test_a_move_completes_for_an_org_at_its_documents_limit(
    world: World, counted: _Counter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a file written under the entry's new id counts as a new document
    beside its former one: the move of an org at its documents limit would be refused,
    with its documents left under the id the entry held before."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    assert counted.n == 3
    monkeypatch.setattr(settings, "org_default_max_documents", 3)  # no room

    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]
    await world.run()
    assert world.written == current and world.retired == former
    assert sorted(world.docs) == current and world.brought.repo_id == rid
    assert (counted.n, counted.peak) == (3, 4)
    # The former addresses are read once before the writes and once by the sweep, and
    # the namespace's holds once: the one page holds an address of a file to write.
    assert (world.calls["former"], world.calls["unheld"]) == (2, 1)


async def test_a_moved_file_is_counted_once(
    world: World, counted: _Counter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pass holds every moved file under both ids before it retires the
    first former document: the org's count passes what it held by the repository's
    files instead of by one. Fails too when a file with no former document is admitted
    at the limit, or when a pass under an unchanged id reads the former addresses
    before its writes or reads the holds."""
    world.commit(_TREE)
    world.option()
    await world.run()
    first = (world.calls["former"], world.calls["unheld"])
    monkeypatch.setattr(settings, "org_default_max_documents", 100)
    assert (counted.n, counted.peak) == (3, 3)

    world.move(MOVED)
    await world.run()
    assert (counted.n, counted.peak) == (3, 4)
    # A repository's first comparison: one read more, which returns no address.
    assert first == (2, 0)

    # A new commit under the id the head row names: the sweep's one read, no holds.
    world.commit({"docs/runbook.md": "# Runbook\n\nDrain the queue first.\n"})
    await world.run()
    assert len(world.written) == 1 and (world.calls["former"], world.calls["unheld"]) == (1, 0)

    # A file with no former document is a new document: refused at the limit.
    monkeypatch.setattr(settings, "org_default_max_documents", 3)
    head_row = dict(world.state[docs.HEAD_KEY])
    world.commit({"docs/new.md": "# New\n\nText.\n"})
    with pytest.raises(QuotaExceededError):
        await world.run()
    assert not world.written and counted.n == 3 and world.state[docs.HEAD_KEY] == head_row


@pytest.mark.parametrize("room", [1, 0])
async def test_a_file_whose_former_document_is_held_counts_as_a_new_document(
    world: World, counted: _Counter, monkeypatch: pytest.MonkeyPatch, room: int
) -> None:
    """Fails when a file whose former document a legal hold keeps is written as
    replacing it: the held document stays, so the write adds a document the limit never
    saw. Fails too when the hold keeps the files whose former document is free from
    moving."""
    world.commit(_TREE)
    world.option()
    await world.run()
    held = _uri(_FILES[-1])  # last in path order: the other files move before its write
    world.holds.add(held)
    monkeypatch.setattr(settings, "org_default_max_documents", 3 + room)

    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]
    if room:
        await world.run()
        assert sorted(world.docs) == sorted([*current, held])
        assert counted.n == 4 and world.brought.repo_id == rid
        return
    with pytest.raises(QuotaExceededError):
        await world.run()
    assert world.written == current[:2] and world.retired == [_uri(p) for p in _FILES[:2]]
    assert sorted(world.docs) == sorted([*current[:2], held])
    assert counted.n == 3 and world.brought.repo_id is None


async def test_the_holds_are_read_again_once_a_retirement_kept_its_document(
    world: World, counted: _Counter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a file is still written as replacing its former document after a
    retirement of the pass kept one: a legal hold that covers the former documents
    since the read before the writes keeps each of them, so each later write would
    add a document the limit never saw. Pins the limit the feature page states, too:
    a former document under no hold when the pass read the holds is the one its
    file's write names as replaced."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    monkeypatch.setattr(settings, "org_default_max_documents", 3)  # no room
    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]
    retiring: dict[str, int] = {}
    upsert = writes.handle_knowledge_upsert

    async def upsert_then_held(request: Any, **kw: Any) -> Any:
        retiring[request.source_uri] = org_quota.retiring_heads()
        if request.source_uri == current[1]:
            world.holds.update(former[1:])  # placed since the read before the writes
        return await upsert(request, **kw)

    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert_then_held)
    with pytest.raises(QuotaExceededError):
        await world.run()
    # the third file is a new document, which the limit refuses
    assert retiring == {current[0]: 1, current[1]: 1, current[2]: 0}
    assert world.written == current[:2] and world.retired == former[:1]
    assert sorted(world.docs) == sorted([*current[:2], *former[1:]])
    # one above the limit, for the one hold placed between a file's hold read and its
    # retirement
    assert (counted.n, counted.peak) == (4, 4) and world.brought.repo_id is None
    assert world.calls["unheld"] == 2  # before the writes, and for the third file
    # The second file's former document was under no hold when the pass read the holds,
    # so its write names it as replaced; the third file's holds were read again.
    assert world.moved_from == dict(zip(current[:2], former[:2], strict=True))


async def test_a_former_document_kept_at_another_revision_stops_no_later_file(
    world: World, counted: _Counter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retirement that kept a document no legal hold covers makes the
    later files new documents: an org at its documents limit would be refused the
    rest of the move."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    monkeypatch.setattr(settings, "org_default_max_documents", 3)  # no room
    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]
    read = address_copies.held
    renumbered = [former[0]]

    async def read_then_renumbered(org: str, ns: str, address: str) -> Any:
        doc = await read(org, ns, address)
        if address in renumbered:  # the same text indexed again, once
            renumbered.remove(address)
            world.docs[address] = SimpleNamespace(**{**vars(doc), "revision": doc.revision + 1})
        return doc

    monkeypatch.setattr(address_copies, "held", read_then_renumbered)
    await world.run()
    # the first former document is kept by its pair and retired by the sweep
    assert world.written == current and world.retired == [*former[1:], former[0]]
    assert sorted(world.docs) == current and world.brought.repo_id == rid
    assert (counted.n, counted.peak) == (3, 5)
    assert world.calls["unheld"] == 3  # before the writes, and for each later file


async def test_a_pass_cut_off_between_a_write_and_its_retirement_is_ended_by_the_next(
    world: World, counted: _Counter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that stopped between a file's write and the retirement of its
    former document leaves the org's count above what it held: the next pass keeps the
    new document and its sweep retires the former one."""
    world.commit(_TREE)
    world.option()
    await world.run()
    former = [_uri(p) for p in _FILES]
    monkeypatch.setattr(settings, "org_default_max_documents", 3)  # no room
    rid = world.move(MOVED)
    current = [docs.address(rid, p) for p in _FILES]
    retire = leg._retire
    stops = [pass_context.PassStopped()]

    async def retire_or_stop(cfg: Any, ns: str, uri: str, keeps: Any) -> bool:
        if stops:
            raise stops.pop()
        return await retire(cfg, ns, uri, keeps)

    monkeypatch.setattr(leg, "_retire", retire_or_stop)
    with pytest.raises(pass_context.PassStopped):
        await world.run()
    assert world.written == current[:1] and not world.retired
    assert (counted.n, counted.peak) == (4, 4) and world.brought.repo_id is None

    await world.run()
    # the first file's former document goes last, in the sweep: until then the pass
    # holds it beside the one of the file it moves
    assert world.written == current[1:] and world.retired == [*former[1:], former[0]]
    assert sorted(world.docs) == current and world.brought.repo_id == rid
    assert (counted.n, counted.peak) == (3, 5)


async def test_a_document_changed_since_the_retirement_read_it_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the retirement deletes a document at another revision than the one
    it read, counts the kept document as retired, leaves an audit row for it, or holds
    the head row back."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    uri = world.leg_document(FORMER_RID, "docs/a.md")
    read = address_copies.held

    async def read_then_taken(org: str, ns: str, address: str) -> Any:
        doc = await read(org, ns, address)
        if address == uri:
            world.caller_document("docs/a.md", "theirs", rid=FORMER_RID)
            world.docs[uri].revision = 2
        return doc

    monkeypatch.setattr(address_copies, "held", read_then_taken)
    with caplog.at_level("INFO", logger=leg.logger.name):
        await world.run()
    assert world.docs[uri].content == "theirs" and uri not in world.retired
    assert not world.audits and "1 written, 0 retired" in caplog.text
    assert f"repo document {uri} kept: at another revision than the one read" in caplog.text
    assert (world.brought.head, world.brought.repo_id) == (world.head, RID)


async def test_the_retirement_names_the_revision_it_read_to_the_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `knowledge.delete`, as the retirement sends it, tombstones a head at
    another revision than the leg read. Fails too when an edit that numbers no revision
    (a title, without `reindex`) between the read and the delete keeps the leg's
    document."""
    store = _Claimed(monkeypatch)
    await _upsert("first text")
    store.documents[URI] = store.documents[URI].model_copy(update={"actor": leg.ACTOR})
    audits: list[Any] = []
    after_read: list[Any] = []

    async def read(org: str, ns: str, uri: str) -> Any:
        doc = store.documents[uri]
        await after_read.pop()()
        return doc

    async def audited(event: str, **kw: Any) -> str:
        audits.append((event, kw["actor"], kw["subject"]))
        return ""

    async def another_writer_lands() -> None:
        held = store.documents[URI]
        theirs = {
            "version": held.version + 100,
            "revision": held.revision + 1,
            "content": "theirs",
            "actor": "human:alice@example.com",
        }
        store.documents[URI] = held.model_copy(update=theirs)

    async def a_title_is_edited() -> None:
        edit = KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri=URI, title="New")
        await writes.handle_knowledge_update_metadata(edit)

    monkeypatch.setattr(address_copies, "held", read)
    monkeypatch.setattr(audit, "emit", audited)
    cfg = SimpleNamespace(org="o", namespace="n")

    after_read.append(a_title_is_edited)
    assert await leg._retire(cfg, "n", URI, leg._Keeps(CodeIngestResult())) is True
    gone = store.documents[URI]
    assert (gone.revision, gone.title, gone.superseded_at is not None) == (1, "New", True)
    assert audits == [("knowledge.delete", leg.ACTOR, {"source_uri": URI})]

    await _upsert("second text")
    live = store.documents[URI]
    store.documents[URI] = live.model_copy(update={"actor": leg.ACTOR})
    after_read.append(another_writer_lands)
    assert await leg._retire(cfg, "n", URI, leg._Keeps(CodeIngestResult())) is False
    head = store.documents[URI]
    assert (head.content, head.actor, head.superseded_at) == (
        "theirs",
        "human:alice@example.com",
        None,
    )
    assert len(audits) == 1


async def test_a_document_no_write_numbered_is_retired_without_a_named_revision(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the retirement names revision 0 for a document no write numbered:
    `knowledge.delete` reads 0 as "nothing is live" and keeps the document for good."""
    world.commit({"README.md": "# Handbook\n\nText.\n"})
    world.option()
    uri = world.leg_document(FORMER_RID, "docs/a.md")
    world.docs[uri].revision = 0
    named: list[int | None] = []
    delete = writes.handle_knowledge_delete

    async def delete_seeing(request: Any, **kw: Any) -> Any:
        named.append(request.expected_revision)
        return await delete(request, **kw)

    monkeypatch.setattr(writes, "handle_knowledge_delete", delete_seeing)
    await world.run()
    assert named == [None] and world.retired == [uri] and uri not in world.docs


async def test_an_entry_whose_remote_names_no_id_keeps_no_documents(world: World) -> None:
    """Fails when the documents of an entry whose remote names no host, owner and name
    stay live, when a document another writer holds goes with them, or when the pass
    lists the tree or pages a prefix for an id the entry does not hold."""
    world.commit(_TREE)
    world.option()
    await world.run()
    theirs = world.caller_document("notes/kept.md")

    assert world.move("") == ""
    await world.run()
    assert sorted(world.docs) == [theirs] and world.retired == [_uri(p) for p in _FILES]
    assert world.calls["former"] == 1 and not world.written
    assert world.calls["page"] == 0 and world.calls["ls_tree_blobs"] == 0
    assert world.brought == docs.Brought(
        digest=world.digest(docs.Options(enabled=True)), repo_id=""
    )
    await world.run()
    assert not world.calls


async def test_an_entry_whose_remote_path_holds_an_at_sign_keeps_its_id_and_its_documents(
    world: World,
) -> None:
    """Fails when an entry whose remote path holds an `@` holds another id than its
    remote derives, or when a pass under it brings no document, retires one or names
    another id in its head row: the id of an entry is the registry's own, whatever its
    remote holds."""
    rid = world.move("https://git.example/team/name@v2.git")
    assert rid == "884bf4d01f"
    world.commit(_TREE)
    world.option()
    await world.run()
    brought = [docs.address(rid, p) for p in _FILES]
    assert len(brought) == 3 and sorted(world.docs) == sorted(brought)
    assert sorted(world.written) == sorted(brought) and not world.retired
    assert world.brought.repo_id == rid

    await world.run()
    assert not world.written and not world.retired and sorted(world.docs) == sorted(brought)


async def test_the_head_row_names_the_id_the_documents_were_brought_under() -> None:
    """Fails when the head row's detail loses the id, when a row written without it, or
    with a value that is no string, reads as naming one, or when such a row loses its
    count, its left-out count or its digest."""
    now = docs.Brought(head="abc", count=3, left_out=1, digest="d", repo_id=RID)
    assert json.loads(now.detail()) == {"count": 3, "left_out": 1, "options": "d", "repo_id": RID}
    assert docs.brought("abc", now.detail()) == now
    assert docs.brought("", docs.Brought(repo_id="").detail()).repo_id == ""

    without = json.dumps({"count": 3, "left_out": 0, "options": "d"})
    assert docs.brought("abc", without) == docs.Brought(
        head="abc", count=3, left_out=0, digest="d", repo_id=None
    )
    for value in (None, 7, True, [RID], {"id": RID}):
        assert docs.brought("abc", json.dumps({"repo_id": value})).repo_id is None
    assert docs.brought(None, None) == docs.Brought() and docs.Brought().repo_id is None


async def test_an_address_names_its_files_path() -> None:
    """Fails when the path read from an address stops at a `:` of the path, keeps the
    id, or reads a path from an address that names none: the pass would pair a file
    with another file's former document."""
    assert docs.path_of(docs.address(RID, "docs/runbook.md")) == "docs/runbook.md"
    assert docs.path_of(docs.address(FORMER_RID, "notes/a:b.md")) == "notes/a:b.md"
    assert docs.path_of(docs.address_prefix(RID)) == "" and docs.path_of("repo-doc:") == ""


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


async def test_a_repository_holds_no_more_documents_than_its_own_bound(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a documents bound above the repository's own lets more files become
    documents (the comparison's pages cost about the square of the documents), or when a
    bound an older build cannot read selects more files than that build does before every
    live process reads it: each build's pass retires what its own selection leaves out,
    so the next pass of the other would write and embed those files again. And when a
    pass whose fleet cannot be read retires anything or records its head: held to the
    older build's default, it would retire every document past it until the next
    commit."""
    monkeypatch.setattr(leg, "MAX_DOCUMENTS", 3)
    monkeypatch.setattr(leg, "DEFAULT_BEFORE_GATE", 2)
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 1_000_000)
    world.live = [{"schema_version": MAX_DOCUMENTS_MIGRATION - 1}]
    world.commit({f"docs/{name}.md": f"# {name}\n\nText.\n" for name in "abcde"})
    world.option()
    await world.run()
    assert sorted(world.docs) == [_uri(f"docs/{name}.md") for name in "ab"]
    assert world.fleet_reads == 1
    world.live = [{"schema_version": MAX_DOCUMENTS_MIGRATION}]
    world.commit({"docs/f.md": "# f\n\nText.\n"})
    await world.run()
    kept = [_uri(f"docs/{name}.md") for name in "abc"]
    assert sorted(world.docs) == kept
    assert (world.brought.count, world.brought.left_out) == (3, 3)
    # A file that sorts first would take a place: on a fleet that cannot be read, or that
    # names no live process, nothing is written or retired and the head stays.
    head = world.brought.head
    world.commit({"docs/_first.md": "# First\n\nText.\n"})
    for unread in (ConnectionError("no beat read"), []):
        world.live = unread
        result = await world.run()
        assert result.partial and "documents@fleet unread" in result.resume
        assert world.written == world.retired == [] and sorted(world.docs) == kept
        assert world.brought.head == head
    world.live = [{"schema_version": MAX_DOCUMENTS_MIGRATION}]
    await world.run()
    assert world.written == [_uri("docs/_first.md")] and world.retired == [_uri("docs/c.md")]
    # A bound every build reads asks nothing of the fleet.
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 1)
    reads = world.fleet_reads
    world.commit({"docs/g.md": "# g\n\nText.\n"})
    await world.run()
    assert sorted(world.docs) == [_uri("docs/_first.md")] and world.fleet_reads == reads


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


@pytest.mark.parametrize(
    ("repo", "remote"),
    [
        ("api", "/srv/git/acme/api.git"),
        ("git.example/api", "/srv/git/acme/api.git"),
        ("/srv/git/acme/api.git", "/srv/git/acme/api.git"),
        ("api", "git@git.example:api.git"),
    ],
)
async def test_the_op_refuses_an_entry_that_names_no_host_owner_and_name(
    world: World, monkeypatch: pytest.MonkeyPatch, repo: str, remote: str
) -> None:
    """Fails when `code.repo.set_documents` stores the option of an entry with no id,
    which its remote names or, over a path on the machine, its name, or when its refusal
    is another line than the one that says so, or holds a part of the entry's name or
    remote."""
    from server.code.api.models_repos import CodeRepoSetDocumentsInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    cfg = dataclasses.replace(world.cfg, repo=repo, git_remote=remote)
    assert docs.repo_id(cfg.git_remote, cfg.repo) == ""
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repos, "configured_repos", lambda: [cfg])
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: world)
    with pytest.raises(ValidationError) as e:
        await repo_admin.handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=ORG, namespace=NS, enabled=True)
        )
    assert str(e.value) == (
        "the entry names no host, owner and name, by its remote or, over a path on the "
        "machine, by its name, so its files have no document address"
    )
    assert not world.state


async def test_the_listing_row_carries_the_option_and_what_the_pass_left(world: World) -> None:
    """Fails when `code.repos` shows another option than the stored one, another count
    than the last pass left, or the trunk's rows to a caller who cannot read the trunk."""
    from server.code.app.repos import _documents

    world.commit(_TREE)
    world.option(link_template=TEMPLATE)
    await world.run()
    from server.knowledge.domain import mark_notes

    async def reads(_collection: tuple[str, str]) -> bool:
        return True

    block = await _documents((ORG, NS), world.state, repo_id=RID, can_enable=False, reads=reads)
    placement = {
        "collection": "",
        "link_strip_prefix": "",
        "link_extension": "keep",
        "link_index_names": [],
        "path_tag_segments": 0,
        "unavailable": "",
        "leaving": False,
    }
    assert block is not None and block.model_dump() == {
        "enabled": True,
        "paths": ["**/*.md"],
        "link_template": TEMPLATE,
        "namespace": NS,
        **placement,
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
    never_set = await _documents((ORG, NS), {}, repo_id=RID, can_enable=False, reads=reads)
    assert never_set is not None and never_set.model_dump() == {
        "enabled": False,
        "paths": ["**/*.md"],
        "link_template": "",
        "namespace": NS,
        **placement,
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
    assert await _documents((ORG, NS), None, repo_id=RID, can_enable=False, reads=reads) is None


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

    # One check before the page read, one before the read of the former addresses a
    # pass under no head row makes, then one before each write: two files land.
    result = await world.run(_Budget(units=4))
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


async def test_a_site_path_strips_the_prefix_names_the_index_and_swaps_the_extension() -> None:
    """Fails when `{doc_path}` keeps the strip prefix, misses an index basename, keeps
    `.md` under another extension, or when a rule reaches `{path}`, which a template
    pinned to a commit needs whole."""
    rules = docs.LinkRules(strip_prefix="docs/src/", extension=".html", index_names=("README",))
    assert docs.doc_path("docs/src/a/README.md", rules) == "a/index.html"
    assert docs.doc_path("docs/src/a/guide.MD", rules) == "a/guide.html"
    assert docs.doc_path("docs/src/intro.markdown", rules) == "intro.html"
    assert docs.doc_path("CONTRIBUTING.md", rules) == "CONTRIBUTING.html"  # not under it
    assert docs.doc_path("docs/src/a/README.md", docs.NO_RULES) == "docs/src/a/README.md"
    bare = docs.LinkRules(extension="")
    assert docs.doc_path("docs/a b/c.md", bare) == "docs/a b/c"
    link = docs.link(
        "https://docs.example.com/{doc_path}",
        branch="main",
        path="docs/src/a/README.md",
        commit="c0ffee",
        rules=rules,
    )
    assert link == "https://docs.example.com/a/index.html"
    pinned = docs.link(
        "https://code.example.com/acme/handbook/blob/{commit}/{path}",
        branch="main",
        path="docs/src/a b/README.md",
        commit="c0ffee",
        rules=rules,
    )
    assert pinned == "https://code.example.com/acme/handbook/blob/c0ffee/docs/src/a%20b/README.md"


async def test_an_option_that_sets_none_of_the_later_fields_digests_as_before() -> None:
    """Fails when an option at the defaults of the collection, link rules and path facets
    stores or digests other bytes than a build without them: the two builds would compare
    again at every pass of a rolling upgrade."""
    options = docs.Options(enabled=True)
    assert json.loads(options.detail()).keys() == {
        "enabled",
        "paths",
        "link_template",
        "auto_anchors",
        "auto_anchor_exclude",
        "body_marks",
        "auto_anchors_set_by",
        "auto_anchors_set_at",
        "auto_anchors_channel",
    }
    assert options.digest("rules") == "6a0c556d9b36e0bd"
    assert not options.gated()
    placed = docs.Options(enabled=True, collection="col-team")
    assert placed.digest("rules") != options.digest("rules") and placed.gated()
    for gated in (
        docs.Options(link_rules=docs.LinkRules(strip_prefix="docs/")),
        docs.Options(link_rules=docs.LinkRules(extension="")),
        docs.Options(link_rules=docs.LinkRules(index_names=("README",))),
        docs.Options(path_tag_segments=1),
        docs.Options(link_template="https://docs.example.com/{doc_path}"),
    ):
        assert gated.gated() and docs.parse(gated.detail()) == gated
        assert gated.digest("rules") != docs.Options().digest("rules")


@pytest.mark.parametrize(
    "held",
    [
        {"collection": "team"},
        {"collection": "col-" + "x" * 300},
        {"collection": 7},
        {"link_strip_prefix": "/docs"},
        {"link_strip_prefix": "x" * 257},
        {"link_strip_prefix": "docs\\src"},
        {"link_extension": "html"},
        {"link_extension": ".h-t"},
        {"link_index_names": ["README"] * 9},
        {"link_index_names": ["a/README"]},
        {"link_index_names": [""]},
        {"link_index_names": "README"},
        {"path_tag_segments": 9},
        {"path_tag_segments": -1},
        {"path_tag_segments": "2"},
        {"path_tag_segments": True},
    ],
)
async def test_a_stored_field_out_of_its_bound_leaves_the_option_unread(
    held: dict[str, Any],
) -> None:
    """Fails when a row holding a field no build writes reads as its default: the leg
    would retire a collection's documents, or rewrite every link, on a bad row."""
    detail = json.loads(docs.Options(enabled=True).detail()) | held
    assert docs.parse(json.dumps(detail)) is None


async def test_the_head_row_keeps_where_the_documents_are_and_drops_the_defaults() -> None:
    """Fails when the head row loses the collection, the collections being left, the
    unavailable flag or the dated flag, or writes one of them at its default."""
    now = docs.Brought(
        head="abc",
        count=2,
        digest="d",
        repo_id=RID,
        namespace="col-team",
        leaving=(("col-old", FORMER_RID), ("col-team", OTHER_RID)),
        unavailable=docs.COLLECTION_UNAVAILABLE,
        dated=True,
    )
    assert docs.brought("abc", now.detail()) == now
    held = json.loads(now.detail())
    assert held["leaving"] == [["col-old", FORMER_RID], ["col-team", OTHER_RID]]
    plain = json.loads(docs.Brought(head="abc", repo_id=RID).detail())
    assert set(plain) == {"count", "left_out", "options", "repo_id"}
    odd = {"leaving": [["col-a", "r"], ["col-a", "r"], ["", "r"], ["col-b"], "x", ["col-c", 1]]}
    assert docs.brought("abc", json.dumps(odd)).leaving == (("col-a", "r"),)
    assert docs.brought("abc", json.dumps({"unavailable": "other", "dated": 1})) == docs.Brought(
        head="abc"
    )


async def test_a_repository_document_in_a_collection_is_placed() -> None:
    """Fails when a leg document outside a collection parses as placed: one left in a
    namespace that stopped being the trunk is still a code namespace's."""
    uri = docs.address(RID, "docs/a.md")
    tags = [docs.KIND_TAG, f"repo:{RID}"]
    col = "col-handbook"
    assert docs.placed(col, uri, tags, REPO_DOCUMENTS_ACTOR)
    assert not docs.placed(NS, uri, tags, REPO_DOCUMENTS_ACTOR)  # a code namespace
    assert not docs.placed(col, uri, [f"repo:{RID}"], REPO_DOCUMENTS_ACTOR)  # not the kind
    assert not docs.placed(col, uri, tags, "writer@example.com")  # a writer's document
    assert not docs.placed(col, "https://example.com/a.md", [docs.KIND_TAG], REPO_DOCUMENTS_ACTOR)
