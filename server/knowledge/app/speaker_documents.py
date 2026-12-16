"""What a speaker preview reads of the knowledge plane: the meetings and chats that may
hold one person's turns, each with its text and turn map, the sources of the namespaces
it searches, and the Slack member ids of the person's emails
(docs/architecture/speaker-erasure.md).

Turn maps come through `discussion_reads`, the one app-layer turn-map reader. No role is
checked here: the caller passes namespaces it has authorized, never a reserved one.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from server.clients import slack
from server.knowledge.app import discussion_reads
from server.knowledge.app.sources import credential_of
from server.knowledge.domain.discussion import TurnMap, discussion_kind
from server.knowledge.domain.legal_holds import source_name_of, source_names_of
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    json_object,
    served,
)
from server.knowledge.domain.speaker_text import paragraph_turn_map
from server.knowledge.domain.transcripts import drive_export_turn_map
from server.knowledge.store import documents as documents_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store import speaker_matches as store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.speaker_matches import LabelCount, Pending, TitleHit
from server.memory.domain.lineage import item_time_of, item_type_of

log = logging.getLogger(__name__)

SlackMissReason = Literal["slack_email_scope_missing", "slack_unreachable"]

MAX_OWED_HEADS = 1000  # not a setting: past it a namespace's owed heads are not read in part
_EMAIL_SCOPE = "users:read.email"


class OwedHeadsTooMany(Exception):
    """More heads of a namespace wait for delivery to ClickHouse than one read lists: a
    partial list would leave documents out, so the namespace is not searched."""


@dataclass(frozen=True, slots=True)
class OwedHead:
    source_uri: str
    revision: int
    deleted: bool
    keys: tuple[str, ...]  # the speaker keys of the map at that revision


@dataclass(frozen=True, slots=True)
class LoadedDoc:
    source_uri: str
    row: DocumentRow
    text: str
    # The stored map, or one read from the text when none is stored or the stored one is
    # a turnless `section` map.
    turn_map: TurnMap
    tags: tuple[str, ...]
    source_names: frozenset[str]  # every `source:` tag of the head: what hold coverage tests
    source_name: str  # the first one, '' for none: attribution only
    item_type: str
    item_time: datetime | None


async def discussion_namespaces(org: str, *, limit: int) -> list[str]:
    """S0: the org's namespaces with a turn map or a discussion document."""
    return await store.discussion_namespaces(org, limit=limit)


async def candidate_uris(org: str, ns: str, keys: Sequence[str], *, limit: int) -> list[str]:
    """S1: the live heads whose map at their revision names one of `keys`."""
    return [u for u, _ in await store.candidate_uris(org, ns, keys, limit=limit)]


async def deleted_candidate_uris(
    org: str, ns: str, keys: Sequence[str], *, limit: int
) -> list[str]:
    """S1d: S1 for tombstone heads."""
    return [u for u, _ in await store.deleted_candidate_uris(org, ns, keys, limit=limit)]


async def candidate_count(org: str, ns: str, keys: Sequence[str], *, deleted: bool) -> int:
    """S1c: how many heads S1 (S1d with `deleted`) answers with no limit."""
    return await store.candidate_count(org, ns, keys, deleted=deleted)


async def namespaces_matching(
    org: str, namespaces: Sequence[str], keys: Sequence[str], *, limit: int
) -> set[str]:
    """S1m: the namespaces whose maps name one of `keys`, any revision."""
    return await store.namespaces_matching(org, namespaces, keys, limit=limit)


async def pending_uris(org: str, ns: str, *, limit: int) -> list[Pending]:
    """S2: discussion heads with no map, or a map with no speaker key, at their revision."""
    return await store.pending_uris(org, ns, limit=limit)


async def unchecked_counts_org(
    org: str, namespaces: Sequence[str]
) -> dict[str, dict[str, dict[str, int]]]:
    """S3m: namespace -> source tag -> head counts by what a map lacks."""
    return await store.unchecked_counts(org, namespaces)


async def top_labels(
    org: str, ns: str, *, source_names: Sequence[str], per_source: int
) -> set[str]:
    """S4t: the most common `name:` labels of each named source. A source name '' is the
    uploads, which carry no `source:` tag: S4t reads their tag as ''."""
    tags = [f"source:{n}" if n else "" for n in source_names]
    return await store.top_labels(org, ns, source_tags=tags, per_source=per_source)


async def label_counts(org: str, ns: str, labels: Sequence[str]) -> list[LabelCount]:
    """S4: the item count of each `name:` label per source, with a sample document."""
    return await store.label_counts(org, ns, labels)


async def titles_naming(
    org: str, ns: str, needles: Collection[tuple[str, ...]], *, limit: int
) -> list[TitleHit]:
    """S5: live discussion heads whose title or topic names a needle (a token sequence)."""
    return await store.titles_naming(org, ns, needles, limit=limit)


async def titles_naming_org(
    org: str, namespaces: Sequence[str], needles: Collection[tuple[str, ...]], *, limit_by: int
) -> dict[str, list[TitleHit]]:
    """S5m: S5 over every namespace of `namespaces`."""
    return await store.titles_naming_org(org, namespaces, needles, limit_by=limit_by)


async def owed_heads(org: str, ns: str) -> list[OwedHead]:
    """The heads of `ns`, live and tombstone, whose `loom.documents` row ClickHouse is
    still owed under the Postgres authority, each with its map's speaker keys; a head
    with no map at its revision is left out. [] under the ClickHouse authority, and when
    nothing is owed (one Postgres statement). OwedHeadsTooMany past MAX_OWED_HEADS."""
    heads = await documents_store.heads_owed_in(org, ns, limit=MAX_OWED_HEADS + 1)
    if len(heads) > MAX_OWED_HEADS:
        raise OwedHeadsTooMany(ns)
    if not heads:
        return []
    keys = await store.owed_map_keys(org, ns, [(u, r) for u, r, _ in heads])
    return [OwedHead(u, r, d, keys[u, r]) for u, r, d in heads if (u, r) in keys]


def _metadata(row: DocumentRow) -> dict[str, Any]:
    return json_object(row.metadata)


def _parsed_map(text: str, item_time: datetime | None) -> TurnMap | None:
    return drive_export_turn_map(text, item_time=item_time) or paragraph_turn_map(text)


async def _loaded(org: str, ns: str, rows: Sequence[DocumentRow]) -> dict[str, LoadedDoc]:
    maps = await discussion_reads.turn_maps(org, ns, [(r.source_uri, r.revision) for r in rows])
    out: dict[str, LoadedDoc] = {}
    for row in rows:
        metadata = _metadata(row)
        if not discussion_kind(metadata):
            continue
        item_time = item_time_of(metadata)
        stored = maps.get((row.source_uri, row.revision))
        turn_map = stored
        if stored is None or (stored.time_precision == "section" and not stored.turns):
            turn_map = _parsed_map(row.content, item_time)
        if turn_map is None:
            continue
        out[row.source_uri] = LoadedDoc(
            source_uri=row.source_uri,
            row=row,
            text=row.content,
            turn_map=turn_map,
            tags=tuple(row.tags),
            source_names=source_names_of(row.tags),
            source_name=source_name_of(row.tags) or "",
            item_type=item_type_of(metadata),
            item_time=item_time,
        )
    return out


async def load_current(org: str, ns: str, uris: Sequence[str]) -> dict[str, LoadedDoc]:
    """The live head of each discussion document of `uris` with its turn map: the stored
    one, else one read from the text (a Meet export's markers, or `<label>: ` paragraphs);
    a document with neither is left out. Two statements; the head read answers a
    Postgres head ClickHouse does not have yet."""
    if not uris:
        return {}
    rows = await documents_store.get_many_by_uris(org, ns, list(uris), own_write=True)
    return await _loaded(org, ns, rows)


async def load_deleted(org: str, ns: str, uris: Sequence[str]) -> dict[str, LoadedDoc]:
    """`load_current` for heads that are tombstones (still restorable)."""
    if not uris:
        return {}
    rows = await documents_store.get_many_by_uris(org, ns, list(uris), include_superseded=True)
    return await _loaded(org, ns, [r for r in rows if r.superseded_at is not None])


@dataclass(frozen=True, slots=True)
class HeadLabel:
    """What naming a document an earlier preview listed reads of its newest row."""

    title: str
    revision: int
    item_time: datetime | None
    deleted: bool


def _head_label(row: Mapping[str, Any]) -> HeadLabel:
    raw = row.get("metadata")
    metadata = raw if isinstance(raw, dict) else json_object(str(raw or ""))
    return HeadLabel(
        title=str(row.get("title") or ""),
        revision=int(row.get("revision") or 0),
        item_time=item_time_of(metadata),
        deleted=row.get("superseded_at") is not None,
    )


async def heads_of(org: str, ns: str, uris: Sequence[str]) -> dict[str, HeadLabel]:
    """The labels of the newest row of each of `uris`, a tombstone included, for naming a
    document an earlier preview listed: its title and metadata columns, never its text."""
    if not uris:
        return {}
    rows = await documents_store.head_labels(org, ns, list(uris), include_superseded=True)
    return {uri: _head_label(row) for uri, row in rows.items()}


@dataclass(frozen=True, slots=True)
class SpeakerSources:
    org: str
    slack: tuple[KnowledgeSource, ...]  # served `slack` sources
    mirrored: Mapping[str, tuple[str, ...]]  # ns -> active gdrive sources shared per file
    kinds: Mapping[tuple[str, str], str]  # (ns, source name) -> kind
    # (ns, source name) of recording sources whose last pass could not read participants.
    participants_unavailable: frozenset[tuple[str, str]]


async def sources_of(org: str, namespaces: Sequence[str]) -> SpeakerSources:
    """The active sources of every namespace in one read, then, when a recording source
    is among them, their sync states in one more."""
    found = await sources_store.active_sources_in(org, list(namespaces))
    mirrored: dict[str, list[str]] = {}
    for s in found:
        if s.kind == "gdrive" and s.access == MIRRORED_ACCESS:
            mirrored.setdefault(s.namespace, []).append(s.name)
    recording = {(s.namespace, s.name): s.source_id for s in found if s.kind == "recording"}
    states = await sources_store.read_states_of(org, recording) if recording else {}
    unavailable = frozenset(key for key, state in states.items() if _no_participants(state))
    return SpeakerSources(
        org=org,
        slack=tuple(s for s in found if s.kind == "slack" and served(s)),
        mirrored={ns: tuple(sorted(names)) for ns, names in mirrored.items()},
        kinds={(s.namespace, s.name): s.kind for s in found},
        participants_unavailable=unavailable,
    )


def _no_participants(state: Mapping[str, str]) -> bool:
    found = json_object(state.get("detail", "")).get("participants")
    return isinstance(found, dict) and found.get("state") == "unavailable"


@dataclass(frozen=True, slots=True)
class SlackFound:
    email: str
    workspace: str
    member_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SlackMiss:
    source_name: str
    reason: SlackMissReason


@dataclass(frozen=True, slots=True)
class SlackResolution:
    by_namespace: Mapping[str, tuple[tuple[SlackFound, ...], tuple[SlackMiss, ...]]]

    def of_namespace(self, ns: str) -> tuple[tuple[SlackFound, ...], tuple[SlackMiss, ...]]:
        return self.by_namespace.get(ns, ((), ()))

    def all_resolved(self) -> list[str]:
        """Every member id found, for the namespaces' shared match statement."""
        return sorted(
            {m for found, _ in self.by_namespace.values() for f in found for m in f.member_ids}
        )


@dataclass
class _Workspace:
    """One Slack workspace's answers: whether its token may read emails, and the member
    id of each email it found."""

    team_id: str
    name: str
    token: str
    may_read_emails: bool
    unreachable: bool = False
    found: dict[str, str] = field(default_factory=dict)


def _workspace_name(auth: slack.SlackAuth) -> str:
    host = auth.url.removeprefix("https://").split(".", 1)[0]
    return host or auth.team_id


async def _workspace(token: str) -> _Workspace | None:
    """The token's workspace; None when Slack did not answer or refused the token."""
    try:
        auth = await slack.auth_test(token)
    except Exception as e:  # noqa: BLE001 — an unanswered Slack is a line, never a failed preview
        log.info("speaker preview: auth.test failed: %s", type(e).__name__)
        return None
    return _Workspace(auth.team_id, _workspace_name(auth), token, _EMAIL_SCOPE in auth.scopes)


async def _look_up(ws: _Workspace, emails: Sequence[str]) -> None:
    """Each email's member id, while the token may read emails. A failure is never "no
    member": the workspace reads unreachable, and a 429 or an outage ends its lookups."""
    if not ws.may_read_emails:
        return
    for email in emails:
        try:
            member = await slack.lookup_by_email(ws.token, email)
        except ValueError:
            continue  # an address Slack does not take matches no member
        except Exception as e:  # noqa: BLE001 — a failed lookup is a line, never a deletion signal
            log.info("speaker preview: users.lookupByEmail failed: %s", type(e).__name__)
            ws.unreachable = True
            return
        if member:
            ws.found[email] = member


def _tokens(srcs: SpeakerSources) -> dict[str, list[KnowledgeSource]]:
    """token -> the served Slack sources it reads; a credential that no longer opens, or
    holds no bot token, reads nothing."""
    out: dict[str, list[KnowledgeSource]] = {}
    for src in srcs.slack:
        credential = credential_of(src, warn=False)
        if not credential:
            continue
        try:
            out.setdefault(slack.parse_credential(credential), []).append(src)
        except slack.TokenRefused:
            continue
    return out


async def resolve_slack_org(srcs: SpeakerSources, emails: Iterable[str]) -> SlackResolution:
    """Each email's member id in each Slack workspace the namespaces' served sources
    read: `auth.test` once per token, a lookup once per (workspace, email), workspaces
    side by side. With no email nothing is asked. A source whose token cannot read
    emails, or whose workspace did not answer, is a miss of its namespace."""
    wanted = sorted(set(emails))
    tokens = _tokens(srcs) if wanted else {}
    if not tokens:
        return SlackResolution({})
    spaces = dict(zip(tokens, await asyncio.gather(*map(_workspace, tokens)), strict=True))
    teams: dict[str, _Workspace] = {}
    for ws in spaces.values():
        if ws is not None:
            teams.setdefault(ws.team_id, ws)
    await asyncio.gather(*(_look_up(ws, wanted) for ws in teams.values()))
    found: dict[str, dict[tuple[str, str], SlackFound]] = {}
    missed: dict[str, list[SlackMiss]] = {}
    for token, sources in tokens.items():
        asked = spaces[token]
        team = teams[asked.team_id] if asked is not None else None
        for src in sources:
            if miss := _miss(team):
                missed.setdefault(src.namespace, []).append(SlackMiss(src.name, miss))
            if team is None:
                continue
            for email, member in sorted(team.found.items()):
                found.setdefault(src.namespace, {})[team.team_id, email] = SlackFound(
                    email, team.name, (member,)
                )
    return SlackResolution(
        {
            ns: (tuple(found.get(ns, {}).values()), tuple(missed.get(ns, ())))
            for ns in sorted(set(found) | set(missed))
        }
    )


def _miss(team: _Workspace | None) -> SlackMissReason | None:
    if team is None or team.unreachable:
        return "slack_unreachable"
    return None if team.may_read_emails else "slack_email_scope_missing"


__all__ = [
    "MAX_OWED_HEADS",
    "HeadLabel",
    "LabelCount",
    "LoadedDoc",
    "OwedHead",
    "OwedHeadsTooMany",
    "Pending",
    "SlackFound",
    "SlackMiss",
    "SlackResolution",
    "SpeakerSources",
    "TitleHit",
    "candidate_count",
    "candidate_uris",
    "deleted_candidate_uris",
    "discussion_namespaces",
    "heads_of",
    "label_counts",
    "load_current",
    "load_deleted",
    "namespaces_matching",
    "owed_heads",
    "pending_uris",
    "resolve_slack_org",
    "sources_of",
    "titles_naming",
    "titles_naming_org",
    "top_labels",
    "unchecked_counts_org",
]
