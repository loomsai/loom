"""Read receipts: the revision of each item an agent read's answer carried.

`loom.read_receipts` holds one row per memory row or document chunk an answer carried:
the item, the revision the read held, and who read it in which request and run. It
answers "which revision of this did that run see" after the item has changed, which the
exposure ledger (keys only) cannot. It holds identifiers and a hash, never content or
query text.

Two halves meet in the op's wrapper (`records_receipts`), applied where the op is
declared:

- The code that holds a row while the op runs notes its revision (`note_memory`,
  `note_document` and the helpers over them). A note is kept only while a receipted op
  is running and never under private work, so a private connected source's reads leave
  nothing.
- When the handler returns, the wrapper asks the answer which items it carried
  (`items_of`) and writes a row for each. An item the op trimmed has no row. A revision
  comes from the answer or from a note made while the op ran, never from a later read.

The write is gated: `read_receipts_enabled`, every live replica on the table's migration
or later (an older one's erasure has no step for it), and a request that read no mirrored
source. The rows join the process's read batch (`read_batch`), which sends them one insert
an interval, so receipts hold a fixed insert rate whatever the read rate, and a slow store
drops receipts instead of refusing reads. A missing receipt reads as "not recorded".
"""

from __future__ import annotations

import dataclasses
import functools
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from typing import Any, Literal, Protocol

from server.core import instances, request_work
from server.core.ch import own_write_reads
from server.core.diagnostics import public_diagnostics
from server.core.hashing import as_valid_unicode, hash_text
from server.core.naming import is_reserved_name, named
from server.core.past_time import Coverage, record_bound_ns
from server.memory.app import read_batch, recall_credit
from server.memory.app.served_reads import reader, stack_keys
from server.memory.domain.read_receipts import (
    CODE_CATCH_UP,
    DOCUMENT,
    MEMORY,
    SKILL,
    Item,
    Noted,
    Notes,
    add_note,
    every_noted,
    receipts,
)
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_types import hit_row
from server.memory.domain.trust import row_content_sha256
from server.memory.store import read_receipts as store
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The revisions noted while a receipted op runs; None outside one. A note mutates the
# dict and never sets the variable, so every task the handler starts shares it.
_notes: ContextVar[Notes | None] = ContextVar("loom_read_receipt_notes", default=None)

# The table's rows in the process's read batch, which counts and logs those it loses.
RECEIPTS = read_batch.register(store.TABLE, store.insert)
# What the process did not record since it started, before the rows reached the batch.
# Only its log lines report these, so each line carries its total and two lines subtract
# to the loss between them. Each kind is logged at most once a minute, through the table.
_unrecorded = 0  # answers, while the replica gate was closed
_raised = 0  # answers, whose rows could not be built or queued

# What an answer's items are, from the op's input and output.
ItemsOf = Callable[[Any, Any], Iterable[Item]]


# ------------------------------------------------------------------------- noting


def _open_notes() -> Notes | None:
    """The running op's notes; None outside a receipted op and under private work."""
    notes = _notes.get()
    return notes if notes is not None and public_diagnostics() else None


def _never_fails[**P](note: Callable[P, None]) -> Callable[P, None]:
    """A note runs inside the read it describes and must not fail it."""

    @functools.wraps(note)
    def safe(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            note(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 — a note must not fail the read
            log.warning("read-receipt note failed (non-fatal): %s", e)

    return safe


@_never_fails
def note_memory(
    namespace: str,
    key: str,
    *,
    version: int,
    sha256: str = "",
    high: bool = False,
    redacted: bool = False,
) -> None:
    """Note the revision of a memory row the running op holds. `sha256` is the hash the
    read holds; it is left out for a high-sensitivity row (a short secret's hash names it
    as well as the value does) and a redacted one (its stored hash is the removed
    text's)."""
    notes = _open_notes()
    if notes is not None and namespace and key:
        noted = Noted(
            int(version or 0),
            sha256 if is_content_hash(sha256) else "",
            withheld=high or redacted,
        )
        add_note(notes, MEMORY, namespace, key, noted)


@_never_fails
def note_row(row: Any, *, high: bool = False) -> None:
    """Note a `loom.memory` row a read holds, with its content hash as stored: the hash
    an attestation binds to (`row_content_sha256`), the same from every op and table.
    `memory.get` serves a hash of the decoded value, which differs for some objects.
    `high` says the row's key is `high` in another version: a read at another time
    serves a version labelled lower that can hold the same text, and its hash is left
    out as a `high` row's is."""
    if _open_notes() is None:
        return
    note_memory(
        str(row.namespace),
        str(row.memory_key),
        version=int(row.version or 0),
        sha256=row_content_sha256(row),
        high=high or str(getattr(row, "sensitivity", "") or "") == "high",
        redacted=getattr(row, "redacted_at", None) is not None,
    )


@_never_fails
def note_selected(namespace: str, rows: Iterable[Mapping[str, Any]]) -> None:
    """Note rows as a statement selected them from `loom.memory` or its search documents:
    each row's `memory_key` and `version`, with `content_sha256` when it was selected.
    The hash of a redacted row is left out, and of a high-sensitivity one when the
    statement selected `sensitivity`; a statement that does not must exclude those rows."""
    notes = _open_notes()
    if notes is None:
        return
    for row in rows:
        key = str(row.get("memory_key") or "")
        if not key:
            continue
        text = hash_text(row.get("content_sha256"))
        noted = Noted(
            int(row.get("version") or 0),
            text if is_content_hash(text) else "",
            withheld=row.get("redacted_at") is not None
            or str(row.get("sensitivity") or "") == "high",
        )
        add_note(notes, MEMORY, str(row.get("namespace") or namespace), key, noted)


@_never_fails
def note_document(namespace: str, source_uri: str, *, revision: int, doc_version: int = 0) -> None:
    """Note the revision of a document the running op holds."""
    notes = _open_notes()
    if notes is not None and namespace and source_uri:
        noted = Noted(int(revision or 0), "", int(doc_version or 0))
        add_note(notes, DOCUMENT, namespace, source_uri, noted)


@_never_fails
def note_skill(namespace: str, name: str, *, revision: int, sha256: str) -> None:
    """Note the revision of a namespace's skill the running op serves, with the hash of
    its files."""
    notes = _open_notes()
    if notes is not None and namespace and name:
        noted = Noted(int(revision or 0), sha256 if is_content_hash(sha256) else "")
        add_note(notes, SKILL, namespace, name, noted)


# ------------------------------------------------------------------------ the wrapper


class _KeepsSignature(Protocol):
    """A decorator that returns a handler of the same input and output."""

    def __call__[I, O](
        self, handler: Callable[[I], Awaitable[O]], /
    ) -> Callable[[I], Awaitable[O]]: ...


def records_receipts(items_of: ItemsOf | None = None) -> _KeepsSignature:
    """Wrap an op's handler so each item of its answer (`items_of`) gets a receipt. With
    no `items_of` the answer is every row the handler noted: a key lookup notes exactly
    the rows it serves."""

    def wrap[I, O](handler: Callable[[I], Awaitable[O]]) -> Callable[[I], Awaitable[O]]:
        @functools.wraps(handler)
        async def handle(input: I) -> O:
            # Through `__wrapped__` (the handler, set by functools.wraps), so a test can
            # stand in the answer of a registered op and check what the op records.
            if _notes.get() is not None or not settings.read_receipts_enabled:
                # Inside a receipted op, that op writes what its own answer carries.
                # While the setting is off, nothing is noted either.
                return await handle.__wrapped__(input)
            notes: Notes = {}
            token = _notes.set(notes)
            try:
                out = await handle.__wrapped__(input)
            finally:
                _notes.reset(token)
            # No await from here to the scheduled write: a note a background task of the
            # request makes later is not this answer's.
            _record(handler.__name__, input, out, items_of, notes)
            return out

        return handle

    return wrap


def _replicas_can_erase() -> bool:
    """Whether every live replica can erase a receipt, so an answer's rows may be written.
    Asked for an answer that has rows: one refused is counted, and logged with its cause."""
    global _unrecorded
    if instances.every_live_replica_at(store.MIGRATION):
        return True
    _unrecorded += 1
    if not RECEIPTS.log_due("gate"):
        return False
    if instances.live_rows():
        log.warning(
            "read receipts not written: a live replica is older than migration %d "
            "(answers not recorded since the process started: %d)",
            store.MIGRATION,
            _unrecorded,
        )
    else:
        # The process's own heartbeat reads the list, on a connection slot of its own:
        # the gate closes here when no beat read it inside the live window.
        log.warning(
            "read receipts not written: no recent read of the replica list "
            "(answers not recorded since the process started: %d)",
            _unrecorded,
        )
    return False


def _record(name: str, input: Any, out: Any, items_of: ItemsOf | None, notes: Notes) -> None:
    """Queue the receipts of one answer. Never raises: a receipt must not fail a read."""
    global _raised
    try:
        # An item that carries its version needs no note, so private work is refused here
        # as well as at each note.
        if request_work.mirror_marked() or not public_diagnostics():
            return
        served = every_noted(notes) if items_of is None else receipts(items_of(input, out), notes)
        # The table refuses a row under a mirror's or a code store's name, and with it
        # every row of its insert.
        served = [(item, noted) for item, noted in served if not is_reserved_name(item.namespace)]
        if served and _replicas_can_erase():
            reader = dataclasses.replace(_request_reader(input), as_of_ns=as_of_ns(out))
            RECEIPTS.enqueue(store.build_rows(reader, served))
    except Exception as e:  # noqa: BLE001 — a receipt must not fail the read
        _raised += 1
        # Every handler shares the minute: an incident is one line, not one for each op.
        if RECEIPTS.log_due("record"):
            log.warning(
                "read receipts of %s not recorded (non-fatal; answers lost this way "
                "since the process started: %d): %s",
                name,
                _raised,
                e,
            )


def as_of_ns(out: Any) -> int:
    """The record time an answer was read at, in epoch nanoseconds: that of its coverage
    block, which only a read that carried a time field has; 0 otherwise. The block is
    the answer's field typed as `Coverage`: `coverage`, or `history_coverage` on an
    answer whose `coverage` is another report (a document's extraction)."""
    for name in ("history_coverage", "coverage"):
        block = getattr(out, name, None)
        if isinstance(block, Coverage):
            return record_bound_ns(block.known_as_of)
    return 0


def _reset_for_tests() -> None:
    """Forget the counters (test seam); `read_batch` forgets when each loss was logged."""
    global _unrecorded, _raised
    _unrecorded, _raised = 0, 0


def _caller_subject() -> str:
    """The subject of the request's token, '' with authentication off: the `actor` a
    receipt names, and the caller a request match (`recorded`) is made for."""
    from server.auth.context import current_auth

    return str(getattr(current_auth(), "subject", "") or "")


async def recorded(
    org: str, namespace: str, request_id: str, items: Sequence[tuple[str, str]]
) -> set[tuple[str, str]]:
    """The `(kind, key)` pairs among `items` that the read record holds now in the
    namespace, written within the last day under `request_id` for the caller's own
    subject: another caller's request id matches nothing. With read receipts off it
    reads nothing and matches nothing. A failed read raises."""
    if not settings.read_receipts_enabled or not items:
        return set()
    return await store.request_items(org, namespace, request_id, _caller_subject(), items)


# ------------------------------------------------------------- catch-up positions


async def catch_up_watermark(org: str, namespace: str, item_key: str) -> int:
    """The caller's newest catch-up position for the scope `item_key` in the code
    namespace, 0 for none, for one older than the table's TTL, and with read receipts
    off. Read with sequential consistency: a "mark as caught up, then reload" lands on any
    replica and must see the position it just kept. A failed read raises."""
    if not settings.read_receipts_enabled:
        return 0
    with own_write_reads():
        return await store.cursor_watermark(
            org, namespace, CODE_CATCH_UP, item_key, _caller_subject()
        )


# Why a catch-up position was not kept.
NotKept = Literal["", "receipts_off", "replicas_behind", "already_past", "write_failed"]


async def note_catch_up(
    input: Any, org: str, namespace: str, item_key: str, watermark: int, *, past_kept: bool
) -> tuple[bool, NotKept]:
    """Keep `watermark` as the caller's catch-up position for the scope `item_key` in the
    code namespace: one receipt row, its `actor` the token's subject (the column user
    erasure matches) and its run `-`, so no run's reads list it. The insert is waited on,
    never queued with the read batch, which can drop rows under load: a caller told the
    position is kept reads it back next. A position not past the kept one is not written
    (`already_past`), since the read takes the highest; `past_kept` says the caller listed
    from the kept position, so its newest is past it without a read. (kept, why not):
    `receipts_off`, `replicas_behind`, `already_past` or `write_failed`."""
    if not settings.read_receipts_enabled:
        return False, "receipts_off"
    if not _replicas_can_erase():
        return False, "replicas_behind"
    try:
        if not past_kept and await catch_up_watermark(org, namespace, item_key) >= watermark:
            return False, "already_past"
        reader = dataclasses.replace(_request_reader(input), org=org, run_id="", as_of_ns=0)
        item = Item(CODE_CATCH_UP, namespace, item_key)
        await store.insert_cursor(store.build_rows(reader, [(item, Noted(version=watermark))]))
    except Exception as e:  # noqa: BLE001 — the list was served; the position stays where it was
        degradations.partial("code_catch_up", "cursor_write_failed", e)
        log.warning("catch-up position of %s not kept (non-fatal): %s", namespace, e)
        return False, "write_failed"
    return True, ""


def _request_reader(input: Any) -> store.Reader:
    """Who read, from the request: the token's subject and id, the agent the read counts
    as, the user and session it read as (`_read_as`), the run, the op the caller invoked
    and the consumer the request named."""
    from server.auth.context import current_auth
    from server.core.logging_config import request_id_var
    from server.observability.genai import current_operation, request_identity
    from server.observability.run_context import ledger_run_for

    auth = current_auth()
    named_to_transport = request_identity()
    subject = _caller_subject()
    user_id, session_id = _read_as(input, subject, named_to_transport)
    # A token's claim can hold a lone surrogate (a request that names its run, agent,
    # user or session with one is refused by the transports): an insert cannot encode
    # one, and fails with every row it carries.
    return store.Reader(
        org=str(input.org),
        operation=current_operation(),
        request_id=request_id_var.get() or "",
        # The run the op ledger and the exposure ledger file this request under, so
        # the three join on it: the request's own `run_id`, else the run bound to it.
        run_id=as_valid_unicode(ledger_run_for(getattr(input, "run_id", None))),
        actor=subject,
        token_id=str(getattr(auth, "token_id", "") or ""),
        agent=as_valid_unicode(reader(input) or named(named_to_transport.get("agent")) or ""),
        user_id=as_valid_unicode(user_id),
        session_id=as_valid_unicode(session_id),
        # The client's name, never the subject-class fallback, so "named none" is one
        # value. A token's claim binds it; otherwise it is the request's own word.
        consumer=as_valid_unicode(recall_credit.current_named_consumer()),
    )


def _read_as(input: Any, subject: str, named_to_transport: Mapping[str, Any]) -> tuple[str, str]:
    """The user and session a read ran as ('' is none): the input's, else the token's
    read scope, else what the request named to the transport (not every op's input has
    them: a document op's has neither).

    A read served under a narrowed token whose scope did not resolve ran as neither:
    nothing validated the user and session its request names, so they are not read, and
    the receipt names the token's subject alone. Any other failure to read the scope
    raises, and the answer has no receipt."""
    from server.core.errors import AuthInsufficientError, IdentityIncompleteError
    from server.identity.app.request_scope import request_scope

    try:
        scope = request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return "", ""
    # A transport traces a request that names no user under the token's subject. That is
    # `actor` on the receipt: a read made as no end user says so. A request that names
    # the token's own subject as its user, on an op whose input has no `user_id`, is
    # filed under `-` too: the two are one string when the receipt is built.
    traced_user = named(named_to_transport.get("user_id"))
    user_id = (
        named(getattr(input, "user_id", None))
        or scope.user_id
        or (traced_user if traced_user != subject else None)
    )
    session_id = (
        named(getattr(input, "session_id", None))
        or scope.session_id
        or named(named_to_transport.get("session_id"))
    )
    return user_id or "", session_id or ""


# ------------------------------------------------- what each op's answer carried

# The search planes whose hit is a stored memory row; a chunk is a passage of one.
_ROW_SOURCES = frozenset({"fact", "anchor"})
_PASSAGE_SOURCE = "chunk"


def _field(hit: Any) -> Callable[[str], Any]:
    """A reader of a hit's fields, for a hit object and a wire hit dict alike."""
    return hit.get if isinstance(hit, dict) else lambda name: getattr(hit, name, None)


def hit_item(hit: Any, namespace: str) -> Item | None:
    """The stored row a search hit is, at the version the hit carries (none when the hit
    carries none); a chunk hit is its parent row at version 0 (the read held the passage,
    not the row). None for a hit of another plane (a summary, a record, a computed row):
    it is no stored memory row. `hit` is the search's own model: a dumped hit has lost
    the private version."""
    get = _field(hit)
    source = str(get("source") or "fact")
    if source == _PASSAGE_SOURCE:
        if not get("parent_memory_key"):
            return None
        return Item(MEMORY, *hit_row(hit, namespace), 0)
    if source not in _ROW_SOURCES or not get("memory_key"):
        return None
    # The private version is the stored row the answer's text came from, when that is
    # not the hit's own: a tier row, a governed definition's shared copy, a whole body
    # read after the search.
    version = int(get("_row_version") or get("version") or 0)
    return Item(MEMORY, *hit_row(hit, namespace), version or None)


def cited_versions(keys: Sequence[str], hits: Iterable[Any], namespace: str) -> list[str]:
    """For each of `keys`, the memory keys an answer cites, the version the answer's
    receipt records for that row, as decimal text: that of the first hit `hit_item`
    reads as a row of `namespace` under the key with a version. "0" for a key with no
    such hit: one cited from a passage of its row, or from a hit of another namespace.
    `hits` are the search's own models, as for `hit_item`."""
    versions: dict[str, int] = {}
    for hit in hits:
        item = hit_item(hit, namespace)
        if item is not None and item.namespace == namespace and item.version:
            versions.setdefault(item.key, item.version)
    return [str(versions.get(key, 0)) for key in keys]


def other_claims(guidance: Any, namespace: str) -> list[Item]:
    """The other definitions the dispute mark in a hit's `guidance` carries, as rows of
    the hit's `namespace`, each at the version the mark names: an answer that serves
    the guidance serves their text."""
    detail = _field(guidance)("definition_dispute") if guidance else None
    if not detail:
        return []
    others = [_field(other) for other in _field(detail)("others") or []]
    return [
        Item(MEMORY, namespace, str(get("memory_key")), int(get("version") or 0)) for get in others
    ]


def _hit_items(hits: Iterable[Any], namespace: str) -> list[Item]:
    items: list[Item] = []
    for hit in hits:
        if (item := hit_item(hit, namespace)) is not None:
            items.append(item)
        items.extend(other_claims(_field(hit)("use_guidance"), hit_row(hit, namespace)[0]))
    return items


def document_item(hit: Any, namespace: str) -> Item | None:
    """The document chunk a knowledge hit is, at the revision the hit carries, under the
    namespace that holds the document (`namespace` for a hit that names none). None for
    a hit with no address."""
    get = _field(hit)
    uri, idx = get("source_uri"), get("chunk_idx")
    holder = str(get("namespace") or namespace)
    if not uri or not holder:
        return None
    return Item(
        DOCUMENT, holder, str(uri), int(get("revision") or 0), -1 if idx is None else int(idx)
    )


def _document_items(hits: Iterable[Any], namespace: str) -> list[Item]:
    return [item for hit in hits if (item := document_item(hit, namespace)) is not None]


def search_items(input: Any, out: Any) -> list[Item]:
    """memory.search: the hits the answer returns, its taken-up hits with them, each
    under the namespace that holds it."""
    return _hit_items([*out.results, *getattr(out, "taken_up_results", ())], input.namespace)


def ask_items(input: Any, out: Any) -> list[Item]:
    """memory.ask: the hits the answer returns, and the document passages of the block
    the model was given (`_knowledge_passages`): none for an answer no model made."""
    return search_items(input, out) + _document_items(out._knowledge_passages, input.namespace)


def brief_items(input: Any, out: Any) -> list[Item]:
    """memory.brief: the hits its evidence was made from, and the document passages its
    ask gave the model. Its evidence carries no dispute mark, so the other claims of one
    are no item of it."""
    hits = out._evidence_hits
    return [
        item for hit in hits if (item := hit_item(hit, input.namespace)) is not None
    ] + _document_items(out._knowledge_passages, input.namespace)


def search_query_items(input: Any, out: Any) -> list[Item]:
    """search.query: the hits its memory and knowledge sections kept. The memory hits are
    the search's models (`_memory_hits`), not the section's dumped rows."""
    knowledge = [h for h in (out.knowledge or {}).get("results") or [] if isinstance(h, dict)]
    return _hit_items(out._memory_hits, input.namespace) + _document_items(
        knowledge, input.namespace
    )


def pack_items(input: Any, out: Any) -> list[Item]:
    """context.pack: the rows its `rendered` answer prints (`_served_items`): one a search
    hit was printed from at that hit's version, any other by its key. With them, the
    other definitions carried by the guidance the pack lists for those rows, and the
    document passages its knowledge and stack sections print."""
    return list(out._served_items)


def knowledge_items(input: Any, out: Any) -> list[Item]:
    """knowledge.search: the chunks the answer returns."""
    return _document_items(out.results, input.namespace)


def memory_rows(keys_of: Callable[[Any, Any], Iterable[tuple[str, str]]]) -> ItemsOf:
    """The stored rows an answer names without a version, from the extractor that names
    them for the served-reads log (`served_reads`)."""

    def items(input: Any, out: Any) -> list[Item]:
        return [Item(MEMORY, namespace, key) for namespace, key in keys_of(input, out)]

    return items


def stack_items(input: Any, out: Any) -> list[Item]:
    """memory.stack: the stored rows of its entries, by key, then the document passage
    of each knowledge entry (`_document`)."""
    rows = [Item(MEMORY, namespace, key) for namespace, key in stack_keys(input, out)]
    return rows + [e._document for e in out.entries if e._document is not None]
