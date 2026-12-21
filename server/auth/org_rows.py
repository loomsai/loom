"""An org identity table (an org's sign-in connections, `org_connections`, and its token
issuers, `org_issuers`) as each process keeps it.

An org's rows are kept for `org_identity_cache_s` (an org with none too), at most
`org_identity_cache_orgs` orgs, and the set of orgs with an enabled row (the org identity
index) is read again every half `org_identity_cache_s` with one statement, so a check that
starts from an org outside the set reads no row. Neither is used past
`org_identity_cache_s`: a read that fails then answers 503. A change made by any process is
a row write at version + 1, seen everywhere within that bound.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from server.core import pg
from server.core.errors import BackendUnavailableError
from server.core.polled_copy import PolledCopy
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)


async def kept_orgs(index: PolledCopy[frozenset[str]], what: str) -> frozenset[str]:
    """The set of orgs `index` keeps, read again every half `org_identity_cache_s`. Raises
    503 when the set is older than `org_identity_cache_s`: a stale set never honours a row
    past that bound. `what` names the rows in the 503's message."""
    ttl = settings.org_identity_cache_s
    orgs = await index.get(refresh_s=ttl / 2, max_stale_s=ttl)
    if orgs is None:
        raise BackendUnavailableError(
            f"the orgs' {what} could not be read; retry shortly", retry_after_s=5
        )
    return orgs


class OrgRows[T]:
    def __init__(
        self,
        what: str,
        *,
        rows_sql: str,
        enabled_orgs_sql: str,
        make: Callable[[Any], T],
        cache: TtlCache[str, tuple[T, ...]],
        gauge: Callable[[int], None],
    ) -> None:
        """`rows_sql` reads one org's rows ($1) into `cache`, `enabled_orgs_sql` the orgs
        with an enabled row; `make` builds a row, `gauge` records the set's size, and
        `what` names the rows in a 503's message."""
        self._what = what
        self._rows_sql = rows_sql
        self._enabled_orgs_sql = enabled_orgs_sql
        self._make = make
        self._gauge = gauge
        self.cache = cache
        self.index: PolledCopy[frozenset[str]] = PolledCopy(
            f"org {what} index", self._read_enabled_orgs, log
        )

    async def rows(self, org: str) -> tuple[T, ...]:
        """Every row of `org`, enabled or not, at most `org_identity_cache_s` old."""
        cached = self.cache.get(org)
        if cached is not None:
            return cached
        found = tuple(self._make(r) for r in await pg.fetch(self._rows_sql, org))
        self.cache.put(org, found)
        return found

    async def _read_enabled_orgs(self) -> frozenset[str]:
        orgs = frozenset(str(r["org"]) for r in await pg.fetch(self._enabled_orgs_sql))
        self._gauge(len(orgs))
        return orgs

    async def enabled_orgs(self) -> frozenset[str]:
        """The orgs with an enabled row (`kept_orgs`)."""
        return await kept_orgs(self.index, self._what)

    def note_change(self, org: str) -> None:
        """A change of `org`'s rows made here: this process reads them again at once."""
        self.cache.pop(org)
        self.index.note_change()
