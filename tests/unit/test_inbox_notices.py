"""Inbox notices of a live source that stopped serving (`server.live.app.notices`): an
audit row and a metric when it turns so, and one inbox event per registration, kind and UTC
day when the namespace names a reminder inbox, whose note is a fixed sentence with the
admin's own names."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.live.app import notices
from server.live.domain.model import SourceRow
from server.memory.app import reminders
from server.tasks.app import inbox_notices
from server.tasks.app.inbox_notices import InboxNotice

_DAY = datetime(2026, 3, 4, 10, tzinfo=UTC).timestamp()


def _row() -> SourceRow:
    columns = {f: "" for f in SourceRow.__dataclass_fields__} | {
        "org": "acme",
        "namespace": "team",
        "source_name": "events",
        "source_id": "src-1",
        "version": 1,
        "deleted": 0,
        "port": 0,
        "secure": 1,
        "generation": 0,
        "replica_hosts": [],
        "objects": [],
        "attested_objects": [],
        "value_columns": [],
        "ad_hoc_sql": 0,
        "cluster_reads": 0,
    }
    return SourceRow.of(columns)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {"audit": [], "metric": [], "scheduled": []}

    async def emit(event: str, **kw: Any) -> str:
        out["audit"].append({"event": event, **kw})
        return ""

    async def inbox(org: str, namespace: str) -> str:
        return "team-inbox"

    monkeypatch.setattr(notices.audit, "emit", emit)
    monkeypatch.setattr(
        notices.metrics, "record_live_owner_notice", lambda *, kind: out["metric"].append(kind)
    )
    monkeypatch.setattr(reminders, "reminder_inbox", inbox)
    monkeypatch.setattr(inbox_notices, "schedule", out["scheduled"].append)
    return out


async def test_a_refused_source_tells_its_owners(sent: dict[str, list[Any]]) -> None:
    await notices.notify_owner(
        _row(), kind="refused", subject={"items": ["grants", "quota"]}, turned=True
    )
    [audit] = sent["audit"]
    assert audit["event"] == "live.source.notice" and audit["actor"] == "system:live"
    assert audit["subject"] == {
        "source_id": "src-1",
        "source_name": "events",
        "state": "refused",
        "items": ["grants", "quota"],
    }
    assert sent["metric"] == ["refused"]
    [notice] = sent["scheduled"]
    assert (notice.org, notice.namespace, notice.inbox) == ("acme", "team", "team-inbox")
    assert notice.event == "live.source.refused" and notice.key == ("src-1", "refused")
    assert notice.actor == "process:live_check" and not notice.user_scoped
    assert notice.payload == {"namespace": "team", "source": "events", "items": ["grants", "quota"]}
    assert notice.note == (
        "Live source events in team stopped serving: its checklist failed (grants, quota). "
        "live.source.list shows each item and its fix; after the fix, run "
        '`loom call live.source.check --namespace team --data \'{"name": "events"}\'`.'
    )


async def test_without_a_reminder_inbox_only_the_audit_row_and_metric(
    sent: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(org: str, namespace: str) -> str:
        return ""

    monkeypatch.setattr(reminders, "reminder_inbox", none)
    await notices.notify_owner(_row(), kind="refused", subject={"items": ["readonly"]}, turned=True)
    assert len(sent["audit"]) == 1 and sent["metric"] == ["refused"]
    assert sent["scheduled"] == []


async def test_a_source_still_refused_tells_only_the_inbox(sent: dict[str, list[Any]]) -> None:
    """The turn was audited and counted; a later run schedules the inbox notice again, which
    the inbox stores once a day, so one a failed delivery lost still goes out."""
    await notices.notify_owner(_row(), kind="refused", subject={"items": ["quota"]}, turned=False)
    assert sent["audit"] == [] and sent["metric"] == []
    [notice] = sent["scheduled"]
    assert notice.payload == {"namespace": "team", "source": "events", "items": ["quota"]}


def test_one_notice_per_registration_kind_and_utc_day() -> None:
    notice = InboxNotice(
        "acme",
        "team",
        "team-inbox",
        "live.source.refused",
        key=("src-1", "refused"),
        observed_at=_DAY,
        payload={},
        note="",
        actor="process:live_check",
    )
    same_day = replace(notice, observed_at=_DAY + 3_600, payload={"items": ["quota"]})
    assert inbox_notices.event_id(notice) == inbox_notices.event_id(same_day)
    others = [
        replace(notice, observed_at=_DAY + 86_400),
        replace(notice, key=("src-2", "refused")),
        replace(notice, key=("src-1", "other")),
        replace(notice, event="budget.warning"),
        replace(notice, namespace="other"),
    ]
    ids = {inbox_notices.event_id(n) for n in others}
    assert len(ids) == len(others) and inbox_notices.event_id(notice) not in ids
