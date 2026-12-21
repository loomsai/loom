"""Adoption telemetry's read of `loom.revoked_tokens` under the Postgres authority, where the
table lives in Postgres (`server/auth/pg_revocation.py` holds its writes): the subjects
SCIM revoked outright, and those an org's own SCIM token revoked outright in that org, whose
keys are stored escaped (`pg.escape_text`)."""

from __future__ import annotations

from server.core import pg


async def scim_revoked_page(after: str | None, limit: int) -> list[str]:
    """Up to `limit` subjects SCIM revoked outright, past `after`, in key order."""
    rows = await pg.fetch(
        "SELECT key FROM loom.revoked_tokens WHERE kind = 'scim' AND key > $1 "
        "AND issued_before IS NULL AND expires_at > clock_timestamp() ORDER BY key LIMIT $2",
        pg.escape_text(after or ""),
        int(limit),
    )
    return [pg.unescape_text(r["key"]) for r in rows]


async def org_scim_revoked_page(after: tuple[str, str] | None, limit: int) -> list[tuple[str, str]]:
    """Up to `limit` (org, subject) pairs an org's own SCIM token revoked outright, past
    `after`, in key order, without the subjects `scim_revoked_page` reads. An org with a
    token is a DNS label (`revocation.scim_org`), so the first `/` of a key ends its org."""
    rows = await pg.fetch(
        "SELECT key FROM loom.revoked_tokens AS o WHERE kind = 'org_scim' AND key > $1 "
        "AND issued_before IS NULL AND expires_at > clock_timestamp() "
        "AND NOT EXISTS (SELECT 1 FROM loom.revoked_tokens AS s WHERE s.kind = 'scim' "
        "AND s.key = substr(o.key, strpos(o.key, '/') + 1) AND s.issued_before IS NULL "
        "AND s.expires_at > clock_timestamp()) ORDER BY key LIMIT $2",
        pg.escape_text("/".join(after) if after else ""),
        int(limit),
    )
    pairs = []
    for r in rows:
        org, _, subject = pg.unescape_text(r["key"]).partition("/")
        pairs.append((org, subject))
    return pairs
