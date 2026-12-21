"""namespace.tune's drafts from code: entity types from the domain types in the code index
of the namespace's repositories, each with code refs to the definitions that name it, and
no model call (docs/features/namespaces-and-sharing.md#drafts-from-code).

A draft is applied and declined as every ontology draft is, with
`namespace.register_ontology` accepted or tombstoned, and both writes carry the drafted
description and code refs. A ref is in id form, so it resolves to the repository it was
drafted from even when another one shares its owner/name. A name registered at any
status, of any kind, is never drafted: the Accept of a pending name would overwrite the
description and refs an admin gave it. Each cause of drafting nothing, or less, is a
`skipped` line and, for a surface that words it itself, a `code_skipped` entry.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Final

from server.code.app import domain_types, memory_links
from server.code.app.repo_scope import Repository, readable_repository
from server.identity.api.models_namespace_catalog import NamespaceListOntologyInput
from server.identity.api.models_namespace_tune import (
    NamespaceTuneOutput,
    TuneCodeSkip,
    TuneCodeSkipReason,
    TuneCodeSymbol,
    TuneEvidence,
    TuneProposal,
)
from server.identity.app import code_refs
from server.identity.app.namespace_ontology import handle_namespace_list_ontology
from server.identity.app.namespace_tune import TuneRun
from server.identity.app.namespace_tune_ontology import extraction_agents, ontology_draft
from server.identity.domain import code_drafts as domain
from server.identity.domain.code_drafts import Candidate, Group
from server.identity.domain.code_refs import stored_ref
from server.identity.domain.vocabulary_fold import guarded, key_text

# not a setting: the namespace's repositories one read drafts from, as `code_repos` takes
REPOS_MAX: Final = 8
_LIMITS = (
    "Drafted from names in the code index; the description is the first doc comment's "
    "first sentence, unreviewed."
)


@dataclass(frozen=True, slots=True)
class _Kept:
    """A group whose members are live and still qualify, read again by key."""

    name: str
    members: tuple[Candidate, ...]
    description: str


async def code_drafts(run: TuneRun, out: NamespaceTuneOutput) -> list[TuneProposal]:
    """The entity types drafted from code, when `sources` names "code": at most
    `max_code_proposals`, the most used first, none of a name the namespace or an earlier
    draft of this read holds (the drafts share the memory drafter's ids)."""
    i = run.inp
    if "code" not in i.sources or i.max_code_proposals == 0:
        return []
    return await run.guarded("code", partial(_drafts, run, out), list[TuneProposal]())


def _skip(
    run: TuneRun, out: NamespaceTuneOutput, reason: TuneCodeSkipReason, line: str, repo: str = ""
) -> None:
    run.skipped.append(f"code: {line}")
    out.code_skipped.append(TuneCodeSkip(reason=reason, repo=repo))


async def _drafts(run: TuneRun, out: NamespaceTuneOutput) -> list[TuneProposal]:
    i = run.inp
    # Applying a draft stores code refs, which every replica must be able to keep.
    if not await code_refs.code_refs_writable():
        line = "rollout incomplete; drafts with code refs wait for every replica"
        _skip(run, out, "rollout_incomplete", line)
        return []
    repos = await _repositories(run, out)
    if not repos:
        return []
    listed = await handle_namespace_list_ontology(
        NamespaceListOntologyInput(
            org=i.org, namespace=i.namespace, status=None, origin="namespace"
        )
    )
    taken = {key_text(n) for e in listed.entries for n in (e.name, *e.aliases)}
    taken |= {
        key_text(str(p.apply.args.get("name", "")))
        for p in out.proposals
        if p.target == "namespace.ontology"
    }
    cands: list[Candidate] = []
    # The repositories whose candidates were read; one not indexed yet, or whose read
    # failed, is its own skip.
    read: list[str] = []
    for repo in repos:
        found = await run.guarded(f"code.{repo.name}", partial(_candidates, run, out, repo), None)
        if found is not None:
            cands += found
            read.append(repo.name)
    if not read:
        return []
    groups = domain.group(cands, taken=taken)
    if not groups:
        if any(domain.qualifies(c) for c in cands):
            _skip(run, out, "all_taken", "every candidate name is registered")
        else:
            _skip(run, out, "none_qualify", _none_qualify(read))
        return []
    # Spare groups take the places of those the reread drops.
    kept = await _confirmed(run, groups[: 2 * i.max_code_proposals], {r.repo_id: r for r in repos})
    if not kept:
        # A failed reread is its own `skipped` line, and its members may still qualify.
        if run.unread(*(f"code.{name}" for name in read)) is None:
            _skip(run, out, "none_qualify", _none_qualify(read))
        return []
    drafts = [_proposal(run, k) for k in kept[: i.max_code_proposals]]
    # An accepted entity type is offered to extraction, as a memory draft's is. Code alone
    # reads no memory row: its drafts name no writer, and a None total says none was read.
    if "memories" in i.sources:
        agents, total = await extraction_agents(run)
    else:
        agents, total = [], None
    for d in drafts:
        d.affected_agents, d.affected_agents_total = agents, total
    return drafts


def _none_qualify(read: Sequence[str]) -> str:
    return (
        f"no domain type qualifies in {', '.join(read)} (tables, views, models, messages, or "
        f"types used from {domain.CLASS_FAN_IN_MIN} or more places outside tests)"
    )


async def _repositories(run: TuneRun, out: NamespaceTuneOutput) -> list[Repository]:
    """The repositories to draft from, each once: those `code_repos` names that the
    caller can read, else the namespace's readable ones, at most `REPOS_MAX`."""
    i = run.inp
    if i.code_repos:
        found = await asyncio.gather(
            *(readable_repository(i.org, repo=r, namespace="") for r in i.code_repos)
        )
        named: dict[str, Repository] = {}
        for written, f in zip(i.code_repos, found, strict=True):
            if f is None:
                line = f"repository {written} is unknown or not readable"
                _skip(run, out, "repository_unknown", line, written)
            else:
                named.setdefault(f.repository.repo_id, f.repository)
        return list(named.values())
    listed = await code_refs.namespace_repositories(i.org, i.namespace)
    readable = await code_refs.readable_repo_ids(i.org, (r.repo_id for r in listed))
    repos = [r for r in listed if r.repo_id in readable]
    if not repos:
        line = (
            "no repository is indexed for this namespace; add one with code.repo.add (Add "
            "repository on the Repositories page), or name one with code_repos=<owner/name>"
        )
        _skip(run, out, "no_repository", line)
    elif len(repos) > REPOS_MAX:
        run.skipped.append(
            f"code: the namespace reads {len(repos)} repositories; drafted from the first "
            f"{REPOS_MAX}, name others with code_repos"
        )
    return repos[:REPOS_MAX]


async def _candidates(
    run: TuneRun, out: NamespaceTuneOutput, repo: Repository
) -> list[Candidate] | None:
    """The domain types of one repository with their uses; None before its first index,
    which is not a read of the repository."""
    org = run.inp.org
    if not await memory_links.indexed_head(org, repo.code_namespace):
        line = f"{repo.name} is not indexed yet; it drafts after its first index"
        _skip(run, out, "not_indexed", line, repo.name)
        return None
    rows, cut = await domain_types.candidates(
        org,
        repo.code_namespace,
        kinds=domain.KINDS,
        schema_kinds=domain.SCHEMA_KINDS,
        schema_paths=domain.SCHEMA_FILES.pattern,
        record_kinds=domain.RECORD_KINDS,
        excluded_paths=domain.EXCLUDED_PATHS,
    )
    if cut:
        most = domain_types.CANDIDATES_MAX
        run.skipped.append(
            f"code: {repo.name} has more than {most} candidate types; drafted from {most} of "
            "them, schema types first"
        )
    return [_candidate(r, repo) for r in rows]


def _candidate(row: dict[str, Any], repo: Repository) -> Candidate:
    return Candidate(
        symbol_id=str(row["symbol_id"]),
        kind=str(row["kind"]),
        name=str(row["name"]),
        qualified_name=str(row["qualified_name"]),
        path=str(row["path"]),
        uses=int(row["uses"]),
        repo_id=repo.repo_id,
        repo_name=repo.name,
    )


async def _confirmed(
    run: TuneRun, groups: Sequence[Group], repos: dict[str, Repository]
) -> list[_Kept]:
    """`groups` with each member read again by key under FINAL, in their order: a member
    gone, or whose kind or path no longer qualifies, leaves its group, and a group left
    empty is dropped. A repository whose read failed keeps none of its members. The
    description is the first sentence of the first member's doc comment that has one."""
    keys: dict[str, set[tuple[str, str]]] = {}
    for g in groups:
        for m in g.members:
            keys.setdefault(m.repo_id, set()).add((m.qualified_name, m.symbol_id))
    now: dict[tuple[str, str, str], dict[str, Any]] = {}
    for repo_id, wanted in keys.items():
        repo = repos[repo_id]
        rows = await run.guarded(
            f"code.{repo.name}",
            partial(domain_types.confirmed, run.inp.org, repo.code_namespace, sorted(wanted)),
            dict[tuple[str, str], dict[str, Any]](),
        )
        now.update({(repo_id, *key): row for key, row in rows.items()})
    kept: list[_Kept] = []
    for g in groups:
        members: list[Candidate] = []
        description = ""
        for m in g.members:
            row = now.get((m.repo_id, m.qualified_name, m.symbol_id))
            if row is None:
                continue
            m = replace(m, kind=str(row["kind"]), path=str(row["path"]))
            if domain.qualifies(m):
                members.append(m)
                description = description or domain.first_sentence(str(row["doc"] or ""))
        if members:
            kept.append(_Kept(g.name, tuple(members), description))
    return kept


def _proposal(run: TuneRun, kept: _Kept) -> TuneProposal:
    members, name = kept.members, kept.name
    named = ", ".join(f"{m.kind} {m.name} ({m.path})" for m in members)
    uses = sum(m.uses for m in members)
    said = "1 symbol names it" if len(members) == 1 else f"{len(members)} symbols name it"
    places = "1 place" if uses == 1 else f"{uses} places"
    return ontology_draft(
        run,
        "entity_type",
        name,
        kept.description,
        title=f"Register entity type {name} from code",
        rationale=f"{said}: {named}; used from {places} outside tests.",
        evidence=TuneEvidence(
            supporting_count=len(members),
            code_symbols=[
                TuneCodeSymbol(
                    repo=m.repo_name,
                    path=m.path,
                    qualified_name=m.qualified_name,
                    kind=m.kind,
                    uses=m.uses,
                )
                for m in members
            ],
            code_only=guarded(name, ()),
        ),
        limits=_LIMITS,
        refs=[],
        code_refs=[stored_ref(m.repo_id, m.path, m.qualified_name) for m in members],
    )
