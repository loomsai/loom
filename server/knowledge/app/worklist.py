"""What the knowledge plane lists in a namespace's worklist: the open problem reports,
the regression suites whose draft cases wait and the Slack channels waiting for their
notice, to its admins, the corrections that stopped or whose change plan waits for review
and the agents' document drafts waiting for a person, to its writers, and the document
sections that may be stale, to every reader, each with the open drafts of its document to
a writer."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from server.core.ch import own_write_reads
from server.core.datetimes import parse_iso_aware, to_naive_utc
from server.core.error_summary import error_summary
from server.knowledge.app import copy_freshness, drafts, slack_sources, suite_stores
from server.knowledge.app.report_counts import open_report_counts
from server.knowledge.domain import slack_follow
from server.knowledge.domain.correction_plan import PARTLY_APPLIED
from server.knowledge.domain.drafts import OpenRow
from server.knowledge.domain.marks import section_address
from server.knowledge.domain.reports import OPEN_STATES
from server.knowledge.domain.sections import SectionLookup, from_record
from server.knowledge.domain.sources import follow_item, served, slack_mirrored
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import document_drafts, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import reports as reports_store
from server.knowledge.store import sources as sources_store
from server.memory.app.provenance import acting_actor
from server.memory.domain.provenance import is_pipeline_actor
from server.memory.domain.worklist import (
    CHANNEL_PENDING_NOTICE,
    DOCUMENT_DRAFT,
    LISTING_ROLES,
    STALE_SECTION,
    Caller,
    Entry,
)
from server.observability import degradations


def _target(row: dict[str, Any], known: set[str]) -> tuple[str, str]:
    """What the entry of a report names as its target: a memory's key, the address of the
    namespace's own document in `known`, and no address for any other document or for a
    report with no target."""
    if not row["target_kind"]:
        return "report", ""
    if row["target_kind"] == "memory":
        return "memory", str(row["target_key"])
    own = not row["target_copy"] and row["target_key"] in known
    return "document", str(row["target_key"]) if own else ""


async def open_reports(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's reports that are open, taken or wait for evidence: the whole
    count, which is the knowledge plane's one open-report count, and at most `limit` of
    them, the oldest filed first. The kind's listing role already asked the caller for
    admin, the role of the report queue. An entry holds the report's id, kind, state and
    filing time, and no word of the report, its reporter or its assignee.

    A document's address is named only for a document of the namespace itself that the
    namespace still holds, deleted ones included, and that a read of the namespace
    serves: not for an assigned source's copy nobody verified within the bound. A
    mirrored copy's address belongs to the readers its source admits and is served with
    a proof of that access; this answer carries none, so it names no mirrored copy, and
    the read prepares no mirror plan."""
    total = (await open_report_counts(org, namespace)).total
    if limit == 0:
        return total, False, []
    # The page's `capped` is not passed on: `total` comes from open_counts, which counts
    # every open report, so it is exact even when the page stopped at the scan cap.
    page = await reports_store.list_reports(
        org,
        namespace,
        states=list(OPEN_STATES),
        kinds=[],
        target_kind="",
        target_key="",
        assignee="",
        reporter="",
        limit=limit,
        oldest_first=True,
    )
    rows = page.rows
    own = [
        str(r["target_key"])
        for r in rows
        if r["target_kind"] == "document" and not r["target_copy"]
    ]
    # A withheld copy is not looked up: its report lists with no address.
    own = await copy_freshness.served(org, namespace, own)
    known = await documents_repo.known_uris(org, namespace, own) if own else set()
    entries = []
    for row in rows:
        target_kind, target_key = _target(row, known)
        entries.append(
            Entry(
                kind="report",
                target_kind=target_kind,
                target_key=target_key,
                agent="-",
                # The id the settling op takes.
                ref=str(row["report_id"]),
                revision=None,
                state=str(row["state"]),
                label=str(row["kind"]),
                waiting_since=row["created_at"],
            )
        )
    return total, False, entries


async def corrections_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The corrections that wait for a person: the ones that stopped before they ended,
    and the ones whose change plan waits for review or is applied in part. The whole
    count, and at most `limit` of them, the oldest change first. An admin of the
    namespace is answered the namespace's; anyone else the ones the request's principal
    opened, as the correction list answers them, and none, with no statement sent, when
    no principal names the caller or the principal is spelled as a pipeline's actor. The
    read has no scan cap, so the count is exact. An
    entry holds the correction's id, its state and its plan's two counts, and no input,
    reason, plan text or opener."""
    opener = None
    if caller.role != LISTING_ROLES[-1]:
        opener = acting_actor()
        if not opener or is_pipeline_actor(opener):
            return 0, False, []
    # A count-only call asks for one row: the first row carries the count.
    rows = await corrections_store.waiting_corrections(
        org, namespace, opened_by=opener, limit=max(limit, 1)
    )
    entries = [
        Entry(
            kind="correction",
            target_kind="correction",
            target_key=str(row["correction_id"]),
            agent="-",
            # The id the correction ops take, and the address of its record.
            ref=str(row["correction_id"]),
            revision=None,
            state="interrupted" if row["interrupted"] else str(row["plan_state"]),
            label=(
                f"{int(row['applied_items'])} of {int(row['plan_items'])} plan items applied"
                if not row["interrupted"] and row["plan_state"] == PARTLY_APPLIED
                else ""
            ),
            waiting_since=row["updated_at"],
        )
        for row in rows[:limit]
    ]
    return (int(rows[0]["total"]) if rows else 0), False, entries


async def suite_drafts_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's regression suites that hold a pending draft case, one entry a
    suite: the whole count of such suites, and at most `limit` of them, the suite whose
    oldest pending draft was filed first leading. The kind's listing role already asked
    the caller for admin, the role that reads and publishes a suite. The read has no scan
    cap, so the count is exact. An entry holds the suite's name, how many drafts it
    holds and when the oldest was filed, and no case id, prompt, expectation, origin or
    drafter."""
    # A suite leaves the list on the read after a publish or a dismissal, on any replica.
    with own_write_reads():
        # A count-only call asks for one row: the first row carries the count.
        rows = await suite_stores.pending_suites(org, namespace, limit=max(limit, 1))
    entries = [
        Entry(
            kind="suite_draft",
            target_kind="suite",
            target_key=str(row["suite"]),
            agent="-",
            # The name the suite ops take.
            ref=str(row["suite"]),
            revision=None,
            state="pending",
            label=_draft_cases(int(row["pending"])),
            waiting_since=row["oldest_at"],
        )
        for row in rows[:limit]
    ]
    return (int(rows[0]["total"]) if rows else 0), False, entries


def _draft_cases(pending: int) -> str:
    """How many of a suite's drafts are pending, as its entry's label says it."""
    return f"{pending} draft case{'' if pending == 1 else 's'}"


async def channels_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's Slack channels a follow item matched that wait for their notice,
    one entry a channel: the whole count, and at most `limit` of them, the longest waiting
    first. The kind's listing role already asked the caller for admin, the role that
    confirms a notice. A channel a confirmation settled is left out at once, before the
    next sync turn writes its entry. The count is exact: a namespace holds few Slack
    sources, each with a bounded set of followed channels. An entry names the source, the
    channel's id and name and when it began to wait; never a message. One confirmed for
    a notice that changed since still waits, as the source's details show it: the notice
    is built, from the namespace title and the source's controls, only for a source with a
    confirmation no sync turn has taken yet. A source of private channels whose copies
    live in the namespace's mirror keeps its channels' state there, where they are read
    (`slack_sources.follow_states`); its admins confirm them, so they are named here."""
    # A confirmation another replica just wrote leaves the list on the next read.
    with own_write_reads():
        followed = [
            (s, slack_follow.FollowItem.of(item))
            for s in await sources_store.list_sources(org, namespace)
            if s.kind == "slack"
            and (served(s) or slack_mirrored(s))
            and (item := follow_item(s.items)) is not None
        ]
        if not followed:
            return 0, False, []
        states = await slack_sources.follow_states(org, namespace, [s for s, _ in followed])
        rows = []
        for s, follow in followed:
            detail = states.get(s.source_id, {})
            digest = (
                await slack_sources.follow_notice_sha256(s, detail)
                if slack_follow.confirmed_waiting(detail)
                else ""
            )
            rows += [
                (at, s.name, cid, name)
                for since, cid, name in slack_follow.waiting(detail, follow, digest)
                if (at := parse_iso_aware(since)) is not None
            ]
    rows.sort()
    entries = [
        Entry(
            kind=CHANNEL_PENDING_NOTICE,
            target_kind="channel",
            # The source whose notice the channel waits for.
            target_key=source,
            agent="-",
            # The channel id the confirmation takes.
            ref=cid,
            revision=None,
            state="pending_notice",
            label=f"#{name or cid}"[:LABEL_CHARS],
            waiting_since=to_naive_utc(at),
        )
        for at, source, cid, name in rows[:limit]
    ]
    return len(rows), False, entries


# The stale sections one count reads; past it the count is capped.
# not a setting: like the curator's drafts, a namespace past it shows "1000+"
STALE_COUNT_CAP = 1000
# The longest section address an entry's label holds.
LABEL_CHARS = 120
WHOLE_DOCUMENT = "(whole document)"


async def stale_sections(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's document sections with an open mark that alarms (one whose open
    parts are all back to the text is left out): the count up to `STALE_COUNT_CAP`, and
    at most `limit` of them, the oldest alarm first. Every reader of the namespace is
    answered the same. An entry holds the document's address, the mark's id and worst
    state, and the section's address; no commit, author, path or name of the code. A
    withheld copy's sections are neither counted nor listed: both statements leave them
    out, so they take no place of the count or the page."""
    held = await copy_freshness.withheld(org, [namespace])
    counted = await document_marks.open_count(org, namespace, STALE_COUNT_CAP + 1, exclude=held.sql)
    total, capped = min(counted, STALE_COUNT_CAP), counted > STALE_COUNT_CAP
    if limit == 0:
        return total, capped, []
    rows = await document_marks.open_oldest(org, namespace, limit, exclude=held.sql)
    keys = sorted({(namespace, str(r["source_uri"])) for r in rows})
    indexes = await document_parses.section_index(org, keys)
    lookups = {k[1]: SectionLookup(from_record(r["sections"])) for k, r in indexes.items()}
    entries = [
        Entry(
            kind=STALE_SECTION,
            target_kind="document",
            target_key=str(r["source_uri"]),
            agent="-",
            # The mark the settling confirm names.
            ref=str(r["mark_id"]),
            revision=None,
            state=str(r["worst_state"]),
            label=_section_label(lookups.get(str(r["source_uri"])), r),
            waiting_since=r["since"],
        )
        for r in rows
    ]
    return total, capped, entries


def _section_label(lookup: SectionLookup | None, row: dict[str, Any]) -> str:
    address = section_address(str(row["section_key"]), row["section_path"], lookup)
    return address[:LABEL_CHARS] if address else WHOLE_DOCUMENT


async def document_drafts_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's agent drafts waiting for a person (effective-open): the whole
    count, and at most `limit` of them, the oldest first. Every writer is answered the
    same. An entry holds the document's address, the draft's id and the revision it
    builds on; no author, note or text. A draft at a withheld copy is neither counted nor
    listed, as no read serves it: both statements leave it out."""
    held = await copy_freshness.withheld(org, [namespace])
    rows: list[OpenRow] = []
    if limit == 0:
        counted = await drafts.waiting_counts(org, [namespace], held=held)
    else:
        counted, rows = await asyncio.gather(
            drafts.waiting_counts(org, [namespace], held=held),
            document_drafts.open_rows(org, [namespace], limit=limit, exclude=held.sql),
        )
    total = counted[namespace][0]
    entries = [
        Entry(
            kind=DOCUMENT_DRAFT,
            target_kind="document",
            target_key=r.source_uri,
            agent="-",
            ref=r.draft_id,  # the draft knowledge.draft_decide takes
            revision=r.base_revision,
            state="open",
            label=r.source_uri[:LABEL_CHARS],
            waiting_since=r.created_at,
        )
        for r in rows
    ]
    return total, False, entries


async def with_open_drafts(
    org: str, namespace: str, entries: list[Entry], caller: Caller
) -> list[Entry]:
    """`entries` with the open drafts of each stale section's document, for a caller
    who writes the namespace (`entries` unchanged for another). A failed read leaves them
    out, noted; it never fails the worklist."""
    stale = [e for e in entries if e.kind == STALE_SECTION]
    if not stale or LISTING_ROLES.index(caller.role) < LISTING_ROLES.index("writer"):
        return entries
    docs = sorted({(namespace, e.target_key) for e in stale})
    try:
        found = await drafts.open_drafts_for(org, docs, writer_namespaces={namespace})
    except Exception as e:  # noqa: BLE001 — the open drafts must not sink the worklist
        degradations.partial("namespace.worklist", "open_drafts_unread", error_summary(e))
        return entries
    return [
        replace(e, open_drafts=tuple(found.get((namespace, e.target_key), ())))
        if e.kind == STALE_SECTION
        else e
        for e in entries
    ]
