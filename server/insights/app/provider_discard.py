"""Giving up a failed model transition that never replaced a live table."""

from time import time_ns
from uuid import UUID

from fastapi import HTTPException

from server.core.ch import sequential_reads
from server.core.leases import Lease
from server.insights.api.models_provider_setup import ProviderDiscardInput, ProviderSaveResult
from server.insights.app.provider_activation import _open_active
from server.insights.domain.provider_setup import (
    committed_configuration,
    discarded_row,
    failed_phase,
    pending_configuration,
)
from server.insights.store.provider_cleanup import RebuildPublished, discard_rebuild_copies
from server.insights.store.provider_configuration import configurations, write_configuration
from server.insights.store.provider_lock import ConfigurationLockUnavailable, configuration_lock


def _published(phase: str) -> HTTPException:
    return HTTPException(
        409,
        "The rebuild already switched stored vectors to the new model "
        f"(step: {phase}); only Retry rebuild can finish it",
    )


async def discard_configuration(request: ProviderDiscardInput) -> ProviderSaveResult:
    """`discard_held` under the provider configuration lock."""
    try:
        async with configuration_lock() as lock:
            return await discard_held(str(request.config_id), lock)
    except ConfigurationLockUnavailable:
        raise HTTPException(503, "Model settings could not be locked; retry") from None


async def discard_held(config_id: str, lock: Lease) -> ProviderSaveResult:
    """Drop the failed rebuild's copies, then commit its id as the settings in force.

    The copies go first: a commit reopens admission on every process, and the
    erasure census refuses while any copy remains. Read in order: a replica that has
    not seen a newer row would let a stale transition be discarded.
    """
    with sequential_reads():
        rows = await configurations()
    failed = pending_configuration(rows)
    if failed is None or str(failed["config_id"]) != config_id:
        raise HTTPException(409, "Model transition changed; refresh before discarding")
    if failed["state"] != "failed":
        raise HTTPException(409, "Only a failed model transition can be discarded")
    try:
        phase = failed_phase(failed)
    except ValueError:
        raise HTTPException(409, "Cannot tell how far this rebuild got; retry it") from None
    if phase in ("cleanup", "activate"):
        raise _published(phase)
    parent = committed_configuration(rows)
    if str(failed["parent_id"]) != (str(parent["config_id"]) if parent else str(UUID(int=0))):
        raise HTTPException(409, "Model settings changed under this transition; refresh")
    if parent is not None and parent["state"] == "active":
        _open_active(parent["envelope"])
    try:
        await discard_rebuild_copies(UUID(config_id), held=lambda: lock.held)
    except RebuildPublished:
        raise _published(phase) from None
    except ValueError:
        raise HTTPException(
            409,
            "The rebuild's temporary tables are still in use or could not be proven "
            "to belong to it",
        ) from None
    if not lock.held:
        raise ConfigurationLockUnavailable("provider_configuration_lock_lost")
    version = max(
        time_ns(), int(failed["version"]) + 1, int(parent["version"]) + 1 if parent else 0
    )
    await write_configuration(discarded_row(failed, parent, version))
    return ProviderSaveResult(config_id=config_id, state="active")
