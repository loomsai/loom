"""The reader of the required regression suites that every memory write's commit asks
(`server/memory/store/suite_gate.py`), handed in by the composition root, and the two
reads a batch writer makes before its commit: the rows the commit would refuse
(`held_now`) and the keys a required suite covers (`required_cover`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

import server.memory.store as memory_repo
from server.core.ch import sequential_reads
from server.core.errors import BackendUnavailableError
from server.core.repo_base import _CHClient
from server.identity.app.request_scope import request_narrowed
from server.knowledge.app import suite_checks
from server.knowledge.app.suite_checks import Cover as Cover
from server.memory.api.models_common import ChecksHeld
from server.memory.domain import suite_gate
from server.memory.domain.suite_gate import Check, Held, SuiteAnswer
from server.memory.store import suite_gate as suite_reads
from server.memory.store.rows import IdentityKey


async def read_required(
    org: str, namespace: str, pairs: Sequence[tuple[str, str]], *, ch: _CHClient | None
) -> SuiteAnswer:
    """What the required suites of `(org, namespace)` say about each `(memory_key,
    content hash)` of `pairs`, read from Postgres under the Postgres authority and else
    through `ch` (the process's client when None): every pair is answered, and a pair a
    required suite covers carries its checks. A requirement, a pin, a result set or a
    pinned item another replica just stored is seen: Postgres serves what committed,
    and under the ClickHouse authority every statement (the selections, the pins, the
    pinned items and the counts) is sequentially consistent. Nothing is cached: a
    process that remembered "no required suite here" would write unchecked after
    another replica served the publish."""
    with sequential_reads():
        read = await suite_checks.for_keys(org, namespace, pairs, required_only=True, ch=ch)
    return SuiteAnswer(
        answered=frozenset((org, namespace, key, sha) for key, sha in pairs),
        checks={
            (org, namespace, key, sha): Check(
                suite=c.suite,
                revision=c.revision,
                state=c.state,
                passed=c.passed,
                failed=c.failed,
                unavailable=c.unavailable,
                drifted=c.drifted,
            )
            for (key, sha), c in read.items()
        },
        narrowed=request_narrowed(),
    )


async def held_now(
    rows: Sequence[Any], heads: Mapping[Any, Any] | None = None, *, ch: _CHClient | None
) -> list[Held]:
    """The rows of `rows` the commit would refuse, in the order given, for a writer that
    leaves them out before it builds anything. Every row that would be served is judged
    against its key's head, not only the newest row of a key: a batch that names a key
    twice gets an answer for each entry. `heads` are the heads the caller already read
    for the rows' identity keys; with None, only the heads of the rows the suites would
    hold are read, so a row that restates what its key serves is not held. One
    selections statement a namespace, and counts only for a key a required suite
    covers. A candidate the suites did not answer for raises 503. It never raises the
    commit's refusal: the caller decides what a held row means."""
    by_scope: dict[tuple[str, str], dict[tuple[str, str], None]] = {}
    for org, namespace, key, sha in suite_gate.pairs(rows):
        by_scope.setdefault((org, namespace), {})[(key, sha)] = None
    answer = SuiteAnswer.merged(
        [
            await suite_reads.read_pairs(org, namespace, list(asked), ch)
            for (org, namespace), asked in by_scope.items()
        ]
    )
    if heads is None:
        over_none, _ = suite_gate.held(rows, {}, answer)
        # `Held.identity` is the six-part identity key of its row.
        keys = cast("list[IdentityKey]", sorted({h.identity for h in over_none}))
        heads = (
            await memory_repo.memory_rows_by_identity_keys(
                keys, ch=ch, sequential=True, include_tombstoned=True
            )
            if keys
            else {}
        )
    held, unanswered = suite_gate.held(rows, heads, answer)
    if unanswered:
        raise BackendUnavailableError(suite_gate.SUITES_UNREAD)
    return held


def held_entry(held: Held, *, value_carried: bool) -> ChecksHeld:
    """The served entry of a held row, under the refusal's rules: a request narrowed
    below the namespace reads no state and no counts."""
    return ChecksHeld(**held.wire(narrowed=request_narrowed(), value_carried=value_carried))


async def required_cover(org: str, namespace: str, *, ch: _CHClient | None) -> Cover:
    """Which memory keys of `(org, namespace)` a required suite covers now, for a writer
    that decides before it pays for a write: one sequentially consistent statement, and
    a failed read raises."""
    with sequential_reads():
        return await suite_checks.required_cover(org, namespace, ch=ch)
