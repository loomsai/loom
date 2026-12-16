"""A namespace's postings, for an integration test that needs a search to rank from
them: the postings worker's own steps run in the test's process until the namespace's
`terms` row says `complete`, and one term's postings deleted, which only a ranking that
reads the postings notices.

A caller that is not async wraps each call in `_in_process.run`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from server.core.ch import get_client
from server.knowledge.domain.chunk_terms import COMPLETE
from server.knowledge.store import chunk_terms as store
from server.knowledge.workers import chunk_terms as worker

# A beat of a process below the postings' migration that is older than any check.
_NO_OLDER_BUILD = 10**13


async def complete(
    org: str, namespace: str, *, model: str, ch: Any = None, deadline_s: float = 60.0
) -> None:
    """Run the postings worker's step over the namespace until its `terms` row says
    `complete`. The view wrote the postings of every chunk as it was inserted, so one
    step is a clean check; a server's own worker may be in the middle of the same
    namespace, and its row is read again until either wrote `complete`."""
    end = time.monotonic() + deadline_s
    while True:
        state = await store.state(org, namespace, model=model, ch=ch)
        if state.value == COMPLETE:
            return
        assert time.monotonic() < end, f"the postings of {org}/{namespace} stay {state.value!r}"
        await worker.advance(state, worker.Pass(model=model, below_age_ms=_NO_OLDER_BUILD), ch=ch)
        await asyncio.sleep(0.1)


async def drop_term(org: str, namespace: str, term: str, *, ch: Any = None) -> None:
    """Delete the namespace's postings of `term`. The chunks that hold the word keep
    their text and their chunk row: a ranking from the postings no longer finds them by
    it, and one from the text still does."""
    await (ch or get_client()).execute(
        "DELETE FROM loom.chunk_terms WHERE org = {org:String} AND namespace = {ns:String} "
        "AND term = {term:String}",
        params={"org": org, "ns": namespace, "term": term},
    )
