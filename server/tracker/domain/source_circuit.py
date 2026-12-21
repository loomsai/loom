"""Per-source circuit state: the tracker's live thresholds unless its owner names its own."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from server.settings import settings

log = logging.getLogger(__name__)


@dataclass
class SourceCircuit:
    state: str = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
    consecutive_failures: int = 0
    opened_at: float = 0.0
    name: str = "qa_intel"
    # HALF_OPEN admits one probe; the rest are refused until its outcome is
    # recorded or it is released (a brief's twelve-way fan-out would otherwise
    # send all twelve at a service that may still be down). Event-loop only —
    # no lock: every caller is a coroutine on one loop.
    probing: bool = False
    # (failure threshold, cooldown seconds), read at each decision; None reads the
    # tracker's settings.
    thresholds: Callable[[], tuple[int, float]] | None = None
    # Called with (from_state, to_state) on every transition; it never decides a call.
    on_change: Callable[[str, str], None] | None = None

    def allow(self) -> bool:
        if self.state == "CLOSED":
            return True
        if self.state == "OPEN":
            if (time.monotonic() - self.opened_at) <= self._cooldown_s():
                return False
            self._set("HALF_OPEN")
            log.info("circuit %s: cooldown elapsed, entering HALF_OPEN", self.name)
        if self.probing:
            return False
        self.probing = True
        return True

    def release(self) -> None:
        """Free the probe slot without a verdict (an uncounted error, a cancellation)."""
        self.probing = False

    def record(self, success: bool) -> None:
        self.probing = False
        if success:
            if self.state != "CLOSED":
                log.info("circuit %s: closing (was %s)", self.name, self.state)
            self._set("CLOSED")
            self.consecutive_failures = 0
            return
        self.consecutive_failures += 1
        if self.consecutive_failures >= self._failure_threshold() and self.state != "OPEN":
            self.opened_at = time.monotonic()
            self._set("OPEN")
            log.warning(
                "circuit %s: OPEN after %d consecutive failures (cooldown %ds)",
                self.name,
                self.consecutive_failures,
                int(self._cooldown_s()),
            )

    def retry_after_s(self) -> float:
        """Seconds until `allow` may admit a probe: the rest of the cooldown while OPEN,
        1.0 while a half-open probe is in flight, 0.0 when CLOSED."""
        if self.state == "OPEN":
            return max(0.0, self.opened_at + self._cooldown_s() - time.monotonic())
        if self.state == "HALF_OPEN" and self.probing:
            return 1.0
        return 0.0

    def status(self) -> dict[str, Any]:
        return {"state": self.state, "consecutive_failures": self.consecutive_failures}

    def _set(self, state: str) -> None:
        old, self.state = self.state, state
        if old != state and self.on_change is not None:
            try:
                self.on_change(old, state)
            except Exception as e:  # noqa: BLE001 — an observer never decides a call
                log.warning("circuit %s observer failed: %s", self.name, type(e).__name__)

    def _failure_threshold(self) -> int:
        if self.thresholds is not None:
            return max(1, int(self.thresholds()[0]))
        return max(1, int(settings.tracker_circuit_failure_threshold))

    def _cooldown_s(self) -> float:
        if self.thresholds is not None:
            return max(1.0, float(self.thresholds()[1]))
        return max(1.0, float(settings.tracker_circuit_cooldown_s))
