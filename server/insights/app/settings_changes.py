"""Changing a live setting and reading back its changes: what `/v1/admin/settings.*`
and `loom settings` share. Every change writes one `setting.changed` audit row,
deployment-wide (org and namespace `-`), with the value before and after and where the
value before came from. A stored and audited change then answers its warnings: what the
new value means for sources already there (`copy_bounds.advise`)."""

from __future__ import annotations

import json
import logging
from typing import Any

from server.core import settings_overrides
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient
from server.insights.app import setting_gates
from server.insights.store import admin as admin_repo
from server.observability import audit

log = logging.getLogger(__name__)

EVENT = "setting.changed"


async def change(
    name: str,
    value: Any = None,
    *,
    clear: bool = False,
    expected: Any = settings_overrides.NOT_GIVEN,
    actor: str,
    ch: _CHClient | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """`settings_overrides.change`, audited; returns the setting's row after and the
    warnings of the change. A value that waits for the fleet is refused first, with
    nothing stored or audited (`setting_gates.refuse_early`), and so is a window setting
    past the serving embedder's limit (`window_settings.refuse_past_limit`). A warning
    never refuses or fails a change: the advice runs after the value is stored and
    audited, and advice that cannot be computed is the warning `advice_unavailable`."""
    from server.knowledge.app import copy_bounds, window_settings

    await setting_gates.refuse_early(name, value, clear=clear, ch=ch)
    if not clear and name in window_settings.WINDOW_SETTINGS:
        window_settings.refuse_past_limit(name, settings_overrides.check_field(name, value))
    before, row = await settings_overrides.change(
        name, value, clear=clear, expected=expected, ch=ch
    )
    await audit.emit(
        EVENT,
        org="-",
        namespace="-",
        actor=actor,
        subject={
            "name": name,
            "value": row["value"] if row else None,
            "previous": before["value"] if before else None,
            # Where `previous` came from: an override to set back, or the value of the
            # process that made the change (an env or a default), which a reset restores.
            # None for a setting this build lacks (the reset of a retired one's override).
            "previous_source": before["source"] if before else None,
            "cleared": clear,
        },
    )
    try:
        warnings = await copy_bounds.advise(name, before=before, after=row, ch=ch)
    except Exception as e:  # noqa: BLE001 — a stored change must not fail on its advice
        log.warning("settings: no advice on %s: %s", log_value(name), error_summary(e))
        warnings = [{"code": "advice_unavailable", "setting": name}]
    return row, warnings


async def history(
    name: str = "", limit: int = 50, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The recorded changes of setting `name` ("" = every setting), newest first."""
    out = []
    for r in await admin_repo.setting_changes(EVENT, name, limit, ch=ch):
        subject = json.loads(r["subject"])
        out.append(
            {
                "ts": r["ts"],
                "actor": r["actor"],
                "name": subject["name"],
                "value": subject["value"],
                "previous": subject["previous"],
                "previous_source": subject["previous_source"],
                "cleared": subject["cleared"],
            }
        )
    return out
