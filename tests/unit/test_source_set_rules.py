"""knowledge.source.set_rules against in-memory stores: a dry run counts, samples and
hashes and writes nothing; a rule that deletes needs the source's name and a live hash,
then opens an hour's pending change (a `document` rule deletes at once, deferred under a
hold); a removal needs the name and brings back what the rule kept out; a cancel removes
the rule and deletes nothing; and a rule written between the plan and the lease refuses
the confirm."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.core import ch
from server.core.errors import (
    BadConfigError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    RuleUncheckableError,
    ValidationError,
)
from server.knowledge.api.models_sources import KnowledgeSourceSetRulesInput
from server.knowledge.app import document_removals, source_controls, source_rules
from server.knowledge.app import source_governance as gov
from server.knowledge.app import source_set_rules as op
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.discussion import ItemMeta, TurnMap
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import PRIVACY_REMOVAL_MIGRATION, Decided
from server.knowledge.domain.slack import Person
from server.knowledge.domain.source_rules import RULE_KINDS_MIGRATION
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    mirror_uri,
    source_id_tag,
    stored_uri,
)
from server.memory.app import decision_lineage
from server.workers import pass_context
from tests.unit.source_governance_fake import NOW, ORG, Doc, GovWorld, sid

ADMIN = "human:ana@acme.com"
NAME = "board-calls"


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> GovWorld:
    world = GovWorld().install(monkeypatch)
    world.fleet = True  # type: ignore[attr-defined]
    world.addresses = {}  # type: ignore[attr-defined]  # value -> resolved address
    world.candidates_of = []  # type: ignore[attr-defined]
    world.scopes = {"meeting:read:list_past_participants:admin"}  # type: ignore[attr-defined]

    async def source_or_404(org: str, ns: str, name: str) -> KnowledgeSource:
        world._log("source", name)
        found = next((s for s in world.sources if (s.namespace, s.name) == (ns, name)), None)
        if found is None:
            raise NotFoundError("no source", reason="source_not_found")
        return found

    async def fleet_at(client: Any, migration: int) -> bool:
        return bool(world.fleet)  # type: ignore[attr-defined]

    async def removal_effects(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, int]]:
        world._log("removal effects")
        return {u: (1, 0) for u in uris}

    async def record_candidates(org: str, ns: str, uris: list[str], **kw: Any) -> None:
        assert kw["decided"] == Decided("rule")  # every change here is a rule's
        world.candidates_of.append((kw["change_id"], kw["rule_id"], list(uris)))  # type: ignore[attr-defined]

    async def addresses_in(
        org: str, ns: str, values: Any, *, src: KnowledgeSource | None = None
    ) -> dict[str, str | None]:
        world._log("document addresses")
        out: dict[str, str | None] = {}
        for v in values:
            at = stored_uri(src, v) if src is not None else v  # a mirrored copy's
            out[v] = world.addresses.get(v, at if at in world.docs else None)  # type: ignore[attr-defined]
        return out

    async def zoom_token(credential: str) -> Any:
        return SimpleNamespace(scopes=set(world.scopes))  # type: ignore[attr-defined]

    async def namespace_retention(org: str, ns: str) -> tuple[int, str]:
        return 0, ""

    for target, name, fn in [
        (source_ops, "_source_or_404", source_or_404),
        (source_ops, "document_addresses_in", addresses_in),
        (source_ops, "credential_of", lambda src, **_: "zoom-credential"),
        (machines, "fleet_at", fleet_at),
        (ch, "get_client", lambda: None),
        (decision_lineage, "removal_effects", removal_effects),
        (document_removals, "record_candidates", record_candidates),
        (source_rules, "zoom_token", zoom_token),
        (source_controls, "namespace_retention", namespace_retention),
        (source_controls, "writer_actor", lambda: ADMIN),
        (op, "writer_actor", lambda: ADMIN),
        (op, "utc_now", lambda: world.now),
    ]:
        monkeypatch.setattr(target, name, fn)
    return world


def call(**kw: Any) -> Any:
    body = KnowledgeSourceSetRulesInput(org=ORG, namespace="legal", name=NAME, **kw)
    return asyncio.run(op.handle_knowledge_source_set_rules(body))


def _title(text: str) -> dict[str, Any]:
    return {"kind": "title_contains", "value": {"text": text}}


def _drive(w: GovWorld) -> KnowledgeSource:
    src = w.source(NAME, kind="gdrive")
    for n, title in enumerate(["Salary review 2026", "Salary bands", "Roadmap"]):
        w.doc(src, f"https://drive/{n}", 3, item_type="other_document", title=title)
    return src


def _confirm(**kw: Any) -> Any:
    digest = call(dry_run=True, **kw).would_delete.preview_sha256
    return call(confirm=NAME, preview_sha256=digest, **kw)


def _written(w: GovWorld) -> int:
    return sum(s.startswith("insert") for s, _ in w.sent)


# ---- dry run ----


def test_a_dry_run_counts_samples_and_hashes_and_writes_nothing(w: GovWorld) -> None:
    _drive(w)
    out = call(add=[_title("salary")], dry_run=True)
    (preview,) = out.previews
    assert (preview.index, preview.kind, preview.matches) == (0, "title_contains", 2)
    assert [s.title for s in preview.sample] == ["Salary review 2026", "Salary bands"]
    assert preview.sample[0].matched_field == "title"
    assert preview.warnings == ["over_half"]  # 2 of 3 stored documents
    would = out.would_delete
    assert would.documents == 2 and len(would.preview_sha256) == 64
    assert would.decisions_deleted == 2 and not would.restorable
    assert not out.changed and _written(w) == 0 and w.rules == []


def test_a_preview_samples_at_most_twenty_matches(w: GovWorld) -> None:
    src = w.source(NAME, kind="gdrive")
    for n in range(21):
        w.doc(src, f"https://drive/{n:02}", 3, item_type="other_document", title=f"Salary {n}")
    (preview,) = call(add=[_title("salary")], dry_run=True).previews
    assert preview.matches == 21 and len(preview.sample) == 20


def test_a_speaker_name_rule_warns_that_it_matches_anyone_with_the_name(w: GovWorld) -> None:
    _drive(w)
    rule = {"kind": "participant", "value": {"speaker_name": "Ben"}}
    (preview,) = call(add=[rule], dry_run=True).previews
    assert "name_only" in preview.warnings and preview.matches == 0


def test_a_transcript_with_no_participant_data_is_unchecked(w: GovWorld) -> None:
    src = w.source(NAME, kind="gdrive")
    w.doc(src, "https://drive/t1", 3, title="Weekly sync transcript")
    rule = {"kind": "participant", "value": {"email": "ana@acme.com"}}
    out = call(add=[rule], dry_run=True)
    (preview,) = out.previews
    assert preview.matches == 0
    assert (preview.unchecked.count, preview.unchecked.reason) == (1, "no_participant_data")
    assert out.would_delete is None  # nothing to delete: no hash, no confirm


def test_a_recording_title_rule_matches_the_topic_of_the_turn_map_header(w: GovWorld) -> None:
    from server.knowledge.domain.source_rules import TurnHeader

    src = w.source(NAME)
    w.doc(
        src,
        "zoom://a",
        3,
        title="Meeting 123456789 2026-11-04 11:15 UTC",
        metadata={"topic": "Weekly 1:1"},
    )
    w.doc(src, "zoom://b", 3, title="Meeting 223456789 2026-11-04 11:15 UTC")
    w.headers["zoom://b"] = TurnHeader("Weekly 1:1", (), ())
    (preview,) = call(add=[_title("1:1")], dry_run=True).previews
    # Metadata's `topic` is never read; the header's is.
    assert preview.matches == 1 and preview.sample[0].matched_field == "topic"
    assert preview.unchecked.count == 1 and preview.unchecked.reason == "no_topic"


# ---- stored items that stand for several parts ----


def _parts(monkeypatch: pytest.MonkeyPatch, parts: dict[str, list[ItemMeta]]) -> None:
    """A part builder for gdrive's `slack_channel_day` items: each address's parts, ()
    for an address it does not know (no turn map at the item's revision)."""
    from server.knowledge.store import discussion_turns

    async def no_maps(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    def build(*, uri: str, **_: Any) -> tuple[ItemMeta, ...]:
        return tuple(parts.get(uri, ()))

    monkeypatch.setattr(discussion_turns, "turn_maps_many", no_maps)
    monkeypatch.setitem(
        source_rules.STORED_PART_METAS,
        "gdrive",
        source_rules.StoredPartMetas(frozenset({"slack_channel_day"}), build),
    )


def _part(uri: str, n: int, email: str, first_line: str = "a message") -> ItemMeta:
    return ItemMeta(
        item_id=f"{uri}#{n}",
        address=uri,
        item_type="slack_thread",
        item_time=NOW,
        title="",
        first_line=first_line,
        participant_emails=(email,),
        participants_known=True,
    )


def _days(w: GovWorld, *uris: str) -> KnowledgeSource:
    src = w.source(NAME, kind="gdrive")
    for uri in uris:
        w.doc(src, uri, 3, item_type="slack_channel_day", title=uri)
    return src


ANA = {"kind": "participant", "value": {"email": "ana@acme.com"}}


def test_parts_decide_a_match_a_partial_item_and_an_unchecked_one(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item some of whose parts match is removed whole, when one with no
    parts counts as a match, or when it moves the hash."""
    parts = {
        "day/a": [_part("day/a", 0, "ana@acme.com"), _part("day/a", 1, "ana@acme.com")]
        + [_part("day/a", 2, "ben@acme.com")],
        "day/b": [_part("day/b", n, "ana@acme.com") for n in range(2)],
    }
    _parts(monkeypatch, parts)
    _days(w, "day/a", "day/b", "day/c")  # day/c: no parts
    dry = call(add=[ANA], dry_run=True)
    (preview,) = dry.previews
    assert (preview.matches, preview.partial) == (1, 1)
    assert (preview.unchecked.count, preview.unchecked.reason) == (1, "no_participant_data")
    assert [(s.title, s.matched_field, s.matched_text) for s in preview.sample] == [
        ("day/a", "participant", "ana@acme.com"),
        ("day/b", "participant", "ana@acme.com"),
    ]
    assert "over_half" in preview.warnings  # 2 of 3 items, partial ones counted
    assert dry.would_delete.documents == 1
    digest = dry.would_delete.preview_sha256
    del w.docs["day/c"]  # an item with no parts is in no hash
    assert call(add=[ANA], dry_run=True).would_delete.preview_sha256 == digest
    parts["day/a"][2] = _part("day/a", 2, "ana@acme.com")  # day/a now matches whole
    again = call(add=[ANA], dry_run=True).would_delete
    assert again.documents == 2 and again.preview_sha256 != digest


def test_a_rule_whose_only_hits_are_partial_still_asks_and_opens_a_change(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _parts(monkeypatch, {"day/a": [_part("day/a", 0, "ana@acme.com"), _part("day/a", 1, "x@y.z")]})
    _days(w, "day/a")
    with pytest.raises(ValidationError) as e:
        call(add=[ANA])
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    (change,) = _confirm(add=[ANA]).pending_changes
    assert change.documents == 0 and w.removed() == []


def test_a_title_rule_on_parts_past_the_read_head_is_unchecked(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _parts(monkeypatch, {"day/a": [_part("day/a", 0, "x@y.z"), _part("day/a", 1, "x@y.z", "")]})
    _days(w, "day/a")
    w.docs["day/a"].content_cut = True
    (preview,) = call(add=[_title("salary")], dry_run=True).previews
    assert preview.matches == preview.partial == 0
    assert (preview.unchecked.count, preview.unchecked.reason) == (1, "text_not_read")


# ---- refusals ----


def _slack_scopes(monkeypatch: pytest.MonkeyPatch, scopes: str) -> list[str]:
    """auth.test answering `scopes` for the stored token; each token it was asked for."""
    from server.clients import slack

    asked: list[str] = []

    async def auth_test(token: str) -> slack.SlackAuth:
        asked.append(token)
        return slack.SlackAuth("T0123ABCD", "https://acme.slack.com/", frozenset(scopes.split(",")))

    monkeypatch.setattr(slack, "auth_test", auth_test)
    monkeypatch.setattr(slack, "parse_credential", lambda credential: credential)
    return asked


def test_a_slack_source_takes_thread_and_slack_id_rules_with_no_scope_check(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _slack_scopes(monkeypatch, "channels:history,channels:read")
    w.source(NAME, kind="slack")
    thread = {
        "kind": "thread",
        "value": {"channel_id": "C0123ABCD", "thread_ts": "1733234567.000100"},
    }
    person = {"kind": "participant", "value": {"slack_user_id": "U0000ANA1"}}
    out = call(add=[thread, person])
    assert sorted(r.kind for r in out.rules) == ["participant", "thread"]
    assert asked == []
    with pytest.raises(BadConfigError) as e:
        call(add=[{"kind": "meeting", "value": {"meeting_id": "12345678901"}}], dry_run=True)
    assert e.value.to_detail()["reason"] == "rule_kind"


@pytest.mark.parametrize(
    ("value", "scopes", "missing", "by"),
    [
        (
            {"email": "ana@acme.com"},
            "channels:history,channels:read,users:read",
            "users:read.email",
            "email address",
        ),
        (
            {"email": "ana@acme.com"},
            "channels:history,channels:read",
            "users:read",
            "email address",
        ),
        ({"speaker_name": "Ana"}, "channels:history,channels:read", "users:read", "name"),
    ],
)
def test_a_slack_rule_by_email_or_name_needs_the_scope_that_reads_it(
    w: GovWorld,
    monkeypatch: pytest.MonkeyPatch,
    value: dict[str, str],
    scopes: str,
    missing: str,
    by: str,
) -> None:
    asked = _slack_scopes(monkeypatch, scopes)
    w.source(NAME, kind="slack")
    with pytest.raises(RuleUncheckableError) as e:
        call(add=[{"kind": "participant", "value": value}], dry_run=True)
    assert e.value.to_detail()["missing_scope"] == missing
    assert f"cannot check people by {by}" in e.value.message
    assert asked == ["zoom-credential"]  # the stored credential
    _slack_scopes(monkeypatch, "channels:history,channels:read,users:read,users:read.email")
    assert call(add=[{"kind": "participant", "value": value}]).rules


def test_a_token_slack_refuses_at_the_scope_check_is_credential_refused(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients import slack

    async def auth_test(token: str) -> slack.SlackAuth:
        raise slack.CredentialRefused("auth.test: http_401", status=401)

    monkeypatch.setattr(slack, "auth_test", auth_test)
    monkeypatch.setattr(slack, "parse_credential", lambda credential: credential)
    w.source(NAME, kind="slack")
    with pytest.raises(ValidationError) as e:
        call(add=[{"kind": "participant", "value": {"email": "ana@acme.com"}}], dry_run=True)
    assert e.value.extra["code"] == "CREDENTIAL_REFUSED"
    assert w.rules == []


@pytest.mark.parametrize("kind", ["slack", "recording"])
def test_a_stored_credential_that_no_longer_opens_says_rotate_it(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when an undecryptable credential reaches the vendor as '' and is answered
    as the vendor's refusal, or when a rule that reads nothing with it is refused."""
    asked = _slack_scopes(monkeypatch, "channels:history,channels:read,users:read")
    monkeypatch.setattr(source_ops, "credential_of", lambda src, **_: "")
    w.source(NAME, kind=kind)
    person = {"kind": "participant", "value": {"email": "ana@acme.com"}}
    with pytest.raises(ValidationError) as e:
        call(add=[person], dry_run=True)
    assert e.value.extra["code"] == "CREDENTIAL_REFUSED"
    assert "rotate it first" in e.value.message and asked == []
    if kind == "slack":
        by_id = {"kind": "participant", "value": {"slack_user_id": "U0000ANA1"}}
        assert [r.kind for r in call(add=[by_id]).rules] == ["participant"]


# ---- stored Slack days, judged message by message ----

TEAM, CID = "T0123ABCD", "C0123ABCD"
ANA_ID, BEN_ID = "U0123ABCD", "U0123ABCE"
PEOPLE = {
    ANA_ID: Person(ANA_ID, "Ana Lima", "ana@acme.com"),
    BEN_ID: Person(BEN_ID, "Ben Ode", "ben@acme.com"),
}
DAY_AT = NOW - timedelta(days=3)


def _slack_day(w: GovWorld, src: KnowledgeSource, day: int, *authors: str) -> tuple[str, TurnMap]:
    """A stored channel-day of `authors`' messages, as the turn writes it; its turn map."""
    at = DAY_AT + timedelta(days=day)
    messages = [
        {"type": "message", "ts": slack_domain.ts_of(at + timedelta(minutes=n)), "user": who}
        | {"text": f"message {n}"}
        for n, who in enumerate(authors)
    ]
    rendered = slack_domain.render(
        messages,
        item_type="slack_channel_day",
        channel_id=CID,
        channel_name="design",
        team_url="https://acme.slack.com/",
        thread_ts="",
        people=PEOPLE,
    )
    assert rendered is not None
    uri = slack_domain.day_address(TEAM, CID, at.date())
    metadata = {
        "source_team_id": TEAM,
        "source_channel_id": CID,
        "source_channel_name": "design",
        "source_modified_at": at.isoformat(),
    }
    w.doc(src, uri, 3 - day, item_type="slack_channel_day", title=uri, metadata=metadata)
    return uri, rendered.turn_map


def _slack_maps(monkeypatch: pytest.MonkeyPatch, maps: dict[str, TurnMap]) -> None:
    """The turn maps the store holds, by address; none for an address not in `maps`."""
    from server.knowledge.store import discussion_turns

    async def turn_maps_many(org: str, keys: Any, **_: Any) -> dict[Any, TurnMap]:
        return {k: maps[k[1]] for k in keys if k[1] in maps}

    monkeypatch.setattr(discussion_turns, "turn_maps_many", turn_maps_many)


def test_stored_slack_days_are_judged_by_their_messages_and_the_sweep_removes_a_whole_one(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day some of whose messages match is removed whole, when a day with no
    turn map counts as a match, or when the dry run's hash does not move as a day's
    messages do."""
    _slack_scopes(monkeypatch, "channels:history,channels:read,users:read,users:read.email")
    src = w.source(NAME, kind="slack")
    a, a_map = _slack_day(w, src, 0, ANA_ID, ANA_ID, BEN_ID)
    b, b_map = _slack_day(w, src, 1, ANA_ID, ANA_ID)
    c, _ = _slack_day(w, src, 2, ANA_ID)  # no turn map stored
    maps = {a: a_map, b: b_map}
    _slack_maps(monkeypatch, maps)
    ana = {"kind": "participant", "value": {"email": "ana@acme.com"}}
    dry = call(add=[ana], dry_run=True)
    (preview,) = dry.previews
    assert (preview.matches, preview.partial) == (1, 1)
    assert (preview.unchecked.count, preview.unchecked.reason) == (1, "no_participant_data")
    assert {s.title for s in preview.sample} == {a, b}
    assert dry.would_delete.documents == 1
    digest = dry.would_delete.preview_sha256
    _, maps[a] = _slack_day(w, src, 0, ANA_ID, ANA_ID, ANA_ID)  # day A now hers alone
    again = call(add=[ana], dry_run=True).would_delete
    assert again.documents == 2 and again.preview_sha256 != digest
    maps[a] = a_map
    rule_id = w.rule(src, "participant", ana["value"])
    w.change(src, "pc_1", cause="rule", next_={"rule_id": rule_id})
    w.changes[-1]["rule_id"] = rule_id
    pass_context.begin(gov.WORKER)
    try:
        asyncio.run(gov.run_once(stop_at=time.monotonic() + 300, reads=gov.PassReads()))
    finally:
        pass_context.clear()
    assert w.removed() == [b] and w.live(src) == sorted([a, c])


def test_stored_slack_days_take_an_author_rule_per_message_and_a_channel_rule_whole(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slack_scopes(monkeypatch, "channels:history,channels:read")
    src = w.source(NAME, kind="slack")
    a, a_map = _slack_day(w, src, 0, ANA_ID, BEN_ID)
    b, b_map = _slack_day(w, src, 1, BEN_ID)
    _slack_maps(monkeypatch, {a: a_map, b: b_map})
    ben = {"kind": "author", "value": {"author_id": BEN_ID.lower()}}
    (by_ben,) = call(add=[ben], dry_run=True).previews
    assert (by_ben.matches, by_ben.partial) == (1, 1)
    assert {s.matched_text for s in by_ben.sample} == {BEN_ID}
    channel = {"kind": "container", "value": {"container_id": CID}}
    (in_channel,) = call(add=[channel], dry_run=True).previews
    assert (in_channel.matches, in_channel.partial) == (2, 0)
    assert in_channel.sample[0].matched_field == "container"


def _slack_thread(
    w: GovWorld, src: KnowledgeSource, day: int, *writers: str, cut: int = 0
) -> tuple[str, TurnMap]:
    """A stored thread of `writers`' messages, the first its parent (a `B…` writer a
    bot), as the turn writes it with its first `cut` messages past retention left out;
    its turn map."""
    at = DAY_AT + timedelta(days=day)
    ts = slack_domain.ts_of(at)
    messages = [
        {"type": "message", "ts": slack_domain.ts_of(at + timedelta(minutes=n)), "thread_ts": ts}
        | {"text": f"message {n}"}
        | ({"user": who} if who.startswith("U") else {"bot_id": who, "username": "Deploys"})
        for n, who in enumerate(writers)
    ]
    rendered = slack_domain.render(
        messages[cut:],
        item_type="slack_thread",
        channel_id=CID,
        channel_name="design",
        team_url="https://acme.slack.com/",
        thread_ts=ts,
        people=PEOPLE,
        starter=messages[0],
    )
    assert rendered is not None
    uri = slack_domain.thread_address(TEAM, CID, ts)
    metadata = {
        "source_team_id": TEAM,
        "source_channel_id": CID,
        "source_channel_name": "design",
        "source_thread_ts": ts,
    }
    w.doc(src, uri, 3 - day, item_type="slack_thread", title=uri, metadata=metadata)
    return uri, rendered.turn_map


def test_a_stored_thread_whose_parent_the_cut_left_out_has_no_starter_to_judge(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bot author rule's preview counts a thread a person started because
    retention's cut left a bot's reply first: who started it is not known (`no_author`),
    while a thread a bot started is counted."""
    _slack_scopes(monkeypatch, "channels:history,channels:read")
    src = w.source(NAME, kind="slack")
    by_bot, by_bot_map = _slack_thread(w, src, 0, "B0000BOT1", ANA_ID)
    by_ana, by_ana_map = _slack_thread(w, src, 1, ANA_ID, "B0000BOT1", BEN_ID, cut=1)
    _slack_maps(monkeypatch, {by_bot: by_bot_map, by_ana: by_ana_map})
    bots = {"kind": "author", "value": {"non_human": "true"}}
    (preview,) = call(add=[bots], dry_run=True).previews
    assert (preview.matches, [s.title for s in preview.sample]) == (1, [by_bot])
    assert (preview.unchecked.count, preview.unchecked.reason) == (1, "no_author")


def test_a_short_title_names_its_entry(w: GovWorld) -> None:
    _drive(w)
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary"), _title("ab")], dry_run=True)
    detail = e.value.to_detail()
    assert (detail["reason"], detail["index"]) == ("title_short", 1)
    assert e.value.message.startswith("add[1]: ")


def test_the_hundred_and_first_rule_is_refused(w: GovWorld) -> None:
    src = _drive(w)
    for n in range(100):
        w.rule(src, "title_contains", {"text": f"topic {n:03}"})
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary")], dry_run=True)
    assert e.value.to_detail()["reason"] == "rule_limit"


def test_profile_rows_count_toward_no_rule_limit(w: GovWorld) -> None:
    src = _drive(w)
    for n in range(100):
        w.profile_row(src, "reference", f"p_reference_{n}")
    out = call(add=[_title("salary")], dry_run=True)
    assert out.previews[0].matches == 2 and out.rules == []


def test_a_zoom_participant_rule_needs_the_participants_scope(w: GovWorld) -> None:
    w.source(NAME)
    w.scopes = set()  # type: ignore[attr-defined]
    rule = {"kind": "participant", "value": {"email": "ana@acme.com"}}
    with pytest.raises(RuleUncheckableError) as e:
        call(add=[rule], dry_run=True)
    assert e.value.to_detail()["code"] == "RULE_UNCHECKABLE"
    assert e.value.to_detail()["missing_scope"] in e.value.message


def test_an_unknown_rule_id_is_not_found(w: GovWorld) -> None:
    _drive(w)
    with pytest.raises(NotFoundError) as e:
        call(remove=["r_9"], dry_run=True)
    assert e.value.to_detail()["reason"] == "rule_not_found"


def test_set_rules_cannot_remove_a_profile_row(w: GovWorld) -> None:
    w.profile_row(_drive(w), "reference", "p_reference_a")
    with pytest.raises(NotFoundError) as e:
        call(remove=["p_reference_a"], confirm=NAME)
    assert e.value.to_detail()["reason"] == "rule_not_found"
    assert [r["state"] for r in w.rules] == ["active"]


def test_a_write_waits_for_every_replica_to_read_rules(w: GovWorld) -> None:
    _drive(w)
    w.fleet = False  # type: ignore[attr-defined]
    with pytest.raises(OverloadedError) as e:
        call(add=[_title("roadmap")])
    assert e.value.to_detail().get("retry_after_s") == 30
    assert call(add=[_title("roadmap")], dry_run=True).previews[0].matches == 1


# ---- field rules ----


def _length(chars: int) -> dict[str, Any]:
    return {"kind": "min_length", "value": {"chars": str(chars)}}


def _transcripts(w: GovWorld) -> KnowledgeSource:
    """A recording source with three short transcripts, two long ones and one whose
    length the read does not say."""
    src = w.source(NAME, kind="recording")
    for n, chars in enumerate([40, 1200, 90, 5000, 10, None]):
        w.doc(src, f"zoom://calls/{n}", 3, title=f"Call {n}").chars = chars
    return src


def test_a_length_rule_previews_the_copies_it_removes_from_their_length(w: GovWorld) -> None:
    _transcripts(w)
    out = call(add=[_length(100)], dry_run=True)
    (preview,) = out.previews
    assert (preview.kind, preview.matches) == ("min_length", 3)
    assert [(s.matched_field, s.matched_text) for s in preview.sample] == [
        ("length", "40"),
        ("length", "90"),
        ("length", "10"),
    ]
    assert (preview.unchecked.count, preview.unchecked.reason) == (1, "no_chars")
    assert out.would_delete.documents == 3 and not out.changed and w.rules == []


def test_a_field_rule_waits_for_every_build_that_reads_its_kind(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a field rule is saved while a live build would read it as unreadable
    and block the source, or when the wait refuses a dry run or another kind's rule."""
    _transcripts(w)
    asked: list[int] = []

    async def fleet_at(client: Any, migration: int) -> bool:
        asked.append(migration)
        return migration != RULE_KINDS_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    with pytest.raises(OverloadedError) as e:
        _confirm(add=[_length(100)])
    detail = e.value.to_detail()
    assert (detail["reason"], detail.get("retry_after_s")) == ("rollout_incomplete", 30)
    assert RULE_KINDS_MIGRATION in asked and w.rules == [] and _written(w) == 0
    assert call(add=[_length(100)], dry_run=True).previews[0].matches == 3
    assert call(add=[_title("standup")]).changed  # no field rule: no wait


def test_a_length_rule_is_saved_only_with_its_name_and_a_live_hash(w: GovWorld) -> None:
    src = _transcripts(w)
    with pytest.raises(ValidationError) as e:
        call(add=[_length(100)])
    assert e.value.extra["code"] == "CONFIRM_REQUIRED" and w.rules == []
    digest = call(add=[_length(100)], dry_run=True).would_delete.preview_sha256
    w.doc(src, "zoom://calls/9", 1, title="Call 9").chars = 5
    with pytest.raises(PreconditionFailedError) as stale:
        call(add=[_length(100)], confirm=NAME, preview_sha256=digest)
    assert stale.value.extra["reason"] == "preview_stale"
    assert stale.value.extra["would_delete"]["documents"] == 4 and w.rules == []
    out = _confirm(add=[_length(100)])
    (change,) = out.pending_changes
    assert change.documents == 4 and out.rules[0].kind == "min_length"
    assert out.rules[0].value == {"chars": "100"}
    cancelled = call(cancel_pending=change.id)
    assert cancelled.rules == [] and w.removed() == []


# ---- confirm ----


def test_a_deleting_rule_without_its_name_answers_the_counts(w: GovWorld) -> None:
    _drive(w)
    with pytest.raises(ValidationError) as e:
        call(add=[_title("salary")])
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert e.value.extra["would_delete"]["documents"] == 2
    with pytest.raises(PreconditionFailedError) as stale:
        call(add=[_title("salary")], confirm=NAME)  # the name, but no hash
    assert stale.value.extra["reason"] == "preview_stale"
    assert w.rules == [] and _written(w) == 0


def test_a_confirmed_rule_is_saved_and_its_matches_wait_an_hour(w: GovWorld) -> None:
    _drive(w)
    out = _confirm(add=[_title("salary")])
    assert out.changed and [p.rule_id for p in out.previews] == ["r_1"]
    (change,) = out.pending_changes
    assert (change.id, change.documents) == ("pc_1", 2)
    assert change.deletes_at == NOW + timedelta(hours=1)
    assert w.candidates_of == [("pc_1", "r_1", ["https://drive/0", "https://drive/1"])]  # type: ignore[attr-defined]
    assert [r.rule_id for r in out.rules] == ["r_1"] and out.rules[0].pending_change == "pc_1"
    assert w.removed() == []  # nothing deleted before the hour


def test_a_rule_with_no_match_saves_without_a_confirm(w: GovWorld) -> None:
    _drive(w)
    out = call(add=[_title("budget")])
    assert out.changed and out.pending_changes == [] and out.previews[0].rule_id == "r_1"
    again = call(add=[_title("Budget")])  # the same rule: nothing written
    assert not again.changed and again.previews[0].rule_id == "r_1"


def test_a_hash_from_before_a_new_match_is_stale(w: GovWorld) -> None:
    src = _drive(w)
    digest = call(add=[_title("salary")], dry_run=True).would_delete.preview_sha256
    w.doc(src, "https://drive/9", 1, item_type="other_document", title="Salary memo")
    with pytest.raises(PreconditionFailedError) as e:
        call(add=[_title("salary")], confirm=NAME, preview_sha256=digest)
    assert e.value.extra["would_delete"]["documents"] == 3 and w.rules == []


def test_a_rule_written_between_the_plan_and_the_lease_refuses_the_confirm(w: GovWorld) -> None:
    src = _drive(w)
    digest = call(add=[_title("salary")], dry_run=True).would_delete.preview_sha256

    def after_plan() -> None:  # the second read, the one under the lease, sees a new rule
        w.before["read rules"] = lambda: w.rule(src, "title_contains", {"text": "roadmap"})

    w.before["read rules"] = after_plan
    with pytest.raises(PreconditionFailedError) as e:
        call(add=[_title("salary")], confirm=NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"
    assert [r["rule_id"] for r in w.rules] == ["r_1"]  # only the concurrent writer's
    assert w.count("insert changes") == 0


def test_a_document_rule_deletes_at_once_and_opens_no_change(w: GovWorld) -> None:
    _drive(w)
    w.addresses["https://drive.google.com/file/d/2/view"] = "https://drive/2"  # type: ignore[attr-defined]
    doc = {"kind": "document", "value": {"address": "https://drive.google.com/file/d/2/view"}}
    dry = call(add=[doc], dry_run=True)
    assert dry.would_delete.documents == 1 and w.count("stored items") == 0
    out = call(add=[doc], confirm=NAME, preview_sha256=dry.would_delete.preview_sha256)
    assert out.pending_changes == [] and out.would_delete.documents == 1
    (removal,) = w.removals
    assert (removal["uris"], removal["cause"], removal["rule_id"]) == (
        ["https://drive/2"],
        "rule",
        "r_1",
    )
    assert removal["decided"] == Decided("rule")
    assert out.rules[0].value == {"address": "https://drive/2"}  # the address, not the link
    assert w.detail(w.sources[0])["swept_rules"] == ["r_1"]


def test_a_held_document_is_saved_and_its_deletion_waits_for_the_hold(w: GovWorld) -> None:
    _drive(w)
    w.held["legal"] = HeldSet({}, {"https://drive/2": (7,)})
    doc = {"kind": "document", "value": {"address": "https://drive/2"}}
    dry = call(add=[doc], dry_run=True)
    assert (dry.would_delete.documents, dry.would_delete.documents_on_hold) == (0, 1)
    out = call(add=[doc], confirm=NAME, preview_sha256=dry.would_delete.preview_sha256)
    assert out.changed and w.deferred == {"https://drive/2"}
    assert w.live(w.sources[0]) == ["https://drive/0", "https://drive/1", "https://drive/2"]


def test_an_address_no_stored_document_has_is_refused_before_any_lease(w: GovWorld) -> None:
    _drive(w)
    doc = {"kind": "document", "value": {"address": "https://drive.google.com/file/d/X/view"}}
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary"), doc], confirm=NAME)
    assert (e.value.to_detail()["reason"], e.value.to_detail()["index"]) == ("unknown_document", 1)
    assert w.leased == [] and w.rules == []


def test_a_document_value_is_refused_by_its_shape_before_it_is_resolved(w: GovWorld) -> None:
    _drive(w)
    good = {"kind": "document", "value": {"address": "https://drive/2"}}
    bad = {"kind": "document", "value": {"address": "https://drive/1", "title": "x"}}
    with pytest.raises(BadConfigError) as e:
        call(add=[good, bad], dry_run=True)
    assert (e.value.to_detail()["reason"], e.value.to_detail()["index"]) == ("value", 1)
    assert w.count("document addresses") == 0


@pytest.mark.parametrize("where", ["another source", "a tombstone"])
def test_a_document_that_is_no_live_copy_of_the_source_is_refused(w: GovWorld, where: str) -> None:
    _drive(w)
    if where == "another source":
        other = w.source("other", kind="gdrive", n=2)
        w.doc(other, "https://other/9", 3, item_type="other_document")
        w.addresses["https://drive.google.com/file/d/9/view"] = "https://other/9"  # type: ignore[attr-defined]
        value = "https://drive.google.com/file/d/9/view"
    else:
        w.docs["https://drive/2"].deleted = True  # in its restore window: still resolves
        w.addresses["https://drive/2"] = "https://drive/2"  # type: ignore[attr-defined]
        value = "https://drive/2"
    doc = {"kind": "document", "value": {"address": value}}
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary"), doc], dry_run=True)
    assert (e.value.to_detail()["reason"], e.value.to_detail()["index"]) == ("not_a_copy", 1)


def test_a_transcript_document_rule_offers_its_meeting_series(w: GovWorld) -> None:
    src = w.source(NAME)
    w.doc(src, "zoom://a", 3, metadata={"source_meeting_id": "84512345678"})
    w.doc(src, "zoom://b", 3, title="Meeting 84512345679 2026-11-04 11:15 UTC")
    for address, meeting in (("zoom://a", "84512345678"), ("zoom://b", "84512345679")):
        doc = {"kind": "document", "value": {"address": address}}
        assert call(add=[doc], dry_run=True).previews[0].meeting_id == meeting


def test_each_added_rule_moves_from_its_provisional_id_to_the_id_it_is_written_under(
    w: GovWorld,
) -> None:
    src = _drive(w)
    for n in range(6):
        w.rule(src, "title_contains", {"text": f"topic {n}"})  # r_1 … r_6
    doc = {"kind": "document", "value": {"address": "https://drive/2"}}
    out = _confirm(add=[_title("salary"), doc])
    assert [p.rule_id for p in out.previews] == ["r_7", "r_8"]
    (change,) = out.pending_changes
    assert change.cause == "rule:r_7"
    assert w.candidates_of == [(change.id, "r_7", ["https://drive/0", "https://drive/1"])]  # type: ignore[attr-defined]
    (removal,) = w.removals
    assert (removal["uris"], removal["rule_id"]) == (["https://drive/2"], "r_8")


def test_an_added_rule_a_kept_rule_says_is_not_written_and_names_that_rule(
    w: GovWorld,
) -> None:
    src = _drive(w)
    for text in ("topic 1", "topic 2", "salary"):
        w.rule(src, "title_contains", {"text": text})  # salary is r_3
    doc = {"kind": "document", "value": {"address": "https://drive/2"}}
    out = _confirm(add=[_title("Salary"), doc])
    assert [p.rule_id for p in out.previews] == ["r_3", "r_4"]
    assert out.pending_changes == [] and w.candidates_of == []  # type: ignore[attr-defined]
    (removal,) = w.removals
    assert (removal["uris"], removal["rule_id"]) == (["https://drive/2"], "r_4")


def test_a_rule_removed_and_added_again_in_one_call_is_added(w: GovWorld) -> None:
    """Fails when the added rule is dropped as a duplicate of the rule the same call
    removes, which would leave the source with no rule."""
    src = _drive(w)
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    dry = call(add=[_title("salary")], remove=[rule_id], dry_run=True)
    assert dry.previews[0].rule_id == "" and dry.previews[0].matches == 2
    out = _confirm(add=[_title("salary")], remove=[rule_id])
    assert [r.rule_id for r in out.rules] == ["r_2"] and out.rules[0].pending_change == "pc_1"


# ---- write order and the lease ----


def _rule_change(w: GovWorld, src: KnowledgeSource, change_id: str, rule_id: str) -> None:
    w.change(src, change_id, cause="rule", due_in=timedelta(minutes=50), next_={"rule_id": rule_id})
    w.changes[-1]["rule_id"] = rule_id


def test_a_confirm_writes_under_one_lease_in_fifteen_statements(w: GovWorld) -> None:
    """Two rules added (one with matches), one removed with its pending change, one
    unreadable row left. The new rule's change is written before the rule rows, the
    removed rule's cancel after them; the full sync request is one sync-state read and
    write. A dry run takes no lease."""
    src = _drive(w)
    gone = w.rule(src, "title_contains", {"text": "budget"})
    _rule_change(w, src, "pc_1", gone)
    w.rule(src, "title_contains", {"text": "forecast"})
    w.rules[-1]["kind"] = "future_kind"  # r_2: unreadable, left in place
    body = {"add": [_title("salary"), _title("planning")], "remove": [gone]}
    digest = call(dry_run=True, **body).would_delete.preview_sha256
    assert w.leased == []
    out = call(confirm=NAME, preview_sha256=digest, **body)
    assert [p.rule_id for p in out.previews[:2]] == ["r_3", "r_4"]
    (leased,) = w.leased
    assert leased == [
        "source",
        "read rules",
        "read controls",
        "read changes",
        "next rule number",
        "change number",
        "change version next",
        "insert changes",  # r_3's pending change
        "rules version next",
        "insert rules",  # r_3, r_4 and r_1 removed
        "insert changes",  # pc_1 cancelled
        "read states",
        "update states",  # pc_1 into `unsettled`
        "read sync state",
        "write sync state",  # the full sync request
    ]
    assert w.change_state("pc_1") == "cancelled" and w.change_state("pc_2") == "pending"


def test_a_confirm_whose_rule_write_fails_leaves_a_change_with_no_rule(w: GovWorld) -> None:
    src = _drive(w)
    digest = call(add=[_title("salary")], dry_run=True).would_delete.preview_sha256

    def down() -> None:
        raise RuntimeError("the insert failed")

    w.before["insert rules"] = down
    with pytest.raises(RuntimeError):
        call(add=[_title("salary")], confirm=NAME, preview_sha256=digest)
    assert w.active_rules(ORG, "legal", src.name) == []  # nothing to sweep
    assert w.change_state("pc_1") == "pending"  # applies to no rule: deletes nothing


def test_a_rule_added_after_a_failed_confirm_takes_an_id_no_change_names(w: GovWorld) -> None:
    """Fails when the next rule is written under the id the failed confirm's change names:
    that change would read as the new rule's pending deletion, and its cancel would remove
    the new rule."""
    src = _drive(w)
    digest = call(add=[_title("salary")], dry_run=True).would_delete.preview_sha256

    def down() -> None:
        raise RuntimeError("the insert failed")

    w.before["insert rules"] = down
    with pytest.raises(RuntimeError):
        call(add=[_title("salary")], confirm=NAME, preview_sha256=digest)
    out = call(add=[_title("budget")])  # matches nothing: saved at once
    assert [p.rule_id for p in out.previews] == ["r_2"]
    call(cancel_pending="pc_1")
    assert [r["rule_id"] for r in w.active_rules(ORG, "legal", src.name)] == ["r_2"]


def test_a_cancel_writes_under_one_lease_in_twelve_statements(w: GovWorld) -> None:
    _drive(w)
    _confirm(add=[_title("salary")])
    w.leased.clear()
    call(cancel_pending="pc_1")
    (leased,) = w.leased
    assert leased == [
        "source",
        "read rules",
        "read controls",
        "read changes",
        "rules version next",
        "insert rules",  # the rule removed first
        "change version next",
        "insert changes",  # then the change cancelled
        "read states",
        "update states",
        "read sync state",
        "write sync state",
    ]


# ---- removal ----


def test_removing_a_rule_needs_the_name_and_brings_back_what_it_kept_out(w: GovWorld) -> None:
    src = _drive(w)
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    kept = {f"f{n}": "2026-12-01T00:00:00Z" for n in range(3)}
    w.sync[(ORG, "legal", NAME)] = {"kept_out": {rule_id: kept}}
    with pytest.raises(ValidationError) as e:
        call(remove=[rule_id])
    assert e.value.extra["code"] == "CONFIRM_REQUIRED" and _written(w) == 0
    dry = call(remove=[rule_id], dry_run=True)
    assert (dry.returns_now, dry.returns_now_exact) == (3, True)
    out = call(remove=[rule_id], confirm=NAME)
    assert out.rules == [] and out.removed == "The rule \"Title contains 'salary'\" is removed."
    assert w.rules[-1]["state"] == "removed" and w.rules[-1]["value"] == "{}"
    assert w.sync[(ORG, "legal", NAME)].get("full") is True  # what it kept out comes back


def test_returns_now_is_a_lower_bound_when_the_rules_ids_were_cut(w: GovWorld) -> None:
    src = _drive(w)
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    kept = {f"f{n}": "2026-12-01T00:00:00Z" for n in range(500)}
    w.sync[(ORG, "legal", NAME)] = {"kept_out": {rule_id: kept}, "kept_cut": [rule_id]}
    dry = call(remove=[rule_id], dry_run=True)
    assert (dry.returns_now, dry.returns_now_exact) == (500, False)


def test_an_unreadable_rule_is_removed_only_when_named_with_the_name(w: GovWorld) -> None:
    src = _drive(w)
    w.rule(src, "title_contains", {"text": "salary"})
    w.rules[-1]["kind"] = "future_kind"  # a kind this build does not read
    w.sync[(ORG, "legal", NAME)] = {"blocked": ["exclusion_rules_unreadable"]}
    out = call(add=[_title("budget")])
    assert out.rules[0].kind == "unreadable"
    assert w.sync[(ORG, "legal", NAME)]["blocked"] == ["exclusion_rules_unreadable"]
    out = call(remove=["r_1"], confirm=NAME)
    assert [r.rule_id for r in out.rules] == ["r_2"]
    assert (
        "blocked" not in w.sync[(ORG, "legal", NAME)] or not w.sync[(ORG, "legal", NAME)]["blocked"]
    )
    assert "add it again" in out.removed


def test_removing_one_of_two_unreadable_rules_leaves_the_block(w: GovWorld) -> None:
    src = _drive(w)
    for text in ("salary", "budget"):
        w.rule(src, "title_contains", {"text": text})
        w.rules[-1]["kind"] = "future_kind"
    w.sync[(ORG, "legal", NAME)] = {"blocked": ["exclusion_rules_unreadable"]}
    out = call(remove=["r_1"], confirm=NAME)
    assert [(r.rule_id, r.kind) for r in out.rules] == [("r_2", "unreadable")]
    assert w.sync[(ORG, "legal", NAME)]["blocked"] == ["exclusion_rules_unreadable"]


# ---- cancel ----


def test_a_cancel_removes_the_rule_and_deletes_nothing(w: GovWorld) -> None:
    src = _drive(w)
    w.change(src, "pc_1", due_in=timedelta(minutes=50))  # a retention change, pending
    out = _confirm(add=[_title("salary")])
    (change,) = out.pending_changes
    assert change.id == "pc_2"
    cancelled = call(cancel_pending="pc_2")
    assert cancelled.rules == [] and w.change_state("pc_2") == "cancelled"
    assert w.change_state("pc_1") == "pending" and w.removed() == []
    assert "pc_2" in w.cancelled
    with pytest.raises(ValidationError) as e:
        call(cancel_pending="pc_1")
    assert e.value.to_detail()["reason"] == "retention_change"
    assert "knowledge.source.set_retention" in e.value.message
    with pytest.raises(NotFoundError) as missing:
        call(cancel_pending="pc_99")
    assert missing.value.to_detail()["reason"] == "change_not_found"


def test_a_cancel_whose_rule_write_fails_removes_the_rule_on_retry(w: GovWorld) -> None:
    """Fails when a failed cancel leaves its change cancelled and its rule active: the
    next governance pass would sweep the rule and delete what the admin cancelled."""
    src = _drive(w)
    _confirm(add=[_title("salary")])

    def down() -> None:
        raise RuntimeError("the insert failed")

    w.before["insert rules"] = down
    with pytest.raises(RuntimeError):
        call(cancel_pending="pc_1")
    assert w.change_state("pc_1") == "pending"  # the rule is written first, and failed
    out = call(cancel_pending="pc_1")
    assert out.rules == [] and w.active_rules(ORG, "legal", src.name) == []
    assert w.change_state("pc_1") == "cancelled"
    assert out.removed == "The rule \"Title contains 'salary'\" is removed."
    again = call(cancel_pending="pc_1")  # its rule row is gone: no label to name
    assert again.removed == "The rule is removed."


def test_a_cancelled_change_whose_rule_is_still_active_removes_the_rule(w: GovWorld) -> None:
    src = _drive(w)
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _rule_change(w, src, "pc_1", rule_id)
    w.changes[-1]["state"] = "cancelled"
    out = call(cancel_pending="pc_1")
    assert out.rules == [] and w.active_rules(ORG, "legal", src.name) == []
    assert out.removed == "The rule \"Title contains 'salary'\" is removed."


# ---- a speaker erasure's retitle of document rules' notes ----


def _noted(w: GovWorld) -> KnowledgeSource:
    src = _drive(w)
    w.rule(src, "document", {"address": "https://drive/0"}, note="1:1 with Ana Lima")
    w.rule(src, "document", {"address": "https://drive/1"}, note="Roadmap")
    w.rule(src, "title_contains", {"text": "Ana Lima"})
    return src


def _notes(w: GovWorld, src: KnowledgeSource) -> dict[str, str]:
    return {r["rule_id"]: r["note"] for r in w.active_rules(ORG, "legal", src.name)}


def test_retitle_rewrites_the_notes_it_answers_for_under_one_lease(w: GovWorld) -> None:
    src = _noted(w)
    asked: list[tuple[str, str]] = []

    def retitle(address: str, note: str) -> str | None:
        asked.append((address, note))
        return "1:1 with a person" if "Ana" in note else None

    n = asyncio.run(source_rules.retitle_document_notes(ORG, "legal", retitle))
    assert n == 1 and asked == [
        ("https://drive/0", "1:1 with Ana Lima"),
        ("https://drive/1", "Roadmap"),
    ]
    assert _notes(w, src) == {"r_1": "1:1 with a person", "r_2": "Roadmap", "r_3": ""}
    (leased,) = w.leased
    assert leased == ["document notes", "rules version next", "insert rules"]


def test_retitle_writes_nothing_when_no_note_changes(w: GovWorld) -> None:
    src = _noted(w)
    w.rules[1]["value"] = "not json"  # no address to retitle by: kept
    n = asyncio.run(source_rules.retitle_document_notes(ORG, "legal", lambda a, note: note))
    assert n == 0 and w.leased == [["document notes"]]
    assert _notes(w, src)["r_1"] == "1:1 with Ana Lima"


def test_retitle_cuts_a_long_note(w: GovWorld) -> None:
    src = _noted(w)
    asyncio.run(source_rules.retitle_document_notes(ORG, "legal", lambda a, note: "x" * 300))
    notes = _notes(w, src)
    assert len(notes["r_1"]) == 200 and notes["r_1"].endswith("…")


# ---- audit ----


def test_the_audit_subject_names_ids_kinds_and_counts_only(w: GovWorld) -> None:
    _drive(w)
    body = KnowledgeSourceSetRulesInput(
        org=ORG, namespace="legal", name=NAME, add=[_title("salary")], dry_run=True
    )
    dry = asyncio.run(op.handle_knowledge_source_set_rules(body))
    subject = op.set_rules_audit_subject(body, dry.model_dump(mode="json"))
    assert (subject["action"], subject["dry_run"], subject["matches"]) == ("preview", True, 2)
    assert subject["added"] == [{"index": 0, "rule_id": "", "kind": "title_contains"}]
    assert "salary" not in json.dumps(subject)
    confirm = body.model_copy(
        update={
            "dry_run": False,
            "confirm": NAME,
            "preview_sha256": dry.would_delete.preview_sha256,
        }
    )
    out = asyncio.run(op.handle_knowledge_source_set_rules(confirm))
    subject = op.set_rules_audit_subject(confirm, out.model_dump(mode="json"))
    assert (subject["action"], subject["dry_run"], subject["change_ids"]) == (
        "add",
        False,
        ["pc_1"],
    )
    assert subject["added"][0]["rule_id"] == "r_1"


# ---- reason, requester and mirrored sources ----

MIRROR = "acl-0123456789abcdef01234567"


def _mirrored(w: GovWorld) -> tuple[KnowledgeSource, str]:
    """A mirrored Drive source and one copy in its namespace's mirror."""
    src = KnowledgeSource(
        org=ORG,
        namespace="legal",
        name=NAME,
        kind="gdrive",
        source_id=sid(1),
        access=MIRRORED_ACCESS,
        mirror=MIRROR,
    )
    w.sources.append(src)
    w.held.setdefault(MIRROR, HeldSet({}, {}))
    uri = mirror_uri("https://drive/9", src.source_id)
    w.docs[uri] = Doc(
        uri, NAME, MIRROR, NOW, "other_document", tags=(source_id_tag(src.source_id),)
    )
    return src, uri


def _document(address: str, **more: Any) -> dict[str, Any]:
    return {"kind": "document", "value": {"address": address}, **more}


def test_a_document_rule_on_a_mirrored_source_removes_its_copy_in_the_mirror(
    w: GovWorld,
) -> None:
    _src, uri = _mirrored(w)
    doc = _document("https://drive/9", reason="legal", requester="Ada@Example.com")
    _confirm(add=[doc])
    (removal,) = w.removals
    assert (removal["uris"], removal["cause"]) == ([uri], "rule")
    (row,) = [r for r in w.rules if r["kind"] == "document"]
    assert (row["reason"], row["requester"]) == ("legal", "ada@example.com")
    assert json.loads(row["value"]) == {"address": uri}  # stored whole, as it is matched
    assert w.recorded[-1]["reason"] == "legal"


def test_a_mirrored_rule_s_address_reaches_no_admin_through_the_answer(w: GovWorld) -> None:
    """Fails when the answer lists a mirrored source's rule with its address: the address
    carries the upstream's id, every admin reads the answer, and a dry run that removes a
    guessed rule id would read the whole list back."""
    _src, uri = _mirrored(w)
    out = _confirm(add=[_document("https://drive/9")])
    (rule,) = out.rules
    assert (rule.kind, rule.value) == ("document", {})
    # Another admin, who names no address: nothing in the answer carries it.
    back = json.dumps(call(remove=[rule.rule_id], dry_run=True).model_dump(mode="json"))
    assert "drive/9" not in back and uri not in back


def test_a_mirrored_copy_s_title_reaches_no_admin_through_its_rule(w: GovWorld) -> None:
    """Fails when a mirrored source's preview sample names the copy's title, or its rule
    keeps the note the dashboard fills with that title: every namespace admin reads the
    rules and previews, and the mirror shows the copy only to the readers its access
    admits."""
    _src, uri = _mirrored(w)
    w.docs[uri].title = "Offer letter"
    doc = _document("https://drive/9", note="Offer letter")
    preview = call(add=[doc], dry_run=True)
    assert [s.title for s in preview.previews[0].sample] == [""]
    out = _confirm(add=[doc])
    (row,) = [r for r in w.rules if r["kind"] == "document"]
    assert row["note"] == "" and [r.note for r in out.rules] == [""]
    assert "Offer letter" not in json.dumps(
        [preview.model_dump(mode="json"), out.model_dump(mode="json")]
    )


def test_a_mirrored_document_rule_whose_removal_failed_removes_its_copy_when_sent_again(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirm that wrote its rule and then failed to remove the copy leaves
    the copy served for good: no governance pass visits a mirror, and the same rule sent
    again must remove it, while a rule that removed its copy is not removed again."""
    _src, uri = _mirrored(w)
    remove = document_removals.privacy_remove

    async def unread(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the removal records could not be written")

    monkeypatch.setattr(document_removals, "privacy_remove", unread)
    with pytest.raises(RuntimeError):
        _confirm(add=[_document("https://drive/9")])
    (row,) = [r for r in w.rules if r["kind"] == "document"]
    assert not w.docs[uri].deleted and w.removals == []
    monkeypatch.setattr(document_removals, "privacy_remove", remove)
    # Sent again, the rule is the stored one: its copy goes now, under the stored id.
    preview = call(add=[_document("https://drive/9")], dry_run=True)
    assert preview.previews[0].rule_id == row["rule_id"] and w.removals == []
    out = call(add=[_document("https://drive/9")])
    (removal,) = w.removals
    assert (removal["uris"], removal["rule_id"], removal["cause"]) == (
        [uri],
        row["rule_id"],
        "rule",
    )
    assert w.docs[uri].deleted and out.changed and out.would_delete.documents == 1
    assert len([r for r in w.rules if r["kind"] == "document"]) == 1  # no second rule
    # Swept now: sending it once more removes nothing again.
    again = call(add=[_document("https://drive/9")])
    assert len(w.removals) == 1 and not again.changed and again.would_delete is None


def test_document_rules_of_two_reasons_email_the_admins_once_for_each(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drive(w)
    mailed: list[dict[str, Any]] = []

    async def tell(org: str, namespace: str, **kw: Any) -> None:
        mailed.append(kw)

    monkeypatch.setattr(op.admin_mail, "tell_source_admins", tell)
    _confirm(
        add=[
            _document("https://drive/0", reason="legal"),
            _document("https://drive/1", reason="privacy"),
            _document("https://drive/2", reason="legal"),
        ]
    )
    assert sorted((m["reason"], m["documents"]) for m in mailed) == [
        ("legal", 2),
        ("privacy", 1),
    ]


def test_a_document_rule_stored_without_a_reason_removes_for_privacy_when_sent_again(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace source's `document` rule stored before reasons were
    recorded, whose confirm failed before it removed the copy, is counted and mailed with
    no reason when sent again: privacy is the default a document rule takes."""
    src = _drive(w)
    # Stored with no reason, as before reasons were recorded, and never swept.
    rule_id = w.rule(src, "document", {"address": "https://drive/0"})
    mailed: list[dict[str, Any]] = []

    async def tell(org: str, namespace: str, **kw: Any) -> None:
        mailed.append(kw)

    monkeypatch.setattr(op.admin_mail, "tell_source_admins", tell)
    out = call(add=[_document("https://drive/0")])
    (removal,) = w.removals
    assert (removal["uris"], removal["rule_id"]) == (["https://drive/0"], rule_id)
    assert w.docs["https://drive/0"].deleted and out.changed and len(w.rules) == 1
    assert [r["reason"] for r in w.recorded] == ["privacy"]
    assert [m["reason"] for m in mailed] == ["privacy"]


def test_a_document_rule_records_privacy_and_the_caller_by_default(w: GovWorld) -> None:
    _drive(w)
    _confirm(add=[_document("https://drive/2")])
    (row,) = [r for r in w.rules if r["kind"] == "document"]
    assert (row["reason"], row["requester"]) == ("privacy", ADMIN)


def test_a_confirm_that_changes_the_reason_or_requester_is_stale(w: GovWorld) -> None:
    _drive(w)
    digest = call(add=[_document("https://drive/2")], dry_run=True).would_delete.preview_sha256
    for changed in ({"reason": "quality"}, {"requester": "user:bob"}):
        with pytest.raises(PreconditionFailedError) as e:
            call(add=[_document("https://drive/2", **changed)], confirm=NAME, preview_sha256=digest)
        assert e.value.to_detail()["reason"] == "preview_stale"
    assert w.removals == [] and w.rules == []


@pytest.mark.parametrize(
    ("rule", "reason"),
    [
        ({**_title("salary"), "reason": "legal"}, "field_not_for_kind"),
        ({**_title("salary"), "requester": "ada@example.com"}, "field_not_for_kind"),
        (_document("https://drive/2", requester="Ada Lovelace"), "requester_invalid"),
    ],
)
def test_a_reason_or_requester_it_cannot_record_is_refused(
    w: GovWorld, rule: dict[str, Any], reason: str
) -> None:
    _drive(w)
    with pytest.raises(BadConfigError) as e:
        call(add=[rule], dry_run=True)
    assert (e.value.to_detail()["reason"], e.value.to_detail()["index"]) == (reason, 0)


def test_a_mirrored_source_takes_document_rules_only(w: GovWorld) -> None:
    _mirrored(w)
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary")], dry_run=True)
    assert e.value.to_detail()["reason"] == "rule_kind"


def test_a_rule_with_a_requester_waits_for_the_fleet(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drive(w)
    asked: list[int] = []

    async def fleet_at(client: Any, migration: int) -> bool:
        asked.append(migration)
        return migration != PRIVACY_REMOVAL_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    with pytest.raises(OverloadedError) as e:
        call(add=[_document("https://drive/2")], confirm=NAME, preview_sha256="0" * 64)
    assert e.value.to_detail()["reason"] == "rollout_incomplete"
    assert PRIVACY_REMOVAL_MIGRATION in asked and w.rules == [] and w.removals == []
