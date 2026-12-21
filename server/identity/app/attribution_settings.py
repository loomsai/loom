"""A namespace's or collection's attribution opt-out change on `namespace.register` and
`collection.settings_set`: its dry run, which counts the stored meeting maps it rewrites,
and its confirmation by the dry run's `preview_sha256`
(`server.knowledge.app.attribution_optout`)."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from server.auth import machines
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.identity.api.models_attribution import AttributionPreview, OptOutEntryOut
from server.identity.domain import settings_preview
from server.knowledge.domain.attribution_optout import COLUMN, decode, encode
from server.knowledge.domain.source_controls import OPTOUT_UNREADABLE
from server.observability import audit

if TYPE_CHECKING:
    # Imported where it is called: it reaches the memory read paths, which reach the
    # namespace registry that imports this module.
    from server.knowledge.app import attribution_optout

CHANGED_EVENT = "namespace.attribution_opt_out.changed"
OPT_OUT_FIELDS = ("attribution_opt_out_add", "attribution_opt_out_remove")
_UNREAD = (
    "Loom couldn't read this namespace's opt-out list, so nothing was changed. Try again "
    "in a minute."
)
_STALE = "The namespace changed since the dry run; run it again and confirm the new counts."


class _Fields(Protocol):
    org: str
    namespace: str
    attribution_opt_out_add: list[str] | None
    attribution_opt_out_remove: list[str] | None
    dry_run: bool
    preview_sha256: str | None


@dataclass(frozen=True, slots=True)
class Change:
    planned: attribution_optout.Planned
    preview_sha256: str
    confirmed: bool  # sent with the dry run's value: the call writes it

    def preview(self) -> AttributionPreview:
        p = self.planned
        return AttributionPreview(
            meeting_maps=len(p.maps),
            held=p.held,
            mirrored=p.mirrored,
            added=p.joining,
            removed=p.leaving,
            preview_sha256="" if self.confirmed else self.preview_sha256,
        )

    def column(self) -> dict[str, str]:
        """The registry row's column as the confirmed change stores it."""
        return {COLUMN: encode(self.planned.entries)}


def changes(input: _Fields) -> bool:
    return bool(input.attribution_opt_out_add or input.attribution_opt_out_remove)


def person_fields(input: Any) -> tuple[str, ...]:
    """The opt-out lists the call sent: a person's decision about people, which MCP
    refuses (`Operation.person_fields`)."""
    return tuple(f for f in OPT_OUT_FIELDS if getattr(input, f, None))


def audit_subject(input: Any, _response: Any) -> dict[str, Any]:
    """The op's audit row: the input as rows are shaped (`audit.input_subject`), each
    opt-out list as how many people it names, never an address or its hash."""
    subject = audit.input_subject(input)
    for f in OPT_OUT_FIELDS:
        if f in subject:
            subject[f] = len(getattr(input, f, None) or [])
    return subject


async def plan(
    input: _Fields, existing: Mapping[str, Any] | None, ch: Any, *, actor: str
) -> Change | None:
    """The call's change to the list, None when it sends none. Planned whatever else the
    call does: a call sent with `dry_run`, or without `preview_sha256`, answers the
    preview and writes nothing; one sent with a value other than the dry run's is refused
    whole, 409 `preview_changed`. 503 `OVERLOADED` until every replica stores the list,
    503 `optout_unreadable` when the stored list does not read."""
    if not changes(input):
        return None
    from server.knowledge.app import attribution_optout

    await machines.require_fleet(ch, attribution_optout.ATTRIBUTION_OPT_OUT_MIGRATION)
    try:
        current = decode((existing or {}).get(COLUMN))
    except ValueError as e:
        raise BackendUnavailableError(
            _UNREAD, reason=OPTOUT_UNREADABLE, retry_after_s=5, retryable=True
        ) from e
    planned = await attribution_optout.plan_change(
        input.org,
        input.namespace,
        current,
        input.attribution_opt_out_add or [],
        input.attribution_opt_out_remove or [],
        actor=actor,
    )
    value = settings_preview.sha256(attribution=planned.attribution_hash)
    sent = input.preview_sha256
    confirmed = not input.dry_run and sent is not None
    if confirmed and not hmac.compare_digest(str(sent), value):
        raise PreconditionFailedError(_STALE, reason="preview_changed")
    return Change(planned, value, confirmed)


async def after_write(org: str, namespace: str, change: Change, *, actor: str) -> None:
    """The confirmed change's audit row, counts only, and its rewrite started."""
    from server.knowledge.app import attribution_optout

    p = change.planned
    await audit.emit(
        CHANGED_EVENT,
        org=org,
        namespace=namespace,
        actor=actor,
        subject={
            "added": p.joining,
            "removed": p.leaving,
            "meeting_maps": len(p.maps),
            "held": p.held,
        },
    )
    attribution_optout.schedule_rewrite(org, namespace)


def read_back(row: Mapping[str, Any] | None) -> list[OptOutEntryOut] | None:
    """The stored list as an administrator reads it; None when it does not read."""
    try:
        entries = decode((row or {}).get(COLUMN))
    except ValueError:
        return None
    return [OptOutEntryOut(hint=e.hint, added_at=e.added_at) for e in entries]


__all__ = [
    "CHANGED_EVENT",
    "OPT_OUT_FIELDS",
    "Change",
    "after_write",
    "audit_subject",
    "changes",
    "person_fields",
    "plan",
    "read_back",
]
