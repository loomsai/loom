"""Audit plane handler — query `loom.audit_log` scoped to the caller — and the
audit trace other domains read (`audit_rows_for_request`)."""

from __future__ import annotations

import base64
from datetime import datetime
from functools import partial
from typing import Any

from server.auth import authz
from server.auth.fail_closed import note_answered_unverified
from server.code.app.groups import listed_members
from server.core.ch import get_client
from server.core.cursors import decode_cursor as _decode_cursor
from server.core.cursors import encode_cursor as _encode_cursor
from server.core.errors import AuthInsufficientError, ValidationError
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.app.policy_gate import gate_row
from server.insights.api.models_audit import AuditListInput, AuditListOutput, AuditListRow
from server.insights.store import audit as audit_repo
from server.knowledge.app import sources
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.source_links import document_addresses, is_slack_message_link
from server.knowledge.domain.sources import normalize_name
from server.memory.app.copy_rule_audit import readable_sources
from server.observability.store.erasure_audit import erasure_rows_shown
from server.operations.base import Role
from server.operations.read_projection import project_rows


async def audit_rows_for_request(request_id: str, *, limit: int = 100) -> list[audit_repo.AuditRow]:
    """Every audit event tagged with `request_id`, oldest first (at most `limit`)."""
    return await audit_repo.list_by_request_id(request_id, limit=limit)


# A page cursor comes in two formats. The previous build reads only the first,
# `<ts>|<request_id>` (everything after the first bar is the id), so this build
# still writes it, and keeps a page from ending inside one write's rows instead
# (`_finish_the_write`). The second, `v2|<ts>|<row_hash>|<request_id>`, adds the row
# hash; no first-format cursor starts with `v` (it starts with the year), and the
# request id goes last so a `|` in it is kept. This build reads both; the next
# release may write v2 (docs/architecture/rolling-upgrades.md, rule 4).
# `record_cursor` writes v2 already: its op is one the previous build does not serve.
_V2 = "v2|"


def record_cursor(row: AuditListRow) -> str:
    """A cursor whose page starts strictly after `row`."""
    raw = f"{_V2}{row.ts.isoformat()}|{row.row_hash}|{row.request_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_page_cursor(cursor: str) -> tuple[datetime, str, str | None]:
    """A page cursor's keyset: (ts, request_id, row_hash), the hash None for a
    first-format cursor."""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    except ValueError:
        raise ValidationError("cursor is not one this op issued") from None
    if not raw.startswith(_V2):
        ts, request_id = _decode_cursor(cursor)
        return ts, request_id, None
    try:
        ts_str, row_hash, request_id = raw[len(_V2) :].split("|", 2)
        ts = datetime.fromisoformat(ts_str)
    except ValueError:
        raise ValidationError("cursor is not one this op issued") from None
    # The hash binds as FixedString(64): a SHA-256 hex, or empty for a legacy row.
    if len(row_hash.encode("utf-8")) not in (0, 64):
        raise ValidationError("cursor is not one this op issued")
    return ts, request_id, row_hash


async def namespace_events(
    org: str,
    namespace: str,
    event_type: str,
    *,
    since: datetime | None,
    cursor: str | None,
    limit: int,
) -> list[AuditListRow]:
    """Up to `limit` of one namespace's `event_type` rows, newest first, after `cursor`
    (one `record_cursor` or `audit.list` issued). The caller authorizes the namespace."""
    page = await audit_repo.list_page(
        org,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": namespace},
        event_type=event_type,
        since=since,
        before=_decode_page_cursor(cursor) if cursor else None,
        limit=limit,
    )
    return [AuditListRow(**r.model_dump()) for r in page]


def _same_write(a: audit_repo.AuditRow, b: audit_repo.AuditRow) -> bool:
    return (a.ts, a.request_id) == (b.ts, b.request_id)


# One write's audit rows, read whole: a request writes far fewer.
_WRITE_ROWS = 10_000  # not a setting: a read cap far above one request's rows


async def _finish_the_write(
    page: list[audit_repo.AuditRow], limit: int, read_page: Any
) -> tuple[list[audit_repo.AuditRow], bool]:
    """Cut `page` (up to `limit` + 1 rows) to `limit`. When the cut falls inside
    one write (rows of the same millisecond and request id), the page ends with
    every row of that write, read again whole: their hashes need not differ (a
    legacy row has none), so they cannot be read "after the last hash". The
    cursor names only (ts, request_id), so the next page starts after all of
    them; a page can then hold more than `limit` rows. Returns (rows, has_more)."""
    rows, rest = page[:limit], page[limit:]
    if not (rows and rest and _same_write(rest[0], rows[-1])):
        return rows, bool(rest)
    last = rows[-1]
    write = await read_page(write=(last.ts, last.request_id), limit=_WRITE_ROWS)
    rows = [r for r in rows if not _same_write(r, last)] + write
    older = await read_page(before=(last.ts, last.request_id, None), limit=1)
    return rows, bool(older)


# The documents one day's deletion check reads: a recording source holds a few dozen
# meetings a day at most.
# not a setting: CheckDocument.tsx and cli_audit.py hold the same cap to say a check reached it
MAX_DAY_DOCUMENTS = 100


async def _require_admin(org: str, namespace: str | None, field: str, refusal: str) -> str:
    """The namespace a document check names, once the caller is its admin: one check per
    call, never per row."""
    if not namespace:
        raise ValidationError(f"{field}: name the namespace the document lives in")
    reach = await authz.row_reach(org, namespace, Role.ADMIN)
    if reach is None:  # an admin check that could not be read: the server's refusal
        note_answered_unverified()
    if not reach:
        raise AuthInsufficientError(refusal)
    return namespace


async def _document_check(input: AuditListInput) -> str | None:
    """The namespace a document check names, once its fields are valid and the caller is
    that namespace's admin; None when the call sends no document field. Reads no store:
    `_document_match` does, once the namespace's history rules were asked. A blank value
    is refused: read as no filter, it would answer every row as the check."""
    by_day = input.document_source is not None or input.document_day is not None
    if input.document is not None:
        if not input.document.strip():
            raise ValidationError("document: give the document's address or a link to it")
        if by_day:
            raise ValidationError("document: send it alone, or document_source with document_day")
        return await _require_admin(
            input.org,
            input.namespace,
            "document",
            "Checking a document's deletion record needs a namespace admin.",
        )
    if not by_day:
        return None
    if input.document_source is None or input.document_day is None:
        raise ValidationError("document_source and document_day: send both")
    if not normalize_name(input.document_source):
        raise ValidationError("document_source: give the source's name")
    return await _require_admin(
        input.org,
        input.namespace,
        "document_source",
        "Checking a source's deletions needs a namespace admin.",
    )


async def _document_match(input: AuditListInput, ns: str) -> tuple[list[str], list[str]]:
    """The (address hashes, addresses) the document check of namespace `ns` matches rows
    on, for a call `_document_check` admitted. `document` takes every address the value
    may name a stored document by; `document_source` with `document_day` the hashes of
    that source's documents the day's `.removed` and `.deferred` rows name, ([], [])
    when there are none."""
    if input.document is not None:
        slack = is_slack_message_link(input.document)
        teams = await sources.slack_team_ids(input.org, ns) if slack else ()
        addresses = document_addresses(input.document, slack_team_ids=teams)
        return [address_sha256(a) for a in addresses], addresses
    assert input.document_source is not None and input.document_day is not None
    # Stored lower-case, as every source op reads the name it is given.
    source = normalize_name(input.document_source)
    hashes = await audit_repo.removed_on_day(
        input.org, ns, source, input.document_day, limit=MAX_DAY_DOCUMENTS
    )
    return hashes, []


async def handle_audit_list(input: AuditListInput) -> AuditListOutput:
    checked = await _document_check(input)
    ch = get_client()
    scope_where = ""
    params: dict[str, Any] = {}
    if input.namespace:
        # The op sets skip_namespace_authz so the org-wide read reaches the
        # handler; a named namespace takes the gate here, as a read of it would
        # (restricted, collections, delegated tokens), and an empty page when it
        # refuses, so the answer confirms nothing. The check notes the namespace it
        # admits the caller on, and the transport writes its restricted-access audit row
        # once the handler has answered (`gates.handled`).
        from server.auth.authz import row_in_scope

        if not await row_in_scope(input.org, input.namespace, files_row=True):
            return AuditListOutput(rows=[], next_cursor=None)
        await gate_row("audit.list")
        scope_where = " AND namespace = {ns:String}"
        params["ns"] = input.namespace
        if input.namespace == "-":
            # The org's own rows, and the erasures that span namespaces (`erasure_rows_shown`).
            from server.auth.context import org_wide_read_hidden, readable_collections

            term, bound = erasure_rows_shown(
                input.org,
                await org_wide_read_hidden(input.org),
                await readable_collections(input.org),
            )
            scope_where += term
            params.update(bound)
    else:
        from server.auth.context import readable_collections, resolve_org_scope

        scope = await resolve_org_scope(input.org)
        if not scope.accessible:
            return AuditListOutput(rows=[], next_cursor=None)
        scope_where = scope.where
        params.update(scope.params)
        if scope.names is None:
            # An erasure that spans namespaces files its rows under `-`, which a scope of the
            # whole org admits; a member's lists namespaces only.
            term, bound = erasure_rows_shown(
                input.org, scope.hidden, await readable_collections(input.org)
            )
            scope_where += term
            params.update(bound)
    # Read after the scope gate: a call a history rule refuses reads no store.
    document = await _document_match(input, checked) if checked is not None else None
    matched = document[0] if document is not None else None
    if document == ([], []):
        # No document the day names; after the scope gate, which notes the read.
        return AuditListOutput(rows=[], next_cursor=None, document_sha256s=[])
    read_page = partial(
        audit_repo.list_page,
        input.org,
        scope_where=scope_where,
        scope_params=params,
        event_type=input.event_type,
        actors=input.actor,
        since=input.since,
        document=document,
        limit=input.limit + 1,  # +1 to detect "more"
        ch=ch,
    )
    before = _decode_page_cursor(input.cursor) if input.cursor else None
    page = await read_page(before=before)
    # The page's last write is read again under the same cursor.
    page, has_more = await _finish_the_write(page, input.limit, partial(read_page, before=before))
    # A copy's source name, and a copy rule run's source counts, go only to a caller who
    # reads that source, and a repository group's members only to one `code.repos` lists
    # them to. Decided before the field projection, so a call that asks for `subject`
    # alone gets the same.
    events = [(r.event_type, r.subject) for r in page]
    readable = await readable_sources(input.org, events, op="audit.list")
    listed = await listed_members(input.org, events)
    rows = [
        AuditListRow(
            **{
                **r.model_dump(),
                "subject": caller_audit_subject(
                    r.event_type, r.subject, readable_sources=readable, listed_members=listed
                ),
            }
        )
        for r in page
    ]
    next_cursor = _encode_cursor(page[-1].ts, page[-1].request_id) if rows and has_more else None
    project_rows(rows, AuditListRow, input.fields, always=frozenset({"ts"}))
    return AuditListOutput(rows=rows, next_cursor=next_cursor, document_sha256s=matched)
