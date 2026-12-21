"""The document write path's secret screen (`server/knowledge/domain/screen.py`) with
what it reads: the policy that applies, the decisions a person took on the document's
held values, the deployment's hold key and whether every replica reads the screen's
hidden reasons (docs/features/knowledge.md#secret-screening).

Every document write screens its text before it is judged, chunked or embedded: a
single write (`writes.prepare_text`), a bulk write's entries, an upload's extracted
artifact (`ingest_run`), and through them a sync, a source worker's put, an archive
import and a repository's documents.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final

from server.auth.machines import ROLLOUT_INCOMPLETE, fleet_at
from server.core import governance_journal, leases
from server.core.caller_regex import compile_caller_regex
from server.core.ch import get_client, statement_timeout
from server.core.errors import OverloadedError, SecretRefusedError
from server.core.hashing import as_valid_unicode
from server.core.secrets_at_rest import seal, unseal
from server.core.ttl_cache import MISS, TtlCache
from server.knowledge.domain import hidden_text, screen
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.extract.artifact import Artifact, Block, Table
from server.knowledge.domain.hidden_text import HiddenMarks, HiddenSpan
from server.knowledge.domain.source_controls import SCREEN_MIGRATION, Controls, ControlsUnreadable
from server.knowledge.store import held_items
from server.knowledge.store import hold_key as hold_key_store
from server.knowledge.store import sources as sources_store
from server.memory.domain.lineage import source_name_of
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

HELD_SPAN_PURPOSE: Final = "knowledge.held_span"
HOLD_KEY_PURPOSE: Final = "knowledge.hold_key"
HOLD_KEY_LEASE: Final = "knowledge.hold_key"
_HOLD_KEY_BYTES = 32
# not a setting: an allow pattern's RE2 program, run on every write of its source
ALLOW_PATTERN_MAX_MEM = 1 << 20

# one fleet read per 30 s per process, as decision_gate does
_fleet: TtlCache[str, bool] = TtlCache(30, name="knowledge.screen_fleet", maxsize=1)
# An internal rewrite's policy, by (org, namespace, source name): a rechunk or an erasure
# reads a source's controls and compiles its allow patterns once, not once per document.
_owner_policies: TtlCache[tuple[str, str, str], ScreenPolicy] = TtlCache(
    30, name="knowledge.owner_screen_policy"
)
_hold_key: bytes | None = None
_hold_key_lock = asyncio.Lock()


@dataclass(frozen=True)
class ScreenPolicy:
    """What applies to one write: the policy, the compiled allow patterns, and the source
    the write is of ('' for a direct write)."""

    policy: screen.Policy
    allow: tuple[Any, ...] = ()
    source_name: str = ""


@dataclass(slots=True)
class Counts:
    """What the screen did over one sync turn: values masked and held in the documents
    it stored (`after_stored`), and documents a refuse policy kept out."""

    masked: int = 0
    held: int = 0
    refused: int = 0


_counts: ContextVar[Counts | None] = ContextVar("screen_counts", default=None)
_turn_policy: ContextVar[ScreenPolicy | None] = ContextVar("screen_turn_policy", default=None)


@contextlib.contextmanager
def sync_turn(policy: ScreenPolicy) -> Iterator[Counts]:
    """A sync turn's screening: `policy` for every write in the block (`turn_policy`), and
    what every screen there does, counted."""
    counts = Counts()
    counted, chosen = _counts.set(counts), _turn_policy.set(policy)
    try:
        yield counts
    finally:
        _turn_policy.reset(chosen)
        _counts.reset(counted)


def turn_policy() -> ScreenPolicy | None:
    """The policy of the sync turn the caller runs in; None outside one."""
    return _turn_policy.get()


@dataclass(frozen=True)
class Screened:
    """One write's text as the screen leaves it: what is stored, and how to carry the
    received text's hidden passages and turn map onto it."""

    content: str
    title: str
    description: str
    edits: screen.Edits
    # The screen's hidden spans of `content`: comments, hidden elements, held placeholders.
    spans: tuple[HiddenSpan, ...]
    held: tuple[screen.SecretSpan, ...]
    held_places: tuple[tuple[int, int], ...]
    sealed: tuple[str, ...]  # each held value sealed, aligned with `held`
    # Values masked, each link that lost a credential's signature counted as one.
    masked: int
    tag_runs: int
    # The text was masked, held or lost a link's signature: the original's bytes still
    # hold what the text no longer does, so the revision stores none.
    drop_original: bool
    source_name: str = ""

    def remapped(self, hidden: HiddenMarks | None) -> HiddenMarks | None:
        """The received text's hidden passages (an extraction's) on `content`."""
        if hidden is None or not self.edits.items:
            return hidden
        return HiddenMarks(self.edits.spans(hidden.spans, self.content), hidden.checked)

    def turn_map(self, tm: TurnMap | None) -> TurnMap | None:
        return self.edits.turn_map(tm) if tm is not None else None


def combined(
    base: HiddenMarks | None, spans: Sequence[HiddenSpan], content: str
) -> HiddenMarks | None:
    """The marks a write of `content` stores: `base` (an extraction's, or the head's for
    the same text) without the screen's reasons, which each write computes again, and the
    screen's `spans`, merged where they overlap."""
    kept = [s for s in base.spans if s.reason not in hidden_text.SCREEN_REASONS] if base else []
    if base is not None and len(kept) == len(base.spans) and not spans:
        return base
    merged = hidden_text.merged(content, [*kept, *spans])
    if not merged and base is None:
        return None
    return HiddenMarks(merged, checked=bool(base and base.checked))


def policy_for(controls: Controls | None, *, source_name: str = "") -> ScreenPolicy:
    """The source's policy, else `knowledge_secret_policy_default`, with its allow
    patterns compiled under RE2's memory bound (linear time on every write)."""
    chosen = (
        controls.secret_policy if controls else ""
    ) or settings.knowledge_secret_policy_default
    patterns = controls.secret_allow_patterns if controls else ()
    allow = tuple(
        compile_caller_regex(p, match_only=True, max_mem=ALLOW_PATTERN_MAX_MEM) for p in patterns
    )
    return ScreenPolicy(chosen, allow, source_name)  # type: ignore[arg-type]


async def owner_policy(org: str, namespace: str, tags: Sequence[str]) -> ScreenPolicy:
    """The policy an internal rewrite of a stored document screens under (a speaker
    erasure's, a rechunk's, an instance import's): that of the source its `source:<name>`
    tag names, its allow patterns kept, else the deployment default; resolved once per
    source for `_owner_policies`' 30 s, so a run over many documents reads it once. `refuse`
    masks instead: a rewrite moves or cuts text the deployment already stores, and an
    erasure that stored nothing would leave the words it removes. Controls that cannot be
    read leave the default, which lets no value through that an allow pattern would have."""
    # Imported here: the source controls build on the source ops, which screen.
    from server.knowledge.app import source_controls

    name = source_name_of(tags)
    key = (org, namespace, name)
    pol = _owner_policies.get(key, MISS)
    if pol is MISS:
        src = await sources_store.get_source(org, namespace, name) if name else None
        controls = None
        if src is not None:
            with contextlib.suppress(ControlsUnreadable):
                controls = await source_controls.controls_of(src)
        pol = policy_for(controls, source_name=src.name if src is not None else "")
        if pol.policy == "refuse":
            pol = replace(pol, policy="redact")
        _owner_policies.put(key, pol)
    return pol


async def screen_open() -> bool:
    """True once every live replica runs `SCREEN_MIGRATION`, latched for 30 s per process;
    False on a read error (`fleet_at` fails closed)."""
    ready = _fleet.get("fleet", MISS)
    if ready is MISS:
        ready = await fleet_at(get_client(), SCREEN_MIGRATION)
        _fleet.put("fleet", ready)
    return bool(ready)


async def require_open() -> None:
    """Refuse a write of the screen's settings, and a list of held values, until every
    live replica screens."""
    if not await screen_open():
        raise OverloadedError(ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete")


async def hold_key() -> bytes:
    """The deployment's hold key, read once per process. With no row, one key is drawn
    under the key's cluster lease, the table read again inside it, so every replica keys
    with the same one. A row that does not open refuses the write (503, retried): a value
    is never keyed under another key."""
    global _hold_key
    if _hold_key is not None:
        return _hold_key
    async with _hold_key_lock:
        if _hold_key is None:
            _hold_key = await _load_or_draw()
    return _hold_key


async def _load_or_draw() -> bytes:
    sealed = await hold_key_store.sealed_key()
    if sealed is None:
        async with leases.cluster_lease(HOLD_KEY_LEASE, ttl_s=60, wait_s=30):
            with statement_timeout(leases.statement_bound(60)):
                sealed = await hold_key_store.sealed_key()
                if sealed is None:
                    await hold_key_store.insert_key(
                        seal(HOLD_KEY_PURPOSE, secrets.token_hex(_HOLD_KEY_BYTES))
                    )
                    sealed = await hold_key_store.sealed_key()
    opened = unseal(HOLD_KEY_PURPOSE, sealed or "")
    if len(opened) != 2 * _HOLD_KEY_BYTES:
        raise OverloadedError(
            "the documents' hold key cannot be opened; check the sealing secret",
            retry_after_s=60,
        )
    return bytes.fromhex(opened)


async def screen_text(
    *,
    org: str,
    namespace: str,
    source_uri: str,
    content: str,
    title: str,
    description: str,
    policy: ScreenPolicy | None = None,
) -> Screened:
    """The write's text screened under `policy` (the deployment default when None): its
    title and description masked, never held (they are not chunked). The document's
    decisions and the hold key are read only when the detector finds a value. A detector
    failure holds the whole text once every replica reads held spans, and before that
    refuses it with a retry (`_unscreened`): nothing is stored unscreened. A refuse policy
    that meets a value raises SecretRefusedError."""
    open_ = await screen_open()
    pol = policy or policy_for(None)
    (r,), (title, description) = await _screened(
        org, namespace, [_Text(source_uri, content)], pol, open_, (title, description)
    )
    _refuse(r)
    return replace(_result(r, content, pol), title=title, description=description)


async def screen_texts(
    org: str,
    namespace: str,
    texts: Sequence[tuple[str, str, str, str]],
    policy: ScreenPolicy | None = None,
) -> list[Screened]:
    """Each document of a bulk write screened as `screen_text` screens one, each a
    (source_uri, content, title, description): the detector run over all of them off
    the event loop at once, and the decisions of every document it found a value in read
    in one statement. A refuse policy that meets a value refuses the whole call
    (SecretRefusedError naming the entry)."""
    open_ = await screen_open()
    pol = policy or policy_for(None)
    found, heads = await _screened(
        org,
        namespace,
        [_Text(uri, content) for uri, content, _, _ in texts],
        pol,
        open_,
        [head for _, _, title, description in texts for head in (title, description)],
    )
    for i, r in enumerate(found):
        _refuse(r, entry=i)
    return [
        replace(_result(r, content, pol), title=heads[2 * i], description=heads[2 * i + 1])
        for i, (r, (_, content, _, _)) in enumerate(zip(found, texts, strict=True))
    ]


@dataclass(frozen=True)
class _Text:
    """One text of a document to screen: its document, its format, and whether a value
    found in it may be held (a heading's or a table cell's is masked: neither has a
    hidden form)."""

    source_uri: str
    text: str
    fmt: str = ""
    holds: bool = True


async def _screened(
    org: str,
    namespace: str,
    texts: Sequence[_Text],
    pol: ScreenPolicy,
    open_: bool,
    heads: Sequence[str] = (),
) -> tuple[list[screen.ScreenResult], list[str]]:
    """Each text screened off the event loop, and each of `heads` (a title, a description,
    a heading in a section path) masked in the same thread call (`masked`); the decisions
    of the documents the detector found a value in read in one statement, and the hold key
    once, only when it found a value or failed. A detector failure holds that text
    (`screen.held_on_error`); a read of the decisions or the key that fails raises as it
    is."""
    found, masked_heads = await asyncio.to_thread(
        _detect_all, [t.text for t in texts], heads, pol.allow
    )
    decisions: Mapping[str, screen.Decisions] = {}
    key = b""
    if any(f is None or f.spans for f in found):
        if any(f is None for f in found) and not open_:
            raise _unscreened()
        key = await hold_key()
        if uris := {t.source_uri for t, f in zip(texts, found, strict=True) if f and f.spans}:
            decisions = await held_items.decisions_for(org, namespace, sorted(uris))
    documents = [screen.document_key(org, namespace, t.source_uri) for t in texts]
    out = await asyncio.to_thread(_screen_all, found, texts, documents, pol, decisions, open_, key)
    if any(r is None for r in out):
        raise _unscreened()
    return [r for r in out if r is not None], masked_heads


def _detect_all(
    texts: Sequence[str], heads: Sequence[str], allow: Sequence[Any]
) -> tuple[list[screen.Detected | None], list[str]]:
    out: list[screen.Detected | None] = []
    for text in texts:
        try:
            out.append(screen.detect(text))
        except Exception as e:  # noqa: BLE001 — a detector failure holds the text, never passes it
            _failed(e)
            out.append(None)
    return out, [masked(h, allow) for h in heads]


def _screen_all(
    found: Sequence[screen.Detected | None],
    texts: Sequence[_Text],
    documents: Sequence[str],
    pol: ScreenPolicy,
    decisions: Mapping[str, screen.Decisions],
    open_: bool,
    key: bytes,
) -> list[screen.ScreenResult | None]:
    """Each text screened, its held values referenced in its document (`documents`,
    aligned); one the detector failed on held whole, or None before the screen's gate
    (the caller refuses)."""
    out: list[screen.ScreenResult | None] = []
    for f, t, document in zip(found, texts, documents, strict=True):
        try:
            if f is not None:
                out.append(
                    screen.screened(
                        f,
                        policy=pol.policy,
                        allow=pol.allow,
                        decisions=decisions.get(t.source_uri),
                        hidden_reasons=open_ and t.holds,
                        fmt=t.fmt,
                        hold_key=key,
                        document=document,
                    )
                )
                continue
        except Exception as e:  # noqa: BLE001 — a detector failure holds the text, never passes it
            _failed(e)
        out.append(
            screen.held_on_error(t.text, hidden_reasons=True, hold_key=key, document=document)
            if open_
            else None
        )
    return out


def _failed(e: Exception) -> None:
    log.warning("screen: the detector failed (%s); the text is held", type(e).__name__)
    metrics.record_secrets("detector_error")


def _unscreened() -> OverloadedError:
    """The refusal of a text the detector failed on while a live replica cannot read a held
    span: 503, retried, and once every replica can, the retry holds the text."""
    return OverloadedError(
        "this text could not be screened; retry it once every replica runs this build",
        retry_after_s=30,
        reason="screen_failed",
    )


def _refuse(r: screen.ScreenResult, *, entry: int | None = None) -> None:
    """SecretRefusedError, counted, when the refuse policy met a value in `r` (`entry`:
    the bulk write's entry it is)."""
    if r.refused:
        metrics.record_secrets("refused")
        if (counts := _counts.get()) is not None:
            counts.refused += 1
        raise SecretRefusedError(kinds=r.refused, entry=entry)


def _record(screens: Sequence[Screened]) -> None:
    """The values the screens of stored writes masked and held, counted."""
    n_masked = sum(s.masked for s in screens)
    n_held = sum(len(s.held) for s in screens)
    metrics.record_secrets("masked", n_masked)
    metrics.record_secrets("held", n_held)
    if (counts := _counts.get()) is not None:
        counts.masked += n_masked
        counts.held += n_held


def _result(r: screen.ScreenResult, content: str, pol: ScreenPolicy) -> Screened:
    """`r`, the screen of `content` that no policy refused, as a write stores it: each
    held value sealed."""
    return Screened(
        content=r.text,
        title="",
        description="",
        edits=r.edits,
        spans=r.hidden_spans,
        held=r.held,
        held_places=r.held_places,
        sealed=tuple(
            seal(HELD_SPAN_PURPOSE, as_valid_unicode(content[s.start : s.end])) for s in r.held
        ),
        masked=len(r.masked) + r.links_unsigned,
        tag_runs=r.tag_runs_removed,
        drop_original=bool(r.masked or r.held or r.links_unsigned),
        source_name=pol.source_name,
    )


async def held_rows(
    s: Screened | None,
    *,
    org: str,
    namespace: str,
    source_uri: str,
    revision: int,
    chunk_of: Callable[[tuple[int, int]], int],
    author: Mapping[str, str],
    actor: str,
    at: datetime,
) -> list[dict[str, Any]]:
    """The held rows a write's stored text describes at `revision`, inserted before its
    row lands: each value this screen held, sealed, and each value an earlier write held
    whose placeholder the text keeps (a speaker erasure's or a rechunk's text, a draft's
    publish), read and placed again, its preview cut from this text. `chunk_of`: the
    chunk that holds a place."""
    if s is None:
        return []
    rows = held_items.held_rows(
        s.held,
        s.held_places,
        s.sealed,
        text=s.content,
        org=org,
        namespace=namespace,
        source_uri=source_uri,
        revision=revision,
        chunk_of=chunk_of,
        author=author,
        actor=actor,
        source_name=s.source_name,
        at=at,
    )
    places = screen.placeholders(s.content)
    for sp in s.held:
        places.pop(sp.ref, None)
    if places:
        kept = await held_items.held_by_ref(org, namespace, source_uri, places)
        rows += held_items.placed_again(
            kept, places, text=s.content, revision=revision, chunk_of=chunk_of
        )
    return rows


async def after_stored(
    org: str, namespace: str, stored: Mapping[str, tuple[Screened | None, Any]]
) -> None:
    """What follows the writes' rows once they are in, by source_uri (the screen of each
    write's text and the head it replaced, or None): the values the screens masked and
    held counted (`loom.knowledge.secrets`, and the sync turn's `Counts`), so a write
    settled unchanged or held as a draft counts none, and the held rows of the values a
    text no longer holds retired (`retire_dropped`). Never raises: the rows a failed
    retirement leaves are the document's purge's."""
    _record([s for s, _ in stored.values() if s is not None])
    try:
        await retire_dropped(org, namespace, stored)
    except Exception as e:  # noqa: BLE001 — a published row's effects must run
        log.warning(
            "screen: the held rows of values a write dropped stay until its document's purge: %s",
            type(e).__name__,
        )


async def retire_dropped(
    org: str, namespace: str, dropped: Mapping[str, tuple[Screened | None, Any]]
) -> None:
    """Once the writes' rows are in, by source_uri (the screen of each write's text and
    the head it replaced, or None): the held rows of values a document's text no longer
    holds a placeholder of go, in one statement, for each document whose head held a
    placeholder the new text drops; no statement when none does. A released or purged
    row stays. A replace delete: the new revision supersedes what the old one held."""
    kept: dict[str, tuple[str, ...]] = {}
    for uri, (s, head) in dropped.items():
        if s is None or head is None or not (before := screen.placeholders(head.content)):
            continue
        refs = screen.placeholders(s.content)
        if not before.keys() <= refs.keys():
            kept[uri] = tuple(refs)
    if kept:
        with governance_journal.not_journalled("knowledge.reingest"):
            await held_items.retire_absent(org, namespace, kept)


@dataclass(frozen=True)
class HeldWrite:
    """The held rows of one namespace's write (`held_write`), put in before its document
    rows, and the stored rows of the same values they replace: `undo` puts the store back
    for the documents whose rows did not land."""

    rows: Sequence[dict[str, Any]] = ()
    replaced: Sequence[dict[str, Any]] = ()

    async def insert(self) -> None:
        await held_items.insert_held(self.rows)

    async def undo(self, source_uris: Collection[str] | None = None) -> None:
        """The rows of `source_uris` (every document's when None) taken back
        (`held_items.restore`). Logged, never raised: the write's own error answers."""

        def of(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
            return [r for r in rows if source_uris is None or r["source_uri"] in source_uris]

        try:
            with governance_journal.not_journalled("knowledge.reingest"):
                await held_items.restore(of(self.rows), of(self.replaced))
        except Exception as e:  # noqa: BLE001 — the write's own error is the answer, not this one
            log.warning(
                "screen: the held rows of a write that did not land stay: %s", type(e).__name__
            )


NO_HELD = HeldWrite()


async def held_write(rows: Sequence[dict[str, Any]]) -> HeldWrite:
    """`rows`, the held rows of one namespace's write, with the stored rows of their values
    they will replace, read before they go in."""
    if not rows:
        return NO_HELD
    replaced = await held_items.stored_rows(
        rows[0]["org"], rows[0]["namespace"], [(r["source_uri"], r["match_hmac"]) for r in rows]
    )
    return HeldWrite(rows, replaced)


def draft_text(s: Screened) -> str:
    """`s.content` as a draft stores it: each value this screen held masked instead. A
    draft keeps no held value: its row would replace the document's own row of the same
    value, and outlive a draft no one publishes."""
    text = s.content
    for span, (start, end) in sorted(
        zip(s.held, s.held_places, strict=True), key=lambda x: x[1], reverse=True
    ):
        text = text[:start] + screen.mask(span.kind) + text[end:]
    return text


def masked(text: str, allow: Sequence[Any] = ()) -> str:
    """A title, a description, a heading of a section path, or a table's cell or column
    name with every value masked but one an `allow` pattern (the source's, compiled)
    matches whole; it has no hidden form, so is never held, and a mask keys no value."""
    if not text:
        return text
    try:
        return screen.scan(
            text, policy="redact", allow=allow, hidden_reasons=False, hold_key=None
        ).text
    except Exception as e:  # noqa: BLE001 — a detector failure stores no part of the text
        _failed(e)
        return screen.mask(screen.DETECTOR_ERROR)


async def masked_all(texts: Sequence[str], allow: Sequence[Any] = ()) -> list[str]:
    """`masked` of each of `texts` in one worker-thread call: the detector runs off the
    event loop."""
    return await asyncio.to_thread(lambda: [masked(t, allow) for t in texts])


async def screen_artifact(
    org: str,
    namespace: str,
    source_uri: str,
    artifact: Artifact,
    policy: ScreenPolicy | None = None,
) -> tuple[Artifact, ArtifactScreen]:
    """An extracted artifact screened block by block before it is rendered: a block
    whose value is held holds the placeholder and is marked `secret_held`, so its chunk
    is cut apart, hidden and left unembedded; a block that holds a comment or a hidden
    element is marked with it (`_block_mark`). A heading's values, each heading of a
    block's section path (which every chunk cut from the block carries into its context,
    its metadata and its embedding) and a table's column names and cells (the source of
    its typed datasets) are masked, never held: none has a hidden form. A refusal raises
    SecretRefusedError."""
    open_ = await screen_open()
    pol = policy or policy_for(None)
    texts = [
        _Text(source_uri, b.text, "code:" if b.type == "code" else "", holds=b.type != "heading")
        for b in artifact.blocks
    ]
    paths = sorted({h for b in artifact.blocks for h in b.section_path})
    results, masked_paths = await _screened(org, namespace, texts, pol, open_, paths)
    for r in results:
        _refuse(r)
    path_of = dict(zip(paths, masked_paths, strict=True))
    out = ArtifactScreen(source_name=pol.source_name)
    blocks: list[Block] = []
    for b, r in zip(artifact.blocks, results, strict=True):
        s = _result(r, b.text, pol)
        mark = _block_mark(s, b) if open_ else None
        attrs = {**b.attrs, "hidden_text": mark} if mark else b.attrs
        path = tuple(path_of[h] for h in b.section_path)
        changed = s.content != b.text or mark or path != b.section_path
        blocks.append(replace(b, text=s.content, attrs=attrs, section_path=path) if changed else b)
        out.add(b.id, s)
    tables = await asyncio.to_thread(
        lambda: tuple(_masked_table(t, pol.allow) for t in artifact.tables)
    )
    out.drop_original = out.drop_original or tables != artifact.tables or masked_paths != paths
    return replace(artifact, blocks=tuple(blocks), tables=tables), out


@dataclass
class ArtifactScreen:
    """What screening an artifact did, for the publish: the blocks whose values were
    held, by id, and what the text alone no longer holds."""

    held: dict[str, Screened] = field(default_factory=dict)
    masked: int = 0
    tag_runs: int = 0
    drop_original: bool = False
    source_name: str = ""

    def add(self, block_id: str, s: Screened) -> None:
        self.masked += s.masked
        self.tag_runs += s.tag_runs
        self.drop_original = self.drop_original or s.drop_original
        if s.held:
            self.held[block_id] = s

    def joined(self, content: str, starts: Mapping[str, int]) -> Screened:
        """The artifact's screen as one text's: `content` its rendered text, in which
        each block starts at `starts` (by id, `hidden_text.Rendered.starts`); each held
        value's place in it. Its hidden spans are the blocks' marks, which the render
        makes."""
        held: list[screen.SecretSpan] = []
        places: list[tuple[int, int]] = []
        sealed: list[str] = []
        for block_id, s in self.held.items():
            at = starts[block_id]
            held += s.held
            places += [(a + at, b + at) for a, b in s.held_places]
            sealed += s.sealed
        return Screened(
            content=content,
            title="",
            description="",
            edits=screen.NO_EDITS,
            spans=(),
            held=tuple(held),
            held_places=tuple(places),
            sealed=tuple(sealed),
            masked=self.masked,
            tag_runs=self.tag_runs,
            drop_original=self.drop_original,
            source_name=self.source_name,
        )


def _block_mark(s: Screened, b: Block) -> dict[str, str] | None:
    """The `hidden_text` mark a screened block takes: a held value's, else that of the
    first comment or hidden element it holds, in part or whole. A block is served or left
    out whole, as its chunk is, so a paragraph with a comment inside is left out of agent
    reads as the same text written through `knowledge.upsert` hides the comment. An
    extractor's own mark is kept, and a heading takes none (it has no hidden form)."""
    held = next((sp for sp in s.spans if sp.reason == hidden_text.HELD), None)
    if held is not None:
        return {"reason": hidden_text.HELD, "place": held.place}
    if "hidden_text" in b.attrs or b.type == "heading" or not s.spans:
        return None
    return {"reason": s.spans[0].reason, "place": s.spans[0].place}


def _masked_table(t: Table, allow: Sequence[Any]) -> Table:
    """`t` with each column name and each text cell masked; `t` itself when none changes."""
    columns = tuple(replace(c, name=masked(c.name, allow)) for c in t.columns)
    rows = tuple(
        tuple(masked(c, allow) if isinstance(c, str) else c for c in row) for row in t.rows
    )
    if columns == t.columns and rows == t.rows:
        return t
    return replace(t, columns=columns, rows=rows)


__all__ = [
    "HELD_SPAN_PURPOSE",
    "HOLD_KEY_PURPOSE",
    "NO_HELD",
    "ArtifactScreen",
    "Counts",
    "HeldWrite",
    "ScreenPolicy",
    "Screened",
    "after_stored",
    "combined",
    "draft_text",
    "held_rows",
    "held_write",
    "hold_key",
    "masked",
    "masked_all",
    "owner_policy",
    "policy_for",
    "require_open",
    "retire_dropped",
    "screen_artifact",
    "screen_open",
    "screen_text",
    "screen_texts",
    "sync_turn",
    "turn_policy",
]
