"""`conversation.undo_import`: tombstone the turns one `loom ingest-transcript` run wrote,
one page per call, and only those the caller wrote and nobody saved."""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Final

from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now
from server.knowledge.api.models_conversations import (
    ConversationUndoImportInput,
    ConversationUndoImportOutput,
)
from server.knowledge.app.session_reach import my_writer_list
from server.knowledge.store import conversation_batches as batches
from server.knowledge.store import conversations as conversation_repo
from server.memory.app.provenance import session_owner

# not a setting: bounds one request's embedding reconciles (two per thread), and the
# titles it blanks that an earlier call left
UNDO_THREADS_PER_CALL: Final = 10
# not a setting: bounds the page read; page_of cuts it to one bound parameter
UNDO_TURNS_PER_CALL: Final = 1000


async def handle_conversation_undo_import(
    input: ConversationUndoImportInput,
) -> ConversationUndoImportOutput:
    """Count the batch's live turns and the threads an apply changes (`dry_run`), or
    tombstone its next page: at most UNDO_THREADS_PER_CALL threads and the keys one bound
    parameter carries. The call that reads the last page also blanks the titles an earlier
    call that stopped after its mutation left on threads it emptied. `more` asks the
    caller to send the same input again."""
    writers = list(await my_writer_list(input.org, session_owner()))
    out = ConversationUndoImportOutput(batch_id=input.batch_id)
    if not writers:
        return out
    # An undo right after the import must see the import's rows on any replica.
    if input.dry_run:
        with sequential_reads():
            size = await batches.batch_size(input.org, input.namespace, writers, input.batch_id)
            left = await batches.left_titled_threads(
                input.org, input.namespace, writers, input.batch_id, threads=UNDO_THREADS_PER_CALL
            )
        threads = size["threads"] + len(left)
        return out.model_copy(update={"turns_removed": size["turns"], "threads": threads})
    with sequential_reads():
        rows = await batches.batch_page(
            input.org, input.namespace, writers, input.batch_id, turns=UNDO_TURNS_PER_CALL
        )
    page = batches.page_of(rows, max_threads=UNDO_THREADS_PER_CALL)
    taken = sum(len(ids) for ids in page.values())
    when = naive_utc_now()
    if taken:
        # Every page thread's lease, in one global order, so two undos never wait on each
        # other in a cycle; a thread id two agents share is one lease.
        async with AsyncExitStack() as stack:
            for tid in sorted({tid for _, tid in page}):
                await stack.enter_async_context(
                    conversation_repo.saved_message_write_lock(input.org, input.namespace, tid)
                )
            await batches.tombstone_batch_page(
                input.org, input.namespace, writers, input.batch_id, page, when=when
            )
        if len(rows) == UNDO_TURNS_PER_CALL or taken < len(rows):
            return out.model_copy(
                update={"turns_removed": taken, "threads": len(page), "more": True}
            )
    # No page reaches a thread whose turns are all gone, so a rerun after a call that
    # stopped between its mutation and the titles blanks them here.
    with sequential_reads():
        left = await batches.left_titled_threads(
            input.org, input.namespace, writers, input.batch_id, threads=UNDO_THREADS_PER_CALL
        )
    await conversation_repo.untitle_emptied_threads(input.org, input.namespace, left, when=when)
    more = len(left) == UNDO_THREADS_PER_CALL
    return out.model_copy(
        update={"turns_removed": taken, "threads": len(page) + len(left), "more": more}
    )
