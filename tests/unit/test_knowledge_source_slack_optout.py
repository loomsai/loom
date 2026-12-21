"""A `slack` source's opt-out reaction on `knowledge.source.update` (the name's form, the
typed confirm, the reactions:read scope, the rollout gate, the controls write and the
turn it asks for), the notice built from the source's controls, and the scopes an
exclusion rule by email or name needs, over the fakes of `test_knowledge_source_slack`."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import slack_sources
from server.knowledge.app import sources as app
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_controls import (
    SOURCE_CONTROLS_MIGRATION,
    ControlsUnreadable,
)
from tests.unit.slack_fake import OTHER_TOKEN, SCOPES, TEAM
from tests.unit.test_knowledge_source_slack import (
    LINK,
    TITLE,
    _add,
    _added,
    _detail,
    _refusal,
    _update,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_sources import NS, ORG

NAME = "eng-slack"


def _notice(*, retention_days: int = 0, optout_reaction: str = "") -> str:
    return slack_domain.notice_text(
        backfill_days=30,
        namespace_title=TITLE,
        retention_days=retention_days,
        optout_reaction=optout_reaction,
    )


def _with_reactions(world: _World) -> None:
    world.slack.scopes = SCOPES + ",reactions:read"


def test_a_new_reaction_without_the_source_name_counts_the_documents_and_writes_nothing(
    world: _World,
) -> None:
    _added(world)
    world.store.documents[NAME] = 1234
    before = dict(world.store.states)
    detail = _refusal(app.handle_knowledge_source_update(_update(optout_reaction="no_entry_sign")))
    assert (detail["code"], detail["documents"]) == ("CONFIRM_REQUIRED", 1234)
    assert ":no_entry_sign:" in detail["message"] and "1,234 documents" in detail["message"]
    assert world.controls == {} and world.store.states == before
    assert world.slack.requests == []
    wrong = _update(optout_reaction="no_entry_sign", confirm="other")
    assert _refusal(app.handle_knowledge_source_update(wrong))["code"] == "CONFIRM_REQUIRED"


def test_a_token_without_reactions_read_cannot_set_a_reaction(world: _World) -> None:
    _added(world)
    body = _update(optout_reaction="no_entry_sign", confirm=NAME)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "scope_missing")
    assert detail["message"] == slack_sources.OPTOUT_SCOPE
    assert world.controls == {}


def test_a_confirmed_reaction_is_written_asks_for_a_turn_and_changes_the_notice(
    world: _World,
) -> None:
    """Fails when the name is stored as sent, when no turn is asked so stored threads
    with the reaction stay, or when the answer's notice still reads as before."""
    src = _added(world)
    _with_reactions(world)
    world.set_controls(src, retention_days=30)
    body = _update(optout_reaction=" :No_Entry_Sign: ", confirm=" Eng-Slack ")
    out = asyncio.run(app.handle_knowledge_source_update(body))
    row = world.controls[NAME]
    assert (row["optout_reaction"], row["retention_days"]) == ("no_entry_sign", 30)
    assert _detail(world)["requested_at"]
    assert out.notice == _notice(retention_days=30, optout_reaction="no_entry_sign")
    assert out.optout_reaction == "no_entry_sign"
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert subject["optout_reaction"] == "no_entry_sign"
    # The same name again needs no confirm, writes nothing and is no change to audit.
    world.slack.requests.clear()
    same = _update(optout_reaction="no_entry_sign")
    again = asyncio.run(app.handle_knowledge_source_update(same))
    assert world.controls[NAME]["version"] == row["version"] and world.slack.requests == []
    assert again.notice == out.notice and again.optout_reaction is None
    assert "optout_reaction" not in app.source_update_audit_subject(same, again.model_dump())


def test_clearing_the_reaction_needs_no_confirm_and_the_notice_drops_it(world: _World) -> None:
    src = _added(world)
    world.set_controls(src, optout_reaction="no_entry_sign")
    before = dict(world.store.states)
    out = asyncio.run(app.handle_knowledge_source_update(_update(optout_reaction=":")))
    assert world.controls[NAME]["optout_reaction"] == ""
    assert out.notice == _notice() and "reaction" not in out.notice
    assert world.store.states == before  # clearing removes nothing: no turn asked
    assert world.slack.requests == []


@pytest.mark.parametrize("name", ["no entry", "x" * 101, "emoji!"])
def test_a_reaction_that_is_no_emoji_name_is_refused(world: _World, name: str) -> None:
    _added(world)
    if len(name) > 100:
        with pytest.raises(ValueError):
            _update(optout_reaction=name)
        return
    detail = _refusal(app.handle_knowledge_source_update(_update(optout_reaction=name)))
    assert detail["message"] == slack_sources.OPTOUT_NAME


def test_a_reaction_waits_for_every_replica_to_read_source_controls(world: _World) -> None:
    _added(world)
    _with_reactions(world)
    world.fleet["ready"] = False
    body = _update(optout_reaction="no_entry_sign", confirm=NAME)
    assert _refusal(app.handle_knowledge_source_update(body))["code"] == "OVERLOADED"
    assert world.fleet["asked"][-1] == max(domain.SLACK_SOURCE_MIGRATION, SOURCE_CONTROLS_MIGRATION)


def test_unreadable_controls_refuse_a_reaction_and_answer_no_notice(world: _World) -> None:
    src = _added(world)
    world.set_controls(src)
    world.controls[NAME]["retention_scope"] = "later-build"
    detail = _refusal(app.handle_knowledge_source_update(_update(optout_reaction="")))
    assert detail["code"] == "PRECONDITION_FAILED"
    listed = asyncio.run(
        app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=src.org, namespace=src.namespace)
        )
    )
    assert listed.sources[0].notice == "" and listed.sources[0].optout_reaction == ""


def test_controls_unreadable_under_the_lease_refuse_with_nothing_written(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when controls that turn unreadable between the probe and the lease answer a
    500, or after the source row was written."""
    src = _added(world)
    _with_reactions(world)
    world.set_controls(src, retention_days=30)
    real = slack_sources.source_controls.stored_controls
    reads: list[str] = []

    async def stored_controls(src: Any, **kw: Any) -> Any:
        reads.append(src.name)
        if len(reads) > 1:  # the read under the lease
            raise ControlsUnreadable("a later build's scope")
        return await real(src, **kw)

    monkeypatch.setattr(slack_sources.source_controls, "stored_controls", stored_controls)
    before, controls = dict(world.store.rows), dict(world.controls[NAME])
    body = _update(optout_reaction="no_entry_sign", confirm=NAME, mine_decisions=False)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "retention_unreadable")
    assert len(reads) == 2
    assert world.store.rows == before and world.controls[NAME] == controls


def test_list_and_inspect_name_the_retention_and_the_reaction(world: _World) -> None:
    src = _added(world)
    world.set_controls(src, retention_days=30, optout_reaction="no_entry_sign")
    listed = asyncio.run(
        app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=src.org, namespace=src.namespace)
        )
    )
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=src.org, namespace=src.namespace, name=NAME)
        )
    )
    want = _notice(retention_days=30, optout_reaction="no_entry_sign")
    for entry in (listed.sources[0], seen):
        assert (entry.notice, entry.optout_reaction) == (want, "no_entry_sign")
    assert "for 30 days after its last message" in want and ":no_entry_sign:" in want


def test_an_add_names_the_retention_it_sets_in_its_notice(world: _World) -> None:
    body = _add(dry_run=True, members_notified=False, retention={"retention_days": 30})
    out = asyncio.run(app.handle_knowledge_source_add(body))
    assert out.notice == _notice(retention_days=30)
    refused = _refusal(
        app.handle_knowledge_source_add(
            _add(members_notified=False, retention={"retention_days": 30})
        )
    )
    assert refused["notice"] == _notice(retention_days=30)


# ---- the scopes a rule needs ----------------------------------------------------------


def _rules_add(world: _World, rule: dict[str, Any]) -> dict[str, Any]:
    body = KnowledgeSourceAddInput(
        org="acme",
        namespace="code-acme-app",
        name=NAME,
        kind="slack",
        links=[LINK],
        credential="xoxb-test-fake-bot-token-one",
        members_notified=True,
        rules=[rule],
    )
    return _refusal(app.handle_knowledge_source_add(body))


def test_an_add_with_an_email_rule_needs_users_read_email(world: _World) -> None:
    world.slack.scopes = "channels:history,channels:read,users:read"
    detail = _rules_add(world, {"kind": "participant", "value": {"email": "ana@acme.com"}})
    assert (detail["code"], detail["missing_scope"]) == ("RULE_UNCHECKABLE", "users:read.email")
    assert "by email address" in detail["message"]
    assert world.store.rows == {}


def test_an_add_with_a_name_rule_needs_users_read(world: _World) -> None:
    world.slack.scopes = "channels:history,channels:read"
    detail = _rules_add(world, {"kind": "participant", "value": {"speaker_name": "Ana"}})
    assert (detail["code"], detail["missing_scope"]) == ("RULE_UNCHECKABLE", "users:read")
    assert "by name" in detail["message"]


def test_a_rule_by_slack_id_asks_for_no_scope(world: _World) -> None:
    world.slack.scopes = "channels:history,channels:read"
    asyncio.run(slack_sources.require_rule_scopes("xoxb-test-fake-bot-token-one", []))
    from server.knowledge.domain.source_rules import Rule, parse_rule

    kind, value, keys = parse_rule("slack", "participant", {"slack_user_id": "U0000ANA1"}, "")
    rule = Rule("r_1", kind, value, keys, "", "", world.now[0])
    asyncio.run(slack_sources.require_rule_scopes("xoxb-test-fake-bot-token-one", [rule]))
    assert world.slack.requests == []


@pytest.mark.usefixtures("draw_scope")
def test_a_refused_token_answers_credential_refused_for_a_rule(world: _World) -> None:
    from server.knowledge.domain.source_rules import Rule, parse_rule
    from tests.unit.slack_fake import refused

    world.slack.queue("auth.test", refused("invalid_auth"))
    kind, value, keys = parse_rule("slack", "participant", {"email": "ana@acme.com"}, "")
    rule = Rule("r_1", kind, value, keys, "", "", world.now[0])
    detail = _refusal(slack_sources.require_rule_scopes("xoxb-test-fake-bot-token-one", [rule]))
    assert detail["code"] == "CREDENTIAL_REFUSED"


def test_an_add_writes_its_retention_and_a_slack_id_rule_before_the_source_goes_active(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the source row is written before its controls or its rules, so a first
    turn could run without them, or when a rule by Slack id asks Slack for a scope."""
    from server.knowledge.store import source_rules as rules_store

    written: list[tuple[dict[str, Any], bool, bool]] = []

    async def first_no(*_: Any, **__: Any) -> int:
        return 1

    async def insert(rows: Any, **_: Any) -> None:
        active = (ORG, NS, NAME) in world.store.rows
        written.extend((dict(r), NAME in world.controls, active) for r in rows)

    monkeypatch.setattr(rules_store, "next_rule_no", first_no)
    monkeypatch.setattr(rules_store, "rules_next_version", first_no)
    monkeypatch.setattr(rules_store, "insert", insert)
    person = {"kind": "participant", "value": {"slack_user_id": "U0000ANA1"}}
    world.slack.scopes = "channels:history,channels:read"
    asyncio.run(
        app.handle_knowledge_source_add(_add(retention={"retention_days": 30}, rules=[person]))
    )
    ((row, controls_first, active),) = written
    assert (row["rule_id"], row["kind"]) == ("r_1", "participant")
    assert controls_first and not active
    assert world.controls[NAME]["retention_days"] == 30
    assert (ORG, NS, NAME) in world.store.rows
    assert world.slack.methods().count("auth.test") == 1  # the probe's, none for the rule


def test_an_add_checks_a_rule_s_scopes_on_the_token_it_sends(world: _World) -> None:
    """Fails when the scope check reads another token than the add's own."""
    world.slack.scopes = "channels:history,channels:read"
    world.slack.tokens[OTHER_TOKEN] = (SCOPES, TEAM)
    body = _add(
        credential=OTHER_TOKEN,
        dry_run=True,
        rules=[{"kind": "participant", "value": {"email": "ana@acme.com"}}],
    )
    asyncio.run(app.handle_knowledge_source_add(body))
    bearers = {
        r.headers["authorization"] for r in world.slack.requests if r.url.path == "/api/auth.test"
    }
    assert bearers == {f"Bearer {OTHER_TOKEN}"}
    assert world.store.rows == {}
