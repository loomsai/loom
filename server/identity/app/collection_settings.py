"""A collection's settings stored in its directory row: its archive (the date it is
archived from, the namespaces that replace it, the down-rank factor of its hits) and its
attribution opt-out list (`attribution_settings`)."""

from __future__ import annotations

from typing import Any

from server.auth import namespace_rows, sharing
from server.auth.grant_claims import account_change
from server.core import pg_registry
from server.core.ch import get_client, own_write_reads
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ValidationError
from server.core.numbers import float32_shown
from server.identity.api.models_collections import (
    CollectionSettingsSetInput,
    CollectionSettingsSetOutput,
)
from server.identity.app import attribution_settings, namespace_lifecycle
from server.identity.store import collections as collections_repo
from server.identity.store import namespaces as namespaces_repo
from server.memory.app.provenance import writer_actor


@pg_registry.landing()
async def handle_collection_settings_set(
    input: CollectionSettingsSetInput,
) -> CollectionSettingsSetOutput:
    """The transport checks ADMIN on this collection before its settings are read or
    changed. A field left out keeps the stored value. A change to the attribution opt-out
    list is previewed first: a dry run, or a call without the dry run's `preview_sha256`,
    answers the preview and writes nothing."""
    org, namespace = input.org, input.namespace
    patch = namespace_lifecycle.patch_of(input)
    if not patch and not attribution_settings.changes(input) and not input.dry_run:
        raise ValidationError("supply at least one collection setting")
    if not sharing.is_collection(namespace) or sharing.is_personal(namespace):
        raise ValidationError("collection settings require a non-personal collection")
    ch = get_client()
    await namespace_lifecycle.admit(namespace, patch, ch)
    async with account_change(org, namespace):
        with own_write_reads():
            row = await namespaces_repo.fetch_row(org, namespace, ch=ch)
            live = await collections_repo.fetch(org, namespace, ch=ch)
        if not row or row.get("kind") != "collection" or not row.get("active") or not live:
            raise ValidationError("collection settings require an active collection")
        opt_out = await attribution_settings.plan(input, row, ch, actor=writer_actor())
        if input.dry_run or (opt_out is not None and not opt_out.confirmed):
            return await _answer(input, row, False, opt_out)
        held = namespace_lifecycle.stored(row)
        changed = any(held[key] != value for key, value in patch.items())
        if opt_out is not None:
            patch, changed = {**patch, **opt_out.column()}, True
        if changed:
            stamp = max(naive_utc_now_seconds(), row["updated_at"])
            new = {**row, **patch, "updated_at": stamp}
            # A changed opt-out list is in the table before the call answers: the next
            # meeting write, through any replica, reads it.
            written = await namespace_rows.write(
                org,
                [new],
                edit=lambda held: held and {**held, **patch},
                ch=ch,
                settings=committed_insert_settings() if opt_out is not None else None,
            )
            row = written[0] if written else row
    if opt_out is not None:
        await attribution_settings.after_write(org, namespace, opt_out, actor=writer_actor())
    return await _answer(input, row, changed, opt_out)


async def _answer(
    input: CollectionSettingsSetInput,
    row: dict[str, Any],
    changed: bool,
    opt_out: attribution_settings.Change | None,
) -> CollectionSettingsSetOutput:
    served = namespace_lifecycle.stored(row)
    return CollectionSettingsSetOutput(
        namespace=input.namespace,
        changed=changed,
        archived_on=served["archived_on"],
        preferred_namespaces=await namespace_lifecycle.served_preferred(
            served["preferred_namespaces"], namespace_lifecycle.reach_of(input.org)
        ),
        archived_down_rank_factor=float32_shown(served["archived_down_rank_factor"]),
        attribution_preview=opt_out.preview() if opt_out is not None else None,
    )
