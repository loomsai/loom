"""Cell actions over the ordinary settings, rate and budget owners.

Each action calls the owner the admin routes call; the route runs it inside the one
bounded context (`cell_admin_routes.bounded`). What differs is only what a cell
action may name (non-secret LIVE settings) and how long text is shown."""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException

from server.auth import keyring
from server.auth.context import current_auth
from server.core import principals, settings_overrides
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.core.ratelimit import DEFAULT_LIMITS
from server.insights.api.models_cell_admin import (
    CellActionInput,
    CellBlacklistGlobalAddInput,
    CellBudgetSetInput,
    CellRatelimitNamespaceSetInput,
    CellSettingsHistoryInput,
    CellSettingsListInput,
    CellSettingsSetInput,
    CellSigningKeysRetireInput,
    CellSigningKeysRotateInput,
    CellSubjectRevokeInput,
)
from server.insights.app import admin_routes, settings_changes
from server.insights.app.admin_models import (
    BudgetSetInput,
    CellSettingChange,
    CellSettingRow,
    CellSettingsHistoryOutput,
    CellSettingsListOutput,
    RatelimitSetInput,
    SettingRow,
    SettingSetOutput,
    SettingWarning,
)
from server.memory.app import blacklist
from server.settings import Settings, settings
from server.settings._env import is_secret_field
from server.settings._live import is_live, to_json

# The characters a listed text value shows, and of a history value's JSON text.
LISTED_CHARS = 512
HISTORY_CHARS = 2048


def _selected(name: str) -> bool:
    """Only known, non-secret LIVE settings belong to cell administration."""
    field = Settings.model_fields.get(name)
    return field is not None and is_live(field) and not is_secret_field(name)


async def check_arguments(input: CellActionInput) -> None:
    """Refuse, before the started audit, an invalid argument, a setting change the settings
    in force refuse, a key to retire the cell does not hold or cannot spare, or a global
    regex past the scope's RE2 program budget."""
    from server.operations.registry import OPERATIONS_BY_NAME

    try:
        if isinstance(input, CellSettingsSetInput | CellSettingsHistoryInput):
            if not _selected(input.name):
                raise ValidationError(f"{input.name} is not a non-secret live setting")
        if isinstance(input, CellSettingsSetInput):
            # The value alone first, which needs no read: an argument no stored state can
            # make valid is refused even with the store down.
            if not input.clear:
                settings_overrides.check_field(input.name, input.value)
            # Then judged with the overrides stored now, as the change judges it: a change
            # stored through another process since is unsettled.
            value = await settings_overrides.check_change(
                input.name, input.value, clear=input.clear
            )
            if not input.clear:
                json.dumps(to_json(Settings, input.name, value), allow_nan=False)
        elif isinstance(input, CellRatelimitNamespaceSetInput):
            if input.op_class not in DEFAULT_LIMITS:
                raise ValidationError(f"no rate-limit class is named {input.op_class!r}")
            if not input.clear:
                # What the install refuses (`admin_ratelimit_set`), refused here so that it
                # is a refusal and not an unsettled outcome. A clear asks no bound.
                admin_routes.refuse_unsendable_namespace(input.namespace)
        elif isinstance(input, CellBudgetSetInput):
            if input.op != "*" and input.op not in OPERATIONS_BY_NAME:
                raise ValidationError(f"no operation is named {input.op!r}")
        elif isinstance(input, CellSubjectRevokeInput):
            if reason := principals.revocation_refusal(input.subject):
                raise ValidationError(reason)
        elif isinstance(input, CellSigningKeysRotateInput):
            # What `loom signing-key rotate` refuses, from read-only checks.
            if settings.jwt_secret_is_dev_default():
                raise ValidationError("LOOM_JWT_SECRET here is the dev default")
            if problem := await keyring.rotate_refusal(input.activate_in, ch=get_client()):
                raise ValidationError(problem)
        elif isinstance(input, CellSigningKeysRetireInput):
            listed = {row["kid"] for row in await keyring.listing(ch=get_client())}
            if input.kid != keyring.ROOT_KID and input.kid not in listed:
                raise ValidationError(f"no signing key {input.kid!r}")
            if problem := await keyring.retire_refusal(input.kid, ch=get_client()):
                raise ValidationError(problem)
        elif isinstance(input, CellBlacklistGlobalAddInput) and input.pattern_type == "regex":
            # The add's own 422, the global scope's RE2 program budget included, which the
            # route answers as `invalid_arguments`.
            await blacklist.reject_bad_regex(input.pattern, "global", "*", "*")
    except (ValidationError, ValueError, TypeError, OverflowError) as error:
        raise HTTPException(422, detail={"code": "invalid_arguments"}) from error


def shown(value: Any, chars: int) -> tuple[Any, bool]:
    """`value` as a listing shows it: a text longer than `chars` characters as its
    first `chars`, and whether it was shortened."""
    if isinstance(value, str) and len(value) > chars:
        return value[:chars], True
    return value, False


def _shown_json(value: Any) -> tuple[Any, bool]:
    """A history value, or the first HISTORY_CHARS characters of its JSON text."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(text) > HISTORY_CHARS:
        return text[:HISTORY_CHARS], True
    return value, False


async def settings_list(input: CellSettingsListInput) -> dict[str, Any]:
    await settings_overrides.refresh()
    listed = []
    for row in settings_overrides.rows(prefix=input.prefix):
        if _selected(row["name"]):
            value, truncated = shown(row["value"], LISTED_CHARS)
            listed.append(CellSettingRow(**{**row, "value": value, "value_truncated": truncated}))
    return CellSettingsListOutput(settings=listed).model_dump(mode="json")


async def settings_set(input: CellSettingsSetInput) -> dict[str, Any]:
    auth = current_auth()
    if auth is None:
        raise ValueError("an authenticated cell administrator is required")
    row, warnings = await settings_changes.change(
        input.name,
        input.value,
        clear=input.clear,
        expected=input.expected if input.expected is not None else settings_overrides.NOT_GIVEN,
        actor=auth.subject,
    )
    # A cell action's answer leaves the cell: a source's org, namespace and name stay
    # inside it, and the answer counts them.
    counted = [
        SettingWarning(**{**w, "sources": [], "more": w.get("more", 0) + len(w.get("sources", []))})
        for w in warnings
    ]
    return SettingSetOutput(
        ok=True, setting=SettingRow(**row) if row else None, warnings=counted
    ).model_dump(mode="json")


async def settings_history(input: CellSettingsHistoryInput) -> dict[str, Any]:
    changes = []
    for change in await settings_changes.history(input.name, input.limit):
        value, value_truncated = _shown_json(change["value"])
        previous, previous_truncated = _shown_json(change["previous"])
        changes.append(
            CellSettingChange(
                **{
                    **change,
                    "value": value,
                    "previous": previous,
                    "value_truncated": value_truncated,
                    "previous_truncated": previous_truncated,
                }
            )
        )
    return CellSettingsHistoryOutput(changes=changes).model_dump(mode="json")


async def ratelimit_namespace_set(input: CellRatelimitNamespaceSetInput) -> dict[str, Any]:
    result = await admin_routes.admin_ratelimit_set(
        RatelimitSetInput(
            namespace=input.namespace,
            op_class=input.op_class,
            capacity=input.capacity,
            rate=input.rate,
            clear=input.clear,
        )
    )
    return result.model_dump(mode="json")


async def budget_set(input: CellBudgetSetInput) -> dict[str, Any]:
    result = await admin_routes.admin_budget_set(
        BudgetSetInput(
            op=input.op,
            consumer=input.consumer or "",
            budget_ms=input.budget_ms,
            budget=input.budget,
            clear=input.clear,
        )
    )
    return result.model_dump(mode="json")
