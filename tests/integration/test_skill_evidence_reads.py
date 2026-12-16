"""`skill.get` shows a revision's evidence to those who can read it, and `skill.usage`
marks a draft whose evidence is gone, against a running server.

These tests fail when a deleted entry reads as available or a memory a consolidation
merged reads as gone, when a caller with no grant on a cited namespace is answered an
entry, when a blocked draft has no code for a writer of its namespace or has one for
anybody else, or when a report over 200 drafts checks more than its cap or takes more
than a second.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._consolidation import (
    AGENT,
    VALUES,
    Call,
    caller,
    consolidated,
    merge_answer,
    run_rows,
    written,
)
from tests.integration._eventually import eventually
from tests.integration._skills import folder
from tests.integration.test_skill_evidence import _Bench, _delete
from tests.integration.test_skill_evidence import bench as bench
from tests.integration.test_skill_evidence import stores as stores

GONE = "draft_evidence_gone"
GONE_SENTENCE = (
    "A draft names evidence that no longer exists, so it cannot be published. Save it "
    "again without that evidence."
)
_DRAFTS = 200
_CITED = 50
_READS = 20
# The most entries one report checks, and the bar a capped report answers within.
_CAP = 1_000
_BAR_S = 1.0


def _call(
    bench: _Bench, control_plane_url: str, subject: str, namespaces: list[str], role: str
) -> Call:
    from server.auth.jwt import mint_token

    minted = mint_token(
        subject=subject, org=bench.org, namespaces=namespaces, roles=[role], ttl_seconds=900
    )
    return caller(control_plane_url, minted, bench.org)


async def _evidence(bench: _Bench, call: Call, revision: int = 1) -> dict[str, Any]:
    got = await bench.ok(
        call,
        "skill.get",
        namespace=bench.home,
        name=bench.name,
        revision=revision,
        include_evidence=True,
    )
    assert got["found"], got
    return got


async def _usage(bench: _Bench, call: Call) -> dict[str, Any]:
    return await bench.ok(call, "skill.usage", namespace=bench.home)


async def test_get_marks_a_deleted_entry_gone_and_a_consolidated_one_available(
    monkeypatch: pytest.MonkeyPatch, bench: _Bench, stores: Any
) -> None:
    """A draft cites a memory a consolidation merges, a memory its writer deletes and a
    run. Fails if the merged memory is answered gone or the deleted one available, an
    entry loses its stored position, a plain read answers a field, or a reviewer with
    no grant on the cited namespace is answered an entry, its namespace or an id."""
    ids = await written(bench.author, bench.cited, VALUES)
    lone = await bench.memory("lone", "the loading dock closes at six on fridays")
    run_id = await bench.run()
    entries = [bench.memory_entry(ids["k1"]), bench.memory_entry(lone), bench.run_entry(run_id)]
    await bench.save(entries)
    await _delete(bench, "lone")
    out = await consolidated(
        monkeypatch, stores, bench.org, bench.cited, rows=3, answer=merge_answer("summary")
    )
    assert len(out.consolidated) == 1, out
    # The merge is proven by its ledger row, which the consolidation does not wait for.
    await run_rows(stores, bench.org, bench.cited)

    got = await _evidence(bench, bench.author)

    assert (got["evidence_count"], got["evidence_withheld"]) == (3, False)
    assert got["evidence"] == [
        {"position": 1, **bench.memory_entry(ids["k1"]), "available": True},
        {"position": 2, **bench.memory_entry(lone), "available": False},
        {"position": 3, **bench.run_entry(run_id), "available": True},
    ]

    plain = await bench.ok(
        bench.author, "skill.get", namespace=bench.home, name=bench.name, revision=1
    )
    assert (plain["evidence_count"], plain["evidence"], plain["evidence_withheld"]) == (
        0,
        [],
        False,
    )

    # The reviewer administers the skill's namespace alone: the count, and no entry.
    withheld = await _evidence(bench, bench.reviewer)
    assert (withheld["evidence_count"], withheld["evidence"], withheld["evidence_withheld"]) == (
        3,
        [],
        True,
    )
    assert withheld["contributors"] == ["sa:skill-author"]
    answer = json.dumps(withheld)
    assert not any(secret in answer for secret in (bench.cited, ids["k1"], lone, run_id))


async def test_get_refuses_evidence_at_a_past_record_time(bench: _Bench) -> None:
    """Fails if a read at a past record time is answered with evidence, which is read
    as it is now, or is refused with anything but the 422 that names the way out."""
    await bench.save([])
    r = await bench.author(
        "skill.get",
        {
            "namespace": bench.home,
            "name": bench.name,
            "include_evidence": True,
            "known_as_of": datetime.now(UTC).isoformat(),
        },
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "PAST_TIME_UNSUPPORTED"
    assert "evidence is read as it is now: ask for it without `known_as_of`" in detail["message"]


async def test_usage_marks_a_blocked_draft_for_a_writer_and_for_nobody_else(
    bench: _Bench, control_plane_url: str
) -> None:
    """Revision 1 is published and revision 2 is a draft that cites a memory. Fails if
    the report of a writer of the skill's namespace lacks the code or its sentence once
    the memory is deleted, has it before, or if a viewer of both namespaces is answered
    the code, the sentence or a word of the draft."""
    first = await bench.save([])
    assert (await bench.publish(first)).status_code == 200
    memory_id = await bench.memory()
    await bench.ok(
        bench.author,
        "skill.save",
        namespace=bench.home,
        files=folder(bench.name, "A second cut."),
        expected_revision=1,
        evidence=[bench.memory_entry(memory_id)],
    )
    viewer = _call(bench, control_plane_url, "sa:viewer", [bench.home, bench.cited], "viewer")

    [before] = (await _usage(bench, bench.author))["skills"]
    assert before["stale"] == []

    await _delete(bench, "k")

    async def _marked() -> dict[str, Any] | None:
        # The report's reads are not sequential: a replica may answer a moment behind.
        [skill] = (await _usage(bench, bench.author))["skills"]
        return skill if skill["stale"] else None

    blocked = await eventually(_marked, description="the writer's report to name the draft")
    assert blocked["stale"] == [GONE]
    assert blocked["statement"].endswith(GONE_SENTENCE)
    # The code names no namespace and no id.
    assert bench.cited not in json.dumps(blocked) and memory_id not in json.dumps(blocked)
    # An administrator of the skill's namespace writes it: told, with no grant on the
    # cited namespace.
    [as_reviewer] = (await _usage(bench, bench.reviewer))["skills"]
    assert as_reviewer["stale"] == [GONE]

    report = await _usage(bench, viewer)
    [seen] = report["skills"]
    assert (seen["name"], seen["published_revision"], seen["stale"]) == (bench.name, 1, [])
    assert "evidence" not in json.dumps(report) and "draft" not in json.dumps(report["skills"])


async def test_the_capped_report_answers_within_one_second(
    bench: _Bench, ch_client: Any, control_plane_url: str
) -> None:
    """A namespace of 200 drafts that each cite the same 50 memories, and 20 calls of
    `skill.usage`. Fails if the 95th percentile passes one second, the statement omits
    the count of drafts left out, or a draft past the cap is given the code."""
    values = {f"m{n:02d}": f"{uuid.uuid4().hex} {uuid.uuid4().hex}" for n in range(_CITED)}
    wrote = await bench.ok(
        bench.author,
        "memory.bulk_set",
        namespace=bench.cited,
        agent=AGENT,
        entries=[{"memory_key": key, "value": value} for key, value in values.items()],
    )
    ids = {w["memory_key"]: w["memory_id"] for w in wrote["written"]}
    assert len(ids) == _CITED and all(ids.values()), wrote
    origin = json.dumps({"evidence": [bench.memory_entry(ids[key]) for key in sorted(ids)]})
    # 200 drafts, as their saves store them: a save a draft would spend the test on the
    # namespace's write pace.
    at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    names = [f"notes-{n:03d}" for n in range(_DRAFTS)]
    ch_client.insert(
        "loom.skills",
        [
            [bench.org, bench.home, name, 1, "save", 1, uuid.uuid4().hex * 2, "Deploys.", origin]
            + ["process:sa:skill-author", "asserted", at]
            for name in names
        ],
        column_names=[
            "org",
            "namespace",
            "name",
            "seq",
            "act",
            "revision",
            "content_sha256",
            "description",
            "origin",
            "actor",
            "source_class",
            "at",
        ],
    )
    # One cited memory is gone: the 20 drafts under the cap are marked, the 180 past it
    # are counted.
    await _delete(bench, "m00")
    left_out = _DRAFTS - _CAP // _CITED

    from server.auth.jwt import mint_token

    token = mint_token(
        subject="sa:reporter",
        org=bench.org,
        namespaces=[bench.home],
        roles=["writer"],
        ttl_seconds=900,
    )
    took: list[float] = []
    report: dict[str, Any] = {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        for _ in range(_READS):
            answered = await _timed(client, bench, token, took)
            assert answered.status_code == 200, answered.text
            report = answered.json()

    stale = {s["name"]: s["stale"] for s in report["skills"]}
    assert len(stale) == _DRAFTS
    assert [name for name in names if stale[name]] == names[: _DRAFTS - left_out]
    assert all(stale[name] == [GONE] for name in names[: _DRAFTS - left_out])
    assert report["statement"].endswith(
        f"{left_out} drafts were not checked for evidence that is gone: a report checks "
        f"at most {_CAP:,} entries."
    )
    p95 = sorted(took)[math.ceil(len(took) * 0.95) - 1]
    print(
        f"\nskill.usage, {_DRAFTS} drafts of {_CITED} entries, {_READS} calls:"
        f" p50 {sorted(took)[len(took) // 2] * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms"
    )
    assert p95 <= _BAR_S, f"p95 {p95 * 1000:.0f} ms"


async def _timed(
    client: httpx.AsyncClient, bench: _Bench, token: str, took: list[float]
) -> httpx.Response:
    """One answered `skill.usage` of a writer, its time added to `took`. A call the
    namespace's rate limit refuses waits the time the refusal names and is sent again:
    the wait and the refused send are not timed."""
    for _ in range(20):
        started = time.perf_counter()
        r = await client.post(
            "/v1/skill.usage",
            json={"org": bench.org, "namespace": bench.home},
            headers={"Authorization": f"Bearer {token}"},
        )
        elapsed = time.perf_counter() - started
        if r.status_code != 429:
            took.append(elapsed)
            return r
        await asyncio.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return r
