"""The window settings, one per content class, and the bound the serving embedder sets on
them: its input limit less `WINDOW_MARGIN`. A change past the bound is refused when it
is set; a value stored before the embedder changed is used at the bound, with a warning
at startup. Also how a text is windowed under them (`window_spec`), and the shape a
stored document's text is windowed by (`stored_shape`)."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any, Final

from server.core.error_summary import error_summary
from server.core.errors import ValidationError
from server.core.token_counter import TokenCounter
from server.embedding import get_embedder, input_token_limit
from server.knowledge.domain.chunking import (
    MIN_WINDOW_TOKENS,
    WINDOW_MARGIN,
    TextShape,
    WindowSpec,
)
from server.knowledge.domain.content_class import CONTENT_CLASSES, ContentClass, content_class
from server.knowledge.domain.discussion import discussion_kind
from server.knowledge.domain.sources import json_object
from server.settings import settings

log = logging.getLogger(__name__)

_PREFIX: Final = "knowledge_window_tokens_"
# Each window setting's name and its class. Their values are read by name in
# `window_values`, where the settings checks find each read.
WINDOW_SETTINGS: Final[Mapping[str, ContentClass]] = {_PREFIX + c: c for c in CONTENT_CLASSES}


def bound(counter: TokenCounter) -> int | None:
    """The most tokens a window may hold under `counter`'s limit; None when it states
    none."""
    limit = input_token_limit(counter)
    return None if limit is None else math.floor(limit * (1 - WINDOW_MARGIN))


def setting_name(cls: ContentClass) -> str:
    """The name of class `cls`'s window setting."""
    return _PREFIX + cls


def window_values() -> dict[str, int]:
    """Every window setting's value in force, by its name (`WINDOW_SETTINGS`)."""
    return {
        "knowledge_window_tokens_prose": settings.knowledge_window_tokens_prose,
        "knowledge_window_tokens_code": settings.knowledge_window_tokens_code,
        "knowledge_window_tokens_tables": settings.knowledge_window_tokens_tables,
        "knowledge_window_tokens_chat": settings.knowledge_window_tokens_chat,
        "knowledge_window_tokens_transcript": settings.knowledge_window_tokens_transcript,
        "knowledge_window_tokens_cjk": settings.knowledge_window_tokens_cjk,
    }


def window_setting(cls: ContentClass) -> int:
    """The window setting of class `cls`, read at call time."""
    return window_values()[setting_name(cls)]


def _within(value: int, most: int | None) -> int:
    """A window setting's `value` at most the bound `most` (None: no bound)."""
    return value if most is None else max(MIN_WINDOW_TOKENS, min(value, most))


def window_budgets(counter: TokenCounter) -> dict[ContentClass, int]:
    """The tokens one window of each class holds under `counter`: its setting, at most the
    bound; the settings and the bound read once."""
    values, most = window_values(), bound(counter)
    return {cls: _within(values[setting_name(cls)], most) for cls in CONTENT_CLASSES}


def window_spec(text: str, shape: TextShape, counter: TokenCounter) -> WindowSpec:
    """How `text` of `shape` is windowed under `counter`: in the budget of its content
    class, at the stride share in force, with the shape's title and description in each
    window's context."""
    budgets = window_budgets(counter)
    cls = content_class(
        text, budgets=budgets, mime_type=shape.mime_type, kind=shape.kind, name=shape.name
    )
    return WindowSpec(
        counter,
        budgets[cls],
        settings.knowledge_window_stride_share,
        cls,
        shape.title,
        shape.description,
    )


def stored_shape(row: Mapping[str, Any]) -> TextShape:
    """The shape a stored document's text is windowed by, from its columns: its title and
    description, the media type and file name it stores for its original (the ones its
    write was classed by), else its source_uri for a name, and the discussion kind of its
    metadata (a JSON object)."""
    return TextShape(
        title=str(row.get("title") or ""),
        description=str(row.get("description") or ""),
        mime_type=str(row.get("blob_content_type") or ""),
        name=str(row.get("original_filename") or row["source_uri"]),
        kind=discussion_kind(json_object(str(row.get("metadata") or ""))),
    )


def refuse_past_limit(name: str, value: Any) -> None:
    """ValidationError (422) when window setting `name` at `value` is past the serving
    embedder's bound (`past_embedder_limit`), or when the embedder cannot be built and the
    bound is unknown (`embedder_unavailable`)."""
    try:
        embedder = get_embedder()
    except Exception as e:  # an unbuildable embedder leaves the bound unknown: refuse
        raise ValidationError(
            f"{name} cannot be checked: the serving embedder could not be built "
            f"({error_summary(e)}); fix the embedder settings first",
            reason="embedder_unavailable",
            setting=name,
        ) from e
    most = bound(embedder)
    if most is not None and int(value) > most:
        raise ValidationError(
            f"{name} = {value} is past the serving embedder's limit: {embedder.model_name} "
            f"takes at most {input_token_limit(embedder)} tokens per input, so a window holds "
            f"at most {most} (the limit less a {WINDOW_MARGIN:.0%} margin)",
            reason="past_embedder_limit",
            setting=name,
            limit=most,
            embedder=embedder.model_name,
        )


def warn_past_limit() -> list[str]:
    """One warning per window setting set above the serving embedder's bound, logged and
    returned: windows of that class use the bound. A default past a small embedder's
    bound is used there without a warning, since no one set it."""
    embedder = get_embedder()
    most = bound(embedder)
    if most is None:
        return []
    fields = type(settings).model_fields
    warnings = [
        f"knowledge window setting {name}={value} is past {embedder.model_name}'s limit of "
        f"{input_token_limit(embedder)} tokens less {WINDOW_MARGIN:.0%}; windows of that "
        f"class use {most}"
        for name, value in window_values().items()
        if value > most and value != fields[name].default
    ]
    for warning in warnings:
        log.warning("%s", warning)
    return warnings


__all__ = [
    "WINDOW_SETTINGS",
    "bound",
    "refuse_past_limit",
    "setting_name",
    "stored_shape",
    "warn_past_limit",
    "window_budgets",
    "window_setting",
    "window_spec",
    "window_values",
]
