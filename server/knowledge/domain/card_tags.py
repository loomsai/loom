"""The tags Loom keeps on every copy of a source or a repository document set, and how a
write and a rewrite compute them: the card's admin tags, its item tags and the facet tags
Loom computes, `channel:<name>` on a chat item, `created:<YYYY-MM>`, `author:<name>` on
the item types the source tags and a served source's `repo:<id>` (`managed`);
`path_facets` names a repository document's directories as `path:<name>` facets
(docs/features/knowledge.md, Source cards). Pure: the reads and the rewrites are
`server.knowledge.app.catalog_tags`.

A stamp records the admin and item tags it added in the copy's metadata
(`source_catalog_tags`), so a later rewrite finds one that left the card. A facet tag is
found by its prefix, among the source's managed prefixes alone, and never listed, so the
stamp holds no person's name for an erasure to find. A tag the writer gave the copy
itself is never listed either, even when the card holds it too, so a worker's own tags
and a kind's own tags are never taken off.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.core.datetimes import parse_iso_aware
from server.knowledge.domain import kinds
from server.knowledge.domain.catalog_card import CHANNEL_ITEM, TAG_VALUE_MAX, item_key_of
from server.knowledge.domain.source_fields import (
    AUTHOR_KEY,
    CATALOG_TAGS_KEY,
    CREATED_KEY,
    ITEM_TYPE_KEY,
)
from server.knowledge.domain.sources import KnowledgeSource, is_worker_source, served

# In the digest: a change to what `managed` computes rewrites every copy once.
MANAGED_VERSION = 1
CHANNEL_PREFIX = "channel:"
CREATED_PREFIX = "created:"
REPO_PREFIX = "repo:"
PATH_PREFIX = "path:"
_FACET_DROPPED = re.compile(r"[\s,]")


@dataclass(frozen=True, slots=True)
class Wanted:
    """What an owner's copies are to carry, and the prefixes a rewrite may take off."""

    admin: tuple[str, ...] = ()
    item_tags: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    channel_names: Mapping[str, str] = field(default_factory=dict)  # chat channel id -> name
    repo_tag: str = ""  # a served source's `repo:<id>`; '' none
    # The document item types (metadata `source_item_type`) tagged with their author.
    author_types: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()
    card_version: int = 0  # the card row's version; 0 with none

    @property
    def digest(self) -> str:
        """Changes with every input of `managed` and with MANAGED_VERSION."""
        body = {
            "version": MANAGED_VERSION,
            "admin": sorted(self.admin),
            "items": {key: sorted(tags) for key, tags in self.item_tags.items()},
            "channels": dict(self.channel_names),
            "repo": self.repo_tag,
            "authors": sorted(self.author_types),
            "prefixes": sorted(self.prefixes),
        }
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def managed_prefixes(src: KnowledgeSource) -> tuple[str, ...]:
    """The prefixes a rewrite of the source's copies takes off: its kind's facet prefixes,
    and `repo:` for a served source. None for a worker source, whose put tags are its
    own, nor ever a kind's own tag prefixes, which its turn writes."""
    if is_worker_source(src):
        return ()
    spec = kinds.spec(src.kind)
    own = spec.facet_prefixes if spec is not None else ()
    return (*own, REPO_PREFIX) if served(src) else own


def facet_value(value: str) -> str:
    """A facet tag's value: lower-cased, without spaces and commas, cut to the card tag
    shape's value bound."""
    return _FACET_DROPPED.sub("", value.lower())[:TAG_VALUE_MAX]


def channel_tag(cid: str, name: str = "") -> str:
    """A chat channel's facet tag, `channel:<name>` (`facet_value`), its id when it has no
    name; '' when that leaves no value."""
    value = facet_value(name or cid)
    return CHANNEL_PREFIX + value if value else ""


def path_facets(path: str, root: str, segments: int) -> list[str]:
    """`path:<directory>` for each of the first `segments` directories of the file at
    `path` under `root` (`facet_value`), outermost first and distinct; [] when `segments`
    is not positive or `path` is not under `root`."""
    if segments <= 0:
        return []
    dirs = [d for d in path.split("/")[:-1] if d]
    base = [d for d in root.split("/") if d]
    if dirs[: len(base)] != base:
        return []
    values = (facet_value(d) for d in dirs[len(base) :][:segments])
    return list(dict.fromkeys(PATH_PREFIX + v for v in values if v))


def managed(
    w: Wanted, *, uri: str, metadata: Mapping[str, Any], channel_name: str = ""
) -> tuple[str, ...]:
    """The managed tags of the copy at `uri` with `metadata`, sorted and distinct: the
    admin tags, its item's tags, `channel:<name>` for a chat address (`channel_name` when
    the writer has it, else the state's name for the channel, else its id),
    `created:<YYYY-MM>` from `source_created_at`, `author:<name>` when its
    `source_item_type` is one the source tags, and the repository tag."""
    item = item_key_of(uri)
    tags = [*w.admin, *w.item_tags.get(item, ())]
    if CHANNEL_PREFIX in w.prefixes and item.startswith(CHANNEL_ITEM):
        cid = item.removeprefix(CHANNEL_ITEM)
        if tag := channel_tag(cid, channel_name or w.channel_names.get(cid, "")):
            tags.append(tag)
    if CREATED_PREFIX in w.prefixes and (at := parse_iso_aware(metadata.get(CREATED_KEY))):
        tags.append(f"{CREATED_PREFIX}{at:%Y-%m}")
    if str(metadata.get(ITEM_TYPE_KEY) or "") in w.author_types:
        tags += kinds.author_tags(str(metadata.get(AUTHOR_KEY) or ""), on=True)
    if w.repo_tag:
        tags.append(w.repo_tag)
    return tuple(sorted(set(tags)))


def own_tags(tags: Sequence[str], stamped: Sequence[str], prefixes: Sequence[str]) -> list[str]:
    """The tags of a copy its writer gave it: neither listed by its last stamp nor under
    a managed prefix. The system tags and a kind's own tags are among them."""
    drop, under = set(stamped), tuple(prefixes)
    return [t for t in tags if t not in drop and not t.startswith(under)]


def rewritten(
    tags: Sequence[str], stamped: Sequence[str], want: Sequence[str], prefixes: Sequence[str]
) -> list[str]:
    """`tags` without the previously stamped ones and any under `prefixes`, then `want`;
    first occurrences kept, so the system tags and a kind's own tags keep their place."""
    return list(dict.fromkeys([*own_tags(tags, stamped, prefixes), *want]))


def listed(
    tags: Sequence[str], stamped: Sequence[str], want: Sequence[str], prefixes: Sequence[str]
) -> list[str]:
    """What the stamp of a copy brought to `want` lists: the managed tags its writer did
    not give it itself, so a card that drops a tag the writer also gave leaves it on, and
    none under a managed prefix, which finds those itself."""
    own, under = set(own_tags(tags, stamped, prefixes)), tuple(prefixes)
    return [t for t in want if t not in own and not t.startswith(under)]


def needs_rewrite(
    tags: Sequence[str], stamped: Sequence[str], want: Sequence[str], prefixes: Sequence[str]
) -> bool:
    """Whether a copy is to be written again: a tag to add or to take off, in any order.
    A stamp alone never is: a tag the copy carries that the stamp does not list is its
    writer's own (`own_tags`) unless a managed prefix finds it, and a listed tag the copy
    no longer carries takes nothing off."""
    return sorted(rewritten(tags, stamped, want, prefixes)) != sorted(tags)


def stamp(
    w: Wanted,
    tags: Sequence[str],
    *,
    uri: str,
    metadata: Mapping[str, Any],
    channel_name: str = "",
) -> tuple[list[str], dict[str, Any]]:
    """A write's tags and metadata with the managed tags of `uri`: in the tags, and the
    admin and item tags the writer did not give itself listed under `source_catalog_tags`
    (`listed`)."""
    want = managed(w, uri=uri, metadata=metadata, channel_name=channel_name)
    return rewritten(tags, (), want, w.prefixes), stamped_metadata(
        metadata, listed(tags, (), want, w.prefixes)
    )


def stamped_metadata(metadata: Mapping[str, Any], tags: Sequence[str]) -> dict[str, Any]:
    """`metadata` listing `tags` under `source_catalog_tags`, or without the key when
    there is none."""
    rest = {k: v for k, v in metadata.items() if k != CATALOG_TAGS_KEY}
    return {**rest, CATALOG_TAGS_KEY: list(tags)} if tags else rest


def stamped_of(metadata: Mapping[str, Any]) -> list[str]:
    """The managed tags a copy's last stamp listed; none for a value that is no list."""
    value = metadata.get(CATALOG_TAGS_KEY)
    return [t for t in value if isinstance(t, str)] if isinstance(value, list) else []
