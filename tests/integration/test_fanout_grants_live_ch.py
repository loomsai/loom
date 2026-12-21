"""A subject's grant map lists the same live grants as the grant read over its aliases
(`aliases.subject_aliases`, the creator's joined in for an inheriting service account), on
a real ClickHouse: the namespaces the map ranks above 0 (`context._granted_from`) equal
those the read finds.

- ClickHouse-only: the map's one statement against `context._granted_namespaces`, the
  read the search fan-out sends on each request; the gate decides on the map.
- Postgres authority (with LOOM_PG_DSN, the grants written to their head): the map's ties
  from ClickHouse and its ranks from the head, which the search fan-out takes its grants
  from, against a read of the head's live grants over the aliases (`_read_in_postgres`).

A defect these fail on: a map that admits a spelling the aliases leave out (an
unverified or deactivated account's email, a released alias), or leaves out one they
tie (an SSO-linked email, a subject in another case).

Skips without LOOM_CH_HOST; the first case skips under the Postgres authority and the
second without LOOM_PG_DSN.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.auth import aliases, context  # noqa: E402
from server.core import grant_cache, pg, pg_grants  # noqa: E402
from server.core.grant_sql import LIVE_GRANT  # noqa: E402
from server.settings import settings  # noqa: E402
from tests.integration._in_process import run, stores  # noqa: E402
from tests.integration._pg_database import own_database  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

# (subject, the inheriting creator whose grants it reads through) -> its live grants
EXPECTED = {
    ("ann", None): {"ann-own", "ann-email", "ann-case"},
    ("ANN@example.com", None): {"ann-own", "ann-email", "ann-case"},
    ("bob", None): set(),
    ("cat", None): {"cat-email"},
    ("dan", None): set(),
    ("old@example.com", None): {"eve-old"},
    ("eve", None): {"eve-own"},
    ("sa:bot", "ann"): {"bot-own", "ann-own", "ann-email", "ann-case"},
}


def _account(
    org: str,
    handle: str,
    email: str,
    *,
    password: str = "",
    active: bool = True,
    released: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": f"personal-{handle}",
        "owner_email": handle,
        "contact_email": email,
        "password_hash": password,
        "active": active,
        "released_aliases": list(released),
    }


def _grant(
    org: str, namespace: str, subject: str, *, status: str = "active", revoked: bool = False
) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": "viewer",
        "granted_by": "owner",
        "revoked_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0) if revoked else None,
        "version": 1,
        "status": status,
    }


def _grants(org: str) -> list[dict[str, Any]]:
    return [
        _grant(org, "ann-own", "ann"),
        _grant(org, "ann-email", "ann@example.com"),
        _grant(org, "ann-case", "Ann"),
        _grant(org, "ann-pending", "ann", status="pending"),
        _grant(org, "ann-revoked", "ann", revoked=True),
        _grant(org, "bob-email", "bob@example.com"),
        _grant(org, "cat-email", "cat@example.com"),
        _grant(org, "dan-email", "dan@example.com"),
        _grant(org, "eve-old", "old@example.com"),
        _grant(org, "eve-own", "eve"),
        _grant(org, "bot-own", "sa:bot"),
    ]


def _insert(ch_client: Any, table: str, rows: list[dict[str, Any]]) -> None:
    columns = list(rows[0])
    ch_client.insert(table, [[r[c] for c in columns] for r in rows], column_names=columns)


def _identity(ch_client: Any, org: str) -> None:
    """The org's accounts and an email link, in ClickHouse: under Postgres the mirror the
    ties are read from."""
    _insert(
        ch_client,
        "loom.namespaces",
        [
            _account(org, "ann", "ann@example.com"),  # an SSO account: verified
            _account(org, "bob", "bob@example.com", password="h"),  # self-signup: unverified
            _account(org, "cat", "cat@example.com", password="h"),  # linked below: verified
            _account(org, "dan", "dan@example.com", active=False),  # deactivated
            _account(org, "eve", "eve@example.com", released=("old@example.com",)),
        ],
    )
    _insert(
        ch_client,
        "loom.sso_links",
        [
            {
                "email": "cat@example.com",
                "org": org,
                "namespace": "personal-cat",
                "linked": 1,
                "linked_by": "owner",
                "linked_at": datetime.now(UTC),
                "version": 1,
            }
        ],
    )


async def _same_live_grants(
    org: str, read: Callable[[str, list[str]], Awaitable[set[str]]]
) -> None:
    for (subject, creator), live in EXPECTED.items():
        holders = [subject, *([creator] if creator else [])]
        mapped = context._granted_from([await grant_cache.grant_map(org, s) for s in holders])
        spellings = [s for h in holders for s in await aliases.subject_aliases(org, h)]
        found = await read(org, spellings)
        assert mapped == found == live, (subject, mapped, found)


async def _read_in_postgres(org: str, subjects: list[str]) -> set[str]:
    """The namespaces where one of `subjects`, in any case, holds a live grant in the head."""
    found = await pg.fetch_rows(
        "SELECT DISTINCT namespace FROM loom.namespace_grants WHERE org = $1"
        ' AND lower(subject) = ANY(SELECT lower(s COLLATE "C") FROM unnest($2::text[]) AS s)'
        f" AND {LIVE_GRANT}",
        org,
        [s.lower() for s in subjects],
    )
    return {str(r["namespace"]) for r in found}


def test_the_map_and_the_alias_read_list_the_same_live_grants(ch_client: Any) -> None:
    if pg.enabled():
        pytest.skip("a ClickHouse-only deployment's reads; the case below is the Postgres one")
    org = unique_org("fanout-map")
    _identity(ch_client, org)
    _insert(ch_client, "loom.namespace_grants", _grants(org))
    run(lambda: _same_live_grants(org, context._granted_namespaces))


async def test_under_postgres_the_map_and_the_head_read_list_the_same_live_grants(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("fanout-map-pg")
    async with own_database() as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        _identity(ch_client, org)
        grant_cache.clear()
        try:
            async with stores():
                await pg_grants.write(_grants(org))
                await _same_live_grants(org, _read_in_postgres)
        finally:
            grant_cache.clear()
