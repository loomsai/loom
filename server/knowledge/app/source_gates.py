"""The fleet gate of a native source's new shapes (docs/architecture/rolling-upgrades.md):
an add or update that would store a shape an older build cannot read waits until every
live process runs the migration that teaches it (`machines.fleet_at`).

`gate_of` names the highest migration a call's shapes need, and every caller hands it the
shapes the call would write, never the stored ones alone: the source's items and config
after the call and the option keys it sends. A row keyed on an option fires when the key
is sent, through the option's own `OptionSpec.gate`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from server.auth import machines
from server.core import ch
from server.knowledge.domain import kinds
from server.knowledge.domain.sources import (
    BACKFILL_GATED_ABOVE,
    GDRIVE_FORMATS,
    GDRIVE_FORMATS_MIGRATION,
    KIND_OPTIONS_MIGRATION,
    SLACK_BACKFILL_MIGRATION,
    SLACK_FOLLOW_MIGRATION,
    SLACK_SOURCE_MIGRATION,
    fits_id_list,
    follow_item,
)

# The migration that adds `source_kind`, `items_json` and `secret_enc`: a source stored
# with the legacy `kind` empty waits until every live process runs it.
ITEMS_MIGRATION = 96


async def require_fleet(at: int) -> None:
    """`machines.require_fleet` for migration `at`, the gate `gate_of` names; 0 waits for
    nothing."""
    if at:
        await machines.require_fleet(ch.get_client(), at)


def gate_of(
    kind: str,
    items: Sequence[Mapping[str, Any]],
    kind_options: Mapping[str, Any],
    config: Mapping[str, Any],
) -> int:
    """The highest migration the shapes a call would write need; 0 for none. `items` and
    `config` are the source's after the call (held ones included: a removal opens no
    gate) and `kind_options` the option keys it sends."""
    gates = [0]
    if kind == "slack":
        gates.append(SLACK_SOURCE_MIGRATION)
        days = config.get("backfill_days")
        if isinstance(days, int) and days > BACKFILL_GATED_ABOVE:
            gates.append(SLACK_BACKFILL_MIGRATION)
        if follow_item(items) is not None:
            gates.append(SLACK_FOLLOW_MIGRATION)
    if kind != "recording" and not fits_id_list(kind, [dict(i) for i in items]):
        # Stored with the legacy `kind` empty, which a build without items lists as none.
        gates.append(ITEMS_MIGRATION)
    if kind == "gdrive" and _drive_formats(items, config):
        gates.append(GDRIVE_FORMATS_MIGRATION)
    if kind_options:
        gates.append(KIND_OPTIONS_MIGRATION)
        for key in kind_options:
            if (found := kinds.option_spec(kind, key)) is not None:
                gates.append(found.gate)
    return max(gates)


def _drive_formats(items: Sequence[Mapping[str, Any]], config: Mapping[str, Any]) -> bool:
    """Whether a Drive source's `include` or a filter's `kinds` names a file kind of
    GDRIVE_FORMATS."""
    named = [*(config.get("include") or ())]
    named.extend(k for i in items if i.get("type") == "filter" for k in i.get("kinds") or ())
    return not GDRIVE_FORMATS.isdisjoint(named)


__all__ = ["ITEMS_MIGRATION", "gate_of", "require_fleet"]
