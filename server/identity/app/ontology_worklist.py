"""The possibly stale vocabulary entries of one namespace, as the namespace's worklist
lists them to its admins (`stale_term`)."""

from __future__ import annotations

from typing import Final

from server.core.ch import own_write_reads
from server.identity.domain.ontology_refs import by_entry
from server.identity.store import ontology as ontology_store
from server.identity.store import ontology_refs as store
from server.memory.domain.worklist import STALE_TERM, Caller, Entry

# not a setting: past it the worklist says "1000+", as a stale section's count does
STALE_TERM_COUNT_CAP: Final = 1000


async def stale_terms(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's possibly stale entries, the oldest flag first: the count up to the
    cap and at most `limit` entries. Every admin of the namespace is answered the same.
    An entry names the vocabulary entry and its worst state, never a path, symbol or
    repository. Only rows of accepted entries that still store their ref count, so a
    retired entry or a removed ref leaves the list at once."""
    # a confirmation or an edit just made is seen, on any replica
    with own_write_reads():
        stored = await ontology_store.stored_refs(org, namespace)
        rows = await store.stale_rows(org, namespace)
    held = [
        r
        for r in rows
        if (e := stored.get((r["kind"], r["name"])))
        and e[0] == "accepted"
        and r["declared"] in e[1]
    ]
    entries = by_entry(held)
    capped = len(entries) > STALE_TERM_COUNT_CAP
    page = sorted(entries.items(), key=lambda kv: (kv[1].since, kv[0]))[:limit]
    return (
        min(len(entries), STALE_TERM_COUNT_CAP),
        capped,
        [
            Entry(
                kind=STALE_TERM,
                target_kind="ontology",
                target_key=f"{kind}/{name}",
                agent="-",
                ref=f"{kind}/{name}",
                revision=None,
                state=stale.worst,
                label=name,
                waiting_since=stale.since,
            )
            for (kind, name), stale in page
        ],
    )
