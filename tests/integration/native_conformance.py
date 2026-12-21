"""The CI adapters that prove a native kind's capability words with the worker's
conformance harness. Each is a `SourceReader` over the calls the kind's sync makes, its
client's and its own removal lookup's, which replay a recorded epoch of
`tests/fixtures/native_conformance/<kind>/`; `NATIVE_PROVEN` names the words each proves
(`server.knowledge.domain.native_proof`), and `test_native_conformance.py` runs them.

A kind whose sync reads its whole listing in one call (`notion`, `gdrive`, `repository`)
is listed here in pages of PAGE_ITEMS, as the worker's sitemap reader pages a sitemap:
a page's checkpoint `<cursor>|<offset>` resumes the listing after it, and the last
page's names where the next listing starts.

ADAPTERS maps a kind to its factory as an import path, so a unit test can read the kinds
without importing the worker's package."""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Literal

import httpx
import pytest

from server.clients import _vendor, gdrive, linear, notion, slack, upstream_draw
from server.code.app.index import gitrepo, repo_documents
from server.code.domain.index import repo_documents as repo_docs
from server.code.domain.index.repos import RepoConfig
from server.knowledge.app import (
    source_gdrive_items,
    source_sync,
    source_sync_linear,
    source_sync_mirror,
    source_sync_notion,
)
from server.knowledge.app import source_sync_slack as slack_sync
from server.knowledge.domain import convert
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.native_proof import NATIVE_PROVEN, native_digest
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings

ADAPTERS: dict[str, str] = {
    "gdrive": "tests.integration.native_conformance:gdrive_subject",
    "linear": "tests.integration.native_conformance:linear_subject",
    "notion": "tests.integration.native_conformance:notion_subject",
    "repository": "tests.integration.native_conformance:repository_subject",
    "slack": "tests.integration.native_conformance:slack_subject",
}
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "native_conformance"

# A page of a listing read in one call: a recording of a few documents still lists in pages.
PAGE_ITEMS = 2

# The sources the recordings were made for, and the credentials they were made with:
# none of them is a real one.
LINEAR_KEY = "lin_api_conformance-fixture"
LINEAR_PROJECT = "0b6d7a52-1c1e-4c2b-9a4e-5d0f3b1e2a01"
_DOCUMENT_BYTES = 1_000_000
SLACK_TOKEN = "xoxb-0000000000-conformance-fixture"
SLACK_CHANNEL = "C0ACME0001"
SLACK_FLOOR = "1767225600.000000"  # the source's read floor, 2026-01-01
SLACK_WORKSPACE = "https://acme.slack.com/"
NOTION_TOKEN = "conformance-fixture-token"
NOTION_DATABASE = "2b1e7c40-5a3d-4f6e-9c8b-0000000000d1"
GDRIVE_TOKEN = "conformance-fixture-token"
GDRIVE_FOLDER = "1AcmeHandbookFolder"
REPOSITORY = RepoConfig(
    org="acme",
    namespace="handbook",
    repo="acme/handbook",
    git_dir="/nonexistent/handbook.git",  # never read: the recording answers every git call
    git_remote="https://git.example.com/acme/handbook.git",
    git_branch="main",
    path_prefixes=(),
    github_token="",
)

# The upstream of the epoch the running call reads, an HTTP client or, for a kind that
# reads git, a tool caller: a client module asks for one client, and the harness keeps
# readers of two epochs at once.
_UPSTREAM: ContextVar[Any] = ContextVar("native_conformance_upstream", default=None)


def _routed() -> httpx.AsyncClient:
    client = _UPSTREAM.get()
    assert isinstance(client, httpx.AsyncClient), "a call outside an adapter's reader"
    return client


async def _free(*args: Any, **kwargs: Any) -> None:
    """No scope's upstream budget is open in the harness: every draw passes."""


def _resumed(checkpoint: str | None) -> tuple[str, int]:
    """A paged listing's checkpoint as its cursor and the offset it goes on from; none, or
    one of another form, starts a listing with no cursor."""
    cursor, sep, at = (checkpoint or "").rpartition("|")
    return (cursor, int(at)) if sep and at.isdigit() else ("", 0)


def _paged(listed: list[Any], cursor: str, at: int, *, then: str, whole: bool) -> Iterator[Any]:
    """`listed` from `at`, PAGE_ITEMS a page, each page's checkpoint resuming after it and
    the last one's `then`; nothing left from `at` is one empty page. Only a listing that
    named every document from its start ends on a complete page."""
    from loom_source_worker.sync_types import Page

    if at >= len(listed):
        yield Page([], [], then, whole and at == 0, more=False)
        return
    for start in range(at, len(listed), PAGE_ITEMS):
        end = start + PAGE_ITEMS
        last = end >= len(listed)
        checkpoint = then if last else f"{cursor}|{end}"
        yield Page(listed[start:end], [], checkpoint, whole and at == 0 and last, more=not last)


class _Replayed:
    """A reader whose calls reach its own recorded epoch, `upstream`. `ERRORS` turns the
    client's typed errors into the code a reader raises, the first match winning."""

    budgeted: ClassVar[bool] = True
    ERRORS: ClassVar[tuple[tuple[type[Exception], str], ...]] = (
        (_vendor.RateLimited, "rate_limited"),
        (_vendor.CredentialRefused, "reconnect_required"),
        (_vendor.VendorError, "upstream_unavailable"),
    )

    def __init__(self, upstream: Any) -> None:
        self._upstream = upstream

    def _error(self, error: BaseException | None) -> Exception:
        """The reader's error for the client's `error`: its code in `ERRORS`, else
        `upstream_unavailable`."""
        from loom_source_worker.sync_types import ReaderError

        codes = (code for kind, code in self.ERRORS if isinstance(error, kind))
        return ReaderError(next(codes, "upstream_unavailable"))

    async def _call[T](self, call: Callable[[], Awaitable[T]]) -> T:
        token = _UPSTREAM.set(self._upstream)
        try:
            return await call()
        except tuple(kind for kind, _ in self.ERRORS) as e:
            raise self._error(e) from None
        finally:
            _UPSTREAM.reset(token)


class LinearReader(_Replayed):
    """The tracker's documents of one project, listed, fetched and looked up through the
    client and the native turn's removal lookup. The turn retires a document its whole
    list misses only when that lookup reads it gone, so no page is complete."""

    ERRORS = (
        (linear.RateLimited, "rate_limited"),
        (linear.CredentialRefused, "reconnect_required"),
        (linear.LinearError, "upstream_unavailable"),
    )

    def __init__(self, client: httpx.AsyncClient) -> None:
        super().__init__(client)
        self._titles: dict[str, str] = {}

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Any]:
        from loom_source_worker.sync_types import Listed, Page

        cursor = checkpoint or ""
        while True:
            nodes, cursor = await self._call(
                functools.partial(linear.documents_page, LINEAR_KEY, LINEAR_PROJECT, after=cursor)
            )
            items = []
            for node in nodes:
                self._titles[node["id"]] = node["title"]
                items.append(
                    Listed(
                        node["id"], node["updatedAt"], node["updatedAt"], node["title"], node["url"]
                    )
                )
            yield Page(items, [], cursor, False, more=bool(cursor))
            if not cursor:
                return

    async def fetch(self, document_id: str, *, deadline: float) -> Any:
        from loom_source_worker.sync_types import SyncDocument

        doc = await self._call(
            lambda: linear.document(LINEAR_KEY, document_id, max_bytes=_DOCUMENT_BYTES)
        )
        return SyncDocument(
            id=document_id,
            title=self._titles.get(document_id, document_id),
            text=str(doc.get("content") or ""),
            link=str(doc.get("url") or ""),
            revision=str(doc.get("updatedAt") or ""),
            modified_at=str(doc.get("updatedAt") or ""),
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """The native turn's own lookup: gone on its evidence alone."""
        turn = source_sync.TurnResult()
        gone = await self._call(
            lambda: source_sync_linear._document_gone(
                LINEAR_KEY, document_id, {LINEAR_PROJECT}, turn
            )
        )
        return "gone" if gone is True else "unknown"


class SlackReader(_Replayed):
    """The threads of one channel: its history listed a page a call, a thread's replies
    fetched, and a removal looked up as the native turn looks one up (`thread_removed`).
    A thread's id is its parent's time, which names it in the channel. A thread's revision
    is its newest reply's time, as its listing item stamps it (`_thread_item`), so an
    edit keeps it: the turn reads an edited thread again by its edit stamp
    (`thread_behind`). History may end above a channel's older messages, so no listing
    names every thread."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        super().__init__(client)
        # What the native helpers read of a turn: the token, the channel's name, the
        # workspace's address and the time.
        self._turn = SimpleNamespace(
            token=SLACK_TOKEN,
            now=datetime.now(UTC),
            name=lambda cid: "handbook",
            auth=SimpleNamespace(url=SLACK_WORKSPACE),
        )
        self._titles: dict[str, str] = {}

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Any]:
        from loom_source_worker.sync_types import Listed, Page

        cursor = checkpoint or ""
        while True:
            page = await self._call(
                functools.partial(
                    slack.history, SLACK_TOKEN, SLACK_CHANNEL, oldest=SLACK_FLOOR, cursor=cursor
                )
            )
            items = []
            for parent in filter(slack_sync._parent, page.messages):
                ts = str(parent["ts"])
                last = max(ts, str(parent.get("latest_reply") or ts), key=slack_domain.ts_key)
                f = slack_sync._thread_item(self._turn, SLACK_CHANNEL, ts, last)
                self._titles[ts] = f["name"]
                items.append(
                    Listed(ts, f["modifiedTime"], f["modifiedTime"], f["name"], f["webViewLink"])
                )
            cursor = page.next_cursor
            yield Page(items, [], cursor, False, more=bool(cursor))
            if not cursor:
                return

    async def fetch(self, document_id: str, *, deadline: float) -> Any:
        from loom_source_worker.sync_types import SyncDocument

        messages = await self._call(
            lambda: slack_sync._all_replies(self._turn, SLACK_CHANNEL, document_id)
        )
        newest = max((str(m.get("ts") or "") for m in messages), key=slack_domain.ts_key)
        at = slack_domain.parse_ts(newest)
        revision = source_sync.stamp_of(at) if at is not None else ""
        return SyncDocument(
            id=document_id,
            title=self._titles.get(document_id, document_id),
            text="\n".join(str(m.get("text") or "") for m in messages),
            link=slack_domain.permalink(SLACK_WORKSPACE, SLACK_CHANNEL, document_id),
            revision=revision,
            modified_at=revision,
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        gone = await self._call(
            lambda: slack_sync.thread_removed(SLACK_TOKEN, SLACK_CHANNEL, document_id)
        )
        return "gone" if gone else "unknown"


class _ListedItems(_Replayed):
    """A reader whose listing is the native turn's listing items (`id`, `name`,
    `modifiedTime`, `webViewLink`), read whole and paged: `_items` holds the last one.
    The turn retires a document a whole listing misses only when its lookup reads it
    gone, so no page is complete."""

    def __init__(self, upstream: Any) -> None:
        super().__init__(upstream)
        self._items: dict[str, dict[str, Any]] = {}

    def _pages(
        self, items: list[dict[str, Any]], since: str, at: int, *, newest: str
    ) -> Iterator[Any]:
        """The listing's pages; the last names what changed after `newest` as the next."""
        from loom_source_worker.sync_types import Listed

        self._items = {str(f["id"]): f for f in items}
        listed = [
            Listed(
                str(f["id"]),
                str(f.get("modifiedTime") or ""),
                str(f.get("modifiedTime") or ""),
                str(f.get("name") or ""),
                source_sync.source_uri_of(f),
            )
            for f in items
        ]
        # As the turn's stamp moves: never back, never past what the listing returned.
        then = f"{max(newest, since)}|0"
        return _paged(listed, since, at, then=then, whole=False)

    def _document(self, document_id: str, text: str, *, access: Any = None) -> Any:
        from loom_source_worker.sync_types import SyncDocument

        f = self._items.get(document_id, {})
        revision = str(f.get("modifiedTime") or "")
        return SyncDocument(
            id=document_id,
            title=str(f.get("name") or document_id),
            text=text,
            link=source_sync.source_uri_of(f),
            revision=revision,
            modified_at=revision,
            mime_type="text/markdown",
            access=access,
        )


class NotionReader(_ListedItems):
    """The pages of one database, listed as the native turn lists them (`_list`: every
    page, or from a checkpoint those edited after the stamp of the listing before),
    fetched as their blocks, and looked up as its retirement looks one up (`_lookup`). A
    page's revision is its last edit, as listed. A listing that could not read the
    database fails."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        super().__init__(client)
        self._turn = self._new_turn()

    @staticmethod
    def _new_turn() -> Any:
        src = KnowledgeSource(
            org="acme",
            namespace="handbook",
            name="handbook",
            kind="notion",
            source_id="s-notion",
            items=[{"type": "database", "id": NOTION_DATABASE}],
        )
        return source_sync_notion._Turn(src, NOTION_TOKEN, source_sync.TurnResult())

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Any]:
        from loom_source_worker.sync_types import ReaderError

        since, at = _resumed(checkpoint)
        since = "" if full else since
        t = self._turn = self._new_turn()
        listed_at = datetime.now(UTC)
        try:
            await self._call(lambda: source_sync_notion._list(t, since))
        except source_sync_notion._TurnStop as stop:
            raise self._error(stop.error) from None
        if t.result.status != "ok":
            raise ReaderError("upstream_unavailable")  # a container could not be read
        # The stamp the turn keeps (`source_sync_notion.turn`): settled, never ahead.
        newest = max((f["modifiedTime"] for f in t.items), default="")
        settled = listed_at - timedelta(seconds=source_sync_notion._SETTLE_S)
        for page in self._pages(t.items, since, at, newest=source_sync.capped(newest, settled)):
            yield page

    async def fetch(self, document_id: str, *, deadline: float) -> Any:
        blocks = await self._call(
            lambda: notion.page_blocks(
                NOTION_TOKEN, document_id, max_requests=source_sync_notion.MAX_BLOCK_REQUESTS
            )
        )
        content, _ = convert.page_markdown(blocks)
        return self._document(document_id, content)

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        gone = await self._call(lambda: source_sync_notion._lookup(self._turn, document_id))
        return "gone" if gone is True else "unknown"


class GdriveReader(_ListedItems):
    """The documents of one folder, listed as the folder turn lists them (`list_items`:
    every file, or from a checkpoint those changed after the stamp of the listing
    before), fetched as their export (`_converted`) with the permission list the
    mirrored turn reads (`_file_access`), and looked up as a retirement looks one up
    (`file_gone`). A file's revision is its change time, as listed."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        super().__init__(client)
        self._listing: source_gdrive_items.Listing | None = None

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Any]:
        since, at = _resumed(checkpoint)
        since = "" if full else since
        listed_at = datetime.now(UTC)
        listing = self._listing = await self._call(
            lambda: source_gdrive_items.list_items(
                GDRIVE_TOKEN,
                [{"type": "folder", "id": GDRIVE_FOLDER}],
                ["docs"],
                modified_after=since,
                pace_s=0.0,  # a replay keeps no store's pace
            )
        )
        files = [f for f in listing.files if gdrive.valid_file_id(str(f.get("id") or ""))]
        # The stamp the folder turn keeps (`source_sync._turn`): never ahead.
        newest = max((str(f.get("modifiedTime") or "") for f in files), default="")
        for page in self._pages(files, since, at, newest=source_sync.capped(newest, listed_at)):
            yield page

    async def fetch(self, document_id: str, *, deadline: float) -> Any:
        from loom_source_worker.sync_types import SyncAccess

        f = dict(self._items.get(document_id) or {"id": document_id})
        fetched = await self._call(lambda: source_sync._converted(GDRIVE_TOKEN, f))
        try:
            access = await self._call(
                lambda: source_sync_mirror._file_access(GDRIVE_TOKEN, f, source_sync.TurnResult())
            )
        except source_sync_mirror._Refused as e:
            raise self._error(e.__cause__) from None
        shared = None
        if not access.unread:
            shared = SyncAccess(access.emails, access.groups, access.domains, access.anyone)
        return self._document(document_id, fetched.content, access=shared)

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        listing = self._listing
        if listing is None:
            return "unknown"  # what the items reach is known from a listing alone
        gone = await self._call(
            lambda: source_sync.file_gone(
                GDRIVE_TOKEN, document_id, listing, source_sync.TurnResult()
            )
        )
        return "gone" if gone is True else "unknown"


async def _git(name: str, arguments: dict[str, Any]) -> Any:
    """The recorded answer to one git read of the documents leg, by the read's name."""
    caller = _UPSTREAM.get()
    assert caller is not None, "a git read outside an adapter's reader"
    result = await caller.call_tool(name, arguments, deadline=float("inf"))
    if result.is_error:
        raise gitrepo.GitError(f"git {name} failed")
    return result


async def _head_sha(git_dir: str, branch: str) -> str:
    return str((await _git("head_sha", {"branch": branch})).texts[0])


async def _ls_tree_blobs(git_dir: str, sha: str) -> dict[str, str]:
    return dict((await _git("ls_tree_blobs", {"commit": sha})).structured)


async def _show_file(git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes | None:
    """The recorded file; no recording holds one over its reader's cap."""
    data = "".join((await _git("show_file", {"commit": sha, "path": path})).texts).encode()
    assert not max_bytes or len(data) <= max_bytes, f"{path} is recorded over the cap"
    return data


class RepositoryReader(_Replayed):
    """A repository's Markdown documents at its branch's head, selected by the documents
    leg's own selection (`_selection`: its deny rules, then its globs) from one read of
    the whole tree, and fetched at that head. A file's revision is its blob id.
    The leg retires a path the head's tree no longer selects, so a listing read whole
    from its start is complete."""

    ERRORS = ((gitrepo.GitError, "upstream_unavailable"),)

    def __init__(self, caller: Any) -> None:
        super().__init__(caller)
        self._head = ""
        self._blobs: dict[str, str] = {}

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Any]:
        from loom_source_worker.sync_types import Listed

        head, at = _resumed(checkpoint)
        head = self._head = head or await self._call(
            lambda: gitrepo.head_sha(REPOSITORY.git_dir, REPOSITORY.git_branch)
        )
        self._blobs, _ = await self._call(
            lambda: repo_documents._selection(
                REPOSITORY, head, repo_docs.DEFAULT_PATHS, repo_documents.MAX_DOCUMENTS
            )
        )
        listed = [Listed(path, blob, "", path, "") for path, blob in self._blobs.items()]
        # The next listing reads the head again.
        for page in _paged(listed, head, at, then="", whole=True):
            yield page

    async def fetch(self, document_id: str, *, deadline: float) -> Any:
        from loom_source_worker.sync_types import SyncDocument

        data = await self._call(
            lambda: gitrepo.show_file(
                REPOSITORY.git_dir,
                self._head,
                document_id,
                max_bytes=settings.knowledge_source_sync_max_file_bytes,
            )
        )
        text = (data or b"").decode("utf-8", "replace")
        return SyncDocument(
            id=document_id,
            title=repo_docs.title_of(document_id, text),
            text=text,
            link="",
            revision=self._blobs.get(document_id, ""),
            modified_at="",
            mime_type="text/markdown",
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """The leg reads no single path: a path is gone once a whole listing lacks it."""
        return "unknown"


def _subject(kind: str, fixtures: Path, make_reader: Any, **closing: Any) -> Any:
    """The kind as the harness qualifies it: the words its release claims, on its
    recording in `fixtures`, with a service's credential; `closing` holds the `aclose`
    of readers that hold something to close."""
    from loom_source_worker.conformance.fixtures import fixtures_digest
    from loom_source_worker.conformance.harness import Subject
    from loom_source_worker.conformance.spec import Conformance

    block = Conformance(
        words=tuple(sorted(NATIVE_PROVEN[kind])),
        fixtures=str(fixtures),
        fixtures_sha256=fixtures_digest(fixtures),
    )
    return Subject(native_digest(kind), block, make_reader, "service", **closing)


def _http_subject(
    kind: str,
    fixtures: Path,
    monkeypatch: pytest.MonkeyPatch,
    client_module: Any,
    reader: Callable[[httpx.AsyncClient], Any],
) -> Any:
    """`_subject` for a kind whose client reads HTTP through `client_module`: each reader
    gets a client of its own epoch, closed once the harness is done with it."""
    from loom_source_worker.conformance.fake_upstream import Faults, Recorded

    monkeypatch.setattr(client_module, "get_client", _routed)
    monkeypatch.setattr(upstream_draw, "draw", _free)
    monkeypatch.setattr(upstream_draw, "observed", _free)
    clients: list[httpx.AsyncClient] = []

    async def make_reader(upstream: Recorded | None, faults: Faults) -> Any:
        assert upstream is not None, "CI proves a native kind on its recording alone"
        clients.append(client := httpx.AsyncClient(transport=upstream.transport(faults)))
        return reader(client)

    async def aclose() -> None:
        while clients:
            await clients.pop().aclose()

    return _subject(kind, fixtures, make_reader, aclose=aclose)


def linear_subject(fixtures: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The `linear` kind, over the recording in `fixtures`."""
    return _http_subject("linear", fixtures, monkeypatch, linear, LinearReader)


def slack_subject(fixtures: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The `slack` kind, over the recording in `fixtures`."""
    return _http_subject("slack", fixtures, monkeypatch, slack, SlackReader)


def notion_subject(fixtures: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The `notion` kind, over the recording in `fixtures`."""
    return _http_subject("notion", fixtures, monkeypatch, notion, NotionReader)


def gdrive_subject(fixtures: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The `gdrive` kind, over the recording in `fixtures`."""
    monkeypatch.setattr(source_sync_mirror, "PERMISSIONS_PACE_S", 0.0)
    return _http_subject("gdrive", fixtures, monkeypatch, gdrive, GdriveReader)


def repository_subject(fixtures: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The `repository` kind, over the recording in `fixtures`: the documents leg's git
    reads, each recorded as a call by the read's name."""
    from loom_source_worker.conformance.fake_upstream import Faults, Recorded

    monkeypatch.setattr(gitrepo, "head_sha", _head_sha)
    monkeypatch.setattr(gitrepo, "ls_tree_blobs", _ls_tree_blobs)
    monkeypatch.setattr(gitrepo, "show_file", _show_file)

    async def make_reader(upstream: Recorded | None, faults: Faults) -> Any:
        assert upstream is not None, "CI proves a native kind on its recording alone"
        return RepositoryReader(upstream.caller(faults))

    return _subject("repository", fixtures, make_reader)
