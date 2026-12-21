"""Local CPU cross-encoder reranker via `fastembed` (ONNX), no API key: the rerank choice
`builtin:local` or `builtin:local:<alias>` (`LOCAL_RERANK_MODELS`).

A cross-encoder reads the query and one passage together and scores how well the passage
answers it. The model runs in this process: no candidate text leaves the server, so it
reranks behind a required gateway. Its files are pinned and checked as the local
embedders' are (`local_models.RERANKERS`); the image carries the default alias, and
another is fetched when it is first named (`fetch-reranker <alias>` gets it ahead).

fastembed truncates each query and passage pair at the length the model's tokenizer
files state (the longer of the two loses tokens first), which is the pinned input limit:
the files are checked by sha256, and `fetch-reranker` checks that limit against the pin.
It pads a batch of pairs to its longest, so a process with few threads runs each pair in a
batch of its own and one with more runs small batches (`batch_for`).
`fastembed` is the optional `local-embedder` extra, imported lazily.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from server.core import cut_deadline, request_work
from server.core.background import detached_task, retrieve_task
from server.core.slots import loop_value
from server.embedding import local_models
from server.embedding.local import onnx_threads
from server.settings.catalog import LOCAL_RERANK_MODELS

log = logging.getLogger(__name__)

# not a setting: how long a failed load (no network, a refused file) is not tried again;
# meanwhile each rerank keeps its input order at once and names the failure
LOAD_RETRY_S = 60.0
# not a setting: the characters of a query an inference reads. The pair is cut to the
# pinned 512 tokens anyway, but it is tokenized whole first, once per candidate, so a long
# query would hold the one inference slot.
QUERY_CHARS = 2000
# not a setting: how long before its caller's cut (`cut_deadline`) a search stops waiting
# for the slot, keeping its order as busy, so the steps after the rerank still finish before
# the cut: search.query's memory section then reads the namespace's serve line to drop the
# hits off it (`serve_line.drop_off_line_search_hits`)
CUT_RESERVE_S = 0.5
# not a setting: how often a search waiting for the slot reads its caller's cut again, which
# can move out while another call is a provider wait (`BudgetDeadline`)
_RECHECK_S = 0.25
# not a setting: the threads up to which each pair runs in a batch of its own, and the batch
# above them. A batch pads every pair to its longest, so one passage dense in tokens (hashes,
# symbols) makes every pair in its batch cost as much, in time and memory. On four threads
# batches of four gain nothing and lose when one dense passage sits among prose; on eight and
# sixteen they score 5 to 7% and 10 to 13% faster than one pair at a time, for about 80 MB
# more at the peak on dense text, and one dense passage slows only the three pairs beside it.
ONE_PAIR_MAX_THREADS = 6
MANY_THREADS_BATCH = 4  # not a setting: measured with the thread bound above it
# not a setting: the characters a pair's fixed cost in an inference is worth, counted per
# pair in the rate (`_Turns.rate`), so one short inference's rate does not price a long
# search that waits too high
PAIR_CHARS = 100


class _CrossEncoder(Protocol):
    """The part of `fastembed.rerank.cross_encoder.TextCrossEncoder` this module calls."""

    def rerank(
        self, query: str, documents: list[str], batch_size: int = ...
    ) -> Iterable[float]: ...


def load_model(alias: str, path: Path, threads: int) -> _CrossEncoder:
    """`alias`'s cross-encoder from the files in `path`, run on `threads` ONNX threads. The
    server loads it here, and so does the image build's check (`local_models._reranks`)."""
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    # The cache directory is named as in `local.LocalEmbedder`.
    model: _CrossEncoder = TextCrossEncoder(
        model_name=LOCAL_RERANK_MODELS[alias],
        specific_model_path=str(path),
        cache_dir=str(path),
        threads=threads,
    )
    return model


def batch_for(threads: int) -> int:
    """The pairs per ONNX run for a model on `threads` threads: one up to
    ONE_PAIR_MAX_THREADS, MANY_THREADS_BATCH above."""
    return 1 if threads <= ONE_PAIR_MAX_THREADS else MANY_THREADS_BATCH


def score(model: _CrossEncoder, query: str, passages: list[str], batch: int) -> list[float]:
    """One score per passage, in input order, `batch` pairs per ONNX run."""
    return [float(s) for s in model.rerank(query, passages, batch_size=batch)]


class Unready(Exception):
    """The model cannot score yet: its load is running (`cause` None), or it failed less
    than LOAD_RETRY_S ago (`cause`, the load's error)."""

    def __init__(self, alias: str, cause: BaseException | None = None) -> None:
        super().__init__(f"builtin:local:{alias} is {'loading' if cause is None else 'unloaded'}")
        self.cause = cause


class Busy(Exception):
    """No turn at the slot in this process in time (`_Turns.admit` says when): a kept
    order, not a failed call."""

    def __init__(self, alias: str) -> None:
        super().__init__(f"builtin:local:{alias} is busy")


class _Turns:
    """One inference at a time per process (per event loop: a server process runs one),
    since an inference holds every thread the process has (`onnx_threads`), and one search
    waiting for it: a queue would hold each search behind every earlier one. One waiter,
    not none, because search.query runs its memory and knowledge sections at once and both
    rerank (the namespace's `rerank_endpoint`, `LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT`): the
    second to reach the slot would usually find the first's inference running. `rate`
    holds each alias's seconds per character in its last inference here, each pair counting
    PAIR_CHARS beside its text. Every org the process serves takes turns at the slot and
    the one wait, with no share per org: one org's steady searches can leave another's
    keeping their order (`Busy`)."""

    def __init__(self) -> None:
        self.slot = asyncio.Semaphore(1)
        self.waiting = 0
        self.rate: dict[str, float] = {}

    async def admit(self, alias: str, deadline: float, chars: int) -> None:
        """Take the slot for an inference of `alias` over `chars` characters (as `rate`
        counts them) that must end by `deadline`, in loop time; it is held on return. Raises
        Busy, holding nothing, while another search waits for the slot; when the slot is
        free but the caller's cut is due; when `deadline` or the caller's cut less
        CUT_RESERVE_S (`cut_deadline`, read again every _RECHECK_S) passes during the wait;
        or when the search waited and has less time left than `alias`'s last inference here
        took for as much text."""
        loop = asyncio.get_running_loop()

        def wait_left() -> float:
            return min(deadline - loop.time(), cut_deadline.left_s() - CUT_RESERVE_S)

        # A waiter is contention with the slot free too: between its slice's end and its next
        # acquire, a search taking the slot would put it behind that inference as well.
        if not (self.slot.locked() or self.waiting > 0):
            # A task whose cut is due is cut at its caller's next check: an inference started
            # now would hold the slot while its scores are thrown away, and the kept order
            # may still answer before that check.
            if cut_deadline.left_s() <= 0:
                raise Busy(alias)
            await self.slot.acquire()  # free: returns without suspending
            return
        # The time left never rises (`BudgetDeadline`), so a search with none left to wait
        # gets none by waiting.
        if self.waiting or wait_left() <= 0:
            raise Busy(alias)
        self.waiting += 1
        try:
            while True:
                try:
                    async with asyncio.timeout(min(wait_left(), _RECHECK_S)):
                        await self.slot.acquire()
                    break
                except TimeoutError:
                    if wait_left() <= 0:
                        raise Busy(alias) from None
        finally:
            self.waiting -= 1
        rate = self.rate.get(alias)
        if rate is not None and deadline - loop.time() < rate * chars:
            # Started, it would end past its deadline and hold the slot from the next search,
            # leaving that one the same short time. One that found the slot free starts
            # anyway, so a model slower than the budget fails as such and the estimate
            # stays current.
            self.slot.release()
            raise Busy(alias)


_TURNS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Turns] = weakref.WeakKeyDictionary()


def _turns() -> _Turns:
    return loop_value(_TURNS, _Turns)


class LocalReranker:
    """One alias's model, loaded once per process off the event loop, and scored off it."""

    def __init__(self, alias: str) -> None:
        self.alias = alias
        self._model: _CrossEncoder | None = None
        # One load shared by every caller and owned by none (`detached_task`): no caller
        # waits for it, and it runs to its end whatever their deadlines.
        self._loading: asyncio.Task[_CrossEncoder] | None = None
        self._failed_at = 0.0
        self._threads = 1  # the loaded model's

    def _load(self) -> _CrossEncoder:
        path = local_models.model_dir(self.alias, local_models.RERANKERS)
        threads = onnx_threads()
        log.info("loading local reranker %s from %s (threads=%d)", self.alias, path, threads)
        model = load_model(self.alias, path, threads)
        self._threads = threads
        return model

    async def _load_off_loop(self) -> _CrossEncoder:
        try:
            return await asyncio.to_thread(self._load)
        except BaseException:
            self._failed_at = time.monotonic()
            raise

    def model(self) -> _CrossEncoder:
        """The loaded model. Raises Unready while its load runs, starting the load when
        none ran, the last one was cancelled, or it failed LOAD_RETRY_S ago or more, and
        with the load's error until then."""
        if self._model is not None:
            return self._model
        task = self._loading
        if task is not None and task.done():
            if not task.cancelled():
                if (cause := task.exception()) is None:
                    self._model = task.result()
                    return self._model
                if time.monotonic() - self._failed_at < LOAD_RETRY_S:
                    raise Unready(self.alias, cause)
            task = None
        if task is None:
            task = self._loading = detached_task(
                self._load_off_loop(), name=f"local-reranker-load:{self.alias}"
            )
            task.add_done_callback(retrieve_task)
        raise Unready(self.alias)

    async def scores(self, query: str, passages: list[str], budget_s: float) -> list[float]:
        """One score per passage, in input order, within `budget_s` for the wait for the slot
        and the inference; only the inference is a provider wait. Raises Unready while the
        model is not loaded, Busy when the search gets no turn at the slot (`_Turns.admit`),
        and TimeoutError when the budget ends during the inference, which keeps the slot
        until it ends. The caller's cut does not bound the inference (`BudgetDeadline`)."""
        model = self.model()
        query = query[:QUERY_CHARS]
        batch = batch_for(self._threads)
        chars = sum(len(query) + len(p) + PAIR_CHARS for p in passages)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget_s
        turns = _turns()
        await turns.admit(self.alias, deadline, chars)
        # Nothing suspends from here until `_done` is attached, which alone releases the slot,
        # so no cancellation can leave it held.
        started = loop.time()
        work = asyncio.ensure_future(asyncio.to_thread(score, model, query, passages, batch))
        waiter = asyncio.shield(work)

        def _done(task: asyncio.Future[list[float]]) -> None:
            # released when the inference ends, whether or not its caller still waits
            turns.slot.release()
            if task.cancelled():
                return
            if (error := task.exception()) is None:
                turns.rate[self.alias] = (loop.time() - started) / chars
                return
            # A shield whose caller left stops reading the inference (it drops its own
            # callback), so the error is read here and named, as nobody else will.
            if waiter.cancelled():
                log.warning(
                    "builtin:local:%s inference failed after its caller left (%r)",
                    self.alias,
                    error,
                )

        work.add_done_callback(_done)
        async with asyncio.timeout_at(deadline):
            with request_work.provider_wait():
                return await waiter


_RERANKERS: dict[str, LocalReranker] = {}


def reranker(alias: str) -> LocalReranker:
    """The process's reranker for `alias`, made on first use; `alias` is a pinned one."""
    found = _RERANKERS.get(alias)
    if found is None:
        found = _RERANKERS[alias] = LocalReranker(alias)
    return found
