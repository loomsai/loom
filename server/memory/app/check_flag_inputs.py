"""What a meeting decision's check flags are matched against (`check_flags.check_flags`):
the namespace's glossary, which is its live namespace-wide definitions' terms and aliases,
and the names its entity graph types as people, organisations, locations and places. Each
is one read per extraction run; a run that cannot read one flags without it."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Final

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.check_flags import NAME_TYPES
from server.memory.domain.definition_check import liveness_lapse
from server.memory.domain.definitions import written_names
from server.memory.store import entity_type_rows
from server.memory.store.definition_claims import definition_claims, definition_heads

MAX_GLOSSARY_TERMS: Final = 2000  # not a setting: the definitions one run's glossary read holds
# A definition whose term and aliases pass this many bytes together lends no term (the
# claims read withholds its names).
_NAMES_MAX: Final = 4096  # not a setting: far past the names of a real term


async def glossary_terms(org: str, namespace: str) -> tuple[str, ...]:
    """The terms and aliases, as written, of the namespace's live namespace-wide
    definitions, the first MAX_GLOSSARY_TERMS by key: `definition_heads`, then
    `definition_claims` of the heads that are not redacted. A definition labelled `high`
    lends none. Raises what a read raises."""
    heads = await definition_heads(org, namespace, scope=WHOLE_NAMESPACE, limit=MAX_GLOSSARY_TERMS)
    pairs = [(str(h["memory_id"]), int(h["version"])) for h in heads if not h["redacted"]]
    rows = await definition_claims(
        org, namespace, scope=WHOLE_NAMESPACE, heads=pairs, names_max=_NAMES_MAX
    )
    now = naive_utc_now()
    terms: dict[str, None] = {}
    for r in rows:
        lapse = liveness_lapse(
            status="active",
            invalid_at=r["invalid_at"],
            expires_at=to_naive_utc(r["expires_at"]),
            valid_to=to_naive_utc(r["valid_to"]),
            now=now,
        )
        if lapse is not None or not r["term"]:
            continue
        try:
            aliases = json.loads(r["aliases_raw"]) if r["aliases_raw"] else None
        except ValueError:
            # Aliases that are not JSON make no valid definition: it lends no term.
            continue
        terms.update(dict.fromkeys(written_names({"term": r["term"], "aliases": aliases})))
    return tuple(terms)


async def entity_names(org: str, namespace: str, candidates: Sequence[str]) -> tuple[str, ...]:
    """The canonical texts among `candidates` that the namespace's entity graph types as
    a person, organisation, location or place: one `entity_type_rows.entity_types` read.
    Raises what the read raises."""
    if not candidates:
        return ()
    types = await entity_type_rows.entity_types(
        get_client(), org=org, namespace=namespace, entities=candidates
    )
    return tuple(name for name, kind in types.items() if kind in NAME_TYPES)
