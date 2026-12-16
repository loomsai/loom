"""The PR history pass's read-back step: it queues the description of each PR merged into
a repository's trunk since read-back was turned on (`loom.code_pr_decision_reads`), for
the read-back worker to read. It calls no model.

The unit is the PR and the sha256 of its stripped body. A body equal to the PR's newest
queued one is not queued again, so a re-index or a backfill writes nothing. A description
that returns to an earlier body (A, then B, then A) is queued again with `requeue` one
above that body's highest, so the read follows the description as it stands.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from server.code.app import pr_decisions_state
from server.code.app.repo_scope import trunk_namespace_of
from server.code.app.run_links import repo_id_of_entry
from server.code.domain.pr_decisions import READ_BACK_FORGES
from server.code.domain.pr_lexemes import strip_for_read_back
from server.code.store.index import pr_decision_reads
from server.code.store.index.pr_decision_reads import ReadRow
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_ms, to_naive_utc
from server.core.hashing import sha256_text
from server.memory.domain.pr_block import unedited_claims
from server.workers import pass_context

if TYPE_CHECKING:
    from server.clients.github import MergedPR


@dataclass
class Queued:
    queued: int = 0
    unchanged: int = 0  # PRs whose body is the one last queued


async def enqueue_reads(cfg: Any, prs: Sequence[MergedPR]) -> Queued:
    """Queue the read-back of each of `prs` merged into the entry's branch since read-back
    was turned on, when the entry is its repository's trunk on GitHub or a Forgejo host:
    one row per PR, the last body of a PR this batch read. A failed read or insert raises,
    and the entry's cursor stays."""
    org, ns = cfg.org, cfg.namespace
    if not prs or cfg.pr_source not in READ_BACK_FORGES:
        return Queued()
    repo_id = repo_id_of_entry(cfg)
    if not repo_id:
        return Queued()
    # A release branch's PRs are its backports, not the trunk's decisions.
    if ns != trunk_namespace_of(org, ns):
        return Queued()
    switch = await pr_decisions_state.read_state(org, ns)
    since = switch.read_back_since
    if not switch.read_back or since is None:
        return Queued()
    latest = {pr.number: pr for pr in prs if to_naive_utc(pr.merged_at) >= since}
    if not latest:
        return Queued()
    ch = get_client()
    with own_write_reads():  # a row another replica's pass queued a moment ago
        held = await pr_decision_reads.heads(ch, org, ns, list(latest))
    out: list[ReadRow] = []
    for n, pr in latest.items():
        row = _row(cfg, repo_id, pr)
        hs = held.get(n, [])
        newest = max(hs, key=lambda h: (h.queued_at, h.requeue), default=None)
        if newest is not None and newest.body_sha256 == row.body_sha256:
            continue
        same = [h.requeue for h in hs if h.body_sha256 == row.body_sha256]
        out.append(replace(row, requeue=max(same) + 1) if same else row)
    pass_context.check_stop()  # the reads took time in which the lease can have moved
    await pr_decision_reads.enqueue(ch, out)
    return Queued(queued=len(out), unchanged=len(latest) - len(out))


def _row(cfg: Any, repo_id: str, pr: MergedPR) -> ReadRow:
    """The PR's queued row. Its body is the stripped text read-back reads, title included,
    so a title edit is a new body too; the block's claims come from the full description,
    and only from a block nobody edited by hand."""
    body = strip_for_read_back(pr.title, pr.body)
    return ReadRow(
        org=cfg.org,
        namespace=cfg.namespace,
        pr_number=int(pr.number),
        body_sha256=sha256_text(body),
        repo_id=repo_id,
        title=pr.title,
        body=body,
        block_claims=unedited_claims(pr.body),
        files=tuple(pr.files),
        merged_at=to_naive_utc(pr.merged_at),
        author_association=pr.author_association,
        forge=cfg.pr_source,
        queued_at=naive_utc_now_ms(),
    )
