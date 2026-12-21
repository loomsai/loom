"""A document source a namespace administrator assigned to a worker subject: the
registration of `knowledge.source.worker_assign`, kept in the source registry beside the
sealed worker registration (`mcp_worker_source`). Pure: no I/O.

The row names who syncs (`worker_subject`: an agent's own subject, or a service
account's that is no agent's), through which reader (`reader`, a name the worker
resolves) and which of the host's connections (`ref`, the host's own id for it). It
holds no endpoint, tool name or credential: the host's tool channel adds those, and Loom
never sees them. The copies live in the namespace itself, so every reader of the
namespace reads them; or, for an assignment with `MIRRORED_ACCESS`, in the namespace's
mirror, each read by the readers its upload's access list admits within the
assignment's `permission_lag_bound_s` of the list's `checked_at`.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Callable, Collection, Iterable
from dataclasses import replace
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
)

from server.knowledge.domain.sources import (
    DISCOVER_ORG_WIDE,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    WorkerSourceHistory,
    is_assigned,
    json_object,
    mirror_uri_suffix,
    stored_items,
    stored_uri,
)
from server.settings import settings

# The key of an assigned row's config, beside `mcp_worker_source.WORKER_REGISTRATION`.
ASSIGNMENT = "worker_assignment"
# A `selected` source's documents, at most; a `listed` one names exactly one container.
MAX_ASSIGNED_ITEMS = 1000  # not a setting: the assign op's wire contract
MAX_ITEM_ID_BYTES = 2048  # not a setting: the assign op's wire contract
# An assignment's documents, at most, whatever the setting: each page of the assigned
# source's copies reads them to the end of its addresses, and each new document counts
# them, so its reads grow with the square of its copies.
MAX_ASSIGNED_DOCUMENTS = 200_000  # not a setting: where those reads stay in a turn's budget
DEFAULT_MAX_DOCUMENTS = 2000  # not a setting: the assign op's wire contract
_MAX_CONFIG_BYTES = 4096  # not a setting: bounds a stored assignment


# The start of every assigned source's addresses.
_COPY_ADDRESSES = "source-doc:"


def assigned_prefix(source_id: str) -> str:
    """The start of every address one assigned source's copies live at: one key range of
    `loom.documents`, so what the source owns is found by its id, never by its name."""
    return f"{_COPY_ADDRESSES}{source_id}:"


def is_copy_address(source_uri: str) -> bool:
    """Whether `source_uri` is in the addresses assigned sources' copies live at,
    whichever source's. A worker's copy is written there and never moved, so a document
    at any other address is no worker's copy; one a member wrote may be at such an
    address, so the row's actor still decides."""
    return source_uri.startswith(_COPY_ADDRESSES)


# A source id as a copy address holds it: a UUID in its canonical text.
_SOURCE_ID_LENGTH = 36


def copy_source_id(source_uri: str) -> str:
    """The source id a copy address names: the 36 characters after the start every
    assigned source's addresses share; '' for any other address and for one too short
    to hold an id."""
    start = len(_COPY_ADDRESSES)
    if not is_copy_address(source_uri) or len(source_uri) < start + _SOURCE_ID_LENGTH:
        return ""
    return source_uri[start : start + _SOURCE_ID_LENGTH]


def copy_source_sql(params: dict[str, Any], *, start: str = "copy_start") -> str:
    """`copy_source_id` as an expression over the column `source_uri`, with its one
    value set in `params` under the name `start`. An address that is no copy address
    gives other characters, so a statement that uses it also holds `source_uri` to the
    copy addresses."""
    params[start] = len(_COPY_ADDRESSES) + 1
    return f"substring(source_uri, {{{start}:UInt8}}, {_SOURCE_ID_LENGTH})"


_Pairs = list[tuple[str, str]]


def withheld_sql(
    pairs: Collection[tuple[str, str]],
    unread: Collection[str],
    params: dict[str, Any],
    *,
    fields: Callable[[_Pairs], Iterable[_Pairs]],
) -> str:
    """A WHERE term over the columns `namespace` and `source_uri` that leaves out every
    copy address of the `(namespace, source id)` `pairs` and every copy address of the
    `unread` namespaces, with its values set in `params`; '' when both are empty. The
    address decides: a document any writer stored at a withheld source's addresses in
    that source's namespace is left out with the source's copies. One string comparison
    a row, and no key range.

    `fields` cuts the sorted pairs into the lists one parameter each carries. A
    parameter travels as one form field, which ClickHouse bounds, so a caller that
    binds the term for ClickHouse passes `ch_params.chunks`, and the pairs past one
    field's size take further parameters (`wh_pairs1`, ...). The unread namespaces are
    among those the statement already binds in one parameter."""
    held = _held(pairs, unread, params, fields=fields, name="wh_pairs")
    return f"NOT ({held})" if held else ""


def held_sql(
    pairs: Collection[tuple[str, str]],
    stale: Collection[tuple[str, str]],
    unread: Collection[str],
    params: dict[str, Any],
    *,
    fields: Callable[[_Pairs], Iterable[_Pairs]],
) -> tuple[str, str]:
    """The positive forms of `withheld_sql`, as two expressions a statement selects: a
    row `withheld_sql` leaves out, and of those a copy of the `stale` pairs (past the
    copy age bound); "0" for a form that holds no address. The values are set in
    `params` under the names `withheld_sql` binds them to, so a statement may carry both
    from one dict, and the stale pairs under `wh_stale`, ..."""
    return (
        _held(pairs, unread, params, fields=fields, name="wh_pairs") or "0",
        _held(stale, (), params, fields=fields, name="wh_stale") or "0",
    )


def counted_columns(held: tuple[str, str] | None) -> tuple[str, str]:
    """What a ranked statement that counts its withheld copies adds, given the two
    expressions of `held_sql`: the columns `held` and `stale`, and the factor of its
    LIMIT, so that the held rows cannot crowd out the ones it serves. Both '' for a
    statement sent as it is (`held` None)."""
    if held is None:
        return "", ""
    return f", {held[0]} AS held, {held[1]} AS stale", " * 2"


def stale_column(stale: str) -> tuple[str, str]:
    """What a ranked statement whose WHERE keeps the withheld copies alone adds, given
    the second expression of `held_sql`, in `counted_columns`' form: the column `stale`
    and no LIMIT factor, since every row it reads is held."""
    return f", {stale} AS stale", ""


def _held(
    pairs: Collection[tuple[str, str]],
    unread: Collection[str],
    params: dict[str, Any],
    *,
    fields: Callable[[_Pairs], Iterable[_Pairs]],
    name: str,
) -> str:
    """The copy addresses of `pairs` and of the `unread` namespaces as one term, the
    pairs bound under `name`, `name1`, ...; '' when both are empty."""
    held: list[str] = []
    if pairs:
        address = f"(namespace, {copy_source_sql(params, start='wh_start')})"
        for n, some in enumerate(fields(sorted(pairs))):
            field = f"{name}{n or ''}"
            params[field] = some
            held.append(f"{address} IN {{{field}:Array(Tuple(String, String))}}")
    if unread:
        params["wh_unread"] = sorted(unread)
        held.append("namespace IN {wh_unread:Array(String)}")
    if not held:
        return ""
    params["wh_prefix"] = _COPY_ADDRESSES
    return f"startsWith(source_uri, {{wh_prefix:String}}) AND ({' OR '.join(held)})"


def assigned_uri(source_id: str, document_id: str) -> str:
    """The `source_uri` of an assigned source's copy of the host's document
    `document_id`: the id is hashed, so the address has one form whatever the host's
    id holds."""
    return assigned_prefix(source_id) + hashlib.sha256(document_id.encode("utf-8")).hexdigest()


def copy_uri(src: KnowledgeSource, document_id: str) -> str:
    """Where `src` stores its copy of `document_id`: `assigned_uri` as `src` stores it
    (`stored_uri`), so a mirrored copy's address names the source id its `source-id:`
    tag names (`document_access.source_id`)."""
    return stored_uri(src, assigned_uri(src.source_id, document_id))


def copy_end(src: KnowledgeSource, uri: str) -> str:
    """The end of the copy address `uri` that a page of `stored` names as its cursor:
    the address without the source's start, and a mirrored source's suffix."""
    return uri.removeprefix(assigned_prefix(src.source_id)).removesuffix(
        mirror_uri_suffix(src.source_id)
    )


class AssignedSourceRefused(ValueError):
    """A source is not a current assignment to a worker subject."""


def _item_id(value: str) -> str:
    if (
        not value.strip()
        or len(value.encode("utf-8")) > MAX_ITEM_ID_BYTES
        or any(unicodedata.category(char) == "Cc" for char in value)
    ):
        raise ValueError("invalid item id")
    return value


class AssignedItem(BaseModel):
    """One document (`selected`) or the one container (`listed`), by the host's id:
    opaque text with no alphabet of its own, shown to every reader of the namespace."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    id: Annotated[str, AfterValidator(_item_id)]


class AssignedSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    version: Literal[1]
    # The reader the worker runs, by the name its own catalog gives it.
    reader: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
    # The host's own id for the connection the worker reads through.
    ref: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
    # The connection's generation at the host; a later one is a change, never a new source.
    generation: Annotated[int, Field(ge=1, le=2**63 - 1)]
    # The reader profile the administrator approved, pinned by its digest.
    profile_digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    # `selected`: the items are the documents; `listed`: the one item is a container the
    # worker lists on each pass.
    selection: Literal["selected", "listed"]
    # Whether a pass asks the container only for what changed since the last one.
    changed_since: bool
    # Held to the setting and to MAX_ASSIGNED_DOCUMENTS when assigned; decoded whatever its
    # size, so a stored one stays readable when either is lowered.
    max_documents: Annotated[int, Field(ge=1)]
    paused: bool
    # Seconds a copy's access list is trusted after its `checked_at`; None for the
    # deployment's default (`default_bound_s`). Only a mirrored assignment holds one. The
    # deployment's floor and ceiling are checked where it is set, and the ceiling is
    # applied where it is read (`stated_bound_s`).
    permission_lag_bound_s: Annotated[int, Field(ge=60, le=604_800)] | None = None


def bound_floor_s() -> int:
    """The least `permission_lag_bound_s` an assignment may set: twice the sync interval,
    so each list is read again before it expires."""
    return 2 * int(settings.knowledge_source_sync_interval_seconds)


def default_bound_s() -> int:
    """The bound of a mirrored assignment that sets none:
    knowledge_source_acl_stale_seconds, raised to the floor so a list outlives the turn
    that reads it again (`bound_floor_s`), and never above the ceiling."""
    return min(
        max(int(settings.knowledge_source_acl_stale_seconds), bound_floor_s()),
        int(settings.knowledge_source_permission_lag_max_seconds),
    )


def assigned_bound_s(config: AssignedSourceConfig) -> int:
    """The bound a reader applies to the lists of `config`'s copies (`stated_bound_s`)."""
    return stated_bound_s(config.permission_lag_bound_s)


def stated_bound_s(stated_s: int | None) -> int:
    """The bound a reader applies to a copy's list under the deployment's settings, read
    on every call: the assignment's own `stated_s`, else `default_bound_s` (for None or
    0), never above the ceiling, so a lowered ceiling narrows every source at its next
    read."""
    return min(
        stated_s or default_bound_s(), int(settings.knowledge_source_permission_lag_max_seconds)
    )


_Items: TypeAdapter[tuple[AssignedItem, ...]] = TypeAdapter(
    Annotated[tuple[AssignedItem, ...], Field(min_length=1, max_length=MAX_ASSIGNED_ITEMS)]
)


def _checked_items(config: AssignedSourceConfig, raw: Any) -> tuple[AssignedItem, ...]:
    items = _Items.validate_python(raw, strict=True)
    if len({item.id for item in items}) != len(items):
        raise ValueError("an item is named twice")
    if config.selection == "listed" and len(items) != 1:
        raise ValueError("a listed source names exactly one container")
    return items


def _config(raw_config: dict[str, Any]) -> AssignedSourceConfig:
    """The assignment a row's parsed `config_json` holds; a ValueError for anything else."""
    payload = raw_config.get(ASSIGNMENT)
    if (
        set(raw_config) != {ASSIGNMENT}
        or not isinstance(payload, str)
        or len(payload.encode("utf-8")) > _MAX_CONFIG_BYTES
    ):
        raise AssignedSourceRefused("assigned source unavailable")
    return AssignedSourceConfig.model_validate_json(payload)


def assigned_config(config_json: str) -> AssignedSourceConfig:
    """The config of a stored assignment from its `config_json` column alone, for a read
    that leaves the items out; AssignedSourceRefused for anything else. It says what the
    registration asks for, never that the row is a current assignment: only
    `decode_assigned_source` says that, from the whole row."""
    try:
        return _config(json_object(config_json))
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise AssignedSourceRefused("assigned source unavailable") from None


def decode_assigned_source(
    source: KnowledgeSource,
) -> tuple[AssignedSourceConfig, tuple[AssignedItem, ...]]:
    """The registration of an active assigned row; AssignedSourceRefused for any other
    row, a sealed worker registration included, and for one a column of which says
    something an assignment never holds (an owner, a credential, a crawl approval)."""
    history = source.worker_history
    if history is None or not is_assigned(source):
        raise AssignedSourceRefused("assigned source unavailable")
    raw_config = json_object(history.config_json)
    if (
        source.kind != "mcp"
        or source.active is not True
        or source.pending_delete
        or source.owner_subject
        or not source.registrant_subject
        or source.credential_enc
        or source.secret_enc
        or source.approval_enc
        or source.crawl_generation
        or source.crawl_customer_id
        or source.crawl_credential_hash
    ):
        raise AssignedSourceRefused("assigned source unavailable")
    try:
        if str(UUID(source.source_id)) != source.source_id or UUID(source.source_id).int == 0:
            raise AssignedSourceRefused("assigned source unavailable")
        config = _config(raw_config)
        items = _checked_items(config, tuple(stored_items(history.items_json)))
        if source.connection_id != config.ref or (
            source.access == NAMESPACE_ACCESS and config.permission_lag_bound_s is not None
        ):
            raise AssignedSourceRefused("assigned source unavailable")
        return config, items
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise AssignedSourceRefused("assigned source unavailable") from None


def encode_assigned_source(
    *,
    org: str,
    namespace: str,
    name: str,
    source_id: str,
    worker_subject: str,
    registrant: str,
    access: str,
    config: AssignedSourceConfig,
    items: tuple[AssignedItem, ...],
    discover_org_wide: bool = False,
) -> KnowledgeSource:
    """The registry row of an assignment whose copies `access` places, as the raw history
    columns `decode_assigned_source` reads back; AssignedSourceRefused when it would not
    decode. The config is stored without its unset fields, so a namespace assignment's
    row holds what a build before `permission_lag_bound_s` wrote, and its options hold
    `discover_org_wide` only when on (`with_discovery`)."""
    try:
        checked = _checked_items(config, items)
        row = KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind="mcp",
            source_id=source_id,
            access=access,
            credential_mode="worker",
            connection_id=config.ref,
            registrant_subject=registrant,
            worker_subject=worker_subject,
            created_by=registrant,
            worker_history=WorkerSourceHistory(
                legacy_kind="",
                source_kind="mcp",
                config_json=json.dumps({ASSIGNMENT: config.model_dump_json(exclude_none=True)}),
                items_json=_Items.dump_json(checked).decode("utf-8"),
                options_json="{}",
            ),
        )
    except (ValueError, TypeError, RecursionError):
        raise AssignedSourceRefused("assigned source unavailable") from None
    decode_assigned_source(row)
    return with_discovery(row, discover_org_wide)


def with_discovery(row: KnowledgeSource, on: bool) -> KnowledgeSource:
    """The assigned row `row` with `discover_org_wide` set to `on`, in its field and in
    its stored options, which hold that one key when on and nothing otherwise."""
    history = row.worker_history
    if history is None:
        raise AssignedSourceRefused("assigned source unavailable")
    options = json.dumps({DISCOVER_ORG_WIDE: True}, separators=(",", ":")) if on else "{}"
    return replace(row, discover_org_wide=on, worker_history=replace(history, options_json=options))


__all__ = [
    "ASSIGNMENT",
    "DEFAULT_MAX_DOCUMENTS",
    "MAX_ASSIGNED_DOCUMENTS",
    "MAX_ASSIGNED_ITEMS",
    "MAX_ITEM_ID_BYTES",
    "AssignedItem",
    "AssignedSourceConfig",
    "AssignedSourceRefused",
    "assigned_bound_s",
    "assigned_config",
    "assigned_prefix",
    "assigned_uri",
    "bound_floor_s",
    "copy_end",
    "copy_source_id",
    "copy_source_sql",
    "copy_uri",
    "decode_assigned_source",
    "default_bound_s",
    "encode_assigned_source",
    "is_copy_address",
    "stated_bound_s",
    "with_discovery",
    "withheld_sql",
]
