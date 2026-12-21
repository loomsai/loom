"""admin.users handler — org-wide membership rollup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from server.auth import alias_rows
from server.auth.context import current_auth, restricted_namespaces_hidden_from
from server.auth.login import platform_roles
from server.auth.personal_namespace import PROVISIONED_NAMESPACE_PREFIX
from server.core import org_admins, pg, pg_grants, pg_mirrors
from server.core.ch import CHClient, get_client
from server.core.ch_params import none_of
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.principals import EVERYONE, PRINCIPAL_PREFIXES, SERVICE_ACCOUNT
from server.identity.api.models_admin_users import (
    AdminUsersInput,
    AdminUsersOutput,
    UserNamespaceGrant,
    UserSummary,
)
from server.identity.api.models_aliases import PersonAlias
from server.identity.app import person_aliases
from server.identity.app.restricted_access import note_restricted_access
from server.memory.domain import trust
from server.observability import degradations

# A namespace row that shows its owner is a person: a contact email or a password on it,
# or the namespace Loom provisions for a person's token (`personal-…`), which a service
# account's never gets. A person granted before their first call has no such row, so no
# row is no evidence either way.
_PERSON_ROW = (
    "(contact_email != '' OR password_hash != '' OR startsWith(namespace, {personal:String}))"
)
# The listing without service accounts leaves out, by form, the subjects that are no
# person's account: the service accounts Loom makes (`sa:…`) and the grant principals of
# collections (`user:`, `group:`, `agent:`, `everyone`). The form is the one evidence a
# statement can filter on, so every other subject lists, a custom subject `loom mint-token`
# gave a service-account token (`ci-bot`) too. The forms are Loom's constants.
_LEFT_OUT_FORMS = (SERVICE_ACCOUNT, *PRINCIPAL_PREFIXES)
_LISTED_BY_DEFAULT = f" AND subject != '{EVERYONE}'" + "".join(
    f" AND NOT startsWith(subject, '{form}')" for form in _LEFT_OUT_FORMS
)


def _memberships(where: str, where_owner: str) -> str:
    """Every (subject, namespace, role) the org knows about, from two sources: the
    grants table does not always carry the owner (owners get implicit admin via the
    namespace row). `where` narrows the grants, `where_owner` the owners; both carry
    `_narrow_and_note`'s fragment, so neither half holds a row of a restricted
    namespace the caller may not read."""
    return f"""
        SELECT subject, namespace, toString(role) AS role, granted_at, pending_role,
               0 AS is_owner
        FROM loom.namespace_grants FINAL
        WHERE org = {{org:String}} AND revoked_at IS NULL{where}

        UNION ALL

        SELECT owner_email AS subject, namespace, 'admin' AS role,
               created_at AS granted_at, '' AS pending_role, 1 AS is_owner
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}} AND active = 1 AND owner_email != ''{where_owner}
    """


async def _narrow_and_note(
    input: AdminUsersInput,
) -> tuple[str, dict[str, Any], list[str]] | None:
    """Narrows the listing and writes the op's one row. It answers the WHERE fragment
    both halves of `_memberships` take, with its parameters, and the namespaces it hides,
    which `_pg_page` binds as one array: the fragment leaves out the restricted namespaces
    the caller may not read and, with a namespace named, every other one. A call that
    names a restricted namespace the caller may read writes its
    `namespace.restricted_access` audit row here, before the read. None when the
    restricted set cannot be read, noted as `identity: restricted_unread`.

    Naming a restricted namespace the caller may not read matches no row, as a name the
    org does not hold: a refusal would tell a token whose claim does not cover the name
    that it exists.
    """
    hidden = await restricted_namespaces_hidden_from(input.org)
    if hidden == ["*"]:
        # The answer lists no user; the note tells it from an org that has none.
        degradations.partial("identity", "restricted_unread")
        return None
    # Always bound, empty included, so every caller whose list fits one parameter sends
    # one statement text.
    not_hidden, bound = none_of("namespace", hidden, "ns_hidden")
    where = f" AND {not_hidden}"
    params: dict[str, Any] = dict(bound)
    if input.namespace:
        where += " AND namespace = {ns:String}"
        params["ns"] = input.namespace
        if input.namespace not in hidden:
            await note_restricted_access(
                current_auth(),
                op="admin.users",
                org=input.org,
                namespace=input.namespace,
                transport="op",
            )
    return where, params, hidden


def _pg_memberships(where: str) -> str:
    """`_memberships` on the Postgres heads, both legs narrowed by `where`."""
    return f"""
        SELECT subject, namespace, role, granted_at, pending_role, 0 AS is_owner
        FROM loom.namespace_grants
        WHERE org = $1 AND revoked_at IS NULL{where}
        UNION ALL
        SELECT owner_email COLLATE "C" AS subject, namespace, 'admin' AS role,
               created_at AS granted_at, '' AS pending_role, 1 AS is_owner
        FROM loom.namespaces
        WHERE org = $1 AND active AND owner_email <> ''{where.replace("subject", "owner_email")}
    """


# `_LISTED_BY_DEFAULT` on the Postgres head.
_PG_LISTED_BY_DEFAULT = f" AND subject <> '{EVERYONE}'" + "".join(
    f" AND NOT starts_with(subject, '{form}')" for form in _LEFT_OUT_FORMS
)


async def _pg_page(
    input: AdminUsersInput, after: str, hidden: list[str]
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """The page's subjects (one more than the limit), the total, and the page's rows, with
    the `hidden` namespaces left out as `_narrow_and_note`'s fragment leaves them out."""
    where = " AND namespace <> ALL($2::text[]) AND ($3 = '' OR namespace = $3)"
    everyone = _pg_memberships(where)
    humans = "" if input.include_service_accounts else _PG_LISTED_BY_DEFAULT
    narrowed = (input.org, hidden, input.namespace or "")
    picked = await pg.fetch_rows(
        f"SELECT DISTINCT subject FROM ({everyone}) AS m WHERE subject > $4{humans}"
        " ORDER BY subject LIMIT $5",
        *narrowed,
        after,
        input.limit + 1,
    )
    counted = await pg.fetch_rows(
        f"SELECT count(DISTINCT subject) AS n FROM ({everyone}) AS m WHERE true{humans}",
        *narrowed,
    )
    page = [str(r["subject"]) for r in picked[: input.limit]]
    rows: list[dict[str, Any]] = []
    if page:
        rows = await pg.fetch_rows(
            _pg_memberships(where + " AND subject = ANY($4::text[])"), *narrowed, page
        )
    return picked, int(counted[0]["n"]) if counted else 0, rows


async def _clickhouse_page(
    ch: CHClient, input: AdminUsersInput, after: str, ns_filter: str, ns_params: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """`_pg_page` on ClickHouse, narrowed by `_narrow_and_note`'s fragment."""
    params: dict[str, Any] = {
        "org": input.org,
        "after": after,
        "lim": input.limit + 1,
        **ns_params,
    }
    everyone = _memberships(ns_filter, ns_filter)
    humans = "" if input.include_service_accounts else _LISTED_BY_DEFAULT

    with pg_mirrors.reading(pg_mirrors.orgs([input.org])):
        picked = await ch.query_all(
            f"""
            SELECT DISTINCT subject FROM ({everyone})
            WHERE subject > {{after:String}} {humans}
            ORDER BY subject
            LIMIT {{lim:UInt32}}
            """,
            params=params,
        )
        counted = await ch.query_all(
            f"SELECT uniqExact(subject) AS n FROM ({everyone}) WHERE 1 {humans}", params=params
        )
        page = [str(r["subject"]) for r in picked[: input.limit]]
        rows: list[dict[str, Any]] = []
        if page:
            rows = await ch.query_all(
                _memberships(
                    ns_filter + " AND subject IN {page:Array(String)}",
                    ns_filter + " AND owner_email IN {page:Array(String)}",
                ),
                params={**params, "page": page},
            )
    return picked, int(counted[0]["n"]) if counted else 0, rows


async def _contacts(ch: CHClient, org: str, subjects: list[str]) -> list[dict[str, Any]]:
    """Each subject's contact email, verified email, password presence and whether it is a
    person by its namespace rows (`_PERSON_ROW`). Under Postgres from the registry's and the
    links' heads."""
    if pg.enabled():
        return await pg.fetch_rows(
            """
            SELECT n.owner_email AS subject,
                   min(n.contact_email) FILTER (WHERE n.contact_email <> '') AS contact,
                   bool_or(n.password_hash <> '') AS has_pw,
                   min(n.contact_email) FILTER (WHERE n.contact_email <> '' AND {verified})
                       AS verified_email,
                   bool_or(n.contact_email <> '' OR n.password_hash <> ''
                           OR starts_with(n.namespace, $3)) AS person
            FROM loom.namespaces AS n
            WHERE n.org = $1 AND n.owner_email = ANY($2::text[])
            GROUP BY n.owner_email
            """.replace("{verified}", pg_grants.VERIFIED_EMAIL),
            org,
            pg.storable(subjects),
            PROVISIONED_NAMESPACE_PREFIX,
        )
    return await ch.query_all(
        """
        SELECT owner_email AS subject,
               -- An owner's other rows (a personal namespace) name no email.
               anyIf(contact_email, contact_email != '') AS contact,
               max(password_hash != '') AS has_pw,
               anyIf(contact_email, contact_email != '' AND {verified}) AS verified_email,
               max({person}) AS person
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND owner_email IN {subjects:Array(String)}
        GROUP BY owner_email
        """.replace("{verified}", VERIFIED_EMAIL_SQL).replace("{person}", _PERSON_ROW),
        params={"org": org, "subjects": subjects, "personal": PROVISIONED_NAMESPACE_PREFIX},
    )


async def _last_active(ch: Any, org: str, subjects: list[str]) -> tuple[dict[str, Any], set[str]]:
    """Each subject's last audit event, from audit_log.actor (the JWT principal), not
    agent_events.user_id (the end user the agent acts for, not the subject). An event
    records the bare subject or, as a memory write does, its `human:` or `process:` actor.
    Also the subjects with a `human:` row: a person's token made it."""
    actors = [
        *subjects,
        *(trust.actor_for(s, is_service_account=sa) for s in subjects for sa in (False, True)),
    ]
    rows = await ch.query_all(
        """
        SELECT actor, max(ts) AS last_active
        FROM loom.audit_log
        WHERE org = {org:String} AND actor IN {actors:Array(String)}
        GROUP BY actor
        """,
        params={"org": org, "actors": actors},
    )
    known = set(subjects)
    last: dict[str, Any] = {}
    people: set[str] = set()
    for r in rows:
        actor = str(r["actor"])
        subj = actor if actor in known else trust.subject_of(actor)
        if subj and (subj not in last or r["last_active"] > last[subj]):
            last[subj] = r["last_active"]
        if subj and actor.startswith(trust.HUMAN_PREFIX):
            people.add(subj)
    return last, people


def _is_service_account(subject: str, person: bool) -> bool | None:
    """True for a subject of the service-account form, False for one with evidence of a
    person, None without evidence either way."""
    if subject.startswith(SERVICE_ACCOUNT):
        return True
    return False if person else None


async def handle_admin_users(input: AdminUsersInput) -> AdminUsersOutput:
    """Aggregate subjects from namespace_grants + namespaces.owner_email,
    join in last-active from the audit log, mark configured platform
    admins and the org's org admins. ORG_ADMIN at the wire surface; the
    deployment's platform-admin list (operator identities across every org)
    goes only to a platform admin.

    Pages in subject order: a page reads only its own subjects' rows, and
    `next_cursor` resumes after the last one.

    No grant, pending request or owner row of a restricted namespace the caller may not
    read is listed or counted, and a call that names one is answered as a call that
    names a namespace with no members. With the restricted set unread, no user is listed
    and `degraded` names `identity: restricted_unread`.
    """
    from server.settings import settings as _settings

    ch = get_client()
    platform_admins = sorted(_settings.platform_admins_set) if _sees_platform_admins() else []
    scope = ("admin.users", input.org, input.namespace or "", str(input.include_service_accounts))
    after = decode_bound_key(input.cursor, scope) if input.cursor else ""
    narrowed = await _narrow_and_note(input)
    if narrowed is None:
        # not a setting: `total` counts the users listed, none with the restricted set unread
        return AdminUsersOutput(users=[], total=0, platform_admins_configured=platform_admins)
    ns_filter, ns_params, hidden = narrowed
    if pg.enabled():
        picked, total, rows = await _pg_page(input, after, hidden)
    else:
        picked, total, rows = await _clickhouse_page(ch, input, after, ns_filter, ns_params)
    page = [str(r["subject"]) for r in picked[: input.limit]]

    # Group by subject, dedup (subject, namespace) — owner row beats
    # grant row when both exist.
    by_subject: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        subj = str(r["subject"])
        ns = str(r["namespace"])
        existing = by_subject.setdefault(subj, {})
        prev = existing.get(ns)
        if prev is None or (r["is_owner"] and not prev["is_owner"]):
            existing[ns] = r

    subjects = list(by_subject.keys())
    last_active_map, people = (
        await _last_active(ch, input.org, subjects) if subjects else ({}, set())
    )

    # Contact emails, password presence and the namespace rows that show a person.
    contact_map: dict[str, dict[str, Any]] = {}
    if subjects:
        contact_rows = await _contacts(ch, input.org, subjects)
        contact_map = {
            str(r["subject"]): {
                "contact_email": str(r.get("contact") or ""),
                "has_pw": bool(r.get("has_pw") or False),
                "verified_email": str(r.get("verified_email") or ""),
                "person": bool(r.get("person") or False),
            }
            for r in contact_rows
        }

    kept = org_admins.kept()
    org_admin_subjects = await org_admins.admins(input.org) if subjects and kept else set()
    aliases_of: dict[str, list[PersonAlias]] = {}
    for row in await alias_rows.own(input.org, subjects, ch=ch):
        aliases_of.setdefault(row.person.lower(), []).append(person_aliases.entry(row))
    users: list[UserSummary] = []
    for subj in sorted(by_subject.keys()):
        grants = by_subject[subj]
        info = contact_map.get(subj, {})
        contact = str(info.get("contact_email", ""))
        # The rule an SSO sign-in applies (`platform_roles`): a handle entry matches the
        # subject, an email entry a verified address only. A password sign-in carries no
        # verified email, so a linked account listed by email is admin over SSO only.
        verified = str(info.get("verified_email", ""))
        is_admin = platform_roles(subj, verified_email=verified) == ["platform_admin"]
        users.append(
            UserSummary(
                subject=subj,
                contact_email=contact,
                grants=[
                    UserNamespaceGrant(
                        namespace=g["namespace"],
                        role=str(g["role"]),
                        is_owner=bool(g["is_owner"]),
                        granted_at=g.get("granted_at"),
                        pending_role=(str(g["pending_role"]) or None)
                        if g.get("pending_role")
                        else None,
                    )
                    for g in sorted(grants.values(), key=lambda x: x["namespace"])
                ],
                is_platform_admin=is_admin,
                is_org_admin=subj in org_admin_subjects if kept else None,
                last_active=last_active_map.get(subj),
                has_password_auth=bool(info.get("has_pw")),
                is_service_account=_is_service_account(
                    subj, bool(info.get("person")) or subj in people
                ),
                aliases=aliases_of.get(subj.lower(), []),
            )
        )
    # Counts over the page, matching what's rendered.
    pending_count = sum(1 for u in users for g in u.grants if g.pending_role)
    seven_days = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=7)
    active_count = sum(
        1 for u in users if u.last_active and u.last_active.replace(tzinfo=None) >= seven_days
    )
    next_cursor = None
    if len(picked) > input.limit:
        next_cursor = encode_bound_key(scope, page[-1])
    return AdminUsersOutput(
        users=users,
        total=total,
        next_cursor=next_cursor,
        truncated=next_cursor is not None,
        total_pending_elevations=pending_count,
        total_active_last_7d=active_count,
        platform_admins_configured=platform_admins,
        org_admin_count=len(org_admin_subjects) if kept and subjects else None,
    )


def _sees_platform_admins() -> bool:
    """The configured platform-admin list names operators of the whole deployment, not
    members of this org: a platform admin (or the auth-off operator) reads it."""
    from server.operations.base import Role

    auth = current_auth()
    return auth is None or auth.has_role(Role.PLATFORM_ADMIN)
