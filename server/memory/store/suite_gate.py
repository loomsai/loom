"""The read of the required regression suites a commit function makes before its commit
section. The composition root supplies the reader: the suites belong to the knowledge
plane, which a store module may not import."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from server.core.error_summary import error_summary
from server.core.repo_base import _CHClient
from server.memory.domain import suite_gate
from server.memory.domain.suite_gate import SuiteAnswer

log = logging.getLogger("loom.memory.suite_gate")

# (org, namespace, [(memory_key, content hash), ...], the commit's client) -> the answer
# for those pairs; the client is None where the commit has none (the process's own).
Reader = Callable[[str, str, Sequence[tuple[str, str]], _CHClient | None], Awaitable[SuiteAnswer]]

_reader: Reader | None = None


def use_reader(reader: Reader | None) -> None:
    global _reader
    _reader = reader


async def read_pairs(
    org: str, namespace: str, pairs: Sequence[tuple[str, str]], ch: _CHClient | None
) -> SuiteAnswer:
    """What the required suites of one namespace say about each `(memory_key, content
    hash)` of `pairs`. Never raises: an unwired reader or a read that fails answers no
    pair, which refuses new served content and still writes a row that holds none."""
    if not pairs:
        return SuiteAnswer()
    if _reader is None:
        log.error("the required-suite reader is not wired; new served content is refused")
        return SuiteAnswer()
    try:
        return await _reader(org, namespace, pairs, ch)
    except Exception as e:  # noqa: BLE001 — a failed suite read must refuse new content, not fail a pin
        log.warning("required-suite read failed for %s/%s: %s", org, namespace, error_summary(e))
        return SuiteAnswer()


async def read(rows: Sequence[Mapping[str, Any]], ch: _CHClient | None) -> SuiteAnswer:
    """The answer for the rows of a batch that would be served: one read a namespace
    through `ch`, the client the commit writes with (the process's client when None),
    and none for a batch that serves nothing (tombstones, rejections, proposals)."""
    by_scope: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for org, namespace, key, sha in suite_gate.pairs(suite_gate.newest(rows)):
        by_scope.setdefault((org, namespace), []).append((key, sha))
    return SuiteAnswer.merged(
        [
            await read_pairs(org, namespace, asked, ch)
            for (org, namespace), asked in by_scope.items()
        ]
    )
