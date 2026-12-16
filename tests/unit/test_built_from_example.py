"""The built-from example against an offline HTTP double: it stores the page with the
revision of each source the summary read and `expected_revision: 0`, reads the mark a
revised source leaves, and rebuilds over the page's revision naming the new one."""

from __future__ import annotations

import functools
import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "built_from_page", ROOT / "sdk/python/examples/built_from_page.py"
)
assert SPEC is not None and SPEC.loader is not None
example = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(example)

REFUNDS, SHIPPING, PAGE = "kb/refunds.md", "kb/shipping.md", example.PAGE
MARK = {"mark_id": "m1", "section": "", "cause": "source", "parts": [f"knowledge:ns/{REFUNDS}"]}


def _source(state: str, revision: int, now: int = 0) -> dict[str, Any]:
    return {
        "readable": True,
        "state": state,
        "source_uri": REFUNDS,
        "revision": revision,
        "revision_now": now,
    }


class _Server:
    """Answers each op as a server with a model would: the page reads stale while the
    refunds source is past the revision it was built from."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refunds = 1  # the source's live revision
        self.page = 0  # the page's live revision
        self.built_from = 0  # the refunds revision the page names

    def answer(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "knowledge.synthesize":
            cited = [
                {"source_uri": REFUNDS, "chunk_idx": 0, "revision": self.refunds},
                {"source_uri": SHIPPING, "chunk_idx": 0, "revision": 0},
            ]
            return {"answer": "FAQ", "abstain": False, "cited_chunks": cited}
        if op == "knowledge.get":
            return self._get(body["source_uri"])
        if op == "knowledge.upsert":
            return self._upsert(body)
        return {"outcome": "published"} if op == "knowledge.add" else {}

    def _get(self, uri: str) -> dict[str, Any]:
        if uri != PAGE:
            return {"found": True, "source_uri": uri, "revision": 1}
        stale = self.refunds > self.built_from
        source = (
            _source("revised", self.built_from, self.refunds)
            if stale
            else _source("live", self.built_from)
        )
        marks = [MARK] if stale else []
        return {
            "found": True,
            "revision": self.page,
            "stale_sections": marks,
            "derived_from": [source],
        }

    def _upsert(self, body: dict[str, Any]) -> dict[str, Any]:
        if body["source_uri"] == REFUNDS:
            self.refunds += 1
            return {"outcome": "published"}
        cleared = [MARK] if self.page and self.refunds > self.built_from else []
        self.page += 1
        self.built_from = next(
            s["revision"] for s in body["derived_from"] if s["source_uri"] == REFUNDS
        )
        return {"outcome": "published", "marks_cleared": cleared}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    s = _Server()

    def handle(request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content or b"{}")
        s.calls.append((op, body))
        return httpx.Response(200, json=s.answer(op, body))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.test")
    monkeypatch.setenv("LOOM_API_KEY", "fixture-credential")
    monkeypatch.setenv("LOOM_ORG", "fixture-org")
    monkeypatch.setenv("LOOM_NAMESPACE", "fixture-ns")
    return s


async def test_the_page_names_its_sources_and_is_rebuilt_over_its_revision(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await example.main() == 0
    pages = [b for op, b in server.calls if op == "knowledge.upsert" and b["source_uri"] == PAGE]
    assert [p["expected_revision"] for p in pages] == [0, 1]
    assert [p["derived_from"] for p in pages] == [
        [{"source_uri": REFUNDS, "revision": 1}, {"source_uri": SHIPPING, "revision": 1}],
        [{"source_uri": REFUNDS, "revision": 2}, {"source_uri": SHIPPING, "revision": 1}],
    ]
    (deleted,) = [b for op, b in server.calls if op == "knowledge.bulk_delete"]
    assert sorted(deleted["source_uris"]) == sorted([REFUNDS, SHIPPING, PAGE])
    out = capsys.readouterr().out
    assert f"{REFUNDS}: revised, was 1, now 2" in out and "all checks passed" in out


async def test_an_abstaining_model_stops_the_example(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        server, "answer", lambda op, body: {"abstain": True, "abstain_reason": "no_model"}
    )
    assert await example.main() == 1
    assert not [op for op, b in server.calls if op == "knowledge.upsert"]
