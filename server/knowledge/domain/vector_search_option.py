"""A namespace's document vector search method as its admin chooses it: when `hnsw`
may be set, and what the status of an index says.

The set of methods is closed: `brute_force`, the default and what a namespace with no
`method` row reads as, and `hnsw`. `brute_force` is never refused. `hnsw` is refused
with one sentence when the deployment cannot serve an index of the namespace; the
sentence names the caller's own namespace and its own figures only, and of the memory
budget only the setting the index would pass.

Fail closed: a fact that could not be read (the fleet, a ClickHouse replica's version,
the vector index memory budget) refuses `hnsw`.

Pure: no I/O.
"""

from __future__ import annotations

from typing import Final, Literal, NamedTuple

from server.core.vectors.index import domain as vi
from server.settings import VECTOR_BUILDS_SETTING, VECTOR_ORG_BUILDS_SETTING

Method = Literal["brute_force", "hnsw"]
State = Literal["off", "building", "ready", "failed"]
Reason = Literal[
    "",
    "building",
    "merging",
    "page_size",
    "filtered",
    "unverified",
    "erasure",
    "fleet_upgrading",
    "recall_check_failed",
    "queued",
    "held",
    "disabled",
]

REASON_ERASURE: Final = "erasure"
REASON_FLEET: Final = "fleet_upgrading"
REASON_DISABLED: Final = "disabled"

DISABLED: Final = (
    "Vector indexes are turned off for this deployment: vector_index_memory_budget_bytes is 0."
)
FLEET: Final = "Every server must run this release before an index can be built."
VERSION_UNREAD: Final = "The version of every ClickHouse replica could not be read."
RESERVED: Final = (
    "This namespace is an access mirror or a code store, which Loom keeps for its own "
    "rows. It takes no index."
)
RETENTION: Final = (
    "A chunk retention applies to this namespace. The index table has no expiry, so a "
    "vector would outlive its chunk."
)
BUDGET_UNREAD: Final = "The vector index memory budget could not be read."
BUDGET_REFUSAL: Final = (
    "This index needs about {size} of vector index memory, more than {setting} leaves free "
    "for it. Ask a platform admin to raise {setting}, or free memory by setting another "
    "namespace to brute_force."
)

# One sentence for each reason a search that sets only its query does not read the index;
# `{limit}` is the setting that queues or holds the build.
DETAIL: Final[dict[str, str]] = {
    vi.SKIP_BUILDING: "The index is being built. Searches use brute force until it is ready.",
    vi.SKIP_MERGING: (
        "ClickHouse is merging the index's parts. Searches use brute force until the "
        "graphs are built."
    ),
    vi.SKIP_PAGE_SIZE: (
        "A search that sets only its query asks for more candidates than ClickHouse "
        "searches a graph for, because of the deployment's reranker head "
        "(knowledge_search_rerank_top). A search that takes no reranker can use a "
        "ready index."
    ),
    vi.SKIP_FILTERED: (
        "A source of this namespace has not been verified within the withhold bound, or "
        "its state could not be read. Searches use brute force until its worker verifies it."
    ),
    vi.SKIP_UNVERIFIED: (
        "The index has not been verified in the last ten minutes. Searches use brute "
        "force until the index worker verifies it."
    ),
    REASON_ERASURE: (
        "An erasure is removing vectors from the index. It is built again when the erasure ends."
    ),
    REASON_FLEET: (
        "A server that does not write index rows is running or stopped recently. The "
        "index is built again once every server runs this release."
    ),
    vi.RECALL_CHECK_FAILED: (
        "The index failed the recall check on this namespace's own chunks. Set the "
        "method to hnsw again to build it again."
    ),
    vi.QUEUED: (
        "The build waits for a free slot under {limit}. It starts on its own, oldest first."
    ),
    vi.HELD: (
        "The build is held: its loaded bytes would pass {limit}. Searches use brute force "
        "until memory is freed or the limit is raised."
    ),
    REASON_DISABLED: DISABLED,
}


# A held build whose row names no setting: one the release before this one wrote as
# failed for the index cache.
HELD_UNNAMED: Final = (
    "The build is held: its loaded bytes would pass the vector index memory budget. "
    "Searches use brute force until memory is freed or the budget is raised."
)
# A held build whose graphs fit again, behind a bound on the builds in flight.
HELD_FOR_SLOT: Final = (
    "The build's graphs fit the vector index memory budget, and its recall check waits "
    "for a free slot under {limit}. Searches use brute force until it is ready."
)
_SLOT_SETTINGS: Final = frozenset({VECTOR_BUILDS_SETTING, VECTOR_ORG_BUILDS_SETTING})


def detail(reason: str, limit: str = "") -> str:
    """The sentence of `reason`, naming `limit` where it says what queues or holds the
    build; '' for no reason."""
    if reason == vi.HELD and not limit:
        return HELD_UNNAMED
    if reason == vi.HELD and limit in _SLOT_SETTINGS:
        return HELD_FOR_SLOT.format(limit=limit)
    return DETAIL.get(reason, "").format(limit=limit)


class Facts(NamedTuple):
    """What decides whether `hnsw` may be set for a namespace now. None is a fact that
    could not be read."""

    # An access mirror's or a code store's name: a mirror's searches are filtered for
    # each reader, and a filtered search does not use the index.
    namespace_is_reserved: bool
    # Every index is turned off for the deployment: the memory budget is 0.
    switched_off: bool
    # `knowledge_vector_index_min_chunks`.
    min_chunks: int
    # Every live process reports the state table's migration.
    fleet_ready: bool
    # The oldest version among ClickHouse's replicas, and the refusal Loom's floor gives
    # it ('' when admitted): a replica below the floor may have joined since the server
    # started.
    clickhouse_version: str | None
    clickhouse_refusal: str
    chunks_live: int
    # A chunk retention applies to the namespace: the deployment's or its own.
    retention: bool
    # The loaded bytes this namespace's index would take.
    memory_bytes: int
    # The setting that index's graph would pass in the memory budget: the budget or the
    # org's share, '' when it fits (the builds in flight are no refusal), None when the
    # budget could not be read.
    budget_refusal: str | None


def size(count: int) -> str:
    """A byte count as a person reads it: `1.3 GiB`."""
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def refusal(facts: Facts) -> str:
    """Why `hnsw` may not be set for the namespace now, as one sentence; '' when it
    may. The first reason that holds, in this order: indexes are off, the fleet, the
    ClickHouse release, a reserved name, the namespace's size, a retention, the memory
    budget."""
    if facts.switched_off:
        return DISABLED
    if not facts.fleet_ready:
        return FLEET
    if facts.clickhouse_version is None:
        return VERSION_UNREAD
    if facts.clickhouse_refusal:
        return facts.clickhouse_refusal
    if facts.namespace_is_reserved:
        return RESERVED
    if facts.chunks_live < facts.min_chunks:
        return (
            f"This namespace has {facts.chunks_live:,} chunks. The index is offered "
            f"from {facts.min_chunks:,}."
        )
    if facts.retention:
        return RETENTION
    if facts.budget_refusal is None:
        return BUDGET_UNREAD
    if facts.budget_refusal:
        return BUDGET_REFUSAL.format(size=size(facts.memory_bytes), setting=facts.budget_refusal)
    return ""


def _failed(index: vi.IndexState) -> bool:
    """Whether the build row says the build of the newest reset failed its own check."""
    return (
        index.build == vi.FAILED and index.detail.get("reset") == index.reset and not index.held()
    )


def state(index: vi.IndexState, *, model: str, width: int, disabled: bool = False) -> str:
    """What the status calls the namespace's index, for searches of `model` at
    `width`: `off` for a method that is not `hnsw` or an index turned off for the
    deployment; `failed` when the build row says so of the newest reset; `ready` when
    it says so of the newest reset, that model and that width, the index a search
    reads; else `building`, a queued or held build among them. A failed build stays
    `failed` whatever it names: only a set to `hnsw` starts it again."""
    if disabled or index.method != vi.HNSW:
        return vi.OFF
    if _failed(index):
        return vi.FAILED
    if index.build == vi.READY and index.names(model=model, width=width):
        return vi.READY
    return vi.BUILDING


def not_serving(
    index: vi.IndexState, skip: str, *, disabled: bool, fleet_ready: bool, below_age_ms: int | None
) -> str:
    """Why a search of a namespace whose method is `hnsw` that sets only its query does
    not use the index, as one word of `Reason`; '' when it does. `skip` is the read
    path's answer for such a search ('' when it reads the index), and `below_age_ms`
    the age of the newest beat of a process below the state table's migration, None
    when unread."""
    if disabled:
        return REASON_DISABLED
    if not skip:
        return ""
    if index.reset_pending:
        return REASON_ERASURE
    if index.held() and index.detail.get("reset") == index.reset:
        # A held row of an older reset is begun again by the next pass.
        return vi.HELD
    if index.build == vi.QUEUED:
        # A queued row names no reset: it waits for a slot whichever reset is newest.
        return vi.QUEUED
    if _failed(index):
        reason = str(index.detail.get("reason") or "")
        return reason if reason == vi.RECALL_CHECK_FAILED else vi.SKIP_BUILDING
    if not fleet_ready or (
        index.build == vi.READY and below_age_ms is not None and index.build_age_ms >= below_age_ms
    ):
        return REASON_FLEET
    if skip == vi.SKIP_PAGE_SIZE:
        # The plan refuses the request before it reads the build, so this is the word
        # that search is skipped with whatever the build holds.
        return vi.SKIP_PAGE_SIZE
    if skip == vi.SKIP_FILTERED:
        # The plan's word for a ready, verified index of a namespace that holds a
        # withheld source: the search that sets only its query sets no filter.
        return vi.SKIP_FILTERED
    if skip == vi.SKIP_MERGING:
        return vi.SKIP_MERGING
    if skip in (vi.SKIP_UNVERIFIED, vi.SKIP_FAILED):
        return vi.SKIP_UNVERIFIED
    return vi.SKIP_BUILDING
