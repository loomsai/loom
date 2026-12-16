"""A session capture's fix record: what the session's tool calls show, and the record the
extractor wrote settled against it (`server.memory.domain.fix_record` has the rules).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import server.memory.store as memory_repo
from server.core.datetimes import to_naive_utc
from server.core.tag_sql import TagFilter
from server.identity.app.request_scope import request_scope
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import fix_record, session_change
from server.observability import degradations

log = logging.getLogger(__name__)

# The session's latest tool observations read: its last edit and the test runs after it
# are among them.
_MAX_STEPS = 400  # not a setting: a read bound; a record needs only the latest steps


async def session_steps(state: WorkflowState) -> list[dict[str, Any]]:
    """The stored values of the latest tool observations of the capture's session, in
    the order of its tool calls, each with the second the client saw the call (`at`)."""
    session_id = str(state.session_id)
    rows = await memory_repo.list_by_namespace(
        memory_repo.Identity(
            org=state.org,
            namespace=state.namespace,
            agent=state.agent,
            user_id=state.user_id,
            session_id=session_id,
        ),
        scope=request_scope(),
        memory_type="episodic",
        key_prefix=f"obs:{session_id}:",
        limit=_MAX_STEPS,
        exclude_high_sensitivity=True,
    )
    # `valid_at` is when the client saw the tool call (`observed_at`), which is the order
    # of the calls: a client sends each step from a process of its own, so two steps can
    # arrive in the other order. A step the client did not date is placed by
    # `created_at`, when it arrived. Both are whole seconds, and a rewrite of the row
    # keeps both. The version orders the steps of one second as they were written until
    # `observe.crystallize` rewrites them, each with a new version: after it the order
    # of two steps of one second is not known.
    in_order = sorted(rows, key=lambda r: (r.valid_at or r.created_at, r.created_at, r.version))
    return [
        {**r.value, "at": to_naive_utc(r.valid_at or r.created_at)}
        for r in in_order
        if isinstance(r.value, dict)
    ]


def _changed(state: WorkflowState) -> list[fix_record.Change] | None:
    """The files the capture's client found changed in the checkout when the session
    ended, each with the definitions it named there; None when it reported none. A time
    that cannot be read is a ValueError."""
    if state.changed_files is None:
        return None
    return [
        fix_record.Change(path, to_naive_utc(datetime.fromisoformat(at)), tuple(definitions))
        for path, at, definitions in state.changed_files
    ]


async def activity_of(state: WorkflowState) -> fix_record.Activity | None:
    """What the capture's session changed and the test commands that passed after its
    last change: the changed files its client reports, else its edits, and the runs
    among its tool observations. None when they show no such change, when the capture
    names no session, and when the observations or a reported time cannot be read: no
    record is written for a change nobody saw pass. The files the session changed are
    left on `state.session_changes` for `settle`, with or without a passing run."""
    if str(state.session_id or "-") == "-":
        return None
    try:
        changed = _changed(state)
        steps = await session_steps(state)
    except Exception as e:  # noqa: BLE001 — an unread session writes no record, and the capture goes on
        log.warning("fix record: the session's changes or observations were not read: %s", e)
        return None
    state.session_changes = fix_record.session_changes(steps, changed)
    return fix_record.session_activity(steps, changed)


async def _recorded(state: WorkflowState) -> bool:
    """Whether the capture's session already holds a fix record from an earlier capture
    of it, one its writer deleted among them (a record a reviewer rejected is not read:
    it is no row of the listing); True when that cannot be read: a session whose
    records are unread gets no stated record, the capture goes on and notes it."""
    try:
        rows = await memory_repo.list_by_namespace(
            memory_repo.Identity(
                org=state.org,
                namespace=state.namespace,
                agent=state.agent,
                user_id=state.user_id,
                session_id=str(state.session_id),
            ),
            scope=request_scope(),
            key_prefix=fix_record.KEY_PREFIX,
            tag_filter=TagFilter((fix_record.FIX_RECORD_TAG,), "exact_any"),
            limit=1,
            include_tombstoned=True,
        )
    except Exception as e:  # noqa: BLE001 — an unread session states no record, and the capture goes on
        degradations.partial("memory.set_from_messages", "fix_record_unread", e)
        log.warning("fix record: the session's records were not read: %s", e)
        return True
    return bool(rows)


async def settle(
    state: WorkflowState, activity: fix_record.Activity | None, repository: Sequence[str]
) -> None:
    """Leave at most one fix record among the capture's extracted facts, completed from
    `activity` and keyed within the capture's `repository` tags and its session. No
    other session's record has its key, so no conflict policy reads the two as one
    attribute; a later capture of the same session is written like any row of a key
    its writer holds: the same bytes reinforce the stored row, and another value
    revises it. The record, and each fact kept that the extractor tagged as untrue once
    the session's edits are applied, is marked as holding for the code before that
    change when its text names a file the session changed (`session_change.mark`), with the
    commit the capture's `change:<commit>` tag names: the tag is taken off the capture's
    tags, so that only those facts carry it. When the extractor's reply leaves no record
    (it wrote none, or none that passed the checks) and the session holds none
    from an earlier capture, the record is the one stated from what the client named
    (`fix_record.written`): a change whose tests passed is recorded whatever the
    extractor made of the turns. A session that holds a record gets none: the stated
    record has the key of a record that names the same definitions, which may state a
    cause or be one its writer deleted."""
    session = str(state.session_id)
    kept, dropped = fix_record.settle(state.extracted_facts or [], activity, repository, session)
    if not any(map(fix_record.is_fix_record, kept)):
        stated = fix_record.written(activity, repository, session)
        if stated and not await _recorded(state):
            kept.append(stated)
    mark(state, kept)
    if dropped:
        log.info(
            "set_from_messages: left out %d fix record(s) %s",
            len(dropped),
            [str(f["_fix_record"]) for f in dropped][:4],
        )


def mark(state: WorkflowState, facts: Sequence[dict[str, Any]]) -> None:
    """Leave `facts` as the capture's extracted facts, each marked as holding for the
    code before the session's change where `settle` says so, and take the capture's
    `change:<commit>` tag off its tags. A record stated without a model
    (`fix_record.written`) is marked here like the one `settle` keeps."""
    commit = session_change.commit_of(state.extra_tags)
    state.extra_tags = [t for t in state.extra_tags if not session_change.commit_of([t])]
    state.extracted_facts = session_change.mark(facts, state.session_changes, commit)
