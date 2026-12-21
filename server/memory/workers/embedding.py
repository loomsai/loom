"""Embedding recovery worker.

Scans for two kinds of row: stubs (`embedding_dim = 0`), written by paths that
can wait for a vector (such as `memory.promote` after a failed embed, or a copy
into another namespace), and memories whose key holds no live embedding row, or a
served one of other text among the memories just created, which a write that failed
before its stub can leave. It computes the embedding and writes a
replacement row that wins under ReplacingMergeTree FINAL: the excerpt, the
vector and the key-axis vector `memory.set` stores for the memory, built from
the stub's head (`_fill_of`). `memory.search` filters `embedding_dim > 0`, so
stubs are hidden until filled.

A row whose embed raises deterministically (content-policy, token limit)
accrues `embed_attempts` and retries; after `max_attempts` it's poisoned
(`embed_failed_at` set, skipped by the query filter) so one bad row can't
stall the batch. A key the provider refuses (401, Gemini's 400 for a bad key)
is not a row's failure: the identity's rows wait
`inference_refusal_cooldown_seconds` with no attempt spent. Nor is a call the
provider did not answer after the client's own retries (`ProviderUnavailableError`:
no connection, a timeout, a 429 or a 5xx). A probe follows it (`Outage.probe`):
when the provider answers the probe, the call's texts were the cause, so its batch is
isolated like any failed batch and a text it does not answer alone waits 30 s on its
own, no attempt spent. When it does not, the provider is down: the call's rows not
answered wait 30 s, and the pass starts no other call. How that compares with code
embedding recovery: docs/architecture/code-index-architecture.md ("Embeddings and vector
tables").
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import server.memory.store as memory_repo
from server.clients._http_errors import CredentialsRefused, refused_credentials, refused_key
from server.core import org_registry
from server.core.background import gather_or_cancel
from server.core.datetimes import utc_now
from server.core.errors import ProviderUnavailableError
from server.core.hashing import hash_text
from server.core.repo_base import query_all_sliced
from server.embedding import get_embedder
from server.embedding.documents import fit_inputs
from server.embedding.outage import Outage
from server.llm import customer, endpoint_posture, identity
from server.memory.app.model_attribution import attribution_for, memory_writers
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.memory_types import is_searchable_type
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.store import refusals
from server.memory.workers import repair_walk
from server.settings import settings
from server.workers import pass_context
from server.workers.holds import UNREAD_HOLD_S, Held, hold_seconds
from server.workers.status import record_pass

log = logging.getLogger(__name__)

_Embedded = tuple[list[float] | None, str]  # (vector, error)


def _batch_size() -> int:
    return settings.embedding_worker_batch_size


@dataclass(frozen=True)
class EmbeddingWorkerConfig:
    # Read each time a config is built, so the next pass takes an override.
    batch_size: int = field(default_factory=_batch_size)
    org_filter: str | None = None
    namespace_filter: str | None = None
    # Failed embeds past this count are poisoned and skipped on future passes.
    max_attempts: int = 5


@dataclass
class EmbeddingWorkerResult:
    embedded: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    poisoned: list[dict[str, Any]] = field(default_factory=list)
    # Memories with no embedding row of their text that were given a stub this pass.
    reconciled: list[dict[str, Any]] = field(default_factory=list)
    # Stubs the pass wrote nothing for and left to a later one (`_left_for_next_pass`).
    deferred: int = 0

    @property
    def embedded_count(self) -> int:
        return len(self.embedded)

    @property
    def failed_count(self) -> int:
        return len(self.failed)

    @property
    def poisoned_count(self) -> int:
        return len(self.poisoned)


async def _refresh_entities(rows: list[dict[str, Any]]) -> None:
    """Overwrite each pending row's `entities` with the CURRENT value from
    loom.memory. Best-effort: on any failure the stale snapshot ships (the
    divergence gauge is the detector), never the batch."""
    if not rows:
        return
    try:
        from server.core.ch import get_client

        keys = list({r["memory_key"] for r in rows})
        fresh = await query_all_sliced(
            get_client(),
            """
            SELECT org, namespace, agent, user_id, session_id, memory_key,
                   entities
            FROM loom.memory FINAL
            WHERE memory_key IN {keys:Array(String)} AND tombstoned_at IS NULL
            """,
            {"keys": keys},
            "keys",
        )
        by_ident = {
            (
                str(f["org"]),
                str(f["namespace"]),
                str(f["agent"]),
                str(f["user_id"]),
                str(f["session_id"]),
                str(f["memory_key"]),
            ): list(f["entities"] or [])
            for f in fresh
        }
        for r in rows:
            k = (
                str(r["org"]),
                str(r["namespace"]),
                str(r["agent"]),
                str(r["user_id"]),
                str(r["session_id"]),
                str(r["memory_key"]),
            )
            if k in by_ident:
                r["entities"] = by_ident[k]
    except Exception as e:  # noqa: BLE001 — additive freshness, never fatal
        log.debug("embedding worker: entity refresh skipped: %s", e)


def _fenced_version(r: dict[str, Any]) -> int | None:
    """The version a replacement of stub row `r` must carry.

    A fresh write-time version (build_embedding_row's default) makes the
    worker's row the newest for the key no matter when it was read: a
    memory.set that rewrote the memory between the stub SELECT and this
    INSERT loses under FINAL, and the memory is searchable forever by the
    text it no longer has. stub_version + 1 is newer than the stub (so the
    replacement wins over it) and older than any later write (versions are
    nanosecond timestamps, so +1 never overtakes a real later write). A stub
    without a version falls back to the default.
    """
    v = r.get("version")
    try:
        return int(v) + 1 if v else None
    except (TypeError, ValueError):
        return None


def _carry_signals(r: dict[str, Any]) -> dict[str, Any]:
    """Identity + every denormalized column from the stub row.

    memory_embeddings is ReplacingMergeTree(version); a replacement that omits
    any column resurrects its schema default under FINAL. created_at is carried
    verbatim to preserve the memory's true age for recency decay /
    chronological ranking; version is the stub's + 1 (`_fenced_version`) so
    a re-embed never outranks a write that happened after the stub was read.
    """
    return {
        "version": _fenced_version(r),
        "org": r["org"],
        "namespace": r["namespace"],
        "agent": r["agent"],
        "user_id": r["user_id"],
        "session_id": r["session_id"],
        "memory_key": r["memory_key"],
        "memory_type": r["memory_type"],
        "scope": r["scope"],
        "run_id": r.get("run_id") or "-",
        "created_at": r.get("created_at"),
        "entities": list(r.get("entities") or []),
        "tags": list(r.get("tags") or []),
        "valid_at": r.get("valid_at"),
        "expires_at": r.get("expires_at"),
        "valid_to": r.get("valid_to"),
        "invalid_at": r.get("invalid_at"),
        "temporal_anchor": r.get("temporal_anchor"),
        "temporal_confidence": float(r.get("temporal_confidence") or 0.0),
        "reinforcement_count": int(r.get("reinforcement_count") or 1),
        "last_reinforced_at": r.get("last_reinforced_at"),
        "mentioned_at": r.get("mentioned_at"),
        "source_resource_id": r.get("source_resource_id") or "",
        # Provenance + attestation + conflict stamp: ranking
        # reads source_class and verified; omitting them here would reset both
        # to their DEFAULT on every re-embed.
        "source_class": r.get("source_class") or "",
        "verified": int(r.get("verified") or 0),
        "conflict_checked_at": r.get("conflict_checked_at"),
        # The write the row mirrors: the conflict pass tells revisions apart by it.
        "content_sha256": r.get("content_sha256") or "",
        "status": r.get("status") or "active",
        "confidence": float(r.get("confidence") or 1.0),
        "memory_key_embedding": list(r.get("memory_key_embedding") or []),
        "memory_key_embedding_dim": int(r.get("memory_key_embedding_dim") or 0),
        "files": list(r.get("files") or []),
        "concepts": list(r.get("concepts") or []),
    }


@dataclass
class _Fill:
    """The texts `memory.set` stores and embeds for a stub's memory (`embedding_texts`),
    and the key-axis vector once the provider returned it."""

    excerpt: str
    embed_text: str
    key_text: str
    key_vector: list[float] = field(default_factory=list)


def _fill_of(r: dict[str, Any], head: dict[str, Any] | None) -> _Fill | None:
    """`memory.set`'s texts for stub `r`, built from its head's type and stored value by
    the one rule (`embedding_texts`). A stub carries the whole value or an excerpt of
    it, and only the head says which.

    None, and the stub's own text is embedded as it is stored, for a shared stub (its
    text is its promoted source's excerpt), for a type `memory.set` never embeds (a
    profile section's stub carries the profile leg's text) and for a head that is not
    the stub's content: absent on a lagging read, or of another hash, whose fill the
    insert refuses. Two rows stored without a hash prove no shared content."""
    if head is None or str(r.get("scope") or "") == "shared":
        return None
    memory_type = str(head.get("memory_type") or "")
    sha = hash_text(r.get("content_sha256"))
    if not is_searchable_type(memory_type) or not is_content_hash(sha):
        return None
    if sha != hash_text(head.get("content_sha256")):
        return None
    raw = str(head.get("value") or "")
    return _Fill(
        *embedding_texts(
            memory_type, memory_repo.parse_memory_value(raw), raw, str(r["memory_key"])
        )
    )


async def _embed_group(
    embedder: Any,
    rows: list[dict[str, Any]],
    fills: list[_Fill | None],
    got: list[_Embedded],
    outage: Outage,
) -> None:
    """One provider batch for the rows of one customer: each row's embed text, then the
    key-axis texts of their fills, each once. Sets `got[i]` to row i's `(vector, error)`.

    A call the pass cuts, or that finds the provider down, sets the rows whose texts came
    back before that: an error found while a failed batch was being isolated still spends
    its row's attempt, and a text not answered alone still gives its row a retry time, or
    a part whose every text fails would be retried forever. Its other rows keep `got`'s
    HELD."""
    texts = [f.embed_text if f else r["content_excerpt"] for r, f in zip(rows, fills, strict=True)]
    key_texts = sorted({f.key_text for f in fills if f and f.key_text})
    embedded: list[_Embedded] = []
    try:
        # Cut once, before a failed batch is halved.
        sent = await fit_inputs(embedder, texts + key_texts, path="memory")
        await _embed_batch(embedder, sent, embedded, outage)
    except (asyncio.CancelledError, ProviderUnavailableError):
        _settle(rows, fills, key_texts, embedded, got)
        raise
    _settle(rows, fills, key_texts, embedded, got)


def _settle(
    rows: list[dict[str, Any]],
    fills: list[_Fill | None],
    key_texts: list[str],
    embedded: list[_Embedded],
    got: list[_Embedded],
) -> None:
    """Sets `got[i]` from `embedded`, the results so far of each row's text and then of
    `key_texts`. A row is embedded when both of its vectors came back: its key-axis vector
    is set on its fill, and a key-axis text the provider refused fails its rows with that
    text's error. A row still waiting for one of its texts is left as it is.

    A row whose text the provider did not answer alone after a probe it answered (HELD)
    waits on its own, no attempt spent, while its writer's other rows go on."""
    # Not strict: `embedded` is short when the call was cut.
    key_results = dict(zip(key_texts, embedded[len(fills) :], strict=False))
    unanswered: list[dict[str, Any]] = []
    for i, (row, f, (vector, error)) in enumerate(zip(rows, fills, embedded, strict=False)):
        if vector is not None and f is not None and f.key_text:
            if f.key_text not in key_results:
                continue
            key_vector, key_error = key_results[f.key_text]
            if key_vector is None:
                vector, error = None, key_error
            else:
                f.key_vector = key_vector
        got[i] = (vector, error)
        if error == HELD:
            unanswered.append(row)
    _retry_at(unanswered, UNREAD_HOLD_S)


async def _embed_rows(
    embedder: Any,
    rows: list[dict[str, Any]],
    writers: dict[tuple[str, ...], str] | None = None,
    fills: list[_Fill | None] | None = None,
    started: float | None = None,
) -> list[_Embedded]:
    """Embed each writer's rows together; held identities retry without spending attempts.
    `fills`, one per row, holds the texts of a row whose head was read (`_fill_of`); a
    row without one is embedded by its own `content_excerpt`.

    Up to `embedding_worker_concurrency` calls run at once, each for one writer's rows; a
    writer with more than the pass's rows over that many is cut into parts, so one org's
    backlog keeps every call busy. No call starts past half the pass's deadline (counted
    from `started`, the pass's start), and the calls still running at three quarters of it
    are cut, so the last quarter writes what the calls found: a cut call keeps the vectors
    and errors of its rows whose texts came back (`_embed_group`). Once a call finds the
    provider down (`Outage.down`), no other call starts. A cut call's other rows, and those
    of the parts no call took, come back HELD with no retry time (`_left_for_next_pass`):
    nothing is written for them and the next pass takes them again."""
    from server.workers.registry import pass_deadline_seconds

    deadline = pass_deadline_seconds("embedding_worker")
    started = time.monotonic() if started is None else started
    stop_at, cut_at = started + deadline / 2, started + deadline * 3 / 4
    fills = fills or [None] * len(rows)
    if writers is None:
        writers = await memory_writers(rows) if identity.reads_writer() else {}
    # Read once a pass, so a hold's key has the shape of the group it holds.
    apart = endpoint_posture.keeps_namespaces_apart()
    groups = await customer.groups((attribution_for(r, writers) for r in rows), apart=apart)
    width = int(settings.embedding_worker_concurrency)
    share = -(-len(rows) // width)
    parts = [
        (who, positions[i : i + share])
        for who, positions in groups.items()
        for i in range(0, len(positions), share)
    ]
    # One slot per row of each part, set as its call answers: a cut call keeps what it found.
    got: list[list[_Embedded]] = [[(None, HELD)] * len(positions) for _, positions in parts]
    untaken = iter(zip(parts, got, strict=True))
    # Shared by the calls: an answer to any of them says the provider is up.
    outage = Outage()
    down = False

    async def take_parts() -> None:
        nonlocal down
        for (who, positions), slots in untaken:
            if down or time.monotonic() >= stop_at:
                return
            if await _embed_part(
                embedder, rows, positions, who, writers, fills, slots, outage, apart=apart
            ):
                down = True  # every other call would wait out the same retries

    try:
        async with asyncio.timeout(cut_at - time.monotonic()) as cut:
            await gather_or_cancel(*(take_parts() for _ in range(min(width, len(parts)))))
    except TimeoutError:
        if not cut.expired():
            raise
    out: list[_Embedded] = [(None, HELD)] * len(rows)
    for (_, positions), slots in zip(parts, got, strict=True):
        for i, one in zip(positions, slots, strict=True):
            out[i] = one
    if cut.expired():
        log.warning(
            "embedding worker: calls still running near the pass's deadline were cut; "
            "%d rows left for a later pass",
            sum(_left_for_next_pass(r, err) for r, (_, err) in zip(rows, out, strict=True)),
        )
    return out


def _left_for_next_pass(row: dict[str, Any], error: str) -> bool:
    """A row the pass writes nothing for: HELD with no retry time, because the pass had no
    time left for it, or its org's model calls were switched off after the pass read it."""
    return error == HELD and row.get("embed_retry_at") is None


async def _embed_part(
    embedder: Any,
    rows: list[dict[str, Any]],
    positions: list[int],
    who: customer.Attribution,
    writers: dict[tuple[str, ...], str],
    fills: list[_Fill | None],
    got: list[_Embedded],
    outage: Outage,
    *,
    apart: bool,
) -> bool:
    """Sets `got[j]` to the `(vector, error)` of the row at `positions[j]`, all of writer
    `who`; a held row keeps its HELD. True when the call found the provider down. `apart`
    is whether the pass keeps namespaces apart (`customer.groups`)."""
    group = [rows[i] for i in positions]
    remaining = max(
        _HELD_WHO.left(identity.split_by(attribution_for(r, writers), apart=apart)) for r in group
    )
    if remaining > 0:
        _hold(group, writers, remaining, apart=apart)
        return False
    try:
        with customer.attributed(who):
            if not customer.names_one():
                got[:] = [(None, customer.NO_CUSTOMER)] * len(positions)
                return False
            await _embed_group(embedder, group, [fills[i] for i in positions], got, outage)
    except customer.ModelCallsDisabled:
        return False  # the next selection passes over a switched-off org
    except customer.GROUP_HOLDS as e:
        _hold(group, writers, hold_seconds(e), apart=apart)
    except CredentialsRefused as e:
        # The key, not a row: an attempt spent per row would poison every one of
        # them before an operator fixes it.
        log.warning("embedding worker: the provider refused org %s's key (%s)", who.org, e.args[0])
        pass_context.note_failure(e, f"embed:{who.org}")
        _hold(group, writers, settings.inference_refusal_cooldown_seconds, apart=apart)
    except ProviderUnavailableError as e:
        # The provider, not a row: it answered neither a call nor the probe after it
        # (`Outage.probe`). An attempt spent per row would poison every row an outage
        # of a few passes reached; the rows not answered wait, no attempt spent.
        log.warning("embedding worker: the provider did not answer for org %s (%s)", who.org, e)
        pass_context.note_failure(e, f"embed:{who.org}")
        _hold(group, writers, UNREAD_HOLD_S, apart=apart)
        return True
    return False


# Held rows retain their embedding attempts.
HELD = "model call held"

_HELD_WHO: Held[Any] = Held()


def _hold(
    rows: list[dict[str, Any]],
    writers: dict[tuple[str, ...], str],
    seconds: float,
    *,
    apart: bool,
) -> None:
    """Persist a retry time without spending an embedding attempt, and leave the writers'
    other rows until then."""
    _HELD_WHO.hold(
        (identity.split_by(attribution_for(r, writers), apart=apart) for r in rows), seconds
    )
    _retry_at(rows, seconds)


def _retry_at(rows: list[dict[str, Any]], seconds: float) -> None:
    """Persist a retry time on `rows` without spending an embedding attempt."""
    until = utc_now() + timedelta(seconds=seconds)
    for row in rows:
        row["embed_retry_at"] = until


# A failed batch is halved until a part holds at most this many texts; each text of a failed
# part is then embedded alone. Halving finds one bad text in a few calls, but takes about 2n
# calls when every text fails (a 403 for each); embedding the small parts one text at a time
# keeps that case near n.
# not a setting: only trades calls between those two cases, nothing a deployment sizes
_ALONE_UP_TO = 100


async def _embed_batch(
    embedder: Any, texts: list[str], out: list[_Embedded], outage: Outage
) -> None:
    """Appends `(vector, error)` per input to `out`, batching the happy path. The results
    go in as each call answers, in input order, so a cut call keeps those it got.

    One `embed_many` call per batch instead of one per row: the embedder sends as
    few requests as the provider takes, where single-text calls cost ~242ms each.

    This worker's value is its per-row failure accounting — attempts bumped,
    poison detected, a retry stub re-inserted with that row's own error.
    `embed_many` raises for the whole batch, so batching alone would fail every
    row for one bad input and lose every individual error.

    Hence: batch first, and on a batch failure other than a hold or a refused key
    (`CredentialsRefused`, which holds the group) embed its halves the same way, down
    to parts of `_ALONE_UP_TO` texts embedded one at a time, so one poison row cannot
    fail its neighbours and still gets its own error string. A call per text of a
    pass of thousands would outlast the pass's deadline, and the bad row would never
    be counted. Every vector here is stored, so every call is `embed_many` (the raw
    text); `embed` is the query path and normalises whitespace.

    A call the provider did not answer after the client's retries is followed by a probe
    (`Outage.probe`), since one text can draw a 5xx or a timeout every time. When the
    provider answers it, a batch is isolated the same way and a text sent alone gets HELD,
    its attempts unspent; a few such texts after an answered probe send no probe of their
    own (`Outage.left_alone`). When the probe goes unanswered, the provider is down
    (`outage`), and `ProviderUnavailableError` propagates, as it does with no probe from any
    call the provider leaves unanswered after that.

    A length mismatch from `embed_many` is treated as a hard failure rather than
    zipped: pairing vectors to the wrong rows would attach one memory's embedding
    to another and silently corrupt retrieval, which is far worse than being slow.
    """
    if not texts:
        return
    if len(texts) > 1:
        try:
            vecs = await embedder.embed_many(texts)
            outage.answered()
            if len(vecs) == len(texts):
                out.extend((v, "") for v in vecs)
                return
            log.warning(
                "embedding worker: embed_many returned %d vectors for %d inputs; "
                "refusing to pair them and isolating them",
                len(vecs),
                len(texts),
            )
        except customer.HOLDS:
            raise  # the org is switched off, or may be: no row's attempt is spent
        except ProviderUnavailableError as e:
            if outage.down or not await outage.probe(embedder):
                raise  # every part would wait out the same retries
            log.info("embedding worker: batch of %d not answered (%s); isolating it", len(texts), e)
        except Exception as e:  # noqa: BLE001 — a failed batch is split down to its rows
            outage.answered()
            if refused := refused_key(e):
                raise CredentialsRefused(refused) from None
            log.info(
                "embedding worker: batch of %d failed (%s: %s); isolating it",
                len(texts),
                type(e).__name__,
                e,
            )
        if len(texts) > _ALONE_UP_TO:
            half = len(texts) // 2
            await _embed_batch(embedder, texts[:half], out, outage)
            await _embed_batch(embedder, texts[half:], out, outage)
            return
    await _embed_alone(embedder, texts, out, outage)


async def _embed_alone(
    embedder: Any, texts: list[str], out: list[_Embedded], outage: Outage
) -> None:
    """`_embed_batch`'s calls of one text each."""
    for t in texts:
        try:
            one = await embedder.embed_many([t])
            outage.answered()
            if len(one) != 1:
                raise RuntimeError(f"embed_many returned {len(one)} vectors for 1 input")
            out.append((one[0], ""))
        except customer.HOLDS:
            raise
        except ProviderUnavailableError:
            if outage.down or not await outage.left_alone(embedder):
                raise
            out.append((None, HELD))  # this text alone: it waits, its attempts unspent
        except Exception as e:  # noqa: BLE001 — per-row isolation is the point
            outage.answered()
            if refused := refused_key(e):
                raise CredentialsRefused(refused) from None
            # A 403 as its status and code: the provider's message can quote the key.
            out.append((None, refused_credentials(e) or f"{type(e).__name__}: {e}"[:512]))


async def _stub_heads(rows: list[dict[str, Any]]) -> dict[memory_repo.IdentityKey, dict[str, Any]]:
    """The live head of each private stub's key, in the pass's keyed read: its
    sensitivity says whether the stub may be filled (`_stubs_still_served`), and its
    type and value are what the fill's texts are built from (`_fill_of`)."""
    from server.memory.store import read_your_writes_enabled

    own = {memory_repo.identity_key(r) for r in rows if str(r.get("scope") or "") != "shared"}
    return await memory_repo.stub_heads(sorted(own), sequential=read_your_writes_enabled())


async def _stubs_still_served(
    rows: list[dict[str, Any]],
    heads: dict[memory_repo.IdentityKey, dict[str, Any]],
    stub_embedding: list[float],
    now: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The stubs whose head (`_stub_heads`) may still keep a vector, and tombstones
    (two above the stub, its excerpt cleared) for the rest. Shared stubs require their
    promoted source proof before any provider work; an unbacked cache row is withheld."""
    from server.core.ch import get_client
    from server.memory.store import read_your_writes_enabled
    from server.memory.store.shared import shared_embedding_source

    shared = {
        id(row)
        for row in rows
        if row.get("scope") == "shared"
        and await shared_embedding_source(row, ch=get_client()) is not None
    }
    own = [r for r in rows if str(r.get("scope") or "") != "shared"]
    sequential = read_your_writes_enabled()

    def served(r: dict[str, Any]) -> bool:
        if str(r.get("scope") or "") == "shared":
            return id(r) in shared
        head = heads.get(memory_repo.identity_key(r))
        if head is None:
            return not sequential
        return str(head.get("sensitivity") or "") != "high"

    keep = [r for r in rows if served(r)]
    dropped = [
        memory_repo.build_embedding_row(
            **{**_carry_signals(r), "version": int(r["version"]) + 2},
            content_excerpt="",
            embedding_model=r["embedding_model"],
            embedding_dim=0,
            embedding=stub_embedding,
            tombstoned_at=now,
        )
        for r in own
        if not served(r)
    ]
    return keep, dropped


def _replacement_rows(
    r: dict[str, Any],
    vec: list[float],
    embedder: Any,
    stub_embedding: list[float],
    now: datetime,
    fill: _Fill | None = None,
) -> list[dict[str, Any]]:
    """The embedded row for stub `r`, plus a tombstone of the stub when it is
    labelled with a model other than the served one. embedding_model is in
    the sort key, so the new model's row is a new key: without the tombstone
    the stub stays dim=0 and is re-picked, and re-embedded, every pass.

    With `fill` the row holds what `memory.set` stores for the memory: its excerpt and
    its key-axis vector, all zeros at dim 0 for a key with no axis text. Without, the
    stub's own text and key-axis columns."""
    common = {
        **_carry_signals(r),
        "content_excerpt": r["content_excerpt"],
        "embed_attempts": int(r.get("embed_attempts") or 0),
        "embed_last_error": "",
        "embed_failed_at": None,
    }
    if fill is not None:
        common |= {
            "content_excerpt": fill.excerpt,
            "memory_key_embedding": fill.key_vector or [0.0] * embedder.dim,
            "memory_key_embedding_dim": embedder.dim if fill.key_text else 0,
        }
    rows = [
        memory_repo.build_embedding_row(
            **common,
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dim,
            embedding=vec,
            tombstoned_at=None,
        )
    ]
    if r["embedding_model"] != embedder.model_name:
        rows.append(
            memory_repo.build_embedding_row(
                **common,
                embedding_model=r["embedding_model"],
                embedding_dim=0,
                embedding=stub_embedding,
                tombstoned_at=now,
            )
        )
    return rows


# The orphan reconciliation reads the memories that just arrived on every pass, and one
# slice of its walk over every memory (`repair_walk`).
_walk = repair_walk.Walk("embedding_worker")


async def _queue_orphans(
    cfg: EmbeddingWorkerConfig, model: str, refused: list[str]
) -> list[dict[str, Any]]:
    """Queue a stub for each head of the window (`embedding_worker_orphan_recent_seconds`,
    0 = none) and of the walk's slice that holds no live embedding row of its text,
    leaving the `refused` orgs' heads; returns the stubs written. The walk passes the
    `refused` orgs, and moves past the slice once its stubs are queued."""
    orphans: list[dict[str, Any]] = []
    recent = int(settings.embedding_worker_orphan_recent_seconds)
    if recent > 0:
        orphans = await memory_repo.find_memories_without_embedding_rows(
            batch_size=cfg.batch_size,
            embedding_model=model,
            since_seconds=recent,
            org_filter=cfg.org_filter,
            namespace_filter=cfg.namespace_filter,
        )
    step = await _walk.next_slice(
        passed_over=frozenset(refused),
        org_filter=cfg.org_filter,
        namespace_filter=cfg.namespace_filter,
    )
    stopped_at = None
    if step is not None:
        scan = await memory_repo.find_orphans_in_slice(
            batch_size=cfg.batch_size,
            key_slice=step.key_slice,
            namespace_filter=cfg.namespace_filter,
        )
        stopped_at = scan.stopped_at
        seen = {memory_repo.identity_key(o) for o in orphans}
        orphans += [h for h in scan.heads if memory_repo.identity_key(h) not in seen]
    orphans = [o for o in orphans if org_registry.takes_work(o["org"], refused)]
    queued = await memory_repo.queue_heads_for_embedding(orphans, embedding_model=model)
    if step is not None:
        await _walk.finish(step, stopped_at=stopped_at)
    return queued


def _outcome(result: EmbeddingWorkerResult, *, idle: bool, rows_written: int) -> dict[str, Any]:
    """The pass's counts for the registry, the pass row and the status row
    (`outcome_<key>`). `idle` — nothing
    arrived, nothing to fill — also marks the pass so the supervisor sleeps
    the idle interval (30 s) instead of the 5 s interval; the first pass
    that writes a row brings the 5 s back."""
    if idle:
        pass_context.mark_idle()
    return {
        "embedded_count": result.embedded_count,
        "failed_count": result.failed_count,
        "poisoned_count": result.poisoned_count,
        "deferred": result.deferred,
        "rows_written": rows_written,
        "idle": idle,
    }


def _record_fill_outcomes(
    replacements: list[dict[str, Any]], retries: list[dict[str, Any]], result: EmbeddingWorkerResult
) -> None:
    result.embedded = [
        {"namespace": row["namespace"], "memory_key": row["memory_key"]}
        for row in replacements
        if row.get("tombstoned_at") is None and row.get("embedding_dim", 0) > 0
    ]
    result.failed, result.poisoned = [], []
    for row in retries:
        if row.get("embed_last_error") == HELD:
            continue
        target = result.poisoned if row.get("embed_failed_at") is not None else result.failed
        target.append(
            {
                "namespace": row["namespace"],
                "memory_key": row["memory_key"],
                "attempts": row.get("embed_attempts", 0),
                "error": row.get("embed_last_error", ""),
            }
        )


async def _insert(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`insert_embedding_rows` of a pass's rows, sent together. When an erasure holds one of
    their scopes, by its refusal lock (`refusals.RefusalLocked`) or its unfinished ledger
    row (`refusals.ErasureUnfinished`), they are sent again a namespace at a time, and a
    namespace that only session erasures refuse is sent a session at a time, since those
    hold back only their own sessions' rows: the vectors already paid for land for every
    other scope, and the held one's stubs wait for the next pass."""
    try:
        return await memory_repo.insert_embedding_rows(rows)
    except (refusals.RefusalLocked, refusals.ErasureUnfinished):
        log.info("embedding worker: an erasure holds a scope; one namespace at a time")
    inserted: list[dict[str, Any]] = []
    for (org, namespace), group in _split(rows, "org", "namespace").items():
        try:
            inserted += await memory_repo.insert_embedding_rows(group)
        except refusals.RefusalLocked:
            log.info("embedding worker: an erasure holds %s/%s; its stubs wait", org, namespace)
        except refusals.ErasureUnfinished as e:
            if e.whole_namespace:
                log.info("embedding worker: an erasure holds %s/%s; its stubs wait", org, namespace)
            else:
                log.info("embedding worker: an erasure holds part of %s/%s", org, namespace)
                inserted += await _insert_sessions(group)
    return inserted


async def _insert_sessions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One namespace's rows, a session at a time; a lone session is the held one. An erasure that
    reaches the whole namespace stops the rest: none of their sends can land."""
    sessions = _split(rows, "session_id")
    if len(sessions) == 1:
        return []
    inserted: list[dict[str, Any]] = []
    for (session,), group in sessions.items():
        try:
            inserted += await memory_repo.insert_embedding_rows(group)
        except refusals.RefusalLocked:
            # A page holds the namespace, or a user of these rows, not the session.
            log.info("embedding worker: an erasure lock holds session %s's stubs", session)
        except refusals.ErasureUnfinished as e:
            log.info("embedding worker: an erasure holds session %s; its stubs wait", session)
            if e.whole_namespace:
                break
    return inserted


def _split(
    rows: list[dict[str, Any]], *columns: str
) -> dict[tuple[str, ...], list[dict[str, Any]]]:
    """`rows` grouped by their values of `columns`, in the order they come."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(tuple(str(row.get(c) or "-") for c in columns), []).append(row)
    return groups


async def _reconcile(
    cfg: EmbeddingWorkerConfig, embedder: Any, refused: list[str], result: EmbeddingWorkerResult
) -> None:
    """Queue a stub for each memory whose key holds no live embedding row, so the stub
    drain picks it up. `find_embedding_stubs` only sees `embedding_dim = 0` rows; a
    memory with no sibling row is invisible to it, so nothing would ever embed it and it
    would stay unsearchable while the embed gauge reads 0. Never raises."""
    # This is the repair, not the path: a writer that stores a memory without its vector
    # queues the stub itself (`queue_for_embedding`), and this scan covers a write that
    # failed between its memory insert and its stub and left the key with no live
    # embedding row or, among the memories of the window, with a served row of other
    # text. It takes a head only once it is older than the grace (`in_flight_cutoff`): a
    # younger one may be a write between its two inserts, and a stub over that writer's
    # vector is filled without its conflict mark. Under the Postgres authority a head
    # whose search document a delivery still owes is left to that delivery at any age
    # (`keys_owed_document`). The stub is the one a writer queues, under the model this
    # embedder fills it with, and the writer's rule decides each key
    # (`queue_heads_for_embedding`): a head the scan returned whose served slot holds
    # its text by now gets none.
    try:
        reconciled = await _queue_orphans(cfg, embedder.model_name, refused)
        if reconciled:
            result.reconciled = [
                {"namespace": o["namespace"], "memory_key": o["memory_key"]} for o in reconciled
            ]
            log.warning(
                "embedding worker: reconciled %d memories that had NO embedding "
                "row of their text (unsearchable by it until now)",
                len(reconciled),
            )
    except Exception as e:  # noqa: BLE001 — repair is additive; never break the pass
        # The pass goes on, the supervisor hears about it.
        log.warning("embedding worker: reconciliation pass failed: %s", e)
        pass_context.note_failure(e, "reconciliation")


async def run_pass(
    cfg: EmbeddingWorkerConfig | None = None,
) -> EmbeddingWorkerResult:
    """Embed all stub rows (one batch up to cfg.batch_size)."""
    cfg = cfg or EmbeddingWorkerConfig()
    result = EmbeddingWorkerResult()
    started = time.monotonic()

    with record_pass("embedding_worker") as rec:
        # Hoisted above reconciliation: the stub's `embedding_model` must match what
        # this embedder will write, because that column is part of the dedup key.
        embedder = get_embedder()
        # Stubs are marked by embedding_dim=0 (search filters embedding_dim>0
        # and the drain fills them), so the vector value is irrelevant. Empty:
        # the insert pads it to the width a coded column takes.
        stub_embedding: list[float] = []
        refused = await org_registry.work_refused()
        if refused is None:  # a shut cell gate: nothing may be taken
            return result

        await _reconcile(cfg, embedder, refused, result)

        rows = await memory_repo.find_embedding_stubs(
            batch_size=cfg.batch_size,
            max_attempts=cfg.max_attempts,
            org_filter=cfg.org_filter,
            namespace_filter=cfg.namespace_filter,
            exclude_orgs=await customer.switched_off_orgs() | set(refused),
        )
        rows = [r for r in rows if org_registry.takes_work(r["org"], refused)]

        replacements: list[dict[str, Any]] = []
        retries: list[dict[str, Any]] = []
        # tz-aware: clickhouse-connect reads naive datetimes as client-local.
        now = datetime.now(UTC)
        # A stub whose head is now 'high' (or gone, on a sequential read) is never sent
        # to the embedding provider: its excerpt may hold the high text. It is retired.
        heads = await _stub_heads(rows)
        rows, dropped = await _stubs_still_served(rows, heads, stub_embedding, now)
        if dropped:
            dropped = await _insert(dropped)
        writers = await memory_writers(rows) if rows and identity.reads_writer() else {}
        if rows:
            # The texts memory.set stores and embeds for each stub's memory.
            fills = [_fill_of(r, heads.get(memory_repo.identity_key(r))) for r in rows]
            embedded = await _embed_rows(embedder, rows, writers, fills, started)
            for r, fill, (vec, embed_err) in zip(rows, fills, embedded, strict=True):
                if vec is None and embed_err == HELD:
                    if _left_for_next_pass(r, embed_err):
                        result.deferred += 1
                        continue
                    retries.append(
                        memory_repo.build_embedding_row(
                            **_carry_signals(r),
                            content_excerpt=r["content_excerpt"],
                            embedding_model=r["embedding_model"],
                            embedding_dim=0,
                            embedding=stub_embedding,
                            embed_attempts=int(r.get("embed_attempts") or 0),
                            embed_last_error=HELD,
                            embed_retry_at=r["embed_retry_at"],
                        )
                    )
                    continue
                if vec is None:
                    new_attempts = int(r.get("embed_attempts") or 0) + 1
                    err = embed_err
                    is_poisoned = new_attempts >= cfg.max_attempts or err == customer.NO_CUSTOMER
                    # Re-insert the stub with bumped failure state (stays embedding_dim=0).
                    retries.append(
                        memory_repo.build_embedding_row(
                            **_carry_signals(r),
                            content_excerpt=r["content_excerpt"],
                            embedding_model=r["embedding_model"],
                            embedding_dim=0,
                            embedding=stub_embedding,
                            tombstoned_at=None,
                            embed_attempts=new_attempts,
                            embed_last_error=err,
                            embed_failed_at=now if is_poisoned else None,
                        )
                    )
                    target = result.poisoned if is_poisoned else result.failed
                    target.append(
                        {
                            "namespace": r["namespace"],
                            "memory_key": r["memory_key"],
                            "attempts": new_attempts,
                            "error": err,
                        }
                    )
                    log.warning(
                        "embedding worker: %s ns=%s key=%s attempt=%d err=%s",
                        "POISONED" if is_poisoned else "retry",
                        r["namespace"],
                        r["memory_key"],
                        new_attempts,
                        err,
                    )
                    continue
                replacements.extend(_replacement_rows(r, vec, embedder, stub_embedding, now, fill))
            # Refresh mutable facets, then report only acknowledged publications.
            await _refresh_entities(replacements + retries)
            replacements = await _insert(replacements)
            await memory_repo.retire_copies_under_unembedded_heads(replacements)
            await memory_repo.index_late_rows(replacements)
            retries = await _insert(retries)
            _record_fill_outcomes(replacements, retries, result)

        rec.outcome = _outcome(
            result,
            idle=not rows and not result.reconciled,
            rows_written=len(replacements) + len(retries) + len(result.reconciled) + len(dropped),
        )

    log.info(
        "embedding worker: embedded=%d failed=%d poisoned=%d deferred=%d",
        result.embedded_count,
        result.failed_count,
        result.poisoned_count,
        result.deferred,
    )
    return result


__all__ = ["EmbeddingWorkerConfig", "EmbeddingWorkerResult", "run_pass"]
