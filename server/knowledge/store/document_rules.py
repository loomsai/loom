"""`loom.document_rules`: a namespace's rules for its documents.

One row per namespace that holds rules: the repository its documents' names live in when
nothing in a document says so (`document_repo`, with the name the admin used for it,
which a read answers only while the code registry holds that name for the repository,
else as an empty text), whether automatic anchors are on, and who last switched them;
the address prefixes under which only a person may change a document; and whether
agents' text writes are held as drafts for a person (`document_review`), with who set
it. Every write holds the namespace's `RULES_LEASE` and rewrites the row whole from the
one it read.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, TypedDict, cast

from server.core.repo_base import _CHClient, _default_client
from server.core.rmt_carry import register
from server.knowledge.domain.review_rules import StoredPrefix
from server.knowledge.store.documents import version_past

TABLE = "loom.document_rules"
DOCUMENT_RULES_COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "document_repo",
    "document_repo_ref",
    "document_auto_anchors",
    "auto_anchors_set_by",
    "auto_anchors_set_at",
    "auto_anchors_channel",
    "updated_by",
    "updated_at",
    "version",
    "protected_prefixes",
    "document_review",
    "review_set_by",
    "review_set_at",
    "review_channel",
)
# A later build's columns survive this build's rewrite of the row.
register(TABLE, key=("org", "namespace"), columns=DOCUMENT_RULES_COLUMNS)
RULES_LEASE = "document-rules:{org}:{namespace}"  # every rules write holds it


class RulesRow(TypedDict):
    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    document_repo: str
    document_repo_ref: str
    document_auto_anchors: int
    auto_anchors_set_by: str
    auto_anchors_set_at: datetime | None
    auto_anchors_channel: str
    updated_by: str
    updated_at: datetime
    version: int
    protected_prefixes: list[StoredPrefix]
    document_review: str  # 'off' or 'agent_drafts'
    review_set_by: str
    review_set_at: datetime | None
    review_channel: str


def default_rules() -> dict[str, Any]:
    """The rule columns, with who set each, of a namespace that holds no row."""
    return {
        "document_repo": "",
        "document_repo_ref": "",
        "document_auto_anchors": 1,
        "auto_anchors_set_by": "",
        "auto_anchors_set_at": None,
        "auto_anchors_channel": "",
        "protected_prefixes": [],
        "document_review": "off",
        "review_set_by": "",
        "review_set_at": None,
        "review_channel": "",
    }


def rules_row(org: str, namespace: str, existing: RulesRow | None, **fields: Any) -> RulesRow:
    """The next version of the namespace's row: every column of `existing` (the defaults
    for none), then `fields`, at a version past the one read."""
    row: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "updated_by": "",
        **default_rules(),
    }
    if existing is not None:
        row.update(existing)
    row.update(fields)
    row["version"] = version_past(existing["version"] if existing is not None else 0)
    return cast(RulesRow, {c: row[c] for c in DOCUMENT_RULES_COLUMNS})


async def read(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, RulesRow]:
    """namespace -> its row, for those of `namespaces` that hold one."""
    wanted = sorted(set(namespaces))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"SELECT {', '.join(DOCUMENT_RULES_COLUMNS)} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " LIMIT {n:UInt32}",
        {"org": org, "nss": wanted, "n": len(wanted)},
    )
    return {str(r["namespace"]): cast(RulesRow, r) for r in rows}


async def write(row: RulesRow, *, ch: _CHClient | None = None) -> None:
    """Insert `row`, visible to the next FINAL read."""
    await (ch or _default_client()).insert(
        TABLE,
        [cast(dict[str, Any], row)],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
