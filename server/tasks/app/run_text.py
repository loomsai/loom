"""A run's free text as it is stored: cleaned (`run_text.clean`), then emptied when a
blacklist pattern of the run's namespace matches it, the hit counted, as `observe.record`
keeps a step but not its content."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from server.memory.app import blacklist_guard
from server.tasks.domain.run_text import clean


async def masked(
    org: str, namespace: str, values: Mapping[str, tuple[str, int]]
) -> tuple[dict[str, str], list[str]]:
    """Each named text (`field: (text, limit)`) cleaned to its limit, then '' when a
    blacklist pattern of `namespace` matches it; and each field so emptied, as
    `"<field>: blacklisted"`."""
    cleaned = {f: clean(text, limit) for f, (text, limit) in values.items()}
    blocked = await blacklisted(org, namespace, cleaned.values())
    skipped = [f"{f}: blacklisted" for f, text in cleaned.items() if text in blocked]
    return {f: "" if text in blocked else text for f, text in cleaned.items()}, skipped


async def masked_texts(org: str, namespace: str, texts: Sequence[tuple[str, int]]) -> list[str]:
    """Each `(text, limit)` in order, stored as `masked` stores a named one."""
    cleaned = [clean(text, limit) for text, limit in texts]
    blocked = await blacklisted(org, namespace, cleaned)
    return ["" if text in blocked else text for text in cleaned]


async def blacklisted(org: str, namespace: str, texts: Iterable[str]) -> set[str]:
    """The cleaned `texts` a blacklist pattern of `namespace` matches, each hit counted:
    one check per distinct non-empty text."""
    blocked: set[str] = set()
    for text in dict.fromkeys(t for t in texts if t):
        hit = await blacklist_guard.find_match(org=org, namespace=namespace, value=text)
        if hit is not None:
            await blacklist_guard.note_hit(hit.pattern_id)
            blocked.add(text)
    return blocked
