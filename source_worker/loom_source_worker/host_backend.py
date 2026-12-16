"""The backend of a worker that runs beside an account host.

The host adds the credential of every tool call, so the backend holds none: the two
functions the host supplies are its whole reach. It serves one home namespace and the
connections the host allowed for indexing, and refuses a source outside them before a
tool is listed or called.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .mapping import Mapping
from .readers.mcp_mapped import MappedReader
from .sync_binding import SyncBinding
from .sync_types import ReaderError, SourceReader, ToolDefinition, ToolResult

log = logging.getLogger(__name__)

# The reader a source's assignment names for this backend.
READER = "mcp_mapped"
# A connection id at the worker: the stricter of the server's bound and this one.
_REF = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
# The codes the engine counts on one document before it goes on with the turn.
_ONE_DOCUMENT = frozenset({"protocol", "too_large", "denied"})

# The host's two functions: `call_tool(ref, tool, arguments)` and `list_tools(ref)`.
# Each raises `ReaderError` with one of the reader's codes, and nothing else.
CallTool = Callable[[str, str, dict[str, Any]], Awaitable[ToolResult]]
ListTools = Callable[[str], Awaitable[list[ToolDefinition]]]


async def guarded[*A, T](function: Callable[[*A], Awaitable[T]], *arguments: *A) -> T:
    """The answer of `function(*arguments)`, one call of a host function. Whatever it
    raises besides `ReaderError`, when it is called or when its answer is awaited, is
    `upstream_unavailable`: the turn fails and backs off, nothing is read or retired,
    and none of the host's own text reaches a log."""
    try:
        return await function(*arguments)
    except ReaderError:
        raise
    except Exception as e:  # noqa: BLE001 — a host function's own error ends the turn by a code
        log.warning("a host function raised %s: upstream_unavailable", type(e).__name__)
        raise ReaderError("upstream_unavailable") from None


class _Connection:
    """`ToolCaller` for one connection of the host. The reader holds each call to its
    deadline, so the host's functions are given none."""

    def __init__(self, ref: str, call_tool: CallTool, list_tools: ListTools) -> None:
        self._ref, self._call_tool, self._list_tools = ref, call_tool, list_tools

    async def list_tools(self) -> list[ToolDefinition]:
        try:
            return await guarded(self._list_tools, self._ref)
        except ReaderError as e:
            if e.code not in _ONE_DOCUMENT:
                raise
            # A listing reads no document. The reader lists the tools inside its first
            # call, which may be a document's fetch: counted on that document, the
            # refusal would repeat for each of the others and the turn would end
            # without an error.
            log.warning("the tool listing was refused with %s: upstream_unavailable", e.code)
            raise ReaderError("upstream_unavailable") from None

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        return await guarded(self._call_tool, self._ref, name, arguments)


class HostBackend:
    """`SyncBackend` beside an account host. `mappings` are the read mappings the host
    holds, by digest; `allowed_refs` the connections it allowed for indexing;
    `home_namespace` the one namespace whose sources this worker syncs."""

    def __init__(
        self,
        call_tool: CallTool,
        list_tools: ListTools,
        *,
        mappings: dict[str, Mapping],
        allowed_refs: frozenset[str],
        home_namespace: str,
    ) -> None:
        self._call_tool, self._list_tools = call_tool, list_tools
        self._mappings = dict(mappings)
        self._allowed_refs = allowed_refs
        self._home_namespace = home_namespace

    def _allowed(self, ref: str) -> bool:
        return ref in self._allowed_refs and _REF.fullmatch(ref) is not None

    async def bind(self, binding: SyncBinding) -> SourceReader:
        if not self._allowed(binding.ref) or binding.namespace != self._home_namespace:
            raise ReaderError("tool_not_allowed")
        mapping = self._mappings.get(binding.profile_digest)
        listed = {"listed": True, "selected": False}.get(binding.selection)
        if mapping is None or listed is None:
            raise ReaderError("mapping_changed")
        listing = mapping.listing
        # A listed source needs the mapping's listing, and a selected one a mapping
        # without it: that reader would list an empty scope.
        if listed != (listing is not None) or binding.changed_since != (
            listing is not None and listing.changed_since
        ):
            raise ReaderError("mapping_changed")
        if listed and len(binding.items) != 1:
            raise ReaderError("protocol")
        return MappedReader(
            mapping,
            _Connection(binding.ref, self._call_tool, self._list_tools),
            items=[] if listed else list(binding.items),
            scope=binding.items[0] if listed else "",
        )

    async def still_bound(self, binding: SyncBinding) -> bool:
        return self._allowed(binding.ref)
