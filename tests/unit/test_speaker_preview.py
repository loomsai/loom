"""`erasure.speaker_preview` over fakes of the knowledge, hold, decision and auth reads:
who may preview which namespaces, what is listed, what could not be checked, and what
the audit row keeps. CH-free."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz, sharing
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, HoldsUnreadableError, ValidationError
from server.core.principals import COLLECTION_PREFIX
from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
from server.erasure.app import speaker_preview as sp
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import Kind, Participant, Turn, TurnMap
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.speaker_text import paragraph_turn_map
from server.knowledge.store.documents import DocumentRow
from server.memory.app import speaker_decisions
from server.memory.app.speaker_decisions import FoundDecision
from server.operations.base import Role

ORG = "acme"
NOW = datetime(2026, 12, 1, tzinfo=UTC)
RESERVED = "acl-0123456789abcdef01234567"


def _auth(role: Role) -> AuthInfo:
    return AuthInfo(
        subject="dana", org=ORG, namespaces=("*",), roles=(role,), is_service_account=False
    )


NS_ADMIN = _auth(Role.ADMIN)
ORG_ADMIN = _auth(Role.ORG_ADMIN)
PLATFORM_ADMIN = AuthInfo(
    subject="root",
    org="other",
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=False,
)


@dataclass
class Doc:
    """One stored discussion document of the fake world."""

    ns: str
    uri: str
    title: str
    participants: list[tuple[str, str, str]]
    turns: list[tuple[str, int, str]]
    kind: Kind = "meeting"
    revision: int = 1
    deleted: bool = False
    sources: tuple[str, ...] = ("Weekly",)
    mapped: bool = True  # False: no turn map row, read back from its paragraphs
    older_sources: tuple[str, ...] = ()  # an older version's tags, which the head dropped

    def text(self) -> str:
        return "\n\n".join(f"{s}: {w}" for s, _r, w in self.turns)

    def turn_map(self) -> TurnMap:
        text, at, turns = self.text(), 0, []
        for i, (speaker, ref, words) in enumerate(self.turns):
            body = f"{speaker}: {words}"
            start = text.index(body, at)
            at = start + len(body)
            turns.append(Turn(i + 1, speaker, ref, None, None, None, start, at, "", None))
        return TurnMap(
            kind=self.kind,
            item_type="slack_thread" if self.kind == "chat" else "meeting_transcript",
            item_time=NOW,
            time_precision="turn",
            recording_start=None,
            recording_link="",
            topic="",
            participants=tuple(Participant(n, e, s) for n, e, s in self.participants),
            turns=tuple(turns),
            low_confidence=(),
            confidence_available=False,
        )

    def keys(self) -> tuple[str, ...]:
        return self.turn_map().speaker_keys() if self.mapped else ()

    def row(self) -> DocumentRow:
        item = "slack_thread" if self.kind == "chat" else "meeting_transcript"
        return DocumentRow(
            org=ORG,
            namespace=self.ns,
            source_uri=self.uri,
            doc_id=self.uri,
            title=self.title,
            content=self.text(),
            tags=[f"source:{s}" for s in self.sources],
            metadata=json.dumps(
                {
                    **(
                        {"source_kind": "slack"}
                        if self.kind == "chat"
                        else {"ingested_format": "transcript"}
                    ),
                    "source_item_type": item,
                    "source_modified_at": NOW.isoformat(),
                }
            ),
            version=self.revision,
            revision=self.revision,
            superseded_at=NOW if self.deleted else None,
            ingested_at=NOW,
        )

    def loaded(self) -> docs.LoadedDoc:
        turn_map = self.turn_map() if self.mapped else paragraph_turn_map(self.text())
        assert turn_map is not None
        return docs.LoadedDoc(
            source_uri=self.uri,
            row=self.row(),
            text=self.text(),
            turn_map=turn_map,
            tags=tuple(f"source:{s}" for s in self.sources),
            source_names=frozenset(self.sources),
            source_name=self.sources[0] if self.sources else "",
            item_type=json.loads(self.row().metadata)["source_item_type"],
            item_time=NOW,
        )


@dataclass
class World:
    """The fake stores and gates one test sets up."""

    docs: list[Doc] = field(default_factory=list)
    admin_of: set[str] = field(default_factory=lambda: {"eng"})
    hidden: list[str] = field(default_factory=list)
    readable: list[str] = field(default_factory=list)
    discussion: list[str] = field(default_factory=lambda: ["eng"])
    counts: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)
    titles: dict[str, list[docs.TitleHit]] = field(default_factory=dict)
    holds: dict[str, HeldSet] = field(default_factory=dict)
    holds_fail: bool = False
    tags_fail: bool = False
    decisions: list[FoundDecision] = field(default_factory=list)
    sources: docs.SpeakerSources = field(
        default_factory=lambda: docs.SpeakerSources(ORG, (), {}, {}, frozenset())
    )
    slack: docs.SlackResolution = field(default_factory=lambda: docs.SlackResolution({}))
    owed: dict[str, list[docs.OwedHead]] = field(default_factory=dict)
    owed_too_many: set[str] = field(default_factory=set)
    labels: list[docs.LabelCount] = field(default_factory=list)
    reads: list[tuple[str, str]] = field(default_factory=list)
    hidden_asked: int = 0
    active: int = 0
    most_active: int = 0

    def live(self, ns: str) -> list[Doc]:
        return [d for d in self.docs if d.ns == ns and not d.deleted]

    def gone(self, ns: str) -> list[Doc]:
        return [d for d in self.docs if d.ns == ns and d.deleted]


def _ids(**kw: Any) -> dict[str, Any]:
    return {"emails": [], "slack_user_ids": [], "speaker_names": [], **kw}


def _input(namespaces: list[str] | None = None, **kw: Any) -> ErasureSpeakerPreviewInput:
    ids = kw.pop("identifiers", None) or _ids(emails=["ana@acme.com"])
    return ErasureSpeakerPreviewInput(
        org=ORG, namespaces=namespaces or ["eng"], identifiers=ids, **kw
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def row_in_scope(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return ns in w.admin_of

    async def hidden_from(org: str) -> list[str]:
        w.hidden_asked += 1
        return list(w.hidden)

    async def readable(auth: Any, org: str) -> list[str]:
        return list(w.readable)

    async def discussion_namespaces(org: str, *, limit: int) -> list[str]:
        # The store's S0 leaves reserved names out (`not_reserved_sql`); so does the fake.
        w.reads.append(("S0", ""))
        return sorted(ns for ns in w.discussion if not ns.startswith("acl-"))[:limit]

    def matches(d: Doc, keys: list[str]) -> bool:
        return bool(set(d.keys()) & set(keys))

    async def namespaces_matching(org: str, namespaces: Any, keys: Any, *, limit: int) -> list[str]:
        w.reads.append(("S1m", ""))
        return sorted({d.ns for d in w.docs if d.ns in namespaces and matches(d, list(keys))})[
            :limit
        ]

    async def unchecked_counts_org(org: str, namespaces: Any) -> dict[str, Any]:
        return {ns: c for ns, c in w.counts.items() if ns in namespaces}

    async def titles_naming_org(
        org: str, namespaces: Any, needles: Any, *, limit_by: int
    ) -> dict[str, Any]:
        return {ns: hits for ns, hits in w.titles.items() if ns in namespaces}

    async def titles_naming(org: str, ns: str, needles: Any, *, limit: int) -> list[docs.TitleHit]:
        return []

    async def sources_of(org: str, namespaces: Any) -> docs.SpeakerSources:
        return w.sources

    async def resolve_slack_org(srcs: Any, emails: Any) -> docs.SlackResolution:
        return w.slack

    async def owed_heads(org: str, ns: str) -> list[docs.OwedHead]:
        if ns in w.owed_too_many:
            raise docs.OwedHeadsTooMany(ns)
        return w.owed.get(ns, [])

    async def candidate_uris(org: str, ns: str, keys: Any, *, limit: int) -> list[str]:
        w.reads.append(("S1", ns))
        return sorted(d.uri for d in w.live(ns) if matches(d, list(keys)))[:limit]

    async def deleted_candidate_uris(org: str, ns: str, keys: Any, *, limit: int) -> list[str]:
        w.reads.append(("S1d", ns))
        return sorted(d.uri for d in w.gone(ns) if matches(d, list(keys)))[:limit]

    async def candidate_count(org: str, ns: str, keys: Any, *, deleted: bool) -> int:
        w.reads.append(("S1c", ns))
        return sum(1 for d in (w.gone(ns) if deleted else w.live(ns)) if matches(d, list(keys)))

    async def pending_uris(org: str, ns: str, *, limit: int) -> list[Any]:
        w.reads.append(("S2", ns))
        return [
            docs.Pending(d.uri, d.revision, d.deleted)
            for d in w.docs
            if d.ns == ns and not d.mapped
        ][:limit]

    async def load_current(org: str, ns: str, uris: Any) -> dict[str, docs.LoadedDoc]:
        w.reads.append(("page", ns))
        w.active += 1
        w.most_active = max(w.most_active, w.active)
        await asyncio.sleep(0)
        w.active -= 1
        return {d.uri: d.loaded() for d in w.live(ns) if d.uri in uris}

    async def load_deleted(org: str, ns: str, uris: Any) -> dict[str, docs.LoadedDoc]:
        w.reads.append(("page", ns))
        return {d.uri: d.loaded() for d in w.gone(ns) if d.uri in uris}

    async def heads_of(org: str, ns: str, uris: Any) -> dict[str, docs.HeadLabel]:
        return {
            d.uri: docs.HeadLabel(d.title, d.revision, NOW, d.deleted)
            for d in w.docs
            if d.ns == ns and d.uri in uris
        }

    async def top_labels(org: str, ns: str, *, source_names: Any, per_source: int) -> set[str]:
        return {r.label for r in w.labels if r.source_tag.removeprefix("source:") in source_names}

    async def label_counts(org: str, ns: str, labels: Any) -> list[Any]:
        return [r for r in w.labels if r.label in labels]

    async def held_set(org: str, ns: str) -> HeldSet:
        if w.holds_fail:
            raise HoldsUnreadable("read failed")
        return w.holds.get(ns, HeldSet({}, {}))

    async def source_tags_of(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        # As the store reads them: the tags of the newest version (argMax by version).
        if w.tags_fail:
            raise HoldsUnreadable("tag read failed")
        out: dict[str, Any] = {}
        for d in w.docs:
            if d.ns == ns and d.uri in uris:
                versions = [(d.revision - 1, d.older_sources), (d.revision, d.sources)]
                out[d.uri] = (frozenset(max(versions)[1]), d.title)
        return out

    async def find_decisions(org: str, ns: str, runs: Any, **_: Any) -> list[FoundDecision]:
        return [f for f in w.decisions if f.source_uri in runs]

    async def citing_counts(org: str, ns: str, uris: Any, *, excluding: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", hidden_from)
    monkeypatch.setattr(sharing, "readable", readable)
    for name, fn in {
        "discussion_namespaces": discussion_namespaces,
        "namespaces_matching": namespaces_matching,
        "unchecked_counts_org": unchecked_counts_org,
        "titles_naming_org": titles_naming_org,
        "titles_naming": titles_naming,
        "sources_of": sources_of,
        "resolve_slack_org": resolve_slack_org,
        "owed_heads": owed_heads,
        "candidate_uris": candidate_uris,
        "deleted_candidate_uris": deleted_candidate_uris,
        "candidate_count": candidate_count,
        "pending_uris": pending_uris,
        "load_current": load_current,
        "load_deleted": load_deleted,
        "heads_of": heads_of,
        "top_labels": top_labels,
        "label_counts": label_counts,
    }.items():
        monkeypatch.setattr(docs, name, fn)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    monkeypatch.setattr(speaker_decisions, "find_decisions", find_decisions)
    monkeypatch.setattr(speaker_decisions, "citing_counts", citing_counts)
    return w


def _ana(ns: str = "eng", uri: str = "zoom://1/a", **kw: Any) -> Doc:
    """A transcript where Ana speaks by her email, and Ben names her."""
    return Doc(
        ns=ns,
        uri=uri,
        title=kw.pop("title", "Weekly planning"),
        participants=[("Ana Ruiz", "ana@acme.com", ""), ("Ben", "ben@acme.com", "")],
        turns=[
            ("Ana Ruiz", 0, "we ship the billing change on friday after the review"),
            ("Ben", 1, "thanks Ana Ruiz, agreed"),
            ("Ana R.", 0, "and the docs follow next week"),
        ],
        **kw,
    )


async def _preview(world: World, caller: AuthInfo | None = NS_ADMIN, **kw: Any) -> Any:
    return await sp.speaker_preview(_input(**kw), caller=caller)


# ============================================================
# Who may preview which namespaces
# ============================================================


async def test_a_namespace_admin_previews_their_namespace(world: World) -> None:
    world.docs = [_ana()]
    out = await _preview(world)
    [block] = out.namespaces
    [doc] = block.documents
    assert (doc.source_uri, doc.match_basis, doc.turns) == ("zoom://1/a", "email", 2)
    assert doc.matched_names == ["Ana Ruiz", "Ana R."]
    assert doc.selected_names == ["Ana Ruiz", "Ana R."]
    assert block.mentions == 1
    assert len(out.preview_sha256) == 64


async def test_a_caller_without_admin_is_refused(world: World) -> None:
    world.admin_of = set()
    with pytest.raises(AuthInsufficientError, match="Previewing an erasure needs admin on eng."):
        await _preview(world, caller=_auth(Role.VIEWER))


async def test_several_namespaces_need_an_org_admin(world: World) -> None:
    world.admin_of = {"eng", "ops"}
    with pytest.raises(
        AuthInsufficientError, match="Erasing across namespaces needs an org admin."
    ):
        await _preview(world, namespaces=["eng", "ops"])


async def test_every_namespace_for_an_org_admin_leaves_out_the_hidden_ones(world: World) -> None:
    world.discussion = ["eng", "r", "ops"]
    world.hidden = ["r"]
    world.docs = [_ana("eng"), _ana("r"), _ana("ops")]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert [b.namespace for b in out.namespaces] == ["eng", "ops"]
    assert out.unchecked_namespaces == []


async def test_an_org_admin_is_refused_a_hidden_restricted_namespace_by_name(world: World) -> None:
    world.admin_of, world.hidden = set(), ["r"]
    for named in (["r"], ["eng", "r"]):
        world.reads.clear()
        with pytest.raises(AuthInsufficientError, match="Previewing an erasure needs admin on r."):
            await _preview(world, caller=ORG_ADMIN, namespaces=named)
        assert not [r for r in world.reads if r[0] in ("S1", "S1m", "page")]


async def test_an_org_admin_who_administers_the_restricted_namespace_previews_it(
    world: World,
) -> None:
    world.admin_of, world.hidden = {"r"}, []
    world.docs = [_ana("r")]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["r"])
    assert [d.source_uri for d in out.namespaces[0].documents] == ["zoom://1/a"]


async def test_an_org_admin_is_refused_a_collection_it_may_not_read(world: World) -> None:
    collection = f"{COLLECTION_PREFIX}team"
    world.admin_of = set()
    with pytest.raises(AuthInsufficientError, match=f"needs admin on {collection}"):
        await _preview(world, caller=ORG_ADMIN, namespaces=[collection])
    world.readable = [collection]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=[collection])
    assert out.namespaces[0].namespace == collection


async def test_a_platform_admin_previews_any_collection(world: World) -> None:
    collection = f"{COLLECTION_PREFIX}team"
    world.admin_of = set()
    out = await _preview(world, caller=PLATFORM_ADMIN, namespaces=[collection])
    assert out.namespaces[0].namespace == collection


async def test_unknown_restricted_namespaces_refuse_the_org_wide_view(world: World) -> None:
    world.admin_of, world.hidden = set(), ["*"]
    with pytest.raises(AuthInsufficientError, match="needs admin on eng"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["eng"])
    with pytest.raises(AuthInsufficientError, match="namespace classification unavailable"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["*"])


async def test_a_namespace_admin_reads_no_org_wide_view(world: World) -> None:
    await _preview(world)
    assert world.hidden_asked == 0


async def test_a_reserved_namespace_is_never_searched_nor_named(world: World) -> None:
    world.discussion = ["eng", RESERVED]
    world.docs = [_ana("eng"), _ana(RESERVED)]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert RESERVED not in out.unchecked_namespaces
    with pytest.raises(AuthInsufficientError, match="reserved"):
        await _preview(world, caller=ORG_ADMIN, namespaces=[RESERVED])


async def test_past_500_namespaces_the_rest_are_unchecked(world: World) -> None:
    world.discussion = [f"ns{i:03d}" for i in range(501)]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert len(out.namespaces) == 500
    assert out.unchecked_namespaces == ["ns500"]
    assert out.truncated and out.leads_with_unchecked


@pytest.mark.parametrize(
    "carried",
    [
        {"earlier_revisions": {"eng": {"zoom://1/a": -1}}},
        {"earlier": {"eng": {"zoom://1/a": ["a" * 65]}}},
        {"earlier": {"eng": {"zoom://1/a": ["a" * 64] * 50_001}}},
        {"selection": {"eng": {"zoom://1/a": ["Ana"] * 201}}},
        {"selection": {"eng": {"zoom://1/a": ["A" * 1025]}}},
        {"selection": {"eng": {"z" * 2049: ["Ana"]}}},
    ],
)
def test_what_an_earlier_answer_carries_is_bounded(carried: dict[str, Any]) -> None:
    with pytest.raises(PydanticValidationError):
        _input(**carried)


async def test_past_10000_discussion_namespaces_the_caller_names_them(world: World) -> None:
    world.discussion = [f"ns{i:05d}" for i in range(10_001)]
    with pytest.raises(ValidationError, match="more than 10,000"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert not [r for r in world.reads if r[0] == "S1m"]


async def test_a_selection_naming_a_namespace_not_searched_is_refused(world: World) -> None:
    with pytest.raises(ValidationError, match="does not search"):
        await _preview(world, selection={"ops": {"zoom://1/a": []}})


# ============================================================
# What could not be checked
# ============================================================


async def test_nothing_matched_and_transcripts_without_emails_lead_with_the_gap(
    world: World,
) -> None:
    world.counts = {"eng": {"source:Weekly": {"no_emails": 412}}}
    world.sources = docs.SpeakerSources(
        ORG, (), {}, {("eng", "Weekly"): "recording"}, frozenset({("eng", "Weekly")})
    )
    out = await _preview(world)
    [u] = out.namespaces[0].unchecked
    assert (u.reason, u.documents, u.source_name) == ("no_participant_emails", 412, "Weekly")
    assert u.hint.startswith("Weekly (Zoom): 412 transcripts have no attendee emails because")
    assert out.leads_with_unchecked


async def test_a_mirrored_drive_source_is_one_line_with_no_count(world: World) -> None:
    world.sources = docs.SpeakerSources(ORG, (), {"eng": ("Team Drive",)}, {}, frozenset())
    out = await _preview(world)
    [u] = out.namespaces[0].unchecked
    assert (u.reason, u.documents, u.source_name) == ("mirrored_source", None, "Team Drive")
    assert out.leads_with_unchecked


async def test_a_transcript_with_no_map_is_counted_for_an_email_preview(world: World) -> None:
    world.counts = {"eng": {"source:Weekly": {"no_map": 2}}}
    world.docs = [replace(_ana(), mapped=False)]
    out = await _preview(world)
    assert out.namespaces[0].documents == []
    assert [(u.reason, u.documents) for u in out.namespaces[0].unchecked] == [
        ("no_participants_stored", 2)
    ]
    assert "the store no longer had it" in out.namespaces[0].unchecked[0].hint


async def test_a_zoom_app_without_the_participants_scope_is_named(world: World) -> None:
    """Such a credential stores no participant list, so its transcripts count as having
    none, and the line says why."""
    world.counts = {"eng": {"source:Weekly": {"no_participants": 3}}}
    world.sources = docs.SpeakerSources(
        ORG, (), {}, {("eng", "Weekly"): "recording"}, frozenset({("eng", "Weekly")})
    )
    out = await _preview(world)
    [u] = out.namespaces[0].unchecked
    assert (u.reason, u.documents) == ("no_participants_stored", 3)
    assert u.hint == (
        "Weekly (Zoom): 3 transcripts have no participant list because the app lacks the "
        "participants scope. Add the name as it appears in transcripts to search them."
    )
    # A head with no map yet may be waiting for its turn times instead.
    world.counts = {"eng": {"source:Weekly": {"no_participants": 3, "no_map": 1}}}
    [u] = (await _preview(world)).namespaces[0].unchecked
    assert u.documents == 4
    assert "(the app lacks the participants scope, or turn times are still being added)" in u.hint


async def test_a_names_preview_reads_the_paragraphs_of_an_unmapped_transcript(world: World) -> None:
    world.counts = {"eng": {"source:Weekly": {"no_map": 1}}}
    world.docs = [replace(_ana(), mapped=False)]
    out = await _preview(world, identifiers=_ids(speaker_names=["Ana Ruiz"]))
    [doc] = out.namespaces[0].documents
    assert (doc.match_basis, doc.turns) == ("name_only", 1)


async def test_slack_lines_follow_the_workspace_answer(world: World) -> None:
    world.counts = {"eng": {"source:general": {"chat": 7}}}
    for reason in ("slack_email_scope_missing", "slack_unreachable"):
        world.slack = docs.SlackResolution({"eng": ((), (docs.SlackMiss("general", reason),))})  # type: ignore[arg-type]
        out = await _preview(world)
        [u] = out.namespaces[0].unchecked
        assert (u.reason, u.documents) == (reason, 7)
        assert "ana@acme.com" not in u.hint


async def test_a_resolved_member_id_matches_slack_turns(world: World) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U0123ABC",)),), ())}
    )
    world.docs = [
        Doc(
            "eng",
            "slack://T1/C1/1.0",
            "#design",
            [("ana", "", "U0123ABC")],
            [("ana", 0, "the new layout ships today")],
            kind="chat",
            sources=("general",),
        )
    ]
    out = await _preview(world)
    [block] = out.namespaces
    assert [r.member_ids for r in block.resolved] == [["U0123ABC"]]
    assert [(d.match_basis, d.turns) for d in block.documents] == [("slack_id", 1)]


# ============================================================
# Documents, holds, decisions, titles
# ============================================================


async def test_a_held_document_names_its_holds(world: World) -> None:
    world.docs = [_ana(sources=("Weekly", "Archive"))]
    world.holds = {"eng": HeldSet({"Archive": (8,)}, {"zoom://1/a": (7,)})}
    out = await _preview(world)
    [doc] = out.namespaces[0].documents
    assert (doc.on_hold, doc.hold_ids) == (True, ["H-7", "H-8"])
    assert [(h.source_uri, h.hold_ids) for h in out.namespaces[0].held] == [
        ("zoom://1/a", ["H-7", "H-8"])
    ]


async def test_a_deleted_head_under_a_source_hold_is_held_and_restorable(world: World) -> None:
    world.docs = [_ana(deleted=True, sources=("a", "b"))]
    world.holds = {"eng": HeldSet({"b": (3,)}, {})}
    out = await _preview(world)
    [doc] = out.namespaces[0].documents
    assert (doc.deleted, doc.deleted_at is not None, doc.hold_ids) == (True, True, ["H-3"])


async def test_unreadable_holds_refuse_the_preview(world: World) -> None:
    world.docs, world.holds_fail = [_ana()], True
    with pytest.raises(HoldsUnreadableError, match="legal holds"):
        await _preview(world)


async def test_unreadable_source_tags_of_a_page_refuse_the_preview(world: World) -> None:
    """The hold set reads, then a page's head tags do not: the same retryable refusal,
    never a held document listed as erasable."""
    world.docs, world.tags_fail = [_ana()], True
    world.holds = {"eng": HeldSet({"Weekly": (2,)}, {})}
    with pytest.raises(HoldsUnreadableError, match="legal holds"):
        await _preview(world)


async def test_a_tag_an_older_version_carried_does_not_hold_the_head(world: World) -> None:
    world.docs = [_ana(revision=2, sources=("a",), older_sources=("b",))]
    world.holds = {"eng": HeldSet({"b": (3,)}, {})}
    block = (await _preview(world)).namespaces[0]
    [doc] = block.documents
    assert (doc.on_hold, doc.hold_ids, block.held) == (False, [], [])


async def test_a_label_of_the_persons_email_matches_is_suggested(world: World) -> None:
    world.docs = [_ana()]
    world.labels = [docs.LabelCount("source:Weekly", "name:ana r.", 37, "zoom://1/a")]
    out = await _preview(
        world, identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"])
    )
    [s] = out.namespaces[0].name_suggestions
    assert (s.label, [(x.name, x.items) for x in s.sources]) == ("Ana R.", [("Weekly", 37)])
    assert s.sample_turn == "and the docs follow next week"


async def test_a_similar_label_of_an_unchecked_source_is_suggested(world: World) -> None:
    """Nothing matches by email; the Zoom source holds transcripts with no emails, and a
    label there spelled like the person's name is offered, with its count and words."""
    world.counts = {"eng": {"source:Weekly": {"no_emails": 3}}}
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://9/x",
            title="Customer call",
            participants=[("Ana Ruíz", "", "")],
            turns=[("Ana Ruíz", 0, "the renewal is signed")],
        )
    ]
    world.labels = [
        docs.LabelCount("source:Weekly", "name:ana ruíz", 3, "zoom://9/x"),
        docs.LabelCount("source:Weekly", "name:ben", 9, "zoom://9/x"),
    ]
    out = await _preview(
        world, identifiers=_ids(emails=["ana.ruiz@acme.com"], speaker_names=["Ana Ruiz"])
    )
    [block] = out.namespaces
    assert block.documents == []
    [s] = block.name_suggestions
    assert (s.label, [(x.name, x.items) for x in s.sources]) == ("Ana Ruíz", [("Weekly", 3)])
    assert s.sample_turn == "the renewal is signed"


async def test_an_unchecked_upload_is_asked_for_suggestions_by_its_empty_tag(
    world: World,
) -> None:
    world.counts = {"eng": {"": {"no_map": 2}}}
    world.labels = [docs.LabelCount("", "name:ana r.", 2, "zoom://9/x")]
    world.docs = [
        Doc("eng", "zoom://9/x", "Upload", [], [("Ana R.", -1, "hello")], sources=(), mapped=False)
    ]
    out = await _preview(world)
    [s] = out.namespaces[0].name_suggestions
    assert (s.label, [(x.name, x.items) for x in s.sources]) == ("Ana R.", [("", 2)])


async def test_a_label_sampled_where_it_only_attends_reads_as_listed(world: World) -> None:
    """The sampled document lists the label as a participant who never speaks: the
    suggestion keeps the list's spelling and has no sample turn."""
    quiet = Doc(
        ns="eng",
        uri="zoom://2/q",
        title="Design review",
        participants=[("Ana Ruiz", "ana@acme.com", ""), ("Ben", "ben@acme.com", "")],
        turns=[("Ben", 1, "the cache stays")],
    )
    world.docs = [_ana(), quiet]
    world.labels = [docs.LabelCount("source:Weekly", "name:ana ruiz", 2, "zoom://2/q")]
    [s] = (await _preview(world)).namespaces[0].name_suggestions
    assert (s.label, s.sample_turn, s.sources[0].items) == ("Ana Ruiz", "", 2)


async def test_a_selection_narrows_the_turns_and_changes_are_answered(world: World) -> None:
    world.docs = [_ana()]
    first = await _preview(world)
    [doc] = first.namespaces[0].documents
    world.docs = [
        replace(_ana(), revision=2, turns=[*_ana().turns, ("Ana Ruiz", 0, "one more thing")])
    ]
    again = await _preview(
        world,
        selection={"eng": {"zoom://1/a": ["Ana Ruiz"]}},
        earlier={"eng": {"zoom://1/a": doc.turn_sha256s}},
        earlier_revisions={"eng": {"zoom://1/a": 1}},
    )
    [doc2] = again.namespaces[0].documents
    assert (doc2.selected_names, doc2.turns) == (["Ana Ruiz"], 2)
    assert again.namespaces[0].changes == ["Weekly planning: 1 new turn by this person"]
    assert again.preview_sha256 != first.preview_sha256


async def test_a_name_added_later_is_selected_where_the_selection_does_not_name_the_document(
    world: World,
) -> None:
    """An email preview matches "Ana Ruiz" by her email; "Ana R." speaks without one. With
    "Ana R." added, a document the selection does not name selects it, and a narrowed one
    keeps only the names it names that match there."""
    world.docs = [
        Doc(
            ns="eng",
            uri=uri,
            title="Weekly planning",
            participants=[("Ana Ruiz", "ana@acme.com", "")],
            turns=[("Ana Ruiz", 0, "we ship on friday"), ("Ana R.", -1, "docs follow")],
        )
        for uri in ("zoom://1/a", "zoom://1/b")
    ]
    first = await _preview(world)
    assert [d.selected_names for d in first.namespaces[0].documents] == [["Ana Ruiz"]] * 2
    again = await _preview(
        world,
        identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana R."]),
        selection={"eng": {"zoom://1/b": ["Ana Ruiz", "Ana R.", "Nobody Here"]}},
    )
    a, b = again.namespaces[0].documents
    assert (a.selected_names, a.turns) == (["Ana Ruiz", "Ana R."], 2)
    assert (b.selected_names, b.turns) == (["Ana Ruiz", "Ana R."], 2)


async def test_a_turn_a_name_added_selects_in_a_moved_document_is_not_new(world: World) -> None:
    """The transcript moved to revision 2 and "Ana R." was added since: her turn there is
    old, so the change says it is selected, never that she spoke again."""
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://1/a",
            title="Weekly planning",
            participants=[("Ana Ruiz", "ana@acme.com", "")],
            turns=[("Ana Ruiz", 0, "we ship on friday"), ("Ana R.", -1, "docs follow")],
        )
    ]
    first = await _preview(world)
    [doc] = first.namespaces[0].documents
    world.docs = [replace(world.docs[0], revision=2)]
    again = await _preview(
        world,
        identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana R."]),
        earlier={"eng": {"zoom://1/a": doc.turn_sha256s}},
        earlier_revisions={"eng": {"zoom://1/a": 1}},
    )
    assert again.namespaces[0].changes == [
        "Weekly planning: 1 more turn of this person is selected"
    ]


async def test_a_document_left_out_then_selected_at_its_revision_has_no_change(
    world: World,
) -> None:
    world.docs = [_ana()]
    first = await _preview(world, selection={"eng": {"zoom://1/a": []}})
    [doc] = first.namespaces[0].documents
    assert doc.turn_sha256s == []
    again = await _preview(
        world,
        earlier={"eng": {"zoom://1/a": doc.turn_sha256s}},
        earlier_revisions={"eng": {"zoom://1/a": doc.revision}},
    )
    assert again.namespaces[0].documents[0].turns == 2
    assert again.namespaces[0].changes == []


async def test_an_empty_selection_lists_the_document_left_out(world: World) -> None:
    world.docs = [_ana()]
    out = await _preview(world, selection={"eng": {"zoom://1/a": []}})
    [doc] = out.namespaces[0].documents
    assert (doc.selected_names, doc.turns, doc.turn_sha256s) == ([], 0, [])
    assert doc.matched_names == ["Ana Ruiz", "Ana R."]


def _decision(memory_id: str, ns: str, *, quoting: bool, frozen_by: str = "") -> FoundDecision:
    return FoundDecision(
        key=(ns, "agent", "-", "-", f"decision.{memory_id}"),
        memory_id=memory_id,
        outcome="ship on friday",
        source_uri="zoom://1/a",
        frozen_by=frozen_by,
        quoting=quoting,
        naming=not quoting,
    )


async def test_decisions_quoting_and_naming_are_listed_apart(world: World) -> None:
    world.docs = [_ana()]
    world.decisions = [
        _decision("m1", "eng", quoting=True, frozen_by="pinned"),
        _decision("m2", "eng", quoting=False),
    ]
    block = (await _preview(world)).namespaces[0]
    assert [(d.memory_id, d.frozen, d.frozen_by) for d in block.decisions_quoting] == [
        ("m1", True, "pinned")
    ]
    assert [d.memory_id for d in block.decisions_naming] == ["m2"]


async def test_a_decision_naming_on_one_page_and_quoting_on_a_later_one_is_quoting_only(
    world: World,
) -> None:
    world.docs = [_ana(uri=f"zoom://1/{i:02d}") for i in range(sp.PAGE + 1)]
    naming = replace(_decision("m1", "eng", quoting=False), source_uri="zoom://1/00")
    quoting = replace(_decision("m1", "eng", quoting=True), source_uri=f"zoom://1/{sp.PAGE:02d}")
    world.decisions = [naming, quoting]
    block = (await _preview(world)).namespaces[0]
    assert [d.memory_id for d in block.decisions_quoting] == ["m1"]
    assert block.decisions_naming == []


async def test_a_decision_outside_the_callers_namespaces_is_only_counted(world: World) -> None:
    world.docs = [_ana()]
    world.decisions = [_decision("m9", "repo", quoting=True)]
    block = (await _preview(world)).namespaces[0]
    assert (block.decisions_quoting, block.decisions_outside_scope) == ([], 1)
    assert "decision.m9" not in block.model_dump_json()
    world.admin_of = {"eng", "repo"}
    listed = (await _preview(world)).namespaces[0]
    assert [d.memory_id for d in listed.decisions_quoting] == ["m9"]


async def test_titles_that_name_the_person_are_listed_and_slack_keeps_its_own(world: World) -> None:
    world.titles = {
        "eng": [
            docs.TitleHit("zoom://1/x", "Interview: Ana Ruiz", "", ("source:Weekly",), "{}"),
            docs.TitleHit(
                "slack://T1/C9",
                "ana-ruiz-onboarding",
                "",
                (),
                json.dumps({"source_item_type": "slack_thread"}),
            ),
            docs.TitleHit("zoom://1/y", "Analytics review", "", (), "{}"),
        ]
    }
    out = await _preview(world, identifiers=_ids(speaker_names=["Ana Ruiz"]))
    titles = out.namespaces[0].titles_naming
    assert [(t.source_uri, t.matched_text, t.can_retitle) for t in titles] == [
        ("slack://T1/C9", "ana-ruiz", False),
        ("zoom://1/x", "Ana Ruiz", True),
    ]


async def test_identical_calls_hash_alike(world: World) -> None:
    world.docs = [_ana(), _ana(uri="zoom://1/b")]
    assert (await _preview(world)).preview_sha256 == (await _preview(world)).preview_sha256


async def test_past_1000_matches_the_rest_are_counted(world: World) -> None:
    world.docs = [_ana(uri=f"zoom://1/{i:04d}") for i in range(1001)]
    out = await _preview(world)
    assert len(out.namespaces[0].documents) == 1000
    assert out.namespaces[0].documents_more == 1
    assert out.truncated


async def test_every_match_past_the_cap_is_counted_not_only_the_one_read(world: World) -> None:
    world.docs = [_ana(uri=f"zoom://1/{i:04d}") for i in range(1005)]
    world.docs += [_ana(uri=f"zoom://2/{i:04d}", deleted=True) for i in range(3)]
    out = await _preview(world)
    assert len(out.namespaces[0].documents) == 1003
    assert out.namespaces[0].documents_more == 5
    assert ("S1c", "eng") in world.reads


async def test_heads_deleted_between_the_list_and_its_count_leave_no_negative_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1 read 1,001 heads; by S1c most were deleted, so the count is lower than the read:
    documents_more counts the one head read past the cap, never a negative number."""
    world.docs = [_ana(uri=f"zoom://1/{i:04d}") for i in range(1001)]

    async def candidate_count(org: str, ns: str, keys: Any, *, deleted: bool) -> int:
        return 0 if deleted else 3

    monkeypatch.setattr(docs, "candidate_count", candidate_count)
    out = await _preview(world)
    assert out.namespaces[0].documents_more == 1


async def test_a_list_under_the_cap_is_not_counted_again(world: World) -> None:
    world.docs = [_ana()]
    await _preview(world)
    assert not [r for r in world.reads if r[0] == "S1c"]


async def test_a_head_clickhouse_is_still_owed_is_listed_at_its_revision(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = replace(_ana(), revision=3)
    world.docs = [doc]
    world.owed = {"eng": [docs.OwedHead("zoom://1/a", 3, False, doc.keys())]}

    async def nothing(org: str, ns: str, keys: Any, *, limit: int) -> list[str]:
        return []  # ClickHouse holds revision 2, whose map does not name her

    monkeypatch.setattr(docs, "candidate_uris", nothing)
    out = await _preview(world)
    [listed] = out.namespaces[0].documents
    assert (listed.revision, listed.deleted) == (3, False)


async def test_an_owed_tombstone_is_listed_deleted(world: World) -> None:
    doc = replace(_ana(), revision=3, deleted=True)
    world.docs = [doc]
    world.owed = {"eng": [docs.OwedHead("zoom://1/a", 3, True, doc.keys())]}
    [listed] = (await _preview(world)).namespaces[0].documents
    assert listed.deleted


async def test_an_owed_head_without_the_persons_keys_is_not_listed(world: World) -> None:
    world.docs = [_ana()]
    world.owed = {"eng": [docs.OwedHead("zoom://1/z", 3, False, ("email:ben@acme.com",))]}
    out = await _preview(world)
    assert [d.source_uri for d in out.namespaces[0].documents] == ["zoom://1/a"]


async def test_past_1000_owed_heads_the_namespace_is_unchecked(world: World) -> None:
    world.docs = [_ana()]
    world.owed_too_many = {"eng"}
    out = await _preview(world)
    assert (out.namespaces, out.unchecked_namespaces, out.truncated) == ([], ["eng"], True)
    assert not [r for r in world.reads if r[0] == "page"]


async def test_a_namespace_with_no_match_reads_no_document(world: World) -> None:
    """Nor does an earlier answer that names it with no document make it a full block."""
    world.discussion = ["eng", "ops"]
    world.docs = [_ana("eng")]
    world.reads.clear()
    await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        selection={"ops": {}},
        earlier={"eng": {"zoom://1/a": []}, "ops": {}},
        earlier_revisions={"eng": {"zoom://1/a": 1}, "ops": {}},
    )
    assert ("S1", "eng") in world.reads
    assert not [r for r in world.reads if r[1] == "ops"]


async def test_namespaces_left_at_the_deadline_are_unchecked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.discussion = [f"ns{i}" for i in range(5)]
    # The deadline, then one reading a block: two blocks start before it passes.
    ticks = iter([0.0, 0.0, 0.0])
    monkeypatch.setattr(sp, "PREVIEW_CONCURRENCY", 1)
    out = await sp.speaker_preview(_input(["*"]), caller=ORG_ADMIN, clock=lambda: next(ticks, 99.0))
    assert [b.namespace for b in out.namespaces] == ["ns0", "ns1"]
    assert out.unchecked_namespaces == ["ns2", "ns3", "ns4"]
    assert out.truncated and out.leads_with_unchecked


async def test_namespace_blocks_run_at_most_four_at_once(world: World) -> None:
    world.discussion = [f"ns{i}" for i in range(9)]
    world.docs = [_ana(f"ns{i}") for i in range(9)]
    await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert 1 <= world.most_active <= sp.PREVIEW_CONCURRENCY


# ============================================================
# The audit row
# ============================================================


async def test_the_audit_subject_holds_counts_and_hashes_only(world: World) -> None:
    world.docs = [_ana()]
    request = _input(identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"]))
    out = await sp.speaker_preview(request, caller=NS_ADMIN)
    subject = sp.preview_audit_subject(request, out.model_dump())
    assert subject["identifiers"] == {"emails": 1, "slack_user_ids": 0, "speaker_names": 1}
    assert subject["documents"] == 1
    assert subject["preview_sha256"] == out.preview_sha256
    assert person_hash(ORG, "email", "ana@acme.com") in subject["person_sha256"]
    dumped = json.dumps(subject)
    assert "@" not in dumped and "Ana" not in dumped and "ana" not in dumped
    assert sp.preview_audit_namespace(request, out) == "eng"
    assert sp.preview_audit_namespace(_input(["*"]), out) == "-"
