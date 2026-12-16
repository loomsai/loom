"""The reminder task Loom posts and cancels, over the in-memory task tables of
test_task_inbox: the row and its brief, what stops a post, what an erasure in flight
does to one, and which reminders a cancel leaves alone. The server runs the same calls
in tests/integration/test_namespace_reminder.py."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core import lease_writes
from server.memory.domain import reminders as rules
from server.observability.budget_notifications import writer_lease_name
from server.tasks.api import models_task as wire
from server.tasks.app import budget_notifications, reminders, transitions
from server.tasks.domain.reminders import REMINDER_AGENT, REMINDER_KIND, REMINDER_SUBJECT
from tests.unit.test_task_inbox import (  # noqa: F401 — fixture
    ORG,
    FakeRepo,
    _caller,
    _register,
    fake,
)

NS, INBOX = "private", "private-bot"
WEEK = "2026-W11"
KEY = rules.idempotency_key(NS, WEEK)
ANA, BO = "ana@example.com", "Bo@Example.com"


@dataclass
class Desk:
    """What a post consults beside the task tables: the write fence, the erasure
    ledger's answers in the order they are asked for, and the removal of a posted row."""

    repo: FakeRepo
    fence_free: bool = True
    fenced: list[str] = field(default_factory=list)
    # Whether each insert ran with the fence marked uncertain.
    marks: list[bool] = field(default_factory=list)
    uncertain: bool = False
    # The answers of `erasure_since`, first to last; the last one repeats.
    erasures: list[bool] = field(default_factory=lambda: [False])
    asked: list[tuple[str, str, int, frozenset[str]]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @asynccontextmanager
    async def fence(self, name: str, **_: Any) -> AsyncIterator[Callable[[bool], None]]:
        if not self.fence_free:
            raise lease_writes.FenceUnavailableError("a previous leased write is still settling")
        self.fenced.append(name)

        def mark(value: bool) -> None:
            self.uncertain = value

        yield mark

    async def erasure_since(self, org: str, namespace: str, since_s: int, askers: set[str]) -> bool:
        self.asked.append((org, namespace, since_s, frozenset(askers)))
        return self.erasures.pop(0) if len(self.erasures) > 1 else self.erasures[0]

    async def remove_posted(self, org: str, inbox: str, task_id: str) -> None:
        self.removed.append(task_id)
        self.repo.tasks.pop(task_id, None)
        self.repo.events = [e for e in self.repo.events if str(e["task_id"]) != task_id]


@pytest.fixture
async def desk(fake: FakeRepo, monkeypatch: pytest.MonkeyPatch) -> Desk:  # noqa: F811
    held = Desk(fake)
    for module in (reminders, budget_notifications):
        monkeypatch.setattr(module, "repo", fake)
    monkeypatch.setattr(reminders.lease_writes, "fenced", held.fence)
    monkeypatch.setattr(reminders.gaps, "erasure_since", held.erasure_since)
    monkeypatch.setattr(reminders.store, "remove_posted", held.remove_posted)
    insert = fake.insert_task_version

    async def marked_insert(row: Any) -> None:
        held.marks.append(held.uncertain)
        await insert(row)

    monkeypatch.setattr(fake, "insert_task_version", marked_insert)
    await _register(fake, INBOX, NS)
    return held


def _brief(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "by_state": {"overdue": 3, "due": 1, "current": 5},
        "nobody_to_act": 2,
        "should_act": {ANA: 3, BO: 1},
        "waiting": {},
        "public_base_url": "https://loom.example.com/",
    }
    return rules.brief(NS, WEEK, **{**fields, **over})


async def _post(desk: Desk, key: str = KEY, **over: Any) -> bool:
    fields = {"key": key, "title": f"Weekly reminder for {NS}", "brief": _brief()}
    return await reminders.post_weekly(ORG, NS, INBOX, read_at_s=1000, **{**fields, **over})


def _only(desk: Desk) -> dict[str, Any]:
    (task,) = desk.repo.tasks.values()
    return task


def test_the_brief_holds_no_key_hash_or_content() -> None:
    """Fails when a brief gains a field that names a target: the task would be a second
    place a key lives in, which the erasure of that key does not reach."""
    brief = _brief(waiting={"reports_open": 2})
    assert brief == {
        "objective": (
            "Waiting in private: 3 overdue, 1 due soon, 2 with nobody to act, 2 open reports."
        ),
        "namespace": NS,
        "week": WEEK,
        "stewardship": {
            "missing": 0,
            "never_reviewed": 0,
            "out_of_date": 0,
            "correction_requested": 0,
            "needs_evidence": 0,
            "overdue": 3,
            "due": 1,
            "nobody_to_act": 2,
        },
        "responsible": [{"account": ANA, "items": 3}, {"account": BO, "items": 1}],
        "accounts": [ANA, BO.lower()],
        "more_accounts": 0,
        "waiting": {"reports_open": 2},
        "url": "https://loom.example.com/admin/review_queue?namespace=private&tab=stewardship",
    }
    # With no public address the tab's path alone, and a name is escaped into it.
    bare = rules.brief(
        "a b&c",
        WEEK,
        by_state={},
        nobody_to_act=1,
        should_act={},
        waiting={},
        public_base_url="",
    )
    assert bare["url"] == "/admin/review_queue?namespace=a%20b%26c&tab=stewardship"
    # The 20 accounts with the most items are named, ties by name; the rest are counted.
    many = {f"u{i:02d}@example.com": 1 + (i == 24) for i in range(25)}
    crowded = _brief(should_act=many)
    assert crowded["accounts"][:2] == ["u24@example.com", "u00@example.com"]
    assert (len(crowded["accounts"]), crowded["more_accounts"]) == (rules.MAX_ACCOUNTS, 5)
    assert [r["account"] for r in crowded["responsible"]] == crowded["accounts"]


async def test_the_task_has_a_title_and_an_objective(desk: Desk) -> None:
    """Fails when the row differs from the one `task.create` builds for a task posted
    with no option, or names another poster than the process."""
    assert await _post(desk)
    task = _only(desk)
    assert task["title"] == "Weekly reminder for private"
    assert json.loads(task["brief"])["objective"].startswith("Waiting in private: 3 overdue")
    # Keys sorted, as every stored brief.
    assert task["brief"] == json.dumps(_brief(), sort_keys=True)
    expected = {
        "org": ORG,
        "inbox": INBOX,
        "namespace": NS,
        "kind": REMINDER_KIND,
        "priority": 3,
        "disclosure": "internal",
        "reason": "",
        "not_before": None,
        "resume_at": None,
        "deadline": None,
        "defer_count": 0,
        "from_agent": REMINDER_AGENT,
        "from_subject": REMINDER_SUBJECT,
        "origin": "",
        "parent_task_id": None,
        "idempotency_key": "reminder:private:2026-W11",
        "owner": "",
        "attempt": 0,
        "fence": 0,
        "lease_until": None,
        "outcome": "{}",
        "last_actor": REMINDER_SUBJECT,
        "is_deleted": 0,
    }
    assert {k: task[k] for k in expected} == expected
    # The fence is the one the org's task erasure takes, and the insert ran uncertain.
    assert desk.fenced == [writer_lease_name(ORG)] and desk.marks == [True]
    assert desk.uncertain is False
    assert str(task["task_id"]) in desk.repo.leases.rows
    # A second post under the week's key writes nothing.
    assert not await _post(desk)
    assert len(desk.repo.tasks) == 1 and len(desk.repo.events) == 1


async def test_the_task_is_blocked_on_a_human(desk: Desk) -> None:
    """Fails when a reminder lands `todo` (an agent pulls it) or `triage` (the sweep
    escalates it)."""
    assert await _post(desk)
    task = _only(desk)
    assert (task["status"], task["blocked_on"]) == ("blocked", "human")
    pulled = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller(NS, "private-bot"), inbox=INBOX, limit=5)
    )
    assert pulled.tasks == []


async def test_events_carry_the_process_actor_and_derived(desk: Desk) -> None:
    """Fails when an event of the worker reads as a caller's, or holds the brief."""
    assert await _post(desk)
    task = _only(desk)
    assert await reminders.cancel_reminder(task, "nothing waits")
    created, cancelled = desk.repo.events
    for event in (created, cancelled):
        assert (event["actor"], event["agent"]) == (REMINDER_SUBJECT, REMINDER_AGENT)
        assert event["source_class"] == "derived"
        assert event["from_subject"] == REMINDER_SUBJECT
        assert ANA not in json.dumps(event, default=str)
    assert (created["event"], created["from_status"], created["to_status"]) == (
        "created",
        "",
        "blocked",
    )
    assert json.loads(created["patch"]) == {"kind": REMINDER_KIND, "blocked_on": "human"}
    assert (cancelled["event"], cancelled["to_status"], cancelled["reason"]) == (
        "cancelled",
        "cancelled",
        "nothing waits",
    )
    # A caller's transition leaves the column to the table's default.
    await transitions.handle_task_reopen(
        wire.TaskReasonInput(**_caller(NS, "ana"), task_id=str(task["task_id"]), reason="again")
    )
    assert "source_class" not in desk.repo.events[-1]


async def test_an_earlier_unowned_reminder_is_cancelled(desk: Desk) -> None:
    """Fails when a cancel keeps the lease row a claim would win, or leaves the task
    open."""
    assert await _post(desk)
    task = _only(desk)
    task_id = str(task["task_id"])
    assert [str(t["task_id"]) for t in await reminders.open_reminders(ORG, NS, INBOX)] == [task_id]
    assert await reminders.cancel_reminder(task, "superseded")
    stored = desk.repo.tasks[task_id]
    assert (stored["status"], stored["reason"], stored["owner"]) == ("cancelled", "superseded", "")
    assert task_id not in desk.repo.leases.rows and desk.repo.leases.deleted == [task_id]
    assert desk.marks == [True, True]
    assert await reminders.open_reminders(ORG, NS, INBOX) == []
    # Cancelled already: a second cancel writes nothing.
    assert not await reminders.cancel_reminder(task, "superseded")
    assert len(desk.repo.events) == 2


async def test_a_claimed_reminder_is_left(desk: Desk) -> None:
    """Fails when a reminder a person unblocked and an agent claimed is cancelled under
    its owner, or one somebody owns is read as open."""
    assert await _post(desk)
    task = _only(desk)
    task_id = str(task["task_id"])
    await transitions.handle_task_unblock(
        wire.TaskUnblockInput(**_caller(NS, "ana"), task_id=task_id)
    )
    claimed = await transitions.handle_task_claim(
        wire.TaskClaimInput(**_caller(NS, "private-bot"), task_id=task_id)
    )
    assert claimed.task.owner == "private-bot"
    before = dict(desk.repo.tasks[task_id])
    # The row the pass read was still open; the read inside the fence is not.
    assert not await reminders.cancel_reminder(task, "nothing waits")
    assert desk.repo.tasks[task_id] == before
    # A blocked reminder that names an owner is not open either.
    desk.repo.tasks[task_id].update(status="blocked", owner="private-bot")
    assert await reminders.open_reminders(ORG, NS, INBOX) == []
    assert not await reminders.cancel_reminder(task, "nothing waits")
    assert desk.repo.tasks[task_id]["status"] == "blocked"


async def test_an_inbox_the_namespace_no_longer_owns_posts_nothing(desk: Desk) -> None:
    """Fails when a post trusts the inbox the selection read: a reader of another
    namespace's inbox would see this one's counts and accounts."""
    desk.repo.inboxes[(ORG, INBOX)]["owner_namespace"] = "public"
    assert not await _post(desk)
    desk.repo.inboxes.pop((ORG, INBOX))
    assert not await _post(desk)
    assert desk.repo.tasks == {} and desk.repo.events == [] and desk.asked == []
    # A fence that is not available posts nothing either, and reads nothing.
    await _register(desk.repo, INBOX, NS)
    desk.fence_free = False
    assert not await _post(desk)
    assert not await reminders.cancel_reminder({"org": ORG, "task_id": "x"}, "superseded")
    assert desk.repo.tasks == {} and desk.asked == []


async def test_an_erasure_seen_before_the_insert_posts_nothing(desk: Desk) -> None:
    """Fails when a post is made while an erasure of the namespace, or of an account
    the brief names, is unfinished: the row would land behind the erasure's step."""
    desk.erasures = [True]
    assert not await _post(desk)
    assert desk.repo.tasks == {} and desk.repo.events == [] and desk.removed == []
    # Asked about the namespace and the accounts the brief names, from the turn's start.
    assert desk.asked == [(ORG, NS, 1000, frozenset({ANA, BO.lower()}))]


async def test_an_erasure_seen_after_the_insert_removes_the_row(desk: Desk) -> None:
    """Fails when an erasure that began between the first answer and the insert leaves
    the row, its event or its lease row."""
    desk.erasures = [False, True]
    assert not await _post(desk)
    assert len(desk.asked) == 2 and len(desk.removed) == 1
    assert desk.repo.tasks == {} and desk.repo.events == []
    assert desk.repo.leases.rows == {} and desk.repo.leases.deleted == desk.removed


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize("write", ["insert_event", "ensure_row"])
async def test_a_post_cut_before_its_created_event_is_taken_back(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, write: str, error: type[BaseException]
) -> None:
    """Fails when a post whose lease or event write failed, or was cancelled, leaves
    its row or its lease row: the week's key would stop the next pass, and the reminder
    would keep no created event for the inbox's webhook and its history."""

    async def cut(*args: Any, **fields: Any) -> None:
        raise error("the write did not end")

    holder = desk.repo if write == "insert_event" else desk.repo.leases
    with monkeypatch.context() as patched:
        patched.setattr(holder, write, cut)
        with pytest.raises(error):
            await _post(desk)
    # No erasure is open: the row goes because the post is not whole, and the ledger
    # is not asked a second time.
    assert len(desk.asked) == 1 and len(desk.removed) == 1
    assert desk.repo.tasks == {} and desk.repo.events == []
    assert desk.repo.leases.rows == {} and desk.repo.leases.deleted == desk.removed
    # The next post of the week is whole: its row, its created event and its lease row.
    assert await _post(desk)
    task = _only(desk)
    assert [e["event"] for e in desk.repo.events] == ["created"]
    assert list(desk.repo.leases.rows) == [str(task["task_id"])] != desk.removed


async def test_a_post_writes_its_created_event_last(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a post logs its created event before its lease row: a process killed
    between the two would leave a reminder that reads as whole and holds no lease row,
    which no pass writes and the lease reconcile writes for no `blocked` task."""
    insert_event = desk.repo.insert_event
    leased: list[bool] = []

    async def seen(event: dict[str, Any]) -> None:
        leased.append(str(event["task_id"]) in desk.repo.leases.rows)
        await insert_event(event)

    monkeypatch.setattr(desk.repo, "insert_event", seen)
    assert await _post(desk)
    assert leased == [True]


@pytest.mark.parametrize("left", ["the row", "the row and its lease row"])
async def test_a_reminder_a_killed_post_left_is_finished(desk: Desk, left: str) -> None:
    """Fails when the week's reminder of a post a killed process cut after its row
    stays without its lease row or its created event, or when either is written twice,
    outside the fence, or for a task an erasure removed."""
    assert await _post(desk)
    task = _only(desk)
    task_id = str(task["task_id"])
    whole = list(desk.repo.events)
    # A whole reminder is read and left alone, with no fence taken.
    fenced = list(desk.fenced)
    assert not await reminders.finish_post(task)
    assert desk.repo.events == whole and desk.fenced == fenced

    desk.repo.events.clear()
    if left == "the row":
        desk.repo.leases.rows.clear()
    assert await reminders.finish_post(task)
    assert desk.repo.leases.rows == {task_id: {"owner": "", "fence": 0, "lease_until": None}}
    (created,) = desk.repo.events
    expected = {
        "org": ORG,
        "inbox": INBOX,
        "namespace": NS,
        "task_id": task["task_id"],
        "event": "created",
        "from_status": "",
        "to_status": "blocked",
        "actor": REMINDER_SUBJECT,
        "agent": REMINDER_AGENT,
        "from_subject": REMINDER_SUBJECT,
        "source_class": "derived",
        "reason": "",
    }
    assert {k: created[k] for k in expected} == expected
    assert json.loads(created["patch"]) == {
        "kind": REMINDER_KIND,
        "blocked_on": "human",
        "backfilled": True,
    }
    # A fresh seq, past the task's version: a cursor reader past the row still gets it.
    assert created["seq"] > task["version"]
    assert desk.fenced[len(fenced) :] == [writer_lease_name(ORG)]
    assert not await reminders.finish_post(task)
    assert len(desk.repo.events) == 1 and list(desk.repo.leases.rows) == [task_id]

    # A fence that is not available, and a task an erasure removed, get neither.
    desk.repo.events.clear()
    desk.repo.leases.rows.clear()
    desk.fence_free = False
    assert not await reminders.finish_post(task)
    desk.fence_free = True
    desk.repo.tasks.clear()
    assert not await reminders.finish_post(task)
    assert desk.repo.events == [] and desk.repo.leases.rows == {}


async def test_a_closed_reminder_is_finished_without_a_lease_row(desk: Desk) -> None:
    """Fails when the reminder of a cut post that a person closed since gets a lease
    row: an ended task holds none, and its created event still goes into its history."""
    assert await _post(desk)
    task = _only(desk)
    task_id = str(task["task_id"])
    desk.repo.events.clear()
    desk.repo.leases.rows.clear()
    await transitions.handle_task_cancel(
        wire.TaskReasonInput(**_caller(NS, "ana"), task_id=task_id, reason="read")
    )
    assert await reminders.finish_post(task)
    assert desk.repo.leases.rows == {}
    created, cancelled = sorted(desk.repo.events, key=lambda e: e["seq"])
    assert (created["event"], created["to_status"]) == ("created", "blocked")
    assert (cancelled["event"], cancelled["seq"]) == ("cancelled", created["seq"] + 1)


async def test_a_cancel_after_an_erasure_writes_no_row(desk: Desk) -> None:
    """Fails when a cancel writes a version of a task an erasure removed since the
    pass read it: the new row would bring the brief back."""
    assert await _post(desk)
    task = _only(desk)
    desk.repo.tasks.clear()
    events = len(desk.repo.events)
    assert not await reminders.cancel_reminder(task, "nothing waits")
    assert desk.repo.tasks == {} and len(desk.repo.events) == events
