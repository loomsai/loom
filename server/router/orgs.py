"""The org directory (docs/architecture/cells.md, "The org directory"): the platform's one
registry of orgs, a row per org beside its placement, written only by the router. The first
cell creates, reads, lists and updates rows for a platform admin; each cell reads the feed
of its own orgs, registers the orgs placed on it that have no row (backfill), posts back a
row a directory restore rewound (the carry) and posts `reconciled` once it has read its
feed to the end. The database writes the feed itself (router migration 006).

An org a create made carries an owner claim, stored only as a hash: the org's cell spends
it (`claimed`) before it makes the owner's account, and a platform admin's update reissues
it. A personal org (`create_personal`, origin `jit`) carries none: the owner row of the
email-to-org index (`server/router/identity.py`) and the identity provider's verified email
prove its owner.

Every write that names an org takes its name lock first (`directory.lock_names`). A row of
an org placed on a cell that has not posted `reconciled` for its current mutation
generation is not written (409 `DIRECTORY_RECONCILING`): the cell may be reloading after a
restore or a claim, and the reload compares versions.
"""

from __future__ import annotations

import base64
import secrets
from collections.abc import Callable
from datetime import datetime
from typing import Any

from server.core import org_names
from server.core.listed_names import quoted_name
from server.router import cell_choice, directory
from server.router.directory import ACTIVE, SUSPENDED

DELETING, DELETED = org_names.DELETING, org_names.DELETED

FEED_PAGE = 1000  # not a setting: entries per changes answer
BACKFILL_BATCH = 500  # not a setting: orgs registered per backfill call
LIST_MAX = 500  # not a setting: rows per org.list page
RECONCILE_RETRY_S = 5  # not a setting: a cell's sync worker reads every 2 s

_FIELDS = (
    "d.org, d.state, d.display_name, d.legacy_name, d.origin, d.version, d.created_at, "
    "d.updated_at, d.request_hash, d.owner_claim_sha256, d.owner_claim_expires_at, "
    "d.owner_claim_version, d.claimed_at, d.suspended_at, d.deleting_at, d.deleted_at, "
    "p.cell, c.host"
)
# A row answers the host of the cell its org is placed on, where the org's owner claims it
# and signs in.
_ROWS = (
    f"SELECT {_FIELDS} FROM loom_router.org_directory d JOIN loom_router.placements p USING (org) "
    "JOIN loom_router.cells c ON c.cell = p.cell"
)
_CELLS = f"SELECT {directory.CELL_COLUMNS}, reconciled_generation FROM loom_router.cells"
_CALLER = f"{_CELLS} WHERE cell = $1"
_TIMES = (
    "created_at",
    "updated_at",
    "owner_claim_expires_at",
    "claimed_at",
    "suspended_at",
    "deleting_at",
    "deleted_at",
)
# The owner claim's columns, as a row answers them: the hash in hex, the times in ISO 8601.
CLAIM = ("owner_claim_sha256", "owner_claim_expires_at", "owner_claim_version", "claimed_at")
# The fields a carry posts back beside its version, and the state, which a cell of the
# build before suspension does not post.
CARRIED = ("display_name", "legacy_name", "origin", *CLAIM)


class OrgRefused(directory.Refusal):
    """A refusal the route answers with `status` and `code`."""

    def __init__(
        self,
        reason: str,
        *,
        status: int,
        code: str = "",
        retry_after_s: int = 0,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.status, self.code, self.retry_after_s = status, code, retry_after_s
        self.extra = extra or {}


def _unauthorized() -> OrgRefused:
    return OrgRefused("the credential names no cell of this directory", status=401)


def _exists(name: str, why: str) -> OrgRefused:
    return OrgRefused(f"org {quoted_name(name)} exists: {why}", status=409, code="ORG_EXISTS")


def _retired(name: str) -> OrgRefused:
    return OrgRefused(
        f"org {quoted_name(name)} was deleted, and its name is retired",
        status=409,
        code="ORG_NAME_RETIRED",
    )


def _not_found(name: str) -> OrgRefused:
    return OrgRefused(
        f"the org directory has no org {quoted_name(name)}", status=404, code="ORG_NOT_FOUND"
    )


def answer(row: Any) -> dict[str, Any]:
    """A directory row as the routes answer it: times in ISO 8601, hashes in hex, and None
    for a column with no value. `host` is its cell's, answered only: no body posts it."""
    out = {
        k: row[k]
        for k in (
            "org",
            "state",
            "display_name",
            "legacy_name",
            "origin",
            "version",
            "owner_claim_version",
            "cell",
            "host",
        )
    }
    for k in _TIMES:
        out[k] = row[k].isoformat() if row[k] is not None else None
    for k in ("request_hash", "owner_claim_sha256"):
        out[k] = bytes(row[k]).hex() if row[k] is not None else None
    return out


def claim_values(row: dict[str, Any]) -> list[Any]:
    """The CLAIM columns of `row` as answered (hex, ISO 8601) in their stored types."""
    digest, expires, claim_version, claimed = (row[k] for k in CLAIM)
    return [
        bytes.fromhex(digest) if digest is not None else None,
        datetime.fromisoformat(expires) if expires is not None else None,
        claim_version,
        datetime.fromisoformat(claimed) if claimed is not None else None,
    ]


def _spent(name: str) -> OrgRefused:
    return OrgRefused(
        f"org {quoted_name(name)}'s owner claim is spent, expired or reissued",
        status=409,
        code="OWNER_CLAIM_SPENT",
    )


async def calling_cell(
    conn: Any, cell_name: str, presented: str, *, first: bool = False, lock: bool = False
) -> Any:
    """The calling cell's row, locked FOR UPDATE when `lock`, refused (401) unless
    `presented` is its credential, and (403) unless it is the first cell when `first`."""
    row = await conn.fetchrow(f"{_CALLER} FOR UPDATE" if lock else _CALLER, cell_name)
    if row is None or not directory.holds(
        presented, (row["credential_sha256"], row["credential_next_sha256"])
    ):
        raise _unauthorized()
    if first and not row["is_first"]:
        raise OrgRefused("only the first cell administers orgs", status=403)
    return row


def _reconciling(row: Any) -> OrgRefused | None:
    """The refusal of a write for an org on cell `row` until it posted `reconciled`."""
    if row["reconciled_generation"] == row["mutation_generation"]:
        return None
    return OrgRefused(
        f"cell {row['cell']!r} has not read the org directory to its end since its last "
        "control claim or directory restore",
        status=409,
        code="DIRECTORY_RECONCILING",
        retry_after_s=RECONCILE_RETRY_S,
    )


async def _audit(conn: Any, actor: str, action: str, detail: dict[str, Any]) -> None:
    await conn.execute(
        "INSERT INTO loom_router.audit (actor, action, detail) VALUES ($1, $2, $3)",
        actor,
        action,
        detail,
    )


async def create(
    cell_name: str,
    presented: str,
    *,
    name: str,
    display_name: str,
    origin: org_names.OrgOrigin,
    actor: str,
    refusal: Callable[[directory.Cell], str],
    nonce: str = "",
    claim: tuple[bytes, int] | None = None,
    any_cell: bool = False,
) -> dict[str, Any]:
    """Create org `name` through the first cell: its placement and its row, active, in one
    transaction under the name lock, the placement lock and the first cell's row lock, the
    order `directory.place` keeps. The same request (a sign-up's link `nonce` included)
    answers the row it made, at any age, on the cell it chose then; any other holder of the
    name answers 409 `ORG_EXISTS`. The org goes to the first cell, or with `any_cell` to
    the open cell with the most room (`_place_new`). `claim` is the owner claim's hash and
    its lifetime in seconds: the row stores it at claim version 1."""
    digest = org_names.request_hash(name, display_name, origin, nonce)
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [name])
        await directory.lock_placement(conn, name)
        caller = await calling_cell(conn, cell_name, presented, first=True, lock=True)
        existing = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name)
        if existing is not None:
            if existing["state"] in org_names.RETIRED:
                raise _retired(name)
            if existing["request_hash"] is not None and bytes(existing["request_hash"]) == digest:
                return answer(existing)
            raise _exists(name, "another request created it, or it was registered")
        if await conn.fetchval("SELECT 1 FROM loom_router.placements WHERE org = $1", name):
            raise _exists(name, "it is placed, and backfill registers it")
        if variant := await directory.case_variant(conn, name):
            raise _exists(name, f"another spelling of org {quoted_name(variant)}")
        if reason := org_names.chosen_refusal(
            name, await directory.reserved_names(conn), reserved_ok=origin == "admin"
        ):
            raise OrgRefused(reason, status=400, code="VALIDATION_FAILED")
        placed_on = await _place_new(conn, name, caller, refusal, any_cell=any_cell)
        claim_hash, claim_ttl_s = claim or (None, 0)
        await conn.execute(
            "INSERT INTO loom_router.org_directory (org, state, display_name, origin, "
            "request_hash, version, owner_claim_sha256, owner_claim_expires_at, "
            "owner_claim_version) VALUES ($1, $2, $3, $4, $5, 1, $6, "
            "CASE WHEN $6::bytea IS NULL THEN NULL ELSE now() + make_interval(secs => $7) END, "
            "CASE WHEN $6::bytea IS NULL THEN 0 ELSE 1 END)",
            name,
            ACTIVE,
            display_name,
            origin,
            digest,
            claim_hash,
            claim_ttl_s,
        )
        await _audit(conn, actor, "org_create", {"org": name, "cell": placed_on, "origin": origin})
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name))


# The first key of the per-email lock a personal org's create takes, keyed by the email's
# lookup key. Only that create takes it, and it takes it first, before the name locks.
_EMAIL_LOCK = 0x6C726F65  # "lroe"
PERSONAL_DISPLAY_NAME = "Personal"  # every personal org's: no part of the address is kept
PERSONAL_CANDIDATES = 3  # not a setting: names drawn per create; a 60-bit name rarely clashes


def personal_name() -> str:
    """A personal org's name: the prefix and 12 lowercase base32 characters (60 random
    bits), a DNS label."""
    return (
        org_names.PERSONAL_PREFIX + base64.b32encode(secrets.token_bytes(8)).decode()[:12].lower()
    )


async def create_personal(
    cell_name: str,
    presented: str,
    *,
    keys: list[bytes],
    write_key: tuple[int, bytes],
    refusal: Callable[[directory.Cell], str],
) -> dict[str, Any]:
    """The personal org of the email whose lookup keys are `keys` (`write_key`, the newest
    key's id and key, among them), for the first cell: the origin-`jit` org it owns already,
    or a new one with its verified owner row, in one transaction. The email's lock comes
    first, then the candidates' name locks in their key order, the chosen name's placement
    lock and the cells' rows, the order `create` keeps after its own name lock: two first
    sign-ins of one email make one org, and a retry after a lost answer finds it. A
    candidate any spelling of which is placed (a retired name included) is passed over;
    with none free the create answers 503 and writes nothing. The row answers `created`
    too."""
    async with directory.session() as conn, conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock($1, hashtext(encode($2::bytea, 'hex')))",
            _EMAIL_LOCK,
            write_key[1],
        )
        owned = await conn.fetchrow(
            f"{_ROWS} JOIN loom_router.identity_orgs i ON i.org = d.org "
            "WHERE i.email_key = ANY($1::bytea[]) AND i.role = 'owner' AND d.origin = 'jit' "
            "AND d.state <> 'deleted' ORDER BY d.created_at, d.org LIMIT 1",
            keys,
        )
        if owned is not None:
            return {**answer(owned), "created": False}
        candidates = [personal_name() for _ in range(PERSONAL_CANDIDATES)]
        await directory.lock_names(conn, candidates)
        name = None
        for candidate in candidates:
            taken = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM loom_router.placements "
                'WHERE lower(org) = lower($1::text COLLATE "C"))',
                candidate,
            )
            if not taken:
                name = candidate
                break
        if name is None:
            raise OrgRefused("every name drawn for a personal org is taken: try again", status=503)
        await directory.lock_placement(conn, name)
        caller = await calling_cell(conn, cell_name, presented, first=True, lock=True)
        placed_on = await _place_new(conn, name, caller, refusal, any_cell=True)
        await conn.execute(
            "INSERT INTO loom_router.org_directory (org, state, display_name, origin, version) "
            "VALUES ($1, $2, $3, 'jit', 1)",
            name,
            ACTIVE,
            PERSONAL_DISPLAY_NAME,
        )
        await conn.execute(
            "INSERT INTO loom_router.identity_orgs (email_key, key_id, org, role, verified) "
            "VALUES ($1, $2, $3, 'owner', true)",
            write_key[1],
            write_key[0],
            name,
        )
        await _audit(conn, "jit", "org_create", {"org": name, "cell": placed_on, "origin": "jit"})
        return {**answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name)), "created": True}


def _cell_full(reason: str) -> OrgRefused:
    return OrgRefused(reason, status=409, code="CELL_FULL")


async def _place_new(
    conn: Any, name: str, first: Any, refusal: Callable[[directory.Cell], str], *, any_cell: bool
) -> str:
    """Place new org `name` and answer its cell. The cells `cell_choice.eligible` admits
    that may take one more org (`directory.placement_reason`) and have read their feed to
    its end are ranked by room (`cell_choice.ranked`); the best one's row is locked, after
    the first cell's, which `first` holds, and `directory.place_one` judges it again as
    locked, and a refused cell gives way to the next. A refused cell's row stays locked
    until the create commits: creates serialize on the first cell's row and every other
    writer holds one cell row, so that makes no lock cycle, and a live place would refuse
    that cell too. With no cell left the create writes nothing and answers 409
    `DIRECTORY_RECONCILING` when some cell refused only for that, since that cell opens
    once it reconciles, or else `CELL_FULL`."""
    later = await conn.fetch(f"{_CELLS} WHERE NOT is_first ORDER BY cell") if any_cell else []
    refused: dict[str, OrgRefused] = {}
    open_cells = []
    for row in cell_choice.eligible(first, later, any_cell=any_cell):
        reason = directory.placement_reason(directory.cell_of(row), refusal)
        why = _cell_full(reason) if reason else _reconciling(row)
        if why:
            refused[row["cell"]] = why
        else:
            open_cells.append(row)
    for cell_name in cell_choice.ranked(open_cells):
        locked = first
        if cell_name != first["cell"]:
            locked = await conn.fetchrow(f"{_CALLER} FOR UPDATE", cell_name)
        if why := _reconciling(locked):
            refused[cell_name] = why
            continue
        try:
            await directory.place_one(conn, name, cell_name, directory.cell_of(locked), refusal)
        except directory.PlacementRefused as e:
            refused[cell_name] = _cell_full(e.reason)
            continue
        return cell_name
    for why in refused.values():
        if why.code == "DIRECTORY_RECONCILING":
            raise why
    raise _cell_full("; ".join(why.reason for why in refused.values()))


async def get(cell_name: str, presented: str, name: str) -> dict[str, Any]:
    """Org `name`'s row, for the first cell, or for the cell it is placed on, which serves
    `remove_org_admin` for it. Another cell reads an org placed elsewhere as missing."""
    async with directory.session() as conn:
        caller = await calling_cell(conn, cell_name, presented)
        row = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name)
    if row is None or (not caller["is_first"] and row["cell"] != cell_name):
        raise _not_found(name)
    return answer(row)


async def list_orgs(
    cell_name: str,
    presented: str,
    *,
    after: str,
    limit: int,
    state: str | None,
    cell: str | None,
    origin: str | None,
    unclaimed_before: datetime | None = None,
) -> list[dict[str, Any]]:
    """Rows after org `after`, in name order, matching every filter given;
    `unclaimed_before` keeps the orgs a create made whose owner claim expired unredeemed
    before it."""
    async with directory.session() as conn:
        await calling_cell(conn, cell_name, presented, first=True)
        rows = await conn.fetch(
            f"{_ROWS} WHERE d.org > $1 AND ($2::text IS NULL OR d.state = $2) "
            "AND ($3::text IS NULL OR p.cell = $3) AND ($4::text IS NULL OR d.origin = $4) "
            "AND ($6::timestamptz IS NULL OR (d.origin IN ('admin', 'self_service') "
            "AND d.claimed_at IS NULL AND d.owner_claim_expires_at < $6)) "
            "ORDER BY d.org LIMIT $5",
            after,
            state,
            cell,
            origin,
            min(limit, LIST_MAX),
            unclaimed_before,
        )
    return [answer(r) for r in rows]


async def update(
    cell_name: str,
    presented: str,
    *,
    name: str,
    version: int,
    actor: str,
    display_name: str | None = None,
    claim: tuple[bytes, int, int] | None = None,
    state: org_names.OrgState | None = None,
) -> dict[str, Any]:
    """Change org `name`'s row if it is at `version` (else 409 `PRECONDITION_FAILED`): its
    display name; with `claim` (hash, claim version, lifetime in seconds) a reissued owner
    claim, which must be the next claim version and leaves the org unclaimed, so its redeem
    adds an org admin; with `state` a suspension or a reactivation, which sets or clears
    `suspended_at` (a repeated suspension keeps the first time). Only an active or
    suspended org changes. The row at the next version."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [name])
        await calling_cell(conn, cell_name, presented, first=True)
        row = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1 FOR UPDATE OF d", name)
        if row is None:
            raise _not_found(name)
        if row["version"] != version:
            raise OrgRefused(
                f"org {quoted_name(name)} is at version {row['version']}, not {version}: "
                "read it again",
                status=409,
                code="PRECONDITION_FAILED",
            )
        if row["state"] not in (ACTIVE, SUSPENDED):
            raise OrgRefused(
                f"org {quoted_name(name)} is {row['state']}: "
                "only an active or suspended org changes",
                status=409,
                code="PRECONDITION_FAILED",
                extra={"reason": "state"},
            )
        if claim is not None and claim[1] != row["owner_claim_version"] + 1:
            raise OrgRefused(
                f"org {quoted_name(name)} is at claim version {row['owner_claim_version']}, "
                f"so a reissue is claim version {row['owner_claim_version'] + 1}, not {claim[1]}",
                status=409,
                code="PRECONDITION_FAILED",
            )
        if refused := _reconciling(await conn.fetchrow(_CALLER, row["cell"])):
            raise refused
        if display_name is not None:
            await conn.execute(
                "UPDATE loom_router.org_directory SET display_name = $2 WHERE org = $1",
                name,
                display_name,
            )
        if claim is not None:
            await conn.execute(
                "UPDATE loom_router.org_directory SET owner_claim_sha256 = $2, "
                "owner_claim_expires_at = now() + make_interval(secs => $4), "
                "owner_claim_version = $3, claimed_at = NULL WHERE org = $1",
                name,
                *claim,
            )
        if state is not None:
            await conn.execute(
                "UPDATE loom_router.org_directory SET state = $2, suspended_at = CASE "
                "WHEN $2 = 'suspended' THEN coalesce(suspended_at, now()) END WHERE org = $1",
                name,
                state,
            )
        await conn.execute(
            "UPDATE loom_router.org_directory SET version = version + 1, updated_at = now() "
            "WHERE org = $1",
            name,
        )
        detail = {"org": name, "version": version + 1, "reissued": claim is not None}
        if state is not None:
            detail["state"] = state
        await _audit(conn, actor, "org_update", detail)
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name))


async def delete(
    cell_name: str,
    presented: str,
    *,
    name: str,
    actor: str,
    grace_s: int,
    immediate: bool,
    reason: str,
) -> dict[str, Any]:
    """Move org `name` from `suspended` to `deleting` for the first cell, in one transaction
    under the name lock and the row's lock, with an `org_delete` audit row carrying
    `reason`. An org already deleting or deleted answers its row, so a resend changes
    nothing; any other state answers 409 `ORG_NOT_SUSPENDED`, and an org suspended less
    than `grace_s` ago 409 `ORG_DELETE_GRACE` unless `immediate`. Nothing undoes it: the
    org's cell erases its rows and posts `deleted`."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [name])
        await calling_cell(conn, cell_name, presented, first=True)
        row = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1 FOR UPDATE OF d", name)
        if row is None:
            raise _not_found(name)
        if row["state"] in org_names.RETIRED:
            return answer(row)
        if row["state"] != SUSPENDED:
            raise OrgRefused(
                f"org {quoted_name(name)} is {row['state']}: "
                "suspend it with org.update before deleting it",
                status=409,
                code="ORG_NOT_SUSPENDED",
            )
        deletable_at = await conn.fetchval(
            "SELECT suspended_at + make_interval(secs => $2) FROM loom_router.org_directory "
            "WHERE org = $1 AND suspended_at + make_interval(secs => $2) > now()",
            name,
            grace_s,
        )
        if deletable_at is not None and not immediate:
            raise OrgRefused(
                f"org {quoted_name(name)} was suspended less than its grace ago: delete it after "
                f"{deletable_at.isoformat()}, or now with immediate and a reason",
                status=409,
                code="ORG_DELETE_GRACE",
                extra={"deletable_at": deletable_at.isoformat()},
            )
        if refused := _reconciling(await conn.fetchrow(_CALLER, row["cell"])):
            raise refused
        await conn.execute(
            "UPDATE loom_router.org_directory SET state = $2, deleting_at = now(), "
            "version = version + 1, updated_at = now() WHERE org = $1",
            name,
            DELETING,
        )
        detail = {"org": name, "immediate": immediate, "reason": reason}
        await _audit(conn, actor, "org_delete", detail)
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name))


async def deleted(cell_name: str, presented: str, name: str) -> dict[str, Any]:
    """The calling cell's post that it erased org `name`, placed on it: in one transaction
    under the name lock and the cell row's lock, a `deleting` row becomes `deleted`, loses
    its display name, request hash and owner claim, frees its slot of the cell's placement
    limit (`placed`) and loses its rows of the email-to-org index and its verified mail
    domains, with an `org_deleted` audit row. A row already deleted answers as it is and
    changes no count, so a resend or a re-run's post is harmless; any other state answers
    409 `PRECONDITION_FAILED`. The placement stays, so the name is retired."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [name])
        await calling_cell(conn, cell_name, presented, lock=True)
        row = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1 FOR UPDATE OF d", name)
        if row is None or row["cell"] != cell_name:
            raise _not_found(name)
        if row["state"] == DELETED:
            return answer(row)
        if row["state"] != DELETING:
            raise OrgRefused(
                f"org {quoted_name(name)} is {row['state']}, not deleting",
                status=409,
                code="PRECONDITION_FAILED",
            )
        await conn.execute(
            "UPDATE loom_router.org_directory SET state = $2, deleted_at = now(), "
            "display_name = '', request_hash = NULL, owner_claim_sha256 = NULL, "
            "owner_claim_expires_at = NULL, version = version + 1, updated_at = now() "
            "WHERE org = $1",
            name,
            DELETED,
        )
        await conn.execute(
            "UPDATE loom_router.cells SET placed = placed - 1 WHERE cell = $1", cell_name
        )
        # Nothing of the org's people stays in the email-to-org index, and its domains are
        # free for another org to verify.
        await conn.execute("DELETE FROM loom_router.identity_orgs WHERE org = $1", name)
        await conn.execute("DELETE FROM loom_router.org_domains WHERE org = $1", name)
        await _audit(conn, f"cell:{cell_name}", "org_deleted", {"org": name})
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name))


async def claimed(
    cell_name: str, presented: str, *, name: str, claim_version: int, claim_hash: bytes
) -> dict[str, Any]:
    """Spend org `name`'s owner claim for the cell it is placed on, before that cell makes
    the owner's account: only while it is unclaimed, unexpired and still the claim at
    `claim_version` with `claim_hash` (else 409 `OWNER_CLAIM_SPENT`, writing nothing). The
    row, claimed, with no claim left, at the next version."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [name])
        await calling_cell(conn, cell_name, presented)
        row = await conn.fetchrow(f"{_ROWS} WHERE d.org = $1 FOR UPDATE OF d", name)
        if row is None or row["cell"] != cell_name:
            raise _not_found(name)
        if refused := _reconciling(await conn.fetchrow(_CALLER, cell_name)):
            raise refused
        spent = await conn.fetchval(
            "UPDATE loom_router.org_directory SET claimed_at = now(), owner_claim_sha256 = NULL, "
            "owner_claim_expires_at = NULL, version = version + 1, updated_at = now() "
            "WHERE org = $1 AND claimed_at IS NULL AND owner_claim_version = $2 "
            "AND owner_claim_sha256 = $3 AND owner_claim_expires_at > now() RETURNING org",
            name,
            claim_version,
            claim_hash,
        )
        if spent is None:
            raise _spent(name)
        await _audit(conn, f"cell:{cell_name}", "org_claimed", {"org": name})
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", name))


async def changes(cell_name: str, presented: str, after: int) -> dict[str, Any]:
    """The feed of the calling cell's orgs past seq `after`, in seq order, each with its
    directory row (None for a placement with none); the cell's mutation generation, read
    first: a cell whose stored generation differs reads again from seq 0; and `cursor`,
    the seq to ask after next."""
    async with directory.session() as conn:
        caller = await calling_cell(conn, cell_name, presented)
        # The feed is in commit order, so every entry at or below the highest seq read now
        # has committed, and a short page holds every entry of the cell's orgs up to it.
        top = await conn.fetchval("SELECT coalesce(max(seq), 0) FROM loom_router.org_feed")
        rows = await conn.fetch(
            f"SELECT f.org AS fed, f.seq, {_FIELDS} FROM loom_router.org_feed f "
            "JOIN loom_router.placements p ON p.org = f.org AND p.cell = $1 "
            "JOIN loom_router.cells c ON c.cell = p.cell "
            "LEFT JOIN loom_router.org_directory d ON d.org = f.org "
            "WHERE f.seq > $2 AND f.seq <= $4 ORDER BY f.seq LIMIT $3",
            cell_name,
            after,
            FEED_PAGE,
            top,
        )
    more = len(rows) == FEED_PAGE
    return {
        "generation": str(caller["mutation_generation"]),
        "reconciled": caller["reconciled_generation"] == caller["mutation_generation"],
        "changes": [
            {"org": r["fed"], "seq": r["seq"], "row": answer(r) if r["org"] else None} for r in rows
        ],
        "more": more,
        "cursor": rows[-1]["seq"] if more else max(top, after),
    }


async def backfill(cell_name: str, presented: str) -> dict[str, Any]:
    """Register up to BACKFILL_BATCH orgs placed on the calling cell with no row (origin
    `backfill`); `more` says whether to call again, and `seq` is the feed's last seq of
    the cell's orgs once the batch committed, which the cell's sync worker must reach
    before every registered org has its loom.orgs row."""
    async with directory.session() as conn:
        async with conn.transaction():
            found = await conn.fetch(
                "SELECT p.org FROM loom_router.placements p WHERE p.cell = $1 AND NOT EXISTS "
                "(SELECT 1 FROM loom_router.org_directory d WHERE d.org = p.org) "
                "ORDER BY p.org LIMIT $2",
                cell_name,
                BACKFILL_BATCH,
            )
            orgs = [str(r["org"]) for r in found]
            # Name locks before the cell row's, the order every other writer takes.
            await directory.lock_names(conn, orgs)
            caller = await calling_cell(conn, cell_name, presented)
            if refused := _reconciling(caller):
                raise refused
            written = await directory.register_orgs(conn, cell_name, orgs, "backfill")
            # A call that registers nothing writes no audit row: the org_backfill worker
            # calls every minute until the cell is backfilled, with the registry off forever.
            if written:
                await _audit(
                    conn,
                    f"cell:{cell_name}",
                    "org_backfill",
                    {"cell": cell_name, "registered": len(written)},
                )
        # After the commit, which wrote the feed entries.
        seq = await conn.fetchval(
            "SELECT coalesce(max(f.seq), 0) FROM loom_router.org_feed f "
            "JOIN loom_router.placements p ON p.org = f.org WHERE p.cell = $1",
            cell_name,
        )
    return {"registered": len(written), "more": len(orgs) == BACKFILL_BATCH, "seq": int(seq)}


async def reconciled(cell_name: str, presented: str, generation: str) -> bool:
    """Record that the calling cell read its feed to the end under `generation`; False
    when that is no longer its mutation generation (a claim since: read again)."""
    async with directory.session() as conn, conn.transaction():
        caller = await calling_cell(conn, cell_name, presented)
        if str(caller["mutation_generation"]) != generation:
            return False
        if caller["reconciled_generation"] == caller["mutation_generation"]:
            return True
        # The generation the cell read under, and only while it is still the cell's: a
        # claim committed since the read above is never recorded as read.
        written = await conn.fetchval(
            "UPDATE loom_router.cells SET reconciled_generation = mutation_generation "
            "WHERE cell = $1 AND mutation_generation = $2::uuid RETURNING cell",
            cell_name,
            generation,
        )
        if written is None:
            return False
        await _audit(conn, f"cell:{cell_name}", "org_reconciled", {"cell": cell_name})
    return True


async def carry(cell_name: str, presented: str, org: str, row: dict[str, Any]) -> dict[str, Any]:
    """Write back the calling cell's copy of `org`'s row, which a directory restore rewound:
    only for an org placed on the cell, and only when the copy's version is above the
    directory's; it lands one version above the copy's. A redeem the directory recorded
    stays (claimed_at) unless the copy holds a later claim version, a reissue. A copy with
    no claim columns (a cell of the build before owner claims) keeps the directory's claim
    version and drops its live claim: the restore may have rewound a redeem, and a platform
    admin reissues. A copy with a state carries a suspension, a reactivation or a deletion
    the restore rewound; one with none keeps the directory's state, and a deleting or
    deleted row takes no state but a later one. A carried deletion that ended frees the
    slot again, as the deleted post did before the restore."""
    async with directory.session() as conn, conn.transaction():
        await directory.lock_names(conn, [org])
        await calling_cell(conn, cell_name, presented)
        placed = await conn.fetchval("SELECT cell FROM loom_router.placements WHERE org = $1", org)
        if placed != cell_name:
            raise OrgRefused(
                f"org {quoted_name(org)} is not placed on cell {cell_name!r} in this directory",
                status=409,
                code="ORG_NOT_PLACED",
            )
        held = await conn.fetchrow(
            "SELECT version, state FROM loom_router.org_directory WHERE org = $1 FOR UPDATE", org
        )
        if held is not None and held["version"] >= row["version"]:
            raise OrgRefused(
                f"org {quoted_name(org)} is at version {held['version']} in the directory: "
                "nothing to carry",
                status=409,
                code="PRECONDITION_FAILED",
            )
        prior = None if held is None else held["state"]
        # A copy with no claim columns posts no claim version: the directory's claim
        # version and claimed_at stay, and its hash and expiry are dropped.
        claim = claim_values(row) if "owner_claim_version" in row else [None] * 4
        state = row.get("state")
        if prior in org_names.RETIRED and not (prior == DELETING and state == DELETED):
            state = None  # a retired row never comes back, and keeps its times
        await conn.execute(
            "INSERT INTO loom_router.org_directory AS d (org, state, display_name, legacy_name, "
            "origin, version, owner_claim_sha256, owner_claim_expires_at, owner_claim_version, "
            "claimed_at, suspended_at, deleting_at, deleted_at) VALUES ($1, "
            "coalesce($11::text, $2), $3, $4, $5, $6, $7, $8, coalesce($9::integer, 0), $10, "
            "CASE WHEN $11 <> 'active' THEN now() END, "
            "CASE WHEN $11 IN ('deleting', 'deleted') THEN now() END, "
            "CASE WHEN $11 = 'deleted' THEN now() END) "
            "ON CONFLICT (org) DO UPDATE SET state = coalesce($11, d.state), "
            "suspended_at = CASE WHEN $11 IS NULL THEN d.suspended_at "
            "WHEN $11 <> 'active' THEN coalesce(d.suspended_at, now()) END, "
            "deleting_at = CASE WHEN $11 IN ('deleting', 'deleted') "
            "THEN coalesce(d.deleting_at, now()) ELSE d.deleting_at END, "
            "deleted_at = CASE WHEN $11 = 'deleted' THEN now() ELSE d.deleted_at END, "
            "display_name = excluded.display_name, "
            "legacy_name = excluded.legacy_name, origin = excluded.origin, "
            "version = excluded.version, updated_at = now(), "
            "owner_claim_sha256 = excluded.owner_claim_sha256, "
            "owner_claim_expires_at = excluded.owner_claim_expires_at, "
            "owner_claim_version = coalesce($9::integer, d.owner_claim_version), "
            "claimed_at = CASE WHEN $9::integer > d.owner_claim_version "
            "THEN excluded.claimed_at ELSE coalesce(excluded.claimed_at, d.claimed_at) END",
            org,
            ACTIVE,
            *(row[k] for k in ("display_name", "legacy_name", "origin")),
            row["version"] + 1,
            *claim,
            state,
        )
        if state == DELETED:
            await conn.execute(
                "UPDATE loom_router.org_directory SET display_name = '', request_hash = NULL, "
                "owner_claim_sha256 = NULL, owner_claim_expires_at = NULL WHERE org = $1",
                org,
            )
            await conn.execute(
                "UPDATE loom_router.cells SET placed = placed - 1 WHERE cell = $1", cell_name
            )
        await _audit(
            conn,
            f"cell:{cell_name}",
            "org_carry",
            {"org": org, "cell": cell_name, **({"state": state} if state else {})},
        )
        return answer(await conn.fetchrow(f"{_ROWS} WHERE d.org = $1", org))
