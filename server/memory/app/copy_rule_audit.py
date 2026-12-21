"""Which source namespaces a reader of a copy's audit and ledger rows may be told.

The audit row of `memory.copy_rule.run` is written in the destination namespace and
counts memories of the rule's source namespace, and it, the rows of
`memory.copy_rule.set`, `memory.copy_to` and `memory.cross_promote`, and the ledger
rows of those calls (`loom.agent_events.args`, which keeps a run's answer as
`out_from_namespace`) name that source, as a `skill.fork` ledger row names the
original's namespace. A reader gets the counts and the name only with the viewer role
on the source (`caller_audit_subject`, `scoped_ledger_row`, which take this module's
answer).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from server.identity.app.restricted_access import named_namespaces
from server.memory.domain.copy_rules import (
    LEDGER_SOURCE_EVENTS,
    LEDGER_SOURCE_FIELDS,
    SOURCE_NAMING_EVENTS,
    unnamed_source,
)


def audit_source(event_type: str, subject: str) -> str:
    """The source namespace a copy's audit row names, "" for any other row."""
    if event_type not in SOURCE_NAMING_EVENTS:
        return ""
    try:
        parsed = json.loads(subject)
    except ValueError:
        return ""
    source = parsed.get("from_namespace") if isinstance(parsed, dict) else None
    return source if isinstance(source, str) else ""


def _ledger_sources(row: Mapping[str, Any]) -> list[str]:
    args = row.get("args")
    if row.get("operation") not in LEDGER_SOURCE_EVENTS or not isinstance(args, Mapping):
        return []
    named = (args.get(name) for name in LEDGER_SOURCE_FIELDS)
    return [source for source in named if isinstance(source, str) and source]


async def readable_sources(
    org: str,
    rows: Iterable[tuple[str, str]],
    *,
    op: str,
    ledger_rows: Iterable[Mapping[str, Any]] = (),
) -> frozenset[str]:
    """The source namespaces, among those the copy audit rows of `rows` and the copy
    ledger rows of `ledger_rows` name, that the caller reads. `rows` are
    `(event_type, subject)` pairs and `ledger_rows` agent_events rows of one answer of
    `op`.

    Each distinct source takes one viewer check (`named_namespaces`), and a source the
    caller reads leaves the restricted-access audit row such a read leaves. A check
    that cannot be made leaves its source out, so its name and counts are withheld.
    Rows of other events cost no check."""
    sources = [
        *(audit_source(event_type, subject) for event_type, subject in rows),
        *(source for row in ledger_rows for source in _ledger_sources(row)),
    ]
    return await named_namespaces(org, sources, op=op, transport="op")


def scoped_ledger_row(row: dict[str, Any], readable: frozenset[str]) -> dict[str, Any]:
    """An agent_events row as a caller reads it: a copy's names its source in its
    arguments and its answer only when the source is in `readable` (`readable_sources`)."""
    if set(_ledger_sources(row)) <= readable:
        return row
    return {**row, "args": unnamed_source(row["args"], LEDGER_SOURCE_FIELDS)}
