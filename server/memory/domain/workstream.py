"""The workstream a memory was written in: the plugins tag every memory hand-off of a
session bound to a workstream `work:<name>`. Not a scope tag, so it hides nothing; the
suggestion pass reads it to rank and group. Pure."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from server.memory.domain.fact_scope import tag_value

WORK_TAG_PREFIX: Final = "work:"


def workstream_of(tags: Iterable[str]) -> str:
    """The value of the first `work:` tag; "" when there is none."""
    return tag_value(tags, WORK_TAG_PREFIX)
