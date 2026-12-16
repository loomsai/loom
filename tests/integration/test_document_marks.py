"""Marks of stale sections on the real schema: a wave's mark rows, written in their four
steps, read back open and in history; a close that tombstones the open mark; a user's
erasure of the marks by whole key, with the episodes of the open marks it deletes; and
the purge of an open-mark tombstone past seven days, a newer one kept.

A defect these fail on: a row builder whose columns or types the tables refuse, an
"open" read that serves a closed mark, an erasure whose key match fails on the `Enum8`
cause or the `UUID` episode id, and a purge that deletes a tombstone younger than seven
days or a key revived since."""

from __future__ import annotations

import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.datetimes import naive_utc_now_ms  # noqa: E402
from server.erasure.store import steps_living_documents as living_steps  # noqa: E402
from server.knowledge.app import mark_writes  # noqa: E402
from server.knowledge.app.mark_writes import MarkWrites, WavePlan  # noqa: E402
from server.knowledge.domain import marks  # noqa: E402
from server.knowledge.domain.marks import Close, PartChange  # noqa: E402
from server.knowledge.store import document_marks, document_purge  # noqa: E402
from server.knowledge.store.document_marks import DocIdentity, DocRow  # noqa: E402
from tests.integration._anchored_repo import episodes  # noqa: E402
from tests.integration._in_process import run  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kmarks")
ADA = DocIdentity("agent-1", "ada", "-")


def _ns() -> str:
    return f"km-{uuid.uuid4().hex[:8]}"


def _mark(ns: str, uri: str, at: datetime, key: str = "k1") -> marks.Mark:
    change = PartChange(
        key=key,
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
        repo_id="0123456789",
        code_namespace="acme-billing",
        row_version=1,
    )
    out = marks.raise_parts(
        None,
        [change],
        namespace=ns,
        source_uri=uri,
        cause="code",
        section_key="s1",
        section_path=("Guide", "Billing"),
        section_sha256="h1",
        at=at,
        mark_id=marks.episode_id(ORG, ns, uri, "s1", "code", marks.opened_by(change)),
    )
    assert out is not None
    return out


def _wave(*transitions: tuple[marks.Mark | None, marks.Mark]) -> WavePlan:
    written = MarkWrites()
    for before, after in transitions:
        written.add(ORG, ADA, before=before, after=after, actor="human:ada")
    return WavePlan(marks=written)


def test_a_wave_writes_a_mark_and_its_close_tombstones_the_open_row() -> None:
    ns, uri = _ns(), "doc://guide.md"
    at = naive_utc_now_ms()
    opened = _mark(ns, uri, at)

    async def scenario() -> tuple[Any, ...]:
        await mark_writes.write_wave(_wave((None, opened)), at=at)
        open_now = await document_marks.open_of_documents(ORG, [(ns, uri)])
        (read,) = open_now[(ns, uri)]
        close = Close(
            how="text_changed",
            by="human:ada",
            by_kind="person",
            channel="",
            at=at + timedelta(seconds=1),
        )
        closed = marks.close_parts(read, {"k1"}, close)
        assert closed is not None
        await mark_writes.write_wave(_wave((read, closed)), at=at + timedelta(seconds=1))
        after = await document_marks.open_of_documents(ORG, [(ns, uri)])
        history = await episodes(ORG, ns, uri)
        return read, after, history

    read, after, history = run(scenario)
    assert read.mark_id == opened.mark_id and read.parts == opened.parts and read.version > 0
    assert after.get((ns, uri), []) == []
    (episode,) = history
    assert episode.mark_id == opened.mark_id and not episode.open
    assert episode.closed_how == "text_changed"


def test_a_users_erasure_deletes_their_marks_by_whole_key() -> None:
    ns, uri = _ns(), "doc://erased.md"
    at = naive_utc_now_ms()
    opened = _mark(ns, uri, at)

    async def scenario() -> tuple[Any, ...]:
        await mark_writes.write_wave(_wave((None, opened)), at=at)
        n, touched = await living_steps.delete_by_user(ORG, ["ada"])
        left = await document_marks.open_of_documents(ORG, [(ns, uri)])
        history = await episodes(ORG, ns, uri)
        return n, touched, left, history

    n, touched, left, history = run(scenario)
    assert n >= 3  # the open mark, its episode and its event
    assert (ns, uri) in touched
    assert left.get((ns, uri), []) == [] and history == []


def test_the_purge_deletes_an_open_mark_tombstone_past_seven_days(ch_client: Any) -> None:
    ns = _ns()
    old_at = naive_utc_now_ms() - timedelta(days=8)
    new_at = naive_utc_now_ms() - timedelta(days=1)
    old, recent = _mark(ns, "doc://old.md", old_at), _mark(ns, "doc://new.md", new_at)
    rows = [
        document_marks.open_row(old, DocRow(ORG, ADA, "human:ada", {}, 1), tombstoned_at=old_at),
        document_marks.open_row(recent, DocRow(ORG, ADA, "human:ada", {}, 1), tombstoned_at=new_at),
    ]

    async def scenario() -> int:
        await document_marks.insert(document_marks.OPEN, rows)
        purged, after = 0, None
        while True:
            after, n = await document_purge.purge_page(ORG, document_marks.OPEN, after)
            purged += n
            if after is None:
                return purged

    assert run(scenario) == 1
    left = ch_client.query(
        "SELECT source_uri FROM loom.document_open_marks WHERE org = {org:String}"
        " AND namespace = {ns:String} ORDER BY source_uri",
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    assert [r[0] for r in left] == ["doc://new.md"]
