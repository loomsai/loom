"""The people read: the decision keys whose owner or decision maker is one of a set of
people, by the people tags a decision's memory row carries (`decision_people.people_tags`).
No other store indexes a person (docs/architecture/decision-lineage.md, Versions and their
sources)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Final, NamedTuple

from server.core.ch import decision_reads
from server.memory.domain.decision_schema import MAKER_TAG, OWNER_TAG
from server.memory.store import decision_people as store

# The tag prefix of each people field the read takes.
FIELD_TAGS: Final = {"owner": OWNER_TAG, "decision_maker": MAKER_TAG}
# not a setting: the namespaces one statement binds
NAMESPACES_PAGE: Final = 500


class Named(NamedTuple):
    namespace: str
    memory_key: str
    fields: frozenset[str]  # the people fields that name one of the person keys


async def naming(
    org: str,
    namespaces: Sequence[str],
    person_keys: Collection[str],
    *,
    fields: frozenset[str] = frozenset(FIELD_TAGS),
    limit: int,
    after: tuple[str, str] | None = None,
) -> list[Named]:
    """The decision keys of `namespaces` whose rows not deleted name any of `person_keys`
    in one of `fields` (`owner`, `decision_maker`), each with the fields that match, at
    most `limit`, ordered by (namespace, key) after the keyset cursor `after`. A row need
    not be served now (an expired one counts): a caller that serves decisions applies its
    own liveness. A namespace list longer than `NAMESPACES_PAGE` is read a page at a
    time."""
    unknown = fields - set(FIELD_TAGS)
    if unknown:
        raise ValueError(f"no people field {sorted(unknown)}")
    prefixes = {FIELD_TAGS[f]: f for f in fields}
    tags = [f"{p}{k}" for p in sorted(prefixes) for k in sorted(set(person_keys)) if k]
    cursor = after or ("", "")
    pages = sorted({n for n in namespaces if n >= cursor[0]})
    out: list[Named] = []
    with decision_reads():
        for start in range(0, len(pages), NAMESPACES_PAGE):
            if len(out) >= limit or not tags:
                break
            found = await store.tagged(
                org,
                pages[start : start + NAMESPACES_PAGE],
                tags,
                limit=limit - len(out),
                after=cursor,
            )
            out += [Named(t.namespace, t.memory_key, _fields(t.tags, prefixes)) for t in found]
    return out


def _fields(tags: Sequence[str], prefixes: dict[str, str]) -> frozenset[str]:
    return frozenset(field for p, field in prefixes.items() if any(t.startswith(p) for t in tags))
