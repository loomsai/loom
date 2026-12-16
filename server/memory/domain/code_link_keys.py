"""The keys of a memory's links to code, of its PR and issue refs, and of the link
worker's queue."""

from __future__ import annotations

# a memory's identity: the columns a link and a queued write name it by
IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
# a link's sort key
LINK_KEY = ("org", "code_namespace", "path", "qualified_name", "namespace", "memory_id")
# an event ref's sort key (loom.memory_event_refs)
REF_KEY = ("org", "namespace", "memory_id", "code_namespace", "ref")
# a queued write's position: (queued_at µs, version, *IDENTITY)
QueuePosition = tuple[int, int, str, str, str, str, str, str]
