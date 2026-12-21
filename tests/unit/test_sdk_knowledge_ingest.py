"""The SDK's file ingest: `knowledge.upload` sends the bytes as they are with
their sha256, `knowledge.ingest` names the upload, and `wait_for_ingest`
follows the job until it ends."""

from __future__ import annotations

import functools
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, SyncAgent


class _Server:
    """A scripted server: what each route was sent, and jobs that end in
    `state` after `running` polls in `stage`. An upload answers `fmt` as its format
    when given, an ingest names `ignored` in `ignored_args`, and knowledge.formats
    answers `max_media_seconds` for audio and video, or `formats_status` when not 200."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        state: str = "ready",
        running: int = 1,
        refused: int = 0,
        fmt: str = "",
        stage: str = "parse",
        ignored: list[str] | None = None,
        max_media_seconds: float | None = 7_200,
        formats_status: int = 200,
    ):
        self.state, self.running, self.refused = state, running, refused
        self.fmt, self.stage, self.ignored = fmt, stage, ignored or []
        self.max_media_seconds, self.formats_status = max_media_seconds, formats_status
        self.requests: list[httpx.Request] = []
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(self._handle)),
        )

    def _handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        op = req.url.path.removeprefix("/v1/")
        if op == "knowledge.upload":
            if self.refused:
                self.refused -= 1
                return httpx.Response(
                    429, headers={"Retry-After": "2"}, json={"detail": {"code": "RATE_LIMITED"}}
                )
            up = {"upload_id": "up-1", "size": len(req.content)}
            return httpx.Response(201, json={**up, **({"format": self.fmt} if self.fmt else {})})
        if op == "knowledge.ingest":
            job = {"ingestion_id": "job-1", "state": "pending", "ignored_args": self.ignored}
            return httpx.Response(200, json=job)
        if op == "knowledge.ingest_status" and self.state == "gone":
            return httpx.Response(200, json={"found": False, "ingestion_id": "job-1"})
        if op == "knowledge.ingest_status":
            polls = sum(r.url.path.endswith("ingest_status") for r in self.requests)
            running = polls <= self.running
            state, stage = ("processing", self.stage) if running else (self.state, "")
            return httpx.Response(
                200, json={"found": True, "state": state, "stage": stage, "revision": 2}
            )
        if op == "knowledge.formats" and self.formats_status != 200:
            return httpx.Response(self.formats_status, json={"detail": {"code": "FORBIDDEN"}})
        if op == "knowledge.formats":
            bound = {"max_media_seconds": self.max_media_seconds}
            formats = [
                {"format": "pdf"},
                {"format": "audio", **bound},
                {"format": "video", **bound},
            ]
            return httpx.Response(200, json={"formats": formats})
        return httpx.Response(200, json={"found": True, "cancelled": True})

    def sent(self, op: str) -> list[dict[str, Any]]:
        return [dict(json.loads(r.content)) for r in self.requests if r.url.path == f"/v1/{op}"]

    def body(self, op: str) -> dict[str, Any]:
        (req,) = [r for r in self.requests if r.url.path == f"/v1/{op}"]
        return dict(json.loads(req.content))


SLEPT: list[float] = []


@pytest.fixture(autouse=True)
def _no_poll_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    real_sleep = asyncio.sleep
    SLEPT.clear()

    async def _sleep(delay: float) -> None:
        SLEPT.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("loom.knowledge.asyncio.sleep", _sleep)
    monkeypatch.setattr("loom.transport.asyncio.sleep", _sleep)


def _agent() -> Agent:
    return Agent("acme", "support", "a", base_url="http://loom.test", api_key="k", auto_run=False)


async def test_upload_sends_the_bytes_as_they_are_with_their_sha256(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch)
    data = b"%PDF-1.7 \x00\xff raw"
    async with _agent() as a:
        up = await a.knowledge.upload(data, "spec.pdf", content_type="application/pdf")
    assert up["upload_id"] == "up-1"
    (req,) = server.requests
    assert req.method == "POST" and req.content == data
    assert req.headers["Content-Type"] == "application/octet-stream"
    assert req.headers["Authorization"] == "Bearer k"
    assert dict(req.url.params) == {
        "org": "acme",
        "namespace": "support",
        "filename": "spec.pdf",
        "content_type": "application/pdf",
        "sha256": hashlib.sha256(data).hexdigest(),
    }


async def test_an_upload_the_rate_limit_refused_is_sent_again_after_its_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch, refused=2)
    async with _agent() as a:
        up = await a.knowledge.upload(b"bytes", "n.txt")
    # A 429 stores nothing, so the same bytes go again once the server's hint has passed.
    assert up["upload_id"] == "up-1" and SLEPT == [2.0, 2.0]
    assert [r.content for r in server.requests] == [b"bytes"] * 3


async def test_an_upload_past_the_pacing_budget_raises_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom.errors import RateLimited

    _Server(monkeypatch, refused=10)
    agent = Agent(
        "acme",
        "support",
        "a",
        base_url="http://loom.test",
        api_key="k",
        auto_run=False,
        ratelimit_max_wait_s=3,
    )
    async with agent as a:
        with pytest.raises(RateLimited):
            await a.knowledge.upload(b"bytes", "n.txt")
    assert SLEPT == [2.0, 1.0]  # the budget's last second, then it surfaces


async def test_ingest_names_the_upload_and_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(monkeypatch)
    async with _agent() as a:
        job = await a.knowledge.ingest(
            "up-1",
            source_uri="repo://spec.pdf",
            tags=["rfc"],
            expected_revision=1,
            options={"format": "markdown"},
        )
    assert job["ingestion_id"] == "job-1"
    body = server.body("knowledge.ingest")
    assert (body["org"], body["namespace"], body["upload_id"]) == ("acme", "support", "up-1")
    assert (body["source_uri"], body["tags"], body["expected_revision"]) == (
        "repo://spec.pdf",
        ["rfc"],
        1,
    )
    assert body["options"] == {"format": "markdown"} and body["allow_partial"] is False


_SOURCE = {
    "source_link": "https://pages.example.com/spec",
    "source_modified_at": "2024-05-01T12:00:00+02:00",
    "source_class": "external",
}


async def test_ingest_sends_the_source_link_date_and_class_only_when_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `ingest` drops one of the three, renames one, or sends a key the
    caller did not give."""
    server = _Server(monkeypatch)
    async with _agent() as a:
        await a.knowledge.ingest("up-1", source_uri="repo://spec.pdf", **_SOURCE)
        await a.knowledge.ingest("up-1", source_uri="repo://spec.pdf")
    given, plain = [
        json.loads(r.content) for r in server.requests if r.url.path == "/v1/knowledge.ingest"
    ]
    assert {name: given[name] for name in _SOURCE} == _SOURCE
    assert not set(_SOURCE) & set(plain)


async def test_ingest_file_passes_them_to_ingest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    doc = tmp_path / "spec.md"
    doc.write_bytes(b"# Spec")
    server = _Server(monkeypatch)
    async with _agent() as a:
        queued = await a.knowledge.ingest_file(doc, wait=False, **_SOURCE)
    assert queued["state"] == "pending"
    body = server.body("knowledge.ingest")
    assert {name: body[name] for name in _SOURCE} == _SOURCE


async def test_wait_for_ingest_returns_the_status_once_the_job_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch, state="partial", running=3)
    async with _agent() as a:
        status = await a.knowledge.wait_for_ingest("job-1")
    assert (status["state"], status["revision"]) == ("partial", 2)
    assert len(server.requests) == 4  # three polls while it ran, one that saw it end


async def test_wait_for_ingest_times_out_while_the_job_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Server(monkeypatch, running=10**6, stage="transcribe")
    async with _agent() as a:
        with pytest.raises(TimeoutError) as raised:
            await a.knowledge.wait_for_ingest("job-1", timeout_s=0)
    assert str(raised.value) == (
        "ingestion job-1 is still processing (transcribe) after 0s; it goes on on the server,"
        " and knowledge.ingest_status follows it"
    )


async def test_wait_for_ingest_doubles_its_pause_while_the_job_transcribes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a transcription, which can take hours, is polled every second, or a
    job past it keeps the long pause."""
    _Server(monkeypatch, running=8, stage="transcribe")
    async with _agent() as a:
        await a.knowledge.wait_for_ingest("job-1")
    assert SLEPT == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
    SLEPT.clear()
    _Server(monkeypatch, running=3, stage="parse")
    async with _agent() as a:
        await a.knowledge.wait_for_ingest("job-1", poll_s=0.5)
    assert SLEPT == [0.5, 0.5, 0.5]


async def test_wait_for_ingest_never_sleeps_past_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the last pause runs its whole length past `timeout_s`."""
    import types

    clock = [0.0]

    async def _sleep(delay: float) -> None:
        SLEPT.append(delay)
        clock[0] += delay

    monkeypatch.setattr("loom.knowledge.time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr("loom.knowledge.asyncio.sleep", _sleep)
    _Server(monkeypatch, running=10**6, stage="transcribe")
    async with _agent() as a:
        with pytest.raises(TimeoutError):
            await a.knowledge.wait_for_ingest("job-1", timeout_s=10)
    assert SLEPT == [1.0, 2.0, 4.0, 3.0] and clock[0] == 10.0


async def test_wait_for_ingest_returns_at_once_for_a_job_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _Server(monkeypatch, state="gone")
    async with _agent() as a:
        status = await a.knowledge.wait_for_ingest("job-1")
    assert status["found"] is False and len(server.requests) == 1 and SLEPT == []


async def test_ingest_file_uploads_ingests_and_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    doc = tmp_path / "runbook.md"
    doc.write_bytes(b"# Runbook")
    server = _Server(monkeypatch)
    async with _agent() as a:
        status = await a.knowledge.ingest_file(doc, title="Runbook")
        queued = await a.knowledge.ingest_file(doc, source_uri="repo://r.md", wait=False)
    assert status["state"] == "ready" and queued["state"] == "pending"
    first, second = [r for r in server.requests if r.url.path == "/v1/knowledge.ingest"]
    # The file's path names it, as the CLI's documents are named.
    assert json.loads(first.content)["source_uri"] == f"file://{doc.resolve()}"
    assert json.loads(first.content)["title"] == "Runbook"
    assert json.loads(second.content)["source_uri"] == "repo://r.md"
    assert json.loads(second.content)["title"] == "runbook"  # the name less its extension
    uploads = [r for r in server.requests if r.url.path == "/v1/knowledge.upload"]
    assert [r.url.params["filename"] for r in uploads] == ["runbook.md", "runbook.md"]


async def test_ingest_file_leaves_a_json_transcripts_title_to_the_file_unless_given_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    doc = tmp_path / "pricing.transcript.json"
    doc.write_bytes(b'{"title": "Pricing review", "turns": []}')
    server = _Server(monkeypatch)
    async with _agent() as a:
        await a.knowledge.ingest_file(doc, wait=False)
        await a.knowledge.ingest_file(doc, wait=False, title="Q4 pricing")
    ingests = [r for r in server.requests if r.url.path == "/v1/knowledge.ingest"]
    # An ingest that names no title has the server take the file's own.
    assert [json.loads(r.content)["title"] for r in ingests] == ["", "Q4 pricing"]


async def test_ingest_file_sends_the_transcription_options_of_an_audio_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a keyword is dropped or renamed, an unset one is sent, or the
    keywords replace a `transcription` given whole instead of adding to it."""
    call = tmp_path / "standup.m4a"
    call.write_bytes(b"\x00\x00\x00\x20ftypM4A ")
    server = _Server(monkeypatch, fmt="audio")
    async with _agent() as a:
        await a.knowledge.ingest_file(call, wait=False, language="en", vocabulary=["Loom"])
        await a.knowledge.ingest_file(call, wait=False)
        await a.knowledge.ingest_file(
            call,
            wait=False,
            diarize=False,
            participants=[{"name": "Ana Silva", "email": "ana@example.com"}],
            transcription={"language": "pt-BR", "started_at": "2026-03-02T09:30:00+00:00"},
        )
    keyed, plain, merged = server.sent("knowledge.ingest")
    assert keyed["transcription"] == {"language": "en", "vocabulary": ["Loom"]}
    assert "transcription" not in plain
    assert merged["transcription"] == {
        "language": "pt-BR",
        "started_at": "2026-03-02T09:30:00+00:00",
        "diarize": False,
        "participants": [{"name": "Ana Silva", "email": "ana@example.com"}],
    }


async def test_ingest_file_sends_no_transcription_for_a_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a document upload carries the options, which the server names ignored
    on any format but audio and video, so the document stored raises NotAppliedError."""
    doc = tmp_path / "spec.pdf"
    doc.write_bytes(b"%PDF-1.7")
    server = _Server(monkeypatch, fmt="pdf")
    async with _agent() as a:
        status = await a.knowledge.ingest_file(doc, language="en")
    assert status["state"] == "ready"
    assert "transcription" not in server.body("knowledge.ingest")


async def test_ingest_file_raises_when_the_server_did_not_apply_the_transcription(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from loom.errors import NotAppliedError

    call = tmp_path / "standup.m4a"
    call.write_bytes(b"\x00\x00\x00\x20ftypM4A ")
    _Server(monkeypatch, fmt="audio", ignored=["transcription"])
    async with _agent() as a:
        with pytest.raises(NotAppliedError) as raised:
            await a.knowledge.ingest_file(call, language="en")
    assert raised.value.stored is True


@pytest.mark.parametrize(
    ("fmt", "max_media_seconds", "waited"),
    [("pdf", 7_200, 600.0), ("audio", 7_200, 15_000.0), ("video", None, 15_000.0)],
)
async def test_ingest_file_sizes_its_wait_by_the_format(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fmt: str,
    max_media_seconds: float | None,
    waited: float,
) -> None:
    """Fails when a recording is given a document's ten minutes, the wait ignores the
    deployment's media bound, or a document upload reads the formats listing."""
    upload = tmp_path / f"upload.{fmt}"
    upload.write_bytes(b"bytes")
    server = _Server(monkeypatch, fmt=fmt, max_media_seconds=max_media_seconds)
    async with _agent() as a:
        seen: list[float] = []
        wait = a.knowledge.wait_for_ingest

        async def _spy(ingestion_id: str, *, timeout_s: float) -> dict[str, Any]:
            seen.append(timeout_s)
            return await wait(ingestion_id, timeout_s=timeout_s)

        monkeypatch.setattr(a.knowledge, "wait_for_ingest", _spy)
        await a.knowledge.ingest_file(upload)
        await a.knowledge.ingest_file(upload, timeout_s=5)
    assert seen == [waited, 5]
    listings = server.sent("knowledge.formats")
    assert listings == ([] if fmt == "pdf" else [{"org": "acme", "namespace": "support"}])


async def test_ingest_file_queues_nothing_when_its_wait_cannot_be_sized(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the formats listing is read after the job is queued: a read that fails
    would then lose the job's id, and a retry would pay for a second transcription."""
    from loom.errors import LoomError

    call = tmp_path / "standup.m4a"
    call.write_bytes(b"\x00\x00\x00\x20ftypM4A ")
    server = _Server(monkeypatch, fmt="audio", formats_status=403)
    async with _agent() as a:
        with pytest.raises(LoomError):
            await a.knowledge.ingest_file(call)
    assert server.sent("knowledge.ingest") == []


def test_the_sync_agent_ingests_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    doc = tmp_path / "n.txt"
    doc.write_text("hello")
    _Server(monkeypatch)
    with SyncAgent("acme", "support", "a", base_url="http://loom.test", api_key="k") as a:
        assert a.knowledge.ingest_file(doc)["state"] == "ready"
        assert a.knowledge.ingest_cancel("job-1")["cancelled"] is True
