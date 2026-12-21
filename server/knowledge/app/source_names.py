"""The names `cost.summary` shows beside its source rows."""

from __future__ import annotations

from collections.abc import Sequence

from server.auth.context import OrgScopeFilter, admitted
from server.knowledge.store import sources as store


async def names_of(
    org: str, source_ids: Sequence[str], *, namespace: str | None, scope: OrgScopeFilter | None
) -> dict[str, str]:
    """The name of each of `source_ids` whose source lives in a namespace the summary
    reads: `namespace` when it names one, else what the org-wide `scope` admits. A removed
    source keeps its name, since its registry row stays; an id the registry no longer
    holds (its namespace erased, or its name taken by a newer source) or never held, and
    a source that lives elsewhere, have no entry."""
    found = await store.names_by_id(org, sorted({s for s in source_ids if s}))
    if namespace:
        readable = {namespace}
    elif scope is not None:
        readable = set(await admitted(scope, [ns for _, ns, _ in found]))
    else:
        return {}
    return {source_id: name for source_id, ns, name in found if ns in readable}
