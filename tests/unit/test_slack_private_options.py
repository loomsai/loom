"""A `slack` source of private channels: the deployment switch, the restricted namespace,
one audience per workspace, member versus namespace access and the attestation the
latter needs, access fixed at add, the gate, the person-only refusal over MCP, and the
confirmation of a waiting private channel, over the in-memory registry and the fake
Slack of `test_knowledge_source_slack`."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pydantic
import pytest

from server.auth.directory import ClassificationUnavailable
from server.core.hashing import sha256_text
from server.knowledge.api import ops_sources
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceRotateInput,
)
from server.knowledge.app import mirrors, slack_sources, source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import kinds
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds.slack import AUDIENCE_ATTESTATION
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from server.transport import mcp_op
from tests.unit.slack_fake import OTHER_TOKEN, PRIVATE_SCOPES, SCOPES, TEAM, TOKEN
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    TITLE,
    _add,
    _refusal,
    _stored,
    _update,
    _World,
)
from tests.unit.test_knowledge_source_slack import world as world  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

SECRET = "G0123SECR"
OTHER_SECRET = "G0123TWO1"
MIRROR = "acl-0123456789abcdef01234567"
MEMBERS = {"private_channels": {"access": "members"}}
NAMESPACE = {"private_channels": {"access": "namespace"}, "audience_attested": True}


@pytest.fixture
def private(world: _World, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The switch on, the namespace restricted, sign-in on, a private channel the app is
    in, a token of the private scopes and the namespace's mirror. `classified` holds what
    the classification read answers (`answer`: a bool, or an exception it raises) and the
    directory row's `kind`."""
    monkeypatch.setattr(settings, "knowledge_slack_private_channels_enabled", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    classified: dict[str, Any] = {"answer": True, "kind": ""}

    async def _restricted(org: str, namespace: str) -> bool:
        answer = classified["answer"]
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    async def _row(org: str, namespace: str) -> dict[str, Any]:
        return {"org": org, "namespace": namespace, "kind": classified["kind"]}

    monkeypatch.setattr(slack_sources.namespace_classification, "is_restricted", _restricted)
    monkeypatch.setattr(slack_sources.registration, "namespace_row", _row)
    world.slack.scopes = PRIVATE_SCOPES
    world.slack.channel(SECRET, "secret-project", private=True)

    async def _mirror(org: str, namespace: str, **_: Any) -> str:
        return MIRROR

    monkeypatch.setattr(mirrors, "ensure_mirror", _mirror)
    monkeypatch.setattr(mirrors, "live_mirror", _mirror)
    # A member-access source's own state is read under its mirror (`mirror_state`).
    monkeypatch.setattr(source_sync, "store", world.store)
    return classified


def _private_add(options: dict[str, Any], **kw: Any) -> KnowledgeSourceAddInput:
    body: dict[str, Any] = {"links": None, "items": [{"type": "channel", "id": SECRET}]}
    return _add(kind_options=options, **(body | kw))


def _added(world: _World, options: dict[str, Any], **kw: Any) -> Any:
    out = asyncio.run(app.handle_knowledge_source_add(_private_add(options, **kw)))
    world.slack.requests.clear()
    return out


# ---- the switch, the namespace, the gate -------------------------------------------------


def test_the_switch_off_refuses_every_private_option_before_any_slack_request(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_slack_private_channels_enabled", False)
    public = [{"type": "channel", "id": DESIGN}]
    for options, items in (
        (MEMBERS, None),
        (NAMESPACE, None),
        ({"audience_attested": True}, public),
    ):
        sent = _private_add(options, **({"items": items} if items else {}))
        refused = _refusal(app.handle_knowledge_source_add(sent))
        assert refused["reason"] == "private_channels_disabled"
        assert "knowledge_slack_private_channels_enabled" in refused["message"]
    assert world.slack.requests == []
    asyncio.run(app.handle_knowledge_source_add(_add()))
    refused = _refusal(app.handle_knowledge_source_update(_update(kind_options=MEMBERS)))
    assert refused["reason"] == "private_channels_disabled"


def test_private_channels_go_only_to_a_restricted_namespace(
    world: _World, private: dict[str, Any]
) -> None:
    private["answer"] = False
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert (refused["reason"], refused["code"]) == ("namespace_not_restricted", "BAD_CONFIG")
    assert f"'{NS}' is not restricted" in refused["message"]
    # An unread classification refuses, never a guess.
    private["answer"] = ClassificationUnavailable("directory down")
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["code"] == "BACKEND_UNAVAILABLE"
    assert world.slack.requests == []
    assert (ORG, NS, "eng-slack") not in world.store.rows


@pytest.mark.parametrize(
    ("kind", "reason", "writer"),
    [
        ("code", "restrict_repository", "code.repo.set_access"),
        ("tracker", "restrict_tracker", "tracker source's mapping"),
    ],
)
def test_a_namespace_another_op_can_widen_takes_no_private_channels(
    world: _World, private: dict[str, Any], kind: str, reason: str, writer: str
) -> None:
    """Fails when a restricted repository or tracker namespace takes private channels:
    the op that writes its classification can make it standard again, and then group
    grants, `*` tokens and org-readable rules read what the source copied."""
    private["kind"] = kind
    for options in (MEMBERS, NAMESPACE):
        refused = _refusal(app.handle_knowledge_source_add(_private_add(options)))
        assert (refused["reason"], refused["code"]) == (reason, "BAD_CONFIG")
        assert writer in refused["message"]
    assert world.slack.requests == []
    assert (ORG, NS, "eng-slack") not in world.store.rows


def test_an_add_below_the_gate_waits_and_at_it_passes(
    world: _World, private: dict[str, Any]
) -> None:
    world.fleet.update(ready=False, runs=domain.SLACK_PRIVATE_MIGRATION - 1)
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["code"] == "OVERLOADED"
    assert domain.SLACK_PRIVATE_MIGRATION in world.fleet["asked"]
    # A dry run writes nothing, so it does not wait for the gate's own check.
    world.fleet["runs"] = domain.SLACK_PRIVATE_MIGRATION
    _added(world, MEMBERS)
    assert _stored(world).access == domain.MIRRORED_ACCESS


def test_the_gate_names_its_migration_file() -> None:
    from tests.unit.test_knowledge_source_slack import MIGRATIONS

    names = [p.name for p in MIGRATIONS.glob("*_slack_private_channels_gate.sql")]
    assert names == [f"{domain.SLACK_PRIVATE_MIGRATION:03d}_slack_private_channels_gate.sql"]


# ---- access ------------------------------------------------------------------------------


def test_member_access_keeps_the_source_and_its_channels_in_the_mirror(
    world: _World, private: dict[str, Any]
) -> None:
    out = _added(world, MEMBERS)
    src = _stored(world)
    assert (src.access, src.kind_options) == (domain.MIRRORED_ACCESS, MEMBERS)
    assert domain.slack_mirrored(src) and not domain.mines(src)
    assert out.access_rule.reader_policy == domain.POLICY_SOURCE_PERMISSION_CHECKED
    # The namespace row names no private channel: its entries are under the mirror.
    assert SECRET not in world.store.states["eng-slack"]["detail"]
    held = json.loads(world.store.states[src.source_id]["detail"])
    assert held["slack_channels"][SECRET]["name"] == "secret-project"
    # The notice says who can find the copies.
    assert "People who are not members of this channel cannot find them." in out.notice


def test_member_access_needs_sign_in_and_is_never_mined(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["reason"] == "members_need_auth"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    out = _added(world, MEMBERS, mine_decisions=True)
    assert not domain.mines(_stored(world))
    assert "A language model reads them" not in out.notice


def test_namespace_access_needs_a_person_s_attestation(
    world: _World, private: dict[str, Any]
) -> None:
    unattested = {"private_channels": {"access": "namespace"}}
    refused = _refusal(app.handle_knowledge_source_add(_private_add(unattested)))
    assert refused["reason"] == "audience_not_attested"
    assert f"every reader of '{NS}'" in refused["message"]
    refused = _refusal(
        app.handle_knowledge_source_add(_private_add({**MEMBERS, "audience_attested": True}))
    )
    assert refused["reason"] == "audience_attested"


def test_an_attested_namespace_source_stores_and_audits_the_attestation(
    world: _World, private: dict[str, Any]
) -> None:
    out = _added(world, NAMESPACE)
    src = _stored(world)
    assert src.access == domain.NAMESPACE_ACCESS
    stored = src.kind_options["audience_attested"]
    assert set(stored) == {"at", "sha256"}
    assert stored["sha256"] == sha256_text(AUDIENCE_ATTESTATION)
    subject = app.source_add_audit_subject(_private_add(NAMESPACE), out.model_dump())
    assert subject["audience_attestation"] == {"sha256": sha256_text(AUDIENCE_ATTESTATION)}
    assert f"people and agents with access to {TITLE}" in out.notice
    assert "including people who are not members of this channel" in out.notice
    # List and inspect answer the attestation as a flag, and the access as stored.
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )
    for entry in (listed.sources[0], inspected):
        options = entry.kind_options
        assert options is not None
        assert options.audience_attested is True
        assert options.private_channels is not None
        assert options.private_channels.access == "namespace"


def test_an_update_never_changes_the_access(world: _World, private: dict[str, Any]) -> None:
    _added(world, MEMBERS)
    for options in (NAMESPACE, {"private_channels": {"access": "members"}}):
        refused = _refusal(app.handle_knowledge_source_update(_update(kind_options=options)))
        assert refused["reason"] == "access_fixed"


def test_a_waiting_full_request_stays_full_when_a_channel_is_added(
    world: _World, private: dict[str, Any]
) -> None:
    """Fails when a member-access source's update looks for the waiting request in its
    mirror row, which never holds it: a channel added after a deeper backfill would ask
    a plain sync over the full one, and the older history of the channels it had would
    never be read."""
    _added(world, MEMBERS)
    deeper = _update(backfill_days=90, members_notified=True)
    asyncio.run(app.handle_knowledge_source_update(deeper))
    assert json.loads(world.store.states["eng-slack"]["detail"])["full"] is True
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    added = _update(add_items=[{"type": "channel", "id": OTHER_SECRET}], members_notified=True)
    asyncio.run(app.handle_knowledge_source_update(added))
    row = json.loads(world.store.states["eng-slack"]["detail"])
    assert row["full"] is True and row["requested_at"]
    own = json.loads(world.store.states[_stored(world).source_id]["detail"])
    assert OTHER_SECRET in own["slack_channels"] and "full" not in own


def test_a_rotation_stops_the_revoked_clock_where_the_turn_keeps_it(
    world: _World, private: dict[str, Any]
) -> None:
    """Fails when a rotation clears the clock in the namespace row of a member-access
    source, whose turn keeps it under the mirror: the old token's refusals would still
    count, and a new token refused too would purge the copies earlier than promised."""
    _added(world, MEMBERS)
    src = _stored(world)
    own = json.loads(world.store.states[src.source_id]["detail"])
    running = own | {"revoked_since": "2026-03-01T00:00:00+00:00"}
    asyncio.run(
        world.store.write_state(
            ORG, MIRROR, src.source_id, source_id=src.source_id, state_value="", detail=running
        )
    )
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="eng-slack", credential=TOKEN)
    asyncio.run(app.handle_knowledge_source_rotate(body))
    own = json.loads(world.store.states[src.source_id]["detail"])
    assert (own["revoked_since"], own["revoked_purged_at"]) == ("", "")
    assert own["slack_channels"] == running["slack_channels"]
    assert "revoked_since" not in json.loads(world.store.states["eng-slack"]["detail"])


def test_a_namespace_reads_either_the_public_or_the_private_channels_of_a_workspace(
    world: _World, private: dict[str, Any]
) -> None:
    # A public source's token holds no private scope.
    world.slack.tokens[OTHER_TOKEN] = (SCOPES, TEAM)
    asyncio.run(app.handle_knowledge_source_add(_add(name="public-slack", credential=OTHER_TOKEN)))
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["reason"] == "workspace_audience_mixed"
    assert "public-slack reads this workspace's public channels" in refused["message"]
    # The other order is refused alike.
    world.store.rows.pop((ORG, NS, "public-slack"))
    _added(world, MEMBERS)
    refused = _refusal(
        app.handle_knowledge_source_add(_add(name="public-slack", credential=OTHER_TOKEN))
    )
    assert refused["reason"] == "workspace_audience_mixed"
    assert "eng-slack reads this workspace's private channels" in refused["message"]


def test_the_check_runs_again_under_the_lease(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []
    real = slack_sources.require_one_audience

    async def _counted(*args: Any, **kw: Any) -> None:
        calls.append(kw["private"])
        await real(*args, **kw)

    monkeypatch.setattr(slack_sources, "require_one_audience", _counted)
    _added(world, MEMBERS)
    assert calls == [True, True]


def test_a_private_source_s_channel_must_be_a_private_channel_the_app_is_in(
    world: _World, private: dict[str, Any]
) -> None:
    world.slack.channel("G0123GDMS", "mpdm-a--b", private=True, mpim=True)
    # Slack answers a private channel the app is not in as one that does not exist.
    world.slack.channel(OTHER_SECRET, "secret-two", private=True, member=False)
    for cid, reason in (
        (DESIGN, "channel_public"),
        ("G0123GDMS", "not_a_channel"),
        (OTHER_SECRET, "not_in_channel"),
    ):
        refused = _refusal(
            app.handle_knowledge_source_add(
                _private_add(MEMBERS, items=[{"type": "channel", "id": cid}])
            )
        )
        assert (refused["code"], refused["reason"]) == ("SOURCE_UNREACHABLE", reason)
    # A G id is a channel item only of a source of private channels.
    with pytest.raises(Exception, match="not a public channel id"):
        domain.parse_items("slack", [{"type": "channel", "id": SECRET}])
    assert domain.parse_items("slack", [{"type": "channel", "id": SECRET}], private=True) == [
        {"type": "channel", "id": SECRET}
    ]
    refused = _refusal(
        app.handle_knowledge_source_add(_add(items=[{"type": "channel", "id": SECRET}], links=None))
    )
    assert "not a public channel id" in refused["message"]


# ---- the wire and MCP --------------------------------------------------------------------


def test_the_wire_takes_the_options_and_refuses_another_access() -> None:
    sent = _add(kind_options={**MEMBERS, "audience_attested": True}).kind_options
    assert sent is not None and sent.private_channels is not None
    assert sent.private_channels.access == "members" and sent.audience_attested is True
    with pytest.raises(pydantic.ValidationError):
        _add(kind_options={"private_channels": {"access": "all"}})
    keys = {o.key for o in kinds.SPECS["slack"].options}
    assert {"private_channels", "audience_attested"} <= keys
    assert kinds.PERSON_ONLY == frozenset({"audience_attested"})


def test_mcp_refuses_the_attestation_and_names_the_dashboard_and_the_cli() -> None:
    op = ops_sources.knowledge_source_add
    assert op.person_fields is not None
    assert op.person_fields(_private_add(NAMESPACE)) == ("audience_attested",)
    assert op.person_fields(_private_add(NAMESPACE, dry_run=True)) == ()
    assert op.person_fields(_private_add(MEMBERS)) == ()
    instead = mcp_op._PERSON_FIELD_INSTEAD["audience_attested"]
    assert "--namespace <ns> --name <source>" in instead
    assert "--private-channels namespace --audience-attested" in instead
    assert "dashboard" in instead


# ---- confirming a waiting private channel ------------------------------------------------


def _waiting(world: _World, src: KnowledgeSource, cid: str) -> None:
    """`cid` waits for its notice under `src`'s follow item, in the state its turn keeps."""
    key = src.source_id if domain.slack_mirrored(src) else src.name
    detail = json.loads(world.store.states[key]["detail"])
    detail.setdefault("slack_channels", {})[cid] = {
        "name": "secret-project",
        "follow": "pending_notice",
        "followed_since": "2026-12-13T10:00:00+00:00",
        "pending_since": "2026-12-13T10:00:00+00:00",
    }
    world.store.states[key] = {"state_value": "", "detail": json.dumps(detail)}


def test_a_waiting_g_channel_is_confirmed_only_on_a_private_source(
    world: _World, private: dict[str, Any]
) -> None:
    _added(world, MEMBERS, items=[{"type": "follow", "include": ["secret-*"]}])
    src = _stored(world)
    _waiting(world, src, SECRET)
    out = asyncio.run(
        app.handle_knowledge_source_update(
            _update(confirm_channels=[SECRET], members_notified=True)
        )
    )
    assert out.confirmed == [SECRET]
    held = json.loads(world.store.states[src.source_id]["detail"])
    assert SECRET in held["follow_confirmed"]
    # The request goes to the namespace row; no channel is named there.
    assert SECRET not in world.store.states["eng-slack"]["detail"]
    assert json.loads(world.store.states["eng-slack"]["detail"])["requested_at"]


def test_a_public_source_refuses_a_g_id_to_confirm(world: _World) -> None:
    asyncio.run(
        app.handle_knowledge_source_add(
            _add(items=[{"type": "follow", "include": ["design"]}], links=None)
        )
    )
    before = dict(world.store.states)
    refused = _refusal(
        app.handle_knowledge_source_update(
            _update(confirm_channels=[SECRET], members_notified=True)
        )
    )
    assert "is not a channel id of this source" in refused["message"]
    assert world.store.states == before
