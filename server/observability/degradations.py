"""Per-request record of provider fallbacks — what this response did NOT do.

Loom's computed-fact providers fail open by design: a classify endpoint that
errors keeps the caller's memory_type, a reranker that errors keeps the input
order, a risk annotator that cannot run returns un-annotated rows. Each logs
a warning the caller never sees. To an autonomous agent the degraded answer
is indistinguishable from the normal one.

This module makes the fallback visible on the response. A provider that
falls back, or a handler that serves a partial read, calls
`note(provider, effect, reason)`; both transports put the request's notes on
every op response as `degraded` (`on_response`), so a handler only notes. The
transport binds a fresh list per op next to the cost accumulator, so notes
never leak across requests. Bounded (each entry once, at most `_MAX_NOTES`), never
raises, and a note also feeds `provider_health` so the /v1/health flag agrees with
the responses. `partial(provider, effect, reason)` notes without feeding it, in two
cases:

- the fallback belongs to no provider (a store read or a handler's own step);
- a provider failed, and its own client already recorded the failure.

An answer kept for a later call (a memo, a stored brief) is built inside `unit()`, and
kept only when the unit's own notes are empty and nothing in it called `unkeepable()`
(`keepable`): an earlier note of the request is not the answer's. An answer a later step
may still replace lists its notes through `hold()`, and the replacement swaps them, so a
discarded answer's notes go with it.

    degraded: ["classify: caller_type_kept (HTTPStatusError)",
               "rerank: input_order_kept (ReadTimeout)"]
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from server.core.errors import caller_text

log = logging.getLogger(__name__)

_MAX_NOTES = 8
_MAX_REASON = 160


class Held:
    """The notes of an answer a later step may replace (a checked document search that
    falls back to its ordinary render): listed in the request while held, and replaced
    whole by `swap`. Another holder of the same note keeps its own copy. A scoped list
    held as it stands keeps its groups, which a later swap still changes, and its
    `unkeepable` mark, which the swap takes back with its notes."""

    __slots__ = ("entries",)

    def __init__(self, entries: list[Entry]) -> None:
        self.entries = list(entries)

    def swap(self, entries: list[Entry]) -> None:
        self.entries = list(entries)


class _Unkept:
    """In a note list: what the unit built is the answer for this call, but a later one
    may read more, so no cache keeps it. `degraded` does not list it."""

    __slots__ = ()


_UNKEPT = _Unkept()

# What a note list holds: a note, a held group, or the `unkeepable` mark
Entry = str | Held | _Unkept

_notes: contextvars.ContextVar[list[Entry] | None] = contextvars.ContextVar(
    "loom_degradations", default=None
)


def _flat(lst: list[Entry] | None) -> list[str]:
    """The distinct notes of a list, a held group's in its place, at most `_MAX_NOTES`."""
    out: list[str] = []

    def walk(items: list[Entry]) -> None:
        for item in items:
            if isinstance(item, Held):
                walk(item.entries)
            elif isinstance(item, str) and item not in out and len(out) < _MAX_NOTES:
                out.append(item)

    walk(lst or [])
    return out


def _marked(lst: list[Entry]) -> bool:
    """Whether a list, or a group it holds, carries the `unkeepable` mark."""
    return any(
        item is _UNKEPT or (isinstance(item, Held) and _marked(item.entries)) for item in lst
    )


def _bound() -> list[Entry]:
    lst = _notes.get()
    if lst is None:
        lst = []
        _notes.set(lst)
    return lst


def _add(lst: list[Entry], entry: str) -> None:
    """List a note once, at most `_MAX_NOTES` of them, counting only the request's own
    notes: a held group a later swap may empty does not stand in for one."""
    own = [item for item in lst if isinstance(item, str)]
    if entry not in own and len(own) < _MAX_NOTES:
        lst.append(entry)


def begin() -> None:
    """Bind a fresh, empty note list for this request."""
    _notes.set([])


@contextmanager
def scoped() -> Iterator[list[Entry]]:
    """A fresh note list inside the block, and the caller's back after it: a unit of a
    worker's pass (one review brief) reads only its own notes, and a request that runs
    the pass inline keeps its own. It yields the block's own list, which `restore` lists
    in the caller's with its held groups and `unkeepable` mark."""
    own: list[Entry] = []
    token = _notes.set(own)
    try:
        yield own
    finally:
        _notes.reset(token)


@contextmanager
def unit() -> Iterator[None]:
    """As `scoped`, and the block's notes are then listed in the caller's too: inside
    it `current()` reads only the answer the block builds, which a cache keeps only
    when that is empty, and the response still names every note."""
    token = _notes.set([])
    try:
        yield
    finally:
        own = _notes.get() or []
        _notes.reset(token)
        restore(own)


def note(provider: str, effect: str, reason: object = "", *, health: bool = True) -> None:
    """Record that `provider` fell back to `effect` because of `reason`.

    `effect` is the short bounded label of what the response did instead
    (`caller_type_kept`, `input_order_kept`, `unannotated`). An entry already listed
    is not listed again. `health=False` keeps the note out of `provider_health`.
    Never raises.
    """
    try:
        text = str(reason) if reason is not None else ""
        if isinstance(reason, BaseException):
            # The op's `degraded` list gets `caller_text`; provider health, which
            # `/v1/health` shows without a token, gets the kind below. The call site
            # logs the text.
            text = caller_text(reason)
        text = text.replace("\n", " ").strip()[:_MAX_REASON]
        entry = f"{provider}: {effect}" + (f" ({text})" if text else "")
        # No transport bound a list (a worker, a test): still count it for health, and
        # start a list so a later reader sees it.
        _add(_bound(), entry)
        if not health:
            return
        try:
            from server.observability import provider_health

            # `/v1/health` shows less than the note: an exception's kind, else the
            # effect, since a text reason can quote a remote's answer.
            failure = reason if isinstance(reason, BaseException) else effect
            provider_health.record_failure(provider, failure)
        except Exception:  # noqa: BLE001 — a health counter never fails a note
            pass
    except Exception:  # fail open: a note never fails the request it describes
        log.debug("degradations.note failed", exc_info=True)


def partial(provider: str, effect: str, reason: object = "") -> None:
    """`note` for a fallback that is no provider's failure to count, or one its own
    client already counted: a store read, a handler's step, a failed provider call."""
    note(provider, effect, reason, health=False)


def current() -> list[str]:
    """The notes recorded so far in this request (a copy), each held group's as it is now."""
    return _flat(_notes.get())


def restore(entries: Any) -> None:
    """List `entries`, the notes of the request whose stored answer this one serves (a
    later page), as they were. Provider health counted them when they happened. Bounded
    like `note`; anything but a list is ignored. A `Held` group (a unit's own list) is
    listed as the group, so a later swap still replaces it, and an `unkeepable` mark
    carries to the caller's unit."""
    if not isinstance(entries, list):
        return
    lst = _bound()
    for item in entries:
        if isinstance(item, Held | _Unkept):
            if not any(item is held for held in lst):
                lst.append(item)
            continue
        _add(lst, str(item))


def unkeepable() -> None:
    """Keep what this unit builds out of every cache without naming anything: a read its
    own bound cut is the answer for this call, but a later one may read more."""
    lst = _bound()
    if _UNKEPT not in lst:
        lst.append(_UNKEPT)


def keepable() -> bool:
    """Whether a cache may keep what this unit built: it noted nothing and called no
    `unkeepable()`."""
    lst = _notes.get() or []
    return not _flat(lst) and not _marked(lst)


def hold(entries: list[Entry]) -> Held:
    """List `entries` in this request as one `Held` group, which the answer's replacement
    swaps: notes, or a `scoped()` list as it stands."""
    held = Held(entries)
    _bound().append(held)
    return held


def on_response(body: Any) -> Any:
    """`body` (a dumped op result) with `degraded`: the op's own notes first (an output
    that declares the field), then this request's, each once. A response nothing
    degraded carries no `degraded` key, so a client tests for the key. A non-dict
    result, or one whose `degraded` is not a list, is returned as it is."""
    if not isinstance(body, dict):
        return body
    own = body.get("degraded", [])
    if not isinstance(own, list):
        return body
    notes = [str(n) for n in own]
    notes += [n for n in current() if n not in notes]
    if notes:
        return {**body, "degraded": notes}
    return {k: v for k, v in body.items() if k != "degraded"} if "degraded" in body else body


__all__ = [
    "Entry",
    "Held",
    "begin",
    "current",
    "hold",
    "keepable",
    "note",
    "on_response",
    "partial",
    "restore",
    "scoped",
    "unit",
    "unkeepable",
]
