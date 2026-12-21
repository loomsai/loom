"""The one-time step `learnings_copied` (`boot.MODE_STEPS`): `loom migrate`, or the first
boot under the Postgres authority, copies the learnings queue a ClickHouse-only build left
in `loom.learnings_queue` and `loom.learnings_supporters` into Postgres, which serves it
alone under that authority (`server/memory/store/pg_learnings.py`).

A page of the step is a page of the namespaces that hold such rows, in key order, and its
cursor is the last of them, as the hex of its bytes, so a boot cut short goes on from the
page it was in. Each namespace is copied a page of rows at a time, its supporters before its
candidates, each page one transaction that holds the org's definition lock shared across
its ClickHouse read and its write (`pg_learnings.copy_page`). A row copied again after a
stop is absorbed: a supporter Postgres holds keeps its row, and a candidate is upserted
under its version guard.

The step leaves out no erasure's scope and empties nothing: an erasure deletes the
ClickHouse rows before the Postgres ones, so a page copies only rows ClickHouse still holds,
which the saga's later steps delete from both stores. The ClickHouse rows stay, so a
Postgres restore to before the copy finds the step open and copies them again
(docs/architecture/storage-layout.md, "How a table moves")."""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from server.core import mode_steps
from server.memory.store import learnings_copies, pg_learnings

log = logging.getLogger("loom.memory.learnings_boot")

STEP = "learnings_copied"


def mode_step(ch: Any) -> mode_steps.Step:
    """The step's page over the ClickHouse client `ch`. It counts what it sends and the
    text Postgres cannot store, and logs both once the last page is copied."""
    dropped: Counter[str] = Counter()
    sent = 0

    async def page(after: list[str] | None) -> mode_steps.Page:
        nonlocal sent
        start = None if after is None else (after[0], after[1])
        names = await learnings_copies.namespaces(start, ch=ch)
        for key in names:
            org, namespace = map(learnings_copies.key_text, key)
            if org is None or namespace is None:
                # Postgres can store neither the name nor a row of it.
                dropped["org/namespace skipped"] += 1
                continue
            sent += await _copy_namespace(ch, org, namespace, dropped)
        if len(names) == learnings_copies.NAMESPACES_PAGE:
            return mode_steps.Page(None, list(names[-1]))
        _report(sent, dropped)
        return mode_steps.Page(None, None)

    return mode_steps.Step(page)


def _report(sent: int, dropped: Counter[str]) -> None:
    if dropped:
        log.warning(
            "the learnings copy left out text Postgres cannot store: %s",
            ", ".join(f"{what} {n}" for what, n in sorted(dropped.items())),
        )
    if sent:
        log.info("sent %d learnings queue rows a ClickHouse-only build left to Postgres", sent)


async def _copy_namespace(ch: Any, org: str, namespace: str, dropped: Counter[str]) -> int:
    """The namespace's supporters, then its candidates, a page at a time; the rows sent,
    one Postgres held already counted too."""
    supporters = candidates = 0
    after: tuple[str, str, str] | None = None
    while True:
        async with pg_learnings.copy_page(org) as conn:
            rows = await learnings_copies.supporters(org, namespace, after, ch=ch)
            supporters += await pg_learnings.copy_supporters(conn, org, namespace, rows, dropped)
        if len(rows) < learnings_copies.SUPPORTERS_PAGE:
            break
        after = learnings_copies.supporter_key(rows[-1])
    cursor: str | None = None
    while True:
        async with pg_learnings.copy_page(org) as conn:
            rows = await learnings_copies.candidates(org, namespace, cursor, ch=ch)
            candidates += await pg_learnings.copy_candidates(conn, org, namespace, rows, dropped)
        if len(rows) < learnings_copies.CANDIDATES_PAGE:
            break
        cursor = str(rows[-1]["candidate_id"])
    log.info(
        "copied the learnings rows of a namespace: sent %d supporters, %d candidates",
        supporters,
        candidates,
    )
    return supporters + candidates
