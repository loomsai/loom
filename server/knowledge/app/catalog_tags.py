"""The reads and rewrites that keep a card's tags on every copy of a source or a
repository document set (`server.knowledge.domain.card_tags` computes them;
docs/features/knowledge.md, Source cards).

Every write path stamps them (`card_tags.stamp`) from the owner's wanted tags read here
through a cache (`wanted_for`, `wanted_for_repository`): the sync's `write_document`, a
worker's put and a repository set's write.

`retag` brings the copies of a card owner whose wanted tags changed to them, run by the
catalogue leg of the governance worker or, for a mirrored source, at the end of its sync
turn under bounds of its own (`catalog_leg`): pages of copies read by address with no
FINAL, and up to RETAG_BATCH of those that differ rewritten under one claim hold, one
heads read, one suite admission, one chunk copy and one insert. The chunks are copied to
the new versions with the new tags, so the `tags` filter of a search follows, and
nothing is embedded again. A copy's text and permission list never change. The digest
the leg last applied and its cursor are kept in one `loom.code_index_state` row per
owner (`card_tag_state`), in the namespace of its copies.
"""

from __future__ import annotations

import itertools
import json
import logging
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.code.app.index.pass_budget import PassBudget
from server.code.domain.index.remote import entry_tag
from server.code.domain.index.repos import configured_repos, repo_members
from server.core.background import bounded_gather
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.pg_lease import PublicationPending
from server.core.ttl_cache import TtlCache
from server.knowledge.app import document_gate, source_claims, writes
from server.knowledge.domain import kinds
from server.knowledge.domain.card_tag_state import (
    Cursor,
    OwnerState,
    moved,
    repository_state_key,
    source_state_key,
)
from server.knowledge.domain.card_tags import (
    CHANNEL_PREFIX,
    REPO_PREFIX,
    Wanted,
    listed,
    managed,
    managed_prefixes,
    needs_rewrite,
    rewritten,
    stamped_metadata,
    stamped_of,
)
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    REPO_DOCUMENTS_ACTOR,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    home,
    json_object,
    served,
    turn_lease_name,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import documents
from server.knowledge.store import sources as source_store
from server.knowledge.store.pg_documents import HeadMoved
from server.settings import settings

log = logging.getLogger(__name__)

RETAG_BATCH = 200  # not a setting: copies one claim hold, admission, chunk copy and insert take
SCAN_PAGE = 2000  # not a setting: copies one candidate read proposes
READS_AT_ONCE = 8  # not a setting: the per-org channel name reads a pass has in flight
ROUTE = "knowledge.catalog.retag"


@dataclass(frozen=True, slots=True)
class Owner:
    """A card owner: a source or a repository document set, and where its copies are."""

    org: str
    namespace: str  # the card's namespace
    card_key: str  # the source's name, or `repo:<repository>`
    source: KnowledgeSource | None  # None for a repository set
    actor: str  # the writer of its copies
    copies: tuple[str, str]  # (namespace, ownership tag) of its copies
    state_at: tuple[str, str]  # (namespace, state key) of its state row
    lease: str
    # Every writer of its copies holds `lease`, so no write is in flight during a visit.
    fenced: bool = True

    @property
    def card(self) -> tuple[str, str, str]:
        """Its card's key: (namespace, card key, source id), '' for a repository set's."""
        source_id = self.source.source_id if self.source is not None else ""
        return self.namespace, self.card_key, source_id


def source_owner(src: KnowledgeSource) -> Owner | None:
    """The source's copies in its home (`domain.home`), its state beside them, so a
    mirrored source's cursor, which names mirror addresses, stays in the mirror; its
    lease is its sync turn's. None for an access this build does not know, or a mirrored
    source whose mirror is not known."""
    try:
        at = home(src)
    except ValueError:
        return None
    return Owner(
        org=src.org,
        namespace=src.namespace,
        card_key=src.name,
        source=src,
        actor=SYNC_WORKER_ACTOR,
        copies=at,
        state_at=(at[0], source_state_key(src.source_id)),
        lease=turn_lease_name(src.org, src.namespace, src.name),
    )


def repository_owner(org: str, namespace: str, repo_id: str) -> Owner:
    """A repository set's documents, tagged `repo:<repository>` and written by the code
    index, which holds no lease of the set's own: not fenced."""
    key = REPO_PREFIX + repo_id
    return Owner(
        org=org,
        namespace=namespace,
        card_key=key,
        source=None,
        actor=REPO_DOCUMENTS_ACTOR,
        copies=(namespace, key),
        state_at=(namespace, repository_state_key(repo_id)),
        lease=f"catalog-repo:{org}:{namespace}:{repo_id}",
        fenced=False,
    )


# A write path reads an owner's card at most once per runtime-override refresh in each
# process; a card edit reaches new writes within it (`cards_settled`). A failed read is
# never kept.
_CARDS: TtlCache[tuple[str, str, str, str], Wanted] = TtlCache(
    lambda: settings.runtime_overrides_refresh_seconds, name="knowledge.catalog_tags"
)


def cards_settled(w: Wanted, now: datetime) -> bool:
    """Whether no process's cached card can be older than `w`'s any more: the card's
    version is its write time on ClickHouse's clock in nanoseconds (`next_version`), and
    a card is cached for `runtime_overrides_refresh_seconds` from before its read. A
    write that stamped from an older card before then may still be in flight: a fenced
    owner's visit waits it out under the lease, and an unfenced owner's first full scan
    since its card moved is followed by one more (`retag`)."""
    edited = datetime.fromtimestamp(w.card_version / 1e9, UTC)
    return now >= edited + timedelta(seconds=settings.runtime_overrides_refresh_seconds)


def source_repo_tag(src: KnowledgeSource) -> str:
    """The `repo:<id>` tag a served source's documents carry: its trunk's, else its
    `repo` setting's; '' none."""
    return trunk_repo_tag(src) or (f"{REPO_PREFIX}{src.repo}" if src.repo else "")


def trunk_repo_tag(src: KnowledgeSource) -> str:
    """`repo:<id>` for a source on a repository's trunk code namespace, else ''."""
    entries = configured_repos()  # one snapshot for both lookups
    cfg = next((c for c in entries if (c.org, c.namespace) == (src.org, src.namespace)), None)
    if cfg is None:
        return ""
    members = repo_members(cfg.org, cfg.repo, entries)
    if members[0].namespace != src.namespace:
        return ""
    return entry_tag(cfg.git_remote, cfg.repo)


def _card_part(row: Mapping[str, Any] | None) -> Wanted:
    """The card's part of an owner's wanted tags; none without a row."""
    if row is None:
        return Wanted()
    return Wanted(
        admin=tuple(row["tags"]),
        item_tags={item: tuple(tags) for item, tags in row["item_tags"].items()},
        card_version=int(row["version"]),
    )


async def _card(org: str, card: tuple[str, str, str]) -> Wanted:
    """The card's part of an owner's wanted tags, through the cache; a row of another
    source id is none."""
    key = (org, *card)
    if (hit := _CARDS.get(key)) is not None:
        return hit
    started = time.monotonic()
    found = _card_part((await catalog_store.read_card_tags([key])).get(key))
    _CARDS.put(key, found, started=started)
    return found


def _source_wanted(src: KnowledgeSource, card: Wanted, channel_names: Mapping[str, str]) -> Wanted:
    """The source's wanted tags from its card's part and its channels' names."""
    return Wanted(
        admin=card.admin,
        item_tags=card.item_tags,
        channel_names=channel_names,
        repo_tag=source_repo_tag(src) if served(src) else "",
        author_types=kinds.author_types(src),
        prefixes=managed_prefixes(src),
        card_version=card.card_version,
    )


async def wanted_for(src: KnowledgeSource) -> Wanted:
    """A write's wanted tags of the source: its card's, through the cache, a served
    source's repository tag and the item types it tags with their author
    (`kinds.author_types`). The writer names a chat item's channel itself."""
    return _source_wanted(src, await _card(src.org, (src.namespace, src.name, src.source_id)), {})


async def wanted_for_repository(org: str, namespace: str, repo_id: str) -> Wanted:
    """A write's wanted tags of a repository set: its card's, through the cache. No prefix
    is managed: a rewrite takes off only what a stamp wrote."""
    return await _card(org, (namespace, REPO_PREFIX + repo_id, ""))


async def wanted_of(owners: Sequence[Owner]) -> list[Wanted]:
    """Each owner's wanted tags read afresh, in order: the cards in one read across orgs,
    which this process's writes then read from the cache, and the channel names of the
    sources whose kind tags chat channels in one read of the sync states per org,
    READS_AT_ONCE reads at a time."""
    keys = [(o.org, *o.card) for o in owners]
    started = time.monotonic()
    rows = await catalog_store.read_card_tags(keys)
    cards = {key: _card_part(rows.get(key)) for key in keys}
    for key, card in cards.items():
        _CARDS.put(key, card, started=started)
    sources = [o.source for o in owners if o.source is not None]
    names = await _channel_names([s for s in sources if CHANNEL_PREFIX in managed_prefixes(s)])
    return [
        cards[key]
        if o.source is None
        else _source_wanted(o.source, cards[key], names.get(o.source.source_id, {}))
        for o, key in zip(owners, keys, strict=True)
    ]


async def _channel_names(sources: Sequence[KnowledgeSource]) -> dict[str, dict[str, str]]:
    """{source id: {channel id: name}} as each chat source's sync state keeps them (a
    mirrored source's under its mirror and id), one read per org."""
    by_org: dict[str, dict[tuple[str, str], str]] = {}  # org -> {(namespace, key): source id}
    for src in sources:
        mirrored = src.access == MIRRORED_ACCESS
        at = (src.mirror, src.source_id) if mirrored else (src.namespace, src.name)
        by_org.setdefault(src.org, {})[at] = src.source_id
    out: dict[str, dict[str, str]] = {}

    async def read(org: str, keys: dict[tuple[str, str], str]) -> None:
        states = await source_store.read_states_of(org, keys)
        for at, source_id in keys.items():
            out[source_id] = _names(json_object((states.get(at) or {}).get("detail", "")))

    await bounded_gather(READS_AT_ONCE, [read(org, keys) for org, keys in by_org.items()])
    return out


def _names(detail: Mapping[str, Any]) -> dict[str, str]:
    """The named channels of a chat source's sync state."""
    channels = detail.get("slack_channels")
    if not isinstance(channels, Mapping):
        return {}
    return {
        str(cid): str(entry["name"])
        for cid, entry in channels.items()
        if isinstance(entry, Mapping) and entry.get("name")
    }


# --------------------------------------------------------------------------------------
# The state of one owner and the retag
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class RetagResult:
    rewritten: int = 0
    busy: int = 0  # held by another write or by a required suite
    pending: bool = False  # the owner's copies are not all brought to its wanted tags yet

    def add(self, counts: Counter[str]) -> None:
        self.rewritten += counts["rewritten"]
        self.busy += counts["busy"]


async def retag(
    owner: Owner,
    w: Wanted,
    state: OwnerState | None,
    budget: PassBudget,
    *,
    batches: int | None = None,
    pages: int | None = None,
) -> RetagResult:
    """Scan the owner's copies from the saved cursor (from the start once the card moved,
    `card_tag_state.moved`) and rewrite, RETAG_BATCH at a time, every copy that
    `needs_rewrite`. Stops at the budget, after `batches` batches or after `pages` pages,
    saving the cursor; a scan that ended with no copy left busy records the digest and
    the card version as applied, except an unfenced owner's first since the card moved,
    which leaves one more owed (`cards_settled`). The caller holds the owner's lease."""
    state = state or OwnerState()
    ns, tag = owner.copies
    fresh = moved(state, w)
    cursor = None if fresh else state.cursor
    after = cursor.uri if cursor is not None and cursor.namespace == ns else ""
    owed = not owner.fenced and (fresh or state.rescan)
    result = RetagResult()
    batches_done = read = 0
    while True:
        if budget.exhausted():
            return await _save(owner, w, state, result, Cursor(ns, after), owed)
        rows = await catalog_store.copy_page(
            owner.org, ns, tag=tag, actor=owner.actor, after=after, limit=SCAN_PAGE
        )
        read += 1
        due = [
            r.uri
            for r in rows
            if needs_rewrite(r.tags, r.stamped, managed(w, uri=r.uri, metadata=r.facts), w.prefixes)
        ]
        for batch in itertools.batched(due, RETAG_BATCH):
            result.add(await _retag_batch(owner, batch, w))
            batches_done += 1
            if budget.exhausted() or batches_done == batches:  # the next scan resumes after it
                return await _save(owner, w, state, result, Cursor(ns, batch[-1]), owed)
        if len(rows) < SCAN_PAGE:
            return await _save(owner, w, state, result, None, owed)
        after = rows[-1].uri
        if read == pages:  # the next scan resumes after the page
            return await _save(owner, w, state, result, Cursor(ns, after), owed)


async def _save(
    owner: Owner,
    w: Wanted,
    state: OwnerState,
    result: RetagResult,
    cursor: Cursor | None,
    owed: bool,
) -> RetagResult:
    """The owner's state after a scan stopped at `cursor` (None: it ended), still pending
    while the scan is unfinished, a copy was busy or, once it ended, an `owed` scan
    follows."""
    ended = cursor is None
    result.pending = not ended or result.busy > 0 or owed
    saved = OwnerState(
        digest=w.digest,
        card_version=w.card_version,
        checked_at=utc_now() if ended else state.checked_at,
        pending=result.pending,
        cursor=cursor,
        rescan=owed and not ended,
    )
    await catalog_store.write_owner_state(owner.org, *owner.state_at, saved.detail())
    if result.rewritten:
        log.info(
            "catalog retag: %s %s rewritten=%d busy=%d",
            owner.org,
            owner.card_key,
            result.rewritten,
            result.busy,
        )
    return result


async def _retag_batch(owner: Owner, uris: Sequence[str], w: Wanted) -> Counter[str]:
    """One claim hold, heads read, suite admission, chunk copy and insert for `uris`.
    When the hold is refused (a person's write holds one of them), each half is tried in
    turn, down to single addresses, so one busy copy costs two holds per halving, not
    one per address, and never stalls the page."""
    async with source_claims.claim_sources(owner.org, owner.copies[0], uris, wait_s=0) as held:
        if held:
            return await _rewrite_held(owner, uris, w)
    if len(uris) == 1:
        return Counter(busy=1)
    half = len(uris) // 2
    return await _retag_batch(owner, uris[:half], w) + await _retag_batch(owner, uris[half:], w)


async def _rewrite_held(owner: Owner, uris: Sequence[str], w: Wanted) -> Counter[str]:
    """The batch under its claims: each head read again, in one read of the whole rows, and
    rewritten when its tags still differ, its text, and so its hash, and its permission
    list as they are. A head moved, retired or another writer's by then, or current,
    is left as it is."""
    ns, tag = owner.copies
    out: Counter[str] = Counter()
    # not served: each head is the prior row of its rewrite, which stores the same text
    with sequential_reads():
        read = await documents.get_many_by_uris(
            owner.org, ns, list(uris), include_superseded=True, own_write=True
        )
    heads = {d.source_uri: d for d in read}
    lives: list[documents.DocumentRow] = []
    rows: list[documents.DocumentInsertRow] = []
    for uri in uris:
        doc = heads.get(uri)
        # Moved, retired or another writer's by now; an ingested document is no copy, and
        # `writes.store_edits` takes none.
        if (
            doc is None
            or doc.superseded_at
            or doc.actor != owner.actor
            or tag not in doc.tags
            or doc.ingestion_id
        ):
            continue
        meta = json_object(doc.metadata)
        want = managed(w, uri=uri, metadata=meta)
        stamped = stamped_of(meta)
        if not needs_rewrite(doc.tags, stamped, want, w.prefixes):
            continue
        lives.append(doc)
        stamp_tags = listed(doc.tags, stamped, want, w.prefixes)
        rows.append(
            documents.build_document_row(
                doc,
                version=documents.version_past(doc.version),
                tags=rewritten(doc.tags, stamped, want, w.prefixes),
                metadata=json.dumps(stamped_metadata(meta, stamp_tags), sort_keys=True),
                # build_document_row does not carry the permission list: keep the head's
                access_json=doc.access_json,
            )
        )
    if not rows:
        return out
    admission = await document_gate.admit(
        owner.org, ns, [(r["source_uri"], str(r["content_sha256"])) for r in rows]
    )
    held = {h.source_uri for h in admission.held}
    keep = [(d, r) for d, r in zip(lives, rows, strict=True) if r["source_uri"] not in held]
    out["busy"] += len(rows) - len(keep)
    if not keep:
        return out
    try:
        await writes.store_edits(
            [d for d, _ in keep],
            [r for _, r in keep],
            admission,
            route=ROUTE,
            actor=owner.actor,
        )
    except PublicationPending:
        # Committed: the delivery worker publishes them, and the anchor reconcile it asks
        # for brings their anchors and marks, as for any write a request did not publish.
        pass
    except HeadMoved:  # a writer that takes no claim moved a head: the next pass retries
        out["busy"] += len(keep)
        return out
    out["rewritten"] += len(keep)
    return out
