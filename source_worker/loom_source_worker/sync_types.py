"""The types a source reader and its tool channel exchange."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal, Protocol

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
]


class ReaderError(Exception):
    """Only a fixed code leaves a reader: no upstream text, id or argument."""

    def __init__(self, code: ReaderCode) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Listed:
    """One listed document. A string the listing does not give is empty."""

    id: str
    revision: str
    modified_at: str
    title: str
    link: str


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
class SyncDocument:
    """One fetched document. `tags` are the reader's own, stored after the tags that
    mark the copy as its source's; `mime_type` says what `text` is, `text/plain` or
    `text/markdown`."""

    id: str
    title: str
    text: str
    link: str
    revision: str
    modified_at: str
    tags: tuple[str, ...] = ()
    mime_type: str = "text/plain"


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
    def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]: ...

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument: ...

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]: ...
