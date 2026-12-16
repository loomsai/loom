"""The reminder task kind: no caller posts, edits or moves a task of the kind
`namespace_reminder`; a request narrowed to one user or session reads none, from a read
or from the answer of a write; no token is a reminder's poster; cancel, wont_do, unblock
and reopen work as for any task; and the constants the erasure predicate and the fleet
gate read name the kind and the migration.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import authz, context
from server.auth.jwt import AuthInfo
from server.erasure.store.predicates import REMINDER_ACCOUNTS
from server.memory.domain.provenance import PIPELINE_ACTORS
from server.operations.base import Role
from server.tasks.api import models_task as wire
from server.tasks.app import reads, transitions, watch_routes
from server.tasks.domain import reminders
from server.tasks.store import repo
from tests.unit import clickhouse_local
from tests.unit.test_task_inbox import (  # noqa: F401 — fixture
    ORG,
    FakeRepo,
    _caller,
    _post,
    _register,
    fake,
)

BRIEF = {"objective": "Review what waits.", "accounts": ["alice@example.com", "bob@example.com"]}


async def _reminder(fake: FakeRepo) -> str:  # noqa: F811 — the fixture's value
    """A reminder as Loom posts one, in the inbox `private-bot` of namespace `private`:
    blocked on a human, posted by the process."""
    await _register(fake)
    task = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    fake.tasks[task.task_id].update(
        kind=reminders.REMINDER_KIND,
        status="blocked",
        blocked_on="human",
        from_subject=reminders.REMINDER_SUBJECT,
        from_agent=reminders.REMINDER_AGENT,
        brief=json.dumps(BRIEF),
    )
    return str(task.task_id)


def _as(subject: str, namespace: str, **claims: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=(namespace,),
        roles=(Role.WRITER,),
        is_service_account=False,
        **claims,
    )


@pytest.fixture
def signed_out() -> Any:
    yield
    context.set_current_auth(None)


def test_the_fleet_gate_names_this_migration() -> None:
    """Fails when `REMINDER_MIGRATION` and the migration file's number differ: a
    renumbered migration that left the constant behind would let a reminder be posted
    while a replica without the kind's rules still serves."""
    from server.core.paths import MIGRATIONS_DIR

    named = MIGRATIONS_DIR / f"{reminders.REMINDER_MIGRATION}_namespace_reminder_inbox.sql"
    assert named.is_file()
    assert reminders.REMINDER_SUBJECT in PIPELINE_ACTORS
    assert reminders.REMINDER_SUBJECT == f"process:{reminders.REMINDER_AGENT}"


async def test_create_update_and_reassign_refuse_the_kind(
    fake: FakeRepo,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller can post, edit or copy a reminder: a posted one would name
    accounts user erasure does not find, an edit could write a name outside the brief,
    and a copy would show the brief to another inbox's readers."""
    task_id = await _reminder(fake)
    before = dict(fake.tasks[task_id])

    # Refused before the inbox is read: a name that is not registered gets the same answer.
    for inbox in ("private-bot", "no-such-inbox"):
        with pytest.raises(HTTPException) as posted:
            await _post(fake, kind=reminders.REMINDER_KIND, inbox=inbox)
        assert (posted.value.status_code, posted.value.detail) == (
            422,
            {
                "code": "VALIDATION_FAILED",
                "message": "the kind 'namespace_reminder' is reserved for the reminder Loom posts",
            },
        )

    update = wire.TaskUpdateInput(
        **_caller("private", "alice"),
        task_id=task_id,
        if_match_version=before["version"],
        brief={"accounts": ["mallory@example.com"]},
    )
    with pytest.raises(HTTPException) as edited:
        await transitions.handle_task_update(update)
    assert (edited.value.status_code, edited.value.detail["message"]) == (
        422,
        "a reminder is not edited; cancel it or mark it wont_do",
    )
    # A terminal reminder is refused the same way, not as a task that is not editable.
    fake.tasks[task_id]["status"] = "cancelled"
    with pytest.raises(HTTPException) as edited:
        await transitions.handle_task_update(update)
    assert edited.value.detail["code"] == "VALIDATION_FAILED"
    fake.tasks[task_id]["status"] = "blocked"

    await _register(fake, inbox="other-bot", owner_ns="private")
    with pytest.raises(HTTPException) as moved:
        await transitions.handle_task_reassign(
            wire.TaskReassignInput(
                **_caller("private", "alice"),
                task_id=task_id,
                to_inbox="other-bot",
                reason="elsewhere",
            )
        )
    assert (moved.value.status_code, moved.value.detail["message"]) == (
        422,
        "a reminder is not moved to another inbox",
    )
    assert fake.tasks[task_id] == before
    assert [t["kind"] for t in fake.tasks.values()] == [reminders.REMINDER_KIND]

    # A caller who may not see the task gets the missing-task answer from both, never
    # the refusal that would confirm the id is a reminder.
    async def _nowhere(org: str, ns: str, role: Role, *, hides_answer: bool = True) -> bool:
        return False

    monkeypatch.setattr(authz, "row_in_scope", _nowhere)
    for call in (
        transitions.handle_task_update(update),
        transitions.handle_task_reassign(
            wire.TaskReassignInput(
                **_caller("public", "mallory"),
                task_id=task_id,
                to_inbox="other-bot",
                reason="elsewhere",
            )
        ),
    ):
        with pytest.raises(HTTPException) as hidden:
            await call
        assert (hidden.value.status_code, hidden.value.detail["code"]) == (
            404,
            "RESOURCE_NOT_FOUND",
        )


async def test_cancel_wont_do_and_unblock_work(fake: FakeRepo) -> None:  # noqa: F811
    """Fails when the kind's refusals reach the ops a reader of the inbox dismisses a
    reminder with. None of them writes the brief."""
    task_id = await _reminder(fake)
    who = _caller("private", "alice")

    def reason() -> wire.TaskReasonInput:
        return wire.TaskReasonInput(**who, task_id=task_id, reason="seen")

    out = await transitions.handle_task_unblock(wire.TaskUnblockInput(**who, task_id=task_id))
    assert out.task.status == "todo"
    assert (await transitions.handle_task_wont_do(reason())).task.status == "wont_do"
    assert (await transitions.handle_task_reopen(reason())).task.status == "todo"
    done = await transitions.handle_task_cancel(reason())
    assert done.task.status == "cancelled"
    assert (done.task.kind, done.task.brief) == (reminders.REMINDER_KIND, BRIEF)
    assert [e["event"] for e in fake.events][-4:] == [
        "unblocked",
        "wont_do",
        "reopened",
        "cancelled",
    ]


async def test_a_narrowed_token_gets_and_lists_no_reminder(
    fake: FakeRepo,  # noqa: F811
    signed_out: None,
) -> None:
    """Fails when a token narrowed to one user or session reads the brief, which names
    other accounts, through `task.get`, `task.history` or `task.list`."""
    task_id = await _reminder(fake)
    other = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    who = _caller("private", "alice")

    async def read() -> tuple[bool, bool, list[str], list[str]]:
        got = await reads.handle_task_get(wire.TaskGetInput(**who, task_id=task_id))
        history = await reads.handle_task_history(wire.TaskHistoryInput(**who, task_id=task_id))
        assert (got.task is None, history.events == []) == (not got.found, not history.found)
        listed = await reads.handle_task_list(wire.TaskListInput(**who, inbox="private-bot"))
        projected = await reads.handle_task_list(
            wire.TaskListInput(**who, inbox="private-bot", fields=["brief"])
        )
        return (
            got.found,
            history.found,
            sorted(t["kind"] for t in listed.tasks),
            sorted(t["task_id"] for t in projected.tasks),
        )

    both = sorted([task_id, str(other.task_id)])
    kinds = sorted([reminders.REMINDER_KIND, "security_finding"])
    context.set_current_auth(_as("alice@example.com", "private"))
    assert await read() == (True, True, kinds, both)
    for narrowed in (
        {"read_scope": "own_user", "read_user_id": "u1"},
        {"read_scope": "own_session", "read_user_id": "u1", "session_id": "s1"},
    ):
        context.set_current_auth(_as("alice@example.com", "private", **narrowed))
        assert await read() == (False, False, ["security_finding"], [str(other.task_id)])
        # Another task of the inbox is read as before.
        got = await reads.handle_task_get(wire.TaskGetInput(**who, task_id=str(other.task_id)))
        assert got.found


async def test_a_narrowed_writer_gets_no_reminder_from_a_write(
    fake: FakeRepo,  # noqa: F811
    signed_out: None,
) -> None:
    """Fails when a token narrowed to one user or session, with writer on the inbox's
    namespace, receives the brief in the answer of a write or a pull: every operation
    that answers with the task answers such a token as for a missing task."""
    task_id = await _reminder(fake)
    other = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    await _register(fake, inbox="other-bot", owner_ns="private")
    who = _caller("private", "alice")
    by_id = {**who, "task_id": task_id}

    def writes() -> list[Any]:
        version = fake.tasks[task_id]["version"]
        return [
            transitions.handle_task_cancel(wire.TaskReasonInput(**by_id, reason="seen")),
            transitions.handle_task_wont_do(wire.TaskReasonInput(**by_id, reason="seen")),
            transitions.handle_task_reopen(wire.TaskReasonInput(**by_id, reason="seen")),
            transitions.handle_task_unblock(wire.TaskUnblockInput(**by_id)),
            transitions.handle_task_resume(wire.TaskResumeInput(**by_id)),
            transitions.handle_task_accept(wire.TaskAcceptInput(**by_id)),
            transitions.handle_task_claim(wire.TaskClaimInput(**by_id)),
            transitions.handle_task_update(
                wire.TaskUpdateInput(**by_id, if_match_version=version, title="x")
            ),
            transitions.handle_task_reassign(
                wire.TaskReassignInput(**by_id, to_inbox="other-bot", reason="elsewhere")
            ),
        ]

    async def pulled(status: str) -> list[str]:
        out = await transitions.handle_task_pull(
            wire.TaskPullInput(**who, inbox="private-bot", limit=5, status=status)
        )
        return sorted(t.kind for t in out.tasks)

    for narrowed in (
        {"read_scope": "own_user", "read_user_id": "u1"},
        {"read_scope": "own_session", "read_user_id": "u1", "session_id": "s1"},
    ):
        context.set_current_auth(_as("alice@example.com", "private", **narrowed))
        for status in ("blocked", "todo", "triage", "deferred", "wont_do"):
            fake.tasks[task_id]["status"] = status
            before = dict(fake.tasks[task_id])
            for call in writes():
                with pytest.raises(HTTPException) as hidden:
                    await call
                assert (hidden.value.status_code, hidden.value.detail) == (
                    404,
                    {"code": "RESOURCE_NOT_FOUND", "message": "task not found"},
                )
            assert fake.tasks[task_id] == before
        # A pull neither lists a reminder in triage nor claims one that is todo.
        fake.tasks[str(other.task_id)]["status"] = "triage"
        fake.tasks[task_id]["status"] = "triage"
        assert await pulled("triage") == ["security_finding"]
        fake.tasks[task_id]["status"] = "todo"
        assert await pulled("todo") == []
        assert (fake.tasks[task_id]["status"], fake.tasks[task_id]["owner"]) == ("todo", "")

    # The same token without the narrowing is served the task, brief included.
    context.set_current_auth(_as("alice@example.com", "private"))
    assert await pulled("triage") == ["security_finding"]
    assert await pulled("todo") == [reminders.REMINDER_KIND]


async def test_a_token_named_as_the_process_is_not_the_poster(
    fake: FakeRepo,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    signed_out: None,
) -> None:
    """Fails when a token whose subject is spelled as the process reads or cancels a
    reminder through the poster's way in, which checks no role on the namespace."""
    task_id = await _reminder(fake)
    before = dict(fake.tasks[task_id])
    # A task this subject did post, in the same inbox: the poster's way in still works.
    own = (
        await _post(
            fake, **_caller("private", "private-bot"), from_subject=reminders.REMINDER_SUBJECT
        )
    ).task

    async def _nowhere(org: str, ns: str, role: Role, *, hides_answer: bool = True) -> bool:
        return False

    monkeypatch.setattr(authz, "row_in_scope", _nowhere)
    context.set_current_auth(_as(reminders.REMINDER_SUBJECT, "public"))
    who = _caller("public", "mallory")

    got = await reads.handle_task_get(wire.TaskGetInput(**who, task_id=task_id))
    assert (got.found, got.task) == (False, None)
    history = await reads.handle_task_history(wire.TaskHistoryInput(**who, task_id=task_id))
    assert (history.found, history.events) == (False, [])
    mine = await reads.handle_task_list(wire.TaskListInput(**who, posted_by_me=True))
    assert [t["task_id"] for t in mine.tasks] == [str(own.task_id)]
    for handler in (transitions.handle_task_cancel, transitions.handle_task_wont_do):
        with pytest.raises(HTTPException) as refused:
            await handler(wire.TaskReasonInput(**who, task_id=task_id, reason="mine"))
        assert refused.value.status_code == 404
    with pytest.raises(HTTPException) as refused:
        await transitions.handle_task_update(
            wire.TaskUpdateInput(
                **who, task_id=task_id, if_match_version=before["version"], title="x"
            )
        )
    assert refused.value.status_code == 404
    assert fake.tasks[task_id] == before
    assert (await reads.handle_task_get(wire.TaskGetInput(**who, task_id=str(own.task_id)))).found

    # The poster cursor is keyed by the subject alone and an event names no kind, so the
    # subject has no poster cursor: it would hold the events of every reminder in the org.
    no_cursor = {
        "code": "VALIDATION_FAILED",
        "message": "the subject 'process:namespace_reminder' has no poster cursor",
    }
    with pytest.raises(HTTPException) as refused:
        await reads.handle_task_updates(wire.TaskUpdatesInput(**who))
    assert (refused.value.status_code, refused.value.detail) == (422, no_cursor)
    with pytest.raises(HTTPException) as refused:
        await watch_routes._resolve_key(ORG, "", True, "", context.current_auth())
    assert (refused.value.status_code, refused.value.detail) == (422, no_cursor)
    # Another subject's cursor is served as before.
    context.set_current_auth(_as("sa:public-bot", "public"))
    assert (await reads.handle_task_updates(wire.TaskUpdatesInput(**who))).events == []
    key, inbox, subject = await watch_routes._resolve_key(ORG, "", True, "", context.current_auth())
    assert (inbox, subject) == (None, "sa:public-bot")


def test_the_erasure_predicate_names_the_kind() -> None:
    """Fails when the kind is renamed and the predicate user erasure deletes by is not."""
    assert f"kind = '{reminders.REMINDER_KIND}'" in REMINDER_ACCOUNTS
    assert reminders.REMINDER_KIND == "namespace_reminder"
    assert reminders.is_reminder({"kind": reminders.REMINDER_KIND})
    assert not reminders.is_reminder({"kind": "review"}) and not reminders.is_reminder({})


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
async def test_the_list_leaves_the_excluded_kinds_out_on_clickhouse() -> None:
    """Fails when the filter is applied after the LIMIT, or not at all: a narrowed read
    of a full inbox would then come back short, or hold a reminder."""
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("tasks"),
        "INSERT INTO loom.tasks (org, inbox, namespace, task_id, kind, status, title,"
        " from_agent, priority, version) VALUES"
        f" ('o', 'ops', 'ns', generateUUIDv4(), '{reminders.REMINDER_KIND}', 'blocked', 'r',"
        " 'a', 1, 1),"
        " ('o', 'ops', 'ns', generateUUIDv4(), 'review', 'todo', 't', 'a', 2, 1)",
    )
    kinds = [reminders.REMINDER_KIND]
    every = await repo.list_tasks("o", inbox="ops", ch=ch)
    assert sorted(r["kind"] for r in every) == ["namespace_reminder", "review"]
    rest = await repo.list_tasks("o", inbox="ops", exclude_kinds=kinds, limit=1, ch=ch)
    assert [r["kind"] for r in rest] == ["review"]
    asked = await repo.list_tasks("o", inbox="ops", kinds=kinds, exclude_kinds=kinds, ch=ch)
    assert asked == []
