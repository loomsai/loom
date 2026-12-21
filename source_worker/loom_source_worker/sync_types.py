"""The types a source reader and its tool channel exchange."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from .budget import Observation
from .field_profile import FieldCounts

ReaderCode = Literal[
    "reconnect_required",
    "access_revoked",
    "tool_not_allowed",
    "server_off",
    "mapping_changed",
    "rate_limited",
    "upstream_unavailable",
    "timeout",
    "protocol",
    "too_large",
    "denied",
    # The record does not have the shape the reader's field profile needs: none of it
    # left the worker.
    "profile_refused",
]


class ReaderError(Exception):
    """Only a fixed code leaves a reader: no upstream text, id or argument. With
    `rate_limited`, the upstream's answer may come too, as its status and its rate-limit
    headers alone (`budget.observation`), which the turn reports to the server."""

    def __init__(self, code: ReaderCode, *, observation: Observation | None = None) -> None:
        self.code = code
        self.observation = observation
        super().__init__(code)


@dataclass(frozen=True)
class Listed:
    """One listed document. A string the listing does not give is empty."""

    id: str
    revision: str
    modified_at: str
    title: str
    link: str
    created_at: str = ""
    author: str = ""


@dataclass(frozen=True)
class Page:
    """One page of a listing. `complete` is true only on the last page of a listing
    that the call read from its start and that named every document of its scope: a
    call that resumes a listing names only the rest of it. `more` is true when the
    listing has pages after this one, so a call that stops before the listing's end
    leaves it true on its last page. `gone` names ids the upstream reported removed.
    The checkpoint resumes the listing after this page."""

    items: list[Listed]
    gone: list[str]
    checkpoint: str
    complete: bool
    more: bool = False


@dataclass(frozen=True, repr=False)
class SyncAccess:
    """Who may read a document upstream, as the upstream listed it at `checked_at`
    (ISO 8601 with an offset)."""

    emails: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    anyone: bool = False
    checked_at: str = ""


@dataclass(frozen=True, repr=False)
class SyncDocument:
    """One fetched document. `tags` are the reader's own, stored after the tags that
    mark the copy as its source's; `mime_type` says what `text` is, `text/plain` or
    `text/markdown`. `access` is the upstream's list of who may read it, from a reader
    that reads one; None when the document carries none. `created_at` (ISO 8601 with an
    offset) and `author` (a display name) are empty when the upstream gives none: a date
    is never filled from the other one. `fields_digest` names the field profile its
    record was read through, '' for none."""

    id: str
    title: str
    text: str
    link: str
    revision: str
    modified_at: str
    tags: tuple[str, ...] = ()
    mime_type: str = "text/plain"
    access: SyncAccess | None = None
    created_at: str = ""
    author: str = ""
    fields_digest: str = ""


@dataclass(frozen=True)
class ToolDefinition:
    """A tool as `tools/list` advertises it, without its description."""

    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    read_only: bool


@dataclass(frozen=True, repr=False)
class ToolResult:
    """A `tools/call` result: its structured content and the text of each content block."""

    structured: Any
    texts: list[str]
    is_error: bool


class ToolCaller(Protocol):
    """The whole of a reader's reach. A failed listing or call raises `ReaderError`."""

    async def list_tools(self) -> list[ToolDefinition]: ...

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult: ...


class SourceReader(Protocol):
    # True: the turn paces each step of the reader (a page, a fetch, a removal or move
    # check) to its share of the source's upstream budget. False, for an upstream that
    # answers no rate limit to learn from, such as a database: the reader is paced only
    # when a namespace admin declared the source's rate, and paces itself otherwise.
    budgeted: ClassVar[bool]

    def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]: ...

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        """The document `document_id`. One answered under another id moved there: the
        engine compares it with the copy at that id, and once the source holds it
        reports the copy at `document_id` gone. A reader answers the id it was asked
        for unless the upstream itself says the document lives elsewhere, and one that
        may answer another id is a `FollowsMoves`."""
        ...

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """Whether the upstream still has the document `document_id`. A failure is
        `unknown`, but for the upstream's rate limit, which raises `rate_limited` and
        ends the turn as at any step."""
        ...


@runtime_checkable
class ReportsOptions(Protocol):
    """A reader that reports its profile's options and its own counts for the turn,
    which the turn's last commit carries for the source's readers to see. Neither holds
    a credential or a document's id, title or text.

    The server refuses the whole commit when either breaks the commit op's bounds, and
    the turn then ends `stopped` without its last commit. Each holds at most 16 keys,
    a lower-case letter then up to 39 lower-case letters, digits or `_`. A count is a
    whole number of 0 or more. An option is a bool, a whole number from 0 to
    10,000,000, a text of at most 200 characters, None, or one level of nesting: a map
    of such values other than None, under keys of the same form. The options are at
    most 4,096 bytes as JSON."""

    def options(self) -> dict[str, Any]: ...

    def counters(self) -> dict[str, int]: ...


@runtime_checkable
class Profiled(Protocol):
    """A reader that reads each record through a field profile before it builds the
    record's document: `fields_digest` names the profile, '' for none, and each document
    it builds carries it; `field_counts` is what the profile did over the turn's
    fetches."""

    fields_digest: str
    field_counts: FieldCounts


@runtime_checkable
class FollowsMoves(Protocol):
    """A reader whose `fetch` may answer a document under another id than the one it
    was listed at, when `follows_moves` answers True. A listing names where a document
    was, so the id it moved to is known only from the upstream. A fetch that failed
    after the move still names the id through `moved_to`. A listed document that holds
    no copy and gets no put, after `over_cap` or `over_budget`, is not fetched: when a
    full listing leaves a copy unnamed, the engine asks `locate` where such documents
    live instead."""

    def follows_moves(self) -> bool: ...

    async def locate(self, document_id: str, *, deadline: float) -> str | None:
        """The id the document `document_id` moved to, as its fetch would answer it,
        from the fewest requests that tell; None when it did not move. A failure raises
        `ReaderError` as `fetch` does, and `moved_to` then names a move found first."""
        ...

    def moved_to(self, document_id: str) -> str | None:
        """The id this turn's fetch or `locate` of `document_id` found the document
        moved to, also when that call failed there; None when it found no move, or
        found nothing at that id."""
        ...
