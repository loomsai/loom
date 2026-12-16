"""`run_links.record_trailers`: the markers a merged PR body's `Loom-Run:` trailers write
while the PR history worker holds the full body."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import run_links
from server.code.domain.run_links import TRAILER_MARKER_VERSION
from server.tasks.store.runs import RunSession
from server.workers.pass_context import PassStopped
from tests.unit.ch_fake import RecordingCH

MERGED = datetime(2030, 2, 3, 4, 5, 6, tzinfo=UTC)
CFG = SimpleNamespace(org="o", repo="acme/widgets", git_remote="https://github.com/acme/widgets")


def _pr(number: int, body: str, head_ref: str = "feat/x") -> SimpleNamespace:
    return SimpleNamespace(
        number=number,
        body=body,
        head_ref=head_ref,
        merged_at=MERGED,
        merge_commit_sha="D" * 40,
    )


def _session(ns: str, sid: str = "s1") -> RunSession:
    return RunSession(
        namespace=ns,
        session_id=sid,
        started_at=MERGED,
        completed_at=None,
        agent="claude",
        user_id="u1",
    )


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    sessions: dict[str, list[RunSession]],
    have: list[dict[str, Any]] | None = None,
) -> RecordingCH:
    async def run_sessions(org: str, run_id: str) -> list[RunSession]:
        assert org == "o"
        return sessions.get(run_id, [])

    monkeypatch.setattr(run_links, "run_sessions", run_sessions)
    ch = RecordingCH().on("SELECT DISTINCT pr_number, namespace, run_id", have or [])
    return ch.install(monkeypatch, "server.code.app.run_links")


@pytest.mark.asyncio
async def test_a_trailer_writes_one_marker_the_same_on_every_ingest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _setup(monkeypatch, {"r1": [_session("ns")]})
    marks = await run_links.record_trailers(CFG, [_pr(12, "Body\n\nLoom-Run: r1\n")])
    assert marks == run_links.TrailerMarks(written=1, ambiguous=0)
    (row,) = ch.inserted("code_run_links")
    assert (row["pr_number"], row["sha"], row["state"], row["source"]) == (
        12,
        "",
        "linked",
        "trailer",
    )
    assert row["version"] == TRAILER_MARKER_VERSION
    assert row["recorded_at"] == row["merged_at"] == MERGED.replace(tzinfo=None)
    assert (row["actor"], row["client"], row["presence"]) == ("", "", "off")
    assert (row["namespace"], row["user_id"], row["session_id"], row["agent"]) == (
        "ns",
        "u1",
        "s1",
        "claude",
    )
    assert (row["branch"], row["merged"], row["merge_sha"]) == ("feat/x", True, "d" * 40)
    assert row["repo_id"] == run_links.repo_id_of_entry(CFG) != ""
    (read,) = ch.statements("SELECT DISTINCT")
    assert read.params["prs"] == [12]


@pytest.mark.asyncio
async def test_a_run_with_a_marker_on_the_pr_gets_none(monkeypatch: pytest.MonkeyPatch) -> None:
    have = [{"pr_number": 12, "namespace": "ns", "run_id": "r1"}]
    ch = _setup(monkeypatch, {"r1": [_session("ns")]}, have)
    assert await run_links.record_trailers(CFG, [_pr(12, "Loom-Run: r1")]) == (0, 0)
    assert ch.inserted("code_run_links") == []


@pytest.mark.asyncio
async def test_a_run_in_two_namespaces_or_none_gets_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """An id two namespaces hold is counted, so an operator sees why it linked nothing;
    an id the org does not hold is no run's."""
    ch = _setup(monkeypatch, {"r1": [_session("ns-a"), _session("ns-b")]})
    body = "Loom-Run: r1\nLoom-Run: unknown"
    prs = [_pr(12, body), _pr(13, "Loom-Run: r1")]
    assert await run_links.record_trailers(CFG, prs) == run_links.TrailerMarks(0, ambiguous=1)
    assert ch.inserted("code_run_links") == []


@pytest.mark.asyncio
async def test_one_marker_read_a_call_and_none_without_a_trailer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _setup(monkeypatch, {"r1": [_session("ns")], "r2": [_session("ns")]})
    prs = [_pr(1, "Loom-Run: r1"), _pr(2, "no trailer"), _pr(3, "Loom-Run: r2\nLoom-Run: r1")]
    assert await run_links.record_trailers(CFG, prs) == (3, 0)
    (read,) = ch.statements("SELECT DISTINCT")
    assert read.params["prs"] == [1, 3]
    quiet = _setup(monkeypatch, {})
    assert await run_links.record_trailers(CFG, [_pr(4, "nothing here")]) == (0, 0)
    assert quiet.calls == []


@pytest.mark.asyncio
async def test_a_stop_after_the_reads_writes_no_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _setup(monkeypatch, {"r1": [_session("ns")]})

    def stop() -> None:
        raise PassStopped

    monkeypatch.setattr(run_links.pass_context, "check_stop", stop)
    with pytest.raises(PassStopped):
        await run_links.record_trailers(CFG, [_pr(12, "Loom-Run: r1")])
    assert ch.inserted("code_run_links") == []
