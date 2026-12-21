"""Telling a live source's owners that it stopped serving: an audit row and a metric when
it turns so, and, when the namespace names a reminder inbox, one inbox notice per
registration, kind and UTC day.

A notice carries fixed words and the names the admin gave (the source's, its item codes),
never the target's text.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from server.live.domain.model import SYSTEM_ACTOR, SourceRow
from server.observability import audit, metrics
from server.tasks.app import inbox_notices
from server.tasks.app.inbox_notices import InboxNotice

NoticeKind = Literal["refused"]

_EVENTS: Final[Mapping[NoticeKind, str]] = {"refused": "live.source.refused"}
# A source name is a plain identifier (`NAME_PATTERN`), so the command needs no quoting.
_NOTES: Final[Mapping[NoticeKind, str]] = {
    "refused": (
        "Live source {name} in {namespace} stopped serving: its checklist failed ({items}). "
        "live.source.list shows each item and its fix; after the fix, run "
        '`loom call live.source.check --namespace {namespace} --data \'{{"name": "{name}"}}\'`.'
    ),
}


def note(row: SourceRow, kind: NoticeKind, subject: Mapping[str, Any]) -> str:
    """The notice's fixed sentence for `row`."""
    items: Sequence[Any] = subject.get("items") or ()
    return _NOTES[kind].format(
        name=row.source_name, namespace=row.namespace, items=", ".join(map(str, items))
    )


async def notify_owner(
    row: SourceRow, *, kind: NoticeKind, subject: Mapping[str, Any], turned: bool
) -> None:
    """Tell the owners of `row` it stopped serving. `subject`: {"items": [codes]}, the
    failing items of the checklist run. `turned`: this run changed the source to `kind`,
    which the audit row and the metric count once; the inbox notice is scheduled on every
    run, so one a failed read or delivery lost goes out on a later run."""
    # Imported here: the reminders module reads knowledge modules, which the live plane
    # does not load at import time.
    from server.memory.app import reminders

    org, ns = row.org, row.namespace
    if turned:
        await audit.emit(
            "live.source.notice",
            org=org,
            namespace=ns,
            actor=SYSTEM_ACTOR,
            subject={
                "source_id": row.source_id,
                "source_name": row.source_name,
                "state": kind,
                **subject,
            },
        )
        metrics.record_live_owner_notice(kind=kind)
    inbox = await reminders.reminder_inbox(org, ns)
    if not inbox:
        return
    inbox_notices.schedule(
        InboxNotice(
            org,
            ns,
            inbox,
            _EVENTS[kind],
            # One per registration, kind and UTC day.
            key=(row.source_id, kind),
            observed_at=time.time(),
            payload={"namespace": ns, "source": row.source_name, **subject},
            note=note(row, kind, subject),
            actor="process:live_check",
        )
    )
