"""code.changed_paths: the paths that differ between a commit a checkout holds and the
namespace's indexed commit, read from this host's mirror. The code hook unions them with
the checkout's own changes to decide which files the index may answer for, so an answer
is either the complete list (`known`) or no list at all."""

from __future__ import annotations

import logging

from server.code.api.models_hooks import (
    CHANGED_PATHS_CAP,
    ChangedPathsReason,
    CodeChangedPathsInput,
    CodeChangedPathsOutput,
)
from server.code.app.commit_cache import CommitCache
from server.code.app.common import require_code_intel, resolve_code_identity
from server.code.app.index import gitrepo
from server.code.app.index.mirrors import history_dir
from server.code.app.spans import set_code_span_attributes
from server.code.domain.index.repos import repo_for_namespace
from server.code.store.index import CodeRepo
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.observability.budgets import request_time_left_s

logger = logging.getLogger(__name__)

OP = "code.changed_paths"
# A complete list is fixed by its two commits, so it is shared through
# `loom.code_commit_cache`; one over `code_search_memo_max_payload_bytes` stays in this
# process.
_KNOWN_L1: TtlCache[tuple[str, str, str, str], str] = TtlCache(
    600, name="code.commit.changed_paths", maxsize=1024, weigh=len, maxweight=8 << 20
)
_KNOWN = CommitCache("changed_paths", version=1, l1=_KNOWN_L1)
# (org, namespace, base, as_of) -> an answer that is not the list. A mirror that lacked a
# commit may fetch it a moment later, so this answer is kept one minute, in this process.
_NOT_KNOWN: TtlCache[tuple[str, str, str, str], CodeChangedPathsOutput] = TtlCache(
    60, name="code.changed_paths_not_known", maxsize=1024
)


async def handle_code_changed_paths(input: CodeChangedPathsInput) -> CodeChangedPathsOutput:
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    as_of = input.as_of or await CodeRepo().get_state(org, ns, "git_head")
    out = await _changed(org, ns, input.base_commit, as_of)
    set_code_span_attributes(kind="changed_paths", results=out.count, source=out.reason or "known")
    return out


async def _changed(org: str, ns: str, base: str, as_of: str) -> CodeChangedPathsOutput:
    if not as_of:
        return _not_known(base, "", "as_of_unknown")
    if base == as_of:
        return CodeChangedPathsOutput(known=True, base_commit=base, as_of=as_of)
    key = (org, ns, base, as_of)
    if (hit := _NOT_KNOWN.get(key)) is not None:
        return hit
    parts = {"base": base, "as_of": as_of}
    if (cached := await _KNOWN.get(org, ns, parts, commit=as_of)) is not None:
        return CodeChangedPathsOutput.model_validate(cached)
    # A mirror that lacks `as_of` starts fetching it here; this answer says as_of_unknown.
    git_dir, _gap = await history_dir(repo_for_namespace(org, ns), head=as_of, clone=False)
    if not git_dir:
        return _remember(key, _not_known(base, as_of, "no_mirror"))
    try:
        missing = await gitrepo.missing_commits(git_dir, [base, as_of], timeout_s=_git_time_s())
        if as_of in missing:
            return _remember(key, _not_known(base, as_of, "as_of_unknown"))
        if base in missing:
            return _remember(key, _not_known(base, as_of, "base_unknown"))
        paths = await gitrepo.diff_name_only(
            git_dir, base, as_of, limit=CHANGED_PATHS_CAP + 1, timeout_s=_git_time_s()
        )
    except gitrepo.GitError as e:
        logger.info("code.changed_paths %s/%s: git failed: %s", org, ns, e)
        degradations.partial("code_changed_paths", "git_failed", e)
        return _remember(key, _not_known(base, as_of, "no_mirror"))
    if len(paths) > CHANGED_PATHS_CAP:
        # Fixed by the two commits, but kept out of the shared cache: it lists nothing.
        return _remember(key, _not_known(base, as_of, "capped"))
    ordered = sorted(set(paths))
    out = CodeChangedPathsOutput(
        known=True, base_commit=base, as_of=as_of, paths=ordered, count=len(ordered)
    )
    await _KNOWN.put(org, ns, parts, commit=as_of, payload=out.model_dump())
    return out


def _git_time_s() -> float:
    """One git call's bound: the request's time left less 0.1 s, between 0.2 s and 1.2 s.
    Read before each call, so the diff gets what the cat-file left."""
    return max(0.2, min(1.2, request_time_left_s(OP) - 0.1))


def _not_known(base: str, as_of: str, reason: ChangedPathsReason) -> CodeChangedPathsOutput:
    return CodeChangedPathsOutput(
        known=False, reason=reason, base_commit=base, as_of=as_of, truncated=reason == "capped"
    )


def _remember(
    key: tuple[str, str, str, str], out: CodeChangedPathsOutput
) -> CodeChangedPathsOutput:
    _NOT_KNOWN.put(key, out)
    return out
