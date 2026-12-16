"""A reader that lists, fetches and checks removals through a protocol server's tools.

The mapping names the tools, pins their definitions and says how a result is read. The
reader holds no credential and no organization: the caller it is given is its whole
reach. A tool definition that changed, a result cut short and a result the mapping
cannot read all refuse; none becomes a partial document.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

from .._syntax import MAX_METADATA_BYTES
from ..direct_backend import _link_origin
from ..mapping import Mapping, Matcher, TextFrame, canonical, definition_digest, fill
from ..sync_types import (
    Listed,
    Page,
    ReaderError,
    SyncDocument,
    ToolCaller,
    ToolDefinition,
    ToolResult,
)

MAX_CHECKPOINT_BYTES = 4096
# The next listing by time starts this far before the newest time the last one saw:
# an upstream may list a change a little after the time it stamps on it. It starts no
# later than this far before the last one began, so it names a change made while that
# one ran, and a time stamped in the future never moves it past the clock.
_SINCE_MARGIN = timedelta(seconds=60)
_TITLE_BYTES = 4096


def _at(value: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise ReaderError("protocol")
        value = value[key]
    return value


def _optional(value: Any, path: tuple[str, ...] | None) -> str:
    """The string at an optional path: empty when the path is unmapped or its last key
    is absent, null or empty."""
    if path is None:
        return ""
    parent = _at(value, path[:-1])
    if not isinstance(parent, dict):
        raise ReaderError("protocol")
    found = parent.get(path[-1])
    if found is None:
        return ""
    if not isinstance(found, str):
        raise ReaderError("protocol")
    _size(found)
    return found


def _tags(value: Any, path: tuple[str, ...] | None) -> tuple[str, ...]:
    """The tags at an optional path: none when the path is unmapped or absent, or its
    value is not a list of strings that are UTF-8 text. No value there refuses the
    document."""
    for key in path or ():
        value = value.get(key) if isinstance(value, dict) else None
    if path is None or not isinstance(value, list):
        return ()
    try:
        for tag in value:
            if not isinstance(tag, str):
                return ()
            _size(tag)
    except ReaderError:
        return ()
    return tuple(value)


def _cursor(value: Any, path: tuple[str, ...] | None) -> str:
    """The next page's cursor: as `_optional`, and empty too when a member above the
    last key is absent or null. A server may leave out the whole member that holds
    its cursor on a listing's last page."""
    for key in (path or ())[:-1]:
        if not isinstance(value, dict):
            raise ReaderError("protocol")
        value = value.get(key)
        if value is None:
            return ""
    return _optional(value, path and path[-1:])


def _size(text: str) -> int:
    """The text's bytes; a string that is not UTF-8 text is refused."""
    try:
        return len(text.encode())
    except UnicodeError:
        raise ReaderError("protocol") from None


def _identity(value: Any) -> str:
    if not isinstance(value, str) or not 0 < _size(value) <= MAX_METADATA_BYTES:
        raise ReaderError("protocol")
    return value


def _time(value: str) -> datetime:
    """A time written with its offset, in UTC."""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ReaderError("protocol") from None


def _stamp(when: datetime) -> str:
    """A UTC time as a checkpoint and a `since` argument spell it: to the second."""
    return when.isoformat(timespec="seconds").replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(UTC)


def _matches(matcher: Matcher | None, result: ToolResult) -> bool:
    return (
        matcher is not None
        and result.is_error == matcher.is_error
        and len(result.texts) == 1
        and result.texts[0].startswith(matcher.text_prefix)
    )


def _framed(raw: str, frame: TextFrame | None) -> str:
    if frame is None:
        return raw
    start, end = raw.find(frame.start), raw.rfind(frame.end)
    if start < 0 or end < start + len(frame.start):
        raise ReaderError("protocol")
    return raw[start + len(frame.start) : end]


def _decode(checkpoint: str | None) -> tuple[str | None, str | None, str | None, str | None]:
    """A checkpoint's `since`, `cursor`, `newest` and `started`."""
    if not checkpoint:
        return None, None, None, None
    try:
        if len(checkpoint.encode()) > MAX_CHECKPOINT_BYTES:
            raise ValueError
        data = json.loads(checkpoint)
        if not isinstance(data, dict) or set(data) != {"since", "cursor", "newest", "started"}:
            raise ValueError
        since, cursor = data["since"], data["cursor"]
        newest, started = data["newest"], data["started"]
        if any(
            part is not None and (not isinstance(part, str) or not part) for part in data.values()
        ):
            raise ValueError
        # A pending cursor, and only one, comes with the time its listing began.
        if (cursor is None) != (started is None):
            raise ValueError
    except (ValueError, RecursionError):
        raise ReaderError("protocol") from None
    for time in (since, newest, started):
        if time is not None:
            _time(time)
    return since, cursor, newest, started


def _encode(since: str | None, cursor: str | None, newest: str | None, started: str | None) -> str:
    """The checkpoint after a page: times and the upstream's cursor, never document text.
    While a cursor is pending, `since` is the filter that cursor was issued under,
    `newest` the newest modified time seen so far and `started` when the listing began."""
    checkpoint = json.dumps(
        {"since": since, "cursor": cursor, "newest": newest, "started": started},
        separators=(",", ":"),
    )
    # A cursor that does not fit is refused: a shortened one would resume elsewhere.
    if _size(checkpoint) > MAX_CHECKPOINT_BYTES:
        raise ReaderError("protocol")
    return checkpoint


class MappedReader:
    """One source read through one mapping. `items` are the registration's selected
    ids, listed when the mapping has no listing; `scope` is the container a listing
    names; `now` is the wall clock. A reader lives for one turn: what it listed and
    read is its evidence."""

    def __init__(
        self,
        mapping: Mapping,
        caller: ToolCaller,
        *,
        items: list[str],
        scope: str,
        now: Callable[[], datetime] = _now,
    ) -> None:
        self._mapping = mapping
        self._caller = caller
        self._items = list(items)
        self._scope = scope
        self._now = now
        self._verified = False
        # What this reader's listing said of each id; a fetch falls back on it.
        self._listed: dict[str, Listed] = {}
        # The last document this reader read. A not-found answer is a removal only
        # while the scope still answers: the listing names an item again, or this
        # document reads again. Otherwise it may be a lost connection.
        self._read: str | None = None

    async def _verify(self) -> None:
        """Refuse before any call unless every mapped tool is advertised as pinned."""
        if self._verified:
            return
        advertised: dict[str, ToolDefinition] = {}
        for tool in await self._caller.list_tools():
            if tool.name in advertised:
                raise ReaderError("mapping_changed")
            advertised[tool.name] = tool
        for mapped in (self._mapping.fetch, self._mapping.listing):
            if mapped is None:
                continue
            found = advertised.get(mapped.tool)
            if (
                found is None
                or found.read_only is not True
                or definition_digest(found) != mapped.definition_sha256
            ):
                raise ReaderError("mapping_changed")
        self._verified = True

    async def _call(self, name: str, arguments: dict[str, Any], deadline: float) -> ToolResult:
        try:
            async with asyncio.timeout_at(deadline):
                await self._verify()
                result = await self._caller.call_tool(name, arguments, deadline=deadline)
        except TimeoutError:
            raise ReaderError("timeout") from None
        try:
            size = sum(map(_size, result.texts))
            if result.structured is not None:
                size += len(canonical(result.structured))
        except (TypeError, ValueError):
            raise ReaderError("protocol") from None
        if size > self._mapping.limits.max_result_bytes:
            raise ReaderError("too_large")
        return result

    def _refuse_error(self, result: ToolResult) -> None:
        """Raise for an answer that carries no value: the mapped denial, or any other
        error, which costs only the one call."""
        if _matches(self._mapping.denied, result):
            raise ReaderError("denied")
        if result.is_error:
            raise ReaderError("protocol")

    @staticmethod
    def _value(result: ToolResult, mode: str) -> Any:
        if mode == "structured":
            if result.structured is None:
                raise ReaderError("protocol")
            return result.structured
        if len(result.texts) != 1:
            raise ReaderError("protocol")
        if mode == "text":
            return result.texts[0]
        try:
            return json.loads(result.texts[0])
        except (ValueError, RecursionError):
            raise ReaderError("protocol") from None

    def _link(self, link: str) -> str:
        """The link when it is https on an approved origin, else no link."""
        return link if link and _link_origin(link) in self._mapping.link_origins else ""

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        listing, limits = self._mapping.listing, self._mapping.limits
        if listing is None:
            # A selected source: the registration's items, which prove no absence.
            yield Page([Listed(item, "", "", "", "") for item in self._items], [], "", False)
            return
        since, cursor, newest, started = _decode(checkpoint)
        if full or not listing.changed_since:
            if since is not None:
                # A pending cursor was issued under that filter: the full listing restarts.
                cursor = None
            since = None
        if cursor is None:
            newest = None
        # A call that goes on from a cursor names only the rest of its listing.
        resumed = cursor is not None
        # A listing that resumes keeps the time it began at.
        if cursor is not None and started is not None:
            began = _time(started)
        else:
            began = self._now().astimezone(UTC)
        for _ in range(limits.max_pages_per_turn):
            values = {"scope": self._scope, "since": since, "cursor": cursor}
            result = await self._call(listing.tool, fill(listing.arguments, values), deadline)
            self._refuse_error(result)
            value = self._value(result, listing.result)
            found = _at(value, listing.items_path)
            if not isinstance(found, list):
                raise ReaderError("protocol")
            items = []
            for item in found:
                modified = _optional(item, listing.modified_path)
                if modified:
                    when = _time(modified)
                    if newest is None or when > _time(newest):
                        newest = modified
                items.append(
                    Listed(
                        id=_identity(_at(item, listing.id_path)),
                        revision=_optional(item, listing.revision_path),
                        modified_at=modified,
                        title=_optional(item, listing.title_path),
                        link=self._link(_optional(item, listing.link_path)),
                    )
                )
            following = _cursor(value, listing.next_cursor_path) or None
            if following is not None and following == cursor:
                raise ReaderError("protocol")
            self._listed.update((item.id, item) for item in items)
            cursor = following
            if cursor is not None:
                checkpoint = _encode(since, cursor, newest, _stamp(began))
                yield Page(items, [], checkpoint, False, more=True)
                continue
            # A listing filtered by time names only what changed, and one that resumed
            # only its last pages: neither is complete.
            complete = listing.complete and since is None and not resumed
            if listing.changed_since and newest is not None:
                try:
                    since = _stamp(min(_time(newest), began) - _SINCE_MARGIN)
                except OverflowError:
                    # A newest time with no margin before it is no modified time.
                    raise ReaderError("protocol") from None
            yield Page(items, [], _encode(since, None, None, None), complete)
            return

    def _document(self, document_id: str, result: ToolResult) -> SyncDocument:
        fetch, listed = self._mapping.fetch, self._listed.get(document_id)
        self._refuse_error(result)
        if _matches(self._mapping.removed.not_found, result):
            # No document; `removed` is the call that reports the id gone.
            raise ReaderError("protocol")
        marker = fetch.truncated_marker
        if marker is not None:
            read = result.texts
            if fetch.result == "structured":
                read = [canonical(result.structured).decode()]
            if any(marker in text for text in read):
                raise ReaderError("too_large")
        value = self._value(result, fetch.result)
        title = link = revision = ""
        tags: tuple[str, ...] = ()
        if fetch.result == "text":
            text = _framed(value, fetch.text_frame)
            if fetch.title_regex is not None:
                head = value.encode()[:_TITLE_BYTES].decode(errors="ignore")
                match = re.search(fetch.title_regex, head)
                title = match.group(1) if match else ""
        else:
            assert fetch.id_path is not None and fetch.text_path is not None  # checked by load
            if _identity(_at(value, fetch.id_path)) != document_id:
                raise ReaderError("protocol")
            text = _at(value, fetch.text_path)
            if not isinstance(text, str):
                raise ReaderError("protocol")
            title = _optional(value, fetch.title_path)
            link = self._link(_optional(value, fetch.link_path))
            revision = _optional(value, fetch.revision_path)
            tags = _tags(value, fetch.tags_path)
        if _size(text) > self._mapping.limits.max_text_bytes:
            raise ReaderError("too_large")
        if not link and listed is not None:
            link = listed.link
        if not link and fetch.link_template is not None:
            link = self._link(fetch.link_template.replace("{id}", quote(document_id, safe="")))
        return SyncDocument(
            id=document_id,
            title=title or (listed.title if listed else "") or document_id,
            text=text,
            link=link,
            revision=revision
            or (listed.revision if listed else "")
            or hashlib.sha256(text.encode()).hexdigest(),
            modified_at=listed.modified_at if listed else "",
            tags=tags,
        )

    async def _fetch(self, document_id: str, deadline: float) -> ToolResult:
        fetch = self._mapping.fetch
        values = {"document_id": _identity(document_id), "scope": self._scope}
        return await self._call(fetch.tool, fill(fetch.arguments, values), deadline)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        document = self._document(document_id, await self._fetch(document_id, deadline))
        self._read = document_id
        return document

    async def _still_reads(self, document_id: str, deadline: float) -> bool:
        """Whether the scope answers now as it answered this reader before: its listing
        names an item again, or the document this reader read last reads again. That
        document is no evidence when it is the one asked about, and no earlier one is
        tried. An empty page is no evidence: a lost connection may list nothing."""
        listing = self._mapping.listing
        if listing is not None and self._listed:
            try:
                arguments = fill(listing.arguments, {"scope": self._scope})
                result = await self._call(listing.tool, arguments, deadline)
                self._refuse_error(result)
                found = _at(self._value(result, listing.result), listing.items_path)
                if isinstance(found, list) and found:
                    _identity(_at(found[0], listing.id_path))
                    return True
            except ReaderError:
                pass
        if self._read is None or self._read == document_id:
            return False
        self._document(self._read, await self._fetch(self._read, deadline))
        return True

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """Whether the upstream still has the document. `gone` needs the mapped
        not-found answer and a scope that answered this reader before it and answers
        again after it; a denial, a timeout and every other failure are `unknown`,
        and no failure is raised."""
        if self._mapping.removed.mode != "fetch_not_found":
            return "unknown"
        try:
            result = await self._fetch(document_id, deadline)
            if _matches(self._mapping.removed.not_found, result):
                return "gone" if await self._still_reads(document_id, deadline) else "unknown"
            self._document(document_id, result)
        except ReaderError:
            return "unknown"
        self._read = document_id
        return "present"
