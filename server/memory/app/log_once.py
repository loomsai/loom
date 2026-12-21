"""A warning logged once per key, for a condition read again at every call.

The keys a process remembers stop growing at a cap: past it a condition
still holds, it is just not logged again. Where diagnostics are not public
(under private work, or later in a request a mirror marked) a key is
neither logged nor kept: `public_log` would drop the line, and a kept key
would silence the line of the next public call that meets the condition.
"""

from __future__ import annotations

from collections.abc import Hashable

from server.core.diagnostics import public_diagnostics

_CAP = 1000


class LogOnce:
    def __init__(self) -> None:
        self._keys: set[Hashable] = set()

    def first(self, key: Hashable) -> bool:
        """Whether to log `key`: the first time a call where diagnostics are public meets
        it, while there is room."""
        if not public_diagnostics() or key in self._keys or len(self._keys) >= _CAP:
            return False
        self._keys.add(key)
        return True
