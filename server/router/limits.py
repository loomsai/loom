"""Per-key call limits for the router's rate-limited answers: a cell's placement calls and a
client's lookups. Each router replica counts on its own, so a deployment of N replicas
admits up to N times the limit; the directory's quota (`placements_max`) is the bound that
holds across them. Also the bounds on what a call may send."""

from __future__ import annotations

import json
import math
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any

# Keys one limiter remembers: past it, the key idle longest is forgotten (a client
# address that comes back starts a fresh window).
MAX_KEYS = 10_000  # not a setting: memory per replica, not behaviour

# A placement or operator call's body is a few short fields: anything larger is refused
# unread. A cell's placement carries its fingerprint, so `attach/begin` refuses one whose
# placement body could pass this.
MAX_BODY_BYTES = 64 * 1024  # not a setting: the request's own shape bounds it
# A later cell's fingerprint pair, at registration and at every update, leaves room in
# one registration body for its other fields, so a prepare rerun can always send it.
MAX_PAIR_BYTES = MAX_BODY_BYTES - 16 * 1024  # not a setting: derived
# A registration reads every cell's reservations; these bound that read's row count and
# bytes, so one registration's statement and memory stay bounded.
MAX_CELLS = 4096  # not a setting: the most cells one directory holds
MAX_RESERVATION_BYTES = 4 * 1024 * 1024  # not a setting: the reservation read's total bytes
# `attach/begin` carries two fingerprints and the allow lists attach judged the stores by.
ATTACH_BEGIN_MAX_BYTES = 256 * 1024  # not a setting: the request's own shape bounds it
# The most orgs one `attach/place` batch names (its body also within MAX_BODY_BYTES).
ATTACH_BATCH = 500  # not a setting: a batch's statements are a fixed count


def json_exceeds(value: Any, limit: int) -> bool:
    """Whether `value` encodes to more than `limit` bytes of JSON, read chunk by chunk so a
    large value stops at the limit. ValueError for NaN or infinity, RecursionError for a
    value nested past the interpreter's limit."""
    size = 0
    for chunk in json.JSONEncoder(allow_nan=False).iterencode(value):
        size += len(chunk.encode("utf-8"))
        if size > limit:
            return True
    return False


class Limiter:
    """At most `per_minute` calls per key in any 60 seconds."""

    def __init__(self, per_minute: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute = per_minute
        self._clock = clock
        self._calls: OrderedDict[str, deque[float]] = OrderedDict()

    def admit(self, key: str) -> bool:
        """Count a call for `key` if it is within the limit; whether it was."""
        now = self._clock()
        calls = self._calls.pop(key, None) or deque()
        while calls and now - calls[0] >= 60.0:
            calls.popleft()
        admitted = len(calls) < self.per_minute
        if admitted:
            calls.append(now)
        self._calls[key] = calls  # most recently used last
        while len(self._calls) > MAX_KEYS:
            self._calls.popitem(last=False)
        return admitted

    def wait_s(self, key: str) -> int:
        """Whole seconds until `key`, just refused by `admit`, is admitted again, at least
        1 (for Retry-After)."""
        oldest = self._calls[key][0]
        return max(1, math.ceil(60.0 - (self._clock() - oldest)))
