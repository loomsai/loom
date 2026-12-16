"""Which source namespaces a reader of copy rule run audit rows may read.

The audit row of `memory.copy_rule.run` is written in the destination namespace and
counts memories of the rule's source namespace. A count over a namespace is that
namespace's data, so a reader of the destination's audit trail gets those counts only
with the viewer role on the source (`caller_audit_subject`, which takes this module's
answer).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable

from server.auth.authz import row_reach
from server.auth.context import current_auth
from server.core.errors import LoomServerError
from server.identity.app.restricted_access import note_restricted_access
from server.memory.domain.copy_rules import RUN_EVENT
from server.operations.base import Role

log = logging.getLogger(__name__)

_REACH_UNCHECKED = (
    "%s: the caller's reach of a copy rule's source could not be checked (%s); "
    "its counts are withheld"
)


async def readable_sources(org: str, rows: Iterable[tuple[str, str]], *, op: str) -> frozenset[str]:
    """The source namespaces, among those the copy rule run rows of `rows` name, that
    the caller reads. `rows` are `(event_type, subject)` pairs of one answer of `op`.

    Each distinct source takes one scope check, the one a read of that namespace takes,
    and a source the caller reads leaves the restricted-access audit row such a read
    leaves. A check that cannot be made, or whose grant could not be read, leaves its
    source out and is logged, so its counts are withheld. Rows of other events cost no
    check."""
    sources: set[str] = set()
    for event_type, subject in rows:
        if event_type != RUN_EVENT:
            continue
        try:
            parsed = json.loads(subject)
        except ValueError:
            continue
        source = parsed.get("from_namespace") if isinstance(parsed, dict) else None
        if isinstance(source, str) and source:
            sources.add(source)
    readable: set[str] = set()
    for source in sorted(sources):
        try:
            reach = await row_reach(org, source, Role.VIEWER)
        except LoomServerError as e:
            log.warning(_REACH_UNCHECKED, op, type(e).__name__)
            continue
        if reach is None:
            log.warning(_REACH_UNCHECKED, op, "its grant was not read")
        elif reach:
            readable.add(source)
            await note_restricted_access(
                current_auth(), op=op, org=org, namespace=source, transport="op"
            )
    return frozenset(readable)
