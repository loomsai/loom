"""Wire models of `knowledge.source.*`: the document sources a namespace's admins, or
its writers from their own connected accounts, register for Loom to pull from. No
output carries a credential."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)

from server.core.input_bounds import ClosedModel
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.api.models_knowledge import DocumentChecksHeld
from server.knowledge.api.models_legal_holds import HOLD_FIELDS, omit_none
from server.knowledge.domain.assigned_source import (
    DEFAULT_MAX_DOCUMENTS,
    MAX_ASSIGNED_ITEMS,
    MAX_ITEM_ID_BYTES,
)
from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.knowledge.domain.source_controls import MAX_RETENTION_DAYS
from server.knowledge.domain.source_crawl import MAX_PEOPLE
from server.knowledge.domain.source_exclusions import MAX_ADDRESSES
from server.knowledge.domain.sources import (
    MAX_BACKFILL_DAYS,
    MAX_DEPTH,
    MAX_ITEMS,
    MAX_PAGE_STORE_IDS,
    MAX_PROJECTS,
    MAX_SLACK_CHANNELS,
    MAX_WALK_FOLDERS,
)

# A pasted link is short; anything longer is no link to a folder or a page.
MAX_LINK_CHARS = 2048  # not a setting: the wire's bound on one link
_Link = Annotated[str, Field(max_length=MAX_LINK_CHARS)]


# ---------------------------------------------------------------------------------------
# Source retention (`knowledge.source.set_retention`; docs/architecture/source-governance.md)
# ---------------------------------------------------------------------------------------


class RetentionByType(BaseModel):
    """Documents by item type."""

    meeting_transcript: int = 0
    slack_thread: int = 0
    slack_channel_day: int = 0
    other_document: int = 0


class WouldDelete(BaseModel):
    """What a retention change deletes for good when it applies, counted as of `as_of`."""

    documents: int = Field(
        ...,
        description="Documents the change deletes for good when it applies; held documents "
        "are counted in documents_on_hold instead.",
    )
    by_type: RetentionByType = Field(..., description="documents by item type.")
    decisions_deleted: int = Field(
        ..., description="Mined decisions deleted with them, those no person kept."
    )
    restorable: Literal[False] = Field(
        False, description="Always false: these deletions cannot be restored."
    )
    decisions_kept: int = Field(
        ...,
        description="Mined decisions a person kept (pinned, confirmed, edited or with an "
        "outcome), which stay and read 'source gone'.",
    )
    decisions_exact: bool = Field(
        True,
        description="False when the change deletes more than 5,000 documents: "
        "decisions_deleted and decisions_kept then count the decisions of the first 5,000 "
        "only and are lower bounds.",
    )
    documents_on_hold: int | None = Field(
        None,
        description="Counted documents under a legal hold, deleted when the hold is "
        "released; namespace admins only.",
    )
    unknown_time: int = Field(
        ..., description="Documents in scope with no item time, which retention never deletes."
    )
    as_of: AwareDatetime = Field(..., description="The moment the counts describe, UTC.")
    expires_at: AwareDatetime = Field(
        ..., description="When the preview's hash stops confirming the change, UTC."
    )
    preview_sha256: str = Field(
        "", description="The hash a confirming call sends; only a dry run answers one."
    )


class PendingChange(BaseModel):
    """A confirmed change that deletes a source's documents when its hour has passed."""

    id: str = Field(..., description="The change's id, as `cancel_pending` names it.")
    cause: str = Field(
        ...,
        description="retention, store_check, or rule:<rule id> (rule alone for a non-admin).",
    )
    deletes_at: AwareDatetime = Field(
        ..., description="When the change applies and its documents are deleted, UTC."
    )
    documents: int = Field(..., description="Documents it deletes then, never counting a held one.")
    by_type: RetentionByType = Field(..., description="documents by item type.")
    previous: dict[str, Any] | None = Field(
        None, description="The values a cancel keeps; namespace admins only."
    )
    next: dict[str, Any] | None = Field(
        None, description="The values the change sets when it applies; namespace admins only."
    )
    confirmed_by: str | None = Field(None, description="Who confirmed it; namespace admins only.")


class EffectiveRetention(BaseModel):
    """The retention that deletes a source's documents first."""

    days: int = Field(..., description="Days the documents are kept.")
    owner: Literal["source", "namespace", "org"] = Field(
        ..., description="Whose setting it is: the source's, the namespace's or the org's."
    )
    clock: Literal["item_time", "ingest_time"] = Field(
        ...,
        description="What the days count from: an item's own time (source retention) or "
        "when Loom stored it (namespace and org retention).",
    )


class SourceRetentionInput(BaseModel):
    """The retention a source starts with (`knowledge.source.add`)."""

    retention_days: int | None = Field(
        None,
        ge=0,
        le=MAX_RETENTION_DAYS,
        description="Days after an item's own time its copy is deleted for good; 0 or unset: "
        "no source retention.",
    )
    retention_scope: Literal["discussions", "all"] | None = Field(
        None,
        description="discussions (meeting transcripts and Slack items) or all documents; "
        "unset: the kind's default (discussions on gdrive, all elsewhere; notion and linear "
        "need all).",
    )


class KnowledgeSourceSetRetentionInput(BaseModel):
    """Set, preview or cancel one source's retention: a partial update. A change that
    deletes stored documents needs `confirm` equal to the source's name and the
    `preview_sha256` of an unexpired dry run, and waits one hour as a pending change that
    `cancel_pending` cancels. Namespace admin; not served on MCP."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    retention_days: int | None = Field(
        None,
        ge=0,
        le=MAX_RETENTION_DAYS,
        description="Days after an item's own time its copy is deleted for good; 0 clears "
        "source retention; unset leaves it.",
    )
    retention_scope: Literal["discussions", "all"] | None = Field(
        None, description="discussions or all; unset leaves it."
    )
    cancel_pending: str = Field(
        "",
        max_length=32,
        description="The id of the source's pending retention change to cancel; nothing else "
        "may be sent with it; default none.",
    )
    dry_run: bool = Field(
        False, description="Answer would_delete and a preview_sha256, and write nothing."
    )
    confirm: str = Field(
        "",
        max_length=64,
        description="The source's name; needed when the change deletes at least one document.",
    )
    preview_sha256: str = Field(
        "", max_length=64, description="The hash of an unexpired dry run of the same values."
    )


class RetentionValues(BaseModel):
    retention_days: int
    retention_scope: str


_RETENTION_UNREADABLE = (
    "True when Loom could not read the source's stored retention: retention_days and "
    "retention_scope then show the defaults, not the stored values, and the source stays "
    "blocked until its retention is saved again."
)


class KnowledgeSourceSetRetentionOutput(BaseModel):
    name: str = Field(..., description="The source name.")
    retention_days: int = Field(
        ..., description="Days in force now; a pending change's value is in pending_change.next."
    )
    retention_scope: str = Field(..., description="The scope in force now.")
    effective_retention: EffectiveRetention | None = Field(
        None, description="The retention that deletes the source's documents first; null: none."
    )
    changed: bool = Field(..., description="Whether the call wrote anything.")
    would_delete: WouldDelete | None = Field(
        None, description="A dry run's counts; null otherwise."
    )
    pending_change: PendingChange | None = Field(
        None, description="The source's pending retention change; null: none."
    )
    previous: RetentionValues | None = Field(
        None,
        description="The values in force before a call that changed them at once; null otherwise.",
    )
    restored: str = Field("", description="What a cancel kept, as a sentence.")
    retention_unreadable: bool = Field(False, description=_RETENTION_UNREADABLE)


class KnowledgeSourceChannel(BaseModel):
    """One channel of a slack source."""

    # The channel's id (C…).
    id: str
    # Its name without '#', as the last probe or sync pass read it; '' before the first.
    name: str = ""
    # ok, channel_private, channel_external, archived, not_in_channel or
    # channel_not_found.
    status: str = "ok"
    # When reading started (add or read_again), ISO UTC; threads whose first message is up
    # to backfill_days earlier are read too. '' in a probe's answer.
    read_from: str = ""


_PARTICIPANTS = Literal["", "available", "unavailable"]
_SOURCE_PARTICIPANTS = (
    "Recording source: whether the credential reads meeting participants, as its last sync "
    "pass found; `unavailable` names the missing scope; '' for other kinds and before the "
    "first sync pass."
)
_MISSING_SCOPE = "With participants `unavailable`: the scope the credential lacks; '' otherwise."
_RECORDING_LINKS = (
    "Recording source only: whether citations of its transcripts carry the meeting's Zoom "
    "share link with no passcode; false for other kinds."
)


class KnowledgeSourceProbe(BaseModel):
    """What a probe that succeeded found; a probe that fails refuses the call."""

    # Documents the source lists now: the first page, 1000 at most, of the folders, of
    # each shared drive and of each filter, and each file item (gdrive); at most 1000
    # (recording); each project's first page (linear); the listed pages and the first
    # 100 pages of each of up to three databases (notion); slack: 0 (a probe reads no
    # message).
    documents: int = 0
    # True when more documents match than were listed, so `documents` is a lower bound.
    more: bool = False
    # Up to five document titles, most recently changed first; [] for slack, whose
    # channels are in `channels`.
    sample: list[str] = Field(default_factory=list)
    # Items the probe checked: every item of the probed set while there are at most 20,
    # else the 20 given or added last; every channel of a slack source.
    checked: int = 0
    # True when the probed items were more than the 20 checked.
    sampled: bool = False
    # Slack only: every channel probed, with the name and status Slack answered;
    # `read_from` ''.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack: `available` when the token holds users:read and users:read.email (members'
    # names and emails); recording: `available` when it reads past meetings'
    # participants; else `unavailable`; '' for other kinds.
    participants: _PARTICIPANTS = ""
    # With `participants` `unavailable`: the scope the token lacks (Slack: the first of
    # the two).
    missing_scope: str = ""


class KnowledgeSourceSync(BaseModel):
    """A source's sync state: the request waiting for the worker, and what its last
    pass over the source did."""

    # When `knowledge.source.sync_now` or an update asked for a sync pass that has not
    # finished yet, ISO UTC; '' = none waiting. The request worker starts the sync pass of
    # a source shared with the whole namespace within a minute, the sync worker's next
    # pass starts every other; the sync pass has finished once this is empty again.
    requested_at: str = ""
    # When the worker last finished a sync pass on the source, ISO UTC; '' = never.
    last_synced_at: str = ""
    # How that sync pass ended: ok, failed, rate_limited or credential_invalid, or
    # blocked while Loom cannot read what governs the source's documents (nothing is
    # fetched, written or deleted until it can); for a source assigned to a worker subject
    # ok, importing (the listing goes on in the next sync pass), failed (retried by
    # itself), needs_reconnect or blocked (a person must act, then ask for a sync) or
    # revoked (access was withdrawn at the provider: assign the source again); '' = never
    # run.
    status: str = ""
    # Why the source is `blocked`: retention_unreadable, exclusion_rules_unreadable,
    # holds_unreadable or suppression_unreadable for a source whose copies live in the
    # namespace (the first one found); for an assigned source tool_not_allowed,
    # server_off or mapping_changed, or why its sync pass `failed` (rate_limited,
    # upstream_unavailable, timeout, protocol, internal); '' otherwise.
    reason: str = ""
    # When an assigned source's worker last completed a sync pass without an error, ISO
    # UTC; '' = never, and for every other source.
    verified_at: str = ""
    copies_expired_at: str = Field(
        default="",
        description="When the source's copies were last retired because its connection had "
        "not been verified within the bound, ISO UTC; empty when never.",
    )
    last_full_at: str = Field(
        default="",
        description="Only for a source assigned to a worker subject: when a sync pass that "
        "lists every document last completed its listing, ISO UTC; empty when none has, and "
        "while such a listing has started and not completed.",
    )
    absent_held: int = Field(
        default=0,
        description="Only for a source assigned to a worker subject: how many copies its "
        "last full listing no longer named and did not retire, because they were more than "
        "the share one sync pass may retire. They stay searchable until "
        "`knowledge.source.sync_now` with `accept_absent` accepts the loss, or a full "
        "listing names them again. 0 when none is held.",
    )
    copies: int = Field(
        default=0,
        description="With `absent_held` above 0: the copies the source held when that "
        "listing was measured. 0 otherwise.",
    )
    silent: bool = Field(
        default=False,
        description="Only for a source assigned to a worker subject: true while it is not "
        "paused, its last sync pass ended ok or importing, and nobody verified it for more "
        "than a day; its copies are still stored.",
    )
    copies_withheld_at: str = Field(
        default="",
        description="Only for a source assigned to a worker subject: when its copies stop "
        "being served unless its worker verifies the connection first, ISO UTC to the "
        "second; a time in the past has happened. Empty for every other source.",
    )
    copies_delete_at: str = Field(
        default="",
        description="Only for a source assigned to a worker subject: when its copies are "
        "deleted unless its worker verifies the connection first, ISO UTC to the second; "
        "once it has passed, `copies_expired_at` says when the retirement was queued. "
        "Empty for every other source.",
    )
    copies_withheld: int | None = Field(
        default=None,
        description="How many live copies of an assigned source are withheld now, as a "
        "count of documents: present while `copies_withheld_at` has passed and "
        "`copies_delete_at` has not, and 0 when the source holds no copy. None for a "
        "source that is not withheld, for one past its deletion time, and for every other "
        "kind of source.",
    )
    verified_gap_seconds: int = Field(
        default=0,
        description="Seconds between the last two sync passes of an assigned source that "
        "ended without an error; until the first sync pass of its second listing of the "
        "source, the seconds between sync passes its schedule gives. 0 for every other "
        "source.",
    )
    outside_bound: str = Field(
        default="",
        description="`withhold` when the source's sync passes arrive less often than the "
        "bound past which its copies are withheld, `delete` when less often than the bound past "
        "which they are deleted; empty when neither, and for every other source.",
    )
    next_due_at: str = Field(
        default="",
        description="For a source assigned to a worker subject: when its next sync pass is "
        "due, ISO UTC; empty while it waits for a person or is paused. For a source whose "
        "last sync pass ended rate_limited (a Slack source): the earliest time its next "
        "request goes out. Empty for every other source.",
    )
    slack_changes_reflected_at: str = Field(
        default="",
        description="Slack only: every change Slack's history shows (a message deleted or "
        "edited, a thread deleted, a reply added or deleted) made before this time is "
        "reflected in Loom, ISO UTC. It moves about once a day, once Loom has reread each "
        "readable channel. Empty until each was reread once.",
    )
    slack_reply_edits_reflected_at: str = Field(
        default="",
        description="Slack only: every edit of a reply made before this time, in a thread "
        "with a message in the last 7 days, is reflected in Loom, ISO UTC; usually about 20 "
        "hours behind now. Empty until Loom has reread every such thread once.",
    )
    slack_old_reply_edits_reflected_at: str = Field(
        default="",
        description="Slack only: the same for threads with no message in the last 7 days; "
        "usually 7 days or more behind now.",
    )
    # Files the sync pass's listing returned (every file on a full listing, else those
    # changed since the last complete one).
    documents_seen: int = 0
    # Documents the sync pass wrote: new or changed files.
    changed: int = 0
    # Documents the sync pass retired: files the source no longer has; for a source
    # assigned to a worker subject the copies its commits retired, and with revoked access every
    # copy the source held.
    removed: int = 0
    # Files not ingested: the store gave no https link, no extractor serves their
    # format, the extractor or the source refused them, they are over
    # LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES, or they were given up after three
    # passes on the same revision.
    unconverted: int = 0
    # Why, as reason -> files: no_address (no https link), no_extractor, too_large,
    # http_<status> (the source refused or failed that file), unreachable,
    # extraction_failed:<code>, extractor_unavailable, fetch_failed:<error>,
    # write_refused:<code>, write_failed:<error>; for a source assigned to a worker
    # subject too_large, failed, over_cap (the source is at its document limit) and
    # over_budget (the model gateway refused the embedding call for the namespace's
    # identity).
    unconverted_reasons: dict[str, int] = Field(default_factory=dict)
    # Files not written because a live document at their address is another writer's
    # or another source's.
    skipped: int = 0
    # Why the sync pass failed (an error class and HTTP status, `http_403`, never the
    # source's response text), or what a sync pass that did not fail noted (the pass bound,
    # an incomplete listing, an unreadable item, new files held back at the bound);
    # '' when neither.
    error: str = ""
    checks_held: list[DocumentChecksHeld] = Field(
        default_factory=list,
        description="The files whose write a required regression suite holds, by address, "
        "at most 20: each with the suite, its revision, the state and counts of the "
        "file's text under it, and the `content_sha256` results are recorded under. A "
        "held file of a source Loom syncs is not fetched again until the suite passes "
        "its text or stops covering it, or the file changes; its stored copy stays "
        "served. A source assigned to a worker subject lists the documents whose upload "
        "the suite refused, each with the state and counts of its last refused upload. "
        "Empty when none is held, and for a source whose copies are in a mirror.",
    )
    checks_held_total: int = Field(
        default=0,
        description="How many files a required regression suite holds, the ones "
        "`checks_held` does not list included. 0 when none is held, and for a source "
        "whose copies are in a mirror.",
    )
    cut_reason: str = Field(
        default="",
        description="Which bound cut the last sync pass short: documents (the worker "
        "pass's document limit), time (the worker pass's time limit), rate_limited (the "
        "source limited the requests) or reader_bound (the reader stopped before the end of "
        "its listing); empty when the sync pass ran to its end, for one written by a build "
        "without the field, and for a source whose copies are in a mirror.",
    )
    # Documents whose stored revision is not yet mined for decisions, as of the last pass.
    pending_extract: int = 0
    # When the worker last mined the source's written documents for decisions, ISO
    # UTC; '' = never.
    last_extracted_at: str = ""
    # Documents that last mining pass read through, each with or without a decision.
    extracted: int = 0
    # Decision rows it tagged source-changed rather than rewriting them (pinned,
    # attested, or with a recorded outcome): their document now says otherwise.
    flagged_pinned: int = 0
    # Documents given up on: three failed tries, or too large for a pass; tried again
    # once the sync writes them again.
    unextracted: int = 0
    # Why an extraction failed: not_run (it could not run on the document, such as one
    # with no chunks for the current embedding model), refused (a read or write it
    # needed was refused for a reason of the moment, or failed), out_of_time (its model
    # reads ran past the pass's read deadline), too_large_for_pass (it ran out of a
    # whole pass's read time) or failed:<error>; or why documents wait: over_cap,
    # switched_off, switch_unread, no_model, held, held:<code> or pass_bound. '' when
    # none.
    extract_error: str = ""


class KnowledgeSourceAccessRule(BaseModel):
    """Who reads the copies a source stores, as codes each surface words
    (docs/features/knowledge.md, Who reads a source's copies)."""

    # `collection_wide`: every reader of the namespace or collection reads every copy,
    # whatever the provider permits; `source_permission_checked`: at most a reader of
    # the place whom the provider's permissions, as the last complete listing read them,
    # admit, while that listing is current; `owner_only`: at most the source's owner;
    # `current_team_access`: a source worker's live source, read by its owner and by each
    # member who links their own account, through that account; `unavailable`: nobody,
    # for `reason`; `not_stated`: this answer does not say, which never means nobody. A
    # client reads a code it does not know as `not_stated`.
    reader_policy: str
    # Why nobody reads an `unavailable` source: `auth_off` (the deployment requires no
    # sign-in, so no reader can be checked), `mirrored_sources_off`
    # (LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED is off), or, for a source worker's
    # registration, `worker_copies_off` (it keeps a copy and
    # LOOM_KNOWLEDGE_SOURCE_WORKER_COPIES_ENABLED is off) or `worker_paused` (it is
    # paused); '' for another policy.
    reason: str = ""
    # Whether the source stores copies of what it reads: false for a source worker's
    # `live` registration; None when `not_stated`, and for a source worker's registration
    # with sign-in off, paused in a copied mode, or with its copies turned off.
    stores_copy: bool | None = None
    # Whether a later pass may bring in documents the items do not name now: false when
    # every item of a gdrive source is one file, true for any other items; None when the
    # caller is not shown the items, or when `not_stated`. Always false for a source
    # worker's registration with a stated policy: it reads the resources it selected.
    later_matches: bool | None = None
    # The provider's shares the permission check does not follow: `groups_not_expanded`
    # (a share to a group admits nobody), `selected_groups_only` (a share to a group
    # admits its members only when the crawl selects the group), `link_shares_not_read`
    # (a share to anyone with the link admits nobody); [] when none.
    limits: list[str] = Field(default_factory=list)


class KnowledgeSourceWorker(BaseModel):
    """A source worker's registration: how it reads, and for its operators what it runs on.

    Its owner with the writer role and a namespace administrator see the worker and
    profile; that owner alone sees the account, the registration's id and its team
    access."""

    # How it reads: `live` at query time, `snapshot` once, `selected_refresh` on an
    # interval.
    mode: WorkerMode
    # Seconds between refreshes of a `selected_refresh` registration; None for another
    # mode.
    interval_seconds: int | None = None
    # How many resources the registration selected.
    resource_count: int = 0
    # The worker it runs on; None unless the caller is its owner with the writer role or a
    # namespace administrator.
    worker_id: UUID | None = None
    # The worker profile's digest; '' unless the caller is its owner with the writer role
    # or a namespace administrator.
    profile_digest: str = ""
    # The owner's account on that profile; None unless the caller is its owner with the
    # writer role.
    connection_id: UUID | None = None
    # That account's generation as exact decimal text; '' unless the caller is its owner
    # with the writer role.
    connection_generation: str = ""
    # How the source's last sync pass ended, when it ended and the stamp of a refresh
    # request that waits, ISO UTC. None unless the caller is its owner with the writer role or a
    # namespace administrator; '' to them when nothing is recorded yet.
    status: str | None = None
    last_synced_at: str | None = None
    requested_at: str | None = None
    # When a sync pass last read a resource early because its server said it had
    # changed, ISO UTC. None unless the caller is its owner with the writer role or a namespace
    # administrator; '' to them when none did.
    hinted_at: str | None = None
    # The selected resource ids in stored order, on inspect alone; None on the list and
    # unless the caller is its owner with the writer role.
    resources: list[str] | None = None
    # The registration's id, which a replacement of its selection sends as `replaces`,
    # and whether other members read it through their own accounts; None unless the
    # caller is its owner with the writer role.
    source_id: UUID | None = None
    team_access: bool | None = None


class KnowledgeSourceAssignment(BaseModel):
    """What the subject that assigned a source to a worker subject wrote for it, answered
    to that subject alone."""

    # The host's id of the connection the worker reads through.
    ref: str
    # The connection's generation at the host.
    generation: int
    # The digest of the reader profile the assignment approved.
    profile_digest: str
    # `selected`: the items are the documents; `listed`: the one item is a container.
    selection: str
    # Whether a pass asks the container only for what changed since the last one.
    changed_since: bool


# `copies` on an answer that changes a worker source, a closed set: `kept` (the action
# removes no stored copy and starts no expiry), `retiring` (the stored copies are being
# removed), `expiring` (the copies stay until two times pass, which the answer carries),
# `none` (nothing is stored for the source); '' for a source that is not a worker source.
_COPIES = (
    "What the call does to a worker source's stored copies: `kept`, `retiring`, `expiring` "
    "or `none`; '' for any other source."
)


class KnowledgeSourceEntry(BaseModel):
    # The source's name, unique in the namespace.
    name: str
    # The source's kind (`gdrive`: a shared folder of docs, slides, PDFs, .pptx decks
    # and .docx documents; `linear`: a project tracker's project documents; `notion`: a
    # page store's pages and databases; `recording`: the transcripts of a meeting
    # store's recordings; `mcp`: a source worker's registration, or a source assigned to a
    # worker subject, which this build lists, inspects, pauses, resumes, refreshes and
    # removes, and reads live when it is a registration; its other operations refuse it
    # with `SOURCE_WORKER_OWNED`).
    kind: str
    # The registration's credential class; never the credential or account identity.
    credential_mode: str = "shared"
    # Whether the caller is this source's canonical owner: a connected source's, or a
    # source worker's registration's in a declared session (the caller the answer shows
    # `worker.connection_id`). False when that cannot be verified and for a source
    # assigned to a worker subject. Its private details may still be withheld (no items,
    # empty sync).
    owned_by_caller: bool = False
    # Whether a worker source is paused: a registration takes no sync pass and serves no
    # copy, an assigned source is not claimed by its worker subject. False for any other
    # source.
    paused: bool = False
    # Namespace-wide or checked mirrored document access.
    access: str = "namespace"
    # Crawl selectors, only for a current org and namespace administrator.
    crawl_options: dict[str, Any] = Field(default_factory=dict)
    # Who connected a connected source: answered to its owner whose standing holds and
    # to an administrator of the namespace; '' to anyone else, with sign-in off, and
    # for every other source.
    owner_subject: str = ""
    # The things the source reads (folders, files, shared drives, filters, pages,
    # databases, projects); [] for a recording source.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The source's config in the form that names ids per kind, or {} when an item
    # has no place in it; never a credential.
    config: dict[str, Any] = Field(default_factory=dict)
    # Token subject of whoever added it (a connected source's owner); '' with auth off.
    created_by: str = ""
    # When it was added, ISO UTC.
    created_at: str = ""
    # The source's sync state: a waiting request and the last pass.
    sync: KnowledgeSourceSync = Field(default_factory=KnowledgeSourceSync)
    # Who reads the source's copies; None from a build that does not state it.
    access_rule: KnowledgeSourceAccessRule | None = None
    # The subject whose token syncs a source assigned to a worker subject; '' for every
    # other source.
    worker_subject: str = ""
    # The reader an assigned source's worker subject runs; '' for every other source.
    reader: str = ""
    # The subject that assigned the source, which alone changes it; '' for every other
    # source.
    managed_by: str = ""
    # The documents an assigned source keeps, at most; 0 for every other source.
    max_documents: int = 0
    # The start of the `source_uri` of every copy an assigned source keeps,
    # `source-doc:<source id>:`: a search's `uri_prefix` for that source alone, and with
    # the SHA-256 hex of a document id a copy's address; '' for every other source.
    uri_prefix: str = ""
    # Whether the sync worker mines the source's documents for decisions; false for a
    # shared source with mining turned off, and for a mirrored source and one assigned
    # to a worker subject, which are never mined.
    mine_decisions: bool = False
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    # A source worker's registration: how it reads and what it runs on; None for every other
    # source.
    worker: KnowledgeSourceWorker | None = None
    # How many documents the source's exclusion list keeps out of it
    # (`knowledge.source.exclude`); 0 for a list that cannot be read.
    excluded: int = 0
    # Slack only, to a caller shown the items: each channel with its name, status and
    # when reading started; [] otherwise.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack only, to a caller shown the items: how many days before each channel was added
    # its threads are also read; None otherwise.
    backfill_days: int | None = None
    # Slack only, to a caller shown the items: the notice to post in each channel, as it
    # reads for the source now; '' otherwise, and when it could not be built.
    notice: str = ""
    # Legal holds, answered to a namespace admin only: whether a hold names the source
    # (its documents can't be deleted or moved), the holds that name it ("H-7"), how
    # many of its documents any hold preserves (by the source or by address), and per
    # cause the deletions of its documents that wait on a hold.
    on_hold: bool | None = None
    hold_ids: list[str] | None = None
    documents_on_hold: int | None = None
    deferred_deletions: dict[str, int] | None = None
    # Source retention (docs/architecture/source-governance.md); a source whose copies live
    # elsewhere takes none and answers the defaults.
    retention_days: int = Field(
        0, description="Days after an item's own time its copy is deleted for good; 0: none."
    )
    retention_scope: str = Field(
        "",
        description="What retention reaches: discussions or all; '' for a source that takes "
        "no retention.",
    )
    effective_retention: EffectiveRetention | None = Field(
        None,
        description="The retention that deletes the source's documents first: its own, its "
        "namespace's or its org's; null: none.",
    )
    retention_unknown_time: int = Field(
        0,
        description="Documents in scope with no item time, which retention never deletes, "
        "as of the source's last governance pass.",
    )
    retention_pending: int = Field(
        0,
        description="Documents past retention and not deleted yet, as of the source's last "
        "governance pass; held documents count for namespace admins only.",
    )
    pending_changes: list[PendingChange] = Field(
        default_factory=list,
        description="Confirmed changes that delete the source's documents when their hour "
        "has passed; previous, next and confirmed_by for namespace admins only.",
    )
    retention_unreadable: bool = Field(False, description=_RETENTION_UNREADABLE)
    recording_links: bool = Field(default=False, description=_RECORDING_LINKS)
    participants: _PARTICIPANTS = Field(default="", description=_SOURCE_PARTICIPANTS)
    missing_scope: str = Field(default="", description=_MISSING_SCOPE)
    cascade: CascadeCounts | None = Field(
        None,
        description="Decisions mined from this source's documents that were retired, deleted "
        "for good or kept after their document was removed; null when the counts could not "
        "be read.",
    )

    @model_serializer(mode="wrap")
    def _omit_hold_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), HOLD_FIELDS)


class KnowledgeSourceListInput(BaseModel):
    """A namespace's document sources, each with its sync state and who reads its copies.
    Any reader of the namespace may list them; the credential is never returned."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the sources live in.")


class KnowledgeSourceCopyCounts(BaseModel):
    """What the namespace's sources assigned to a worker subject count, from the sync
    states the list shows."""

    expired_sources_week: int = Field(
        default=0,
        description="Assigned sources whose copies were retired for their age "
        "(`sync.copies_expired_at`) within the last seven days.",
    )
    silent_sources: int = Field(
        default=0, description="Assigned sources for which `sync.silent` holds."
    )
    withheld_sources: int = Field(
        default=0,
        description="Assigned sources whose copies are withheld now with their deletion "
        "still ahead (`sync.copies_withheld` is a number), whether or not they hold a copy.",
    )


class KnowledgeSourceListOutput(BaseModel):
    # The namespace's active sources, by name.
    sources: list[KnowledgeSourceEntry] = Field(default_factory=list)
    copy_counts: KnowledgeSourceCopyCounts = Field(
        default_factory=KnowledgeSourceCopyCounts,
        description="How many of the listed assigned sources are silent, how many lost "
        "their copies to the age bound this week, and how many have withheld copies; zeros "
        "in a namespace with none.",
    )
    # Whether this deployment runs the sync worker (LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED);
    # false: sources are stored and probed, but nothing pulls from them.
    enabled: bool = False
    # False where add would refuse the namespace (PERSONAL_NAMESPACE, NAMESPACE_INACTIVE).
    accepts_sources: bool = True
    # Whether knowledge.source.add and rotate answer on this deployment
    # (LOOM_KNOWLEDGE_SOURCE_SELF_SERVICE_ENABLED); the page offers neither when false.
    self_service: bool = True


_ITEMS_DESCRIPTION = (
    f"The things the source reads, each an object with a `type`: "
    f"1-{MAX_ITEMS} for gdrive, 1-{MAX_PROJECTS} for linear, 1-{MAX_PAGE_STORE_IDS} "
    f"for notion and 1-{MAX_SLACK_CHANNELS} for slack; gdrive: "
    f"{{type: folder, id, recursive (default false; subfolders to a depth of "
    f"{MAX_DEPTH}, at most {MAX_WALK_FOLDERS} subfolders per source)}}, "
    f"{{type: file, id}}, "
    f"{{type: shared_drive, id}} (a folder of the same id given beside it adds nothing), "
    f"{{type: filter, any of name_contains (the store matches it at the start of a word in "
    f"the name), kinds (as include), modified_after (YYYY-MM-DD), in (a folder id)}}; "
    f"notion: {{type: page | database, id}}; "
    f"linear: {{type: project, id (a UUID) or slug_id (the 12 hex characters a project "
    f"link ends with)}}; slack: {{type: channel, id (C…)}}."
)
_LINKS_DESCRIPTION = (
    "Links to folders, files, documents, slides, pages, databases, projects or Slack "
    "channels, read as items (`knowledge.source.parse_links`); an unreadable link refuses "
    "the call (BAD_LINK)."
)


class KnowledgeSourceCrawlSubject(ClosedModel):
    """An explicitly selected Workspace person or group, resolved through Directory."""

    type: Literal["person", "group"] = Field(
        ...,
        description="`person`, or `group`, which the Directory expands to its members.",
    )
    email: str = Field(
        ...,
        max_length=512,
        description="The selected person's address, or a group's primary address.",
    )


class KnowledgeSourceCrawlOptions(ClosedModel):
    """Delegation identity and the complete bounded union of selected people."""

    directory_subject: str = Field(
        ..., max_length=512, description="The delegated Directory reader's address."
    )
    subjects: list[KnowledgeSourceCrawlSubject] = Field(
        ...,
        min_length=1,
        max_length=MAX_PEOPLE,
        description="The people and groups to expand, at most 2000 people in total.",
        fail_fast=True,
    )


class KnowledgeSourceCrawlProof(BaseModel):
    """The read-only delegation proof, without person addresses or credentials."""

    # Each configured subject as a keyed hash of `kind:address`, so the proof names no
    # address.
    subject_hashes: list[str]
    # The read-only scopes the delegation granted.
    read_scopes: list[str]
    # The write scopes the store refused the delegation.
    write_denials: list[str]
    # The eligible people the selection expanded to.
    members: int


class KnowledgeSourceAddInput(BaseModel):
    """Register a document source on a namespace, read with a shared credential, the
    caller's connected account, or a delegated Workspace crawl. It names a kind and what
    it reads (items and links, or a config). A namespace admin may with a shared
    credential, and a writer with their own connected account. Access is probed (a check
    of every item, or of the 20 given last, and a listing) before anything is stored; a
    probe that fails stores nothing. A name is refused while documents the sync worker
    wrote for an earlier source of that name are live. A shared credential is stored
    encrypted and never returned; a connected source stores none. A crawl source
    requires current org and namespace administration, and its probe checks the
    delegation, not the items: each sync pass checks the items as each selected
    person."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(
        ...,
        description=(
            "The namespace or collection the documents live in; a person's own "
            "(personal-…, single sign-on u-<name>-<hash>, col-me-…, or one claimed at "
            "sign-up) is refused."
        ),
    )
    name: str = Field(
        ...,
        description="Source name: 2-32 lower-case letters, digits, - or _, starting with a "
        "letter; trimmed and lower-cased.",
    )
    kind: str = Field(
        ...,
        description="The source kind: `gdrive` (a shared-folder store), `linear` (a project "
        "tracker's project documents), `notion` (a page store's pages and databases), "
        "`recording` (Zoom recording transcripts) or `slack` (public Slack channels, read "
        "with an internal app's bot token). Meet transcripts and notes use `gdrive`.",
    )
    items: list[dict[str, Any]] | None = Field(
        None, max_length=MAX_ITEMS, description=_ITEMS_DESCRIPTION
    )
    links: list[_Link] | None = Field(None, max_length=MAX_ITEMS, description=_LINKS_DESCRIPTION)
    config: dict[str, Any] | None = Field(
        None,
        description="What the source reads in the form that names ids per kind, instead of "
        "items or links; gdrive: {folder_ids: [1-20 folder ids], include: [docs, slides, pdf, "
        "pptx, docx] (default all but docx)}; linear: {project_ids: [1-20 project ids, "
        "UUIDs]}; notion: {page_ids: [...], database_ids: [...]} (1-20 ids in all); "
        "recording (config only): {provider: zoom, ids: [1-20 meeting ids]}.",
    )
    include: list[str] | None = Field(
        None,
        description="gdrive with items or links: the file kinds read, of docs, slides, pdf, "
        "pptx, docx (default all but docx).",
        fail_fast=True,
    )
    credential_mode: Literal["shared", "connected", "crawl"] = Field(
        "shared",
        description=(
            "Use shared credentials, your connected account, or approved Workspace delegation."
        ),
    )
    crawl_options: KnowledgeSourceCrawlOptions | None = Field(
        None,
        description="Crawl only: delegation identity and explicit people or groups; default none.",
    )
    credential: str = Field(
        "",
        description="The source's read-only credential (gdrive: a service account's JSON key, "
        "with the folders shared to the account read-only; linear: a read-only API key of an "
        "account that sees the projects; notion: an integration token with read content "
        "access, the pages and databases shared to it; recording: a server-to-server app's "
        "{account_id, client_id, client_secret} with read-only "
        "scopes; slack: the bot token (xoxb-…) of an internal app with channels:history and "
        "channels:read, optionally users:read, users:read.email and reactions:read, and no "
        'other scope, bare or as {"bot_token": "xoxb-…"}); stored encrypted, never returned.',
    )
    mine_decisions: bool = Field(
        True,
        description="Shared credential only: whether the sync worker mines the source's "
        "documents for decisions; false writes the documents and mines none. Default true. "
        "A connected or crawl source is mirrored and never mined.",
    )
    repo: str = Field(
        "",
        max_length=256,
        description="Shared credential only: the repository the source's documents describe "
        "(a repository id, `owner/name` or a remote URL you read); each document is tagged "
        "with it, so the names it writes as code become anchors there. Default none.",
    )
    members_notified: bool = Field(
        False,
        description="slack only: true says the person adding the source posted the notice (the "
        "dry run's `notice`) in each channel; required for a slack source unless dry_run, "
        "recorded in the audit log with the caller and time, and refused on MCP: a person "
        "gives it.",
    )
    backfill_days: int | None = Field(
        None,
        ge=0,
        le=MAX_BACKFILL_DAYS,
        description="slack only: how many days before each channel is added its threads are "
        "also read, 0-365; default 30; fixed once the source is added, and used for channels "
        "added later. A thread is read when its first message is inside the window; one "
        "started earlier is never read, even when people reply to it later.",
    )
    retention: SourceRetentionInput | None = Field(
        None,
        description="Shared credential only: retention in force before the source's first "
        "sync pass; default none.",
    )
    recording_links: bool = Field(
        default=False,
        description="Recording source only: whether citations of its transcripts carry the "
        "meeting's Zoom share link with no passcode; default false. The dashboard's form "
        "sends true.",
    )
    dry_run: bool = Field(False, description="Probe and write nothing.")


class KnowledgeSourceAddOutput(BaseModel):
    # Crawl only: checked scope and keyed-subject proof; None for another credential mode.
    crawl_proof: KnowledgeSourceCrawlProof | None = None
    # The registered source's name, normalised.
    name: str
    # The source kind, normalised.
    kind: str
    # The namespace the source was registered on.
    namespace: str
    # The items as stored; [] for a recording source.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The config in the form that names ids per kind, or {} when an item has no place in it.
    config: dict[str, Any] = Field(default_factory=dict)
    # What the probe with the credential found.
    probe: KnowledgeSourceProbe = Field(default_factory=KnowledgeSourceProbe)
    # True when the call only probed.
    dry_run: bool = False
    # Who reads the source's copies; None from a build that does not state it.
    access_rule: KnowledgeSourceAccessRule | None = None
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    # Slack only: each channel with its name and status; a real add also says when
    # reading started. [] for other kinds.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack only: how many days before each channel is added its threads are also read;
    # None for other kinds.
    backfill_days: int | None = None
    notice: str = Field(
        default="",
        description="slack only: the notice to post in each channel before members_notified is "
        "sent: what Loom reads, who can see it, how long it is kept and how to exclude a "
        "thread. '' for other kinds, and when it could not be built.",
    )
    recording_links: bool = Field(default=False, description=_RECORDING_LINKS)


class KnowledgeSourceUpdateInput(BaseModel):
    """Add items to a registered document source or remove them, change a gdrive
    source's file kinds, turn a shared source's decision mining on or off
    (`mine_decisions`), or a recording source's recording links (`recording_links`,
    turned on with `confirm`). A namespace admin may for a shared source, and its owner, with
    writer, for a connected one. The added items are probed with the source's credential
    or its owner's connection (every one, or the 20 given last) before anything is
    stored, and a changed `include` probes the file items the source keeps; a probe that
    fails stores nothing. Removing every item is refused: remove the source instead. A
    crawl update requires org and namespace administration and reapproves its exact
    selectors, items and credential for a fresh generation; it probes the delegation,
    not the items, which each sync pass checks as each selected person. `paused` alone
    pauses or resumes a worker source, the only change this operation makes to one: a source
    worker's registration for its owner, with writer, or a namespace admin, and a source
    assigned to a worker subject for the subject that assigned it
    (SOURCE_MANAGED_BY_REGISTRANT for anyone else), whose resume also needs admin."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    add_items: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description="Items to add, of the forms add takes; one of the same type and id "
        "replaces the stored one, and a folder of the id of a shared drive the source keeps "
        "or is given adds nothing.",
    )
    add_links: list[_Link] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description=(
            "Links to add, read as items; a link to something the source holds names it as "
            "held (a recursive folder, a drive at its root), and an add_items entry for the "
            "same thing wins."
        ),
    )
    remove_items: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description=(
            "Items to remove, matched by type and id (a filter by its fields); a folder "
            "entry also removes a shared drive of the same id the source holds. One the "
            "source does not hold is refused (BAD_CONFIG), so a retry after a timeout "
            "inspects the source first."
        ),
    )
    remove_links: list[_Link] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description=(
            "Links to remove, read as items; a folder link also removes a shared drive of "
            "the same id the source holds."
        ),
    )
    crawl_options: KnowledgeSourceCrawlOptions | None = Field(
        None,
        description="Crawl only: replace the explicit delegation selectors; default unchanged.",
    )
    include: list[str] | None = Field(
        None,
        description="gdrive only: the new file kinds read, of docs, slides, pdf, pptx, docx; "
        "default unchanged.",
        fail_fast=True,
    )
    mine_decisions: bool | None = Field(
        None,
        description="Shared source only: whether the sync worker mines the source's "
        "documents for decisions; default unchanged. false stops mining from the next "
        "document and leaves the decisions already mined; true is refused (BAD_CONFIG) for "
        "a mirrored source and for one assigned to a worker subject, which are never mined.",
    )
    paused: bool | None = Field(
        None,
        description="Worker source only: true pauses it and false resumes it; default "
        "unchanged. Sent with no other change; refused (BAD_CONFIG) for any other source.",
    )
    repo: str | None = Field(
        None,
        max_length=256,
        description="Shared source only: the repository its documents describe, as add takes "
        "it; '' clears it and None keeps it. Its live documents are tagged again over the "
        "next sync passes, their text untouched.",
    )
    members_notified: bool | None = Field(
        None,
        description="slack only: true says the caller posted the notice in each channel "
        "added or read again; required with add_items, add_links or read_again on a slack "
        "source (without it the call checks the channels and answers the notice, writing "
        "nothing), recorded in the audit log, and refused on MCP: a person gives it.",
    )
    read_again: list[str] = Field(
        default_factory=list,
        max_length=MAX_SLACK_CHANNELS,
        description="slack only: channel ids the source holds to check and read again from "
        "now, each with its backfill_days before; after a channel turned private, was shared, "
        "deleted, archived or the app was removed. Needs members_notified.",
    )
    recording_links: bool | None = Field(
        default=None,
        description="Recording source only: whether citations of its transcripts carry the "
        "recording's Zoom share link with no passcode; default unchanged. Turning it on needs "
        "confirm equal to the source's name and adds links over the next sync passes; "
        "turning it off stops serving them at once.",
    )
    confirm: str = Field(
        default="",
        max_length=200,
        description="The source's name, to confirm a change that exposes or lets content "
        "back in (turning recording links on).",
    )


class KnowledgeSourceUpdateOutput(BaseModel):
    # Crawl only: checked scope and keyed-subject proof; None for another credential mode.
    crawl_proof: KnowledgeSourceCrawlProof | None = None
    # The source updated.
    name: str
    # The source's items as now stored.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The config in the form that names ids per kind, or {} when an item has no place in it.
    config: dict[str, Any] = Field(default_factory=dict)
    # The items this call added.
    added: list[dict[str, Any]] = Field(default_factory=list)
    # The items this call removed, as the source held them.
    removed: list[dict[str, Any]] = Field(default_factory=list)
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    # What the probe of the added items found, or with none added, of the kept file items
    # a changed `include` probes; nothing checked when neither ran.
    probe: KnowledgeSourceProbe = Field(default_factory=KnowledgeSourceProbe)
    copies: str = Field(default="", description=_COPIES)
    copies_withheld_at: str = Field(
        default="",
        description="With `copies` `expiring`: when the paused source's copies stop being "
        "served unless it is resumed and verified first, ISO UTC; '' otherwise.",
    )
    copies_delete_at: str = Field(
        default="",
        description="With `copies` `expiring`: when the paused source's copies are deleted "
        "unless it is resumed and verified first, ISO UTC; '' otherwise.",
    )
    # Slack only: each channel as now stored, with its name, status and when reading
    # started; [] for other kinds.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack only: the notice to post in each channel as it reads after the update, so a
    # client can tell when it changed; '' for other kinds, and when it could not be built.
    notice: str = ""
    recording_links: bool = Field(
        default=False,
        description="Recording source only: whether citations of its transcripts carry the "
        "meeting's Zoom share link with no passcode, as in force after the call; false for "
        "other kinds.",
    )


class KnowledgeSourceParseLinksInput(BaseModel):
    """Read pasted links as a source's items, with no request to any store and
    nothing written: each link answers its kind and item, or why it is unreadable.
    Any reader of the namespace may."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source would live in.")
    links: list[_Link] = Field(
        ..., min_length=1, max_length=MAX_ITEMS, description=f"1-{MAX_ITEMS} links."
    )


class KnowledgeSourceParsedLink(BaseModel):
    # The link as given.
    link: str
    # The source kind that reads it (gdrive, notion, linear); '' when unreadable.
    kind: str = ""
    # The item it names; {} when unreadable.
    item: dict[str, Any] = Field(default_factory=dict)
    # Why the link names no item (another host, no id, a spreadsheet, a single
    # issue); '' when it does.
    unreadable: str = ""


class KnowledgeSourceParseLinksOutput(BaseModel):
    # Each link, in the order given.
    links: list[KnowledgeSourceParsedLink] = Field(default_factory=list)


class KnowledgeSourceInspectInput(BaseModel):
    """One document source: its items, sync state, documents and who reads its copies.
    The documents are the 200 most recently ingested. Any reader of the namespace may;
    the credential is never returned."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")


class KnowledgeSourceDocument(BaseModel):
    # The document's address in loom.documents (the source's own link to it).
    source_uri: str
    # The document's title.
    title: str = ""
    # The source's own revision stamp of the ingested copy.
    source_revision: str = ""
    # When the copy was ingested, ISO UTC.
    ingested_at: str = ""
    # The upstream's id of the document, as an exclusion of it would keep it: the id
    # the copy's metadata names, else the address; '' for a mirrored source's document.
    document_id: str = ""
    # Whether a legal hold preserves the document, and which ("H-7"); namespace admins
    # only.
    on_hold: bool | None = None
    hold_ids: list[str] | None = None
    item_time: str = Field(
        default="",
        description="The document's source date, ISO UTC (a meeting's start, a file's last "
        "change); '' when unknown or, for a mirrored source, before its turn map exists.",
    )
    time_precision: str = Field(
        default="",
        description="Its turn map's precision: turn, marker or section; '' with no map (as "
        "for a document that is no meeting or chat) or for a caller not shown the source's "
        "details.",
    )

    @model_serializer(mode="wrap")
    def _omit_hold_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), HOLD_FIELDS)


class KnowledgeSourceExclusion(BaseModel):
    # The address of the copy that was excluded: what `remove` of
    # `knowledge.source.exclude` names to let the document back in.
    source_uri: str
    # The upstream's id of the document; for a source that reads the upstream itself,
    # the address.
    document_id: str = ""
    # The copy's title when it was excluded.
    title: str = ""


class SourceDecisions(BaseModel):
    """Decisions mined from a source's live documents, by what a removal would do."""

    unfrozen: int = 0
    frozen: int = 0


class KnowledgeSourceInspectOutput(BaseModel):
    # The source's name.
    name: str
    # The source's kind.
    kind: str
    # The registration's credential class; never the credential or account identity.
    credential_mode: str = "shared"
    # Whether the caller is this source's canonical owner: a connected source's, or a
    # source worker's registration's in a declared session (the caller the answer shows
    # `worker.connection_id`). False when that cannot be verified and for a source
    # assigned to a worker subject. Its private details may still be withheld (no items,
    # empty sync).
    owned_by_caller: bool = False
    # Whether a worker source is paused: a registration takes no sync pass and serves no
    # copy, an assigned source is not claimed by its worker subject. False for any other
    # source.
    paused: bool = False
    # Namespace-wide or checked mirrored document access.
    access: str = "namespace"
    # Crawl selectors, only for a current org and namespace administrator.
    crawl_options: dict[str, Any] = Field(default_factory=dict)
    # Who connected a connected source: answered to its owner whose standing holds and
    # to an administrator of the namespace; '' to anyone else, with sign-in off, and
    # for every other source.
    owner_subject: str = ""
    # The things the source reads; [] for a recording source.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The source's config in the form that names ids per kind, or {} when an item
    # has no place in it; never a credential.
    config: dict[str, Any] = Field(default_factory=dict)
    # Token subject of whoever added it (a connected source's owner); '' with auth off.
    created_by: str = ""
    # When it was added, ISO UTC.
    created_at: str = ""
    # The source's sync state: a waiting request and the last pass.
    sync: KnowledgeSourceSync = Field(default_factory=KnowledgeSourceSync)
    # The source's live documents, most recently ingested first, at most 200.
    documents: list[KnowledgeSourceDocument] = Field(default_factory=list)
    # Who reads the source's copies; None from a build that does not state it.
    access_rule: KnowledgeSourceAccessRule | None = None
    # Whether the read check holds a current listing of the provider's permissions
    # (`fresh`, `stale` or `unknown`), to a connected source's owner and, for a source no
    # person owns, the namespace's administrators; '' to anyone else. `stale`: it holds
    # none, so nobody reads the copies, one code for any cause; `unknown`: the state
    # could not be read. The owner is answered while their standing holds; an
    # administrator, for a shared or crawl source whose copies those permissions decide.
    # '' is also what sign-in off and a source with no such state answer, so it confirms
    # nothing.
    permission_evidence: str = ""
    # The subject whose token syncs a source assigned to a worker subject; '' for every
    # other source.
    worker_subject: str = ""
    # The reader an assigned source's worker subject runs; '' for every other source.
    reader: str = ""
    # The subject that assigned the source, which alone changes it; '' for every other
    # source.
    managed_by: str = ""
    # The documents an assigned source keeps, at most; 0 for every other source.
    max_documents: int = 0
    # The start of the `source_uri` of every copy an assigned source keeps,
    # `source-doc:<source id>:`: a search's `uri_prefix` for that source alone, and with
    # the SHA-256 hex of a document id a copy's address; '' for every other source.
    uri_prefix: str = ""
    # Whether the sync worker mines the source's documents for decisions; false for a
    # shared source with mining turned off, and for a mirrored source and one assigned
    # to a worker subject, which are never mined.
    mine_decisions: bool = False
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    # A source worker's registration: how it reads and what it runs on; None for every other
    # source.
    worker: KnowledgeSourceWorker | None = None
    # The assignment of a source assigned to a worker subject, as the subject that
    # assigned it wrote it; None for any other caller and every other source.
    assignment: KnowledgeSourceAssignment | None = None
    # The documents the source's exclusion list keeps out of it, in the order they
    # were excluded, at most 1,000; [] for a list that cannot be read.
    exclusions: list[KnowledgeSourceExclusion] = Field(default_factory=list)
    # Slack only, to a caller shown the items: each channel with its name, status and
    # when reading started; [] otherwise.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack only, to a caller shown the items: how many days before each channel was added
    # its threads are also read; None otherwise.
    backfill_days: int | None = None
    # Slack only, to a caller shown the items: the notice to post in each channel, as it
    # reads for the source now; '' otherwise, and when it could not be built.
    notice: str = ""
    # Legal holds, answered to a namespace admin only: whether a hold names the source
    # (its documents can't be deleted or moved), the holds that name it ("H-7"), how
    # many of its documents any hold preserves (by the source or by address), and per
    # cause the deletions of its documents that wait on a hold.
    on_hold: bool | None = None
    hold_ids: list[str] | None = None
    documents_on_hold: int | None = None
    deferred_deletions: dict[str, int] | None = None
    # Source retention (docs/architecture/source-governance.md); a source whose copies live
    # elsewhere takes none and answers the defaults.
    retention_days: int = Field(
        0, description="Days after an item's own time its copy is deleted for good; 0: none."
    )
    retention_scope: str = Field(
        "",
        description="What retention reaches: discussions or all; '' for a source that takes "
        "no retention.",
    )
    effective_retention: EffectiveRetention | None = Field(
        None,
        description="The retention that deletes the source's documents first: its own, its "
        "namespace's or its org's; null: none.",
    )
    retention_unknown_time: int = Field(
        0,
        description="Documents in scope with no item time, which retention never deletes, "
        "as of the source's last governance pass.",
    )
    retention_pending: int = Field(
        0,
        description="Documents past retention and not deleted yet, as of the source's last "
        "governance pass; held documents count for namespace admins only.",
    )
    pending_changes: list[PendingChange] = Field(
        default_factory=list,
        description="Confirmed changes that delete the source's documents when their hour "
        "has passed; previous, next and confirmed_by for namespace admins only.",
    )
    retention_unreadable: bool = Field(False, description=_RETENTION_UNREADABLE)
    recording_links: bool = Field(default=False, description=_RECORDING_LINKS)
    participants: _PARTICIPANTS = Field(default="", description=_SOURCE_PARTICIPANTS)
    missing_scope: str = Field(default="", description=_MISSING_SCOPE)
    time_precision_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Meeting and chat documents of the source by the time precision of their "
        "turn map: turn, marker, section, and pending for those with no map (an older build's "
        "transcript the backfill has not reached, or a document whose map write failed); {} "
        "for a source with none, for a caller not shown its details, and for a mirrored "
        "source, whose documents are counted for nobody.",
    )
    # Decisions mined from this source's documents that the cascade retired, deleted for
    # good or kept after their document was removed.
    cascade: CascadeCounts = Field(default_factory=CascadeCounts)
    # Decisions mined from this source's live documents: those a removal would retire or
    # delete, and those a person stands behind that would stay. Approximate: a row a
    # person edited counts as unfrozen here; knowledge.inspect `decisions_of` is exact.
    decisions: SourceDecisions = Field(default_factory=SourceDecisions)

    @model_serializer(mode="wrap")
    def _omit_hold_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), HOLD_FIELDS)


class KnowledgeSourceCheckInput(BaseModel):
    """Probe a registered document source with its stored credential or its owner's
    connection now (a check of every item, or of the 20 added last, and a listing),
    nothing written. A namespace admin may; a connected owner may also check their own
    source. An administrator checking another person's connection receives source-level
    standing only. A crawl check requires org and namespace administration and proves
    delegated scope standing without returning item titles or counts."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")


class KnowledgeSourceCheckOutput(BaseModel):
    # The source checked.
    name: str
    # False when the probe failed; `summary` says why.
    reachable: bool = True
    # Documents the source lists now: the first page, 1000 at most, of the folders, of
    # each shared drive and of each filter, and each file item (gdrive); at most 1000
    # (recording); each project's first page (linear); the listed pages and the first
    # 100 pages of each of up to three databases (notion).
    documents: int = 0
    # True when more documents match than were listed, so `documents` is a lower bound.
    more: bool = False
    # Up to five document titles, most recently changed first.
    sample: list[str] = Field(default_factory=list)
    # Items the probe checked: every item while there are at most 20, else the 20
    # added last.
    checked: int = 0
    # True when the source holds more items than were checked.
    sampled: bool = False
    # One line: what was found, or why it failed; for slack how many channels are readable
    # and why the others are not, in words.
    summary: str = ""
    # When the probe ran, ISO UTC.
    checked_at: str = ""
    # Slack only: every channel probed, with the name and status Slack answered;
    # `read_from` ''. A channel's state never makes a slack source unreachable.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack: `available` when the token holds users:read and users:read.email (members'
    # names and emails); recording: `available` when it reads past meetings'
    # participants; else `unavailable`; '' for other kinds.
    participants: _PARTICIPANTS = ""
    # With `participants` `unavailable`: the scope the token lacks (Slack: the first of
    # the two).
    missing_scope: str = ""


class KnowledgeSourceRotateInput(BaseModel):
    """Replace a registered document source's credential. A namespace admin may;
    the new credential is probed first, and a probe that fails stores nothing. A
    crawl credential requires current org and namespace administration and a
    fresh exact-source delegation approval."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    credential: str = Field(
        ...,
        description="The replacement credential, of the same form as add's; stored "
        "encrypted, never returned.",
    )


class KnowledgeSourceRotateOutput(BaseModel):
    # Crawl only: checked scope and keyed-subject proof; None for another credential mode.
    crawl_proof: KnowledgeSourceCrawlProof | None = None
    # The source whose credential was replaced.
    name: str
    # What the probe with the new credential found.
    probe: KnowledgeSourceProbe = Field(default_factory=KnowledgeSourceProbe)
    # When the credential was replaced, ISO UTC.
    rotated_at: str = ""


class KnowledgeSourceRemoveInput(BaseModel):
    """Retire a registered document source: its registry row goes inactive and its
    credential is cleared. A namespace source's documents stay; with `delete_documents`
    true the request to retire them is recorded on the row, and the sync worker retires
    them over its next passes. With `delete_documents` true it also takes a source
    already retired (removed keeping its documents, or retired with its namespace), so
    those documents can still go; without it such a source answers SOURCE_NOT_FOUND. A
    namespace admin may, a connected or worker source's owner with writer, and for a
    crawl source only an admin who also holds the org-wide role; `confirm` must equal
    the name. A worker source keeps its stored registration. A mirrored source, a
    worker source included, always queues retirement of its own copies, regardless of
    `delete_documents`, and answers no document count. A crawl source an offline restore
    retired answers CREDENTIAL_REFUSED: the restore already queued its copies. A source
    assigned to a worker subject is removed only by the subject that assigned it or by
    a platform admin (SOURCE_MANAGED_BY_REGISTRANT for anyone else, a namespace
    administrator included). Its copies always go: the call retires them for up to 20
    seconds, answers how many are still live in `documents_pending`, and the retirement
    worker retires the rest."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    confirm: str = Field(..., description="Type the source name to confirm.")
    delete_documents: bool = Field(
        False,
        description=(
            "Retire a namespace source's documents (default keep); implied for a mirrored "
            "source and for one assigned to a worker subject."
        ),
    )


class KnowledgeSourceRemoveOutput(BaseModel):
    # The source retired.
    name: str
    # Live documents still to be retired: a namespace source's with `delete_documents`
    # (zero without it), and an assigned source's copies the call did not retire itself;
    # always zero for a mirrored source because its counts are withheld. That includes a
    # worker source in a mirror.
    documents_pending: int = 0
    # With `delete_documents`: the source's live documents a legal hold preserves. They
    # stay until the hold is released, then are retired. Zero without it.
    documents_on_hold: int = 0
    copies: str = Field(default="", description=_COPIES)


class KnowledgeSourceExcludeInput(BaseModel):
    """Keep documents of one source out of it, or let them back in. `add` and `remove`
    name documents by address, the `source_uri` of the source's copy, 1 to 100 over both
    lists. Each address in `add` must hold a live copy of this source, or be on the
    list already: the copy is retired at once. `remove` drops entries and records a full
    sync request, so the documents return at the source's next full sync pass. The list
    holds at most 1,000 documents and 256 KiB. A call on a list that cannot be read writes it
    again from `add` alone. It serves a source whose copies live in the namespace itself.
    One assigned to a worker subject stores a listed document no more, and only the
    subject that assigned it or a platform admin may change its list
    (SOURCE_MANAGED_BY_REGISTRANT for anyone else). One every reader of the namespace
    reads is changed by a namespace admin, and the sync worker stores a listed document
    no more."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    add: list[_Link] = Field(
        default_factory=list,
        max_length=MAX_ADDRESSES,
        description="Addresses (`source_uri`) of the source's copies to exclude; default none.",
    )
    remove: list[_Link] = Field(
        default_factory=list,
        max_length=MAX_ADDRESSES,
        description="Addresses of excluded documents to let back in; default none.",
    )


class KnowledgeSourceExcludeOutput(BaseModel):
    # The source the list belongs to.
    name: str
    # How many documents the list holds now.
    excluded: int = 0
    # The addresses of the copies this call retired.
    retired: list[str] = Field(default_factory=list)


class KnowledgeSourceSyncNowInput(BaseModel):
    """Record a request to sync one document source in its sync state. Nothing is
    fetched on the request. The request worker starts the sync pass of a source shared
    with the whole namespace within a minute, once
    `knowledge_source_sync_request_gap_seconds` have passed since its last sync pass
    (`starts_after`); the sync worker starts its next round with every other source, and
    with one whose last sync pass did not end ok. The sync pass has finished once
    `sync.requested_at` is empty again. A
    namespace admin may, a connected source's owner with writer, and for a crawl source
    only an admin who also holds the org-wide role. A source assigned to a worker
    subject takes the request from any writer of the namespace, one waiting at a time:
    the worker's next claim starts the sync pass. A source worker's registration that
    keeps copies takes it from its owner, with writer, or a namespace admin, one waiting
    at a time: its next sync pass in the sync worker's round reads every selected
    resource once, `full` is ignored, and a `live` one stores nothing to refresh
    (BAD_CONFIG). A paused worker source of either kind answers SOURCE_PAUSED.
    `accept_absent` accepts the retirement an assigned source's sync pass held
    (`sync.absent_held`): it always records a
    request of its own, in place of one that waits, and only the subject that assigned
    the source or a platform admin may send it (SOURCE_MANAGED_BY_REGISTRANT for anyone
    else)."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    full: bool = Field(
        False,
        description="Ask for a sync pass that lists every document, not only those changed "
        "since the last sync pass.",
    )
    accept_absent: bool = Field(
        False,
        description="Ask for a full sync pass that may retire every copy the source's "
        "listing no longer names, whatever share of the source they are: the one sync pass "
        "that starts with this request. Default false. A source that is not assigned to a "
        "worker subject holds no retirement and takes it as `full`.",
    )


class KnowledgeSourceSyncNowOutput(BaseModel):
    # The source the request was recorded for.
    name: str
    # Whether this deployment runs the sync worker; false: the request waits until it does.
    # Always true for a source assigned to a worker subject, which that subject syncs. For
    # a source worker's registration it also needs the deployment to keep worker copies.
    enabled: bool = False
    starts_after: str = Field(
        "",
        description="The earliest time the request worker starts this source's sync pass, "
        "ISO UTC; empty when the request waits for the sync worker's next round (a source "
        "that is not shared with the whole namespace, or one whose last sync pass did not "
        "end ok).",
    )
    copies: str = Field(default="", description=_COPIES)


class KnowledgeSourceAssignedItem(BaseModel):
    # The account host's opaque id of one document, or of the one container of a `listed`
    # source; shown to every reader of the namespace, so never a secret.
    id: str = Field(..., max_length=MAX_ITEM_ID_BYTES)


class KnowledgeSourceWorkerAssignInput(BaseModel):
    """Assign a document source to a worker subject, or change that assignment: the
    subject's own token then syncs the source into this namespace, where every reader of
    the namespace reads its copies. A namespace administrator other than the worker
    subject assigns, and the subject's kind decides the namespace
    (SOURCE_WORKER_NAMESPACE): an agent's subject syncs only the agent's own namespace;
    any other subject, a service account that runs a worker for a team, syncs only a
    shared namespace, one that is no agent's own and takes a shared source. Only a
    service account calling as itself is ever given a sync pass, so a source that names
    a person is accepted and never synced. The assignment names a reader, the host's id
    of a connection and the documents; its own fields hold no address, tool name or
    credential, which the host's tool channel adds, and an item id is the host's opaque
    id, shown to every reader of the namespace. A call that changes nothing writes
    nothing. Only the subject that assigned the source changes it
    (SOURCE_MANAGED_BY_REGISTRANT); another worker subject, reader or connection is a
    remove and a new assignment (SOURCE_REPLACED), under another name or, once the
    removed source's copies are retired, the same one: until then the name answers
    SOURCE_RETIRING. Refused while the agent has lent its namespace to another agent
    (SOURCE_WORKER_NAMESPACE_SHARED)."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(
        ...,
        description="The namespace the copies live in: the agent's own, or a shared one "
        "for a subject that is no agent's.",
    )
    name: str = Field(..., max_length=64, description="The source name, unique in the namespace.")
    worker_subject: str = Field(
        ...,
        max_length=256,
        description="The subject whose token syncs the source: an agent's "
        "(sa:<trust>:<agent>), or a service account's that is no agent's.",
    )
    reader: str = Field(
        ...,
        max_length=32,
        description="The reader the worker runs: a lower-case letter, then letters, digits or _.",
    )
    ref: str = Field(
        ...,
        max_length=64,
        description="The host's id of the connection: lower-case letters, digits and -.",
    )
    generation: int = Field(..., description="The connection's generation at the host, from 1.")
    profile_digest: str = Field(
        ..., max_length=64, description="The approved reader profile's SHA-256, 64 hex digits."
    )
    selection: str = Field(
        ...,
        max_length=16,
        description="`selected`: the items are the documents; `listed`: the one item is a "
        "container the worker lists on each pass.",
    )
    changed_since: bool = Field(
        False, description="Ask the container only for what changed since the last pass."
    )
    items: list[KnowledgeSourceAssignedItem] = Field(
        ...,
        max_length=MAX_ASSIGNED_ITEMS,
        description=f"1-{MAX_ASSIGNED_ITEMS} distinct ids of at most {MAX_ITEM_ID_BYTES} bytes "
        "for `selected`, or one container id for `listed`; every reader of the namespace "
        "is shown them, so never a secret.",
    )
    max_documents: int = Field(
        DEFAULT_MAX_DOCUMENTS,
        description="The documents the source keeps, at most; from 1 to the deployment's "
        "LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS.",
    )
    paused: bool = Field(False, description="Keep the assignment and stop its sync.")


class KnowledgeSourceWorkerAssignOutput(BaseModel):
    # The source assigned.
    name: str
    # The registration's id: the same across changes, new after a remove.
    source_id: str
    # Whether this call made the source.
    created: bool = False
    # Whether this call wrote a row; false when the assignment was already as sent.
    changed: bool = False


class KnowledgeSourceWorkerAssignPreviewInput(KnowledgeSourceWorkerAssignInput):
    """Preview an assignment of a document source to a worker subject and write nothing.
    Send the exact input of knowledge.source.worker_assign: the call makes every check
    the assignment makes, answers the refusal the assignment would, and otherwise says
    who will read the source's copies, whether a copy is stored, whether documents that
    match later are included and how many items are named. It takes no lease, so it
    describes the moment it read: the assignment makes every check again."""


class KnowledgeSourceWorkerAssignPreviewOutput(BaseModel):
    # The source's name as the assignment would store it.
    name: str
    # The stored source's id when the assignment would change it or leave it as it is;
    # '' when it would make the source, whose id the assignment makes.
    source_id: str = ""
    # Whether the assignment would make the source.
    created: bool
    # Whether the assignment would write a row; false when the stored assignment is
    # already as sent.
    changed: bool
    # Who will read the copies, as knowledge.source.list and knowledge.source.inspect
    # then answer it for the source.
    access_rule: KnowledgeSourceAccessRule
    # Whether a copy of each document is stored; true for an assigned source.
    stores_copy: bool
    # Whether documents the items do not name now are included later: true for `listed`,
    # whose container the worker lists on each pass; false for `selected`.
    includes_later_matches: bool
    # How many items the assignment names.
    item_count: int
