"""Wire models for `namespace.tune`: drafts of the changes to the settings that create a
namespace's memories and cut and extract its documents, each with its evidence, its real
target and the write that would apply it. Nothing is applied.

And for `namespace.tune_apply`, which applies the guide and category drafts a person
selected, each named by its id, and answers what happened to each."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from server.core.input_bounds import ClosedModel
from server.identity.api.models_findings import FindingEvidence

# The settings a proposal can change. Extraction rules are drafted as the per-request
# instructions, the only place they live per writer: the operator extraction policy
# overrides every other instruction and turns off extraction's recovery passes, so it is
# never a draft's target. Documents are cut and routed by deployment settings, the only
# place either lives: the chunk size and stride (live, set by a platform admin) and the
# extractor routes (read at startup). The entity types and relation verbs extraction
# offers are the namespace's accepted ontology entries.
TuneTarget = Literal[
    "extraction_instructions.request",
    "namespace.category",
    "namespace.guide",
    "namespace.ontology",
    "settings.knowledge_chunking",
    "settings.document_extractors_json",
]


class NamespaceTuneInput(BaseModel):
    """Draft changes to a namespace's rules, categories, guide, ontology and document
    settings. The rules, categories and guide come from what its rows and the audit show,
    the ontology from its entity graph, and the chunking and extractor settings from its
    documents. Read-only: nothing is changed, and each draft names the write that would
    apply it for a person to approve."""

    org: str
    namespace: str
    # Ledger window the audit's usage checks cover, in seconds (default 7 days, 1 hour
    # to 90 days).
    window_seconds: int = Field(default=7 * 86400, ge=3600, le=90 * 86400)
    # Supporting rows cited per proposal, 1 to 20 (default 5).
    sample_limit: int = Field(default=5, ge=1, le=20)
    # Least support for a draft (default 5): live rows for a tag or key prefix, memories
    # and distinct facts for a relation verb, members for an entity type. A tag with no
    # category of its name is drafted as a category, a prefix the guide does not name
    # into the guide.
    min_rows: int = Field(default=5, ge=2, le=10_000)
    # Category drafts returned, most used tags first, 0 to 20 (default 5).
    max_category_proposals: int = Field(default=5, ge=0, le=20)
    # Ontology drafts returned of each kind, relation verbs on the most memories first,
    # 0 to 10 (default 5); at most 8 entity types.
    max_ontology_proposals: int = Field(default=5, ge=0, le=10)
    # Also draft entity types: one model call over the entities the namespace's facts are
    # most about, for the org's admin or an admin of the namespace, under its spend cap
    # (default false).
    draft_entity_types: bool = False


class TuneApply(BaseModel):
    """The ordinary write that would apply a proposal, for a person to approve."""

    # The operation, e.g. 'namespace.guide_set'; for `via` admin_route the endpoint
    # (`settings.set` is POST /v1/admin/settings.set), for `environment` the variable.
    op: str
    # How the write is made: `op`, a Loom operation; `admin_route`, a deployment admin
    # endpoint; `environment`, a setting read at startup, changed in the deployment and in
    # force once each server and worker restarts.
    via: Literal["op", "admin_route", "environment"] = "op"
    # Its arguments as the proposal would send them.
    args: dict[str, Any]
    # False when `args` is a part to merge into each call the writer makes (the
    # instructions a memory.set_from_messages request adds to its own messages).
    args_complete: bool = True
    # The role the write needs.
    required_role: str
    # What keeps the write from overwriting a change made since the draft, or that
    # nothing does.
    guard: str


class TuneEvidence(BaseModel):
    """The rows a proposal rests on and the rows it must keep working for."""

    # The audit findings the proposal answers; empty for a category, guide or ontology
    # draft, which comes from the tags, the key layout or the entity graph.
    finding_codes: list[str] = Field(default_factory=list)
    # Rows that show the problem (the sum of the drafted findings' counts, so a row two
    # checks flag counts twice), carry the tag the category would name, or state the
    # relation verb; for an entity type, the sampled entities it groups. `supporting`
    # cites up to `sample_limit` of the rows, one from each finding in turn, or the newest
    # tagged rows, or rows that state the verb; none for an entity type.
    supporting_count: int = 0
    supporting: list[FindingEvidence] = Field(default_factory=list)
    # Rows the change must keep working for: at least this many rows of the smallest
    # population the drafted checks read that none of them flagged, or the tagged rows
    # another category already holds; None when that count could not be read, or for a
    # guide or an ontology draft, which changes no stored row.
    counter_count: int | None = None
    # For a document draft, the source_uri of documents or sources that show the problem,
    # at most `sample_limit`; `supporting_count` counts them all.
    documents: list[str] = Field(default_factory=list)


class ChunkStats(BaseModel):
    """What a document sample is cut into at one chunk size and stride, by the chunker each
    document's write path uses: a text write's on its text, knowledge.ingest's on its
    stored artifact."""

    size: int
    # The step between windows the write paths use: the stride, at most the size.
    stride: int
    chunks: int
    # Characters per chunk: smallest, median, 90th percentile, largest.
    min_chars: int
    median_chars: int
    p90_chars: int
    max_chars: int
    # Sections of the sampled documents with text; a document with no heading is one.
    sections: int
    # Of those, the sections this size cuts into more chunks than their structure alone
    # makes.
    sections_cut: int
    # Tokens of the largest embedding input (the chunk's context, then its text), counted
    # with cl100k, or as 4 characters each without tiktoken.
    max_input_tokens: int
    # Chunks whose embedding input is over the embedder's input limit; null when the
    # limit is not known.
    over_input_limit: int | None = None


class ChunkingPreview(BaseModel):
    """The same document sample cut at the current values and at the proposed ones."""

    before: ChunkStats
    after: ChunkStats


class ChunkingSample(BaseModel):
    """The namespace's documents re-chunked in process at the current values: no model is
    called, nothing is written and no text is returned."""

    # The most documents sampled (namespace_tune_document_sample).
    cap: int
    # Live documents in the namespace; null when the count could not be read.
    population: int | None = None
    # Documents re-chunked, picked by a hash of their source_uri.
    documents: int
    # Picked and not re-chunked: text longer than the sample takes, an ingested document
    # whose stored artifact is too large or could not be read, or a document past
    # `load_cap`.
    unread: int
    # The most the sample loads in all, characters of text plus bytes of artifact, in
    # sample order; a document past it counts as unread.
    load_cap: int
    # The embedding model this server embeds with, and the most tokens one input to it
    # may hold (null when its provider states none Loom checks).
    embedder_model: str
    input_token_limit: int | None = None
    current: ChunkStats


class TuneProposal(BaseModel):
    # Stable for the same target and proposed value, so a reviewer can refer to it.
    id: str
    target: TuneTarget
    # The scope the change takes effect in, e.g. "namespace acme/support".
    scope: str
    # One line on what the proposal changes.
    title: str
    # Why, from the evidence, and the expected effect.
    rationale: str
    # The setting's current value ("" when none is set or the caller may not read it).
    current: str
    # The revision `current` is at, when the setting is revisioned (the guide); else None.
    current_revision: int | None = None
    # The value the proposal would set.
    proposed: str
    evidence: TuneEvidence
    # The writers whose future memories the change shapes, most rows first, at most 20
    # (`affected_agents_total` counts all): for extraction instructions and an ontology
    # entry, the agents whose rows extraction wrote; for a category or the guide, every
    # agent that wrote live rows.
    affected_agents: list[str] = Field(default_factory=list)
    # None when the namespace's writers could not be read.
    affected_agents_total: int | None = 0
    # Always "future": a setting shapes the memories written after it changes.
    effect: Literal["future"] = "future"
    # What applying it does not do to rows already stored, and the separate action that
    # would.
    historical: str
    apply: TuneApply
    # Further writes the change needs, in order after `apply`.
    apply_also: list[TuneApply] = Field(default_factory=list)
    # The write that declines the draft, for an ontology draft: the same name registered
    # as tombstoned, which no later draft proposes again; null for other drafts.
    reject: TuneApply | None = None
    # The deterministic before/after a chunking draft rests on; null for other drafts.
    preview: ChunkingPreview | None = None
    # What the proposal does not account for.
    limits: str = ""
    # Each exact name the text above says in words (an op, setting, command, code or field).
    refs: list[str] = Field(default_factory=list)


class NamespaceTuneOutput(BaseModel):
    org: str
    namespace: str
    # When the drafts were read (UTC).
    computed_at: datetime
    # The drafts, extraction instructions first, then categories, the guide, ontology
    # entries, chunking and extractor routes.
    proposals: list[TuneProposal] = Field(default_factory=list)
    # The guide's current revision (0: none written), which a guide draft's
    # `expected_revision` carries; None when the guide could not be read.
    guide_revision: int | None = None
    # Categories registered in the namespace now; None when they could not be read.
    categories_registered: int | None = None
    # The operator extraction policy the namespace's extractions run under (the org's,
    # then the namespace's), for the org's admin or an admin of the namespace; None
    # otherwise. A rule whose exact text (case included) it contains is not drafted again.
    extraction_policy: str | None = None
    # Why `extraction_policy` is None, or "".
    extraction_policy_unavailable: str = ""
    # The namespace's documents re-chunked at the current values, the evidence a chunking
    # draft is judged on; null when the namespace has no live document or the sample
    # could not be read.
    chunking: ChunkingSample | None = None
    # Sections that drafted nothing, as "section: reason": a read that failed, or evidence
    # that rules the draft out. A skipped section is not the same as nothing to draft.
    skipped: list[str] = Field(default_factory=list)
    # True when `draft_entity_types` called the model. Every other draft is built from
    # the rows, the documents, the audit and the current settings, with no model.
    model_used: bool = False


class TuneApplyProposal(ClosedModel):
    # One draft a person selected, named as `namespace.tune` answered it. It has no field
    # for a value or an argument: the server applies the draft it computes itself.

    # The draft's `target`.
    target: TuneTarget
    # The draft's `id`.
    id: str = Field(pattern=r"^[0-9a-f]{16}$")
    # The draft's `current_revision`: the guide's revision for a guide draft, null for a
    # category draft.
    current_revision: int | None = None


class NamespaceTuneApplyInput(BaseModel):
    """Apply the guide and category drafts of `namespace.tune` that a person reviewed,
    each named by its id. The server computes the drafts again and writes only one it
    would still propose, through the draft's own op and guard."""

    org: str
    namespace: str
    # The drafts to apply, 1 to 20, in the order they are applied.
    proposals: list[TuneApplyProposal] = Field(min_length=1, max_length=20)
    # The `min_rows` the drafts were read with (default 5, 2 to 10,000).
    min_rows: int = Field(default=5, ge=2, le=10_000)
    # The `max_category_proposals` the drafts were read with (default 5, 0 to 20).
    max_category_proposals: int = Field(default=5, ge=0, le=20)

    @model_validator(mode="after")
    def _each_id_once(self) -> NamespaceTuneApplyInput:
        seen: set[str] = set()
        for p in self.proposals:
            if p.id in seen:
                raise ValueError(f"an id is named twice in `proposals`: {p.id}")
            seen.add(p.id)
        return self


class TuneUndo(BaseModel):
    # The guarded write that puts an applied guide draft back.
    # The op to call: `namespace.guide_set`.
    op: str
    # The revision the guide was at, whose text the undo sends as `content`
    # (`namespace.guide_get` with this `revision` serves it); 0 when there was no guide,
    # and the undo sends an empty `content`.
    restore_revision: int
    # The revision the draft wrote, which the undo sends as `expected_revision`.
    expected_revision: int


TuneApplyStatus = Literal["applied", "noop", "refused", "not_proposed", "not_applicable", "failed"]


class TuneApplyResult(BaseModel):
    # The proposal's `id` and `target` as sent.
    id: str
    target: TuneTarget
    # `applied`: the draft's write ran. `noop`: the namespace already holds what the draft
    # sets. `refused`: the draft's guard found a change made since the drafts were read.
    # `not_proposed`: no draft of this target has this id now. `not_applicable`: the
    # target is not applied by this op. `failed`: the target could not be read, or the
    # write raised.
    status: TuneApplyStatus
    # `PRECONDITION_FAILED` for a refusal, the write's error code for a failure, else "".
    code: str = ""
    # What happened in words, or "". It holds no guide text and no category description.
    detail: str = ""
    # The guide's revision after this proposal when the guide's write ran; else null,
    # and always null for a category.
    revision: int | None = None
    # For an applied guide draft, the write that undoes it; else null.
    undo: TuneUndo | None = None


class NamespaceTuneApplyOutput(BaseModel):
    # One result per proposal, in the order sent. One proposal's status never stops the
    # next, and nothing is rolled back.
    results: list[TuneApplyResult]
    # Results with status `applied`.
    applied: int = 0
    # Results with status `noop`.
    noop: int = 0
    # Results with status `refused`.
    refused: int = 0
    # Results with status `not_proposed`.
    not_proposed: int = 0
    # Results with status `not_applicable`.
    not_applicable: int = 0
    # Results with status `failed`.
    failed: int = 0
