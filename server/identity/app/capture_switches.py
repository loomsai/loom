"""A namespace's capture switches: nullable Bool columns of `loom.namespaces` that a
namespace administrator sets through `namespace.register` and a capture reads. NULL, a
switch never set, reads on."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Final

from server.core.ch import sequential_reads
from server.core.ttl_cache import MISS, TtlCache
from server.identity.api.models import NamespaceRegisterInput
from server.identity.store import namespaces as namespaces_repo
from server.memory.domain import link_suggestions, user_corrections

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CaptureSwitch:
    column: namespaces_repo.SwitchColumn
    # The migration that adds the column: an older build's rewrite of the row resets it
    # to NULL, which reads on.
    migration: int
    # (org, namespace) -> whether the switch reads on.
    cache: TtlCache[tuple[str, str], bool]

    async def on(self, org: str, namespace: str) -> bool:
        """Whether the namespace's switch is not false. An unread switch counts as off, and
        the capture goes on."""
        key = (org, namespace)
        hit = self.cache.get(key, MISS)
        if hit is not MISS:
            return hit
        started = time.monotonic()
        generation = self.cache.generation  # a `forget` while the read runs voids its put
        try:
            # Sequential: the read after a register may reach a replica its insert has not.
            with sequential_reads():
                on = await namespaces_repo.switch(org, namespace, self.column) is not False
        except Exception as e:  # noqa: BLE001 — an unread switch is off; the capture goes on
            log.warning("%s switch unread for %s/%s: %s", self.column, org, namespace, e)
            return False
        self.cache.put(key, on, started=started, generation=generation)
        return on

    def forget(self, org: str, namespace: str) -> None:
        """Drop the namespace's cached switch, so this replica's next capture reads it."""
        self.cache.pop((org, namespace), None)

    async def admit(
        self, input: NamespaceRegisterInput, existing: dict[str, Any] | None, ch: Any
    ) -> None:
        """Refuse turning the switch off until every live replica runs `migration`: an older
        build's rewrite of the row would turn it back on. A `true` is taken at once, as that
        rewrite keeps it. The caller has passed the admin check of an existing namespace."""
        from server.auth.machines import fleet_at
        from server.core.errors import OverloadedError

        stored = (existing or {}).get(self.column)
        if getattr(input, self.column) is not False or (stored is not None and not stored):
            return
        if not await fleet_at(ch, self.migration):
            raise OverloadedError(
                f"not every replica keeps the {self.column} switch; retry after the rollout",
                retry_after_s=30,
            )


# Each kept 60 s from its read's start; not a setting: a switch read per capture, which a
# change reaches within a minute, and at once on the replica that served its
# `namespace.register` (`forget`).
_user_corrections: TtlCache[tuple[str, str], bool] = TtlCache(
    60, name="identity.user_corrections", maxsize=5000
)
_link_suggestions: TtlCache[tuple[str, str], bool] = TtlCache(
    60, name="identity.link_suggestions", maxsize=5000
)

# Whether a namespace's session captures count user corrections (beside the deployment's
# `memory_user_corrections_enabled`, `user_corrections_switch.counting`).
USER_CORRECTIONS: Final = CaptureSwitch(
    "user_corrections", user_corrections.MIGRATION, _user_corrections
)
# Whether a namespace's coding captures get link and kind suggestions.
LINK_SUGGESTIONS: Final = CaptureSwitch(
    "link_suggestions", link_suggestions.MIGRATION, _link_suggestions
)
# Every switch `namespace.register` sets: each admitted and forgotten there.
SWITCHES: Final = (USER_CORRECTIONS, LINK_SUGGESTIONS)
