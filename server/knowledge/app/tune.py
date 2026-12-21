"""namespace.tune's document drafts: the window of the documents' main content class, and
an extractor route per format, from what the namespace's documents show.

Both are deployment settings, the only place either lives: the
`knowledge_window_tokens_<class>` settings (live, changed by a platform admin through
settings.set) size every namespace's next windows, and LOOM_DOCUMENT_EXTRACTORS_JSON (read
at startup) routes every namespace's next ingests. A draft names the setting, its current
and proposed value, the evidence from this namespace and the write that would apply it.
Nothing is applied and no model is called.

The chunking evidence is a bounded sample of the live documents, each classed as its
write path classes it (`content_class`) and cut again in process at its class's window in
the serving embedder's tokens and at each candidate, by the chunker its write path uses: a
text document's text, and the text an uploaded transcript's stored artifact renders,
through `chunk_document`, a discussion's at the turns of its map; any other ingested
one's stored artifact through `chunk_artifact`. Nothing is written and no text leaves this
module. A draft is made by
one rule (version 2), judged on the sample's class with the most documents:

- sections cut: the class's window cuts more than a quarter of its sampled sections into
  more windows than the largest window the embedder allows makes, over at least
  `MIN_SAMPLE_DOCUMENTS` documents of the class, and the embedder's limit is known: the
  smallest larger window, up to four times the current and at most that largest one, that
  keeps three quarters whole.

Otherwise nothing is drafted, and the sample stands as the evidence.

The extractor evidence is the namespace's knowledge.ingest jobs whose current job failed
`format_unavailable` and the published extractions that are incomplete, per format, and
what each configured service declares (`GET /v1/capabilities`). A format is drafted
only when a configured service can answer it (`_judge_format` states the one ranking);
otherwise `skipped` says that none does. A service's URL can carry a credential: it is
named by the setting that holds it, never shown.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field, replace
from typing import Any

from server.core import pg
from server.core.document_formats import MEDIA_FORMATS, format_of_media_type, read_format
from server.core.token_counter import TokenCounter
from server.embedding import Embedder, get_embedder, input_token_limit
from server.identity.api.models_namespace_tune import (
    ChunkingPreview,
    ChunkingSample,
    ChunkStats,
    NamespaceTuneInput,
    TuneApply,
    TuneEvidence,
    TuneProposal,
)
from server.knowledge.app import copy_freshness, discussion_reads, extractors, window_settings
from server.knowledge.app.ingest_run import JOB_LEASE_S, render_text
from server.knowledge.domain import hidden_text
from server.knowledge.domain.chunking import TextShape, WindowSpec, chunk_document, turn_spans
from server.knowledge.domain.content_class import ContentClass, content_class
from server.knowledge.domain.extract import Artifact, parse_artifact
from server.knowledge.domain.extract.structural import chunk_artifact
from server.knowledge.store import blobs
from server.knowledge.store import inspect as inspect_store
from server.knowledge.store import tune as store
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# Guarded(section, read, default): one section's read, a failure in `skipped`.
Guarded = Callable[[str, Callable[[], Awaitable[Any]], Any], Awaitable[Any]]

# The most the whole sample loads: characters of text plus bytes of artifact. It bounds
# one call's memory and the CPU of its cuts: each window tried (the current one, the
# largest allowed and up to four candidates) counts each loaded character about a dozen
# times in the embedder's tokens. At this cap one call takes, on one core with the
# default local model's tokenizer, about 2 s (prose) to 13 s (code) at the default
# windows and 20 s (prose) to 80 s (CJK) at the smallest, and under 2 s with a hosted
# embedder's estimate. A document past it counts as `unread`.
MAX_SAMPLE_CHARS = 1024 * 1024  # not a setting: bounds one viewer call's memory and CPU
# The sections-cut rule: a window cutting more than this share of the sampled sections
# drafts a larger one, which must cut at most this share. A change is a new rule version.
CUT_SHARE = 0.25  # not a setting: the rule's threshold, versioned with it
# Fewer sampled documents of the judged class than this judge no section rule.
MIN_SAMPLE_DOCUMENTS = 5  # not a setting: the rule's threshold, versioned with it
# A sampled text document longer than this is not read, nor an ingested document whose
# stored artifact is larger; both count as `unread`. An even share of the sample per
# document the rule needs, so any MIN_SAMPLE_DOCUMENTS that load one by one also load
# together, and a text too long to load never spends any of it.
MAX_DOCUMENT_CHARS = MAX_SAMPLE_CHARS // MIN_SAMPLE_DOCUMENTS  # not a setting: a share of it
MAX_ARTIFACT_BYTES = MAX_SAMPLE_CHARS // MIN_SAMPLE_DOCUMENTS  # not a setting: a share of it
# The candidates tried, as factors of the current window, nearest first, each rounded
# down to a multiple of `_WINDOW_STEP` tokens.
_LARGER = (3 / 2, 2, 3, 4)
_WINDOW_STEP = 16  # not a setting: the grain of a drafted window
# A window large enough that nothing is cut, for an embedder that states no limit.
_WHOLE = 1 << 62
# Agents named as affected, most documents first.
MAX_AFFECTED_AGENTS = 20  # not a setting: bounds one response

_SCOPE = "every namespace of this deployment (a deployment setting)"
_HISTORICAL_CHUNKS = (
    "Documents already stored keep their chunks. A text document is cut again by the "
    "rechunk command; an ingested one only by downloading its original, uploading it again "
    "and ingesting it (the rechunk command skips it). Each is a separate action with its "
    "own approval."
)
_CHUNKS_REFS = [
    "loom rechunk --org <org> --namespace <namespace> --apply",
    "GET /v1/knowledge.download",
    "POST /v1/knowledge.upload",
    "knowledge.ingest",
    "expected",
]
# The exact names every extractor-routes draft's text says in words.
_ROUTES_REFS = [
    "LOOM_DOCUMENT_EXTRACTORS_JSON",
    "current",
    "POST /v1/knowledge.upload",
    "knowledge.ingest",
    "knowledge.inspect",
]
_HISTORICAL_ROUTES = (
    "Sources already ingested keep their extraction, and a failed job does not run again: "
    "each is extracted again only by uploading its original again and ingesting it, a "
    "separate action with its own approval."
)
DECISIONS_SKIPPED = (
    "decision_extraction: no instruction is drafted: decision extraction and a source "
    "sync's decision mining build their prompt from fixed text, and no request, namespace or "
    "org setting carries instructions for them"
)


@dataclass
class DocumentDrafts:
    # Each proposal's `id` is left empty for the handler to set.
    proposals: list[TuneProposal] = field(default_factory=list)
    chunking: ChunkingSample | None = None


@dataclass
class _Doc:
    uri: str
    shape: TextShape
    text: str = ""
    artifact: Artifact | None = None
    content_class: ContentClass = "prose"
    revision: int = 0
    # The cut at each window tried, by its tokens (`_cut`); one call's counter and share.
    cuts: dict[int, list[tuple[Hashable, int, int]]] = field(default_factory=dict)


def _cut(
    doc: _Doc, counter: TokenCounter, budget: int, share: float
) -> list[tuple[Hashable, int, int]]:
    """(section, characters, tokens) per chunk, as the document's write path cuts it at a
    window of `budget` tokens; cut once per window, so a candidate at the largest window
    allowed reuses the cut its sections are judged by."""
    if (cut := doc.cuts.get(budget)) is not None:
        return cut
    spec = WindowSpec(
        counter, budget, share, doc.content_class, doc.shape.title, doc.shape.description
    )
    if doc.artifact is not None:
        cut = [
            (c.section_path, len(c.text), c.tokens) for c in chunk_artifact(doc.artifact, spec=spec)
        ]
    else:
        cut = [
            (c.section_idx, len(c.text), c.tokens)
            for c in chunk_document(doc.text, spec=spec, turns=doc.shape.turns)
        ]
    doc.cuts[budget] = cut
    return cut


def _classify(docs: list[_Doc], budgets: dict[ContentClass, int]) -> None:
    """Each document's content class, as its write path judges it: an ingested one's by
    the text its artifact renders."""
    for d in docs:
        text = d.text if d.artifact is None else render_text(d.artifact).content
        d.content_class = content_class(
            text, budgets=budgets, mime_type=d.shape.mime_type, kind=d.shape.kind, name=d.shape.name
        )


@dataclass
class _Measure:
    stats: ChunkStats
    # The documents with a section cut.
    cut: list[str]


def _measure(
    docs: list[_Doc],
    cls: ContentClass,
    budget: int,
    share: float,
    counter: TokenCounter,
    whole: int,
) -> _Measure:
    """The sample's documents of class `cls` cut at a window of `budget` tokens and
    `share`, each section judged against what a window of `whole` tokens, the largest
    allowed, makes of it."""
    lengths: list[int] = []
    sections = cut_sections = max_tokens = 0
    cut_docs: list[str] = []
    for d in docs:
        most = Counter(s for s, _, _ in _cut(d, counter, whole, share))
        chunks = _cut(d, counter, budget, share)
        per = Counter(s for s, _, _ in chunks)
        cut_here = sum(1 for s, n in per.items() if n > most.get(s, 0))
        sections += len(most)
        cut_sections += cut_here
        if cut_here:
            cut_docs.append(d.uri)
        for _, chars, tokens in chunks:
            lengths.append(chars)
            max_tokens = max(max_tokens, tokens)
    lengths.sort()
    n = len(lengths)
    stats = ChunkStats(
        content_class=cls,
        window_tokens=budget,
        stride_share=share,
        chunks=n,
        min_chars=lengths[0] if n else 0,
        median_chars=lengths[(n - 1) // 2] if n else 0,
        p90_chars=lengths[max(0, math.ceil(0.9 * n) - 1)] if n else 0,
        max_chars=lengths[-1] if n else 0,
        sections=sections,
        sections_cut=cut_sections,
        max_input_tokens=max_tokens,
    )
    return _Measure(stats, cut_docs)


async def _load(org: str, namespace: str, rows: list[dict[str, Any]]) -> tuple[list[_Doc], int]:
    """The sampled documents with what each is cut from, in sample order until
    MAX_SAMPLE_CHARS is loaded, and how many were not read: too long, past the total, or
    an artifact that could not be read."""
    docs: list[_Doc] = []
    unread = loaded = 0
    for r in rows:
        doc = _Doc(
            str(r["source_uri"]), window_settings.stored_shape(r), revision=int(r["revision"])
        )
        sha = str(r["artifact_sha256"])
        if not sha:
            chars, doc.text = int(r["chars"]), str(r["text"])
            # The read leaves out a text past its own bound or the total ('' for a
            # non-empty document); this total also counts the artifacts loaded.
            if (chars and not doc.text) or loaded + chars > MAX_SAMPLE_CHARS:
                unread += 1
                continue
            loaded += chars
            docs.append(doc)
            continue
        try:
            stored = await blobs.locate(org, namespace, sha)
            if (
                stored is None
                or stored.size > MAX_ARTIFACT_BYTES
                or loaded + stored.size > MAX_SAMPLE_CHARS
            ):
                unread += 1
                continue
            loaded += stored.size
            data = await blobs.read(org, namespace, sha, stored=stored)
            if data is None:
                unread += 1
                continue
            # The stored artifact carries the screen's marks beside the extractor's.
            artifact = await asyncio.to_thread(
                parse_artifact,
                data,
                fmt=str(r["doc_format"]),
                max_bytes=settings.document_extractor_max_artifact_bytes,
                reasons=hidden_text.DETECTED,
            )
        except Exception as e:  # noqa: BLE001 — one unreadable artifact must not sink the sample
            degradations.partial("knowledge", "tune_artifacts_unread", e)
            log.warning("namespace.tune: artifact of %s not read: %s", doc.uri, type(e).__name__)
            unread += 1
            continue
        # An uploaded transcript's write cuts the text its artifact renders, at its turns.
        if doc.shape.kind:
            doc.text = render_text(artifact).content
        else:
            doc.artifact = artifact
        docs.append(doc)
    return docs, unread


async def _snap_turns(org: str, namespace: str, docs: list[_Doc], guarded: Guarded) -> None:
    """Each sampled discussion's turns, which its write snaps its windows to: the map of
    its revision, every one in one read. A failed read leaves them unsnapped and names the
    read in `skipped`."""
    talks = {(d.uri, d.revision): d for d in docs if d.shape.kind}
    if not talks:
        return
    maps = await guarded(
        "chunking.turns", lambda: discussion_reads.turn_maps(org, namespace, list(talks)), {}
    )
    for key, d in talks.items():
        d.shape = replace(d.shape, turns=turn_spans(maps.get(key)))


def _setting_apply(env: str, value: int, current: int) -> TuneApply:
    """settings.set of the LIVE field that `env` (LOOM_<FIELD>) names, guarded by its
    current value."""
    return TuneApply(
        op="settings.set",
        via="admin_route",
        args={"name": env.removeprefix("LOOM_").lower(), "value": value, "expected": current},
        required_role="platform_admin",
        guard=(
            "The value it was drafted against: the change is refused when the value in force "
            "is no longer that one."
        ),
    )


async def _chunking(
    inp: NamespaceTuneInput,
    guarded: Guarded,
    skipped: list[str],
    population: int | None,
    agents: list[str],
    total: int | None,
) -> tuple[ChunkingSample | None, TuneProposal | None]:
    # not served: window statistics only
    org, ns = inp.org, inp.namespace
    cap = settings.namespace_tune_document_sample
    rows = await guarded(
        "chunking",
        lambda: store.sample_documents(
            org, ns, limit=cap, max_chars=MAX_DOCUMENT_CHARS, total_chars=MAX_SAMPLE_CHARS
        ),
        None,
    )
    if not rows:
        return None, None
    embedder = await guarded("chunking.embedder", _embedder, None)
    if embedder is None:
        return None, None
    model, most = embedder.model_name, window_settings.bound(embedder)
    docs, unread = await _load(org, ns, rows)
    if not docs:
        skipped.append(f"chunking: none of the {len(rows)} sampled documents could be read")
        return None, None
    await _snap_turns(org, ns, docs, guarded)
    # Read once: the values in force for the whole draft, and the guard it carries.
    budgets = window_settings.window_budgets(embedder)
    share = settings.knowledge_window_stride_share
    await asyncio.to_thread(_classify, docs, budgets)
    classes = Counter(d.content_class for d in docs)
    cls: ContentClass = classes.most_common(1)[0][0]
    judged = [d for d in docs if d.content_class == cls]
    window, setting = budgets[cls], window_settings.window_setting(cls)
    # A section is cut when the window makes more of it than the largest one allowed.
    whole = max(window, most) if most is not None else _WHOLE
    before = await asyncio.to_thread(_measure, judged, cls, window, share, embedder, whole)
    sample = ChunkingSample(
        cap=cap,
        population=population,
        documents=len(docs),
        unread=unread,
        load_cap=MAX_SAMPLE_CHARS,
        embedder_model=model,
        input_token_limit=input_token_limit(embedder),
        classes=dict(classes.items()),
        current=before.stats,
    )
    cur = before.stats
    if not cur.sections or cur.sections_cut <= CUT_SHARE * cur.sections:
        return sample, None
    named_setting = f"the {cls} window (settings.set {window_settings.setting_name(cls)})"
    cuts = f"{cur.sections_cut} of {cur.sections} sampled sections of {cls} documents"
    if len(judged) < MIN_SAMPLE_DOCUMENTS:
        skipped.append(
            f"chunking: {named_setting} cuts {cuts}, judged on {len(judged)} documents, fewer "
            f"than the {MIN_SAMPLE_DOCUMENTS} the rule needs"
        )
        return sample, None
    if most is None:
        skipped.append(
            f"chunking: {named_setting} cuts {cuts}, and no larger window is drafted: {model}'s "
            "input limit is not known, so a longer window could be refused when embedded"
        )
        return sample, None
    why = (
        f"the window cuts {cuts} into more windows than the largest window {model} allows "
        "would, so a search hit returns part of a section"
    )
    # Each larger window once, nearest first: a section is cut only under the largest
    # window allowed, so the first is always larger than the current one.
    windows = sorted(
        {min(most, int(window * f) // _WINDOW_STEP * _WINDOW_STEP) for f in _LARGER} - {window}
    )
    after = None
    for new in windows:
        m = await asyncio.to_thread(_measure, judged, cls, new, share, embedder, whole)
        if m.stats.sections_cut <= CUT_SHARE * m.stats.sections:
            after = m.stats
            break
    if after is None:
        tried = ", ".join(str(n) for n in windows)
        skipped.append(
            f"chunking: {why}; none of the windows tried ({tried} tokens) cuts at most "
            f"{CUT_SHARE:.0%} of the sections"
        )
        return sample, None
    # The evidence names no withheld copy; its counts are of the stored sample.
    named = await copy_freshness.served(org, ns, before.cut)
    return sample, _chunking_proposal(
        inp,
        sample,
        before,
        after,
        why,
        named,
        agents,
        total,
        name=window_settings.setting_name(cls),
        current=setting,
    )


def _chunking_proposal(
    inp: NamespaceTuneInput,
    sample: ChunkingSample,
    before: _Measure,
    after: ChunkStats,
    why: str,
    named: list[str],
    agents: list[str],
    total: int | None,
    *,
    name: str,
    current: int,
) -> TuneProposal:
    cur, cls = before.stats, after.content_class
    judged = sample.classes[cls]
    return TuneProposal(
        id="",
        target="settings.knowledge_chunking",
        scope=_SCOPE,
        title=f"Cut {cls} documents into windows of {after.window_tokens} tokens",
        rationale=(
            f"Of {sample.documents} documents of {inp.org}/{inp.namespace} cut again at the "
            f"current values, {judged} are {cls}, and {why}. At {after.window_tokens} tokens "
            f"the same documents make {after.chunks} windows (now {cur.chunks}), cut "
            f"{after.sections_cut} of {after.sections} sections (now {cur.sections_cut}) and "
            f"the largest window holds {after.max_input_tokens} tokens (now "
            f"{cur.max_input_tokens})."
        ),
        current=f"{name}={current}",
        proposed=f"{name}={after.window_tokens}",
        evidence=TuneEvidence(
            supporting_count=len(before.cut),
            documents=named[: inp.sample_limit],
            counter_count=judged - len(before.cut),
        ),
        affected_agents=agents,
        affected_agents_total=total,
        historical=_HISTORICAL_CHUNKS,
        refs=[*_CHUNKS_REFS, f"settings.set {name}"],
        apply=_setting_apply(f"LOOM_{name.upper()}", after.window_tokens, current),
        preview=ChunkingPreview(before=cur, after=after),
        limits=(
            "The setting is the deployment's: every namespace's next documents of the class "
            "are windowed at it, and the evidence is this namespace's sample. A longer window "
            "keeps more of a section in one vector and a shorter one less; what either does "
            "to search quality is not measured here, which a paired search benchmark shows."
        ),
    )


async def _embedder() -> Embedder:
    return get_embedder()


def _failing_formats(rows: list[dict[str, Any]]) -> dict[str, dict[str, list[str]]]:
    """format -> the URL of the service its sources go to -> the source_uris whose current
    job failed format_unavailable (no_extractor for audio and video): the format and the
    service read as knowledge.ingest read them, from the job's name, media type and declared
    format (an audio or video job's is its row's, so one with no file name groups too)."""
    out: dict[str, dict[str, list[str]]] = {}
    for r in rows:
        media = str(r["content_type"])
        fmt = read_format(str(r["filename"]), media, str(r["declared_format"]))
        if not fmt:  # refused by name: unsupported_format, never format_unavailable
            continue
        url = extractors.endpoint_for(fmt, media)
        out.setdefault(fmt, {}).setdefault(url, []).append(str(r["source_uri"]))
    return out


def _names(services: list[extractors.Service], urls: set[str]) -> str:
    """The settings naming the services at `urls`; 'no service' for a format none takes."""
    named = sorted({s.setting for s in services if s.url in urls})
    return " and ".join(named) if named else "no service"


def _round_robin(lists: list[list[str]], limit: int) -> list[str]:
    out: list[str] = []
    for depth in range(max((len(x) for x in lists), default=0)):
        out += [x[depth] for x in lists if depth < len(x) and x[depth] not in out]
    return out[:limit]


@dataclass
class _Route:
    """The route drafted for one format."""

    # The setting naming the service the format would go to, and why.
    setting: str
    why: str
    # The failed sources it answers, and whether it answers the format's incomplete
    # extractions too (its service is not the one that made them).
    failed: list[str] = field(default_factory=list)
    incomplete: bool = False


# Capability codes in words, as knowledge.inspect says them; another code an extractor
# declares is said with spaces for its underscores.
_CAPABILITY_WORDS = {
    "sql_structure": "SQL structure",
    "exact_keys": "exact keys",
    "section_path": "section paths",
}


def _lost(row: dict[str, Any]) -> str:
    """What the extractions lost, in words; a draft's codes ride its `refs`."""
    words = (_CAPABILITY_WORDS.get(str(x), str(x).replace("_", " ")) for x in row["lost"])
    lost = ", ".join(words) or "units it could not extract"
    noun = "document" if int(row["documents"]) == 1 else "documents"
    return f"{row['incomplete']} of {row['documents']} {noun} extracted lost {lost}"


def _lost_noted(row: dict[str, Any]) -> str:
    """`_lost` for a skipped note, which has no `refs`: the codes follow in parentheses."""
    codes = f" ({', '.join(str(x) for x in row['lost'])})" if row["lost"] else ""
    return _lost(row) + codes


def _sources(n: int) -> str:
    return f"{n} {'source' if n == 1 else 'sources'} failed because no extractor took the format"


def _judge_format(
    fmt: str,
    by_url: dict[str, list[str]],
    row: dict[str, Any] | None,
    services: list[extractors.Service],
    routes: dict[str, str],
    skipped: list[str],
) -> _Route | None:
    """The route to draft for `fmt` from its failed sources (`by_url`: the URL each goes
    to now) and its extractions (`row`), or None; what it cannot draft is said in
    `skipped`. A format's own route wins over a media type's, so it takes every source of
    the format: of the services that declare it, the route goes to one its sources
    already work on (extracted whole, or failed sources whose service declares it now),
    else one its media-type routes reach, else any, a service that did not make its
    incomplete extractions first within each."""
    declaring = [s for s in services if s.formats and fmt in s.formats]
    declared = {s.url for s in declaring}

    def served(key: str) -> set[str]:
        return {extractors.endpoint_for(fmt, str(m)) for m in row[key]} if row else set()

    producers, whole = served("incomplete_types"), served("complete_types")
    code = "no_extractor" if fmt in MEDIA_FORMATS else "format_unavailable"
    now = {u for u in by_url if u in declared}
    if now:
        n = sum(len(by_url[u]) for u in now)
        them, each = ("it goes", "its original") if n == 1 else ("they go", "each original")
        skipped.append(
            f"extractor.{fmt}: {_sources(n)} ({code}), and the service {them} to "
            f"declares {fmt} now: upload {each} again and ingest it "
            "(POST /v1/knowledge.upload, knowledge.ingest)"
        )
    stuck = {u: v for u, v in by_url.items() if u not in declared}
    lossy = row is not None and int(row["incomplete"]) > 0
    if not stuck and not lossy:
        return None
    failed = _sources(sum(len(v) for v in stuck.values()))
    # A failed source is answered by any declaring service; an incomplete extraction only
    # by one that did not make it.
    candidates = declaring if stuck else [s for s in declaring if s.url not in producers]
    if not candidates:
        unread = sum(1 for s in services if s.formats is None)
        note = f" ({unread} configured could not be read)" if unread else ""
        what = (
            f"{failed} ({code}), and no configured extractor declares {fmt}{note}: "
            "deploy one that "
            f"does (the extractor contract) and route {fmt} to it in the deployment's "
            "extractor routes (LOOM_DOCUMENT_EXTRACTORS_JSON)"
            if stuck
            else f"{_lost_noted(row or {})}, and no other configured extractor declares {fmt}{note}"
        )
        skipped.append(f"extractor.{fmt}: {what}")
        return None
    working = whole | now
    reached = {u.rstrip("/") for k, u in routes.items() if format_of_media_type(k) == fmt}
    pick = min(
        candidates,
        key=lambda s: (0 if s.url in working else 1 if s.url in reached else 2, s.url in producers),
    )
    answers_lossy = lossy and pick.url not in producers
    # '' is no service: no default URL and no route for the format.
    unrouted = len(stuck.get("", []))
    routed = {u: v for u, v in stuck.items() if u}
    verb = "does" if len(routed) == 1 else "do"
    named = f"{_names(services, set(routed))}, which {verb} not declare it"
    if not routed:
        goes_to = "no extractor is configured for it"
    elif not unrouted:
        one = sum(len(v) for v in routed.values()) == 1
        goes_to = f"{'it goes' if one else 'they go'} to {named}"
    else:
        n = sum(len(v) for v in routed.values())
        goes_to = (
            f"{n} {'goes' if n == 1 else 'go'} to {named}; {unrouted} "
            f"{'has' if unrouted == 1 else 'have'} no extractor configured"
        )
    parts = [f"{failed}; {goes_to}"] if stuck else []
    if answers_lossy:
        parts.append(f"{_lost(row or {})} under {_names(services, producers)}")
    elif lossy:
        skipped.append(
            f"extractor.{fmt}: {_lost_noted(row or {})} under {_names(services, producers)}, "
            "the service the route drafted for its failed sources goes to"
        )
    why = f"{fmt}: {'; '.join(parts)}; the service {pick.setting} names declares {fmt}."
    if moved := whole - {pick.url, ""}:
        why += (
            f" The route also sends there the {fmt} sources {_names(services, moved)} "
            "extracts whole now."
        )
    return _Route(
        pick.setting,
        why,
        failed=[uri for u in sorted(stuck) for uri in stuck[u]],
        incomplete=answers_lossy,
    )


async def _routes(
    inp: NamespaceTuneInput,
    guarded: Guarded,
    skipped: list[str],
    agents: list[str],
    total: int | None,
) -> TuneProposal | None:
    org, ns = inp.org, inp.namespace
    # Under Postgres no cancel is bound: none changes which jobs failed on their format.
    cancels = () if pg.enabled() else None
    jobs = await guarded(
        "extractor.jobs",
        lambda: inspect_store.format_unavailable_sources(
            org, ns, lease_s=JOB_LEASE_S, cancels=cancels
        ),
        None,
    )
    coverage = await guarded(
        "extractor.coverage", lambda: inspect_store.extraction_by_format(org, ns), None
    )
    if jobs is not None and len(jobs) > inspect_store.MAX_FORMAT_SOURCES:
        jobs = jobs[: inspect_store.MAX_FORMAT_SOURCES]
        skipped.append(
            f"extractor.jobs: more than {inspect_store.MAX_FORMAT_SOURCES} sources failed "
            "because no extractor took their format (format_unavailable, or no_extractor for audio "
            "and video); the counts cover the first"
        )
    if coverage is not None and len(coverage) > inspect_store.MAX_GROUPS:
        coverage = coverage[: inspect_store.MAX_GROUPS]
        skipped.append(
            f"extractor.coverage: more than {inspect_store.MAX_GROUPS} formats; the counts "
            "cover the first"
        )
    failing = _failing_formats(jobs or [])
    by_format = {str(r["doc_format"]): r for r in coverage or []}
    lossy = {f: r for f, r in by_format.items() if int(r["incomplete"])}
    if not failing and not lossy:
        return None
    services = await guarded(
        "extractor.services",
        lambda: extractors.configured_services(timeout_s=extractors.CAPABILITIES_READ_S),
        None,
    )
    routes = await guarded("extractor.routes", _current_routes, None)
    if services is None or routes is None:
        return None
    drafted: dict[str, _Route] = {}
    for fmt in sorted({*failing, *lossy}):
        route = _judge_format(
            fmt, failing.get(fmt, {}), by_format.get(fmt), services, routes, skipped
        )
        if route is not None:
            drafted[fmt] = route
    if not drafted:
        return None
    current = {k: "<as set>" for k in sorted(routes)}
    proposed_map = {**current, **{f: f"<the URL {r.setting} names>" for f, r in drafted.items()}}
    proposed = json.dumps(dict(sorted(proposed_map.items())))
    fmts = sorted(drafted)
    failed = [drafted[f].failed for f in fmts if drafted[f].failed]
    incomplete = [
        [str(u) for u in lossy[f]["incomplete_uris"]] for f in fmts if drafted[f].incomplete
    ]
    # The evidence names no withheld copy; its counts are of what is stored.
    named = set(
        await copy_freshness.served(org, ns, [u for uris in failed + incomplete for u in uris])
    )
    complete = [
        int(by_format[f]["documents"]) - int(by_format[f]["incomplete"])
        for f in fmts
        if f in by_format
    ]
    codes = (["extractor_unavailable"] if failed else []) + (
        ["extraction_incomplete"] if incomplete else []
    )
    return TuneProposal(
        id="",
        target="settings.document_extractors_json",
        scope=_SCOPE,
        title=f"Route {', '.join(fmts)} to an extractor that declares "
        + ("it" if len(fmts) == 1 else "them"),
        rationale=" ".join(r.why for r in drafted.values()) + f" Counts are {org}/{ns}'s.",
        current=json.dumps(current),
        proposed=proposed,
        evidence=TuneEvidence(
            finding_codes=codes,
            supporting_count=sum(len(x) for x in failed)
            + sum(int(lossy[f]["incomplete"]) for f in fmts if drafted[f].incomplete),
            documents=_round_robin(
                [[u for u in uris if u in named] for uris in failed + incomplete],
                inp.sample_limit,
            ),
            # The documents of these formats extracted whole.
            counter_count=sum(complete) if coverage is not None else None,
        ),
        affected_agents=agents,
        affected_agents_total=total,
        historical=_HISTORICAL_ROUTES,
        refs=[
            *(["format_unavailable"] if failed else []),
            *_ROUTES_REFS,
            # The capabilities the rationale says were lost, by code.
            *sorted({str(x) for f in fmts if drafted[f].incomplete for x in lossy[f]["lost"]}),
        ],
        apply=TuneApply(
            op="LOOM_DOCUMENT_EXTRACTORS_JSON",
            via="environment",
            args={"LOOM_DOCUMENT_EXTRACTORS_JSON": json.loads(proposed)},
            args_complete=False,
            required_role="platform_admin",
            guard=(
                "None: an environment setting has no revision; compare the deployment's "
                "value with the current one shown here before setting it. It is in force "
                "once each server and worker restarts."
            ),
        ),
        limits=(
            "A URL is not shown, as an extractor URL can carry a credential: each "
            "placeholder names the setting whose URL it is, and `<as set>` keeps a route as "
            "the deployment has it. A service's capabilities name the formats it takes, not "
            "what it keeps: ingest one listed source through the new route and inspect the "
            "documents' coverage before relying on it. A format's own route wins "
            "over a media-type route (`application/pdf`), so the drafted route also takes "
            "the sources a media-type route sends elsewhere now."
        ),
    )


async def _current_routes() -> dict[str, str]:
    return settings.document_extractor_routes()


async def document_drafts(
    inp: NamespaceTuneInput, guarded: Guarded, skipped: list[str]
) -> DocumentDrafts:
    """The chunking and extractor drafts for `inp`'s namespace, with the chunk sample."""
    org, ns = inp.org, inp.namespace
    out = DocumentDrafts()
    groups = await guarded(
        "documents.population", lambda: inspect_store.document_groups(org, ns), None
    )
    population = None
    if groups is not None and len(groups) <= inspect_store.MAX_GROUPS:
        population = sum(int(g["live"]) for g in groups)
    writers = await guarded(
        "documents.writers",
        lambda: store.document_writers(org, ns, limit=MAX_AFFECTED_AGENTS),
        None,
    )
    agents = [str(r["agent"]) for r in writers or []]
    total = None if writers is None else (int(writers[0]["total"]) if writers else 0)
    out.chunking, chunking = await _chunking(inp, guarded, skipped, population, agents, total)
    if chunking is not None:
        out.proposals.append(chunking)
    routes = await _routes(inp, guarded, skipped, agents, total)
    if routes is not None:
        out.proposals.append(routes)
    if population or out.chunking is not None:
        skipped.append(DECISIONS_SKIPPED)
    return out
