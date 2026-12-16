"""A repository's check state as a reader is told it: whether the anchor worker has
followed its trunk to the indexed head, and if not, why. Cached a minute per repository,
so a page of marks costs at most two state reads and never reads the anchors."""

from __future__ import annotations

from collections.abc import Sequence

from server.code.app import memory_links as code
from server.code.domain.index import repo_documents
from server.core.datetimes import naive_utc_now
from server.core.ttl_cache import TtlCache
from server.knowledge.app import anchor_reconcile
from server.knowledge.domain import anchor_check
from server.knowledge.domain.anchor_check import CHECKED_MARK, PASS_KEY, CheckState, PassDetail
from server.settings import settings

# not a setting: bounds how stale a served check state is
CHECK_STATE_TTL_S = 60
_KEYS = ("git_head", CHECKED_MARK, PASS_KEY, repo_documents.STATE_KEY)
_STATES: TtlCache[tuple[str, str], CheckState] = TtlCache(
    CHECK_STATE_TTL_S, name="knowledge.anchor_check_states", maxsize=4096
)


async def check_states(org: str, repo_ids: Sequence[str]) -> dict[str, CheckState]:
    """repo id -> its check state, for each of `repo_ids`; an id no configured repository
    has reads `not_checked`, `unknown`. One read of the trunks' state rows and one of the
    org's reconcile cursor, for the ids not cached."""
    out: dict[str, CheckState] = {}
    rest: list[str] = []
    for rid in dict.fromkeys(repo_ids):
        hit = _STATES.get((org, rid))
        if hit is not None:
            out[rid] = hit
        else:
            rest.append(rid)
    if not rest:
        return out
    cns_of = {rid: code.namespace_for_tags(org, [f"repo:{rid}"]) for rid in rest}
    trunks = sorted({(org, c) for c in cns_of.values() if c})
    states = await code.index_states(trunks, _KEYS) if trunks else {}
    # a pass detail that does not decode reads as none, as the worker reads it
    details = anchor_check.pass_details(
        {cns: st[PASS_KEY] for (_, cns), st in states.items() if PASS_KEY in st}
    )
    cursor = await anchor_reconcile.reconcile_cursor(org).read()
    now = naive_utc_now()
    for rid, cns in cns_of.items():
        st = states.get((org, cns), {})
        detail = details.get(cns, PassDetail.EMPTY)
        options = repo_documents.parse(st.get(repo_documents.STATE_KEY, {}).get("detail"))
        state = anchor_check.check_state(
            repo_id=rid,
            cns=cns,
            worker_on=settings.code_doc_anchors_enabled,
            indexed_head=st.get("git_head", {}).get("value", ""),
            checked=st.get(CHECKED_MARK, {}).get("value", ""),
            detail=detail,
            reconciled_once=bool(cursor.get("reconciled_at")),
            anchored=detail.anchored,
            documents_on=options is not None and options.enabled,
            now=now,
        )
        _STATES.put((org, rid), state)
        out[rid] = state
    return out
