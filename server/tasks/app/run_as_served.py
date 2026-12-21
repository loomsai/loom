"""What a run was served, as it was then, beside what each item says now.

`run.reliance` lists the revisions a run's read receipts name. With `include_content`
this module reads the text of each from where it is retained: a memory version from
the version history, a document's passages from the stored chunks of the ingestion,
a skill's revision from its rows. A receipt holds identifiers and a hash, never text,
so every text comes from a history under that history's own removal rules:

- memory: the head check, the erasure fence, the label check and the refusal probe of
  a read by key at an exact version (`server.memory.app.past_time.read_versions`);
- documents: the rules of a document read at a past time
  (`server.knowledge.app.past_time.passages_as_served`);
- skills: the rules of a skill read at a past time
  (`server.identity.app.skills.revisions_as_served`).

A revision those rules hide answers `match: "none"`, as one the history never held.
Nothing is written: no touch, no recall count, no usage credit and no receipt.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.core.ch import query_tag
from server.core.datetimes import as_aware_utc, utc_now
from server.core.hashing import served_row_value
from server.core.past_time import (
    Gap,
    Instants,
    Kind,
    KindCoverage,
    bound_time,
    build_coverage,
    kind_coverage,
    record_bound_ns,
)
from server.core.read_envelope import Coverage
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.read_receipts import DOCUMENT, MEMORY, SKILL
from server.tasks.api.models_run import (
    RunRelianceNow,
    RunReliancePassage,
    RunRelianceRevision,
    RunRelianceServed,
)
from server.tasks.domain.reliance import (
    Held,
    Match,
    Reliance,
    Resolved,
    Revision,
    resolve,
    unrecorded,
)
from server.tasks.store import runs as runs_store

if TYPE_CHECKING:
    from server.memory.app.past_time import KeyAnswer, SharedServed, SharedVersions, VersionsRead

# not a setting: the items one answer with content holds; more sets `truncated`, and
# `keys` reaches the rest
CONTENT_ITEMS = 200

_ItemId = tuple[str, str]
# A key under its identity tuple: (agent, user_id, session_id, memory_key).
KeyId = tuple[str, str, str, str]

# A receipt names an item and its revision, never its text. No other read answers
# for receipts, so the level is this answer's and not the kind's level for a read
# of a namespace at a past time.
_RECEIPTS = KindCoverage(
    kind="receipts",
    level="identified",
    reason="which items a run was served and at which revisions; the text is read from"
    " the histories",
)


@dataclass
class Content:
    """The content of one answer's items, and what its coverage counts."""

    # By (kind, key): one entry a revision, in the item's order.
    revisions: dict[_ItemId, list[RunRelianceRevision]] = field(default_factory=dict)
    now: dict[_ItemId, RunRelianceNow] = field(default_factory=dict)
    # Revisions with `match: "none"`, by kind; a key past the memory retention window
    # is counted apart.
    not_recorded: dict[Kind, int] = field(default_factory=dict)
    retention_window: int = 0
    # The days of the memory retention window in force; None for none.
    retention_days: int | None = None
    # A memory revision matched by the nearest version.
    nearest: bool = False
    pending: bool = False
    # The kinds whose text is cut: a key's versions past the ladder's bound, a
    # document's passages past the passage bound.
    cut: set[Kind] = field(default_factory=set)

    def count_none(self, kind: Kind) -> None:
        self.not_recorded[kind] = self.not_recorded.get(kind, 0) + 1


def _versions(revision: Revision) -> list[str]:
    return [str(v) for v in revision.versions]


def _stamped(revision: Revision, match: Match, served: RunRelianceServed) -> RunRelianceRevision:
    return RunRelianceRevision(
        versions=_versions(revision), past_time=revision.past_time, match=match, served=served
    )


def _none(revision: Revision) -> RunRelianceRevision:
    return RunRelianceRevision(
        versions=_versions(revision), past_time=revision.past_time, match="none"
    )


def _unmatched(revision: Revision, content: Content, kind: Kind) -> RunRelianceRevision:
    content.count_none(kind)
    return _none(revision)


# ------------------------------------------------------------------------- memory


def _expired(at: datetime | None, now: datetime) -> bool:
    return at is not None and as_aware_utc(at) <= now


def _live(head: Any, now: datetime) -> bool:
    """Whether today's read serves `head`: a row that is neither deleted nor expired."""
    return head is not None and head.tombstoned_at is None and not _expired(head.expires_at, now)


def _held(ladder: dict[str, list[tuple[KeyId, int, str]]], key: str) -> list[Held]:
    """The versions the memory history holds of `key`, as `resolve` takes them."""
    return [Held(key_id[:3], version, sha) for key_id, version, sha in ladder.get(key, [])]


def _ladder_matches(
    items: Sequence[Reliance],
    ladder: dict[str, list[tuple[KeyId, int, str]]],
    shared: Mapping[str, Collection[int]],
    floors: Mapping[str, int],
) -> tuple[
    dict[str, list[Resolved]], dict[str, KeyId], list[tuple[KeyId, int]], list[tuple[KeyId, int]]
]:
    """Each item's revisions resolved on its key's ladder and the versions the history
    of shared copies holds of the key (`resolve`), by key, with the lowest version
    listed of each key a list of which is cut (`floors`); the identity each item's
    `now` is judged under (that of its newest matched revision, else the one identity
    that holds the key); the (identity, version) pairs to read; and those read for
    the guards of their key alone: the newest version of a key no revision matched,
    so its `now` is judged over the key's versions, as a read by key judges it."""
    resolved: dict[str, list[Resolved]] = {}
    identity: dict[str, KeyId] = {}
    asked: list[tuple[KeyId, int]] = []
    guards: list[tuple[KeyId, int]] = []
    for item in items:
        held = _held(ladder, item.key)
        copies = shared.get(item.key, ())
        floor = floors.get(item.key, 0)
        matches = [resolve(revision, held, copies, floor) for revision in item.revisions]
        resolved[item.key] = matches
        found = [(*m.held.identity, item.key) for m in matches if m.held is not None]
        holders = {h.identity for h in held}
        if found:
            identity[item.key] = found[0]
        elif len(holders) == 1 and not any(m.shared for m in matches):
            identity[item.key] = (*next(iter(holders)), item.key)
            guards.append((identity[item.key], max(h.version for h in held)))
        asked += [((*m.held.identity, item.key), m.held.version) for m in matches if m.held]
    return resolved, identity, asked, guards


def _not_served(
    revision: Revision, answer: KeyAnswer | None, content: Content
) -> RunRelianceRevision:
    """A revision with no text to return: counted under the retention window when the
    read says the key is past it, else as one the history does not hold."""
    if answer is not None and answer.verdict == "not_retained":
        content.retention_window += 1
        return _none(revision)
    content.pending = content.pending or (answer is not None and answer.verdict == "pending")
    return _unmatched(revision, content, "memory")


def _served_version(
    answer: KeyAnswer, *, since: str | None, anonymized_at: datetime | None, above: list[int]
) -> RunRelianceServed:
    """The version `answer` holds, as a read by key of that version returns it."""
    row = answer.row
    assert row is not None
    redacted = answer.verdict == "redacted"
    return RunRelianceServed(
        value=row.value if answer.serves_value and not answer.high else None,
        withheld="high" if answer.high else "refused" if answer.refused else "",
        redacted_at=(row.redacted_at or anonymized_at) if redacted else None,
        redaction_reason=str(row.redaction_reason or ANONYMIZED_REASON) if redacted else "",
        version=str(row.version),
        recorded_at=bound_time(row.version),
        actor=row.actor,
        source_class=row.source_class,
        status=row.status,
        valid_from=answer.decision.valid_from,
        valid_to=row.valid_to,
        valid_basis=answer.decision.valid_basis,
        since=since,  # type: ignore[arg-type]
        superseded_at=bound_time(min(above)) if above else None,
    )


def _served_shared(found: SharedServed) -> RunRelianceServed:
    """The version of a shared copy `found` holds, as a read at its record time
    returns it."""
    copy, row = found.copy, found.row
    return RunRelianceServed(
        value=None if found.refused else served_row_value(row),
        withheld="refused" if found.refused else "",
        version=str(copy.version),
        recorded_at=bound_time(copy.version),
        actor=str(row["promoted_by"]),
        since=copy.since,
        superseded_at=copy.superseded_at,
    )


def _since(answer: KeyAnswer, head: Any, bounds: Any, now: datetime) -> str:
    """The served version against today: `deleted` when today's read serves no head of
    the key, `current` when the key's newest version has its content and status,
    `changed` otherwise. A key deleted and written again since is judged by what it
    holds today."""
    row = answer.row
    assert row is not None
    if not _live(head, now):
        return "deleted"
    same = (
        bounds is not None
        and bounds.newest_sha256 == str(row.content_sha256)
        and bounds.newest_status == row.status
    )
    return "current" if same else "changed"


def _item_revisions(
    item: Reliance,
    matches: list[Resolved],
    read: VersionsRead,
    shared: SharedVersions,
    held: list[tuple[KeyId, int, str]],
    content: Content,
    now: datetime,
) -> str | None:
    """Fill the item's revisions in `content`; the `since` of its newest served one."""
    out: list[RunRelianceRevision] = []
    newest_since: str | None = None
    for revision, match in zip(item.revisions, matches, strict=True):
        if match.shared:
            copy = shared.served.get((item.key, match.shared))
            if copy is None:
                out.append(_unmatched(revision, content, "memory"))
                continue
            out.append(_stamped(revision, match.match, _served_shared(copy)))
            continue
        target = (
            None if match.held is None else ((*match.held.identity, item.key), match.held.version)
        )
        answer = None if target is None else read.answers[target]
        if answer is None or target is None or not answer.found or answer.row is None:
            out.append(_not_served(revision, answer, content))
            continue
        key_id, version = target[0], answer.row.version
        bounds = read.bounds.get(key_id)
        since = _since(answer, read.heads.get(key_id), bounds, now)
        newest_since = newest_since or since
        content.nearest = content.nearest or match.match == "nearest_version"
        served = _served_version(
            answer,
            since=since,
            anonymized_at=bounds.anonymized_at if bounds else None,
            above=[v for k, v, _ in held if k == key_id and v > version],
        )
        out.append(_stamped(revision, match.match, served))
    content.revisions[(MEMORY, item.key)] = out
    return newest_since


def _item_now(
    holder: KeyId | None, read: VersionsRead, now: datetime
) -> tuple[RunRelianceNow, bool]:
    """What today's read serves under `holder`, and whether the key is labelled high."""
    answers = [a for (k, _), a in read.answers.items() if k == holder]
    head = None if holder is None else read.heads.get(holder)
    hidden = any(a.dropped or a.verdict == "not_retained" for a in answers)
    if head is None or hidden or not _live(head, now):
        return RunRelianceNow(), False
    high = any(a.high for a in answers)
    today = RunRelianceNow(
        found=True,
        version=str(head.version),
        recorded_at=bound_time(head.version),
        withheld="high" if high else "",
    )
    return today, high


async def _todays_values(
    org: str, namespace: str, changed: Sequence[KeyId], content: Content
) -> None:
    """Today's text of the items that changed, each read under the identity its head
    was judged under: one statement, whatever the identities."""
    from server.memory.app import past_time

    for key_id, row in (await past_time.rows_today(org, namespace, changed)).items():
        item_id = (MEMORY, key_id[3])
        was = content.now[item_id]
        if row.sensitivity == "high":
            content.now[item_id] = was.model_copy(update={"withheld": "high"})
        elif str(row.version) == was.version:
            content.now[item_id] = was.model_copy(update={"value": row.value})


def _shared_now(key: str, shared: SharedVersions) -> RunRelianceNow:
    """What the namespace shares under `key` today: its current copy, with no text."""
    version, retired = shared.heads.get(key, (0, True))
    if retired:
        return RunRelianceNow()
    return RunRelianceNow(found=True, version=str(version), recorded_at=bound_time(version))


async def _memory(
    org: str, namespace: str, items: Sequence[Reliance], content: Content, started_s: int
) -> None:
    """The memory items: each revision resolved on the key's ladder (`resolve`), then
    read as a read by key of that exact version reads it. A revision the memory history
    holds no version of at the receipt's version is read from the namespace's shared
    copy at that version, under the guards of a read of shared copies at a past time."""
    from server.memory.app import past_time

    ladder, cut = await past_time.version_ladder(org, namespace, [item.key for item in items])
    # The versions the memory history does not hold: a read of a shared copy leaves
    # the copy's version on its receipt.
    unheld: list[tuple[str, int]] = []
    for item in items:
        held, floor = _held(ladder, item.key), cut.get(item.key, 0)
        unheld += [
            (item.key, max(revision.versions))
            for revision in item.revisions
            if revision.versions
            and resolve(revision, held, (), floor).match in ("nearest_version", "none")
        ]
    shared = await past_time.shared_versions_served(org, namespace, unheld, started_s)
    if cut or shared.cut:
        content.cut.add("memory")
    # A version below the lowest one a cut list names may be one the list left out,
    # in the memory history or in the history of shared copies.
    floors = {key: max(cut.get(key, 0), shared.cut.get(key, 0)) for key in {*cut, *shared.cut}}
    copies: dict[str, set[int]] = {}
    for key, version in shared.held:
        copies.setdefault(key, set()).add(version)
    resolved, identity, asked, guards = _ladder_matches(items, ladder, copies, floors)
    read = await past_time.read_versions(
        org, namespace, asked, started_s=started_s, admitted=True, guards=guards
    )
    content.retention_days = read.window.days if read.window else None
    now = utc_now()
    # The items whose text changed since, each under the identity its head is read under.
    changed: list[KeyId] = []
    for item in items:
        matches = resolved[item.key]
        newest_since = _item_revisions(
            item, matches, read, shared, ladder.get(item.key, []), content, now
        )
        # An item served from the shared copy alone stands beside the copy of today,
        # whoever else holds a row of the key.
        if any(m.shared for m in matches) and not any(m.held for m in matches):
            content.now[(MEMORY, item.key)] = _shared_now(item.key, shared)
            continue
        holder = identity.get(item.key)
        today, high = _item_now(holder, read, now)
        content.now[(MEMORY, item.key)] = today
        if holder is not None and today.found and newest_since == "changed" and not high:
            changed.append(holder)
    await _todays_values(org, namespace, changed, content)


# ---------------------------------------------------------------------- documents


async def _documents(
    org: str,
    namespace: str,
    items: Sequence[Reliance],
    content: Content,
    label: runs_store.ReceiptLabel,
    ch: Any,
) -> None:
    """The document items: the passages the receipts name, as their ingestions hold
    them now. A receipt of the whole document answers a pointer and no text."""
    from server.knowledge.app import past_time

    named, cut = await runs_store.receipted_passages(
        ch, org, namespace, label, [item.key for item in items]
    )
    if cut:
        content.cut.add("documents")
    read = await past_time.passages_as_served(
        org, namespace, {uri: [(v, idx) for _, v, idx in triples] for uri, triples in named.items()}
    )
    for item in items:
        uri, item_id = item.key, (DOCUMENT, item.key)
        live = read.live.get(uri)
        out: list[RunRelianceRevision] = []
        for revision in item.revisions:
            number = max(revision.versions, default=0)
            mine = [(v, idx) for r, v, idx in named.get(uri, []) if r == number]
            passages = [
                RunReliancePassage(chunk_idx=idx, text=read.text[(uri, v, idx)])
                for v, idx in mine
                if (uri, v, idx) in read.text
            ]
            stored = [v for v, _ in mine if (uri, v) in read.stored]
            whole = any(idx < 0 and (uri, v) in read.stored for v, idx in mine)
            if not stored or not (passages or whole):
                out.append(_unmatched(revision, content, "documents"))
                continue
            ingestion = max(stored)
            out.append(
                _stamped(
                    revision,
                    "version",
                    RunRelianceServed(
                        passages=passages,
                        whole_document=whole,
                        version=str(number),
                        recorded_at=bound_time(ingestion),
                        since=(
                            "deleted"
                            if live is None
                            else "current"
                            if live[1] == ingestion
                            else "changed"
                        ),
                        superseded_at=(
                            as_aware_utc(retired)
                            if (retired := read.retired.get((uri, ingestion)))
                            else None
                        ),
                    ),
                )
            )
        content.revisions[item_id] = out
        content.now[item_id] = (
            RunRelianceNow()
            if live is None
            else RunRelianceNow(found=True, version=str(live[0]), recorded_at=bound_time(live[1]))
        )


# ------------------------------------------------------------------------- skills


async def _skills(org: str, namespace: str, items: Sequence[Reliance], content: Content) -> None:
    """The skill items: each revision the receipts name, as the skill's rows hold it."""
    from server.identity.app.skills import SkillAsServed, revisions_as_served

    asked = {
        item.key: [(max(r.versions, default=0), r.sha256) for r in item.revisions] for item in items
    }
    reads = await revisions_as_served(org, namespace, asked)
    for item in items:
        item_id = (SKILL, item.key)
        read = reads.get(item.key, SkillAsServed({}))
        out: list[RunRelianceRevision] = []
        for revision, named in zip(item.revisions, asked[item.key], strict=True):
            found = read.revisions.get(named)
            if found is None:
                out.append(_unmatched(revision, content, "skills"))
                continue
            out.append(
                _stamped(
                    revision,
                    found.match,
                    RunRelianceServed(
                        value=found.content,
                        version=str(named[0]),
                        recorded_at=found.recorded_at,
                        since=found.since,
                    ),
                )
            )
        content.revisions[item_id] = out
        content.now[item_id] = (
            RunRelianceNow()
            if read.now is None
            else RunRelianceNow(
                found=True,
                version=str(read.now[0]),
                recorded_at=read.now[1],
                value=read.now_content,
            )
        )


# The kind of the coverage block each kind of item is counted under.
_COVERAGE_KIND: dict[str, Kind] = {MEMORY: "memory", DOCUMENT: "documents", SKILL: "skills"}


async def read_content(
    org: str,
    namespace: str,
    items: Sequence[Reliance],
    label: runs_store.ReceiptLabel,
    ch: Any,
    *,
    started_s: int,
) -> Content:
    """The content of `items`, which are of `namespace`: each revision's `match` and
    `served`, and each item's `now`. A served item whose receipts name no revision (a
    passage of the row, or two notes that disagree) answers one revision with `match:
    "none"`, counted as not recorded, beside its `now`. An item the client reported
    and no receipt holds has no content. A store, a ledger or a probe that fails fails
    the request."""
    content = Content()
    by_kind: dict[str, list[Reliance]] = {MEMORY: [], DOCUMENT: [], SKILL: []}
    for item in items:
        if item.state != "not_recorded" and item.kind in by_kind:
            by_kind[item.kind].append(item)
    with query_tag("run.reliance.content"):
        if by_kind[MEMORY]:
            await _memory(org, namespace, by_kind[MEMORY], content, started_s)
        if by_kind[DOCUMENT]:
            await _documents(org, namespace, by_kind[DOCUMENT], content, label, ch)
        if by_kind[SKILL]:
            await _skills(org, namespace, by_kind[SKILL], content)
    for kind, served in by_kind.items():
        for item in served:
            if not item.revisions:
                content.count_none(_COVERAGE_KIND[kind])
                content.revisions[(kind, item.key)] = [RunRelianceRevision(match="none")]
    return content


# ----------------------------------------------------------------------- coverage


def _now_instants() -> Instants:
    return Instants("record", record_bound_ns(utc_now()), record_defaulted=True)


def reliance_coverage(
    namespace: str,
    items: Sequence[Reliance],
    *,
    kept: bool,
    truncated: bool,
    content: Content | None,
) -> Coverage:
    """The block of a `run.reliance` answer: receipts at `identified`, and every reason
    the list may be incomplete. `kept` is false when the namespace holds no receipt as
    old as the run's start: its receipts may never have been kept. An answer with no
    served item, or with reported items the record does not hold, lists `not_recorded`,
    so it is never complete. With `content`, the kinds read and what they left out."""
    gaps: list[Gap] = []
    if not kept:
        gaps.append(Gap(kind="receipts", reason="before_retained_history"))
    reported_alone = unrecorded(items)
    if reported_alone:
        gaps.append(Gap(kind="receipts", reason="not_recorded", count=reported_alone))
    elif not items:
        gaps.append(Gap(kind="receipts", reason="not_recorded"))
    if truncated:
        gaps.append(Gap(kind="receipts", reason="cut"))
    kinds = [_RECEIPTS]
    todays = ["access"]
    if content is not None:
        memory = kind_coverage("memory")
        if content.nearest:
            memory = KindCoverage(
                kind="memory",
                level="identified",
                reason="a revision is answered by the nearest retained version",
            )
        kinds += [memory, kind_coverage("documents"), kind_coverage("skills")]
        todays = ["access", "title", "tags"]
        if content.retention_window:
            gaps.append(
                Gap(kind="memory", reason="retention_window", count=content.retention_window)
            )
        read_kinds: tuple[Kind, ...] = ("memory", "documents", "skills")
        gaps += [
            Gap(kind=kind, reason="not_recorded", count=content.not_recorded[kind])
            for kind in read_kinds
            if content.not_recorded.get(kind)
        ]
        if content.pending:
            gaps.append(Gap(kind="memory", reason="pending"))
        gaps += [Gap(kind=kind, reason="cut") for kind in read_kinds if kind in content.cut]
    return build_coverage(
        _now_instants(),
        namespace=namespace,
        kinds=kinds,
        gaps=gaps,
        todays=todays,
        retention_days=None if content is None else content.retention_days,
        gap_phrases={"not_recorded": "a read left no receipt, or its revision is not retained"},
    )


def served_runs_coverage(namespace: str, *, cut: bool) -> Coverage:
    """The block of a `run.list` by served item: receipts at `identified`, and `cut`
    when the item's receipts name more runs than the list keeps."""
    return build_coverage(
        _now_instants(),
        namespace=namespace,
        kinds=[_RECEIPTS],
        gaps=[Gap(kind="receipts", reason="cut")] if cut else [],
        todays=["access"],
        retention_days=None,
    )
