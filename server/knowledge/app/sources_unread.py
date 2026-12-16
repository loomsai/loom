"""The sources of collections no one can read: what a user erasure's status names.

A user erasure revokes the person's grants and retires no source, so a collection whose
last reader was erased keeps syncing documents nobody reads. A collection with no grant
is opened by a platform administrator alone, so no list shows it to the organization's
administrator. This read is the organization's present state, not a record of one
erasure: it changes nothing, and it empties when a reader is granted or the source goes.
"""

from __future__ import annotations

from server.auth import context as auth_context
from server.auth import sharing
from server.identity.app.grants import collections_without_reader
from server.knowledge.store import sources as sources_repo

# Sources one read examines, in (namespace, name) order.
# not a setting: the wire contract of `erasure.status` (its field says 1000)
EXAMINED_LIMIT = 1000
# Sources one answer lists.
# not a setting: the wire contract of `erasure.status` (its field says 100)
LISTED_LIMIT = 100


async def sources_without_reader(org: str) -> tuple[list[tuple[str, str, str]], bool]:
    """(`(namespace, name, kind)` of the first `LISTED_LIMIT` active sources of `org`'s
    collections that no person, group, agent or everyone grant reads, whether more exist
    than were examined or listed). A restricted collection hidden from the caller is left
    out. Raises what its reads raise, and when the restricted set could not be read: the
    caller answers no list rather than a partial one."""
    hidden = await auth_context.restricted_namespaces_hidden_from(org)
    if hidden == ["*"]:
        raise RuntimeError("restricted_set_unread")
    sources = await sources_repo.collection_sources(org, hidden=hidden, limit=EXAMINED_LIMIT + 1)
    more = len(sources) > EXAMINED_LIMIT
    examined = sources[:EXAMINED_LIMIT]
    if not examined:
        return [], False
    tree = await sharing.tree(org)
    lineages = {namespace: tree.lineage(namespace) for namespace, _, _ in examined}
    unread = await collections_without_reader(org, lineages)
    left = [source for source in examined if source[0] in unread]
    return left[:LISTED_LIMIT], more or len(left) > LISTED_LIMIT
