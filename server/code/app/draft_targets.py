"""code.draft_targets: the scopes Explore offers to draft for the file a person views (its
directory, and the module above it), their file counts, whether the caller may draft into
the trunk and, for a maintainer, whether a draft of each already waits for review."""

from __future__ import annotations

import asyncio

from server.auth import authz
from server.code.api.models_draft_doc import (
    CodeDraftTargetsInput,
    CodeDraftTargetsOutput,
    DraftTarget,
)
from server.code.app import repo_scope
from server.code.app.common import require_code_intel
from server.code.app.groups import org_of
from server.code.domain import draft_doc as dd
from server.code.domain.index.remote import written_ref
from server.code.store.index import CodeRepo
from server.core.error_summary import error_summary
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_narrowed
from server.knowledge.app import code_drafts, document_rules
from server.knowledge.app import drafts as drafts_app
from server.knowledge.app.code_drafts import CodeDraftState
from server.observability import degradations
from server.operations.base import Role


async def handle_code_draft_targets(input: CodeDraftTargetsInput) -> CodeDraftTargetsOutput:
    require_code_intel()
    org = org_of(input.org)
    # The op reads one trunk: the read check on it files the call's ledger row there.
    rr = await repo_scope.readable_repository(org, repo=input.repo, namespace="", files_row=True)
    if rr is None:
        named = written_ref(input.repo) or "of that name"
        raise NotFoundError(f"No repository {named} here, or you can't read it.")
    await gate_row("code.draft_targets")
    trunk, label = rr.repository.code_namespace, rr.repository.name
    try:
        path = dd.normalize_path(input.path)
    except ValueError as e:
        raise ValidationError(str(e)) from None
    if not path:
        raise ValidationError("path names a file of the repository, from its root")
    wanted = dd.targets_of(path)
    scopes = [dd.scope_of(p, False) for p, _ in wanted]
    # A trunk grants no writer role: WRITER on it is its maintainers' (admins').
    (indexed, files, code), reach = await asyncio.gather(
        CodeRepo().draft_target_counts(
            org,
            trunk,
            file=path,
            prefixes=[s.prefix for s in scopes],
            non_code=sorted(dd.NON_CODE_LANGS),
        ),
        authz.row_reach(org, trunk, Role.WRITER),
    )
    if reach is None:  # unverified: fail closed, never "needs maintainer" for a maintainer
        raise OverloadedError(f"couldn't check your role on {label}; retry", retry_after_s=5)
    kept = [
        (s, kind, _at(files, i))
        for i, (s, (_, kind)) in enumerate(zip(scopes, wanted, strict=True))
        if indexed and _at(code, i) > 0
    ]
    uris = [dd.address(scope=s, in_trunk=True, repo_ref="") for s, _, _ in kept]
    # Drafts are read only for the people the Documents page lists them to, the trunk's
    # maintainers: a reader's answer never says whether one waits.
    states: dict[str, CodeDraftState] | None = None
    degraded: list[str] = []
    if reach and uris:
        try:
            states = await code_drafts.code_draft_states(
                org, trunk, uris, requester=document_rules.review_actor()
            )
        except Exception as e:  # noqa: BLE001 — a failed drafts read shows the buttons without a state, never fails the panel
            degradations.partial("code.draft_targets", "drafts_unread", error_summary(e))
            degraded = ["drafts_unread"]
    return CodeDraftTargetsOutput(
        repo=label,
        namespace=trunk,
        # `code.draft_doc` refuses a token narrowed below the namespace.
        may_draft=reach and not request_narrowed(),
        targets=[
            _target(trunk, label, s, kind, n, uri, states)
            for (s, kind, n), uri in zip(kept, uris, strict=True)
        ],
        degraded=degraded,
    )


def _at(counts: list[int], i: int) -> int:
    """The `i`th count; 0 past the end (no file matched any prefix)."""
    return counts[i] if i < len(counts) else 0


def _target(
    trunk: str,
    label: str,
    scope: dd.Scope,
    kind: dd.DraftTargetKind,
    files: int,
    uri: str,
    states: dict[str, CodeDraftState] | None,
) -> DraftTarget:
    waiting = states[uri].waiting if states is not None else None
    return DraftTarget(
        path=scope.path,
        kind=kind,
        files=files,
        source_uri=uri,
        state="unknown" if states is None else "waiting" if waiting is not None else "none",
        draft_id=waiting.draft_id if waiting is not None else "",
        review_url=(
            drafts_app.review_link(trunk, uri, waiting.draft_id) if waiting is not None else ""
        ),
        command=dd.from_code_command(scope.path, repo=label, namespace=None),
    )
