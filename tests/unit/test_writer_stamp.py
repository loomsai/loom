"""Every raw turn records its writer, `session_owner()`: a conversation row, its
embedding row and an evidence row, inline and on a deferred extraction replay."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_bulk import MemorySetFromMessagesInput, MemorySetFromMessagesOutput
from server.memory.app import extraction_queue as queue
from server.memory.app.provenance import session_owner
from server.settings import settings
from tests.unit.principals import acting_as
from tests.unit.test_conversation_append import _patch_append, _turn

ORG = "acme"
ANA = "ana@example.com"


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


@pytest.fixture(autouse=True)
def _saved_write_leases(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import held_leases

    held_leases(monkeypatch)


def _auth(subject: str, *, sa: bool = True, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=("x",), roles=(), is_service_account=sa, **fields
    )


def test_personal_token_writes_as_creator() -> None:
    with acting_as(_auth("sa:ana-agent", creator=ANA, reads_as_creator=True)):
        assert session_owner() == "human:" + ANA


def test_two_tokens_one_person() -> None:
    owners = set()
    for name in ("sa:ana-laptop", "sa:ana-desktop"):
        with acting_as(_auth(name, creator=ANA, reads_as_creator=True)):
            owners.add(session_owner())
    assert owners == {"human:" + ANA}


def test_general_token_is_its_own_writer() -> None:
    with acting_as(_auth("sa:ana-ci", creator=ANA)):
        assert session_owner() == "process:sa:ana-ci"
    with acting_as(_auth(ANA)):  # `loom mint-token --subject ana@...`, no --user-token
        assert session_owner() == "process:" + ANA


def test_child_token_never_reads_as_root() -> None:
    with acting_as(_auth("sa:ana-child", creator=ANA, parents=("jti-1",))):
        assert session_owner() == "process:sa:ana-child"


def test_agent_signup_is_own_writer() -> None:
    with acting_as(_auth("sa:agent-x")):
        assert session_owner() == "process:sa:agent-x"


def test_sign_in_and_root_user_token_write_as_the_person() -> None:
    with acting_as(_auth(ANA, sa=False, session_id="s-1", first_party=True)):
        assert session_owner() == "human:" + ANA
    with acting_as(_auth(ANA, sa=False)):  # `loom mint-token --user-token`
        assert session_owner() == "human:" + ANA


@pytest.mark.asyncio
async def test_append_stamps_the_message_and_its_embedding(monkeypatch) -> None:
    appended: list[Any] = []

    async def append(msg, **_):
        appended.append(msg)

    async def embed(text):
        return [0.1, 0.2, 0.3]

    h, rows = _patch_append(monkeypatch, append=append, embed=embed)
    with acting_as(_auth("sa:ana-agent", creator=ANA, reads_as_creator=True)):
        await h.handle_conversation_append(_turn())
    [msg] = appended
    [row] = rows
    assert msg.writer == row["writer"] == "human:" + ANA


def _input() -> MemorySetFromMessagesInput:
    return MemorySetFromMessagesInput(
        org=ORG, namespace="x", agent="a", messages=[{"role": "user", "content": "deploy friday"}]
    )


@pytest.mark.asyncio
async def test_evidence_inline_stamps_the_writer(monkeypatch) -> None:
    import server.memory.app.extract.evidence as ev

    captured: list[Any] = []

    async def write(items):
        captured.extend(items)

        class _Row:
            evidence_id = "e"

        return [_Row() for _ in items]

    monkeypatch.setattr("server.memory.app.evidence.write_evidence_rows", write)
    with acting_as(_auth("sa:ana-ci", creator=ANA)):
        await ev._write_source_evidence(_input(), [{"role": "user", "content": "x"}])
    assert [i.writer for i in captured] == ["process:sa:ana-ci"]


@pytest.mark.asyncio
async def test_deferred_replay_keeps_owner(monkeypatch) -> None:
    import server.memory.app.extract.handler as mx

    with acting_as(_auth("sa:ana-agent", creator=ANA, reads_as_creator=True)):
        payload, _, _ = queue.payload_for(_input(), scope=WHOLE_NAMESPACE)
    assert json.loads(payload)[queue.SESSION_OWNER_KEY] == "human:" + ANA
    assert queue.SESSION_OWNER_KEY not in queue.rebuild_input({"payload": payload}).model_dump()

    seen: list[str] = []

    async def handler(input, *, rule_agent, replayed):
        seen.append(session_owner())
        return MemorySetFromMessagesOutput()

    monkeypatch.setattr(mx, "handle_memory_set_from_messages", handler)
    row = {"org": ORG, "namespace": "x", "user_id": "-", "payload": payload}
    await queue.replay_row(row)
    # A payload the previous build queued has no owner: the replay stamps its enqueuer.
    older = json.loads(payload)
    del older[queue.SESSION_OWNER_KEY]
    older[queue.ENQUEUED_BY_KEY] = "process:sa:ana-ci"
    await queue.replay_row({**row, "payload": json.dumps(older)})
    assert seen == ["human:" + ANA, "process:sa:ana-ci"]
    assert session_owner() == "", "the next write outside the replay carries none"


@pytest.mark.asyncio
async def test_evidence_names_the_checkouts_repository(monkeypatch) -> None:
    import server.memory.app.extract.evidence as ev
    from server.memory.domain.provenance import repo_from_tags

    assert repo_from_tags(["kind:x", " repo:2b36 ", "repo:other"]) == "2b36"
    assert repo_from_tags(["repo:", "x"]) == ""
    captured: list[Any] = []

    async def write(items):
        captured.extend(items)
        return [type("Row", (), {"evidence_id": "e"})() for _ in items]

    monkeypatch.setattr("server.memory.app.evidence.write_evidence_rows", write)
    tagged = _input().model_copy(update={"extra_tags": ["repo:2b36"]})
    await ev._write_source_evidence(tagged, [{"role": "user", "content": "x"}])
    await ev._write_source_evidence(_input(), [{"role": "user", "content": "x"}])
    assert [i.metadata.get("repo") for i in captured] == ["2b36", None]
