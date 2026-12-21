"""The attribution opt-out list's reads of the namespace registry: one namespace's stored
list, and the namespaces that hold one (`server.knowledge.app.attribution_optout`).
Under the Postgres authority both read the registry's head.

The governance worker's opt-out leg keeps, per listed namespace, the digest of the list
it last rewrote for and when: one `loom.code_index_state` row under STATE_KEY, under
either authority. Its one writer is the leg."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import NamedTuple

from server.core import pg, pg_registry
from server.core.datetimes import naive_utc_now_seconds
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.attribution_optout import COLUMN
from server.knowledge.domain.sources import json_object

STATE_TABLE = "loom.code_index_state"
STATE_KEY = "attribution_opt_out"
# not a setting: the listed namespaces one read of the backstop takes, in key order
LISTS_PAGE = 5000
_EMPTY = ("", "[]")


class Listed(NamedTuple):
    org: str
    namespace: str
    digest: str  # the sha256 of the stored text: a changed list reads a new one


async def read_list(org: str, namespace: str, *, ch: _CHClient | None = None) -> str | None:
    """The namespace's stored list as its column holds it; None for a name with no row."""
    if pg.enabled():
        row = await pg_registry.row(org, namespace, (COLUMN,))
    else:
        row = await (ch or _default_client()).query_one(
            f"SELECT {COLUMN} FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1",
            params={"org": org, "ns": namespace},
        )
    return None if row is None else str(row[COLUMN] or "")


async def namespaces_with_lists(
    *, after: tuple[str, str] = ("", ""), ch: _CHClient | None = None
) -> list[Listed]:
    """The namespaces after `after` (org, namespace) whose list is not empty, with each
    list's digest: the first LISTS_PAGE in key order."""
    org, namespace = after
    if pg.enabled():
        rows = await pg_registry.select(
            ("org", "namespace", COLUMN),
            f"{COLUMN} <> ALL($1::text[]) AND (org, namespace) > ($2, $3)",
            list(_EMPTY),
            org,
            namespace,
            order=("org", "namespace"),
            limit=LISTS_PAGE,
        )
        return [Listed(str(r["org"]), str(r["namespace"]), _digest(str(r[COLUMN]))) for r in rows]
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, lower(hex(SHA256({COLUMN}))) AS digest "
        f"FROM loom.namespaces FINAL WHERE {COLUMN} NOT IN {{empty:Array(String)}} "
        "AND (org, namespace) > ({org:String}, {ns:String}) "
        "ORDER BY org, namespace LIMIT {limit:UInt32}",
        params={"empty": list(_EMPTY), "org": org, "ns": namespace, "limit": LISTS_PAGE},
    )
    return [Listed(str(r["org"]), str(r["namespace"]), str(r["digest"])) for r in rows]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class LegState(NamedTuple):
    digest: str  # the list's digest the leg last ran the rewrite for
    ran_at: datetime  # aware UTC


async def read_leg_states(
    keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], LegState]:
    """{(org, namespace): the leg's state} of the namespaces among `keys` that have one,
    across orgs: one statement for each list of keys a parameter carries."""
    wanted = sorted({(org, ns, STATE_KEY) for org, ns in keys})
    if not wanted:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT org, namespace, detail FROM {STATE_TABLE} FINAL"
        " WHERE (org, namespace, state_key)"
        " IN {keys:Array(Tuple(String, String, String))} LIMIT {limit:UInt32}",
        {"keys": wanted, "limit": len(wanted)},
        "keys",
    )
    out: dict[tuple[str, str], LegState] = {}
    for r in rows:
        detail = json_object(str(r["detail"] or ""))
        try:
            ran_at = datetime.fromisoformat(str(detail.get("ran_at") or ""))
        except ValueError:
            continue  # unread: the leg runs the namespace again
        at = ran_at if ran_at.tzinfo else ran_at.replace(tzinfo=UTC)
        out[(str(r["org"]), str(r["namespace"]))] = LegState(str(detail.get("digest") or ""), at)
    return out


async def write_leg_state(
    org: str, namespace: str, *, digest: str, ran_at: datetime, ch: _CHClient | None = None
) -> None:
    """A new full version of the leg's state of the namespace."""
    detail = {"digest": digest, "ran_at": ran_at.astimezone(UTC).isoformat()}
    await (ch or _default_client()).insert(
        STATE_TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "state_key": STATE_KEY,
                "state_value": "",
                "detail": json.dumps(detail, sort_keys=True),
                "updated_at": naive_utc_now_seconds(),
            }
        ],
    )


__all__ = [
    "LISTS_PAGE",
    "LegState",
    "Listed",
    "STATE_KEY",
    "namespaces_with_lists",
    "read_leg_states",
    "read_list",
    "write_leg_state",
]
