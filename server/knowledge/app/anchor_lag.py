"""Which repositories' document anchors trail their indexed head or keep failing, and how
long marks take to open, as `/v1/health` and the gauges read them.

Each process keeps when it first saw a repository's anchors behind (`refresh`, on the
code_repos refresh timer); the `document_anchors_behind` health problem and the gauges
read that snapshot and never ClickHouse. A repository holds anchors when its last pass
said so or a write stamped it.
"""

from __future__ import annotations

import logging
import statistics
import time
from collections import deque
from typing import Any

from server.code.app import memory_links as code
from server.code.domain.index.repos import registry_unread
from server.knowledge.app.mark_writes import WRITTEN_KEY
from server.knowledge.domain.anchor_check import (
    CHECKED_MARK,
    FETCH_TRAIL_S,
    PASS_KEY,
    pass_details,
)
from server.settings import settings

log = logging.getLogger(__name__)

_SAMPLES = 512  # not a setting: the mark lag samples one process keeps

# (org, code namespace) -> (the commit its anchors were last checked at, when this process
# first saw the indexed head past it, on time.monotonic()); None until the first read and
# while the worker is off
_TRAILING: dict[tuple[str, str], tuple[str, float]] | None = None
_FAILING: int | None = None
_LAGS: deque[float] = deque(maxlen=_SAMPLES)


async def refresh(ch: Any | None = None) -> None:
    """Re-read which repositories holding anchors have an indexed head their anchors were
    not checked at, and how many failed their last pass: two small state reads. Never
    raises: a failed read keeps the last snapshot."""
    global _TRAILING, _FAILING
    if not settings.code_doc_anchors_enabled:
        _TRAILING, _FAILING = None, None
        return
    if registry_unread():
        return
    try:
        unchecked = await code.unchecked_heads(ch, mark=CHECKED_MARK)
        rows, _ = await code.state_rows_for_keys([PASS_KEY, WRITTEN_KEY], ch)
    except Exception as e:  # noqa: BLE001 — the health signal keeps its last reading
        log.warning("document anchors: lag not re-read: %s", e)
        return
    passes = rows.get(PASS_KEY, {})
    anchored = set(rows.get(WRITTEN_KEY, {})) | {
        k for k, d in pass_details(passes).items() if d.anchored
    }
    seen, now = _TRAILING or {}, time.monotonic()
    _TRAILING = {
        entry: (at, seen[entry][1] if entry in seen and seen[entry][0] == at else now)
        for entry, at in unchecked.items()
        if entry in anchored
    }
    _FAILING = sum(1 for e in passes.values() if e.get("value") == "failed")


def behind() -> int | None:
    """How many repositories' anchors have trailed their indexed head for longer than a
    pass may take, the gate's wait included; None until first read, and with the worker
    off."""
    if _TRAILING is None:
        return None
    grace = (
        settings.code_doc_anchors_interval_seconds
        + settings.code_doc_anchors_max_pass_seconds
        + FETCH_TRAIL_S
    )
    now = time.monotonic()
    return sum(1 for _, since in _TRAILING.values() if now - since > grace)


def failing() -> int | None:
    """How many repositories failed their last anchor pass; None when `behind` is."""
    return None if _TRAILING is None else _FAILING


def note_lag(seconds: float) -> None:
    """One part opened `seconds` after the index reached the commit that raised it."""
    _LAGS.append(max(0.0, seconds))


def mark_lag_p95() -> float | None:
    """The 95th percentile of this process's last mark lags; None before the first."""
    if not _LAGS:
        return None
    if len(_LAGS) == 1:
        return _LAGS[0]
    return statistics.quantiles(_LAGS, n=20, method="inclusive")[-1]


def reset_for_tests() -> None:
    global _TRAILING, _FAILING
    _TRAILING, _FAILING = None, None
    _LAGS.clear()
