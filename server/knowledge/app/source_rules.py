"""A served source's exclusion rules as the sync gate, governance and the set_rules op
read them, and what they match among the stored items (docs/architecture/source-governance.md).

A rule row this build does not read, or a rules read that fails, is `RulesUnreadable`:
the turn blocks and governance waits, never taking it for no rule.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from server.auth import machines
from server.clients.recording import PARTICIPANT_SCOPES, PARTICIPANTS_SCOPE_NAMED, zoom_token
from server.core import ch
from server.core.ch import sequential_reads
from server.core.errors import RuleUncheckableError
from server.knowledge.api.models_sources import RuleOut, RuleSample
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.discussion import ItemMeta, TurnMap
from server.knowledge.domain.removals import PRIVACY_REMOVAL_MIGRATION
from server.knowledge.domain.source_controls import Item, utc_instant
from server.knowledge.domain.source_profile import is_profile_kind
from server.knowledge.domain.source_rules import (
    FIELD_KINDS,
    MATCHED_CHARS,
    NOTE_CHARS,
    PART_KINDS,
    RULE_KINDS_MIGRATION,
    SAMPLE,
    SOURCE_RULES_MIGRATION,
    Matched,
    Rule,
    RuleSet,
    RulesUnreadable,
    TurnHeader,
    decode_rule,
    default_stored_item_meta,
    rule_number,
    stored_meta,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import discussion_turns
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_rules as store
from server.knowledge.store.source_governance import StoredItem
from server.memory.domain.lineage import item_time_of, item_type_of

log = logging.getLogger(__name__)

STORED_PAGE = 2000  # not a setting: addresses a page reads without content (~2 MB)
HOOK_PAGE = 500  # not a setting: a page of a kind with a stored-item builder (<= 8 MB)
CONTENT_HEAD = 4096  # not a setting: characters a builder reads of each document
PART_CONTENT_HEAD = 65_536  # not a setting: characters read for a part type's row

# How a stored document of a kind becomes the ItemMeta its rules are matched against,
# called as fn(uri=, title=, metadata=, content=, turn_map=): `content` its first
# CONTENT_HEAD characters, `turn_map` its map at the live revision with turns (None when
# that revision has none). A kind with no entry uses default_stored_item_meta. Either way
# the meta then takes what the copy's write recorded for the field rules (`stored_meta`).
StoredItemMeta = Callable[..., ItemMeta]
STORED_ITEM_META: dict[str, StoredItemMeta] = {"slack": slack_domain.stored_item_meta}


@dataclass(frozen=True, slots=True)
class StoredPartMetas:
    """A stored item of one of `item_types` stands for several items the turn judges one
    by one, so a rule other than `document` is matched against each part. `build` takes
    STORED_ITEM_META's keywords and answers () for an item without parts."""

    item_types: frozenset[str]
    build: Callable[..., tuple[ItemMeta, ...]]


STORED_PART_METAS: dict[str, StoredPartMetas] = {
    # A channel-day stands for its messages, as the turn's `_Drops` judges them.
    "slack": StoredPartMetas(
        item_types=frozenset({"slack_channel_day"}), build=slack_domain.stored_part_metas
    ),
}


# ======================================================================================
# Who takes rules
# ======================================================================================


async def require_rules_fleet(rules: Iterable[Rule] = ()) -> None:
    """A rule write is refused until every live replica runs the rules migration: a build
    before it would fetch an item a rule refuses. A write of a field rule (author, label,
    container, path prefix, length) waits for the later migration that reads those kinds:
    a build before it reads such a rule as unreadable and blocks the source."""
    field_rule = any(r.kind in FIELD_KINDS for r in rules)
    migration = RULE_KINDS_MIGRATION if field_rule else SOURCE_RULES_MIGRATION
    await machines.require_fleet(ch.get_client(), migration)


async def require_privacy_fleet() -> None:
    """A removal that records its reason and requester (a `document` rule, a source removed
    with its documents), and an exclusion of a mirrored source's copy, are refused until
    every live replica runs the migration that adds them: a build before it rewrites a
    rule row without them, reads the change as unreadable, does not count its removals as
    privacy removals and enforces no list or rule of a mirrored source."""
    await machines.require_fleet(ch.get_client(), PRIVACY_REMOVAL_MIGRATION)


async def require_participants_readable(credential: str) -> None:
    """A recording source's participant rule needs a credential that reads attendees:
    without it no listed instance can be checked."""
    token = await zoom_token(credential)
    if not token.scopes & PARTICIPANT_SCOPES:
        raise RuleUncheckableError(
            "This source cannot check attendees: its Zoom app lacks the participants read "
            f"scope ({PARTICIPANTS_SCOPE_NAMED}). Add the scope in Zoom, then rotate the "
            "credential.",
            missing_scope=PARTICIPANTS_SCOPE_NAMED,
        )


# ======================================================================================
# Reading rules
# ======================================================================================


def decoded(src: KnowledgeSource, rows: Sequence[Mapping[str, Any]]) -> tuple[RuleSet, list[str]]:
    """The readable rules of the source id among `rows` (by rule number) and the ids of
    those that do not decode. A profile row is no rule and adds no version."""
    rules: list[Rule] = []
    versions: list[tuple[str, int]] = []
    bad: list[str] = []
    for row in rows:
        if str(row.get("source_id") or "") != src.source_id:
            continue
        # The store's readers leave profile kinds out in SQL; a row read any other way is
        # still no rule.
        if is_profile_kind(str(row.get("kind") or "")):
            continue
        rule_id = str(row.get("rule_id") or "")
        versions.append((rule_id, int(row.get("version") or 0)))
        try:
            rules.append(decode_rule(row, source_kind=src.kind))
        except RulesUnreadable:
            bad.append(rule_id)
    rules.sort(key=lambda r: (rule_number(r.rule_id), r.rule_id))
    bad.sort(key=lambda r: (rule_number(r), r))
    return RuleSet(tuple(rules), tuple(sorted(versions)), src.kind), bad


async def stored_rules(src: KnowledgeSource) -> tuple[RuleSet, list[str]]:
    """The source's readable rules and the ids of those that do not decode: one
    statement. RulesUnreadable when the read fails."""
    try:
        with sequential_reads():  # a replica behind an op's write would answer the old rules
            rows = await store.read_active(src.org, src.namespace, [src.name])
    except Exception as e:  # a failed read is an unreadable rule: fail closed
        raise RulesUnreadable("the rules could not be read") from e
    return decoded(src, rows)


async def rules_of(src: KnowledgeSource) -> RuleSet:
    """The source's rules; RulesUnreadable when one does not decode or the read fails."""
    rules, bad = await stored_rules(src)
    if bad:
        raise RulesUnreadable(f"rules {', '.join(bad)} do not decode")
    return rules


async def rules_version(src: KnowledgeSource) -> int:
    """The newest version of the source's rule rows: one point read. RulesUnreadable when
    it fails."""
    try:
        with sequential_reads():
            return await store.rules_version(src.org, src.namespace, src.name)
    except Exception as e:  # an unread version could hide a new rule: fail closed
        raise RulesUnreadable("the rules version could not be read") from e


# ======================================================================================
# What list, inspect and set_rules answer of a source's rules
# ======================================================================================

UNREADABLE_KIND = "unreadable"


def _ints(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, int) and not isinstance(v, bool)}


def _kept_counts(sync_detail: Mapping[str, Any]) -> dict[str, int]:
    raw = sync_detail.get("kept_out")
    if not isinstance(raw, dict):
        return {}
    return {str(r): len(ids) for r, ids in raw.items() if isinstance(ids, dict)}


def rule_counts(rules: RuleSet, bad: Sequence[str]) -> dict[str, int]:
    """Active rules by kind, a rule this build cannot read as `unreadable`: served to
    every reader."""
    out: dict[str, int] = {}
    for kind in [*(r.kind for r in rules.rules), *(UNREADABLE_KIND for _ in bad)]:
        out[kind] = out.get(kind, 0) + 1
    return dict(sorted(out.items()))


def excluded_items(rules: RuleSet, sync_detail: Mapping[str, Any]) -> dict[str, int]:
    """Items each rule kind kept out of the current listing window (the sync state's
    `kept_out`): served to every reader."""
    kinds = {r.rule_id: r.kind for r in rules.rules}
    out: dict[str, int] = {}
    for reason, n in _kept_counts(sync_detail).items():
        if (kind := kinds.get(reason)) is not None and n:
            out[kind] = out.get(kind, 0) + n
    return dict(sorted(out.items()))


def rule_outs(
    rules: RuleSet,
    bad: Sequence[str],
    *,
    gov_detail: Mapping[str, Any],
    sync_detail: Mapping[str, Any],
    pending: Mapping[str, str],
) -> list[RuleOut]:
    """Every active rule with its counts and its pending change (`pending`: rule id →
    change id), by rule number; a rule this build cannot read as kind `unreadable` with
    no value. Namespace admins only."""
    removed = _ints(gov_detail.get("rule_removed"))
    kept = _kept_counts(sync_detail)
    unchecked = _ints(sync_detail.get("kept_unchecked"))
    out = [
        RuleOut(
            rule_id=r.rule_id,
            kind=r.kind,
            value=dict(r.value),
            note=r.note,
            created_by=r.created_by,
            created_at=r.created_at,
            removed=removed.get(r.rule_id, 0),
            excluded=kept.get(r.rule_id, 0),
            unchecked=unchecked.get(r.rule_id, 0),
            pending_change=pending.get(r.rule_id, ""),
        )
        for r in rules.rules
    ]
    out += [RuleOut(rule_id=rid, kind=UNREADABLE_KIND, value={}) for rid in bad]
    return sorted(out, key=lambda r: (rule_number(r.rule_id), r.rule_id))


# ======================================================================================
# What rules match among the stored items
# ======================================================================================


def item_of(stored: StoredItem) -> Item:
    """A stored item as a change's counts and candidates take it."""
    at = item_time_of(stored.metadata)
    return Item(
        stored.uri, utc_instant(at) if at is not None else None, item_type_of(stored.metadata)
    )


@dataclass(slots=True)
class StoredMatches:
    """Every map is keyed by Rule.rule_id: a stored rule's `r_<n>`, or for a rule of a
    set_rules call its provisional `add:<i>` until `keyed` moves it to the written id."""

    matches: dict[str, list[StoredItem]] = field(default_factory=dict)  # removed whole
    partial: dict[str, list[str]] = field(default_factory=dict)  # some parts match
    samples: dict[str, list[RuleSample]] = field(default_factory=dict)
    unchecked: dict[str, tuple[int, str]] = field(default_factory=dict)  # count, first reason
    total: int = 0  # stored items scanned
    next_after: str = ""  # where a scan `stop` cut resumes; '' when it ran to the end
    meeting_ids: dict[str, str] = field(default_factory=dict)  # a document rule's series

    def all_uris(self) -> set[str]:
        return {i.uri for items in self.matches.values() for i in items}

    def all_partial(self) -> set[str]:
        return {a for found in self.partial.values() for a in found}

    def keyed(self, ids: Mapping[str, str]) -> StoredMatches:
        """A copy whose entries under each key of `ids` sit under its value."""

        def move(d: Mapping[str, Any]) -> dict[str, Any]:
            return {ids.get(k, k): v for k, v in d.items()}

        return StoredMatches(
            move(self.matches),
            move(self.partial),
            move(self.samples),
            move(self.unchecked),
            self.total,
            self.next_after,
            move(self.meeting_ids),
        )

    def of_rule(self, rule: Rule) -> list[str]:
        return [i.uri for i in self.matches.get(rule.rule_id, [])]

    def of_rule_id(self, rule_id: str) -> list[StoredItem]:
        return list(self.matches.get(rule_id, []))

    def with_documents(
        self, docs: Sequence[Rule], copies: Mapping[str, StoredItem], *, kind: str
    ) -> StoredMatches:
        """A copy where each `document` rule matches its one live copy: no scan."""
        out = replace(
            self,
            matches=dict(self.matches),
            samples=dict(self.samples),
            meeting_ids=dict(self.meeting_ids),
        )
        for rule in docs:
            address = str(rule.value.get("address", ""))
            copy = copies.get(address)
            if copy is None:
                continue
            out.matches[rule.rule_id] = [copy]
            out.samples[rule.rule_id] = [
                _sample(copy, Matched("address", address[:MATCHED_CHARS]), None)
            ]
            if kind == "recording":
                out.meeting_ids[rule.rule_id] = domain.meeting_id_of(copy.metadata, copy.title)
        return out

    def _matched(self, rule_id: str, item: StoredItem, sample: RuleSample) -> None:
        self.matches.setdefault(rule_id, []).append(item)
        self._sampled(rule_id, sample)

    def _partly(self, rule_id: str, item: StoredItem, sample: RuleSample) -> None:
        self.partial.setdefault(rule_id, []).append(item.uri)
        self._sampled(rule_id, sample)

    def _sampled(self, rule_id: str, sample: RuleSample) -> None:
        found = self.samples.setdefault(rule_id, [])
        if len(found) < SAMPLE:
            found.append(sample)

    def _not_checked(self, rule_id: str, reason: str) -> None:
        count, first = self.unchecked.get(rule_id, (0, reason))
        self.unchecked[rule_id] = (count + 1, first)


def _sample(item: StoredItem, matched: Matched, meta: ItemMeta | None) -> RuleSample:
    first = (meta.topic or meta.first_line) if meta is not None else ""
    return RuleSample(
        title=item.title,
        first_line=first[:MATCHED_CHARS],
        item_time=item_time_of(item.metadata),
        matched_field=matched.field,
        matched_text=matched.text,
    )


def _needs_header(src: KnowledgeSource, rules: Sequence[Rule]) -> bool:
    """A participant rule, or a recording's title rule (its only field is the header's
    topic)."""
    return any(
        r.kind == "participant" or (r.kind == "title_contains" and src.kind == "recording")
        for r in rules
    )


async def stored_matches(
    src: KnowledgeSource,
    rules: Sequence[Rule],
    *,
    after: str = "",
    stop: Callable[[], bool] = lambda: False,
    limit: int | None = None,
) -> StoredMatches:
    """What `rules` match among the source's live copies, by address from `after`: per
    rule the items it removes whole, those it removes some parts of, the first SAMPLE
    samples and what it cannot decide. `stop()` is asked between pages, and the scan
    ends after the page that brings the items removed whole to `limit`; a cut scan
    answers `next_after`. One page statement, and one map or header read, a page."""
    # person-only: an admin's rule preview shows a sample's first line; a sweep serves none
    out = StoredMatches()
    if not rules:
        return out
    ruleset = RuleSet(tuple(rules), kind=src.kind)
    page = HOOK_PAGE if _hooked(src) else STORED_PAGE
    cursor = after
    while items := await gov_store.stored_items(
        src.org,
        *domain.home(src),
        after=cursor,
        page=page,
        **_content_read(src, ruleset),
    ):
        await _judge_page(src, ruleset, items, out)
        cursor = items[-1].uri
        if len(items) < page:
            break
        if stop() or (limit is not None and sum(map(len, out.matches.values())) >= limit):
            out.next_after = cursor
            break
    return out


async def copies_matched(
    src: KnowledgeSource, rules: Sequence[Rule], uris: Sequence[str]
) -> set[str]:
    """Those of `uris` whose live copy of the source one of `rules` removes whole, judged
    on the copy now as a sweep judges it. One copies read, and one map or header read,
    for each HOOK_PAGE of addresses."""
    # not served: only the addresses a rule removes whole leave it
    if not rules:
        return set()
    ruleset = RuleSet(tuple(rules), kind=src.kind)
    out = StoredMatches()
    wanted = sorted(set(uris))
    for start in range(0, len(wanted), HOOK_PAGE):
        copies = await gov_store.stored_copies(
            src.org,
            *domain.home(src),
            wanted[start : start + HOOK_PAGE],
            **_content_read(src, ruleset),
        )
        await _judge_page(src, ruleset, list(copies.values()), out)
    return out.all_uris()


def rewritten_meta(
    src: KnowledgeSource,
    *,
    uri: str,
    title: str,
    metadata: Mapping[str, Any],
    text: str,
    turn_map: TurnMap,
) -> ItemMeta:
    """The copy a rewrite stores past the gate (governance's retention cut of a chat
    thread) as a sweep judges it once stored (`_judge_page`): its kind's STORED_ITEM_META
    builder over the head of its text, with what its write recorded and its length."""
    meta = STORED_ITEM_META[src.kind](
        uri=uri, title=title, metadata=metadata, content=text[:CONTENT_HEAD], turn_map=turn_map
    )
    return stored_meta(meta, metadata, chars=len(text))


def _hooked(src: KnowledgeSource) -> bool:
    return src.kind in STORED_ITEM_META or src.kind in STORED_PART_METAS


def _content_read(src: KnowledgeSource, ruleset: RuleSet) -> dict[str, Any]:
    """What a copies read takes of each copy's content: its head for the kind's builders,
    and its length only for a length rule (the read scans the whole text)."""
    builder = STORED_ITEM_META.get(src.kind)
    parts = STORED_PART_METAS.get(src.kind)
    return {
        "content_head": CONTENT_HEAD if builder is not None else 0,
        "part_types": sorted(parts.item_types) if parts is not None else (),
        "part_head": PART_CONTENT_HEAD if parts is not None else 0,
        "with_chars": any(r.kind == "min_length" for r in ruleset.rules),
    }


async def _judge_page(
    src: KnowledgeSource, ruleset: RuleSet, items: Sequence[StoredItem], out: StoredMatches
) -> None:
    """Each item judged against `ruleset` on the meta the kind's builder makes of it (the
    default's without one): one map read for a kind with a builder, else one header read
    when a rule needs the meeting header."""
    if not items:
        return
    builder = STORED_ITEM_META.get(src.kind)
    parts = STORED_PART_METAS.get(src.kind)
    maps: Mapping[Any, TurnMap] = {}
    headers: Mapping[str, TurnHeader] = {}
    if _hooked(src):
        maps = await discussion_turns.turn_maps_many(
            src.org, [(src.namespace, i.uri, i.revision) for i in items], with_turns=True
        )
    elif _needs_header(src, ruleset.rules):
        headers = await gov_store.turn_headers(src.org, src.namespace, [i.uri for i in items])
    for item in items:
        out.total += 1
        hook = {
            "uri": item.uri,
            "title": item.title,
            "metadata": item.metadata,
            "content": item.content,
            "turn_map": maps.get((src.namespace, item.uri, item.revision)),
        }
        meta = stored_meta(
            builder(**hook)
            if builder is not None
            else default_stored_item_meta(
                uri=item.uri,
                title=item.title,
                metadata=item.metadata,
                header=headers.get(item.uri),
            ),
            item.metadata,
            chars=item.chars,
        )
        if parts is not None and item_type_of(item.metadata) in parts.item_types:
            _judge_parts(ruleset, item, meta, parts.build(**hook), out)
        else:
            _judge(ruleset, item, meta, out)


def _judge(ruleset: RuleSet, item: StoredItem, meta: ItemMeta, out: StoredMatches) -> None:
    for rule in ruleset.rules:
        _judge_one(ruleset, rule, item, meta, out)


def _judge_one(
    ruleset: RuleSet, rule: Rule, item: StoredItem, meta: ItemMeta, out: StoredMatches
) -> None:
    if (matched := ruleset.match(rule, meta)) is not None:
        out._matched(rule.rule_id, item, _sample(item, matched, meta))
    elif why := ruleset.why_unchecked(rule, meta):
        out._not_checked(rule.rule_id, why)


def _judge_parts(
    ruleset: RuleSet,
    item: StoredItem,
    meta: ItemMeta,
    parts: Sequence[ItemMeta],
    out: StoredMatches,
) -> None:
    """An item that stands for several: a rule of PART_KINDS on each part, every other
    rule on the item's own meta, as the gate judges a channel-day. No part decides
    nothing: unchecked, never "all match"."""
    for rule in ruleset.rules:
        if rule.kind not in PART_KINDS:
            _judge_one(ruleset, rule, item, meta, out)
            continue
        if not parts:
            out._not_checked(
                rule.rule_id, "no_author" if rule.kind == "author" else "no_participant_data"
            )
            continue
        hits = [(p, m) for p in parts if (m := ruleset.match(rule, p)) is not None]
        if hits:
            part, matched = hits[0]
            sample = _sample(item, matched, part)
            if len(hits) == len(parts):
                out._matched(rule.rule_id, item, sample)
            else:
                out._partly(rule.rule_id, item, sample)
            continue
        why = next((w for p in parts if (w := ruleset.why_unchecked(rule, p))), "")
        if not why and rule.kind == "title_contains" and item.content_cut:
            if any(p.first_line == "" for p in parts):
                why = "text_not_read"
        if why:
            out._not_checked(rule.rule_id, why)


# ======================================================================================
# A speaker erasure's retitle of document rules' notes
# ======================================================================================


def _cut_note(note: str) -> str:
    return note if len(note) <= NOTE_CHARS else note[: NOTE_CHARS - 1] + "…"


async def retitle_document_notes(
    org: str, namespace: str, retitle: Callable[[str, str], str | None]
) -> int:
    """Each active `document` rule's note: `retitle(address, note)` answers its new note,
    or None to keep it. A document rule's note is the excluded copy's title, and the copy
    is usually purged before a speaker erasure runs, so the note is the one place the
    title still names the person. Under the sources lease; at most three statements.
    Answers how many notes changed."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    async with source_ops.sources_lease(org, namespace):
        with sequential_reads():
            rows = await store.document_notes(org, namespace)
        changed: list[tuple[Mapping[str, Any], str]] = []
        for row in rows:
            address = domain.json_object(str(row.get("value") or "")).get("address")
            if not isinstance(address, str) or not address:
                continue  # no address to retitle by: kept
            note = str(row.get("note") or "")
            new = retitle(address, note)
            if new is None:
                continue
            new = _cut_note(new)
            if new != note:
                changed.append((row, new))
        if changed:
            await store.write_notes(org, namespace, changed)
    return len(changed)


__all__ = [
    "CONTENT_HEAD",
    "HOOK_PAGE",
    "PART_CONTENT_HEAD",
    "STORED_ITEM_META",
    "STORED_PAGE",
    "STORED_PART_METAS",
    "StoredItemMeta",
    "StoredMatches",
    "StoredPartMetas",
    "copies_matched",
    "decoded",
    "excluded_items",
    "item_of",
    "require_participants_readable",
    "require_privacy_fleet",
    "require_rules_fleet",
    "retitle_document_notes",
    "rewritten_meta",
    "rule_counts",
    "rule_outs",
    "rules_of",
    "rules_version",
    "stored_matches",
    "stored_rules",
]
