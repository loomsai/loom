"""Wire models of `knowledge.source.worker.*`: the ops a worker subject opens and
closes one turn of one assigned document source with, and reads and uploads the source's
copies inside it. No model carries a credential, and no validation error echoes an
input: a claim is a bearer secret for one turn, and a payload is a document's text."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from server.knowledge.domain.assigned_source import MAX_ITEM_ID_BYTES
from server.knowledge.domain.source_exclusions import MAX_ENTRIES
from server.knowledge.domain.source_worker_observations import (
    MAX_PAYLOAD_CHARS,
    MAX_TAG_CHARS,
    MAX_TAGS,
    MAX_TITLE_CHARS,
)
from server.knowledge.domain.source_worker_schedule import MAX_CHECKPOINT_BYTES

_PRIVATE = ConfigDict(hide_input_in_errors=True)
STORED_PAGE_MAX = 500  # not a setting: the stored op's wire contract


class KnowledgeSourceWorkerClaimInput(BaseModel):
    """Ask for one turn of one document source assigned to the calling worker subject.
    Only a service account calling as itself is answered with a turn; any other caller,
    and a subject no source is assigned to, is answered `none`. An agent's subject is
    offered the sources of its own namespace; any other subject is offered the sources
    that name it across the org, 2,000 at most, in the namespaces where its token holds
    the writer role. The answer names the source due longest whose reader and profile
    digest the call lists, with a `claim` that proves the turn to
    `knowledge.source.worker.commit` until the turn ends: by its last commit, by its age,
    or by any rewrite of the source's registration."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    readers: list[str] = Field(
        ...,
        min_length=1,
        max_length=16,
        description="The readers this worker runs, 1-16 names; a source of another reader "
        "is not offered.",
    )
    profile_digests: list[str] = Field(
        ...,
        min_length=1,
        max_length=64,
        description="The SHA-256 digests of the reader profiles this worker holds, 1-64; a "
        "source approved on another profile is not offered.",
    )


class KnowledgeSourceWorkerItem(BaseModel):
    # The account host's opaque id of one document, or of the one container of a `listed`
    # source.
    id: str


class KnowledgeSourceWorkerTurn(BaseModel):
    """The source a claimed turn syncs, as its assignment registered it."""

    # The namespace the source's copies live in, and its name there.
    namespace: str
    name: str
    # The registration's id.
    source_id: str
    # The reader to run, the host's id of the connection and that connection's generation.
    reader: str
    ref: str
    generation: int
    # The approved reader profile's SHA-256.
    profile_digest: str
    # `selected`: the items are the documents; `listed`: the one item is a container.
    selection: str
    # Whether a turn that is not `full` asks the container only for what changed.
    changed_since: bool
    items: list[KnowledgeSourceWorkerItem] = Field(default_factory=list)
    # Whether this turn lists everything: asked for, owed by age, or the registration
    # changed.
    full: bool
    # The cursor the worker's last commit stored for this registration; '' = none.
    checkpoint: str = ""
    # Documents the source may still keep.
    remaining_documents: int = 0
    # The host's ids of the documents on the source's exclusion list, as this claim
    # read it: the turn skips them, and an upload of one stores nothing.
    excluded: list[str] = Field(default_factory=list, max_length=MAX_ENTRIES)


class KnowledgeSourceWorkerAttention(BaseModel):
    """A source assigned to the caller that no turn starts on until a person acts."""

    namespace: str
    name: str
    # `needs_reconnect`, `blocked` or `revoked`.
    status: str
    # The error code a `blocked` source ended on; '' for another status.
    reason: str = ""


class KnowledgeSourceWorkerClaimOutput(BaseModel):
    # `claimed`: a turn is the caller's; `none`: nothing to do now.
    status: str
    # With `none`: seconds until the caller's next source is due, 15 at least and the
    # deployment's sync interval at most.
    retry_after_s: int = 0
    # With `claimed`: the turn's proof, sent with every commit. A secret of the turn.
    claim: str = ""
    # With `claimed`: seconds until the turn ends by its age.
    turn_ends_in_s: int = 0
    # With `claimed`: the source to sync.
    source: KnowledgeSourceWorkerTurn | None = None
    # With `none`: up to 8 of the caller's sources that wait for a person.
    attention: list[KnowledgeSourceWorkerAttention] = Field(default_factory=list)


class KnowledgeSourceWorkerCounts(BaseModel):
    """What a turn did so far, in documents."""

    model_config = _PRIVATE

    listed: int = Field(default=0, ge=0, description="Documents the listing returned.")
    uploaded: int = Field(default=0, ge=0, description="Documents written: new or changed.")
    unchanged: int = Field(default=0, ge=0, description="Documents already stored as listed.")
    too_large: int = Field(default=0, ge=0, description="Documents over the size a copy may have.")
    failed: int = Field(default=0, ge=0, description="Documents the worker could not read or send.")
    over_cap: int = Field(
        default=0, ge=0, description="Documents not imported: the source is at its limit."
    )
    over_budget: int = Field(
        default=0,
        ge=0,
        description="Documents not imported: the model gateway refused the embedding call "
        "for the namespace's identity.",
    )
    absent: int = Field(
        default=0,
        ge=0,
        description="Copies the turn's complete listing no longer names, all of them: the "
        "total its `absent` observations add up to over the turn's commits; 0 until the "
        "listing completed.",
    )


class KnowledgeSourceWorkerObservation(BaseModel):
    """One document the upstream no longer serves to the source's connection."""

    model_config = _PRIVATE

    document_id: str = Field(
        ...,
        min_length=1,
        max_length=MAX_ITEM_ID_BYTES,
        description="The host's id of the document, as it was uploaded.",
    )
    kind: Literal["gone", "absent", "denied"] = Field(
        ...,
        description="`gone`: the upstream said the id no longer exists; `denied`: it "
        "refused the document to the connection; `absent`: a listing did not return it.",
    )


class KnowledgeSourceWorkerCommitInput(BaseModel):
    """Record a claimed turn's progress, and with `done` its outcome, which ends the
    turn. The claim must still be current: 409 CLAIM_LOST once the turn ran past its
    bound, the source's registration was rewritten, or for any caller but the source's
    worker subject, and nothing is written. A commit whose `seq` is not above the turn's
    last one changes nothing and answers `ok`, so a retry is safe. `observations` name
    documents the upstream no longer serves: the source's copy of each is retired before
    the checkpoint is stored. An `absent` one is accepted only in a `full` turn of a
    `listed` source, with `listing: complete`, no `error` and `counts.listed` above 0;
    anywhere else the whole commit is refused. When the turn's absent total
    (`counts.absent`, or the `absent` observations sent so far when that is larger) is
    over the deployment's `LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` of a source of 20
    copies or more, the commit's `absent` observations retire nothing, the commit is
    recorded and the answer's `absent_held` is that total, until
    `knowledge.source.sync_now` with `accept_absent` accepts the loss for one turn.
    `error: access_revoked` retires every copy of the source."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    seq: int = Field(..., ge=1, description="This commit's number in the turn, from 1, rising.")
    checkpoint: str = Field(
        "",
        max_length=MAX_CHECKPOINT_BYTES,
        description=f"The worker's cursor, at most {MAX_CHECKPOINT_BYTES} bytes; the next "
        "claim of this registration returns it.",
    )
    # What the turn did so far, in documents.
    counts: KnowledgeSourceWorkerCounts = Field(default_factory=KnowledgeSourceWorkerCounts)
    done: bool = Field(False, description="End the turn with this commit.")
    listing: Literal["complete", "partial"] = Field(
        "partial",
        description="With `done`: `complete` when the listing reached its end, `partial` "
        "when more is left for the next turn.",
    )
    error: str = Field(
        "",
        max_length=32,
        description="With `done`: why the turn failed, one of reconnect_required, "
        "tool_not_allowed, server_off, mapping_changed, rate_limited, upstream_unavailable, "
        "timeout, protocol, internal, access_revoked; '' when it did not.",
    )
    observations: list[KnowledgeSourceWorkerObservation] = Field(
        default_factory=list,
        description="Documents the upstream no longer serves, at most the deployment's "
        "`LOOM_KNOWLEDGE_SOURCE_RETIRE_DOCUMENTS_PER_PASS` (40) a commit and never more "
        "than 500; one the source holds no copy of is ignored.",
        fail_fast=True,
    )


class KnowledgeSourceWorkerCommitOutput(BaseModel):
    # `ok`: recorded, or already recorded by an earlier commit of the turn.
    status: str
    # After `done`: seconds until the source's next turn is due; 0 otherwise.
    next_due_s: int = 0
    # The registration's id.
    source_id: str = ""
    # Copies this commit retired: the accepted observations the source held a copy of,
    # and with `access_revoked` the copies retired before the answer.
    retired: int = 0
    # The turn's absent total while its `absent` observations are held, over the share
    # of the source's copies one turn may retire: none of them was retired, and the
    # turn sends no further one. 0 when none is held.
    absent_held: int = 0


class KnowledgeSourceWorkerStoredInput(BaseModel):
    """Read one page of what a claimed source holds: for each copy the host's document
    id, the revision it was uploaded at, its stored hash and whether it is searchable.
    With `document_ids` the pages hold the source's copies of those documents and no
    other: a document the source holds no copy of is left out. No document text is
    answered. The claim must be current: 409 CLAIM_LOST otherwise, and for any caller
    but the source's worker subject."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    after: str = Field(
        "", max_length=64, description="The `next` of the page before; '' for the first page."
    )
    limit: int = Field(
        STORED_PAGE_MAX,
        ge=1,
        le=STORED_PAGE_MAX,
        description=f"Copies a page holds at most, 1-{STORED_PAGE_MAX}; a page also stops "
        "at 1,000,000 bytes.",
    )
    document_ids: list[
        Annotated[str, StringConstraints(min_length=1, max_length=MAX_ITEM_ID_BYTES)]
    ] = Field(
        default_factory=list,
        max_length=STORED_PAGE_MAX,
        description=f"The host's ids of the documents to answer the copies of, at most "
        f"{STORED_PAGE_MAX}; empty for every copy of the source.",
    )


class KnowledgeSourceWorkerStoredItem(BaseModel):
    # The host's id of the document, as it was uploaded.
    document_id: str
    # The revision the copy was uploaded at.
    revision: str
    # The stored document's hash, computed by the server; opaque to the worker.
    content_sha256: str
    # Whether the copy's chunks are live: one that is not is uploaded again.
    searchable: bool


class KnowledgeSourceWorkerStoredOutput(BaseModel):
    items: list[KnowledgeSourceWorkerStoredItem] = Field(default_factory=list)
    # The `after` of the next page; '' when this page ends the source.
    next: str = ""


class KnowledgeSourceWorkerPutInput(BaseModel):
    """Upload one document of a claimed source: its text becomes the source's copy of
    `document_id`, an imported document every reader of the namespace can search. The
    claim must be current: 409 CLAIM_LOST otherwise, and for any caller but the source's
    worker subject. `status` says what happened: `stored`; `unchanged` (the stored copy
    is searchable and has this title and text: at this revision, compared with spacing,
    line breaks and compatibility characters folded, nothing is written; at another one,
    compared character for character and with the same tags, its document row alone,
    naming this revision); `too_large` (the text is over 4,000,000 bytes); `over_cap` (a
    new document, and the source is at its `max_documents`); `over_budget` (the model
    gateway refused the embedding call for the namespace's identity). Only `stored`
    embeds the text and writes chunks. 409 SOURCE_ADDRESS_TAKEN when a
    document another writer made is at the copy's address. The copy carries the three
    tags that mark it as its source's (`source-kind:design_doc`, `source:<name>`,
    `source-id:<id>`) and after them the upload's `tags`."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    document_id: str = Field(
        ...,
        min_length=1,
        max_length=MAX_ITEM_ID_BYTES,
        description=f"The host's id of the document, at most {MAX_ITEM_ID_BYTES} bytes.",
    )
    revision: str = Field(
        ...,
        max_length=MAX_ITEM_ID_BYTES,
        description=f"The host's revision of the document, at most {MAX_ITEM_ID_BYTES} bytes.",
    )
    text_sha256: str = Field(
        ...,
        pattern=r"^[0-9a-f]{64}$",
        description="The SHA-256 of the document's text as UTF-8, lower-case hex.",
    )
    title: str = Field(
        ...,
        max_length=4096,
        description=f"The document's title; stored without control characters, cut at "
        f"{MAX_TITLE_CHARS} characters.",
    )
    source_link: str = Field(
        "",
        max_length=2048,
        description="An https link to the document at the host, with no user name; '' for none.",
    )
    mime_type: str = Field(
        ...,
        pattern=r"^text/(plain|markdown)$",
        description="What the text is: text/plain or text/markdown.",
    )
    modified_at: str = Field(
        "",
        max_length=40,
        description="When the host last changed the document, ISO 8601 with an offset; "
        "'' for unknown, and not stored when before 1970 or from 2100 on.",
    )
    tags: list[Annotated[str, StringConstraints(min_length=1, max_length=MAX_TAG_CHARS)]] = Field(
        default_factory=list,
        max_length=MAX_TAGS,
        description=f"The reader's tags, at most {MAX_TAGS} of 1-{MAX_TAG_CHARS} characters "
        "each; one that starts with `source:`, `source-id:` or `source-kind:` is refused as "
        "invalid input.",
    )
    payload: str = Field(
        ...,
        max_length=MAX_PAYLOAD_CHARS,
        description="The document's text (`identity`), or base64 of one gzip member of it "
        f"(`gzip`), at most {MAX_PAYLOAD_CHARS:,} characters; a longer payload is refused as "
        "invalid input.",
    )
    payload_encoding: Literal["identity", "gzip"] = Field(
        "identity", description="How `payload` carries the text."
    )


class KnowledgeSourceWorkerPutOutput(BaseModel):
    # `stored`, `unchanged`, `too_large`, `over_cap` or `over_budget`.
    status: str
    # With `stored` and `unchanged`: the copy's address in the namespace.
    source_uri: str = ""
