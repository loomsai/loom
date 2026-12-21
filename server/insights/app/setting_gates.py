"""Setting values that wait for the fleet: a value whose effect needs every live process
on the release that applies it is refused at save while an older process serves.

`settings_changes.change` calls `refuse_early` before it stores anything, so the HTTP
route (`/v1/admin/settings.set`) and `loom settings set` refuse alike. A value set in the
environment is a per-process choice this gate cannot see; Health names an outbound host
`enforce` set there (`egress_pending`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from server.auth import machines
from server.core import hosts, settings_overrides
from server.core.ch import get_client
from server.core.errors import PreconditionFailedError
from server.core.repo_base import _CHClient
from server.erasure.domain.keep_out import KEEP_OUT_BEFORE_GATE, KEEP_OUT_UIDS_MIGRATION
from server.knowledge.domain.sources import DOCUMENTS_BEFORE_GATE, MAX_DOCUMENTS_MIGRATION
from server.settings import KEEP_OUT_MAX_SETTING, MAX_DOCUMENTS_SETTING, OUTBOUND_HOSTS_MODE_SETTING


@dataclass(frozen=True)
class Gate:
    migration: int
    # Whether a value, as its setting's check spells it, is accepted while a live process
    # runs a release below `migration`: a predicate, so a bound can gate a number too.
    allowed_before: Callable[[Any], bool]


FLEET_GATED: dict[str, Gate] = {
    # A process without the outbound host check keeps sending to unlisted hosts; report
    # refuses nothing, so an older process only leaves its calls unreported.
    OUTBOUND_HOSTS_MODE_SETTING: Gate(hosts.EGRESS_MIGRATION, lambda mode: mode != "enforce"),
    # A process before the gate migration ignores a document bound above the previous
    # release's and holds its sources to its own default.
    MAX_DOCUMENTS_SETTING: Gate(
        MAX_DOCUMENTS_MIGRATION, lambda bound: bound <= DOCUMENTS_BEFORE_GATE
    ),
    # A process before the gate migration keeps its own keep-out bound and reads a longer
    # list as unreadable, which stops every discussion write of that namespace.
    KEEP_OUT_MAX_SETTING: Gate(
        KEEP_OUT_UIDS_MIGRATION, lambda bound: bound <= KEEP_OUT_BEFORE_GATE
    ),
}


async def refuse_early(name: str, value: Any, *, clear: bool, ch: _CHClient | None) -> None:
    """PreconditionFailedError(reason='fleet_not_ready') for a gated value while a live
    process runs an older release (`machines.fleet_at`, which reads every deployment and
    refuses when it cannot). A clear and an allowed value pass without a read; an invalid
    value is refused by its own check (422) before any read."""
    gate = FLEET_GATED.get(name)
    if gate is None or clear:
        return
    value = settings_overrides.check_field(name, value)
    if gate.allowed_before(value):
        return
    if not await machines.fleet_at(ch or get_client(), gate.migration):
        raise PreconditionFailedError(
            f"{name}={value} needs every live process on the release that applies it; an "
            "older one is still serving. Set it once the rollout ends.",
            reason="fleet_not_ready",
            setting=name,
        )
