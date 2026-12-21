"""Opaque worker registrations in the existing source registry."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    POLICY_CURRENT_TEAM_ACCESS,
    POLICY_NOT_STATED,
    POLICY_OWNER_ONLY,
    POLICY_UNAVAILABLE,
    REASON_AUTH_OFF,
    REASON_MIRRORED_SOURCES_OFF,
    REASON_WORKER_COPIES_OFF,
    REASON_WORKER_PAUSED,
    AccessRule,
    KnowledgeSource,
    WorkerSourceHistory,
    json_object,
    stored_items,
)
from server.settings import settings

WORKER_SOURCE_VERSION = 1
WORKER_REGISTRATION = "worker_registration"
# The key of a copied worker source's mirror sync state that holds, per resource digest,
# its copy's digest and times (`source_sync_worker`).
WORKER_COPIES = "worker_copies"
# The key of a copied worker source's sync state that holds when a turn last read a
# resource early because its server said it had changed: a time and nothing else.
HINTED_AT = "hinted_at"
_MAX_CONFIG_BYTES = 16_384  # not a setting: bounds a stored worker source registration
_MAX_SELECTION_BYTES = 131_072  # not a setting: bounds a stored worker source selection
_Generation = Annotated[int, Field(ge=1, le=2**63 - 1)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Items: TypeAdapter[tuple[ResourceIdentity, ...]] = TypeAdapter(
    Annotated[tuple[ResourceIdentity, ...], Field(min_length=1, max_length=1000)]
)


type WorkerMode = Literal["live", "snapshot", "selected_refresh"]
# How a live read that returns no document ends; `knowledge.source.live` answers one of
# these or `ok`.
WorkerFailure = Literal[
    "denied", "reconnect", "overloaded", "timeout", "unavailable", "unsupported"
]
# Ends the `status` description of every worker source operation that answers `denied`.
NO_DECLARATION = (
    " `denied` is also the answer to a client that sent no session protection declaration."
)


@dataclass(frozen=True, repr=False)
class ReaderConnection:
    """The worker connection a read is bound to."""

    owner: str
    worker_id: UUID
    connection_id: UUID
    connection_generation: int
    profile_digest: str


def known_identity(value: str | None) -> bool:
    """A named principal or scope: not empty, not the `-` default, not padded."""
    return isinstance(value, str) and value not in ("", "-") and value == value.strip()


def known_uuid(value: UUID) -> bool:
    return isinstance(value, UUID) and value.int != 0


def positive_int(value: int) -> bool:
    return type(value) is int and value > 0


class WorkerSourceRefused(ValueError):
    """A source is not a supported current worker registration."""


class WorkerSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    version: Annotated[int, Field(ge=WORKER_SOURCE_VERSION, le=WORKER_SOURCE_VERSION)]
    worker_id: UUID
    profile_digest: _Digest
    approval_generation: _Generation
    owner_connection_id: UUID
    owner_connection_generation: _Generation
    selection_generation: _Generation
    mode: WorkerMode
    reader_policy: Literal["owner_only", "current_team_access"]
    interval_seconds: Annotated[int, Field(ge=300, le=86_400)] | None = None
    paused: bool = False

    @model_validator(mode="after")
    def _check_mode(self) -> Self:
        if (
            (self.interval_seconds is None) == (self.mode == "selected_refresh")
            or self.worker_id.int == 0
            or self.owner_connection_id.int == 0
        ):
            raise ValueError("invalid worker source mode or binding")
        return self


def _matches_row(source: KnowledgeSource, config: WorkerSourceConfig) -> bool:
    try:
        return (
            UUID(source.source_id).int != 0
            and str(UUID(source.source_id)) == source.source_id
            and source.connection_id == str(config.owner_connection_id)
        )
    except (ValueError, AttributeError):
        return False


def _config(raw_config: dict[str, Any]) -> WorkerSourceConfig:
    """The registration a row's parsed `config_json` holds; a ValueError for anything else."""
    payload = raw_config.get(WORKER_REGISTRATION)
    if (
        set(raw_config) != {WORKER_REGISTRATION}
        or not isinstance(payload, str)
        or len(payload.encode("utf-8")) > _MAX_CONFIG_BYTES
    ):
        raise WorkerSourceRefused("worker source unavailable")
    return WorkerSourceConfig.model_validate_json(payload)


def worker_config(config_json: str) -> WorkerSourceConfig:
    """The registration of a stored worker source from its `config_json` column alone, a
    removed or paused one included; WorkerSourceRefused for anything else. It says what
    the registration pins, never that the row is a current registration: only
    `decode_worker_source` says that, from the whole row."""
    try:
        return _config(json_object(config_json))
    except (ValueError, TypeError, RecursionError):
        raise WorkerSourceRefused("worker source unavailable") from None


def decode_worker_source(
    source: KnowledgeSource,
) -> tuple[WorkerSourceConfig, tuple[ResourceIdentity, ...]]:
    # A worker row keeps its registration only in its raw history bytes, which the
    # registry never interprets.
    history = source.worker_history
    if history is None:
        raise WorkerSourceRefused("worker source unavailable")
    raw_config = json_object(history.config_json)
    raw_items = stored_items(history.items_json)
    if (
        source.kind != "mcp"
        or source.credential_mode != "worker"
        or source.access != MIRRORED_ACCESS
        or source.active is not True
        or source.pending_delete
        or not source.owner_subject
        or source.credential_enc
        or source.secret_enc
        # A worker row carries no crawl approval, registrant or credential either.
        or source.approval_enc
        or source.registrant_subject
        or source.crawl_generation
        or source.crawl_customer_id
        or source.crawl_credential_hash
        or not 0 < len(raw_items) <= 1000
    ):
        raise WorkerSourceRefused("worker source unavailable")
    try:
        config = _config(raw_config)
        items = _Items.validate_python(tuple(raw_items), strict=True)
        if len(_Items.dump_json(items)) > _MAX_SELECTION_BYTES:
            raise WorkerSourceRefused("worker source unavailable")
        if not _matches_row(source, config) or len({item.id for item in items}) != len(items):
            raise WorkerSourceRefused("worker source unavailable")
        return config, items
    except (ValueError, TypeError, RecursionError):
        raise WorkerSourceRefused("worker source unavailable") from None


def copy_kept(config: WorkerSourceConfig, *, copies_on: bool) -> bool:
    """Whether a registration's copy is kept: an unpaused, owner-only `snapshot` or
    `selected_refresh` one, while the deployment keeps worker copies (`copies_on`). The
    sync and the access rule both ask it."""
    return (
        copies_on
        and config.mode != "live"
        and not config.paused
        and config.reader_policy == "owner_only"
    )


def worker_copied(source: KnowledgeSource) -> bool:
    """Whether the sync keeps the owner's private copy of `source`: an active
    registration whose copy is kept (`copy_kept`)."""
    try:
        config, _ = decode_worker_source(source)
    except WorkerSourceRefused:
        return False
    return copy_kept(config, copies_on=settings.knowledge_source_worker_copies_enabled)


def worker_access_rule(
    config: WorkerSourceConfig,
    *,
    auth_on: bool,
    mirrors_on: bool,
    team_reads_on: bool,
    copies_on: bool,
) -> AccessRule:
    """Who reads a source worker's registration, the first that matches. `auth_on`: the
    deployment requires sign-in; `mirrors_on`: it serves mirrored sources, which every
    live read needs; `team_reads_on`: it serves team reads; `copies_on`: it keeps worker
    copies. A reader is named only where a read is served: a paused registration, a live
    one with mirrored sources off and a copied mode with copies off answer `unavailable`,
    a team source with team reads off is its owner's alone, and a team source of a copied
    mode, which no setup registers, states no rule."""
    if not auth_on:
        # No reader can be checked, and the copy state is not claimed.
        return AccessRule(POLICY_UNAVAILABLE, REASON_AUTH_OFF)
    live = config.mode == "live"
    if config.paused:
        # A copied mode may still hold copies written before the pause.
        return AccessRule(
            POLICY_UNAVAILABLE, REASON_WORKER_PAUSED, stores_copy=False if live else None
        )
    if live and not mirrors_on:
        return AccessRule(POLICY_UNAVAILABLE, REASON_MIRRORED_SOURCES_OFF, stores_copy=False)
    kept = copy_kept(config, copies_on=copies_on)
    if config.reader_policy == "owner_only":
        if live or kept:
            return AccessRule(POLICY_OWNER_ONLY, stores_copy=kept)
        # Copies written while the switch was on stay stored, unserved.
        return AccessRule(POLICY_UNAVAILABLE, REASON_WORKER_COPIES_OFF)
    if not live:
        return AccessRule(POLICY_NOT_STATED)
    if team_reads_on:
        return AccessRule(POLICY_CURRENT_TEAM_ACCESS, stores_copy=False)
    # The owner's own read does not depend on team reads.
    return AccessRule(POLICY_OWNER_ONLY, stores_copy=False)


def copied_at(detail: dict[str, Any], digest: str) -> str:
    """When the stored copy of the resource `digest` last matched the worker's text, from
    its source's mirror sync state `detail`; "" when the state records none. An access
    check confirms the owner's access without reading the text, so it never moves this."""
    copies = detail.get(WORKER_COPIES)
    entry = copies.get(digest) if isinstance(copies, dict) else None
    copied = entry.get("copied_at") if isinstance(entry, dict) else None
    return copied if isinstance(copied, str) else ""


def encode_worker_source(
    *,
    org: str,
    namespace: str,
    name: str,
    source_id: UUID,
    owner: str,
    config: WorkerSourceConfig,
    selection: tuple[ResourceIdentity, ...],
) -> KnowledgeSource:
    """Encode an authorized registration without an upstream credential or endpoint, as
    the raw history columns `decode_worker_source` reads back."""
    if not (
        known_identity(org)
        and known_identity(namespace)
        and known_identity(owner)
        and name
        and known_uuid(source_id)
    ):
        raise WorkerSourceRefused("worker source unavailable")
    try:
        items = _Items.validate_python(selection, strict=True)
        history = WorkerSourceHistory(
            legacy_kind="",
            source_kind="mcp",
            config_json=json.dumps({WORKER_REGISTRATION: config.model_dump_json()}),
            items_json=_Items.dump_json(items).decode("utf-8"),
            options_json="{}",
        )
        row = KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind="mcp",
            source_id=str(source_id),
            access=MIRRORED_ACCESS,
            credential_mode="worker",
            owner_subject=owner,
            created_by=owner,
            connection_id=str(config.owner_connection_id),
            worker_history=history,
        )
        decode_worker_source(row)
        return row
    except (ValueError, TypeError, RecursionError):
        raise WorkerSourceRefused("worker source unavailable") from None
