"""`skill.usage`: which revisions of a namespace's skills were fetched, and which
skills are stale.

Loom holds one record of a skill being loaded: the request ledger's row of a
`skill.get` that answered its text. The op reads the acts of the namespace's skills
(`repo.usage_acts`, without text) and one statement over the ledger
(`skill_fetches.fetch_groups`), and answers what `server.identity.domain.skill_usage`
makes of them: a count a revision, the stale codes, and the sentences that say what
the numbers mean.

The caller is answered the skills `skill.list` lists to it (`skills.listed_row`): a
writer of the namespace every skill, any other reader the ones that serve a revision.
Who fetched what is an administrator's to read. A ledger read that fails fails the op:
it is never answered as no fetch.

A reported skill that is a fork is compared with the skill it was forked from
(`_fork_codes`), where the caller may read that skill's namespace: the code says the
original serves another revision or none, and never names it. The forks not compared
are counted in the report's statement.

A caller who writes the namespace is told which open drafts name evidence that is gone
(`_evidence_gone`): a hint, read without sequential consistency, where the publish is
the judge. For any other caller no draft's row is asked for and no row it names is read.

The `origin` of the rows both checks need is one read by key (`_origins`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import NamedTuple

from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError
from server.core.listed_names import quoted_name
from server.identity.api.models_skills import (
    SkillFetches,
    SkillFetchSubject,
    SkillUsage,
    SkillUsageInput,
    SkillUsageOutput,
)
from server.identity.app import skill_evidence, skills
from server.identity.app.registration import namespace_retention_days
from server.identity.domain import skill_usage as usage
from server.identity.domain.skill_decide import evidence_of
from server.identity.domain.skill_drafts import by_skill
from server.identity.domain.skill_format import listing_line
from server.identity.domain.skill_state import (
    NEVER_DECIDE,
    VOIDING,
    SkillState,
    fold,
    forked_from_of,
    nearest_import,
)
from server.identity.store import skill_fetches
from server.identity.store import skills as repo
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.settings import settings


def _served_names(state: SkillState) -> set[str]:
    """The operation names the served revision's save took from its text."""
    served = state.revisions.get(state.served.revision) if state.served else None
    return set(served.row["op_names"]) if served else set()


def _unknown_operations(states: Iterable[SkillState]) -> set[str]:
    """Those of the names the served revisions of `states` hold that this build's
    registry does not serve. One read of the registry a report, whatever the number of
    skills: a name is known or not whichever skill holds it."""
    names = sorted({name for state in states for name in _served_names(state)})
    if not names:
        return set()
    return {op.name for op in skills.stored_operations(names) if not op.known}


def _listed(namespace: str, name: str, state: SkillState) -> bool:
    """Whether a session's listing may carry the skill: it serves a revision that asks
    to be listed."""
    served = state.served
    return served is not None and bool(
        listing_line(
            namespace, name, str(served.row["description"]), listed=bool(served.row["listed"])
        )
    )


def _usage(
    input: SkillUsageInput,
    name: str,
    state: SkillState,
    revisions: list[usage.Published],
    groups: dict[str, list[usage.Group]],
    *,
    writer: bool,
    unknown: set[str],
    fork: str,
    evidence_gone: bool,
    window: int,
    cut: bool,
    now: datetime,
) -> SkillUsage:
    fetches = usage.counts(groups, revisions, INSPECTOR_CONSUMERS)
    codes = usage.stale_codes(
        state,
        writer=writer,
        unknown_operation=bool(unknown & _served_names(state)),
        now=now,
        fork=fork,
        evidence_gone=evidence_gone,
    )
    who = usage.subjects(groups, revisions) if input.by_subject else []
    return SkillUsage(
        namespace=input.namespace,
        name=name,
        published_revision=state.served.revision if state.served else 0,
        published_at=state.served.row["at"] if state.served else None,
        fetches=[SkillFetches(**f._asdict()) for f in fetches],
        stale=codes,
        # A cut read hides no fetch of a skill that never published: it asked for none.
        statement=usage.skill_statement(fetches, codes, window, cut=cut and bool(revisions)),
        subjects=[SkillFetchSubject(**s._asdict()) for s in who],
    )


class _ForkCodes(NamedTuple):
    """The `fork_code` of each reported fork that has one, by the fork's name, and how
    many reported forks were not compared: their original is in a namespace the caller
    may not read, or in one past `FORK_NAMESPACES_MAX`."""

    codes: dict[str, str]
    unreadable: int
    over_cap: int


def _compared(state: SkillState) -> int:
    """The revision of a reported skill that is compared with the skill it was forked
    from: the one it serves. A skill that serves nothing is reported to a writer alone,
    and is compared at its latest revision."""
    return state.served.revision if state.served else state.latest_revision


# A row of `loom.skills` in one namespace, by its skill's name and its `seq`.
_Pair = tuple[str, int]


def _import_pairs(reported: Mapping[str, SkillState]) -> dict[str, _Pair]:
    """The row that decides the lineage of each reported skill that holds an imported
    save (`nearest_import`), by the skill's name."""
    return {
        name: (name, int(nearest.row["seq"]))
        for name, state in reported.items()
        if (nearest := nearest_import(state, _compared(state)))
    }


def _draft_pairs(reported: Mapping[str, SkillState]) -> dict[str, _Pair]:
    """The `save` row of each reported skill's open draft, by the skill's name."""
    return {
        name: (name, int(state.revisions[state.open_draft].row["seq"]))
        for name, state in reported.items()
        if state.open_draft
    }


async def _origins(org: str, namespace: str, pairs: Iterable[_Pair]) -> dict[_Pair, str]:
    """The `origin` of the rows `pairs` names. A fold holds no `origin`, so one read by
    key answers it for every row a report asks about, and none runs for a report that
    asks about no row. A row the read does not answer has no `origin`. A read that
    fails raises: a report is never answered as if no row named anything."""
    wanted = sorted(set(pairs))
    if not wanted:
        return {}
    # A fork or a save another replica wrote a moment ago is seen, as the acts are.
    with own_write_reads():
        rows = await repo.origins(org, namespace, wanted)
    return {(str(row["name"]), int(row["seq"])): str(row["origin"]) for row in rows}


async def _evidence_gone(
    org: str, drafts: Mapping[str, _Pair], origins: Mapping[_Pair, str]
) -> tuple[set[str], int]:
    """The names of the skills whose open draft names a row that no longer exists, and
    how many drafts with evidence were not checked (`usage.drafts_checked`).

    The entries of the drafts checked, each once, go to one call of the reader
    (`skill_evidence.available`), so the reads are bounded whatever the number of
    drafts, and none runs when no draft names evidence. They are not sequential: the
    code is a hint, and the publish reads again. A read that fails raises: a draft is
    never answered without the code as if nothing were gone."""
    cited = {name: evidence_of(origins.get(pair, "")) for name, pair in drafts.items()}
    taken, unchecked = usage.drafts_checked(cited)
    entries = list(dict.fromkeys(entry for name in taken for entry in cited[name]))
    if not entries:
        return set(), unchecked
    exists = await skill_evidence.available(org, entries, strong=False)
    return {name for name in taken if not all(exists[e] for e in cited[name])}, unchecked


async def _fork_codes(
    org: str,
    reported: Mapping[str, SkillState],
    imports: Mapping[str, _Pair],
    origins: Mapping[_Pair, str],
) -> _ForkCodes:
    """What the originals of the reported forks say of them.

    `imports` names the row that decides each skill's lineage and `origins` holds the
    `origin` of those rows; a row without one is no lineage. One read answers what the
    originals serve, in the namespaces the caller may read and at most
    `FORK_NAMESPACES_MAX` of them, as a session's listing reads it. It runs only when a
    reported skill is a fork, and a read that fails raises: a report is never answered
    as if no original had moved on."""
    # In the order of the forks' names, which the cap below follows.
    forks = {
        name: lineage
        for name in sorted(imports)
        if (lineage := forked_from_of(origins.get(imports[name], "")))
    }
    if not forks:
        return _ForkCodes({}, 0, 0)
    readable, _, _ = await skills.reach(
        org, list(dict.fromkeys(original["namespace"] for original in forks.values()))
    )
    read = readable[: usage.FORK_NAMESPACES_MAX]
    compared = {name: original for name, original in forks.items() if original["namespace"] in read}
    unreadable = sum(original["namespace"] not in readable for original in forks.values())
    if not compared:
        return _ForkCodes({}, unreadable, len(forks) - unreadable)
    with own_write_reads():
        acts = await repo.last_acts_but(
            org,
            read,
            NEVER_DECIDE,
            every=VOIDING,
            names=sorted({original["name"] for original in compared.values()}),
        )
    serves = {skill: fold(held).served for skill, held in by_skill(acts).items()}
    codes = {}
    for name, original in compared.items():
        served = serves.get((original["namespace"], original["name"]))
        state = reported[name]
        if code := usage.fork_code(
            original["content_sha256"],
            state.revisions[_compared(state)].content_sha256,
            served.content_sha256 if served else "",
        ):
            codes[name] = code
    return _ForkCodes(codes, unreadable, len(forks) - unreadable - len(compared))


async def handle_skill_usage(input: SkillUsageInput) -> SkillUsageOutput:
    readable, writable, administered = await skills.reach(
        input.org, [input.namespace], admin=input.by_subject
    )
    if input.by_subject and not administered:
        raise AuthInsufficientError(
            "`by_subject` names who fetched a skill: it needs admin on "
            f"{quoted_name(input.namespace)}"
        )
    kept = await namespace_retention_days(input.org, input.namespace) or int(
        settings.retention_agent_events_days
    )
    window = usage.window_days(input.days, kept)
    now = naive_utc_now()
    # No reader is reported a skill an archive stopped, on any replica.
    with own_write_reads():
        acts = await repo.usage_acts(input.org, input.namespace) if readable else []
    writer = bool(writable)
    listed = 0
    reported: dict[str, tuple[SkillState, list[usage.Published]]] = {}
    since: dict[str, datetime] = {}
    for (_, name), rows in by_skill(acts).items():
        state = fold(rows)
        listed += _listed(input.namespace, name, state)
        # After the fold and the caller's reach, as a listing filters: never in the
        # statement that feeds them.
        if input.name and name != input.name:
            continue
        if skills.listed_row(input.namespace, name, rows, writer=writer) is None:
            continue
        revisions = usage.published(rows, state)
        reported[name] = (state, revisions)
        since |= usage.hash_times(revisions)
    states = {name: state for name, (state, _) in reported.items()}
    imports = _import_pairs(states)
    # A draft is its writers' to read: for any other caller no draft's row is asked for.
    drafts = _draft_pairs(states) if writer else {}
    origins = await _origins(input.org, input.namespace, [*imports.values(), *drafts.values()])
    forks = await _fork_codes(input.org, states, imports, origins)
    gone, unchecked = await _evidence_gone(input.org, drafts, origins)
    # One more than a report folds, so a read the limit cut is told from a whole one.
    found = await skill_fetches.fetch_groups(
        input.org,
        input.namespace,
        now - timedelta(days=window),
        since,
        usage.FETCH_GROUPS_MAX + 1,
    )
    groups = usage.by_hash(found[: usage.FETCH_GROUPS_MAX])
    cut = len(found) > usage.FETCH_GROUPS_MAX
    unknown = _unknown_operations(state for state, _ in reported.values())
    return SkillUsageOutput(
        window_days=window,
        statement=usage.report_statement(
            days=input.days,
            kept_days=kept,
            listed=listed,
            cut=cut,
            forks_unreadable=forks.unreadable,
            forks_over_cap=forks.over_cap,
            evidence_unchecked=unchecked,
        ),
        skills=[
            _usage(
                input,
                name,
                *reported[name],
                groups,
                writer=writer,
                unknown=unknown,
                fork=forks.codes.get(name, ""),
                evidence_gone=name in gone,
                window=window,
                cut=cut,
                now=now,
            )
            for name in sorted(reported)
        ],
    )
