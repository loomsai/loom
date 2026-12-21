"""A namespace's catalogue for tests against a real ClickHouse (`knowledge.catalog`):
sources with their items and card descriptions, a follow-mode chat source, channels
waiting for their notice, and the namespace's pushed and repository sets.

Rows go straight to the stores as the governance refresh and the sets count write them,
so a test reads a catalogue of thousands of entries without syncing or counting
anything. Every row is written two minutes before the call, as a fresh generation: a
read starts no count that would replace the sets. Call it inside the stores a server
reads (`tests.integration._catalog.served`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from server.core.naming import new_mirror_name
from server.knowledge.app import catalog_admin
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as store
from server.knowledge.store import mirrors, sources
from server.knowledge.store.catalog import SETS_SOURCE, StatRow

CLOCKS = ("content", "permissions", "discoverability", "deletion")
Pending = Literal["public", "private"]
# The follow-mode source's own channel item, the first of the channels it reads.
OWN_CHANNEL = "F000"
# The channel waiting for its notice of the follow-mode source, and of the mirrored one.
PUBLIC_WAITING, PRIVATE_WAITING = "W001", "P001"
WAITING_FOR = timedelta(hours=3)


@dataclass(frozen=True)
class Deployment:
    org: str
    namespace: str
    at: datetime  # when every row was written
    # The chat sources whose items are described or not, `chat-00` on, in order.
    chats: list[KnowledgeSource] = field(default_factory=list)
    # The follow-mode chat source `follow`, and the mirrored chat source `private-chat`.
    follow: KnowledgeSource | None = None
    private: KnowledgeSource | None = None
    # The repository sets' `repo:<id>` tags, and the pushed sets' tags, in order.
    repositories: list[str] = field(default_factory=list)
    pushed: list[str] = field(default_factory=list)


def standing_body(at: datetime, *, clocks: bool = False) -> str:
    """A clocks row's body naming the item and count generations written at `at`, and
    with `clocks` each of the four clocks current at `at`."""
    when = at.isoformat()
    body: dict[str, Any] = {
        "items": {"at": when, "digest": "i"},
        "counts": {"read_at": when, "mark": "1:1", "at": when, "digest": "c"},
    }
    if clocks:
        body["clocks"] = {n: {"at": when, "bound_s": 3600, "state": "current"} for n in CLOCKS}
    return json.dumps(body)


async def add_source(
    org: str,
    namespace: str,
    name: str,
    items: list[dict[str, Any]],
    *,
    access: str = NAMESPACE_ACCESS,
    created_at: datetime | None = None,
) -> KnowledgeSource:
    """An active chat source of the namespace with `items`."""
    src = KnowledgeSource(
        org=org,
        namespace=namespace,
        name=name,
        kind="slack",
        source_id=str(uuid.uuid4()),
        items=items,
        created_at=created_at or datetime.now(UTC).replace(microsecond=0),
        access=access,
        active=True,
    )
    await sources.insert_source(src)
    return src


def source_rows(
    src: KnowledgeSource,
    at: datetime,
    channels: Sequence[tuple[str, int]],
    waiting: Sequence[str] = (),
    *,
    copies_in: str | None = None,
) -> list[StatRow]:
    """A source's generation at `at`, as the refresh writes it: an item and a count row
    for each (channel id, documents) of `channels`, an item row for each channel of
    `waiting`, waiting WAITING_FOR, and the clocks row naming them. Each channel is named
    by its id in lower case. `copies_in` is the namespace that holds the source's copies,
    its own unless it is mirrored; a mirrored source's items are private."""
    private = src.access != NAMESPACE_ACCESS

    def row(kind: Any, **columns: Any) -> StatRow:
        return store.stat_row(
            src.org,
            copies_in or src.namespace,
            src.source_id,
            home_namespace=src.namespace,
            source_name=src.name,
            kind=kind,
            computed_at=at,
            **columns,
        )

    out = [row("clocks", body=standing_body(at, clocks=True))]
    for cid, documents in channels:
        key = f"channel:{cid}"
        named = {"item_key": key, "item_name": cid.lower(), "item_private": private}
        out.append(row("item", **named, confirmation="confirmed"))
        since = at - timedelta(days=9)
        out.append(row("count", item_key=key, documents=documents, oldest_at=since, newest_at=at))
    for cid in waiting:
        out.append(
            row(
                "item",
                item_key=f"channel:{cid}",
                item_name=cid.lower(),
                item_private=private,
                follow_state="pending_notice",
                confirmation="pending_notice",
                pending_since=at - WAITING_FOR,
            )
        )
    return out


def set_rows(
    org: str,
    namespace: str,
    at: datetime,
    pushed: Sequence[tuple[str, int]],
    repositories: Sequence[tuple[str, int]] = (),
) -> list[StatRow]:
    """The namespace's sets counted at `at`, as the sets count writes them: a row for each
    (tag, documents) of `pushed` and of `repositories`, and the marker naming them."""

    def row(kind: Any, **columns: Any) -> StatRow:
        return store.stat_row(
            org,
            namespace,
            SETS_SOURCE,
            home_namespace=namespace,
            source_name="",
            kind=kind,
            computed_at=at,
            **columns,
        )

    marker = json.dumps({"sets": {"at": at.isoformat(), "digest": "s"}})
    return [
        *(row("pushed", item_key=t, documents=n, newest_at=at) for t, n in pushed),
        *(row("repo_set", item_key=t, documents=n, newest_at=at) for t, n in repositories),
        row("sets", body=marker),
    ]


async def private_waiting(
    org: str, namespace: str, channel: str, at: datetime, *, name: str = "private-chat"
) -> KnowledgeSource:
    """A mirrored chat source of the namespace that follows channels by name, whose rows,
    in the namespace's mirror, hold `channel` waiting for its notice since WAITING_FOR
    before `at`: no copy of it is read yet."""
    src = await add_source(
        org,
        namespace,
        name,
        [{"type": "follow", "include": ["team-*"], "exclude": []}],
        access="mirrored",
        created_at=at,
    )
    mirror = new_mirror_name()
    await mirrors.add_mirror(org, namespace, mirror)
    await mirrors.record_listing(org, mirror, src.source_id, src.name, at)
    await store.write_stats(source_rows(src, at, [], [channel], copies_in=mirror))
    return src


def _spread(total: int, parts: int) -> list[int]:
    """`total` in `parts` parts that differ by one at most, the larger first."""
    each, extra = divmod(total, parts)
    return [each + (n < extra) for n in range(parts)]


async def catalog_deployment(
    org: str,
    namespace: str,
    *,
    sources: int = 16,
    described_items: int = 100,
    undescribed_items: int = 2000,
    pushed_sets: int = 20,
    pushed_per_set: int = 50,
    repository_sets: int = 1,
    follow_channels: int = 500,
    pending: Sequence[Pending] = ("public", "private"),
) -> Deployment:
    """One namespace of `sources` sources:

    - the chat sources `chat-00` on, holding the `described_items` and
      `undescribed_items` channels between them, the described ones spread evenly, the
      channel of global index g holding g % 23 + 1 documents;
    - with `follow_channels` or a `public` waiting channel, the follow-mode chat source
      `follow`, which reads `follow_channels` channels, its own channel item OWN_CHANNEL
      the first, and with `public` has PUBLIC_WAITING waiting for its notice;
    - with `private`, the mirrored chat source `private-chat`, PRIVATE_WAITING waiting;

    and `pushed_sets` pushed sets of `pushed_per_set` documents each, tagged
    `archive:part-NN`, and `repository_sets` repository sets, each with its card."""
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
    has_follow = follow_channels > 0 or "public" in pending
    chats = sources - has_follow - ("private" in pending)
    items = described_items + undescribed_items
    assert chats > 0 or not items, "the items need a chat source to hold them"
    described = {g * items // described_items for g in range(described_items)}
    pushed = [f"archive:part-{n:02d}" for n in range(pushed_sets)]
    repositories = [f"repo:{0xA1B2C3D4E0 + n:010x}" for n in range(repository_sets)]
    rows = set_rows(
        org,
        namespace,
        at,
        [(t, pushed_per_set) for t in pushed],
        [(t, 12 + n) for n, t in enumerate(repositories)],
    )
    chat_sources: list[KnowledgeSource] = []
    first = 0
    for n, size in enumerate(_spread(items, chats) if chats else []):
        ids = [f"C{n}X{i:03d}" for i in range(size)]
        channels = [{"type": "channel", "id": c} for c in ids]
        src = await add_source(org, namespace, f"chat-{n:02d}", channels)
        topics = {
            f"channel:{c}": f"Topic {c}." for i, c in enumerate(ids) if first + i in described
        }
        await catalog_admin.insert_add_card(src, {"item_descriptions": topics})
        rows += source_rows(src, at, [(c, (first + i) % 23 + 1) for i, c in enumerate(ids)])
        chat_sources.append(src)
        first += size
    for n, tag in enumerate(repositories):
        card = {"description": f"The handbook of service {n}: setup and deploys."}
        repo_id = tag.removeprefix("repo:")
        await catalog_admin.repository_card(org, namespace, repo_id, card, origins=())
    follow = None
    if has_follow:
        follow = await add_source(
            org,
            namespace,
            "follow",
            [{"type": "follow", "include": ["*"]}, {"type": "channel", "id": OWN_CHANNEL}],
        )
        read = [(f"F{i:03d}", i % 5 + 1) for i in range(follow_channels)]
        waiting = [PUBLIC_WAITING] if "public" in pending else []
        rows += source_rows(follow, at, read, waiting)
    private = None
    if "private" in pending:
        private = await private_waiting(org, namespace, PRIVATE_WAITING, at)
    await store.write_stats(rows)
    return Deployment(org, namespace, at, chat_sources, follow, private, repositories, pushed)
