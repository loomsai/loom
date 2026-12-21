"""`loom memory chain` (the Python SDK's command), against a server answering memory.chain
as its wire model serves it. These tests fail when an edge prints other than as its one
sentence in the answer's order, when a suggestion prints outside its header or as an
edge, when the count of rows not shown leaves out the rows that do not exist, reads wrong
in the singular or names nothing on an empty chain, when a cut answer prints no cut line,
when `--json` prints other than the answer, when a missing key exits other than 1 with its
own line, or when the flags send another direction or depth than they name."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli
from loom.cli_memory_chain import CUT, SUGGESTED, render

from server.memory.api.models_chain import ChainEdge, ChainSuggestion, MemoryChainOutput

SEED = "hyp:ledger-latency"
REFUTES = (
    'exp:latency-run (experiment, done) refutes hyp:ledger-latency (hypothesis, refuted): "p99 '
    'rose to 80 ms with FINAL" (14 Dec, alice).'
)
RESTS = "hyp:ledger-latency (hypothesis, refuted) rests on dec:ledger-locks (decision, decided)."
SUGGESTS = "hyp:ledger-latency rests on req:audit-trail (suggested, said by the assistant)"
NOT_SHOWN_ONE = "1 linked row you cannot read or that does not exist"
NOT_SHOWN_TWO = "2 linked rows you cannot read or that do not exist"


def _edge(sentence: str, day: int) -> ChainEdge:
    return ChainEdge(
        from_key=SEED,
        to_key=f"k{day}",
        relation="depends_on",
        at=datetime(2026, 12, day, tzinfo=UTC),
        sentence=sentence,
    )


def _answer(
    edges: tuple[str, ...] = (), suggested: tuple[str, ...] = (), **over: Any
) -> dict[str, Any]:
    """memory.chain's answer: `edges` newest first, as the server orders them."""
    out = MemoryChainOutput(
        seed=SEED,
        nodes=[],
        edges=[_edge(s, 14 - n) for n, s in enumerate(edges)],
        suggested=[
            ChainSuggestion(
                suggestion_id=f"s{n}",
                what="link",
                from_key=SEED,
                said_by="the assistant",
                sentence=s,
            )
            for n, s in enumerate(suggested)
        ],
        **over,
    )
    return out.model_dump(mode="json")


class _Server:
    """Answers memory.chain with `answer` (a body, or a (status, body) pair) and keeps
    the bodies sent."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.sent: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/memory.chain", request.url.path
        self.sent.append(json.loads(request.content))
        status, body = self.answer if isinstance(self.answer, tuple) else (200, self.answer)
        return httpx.Response(status, json=body)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    server = _Server(_answer())
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-reader-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(server)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return server


def _run(*args: str) -> int:
    return cli.main(["memory", "chain", SEED, "--org", "acme", *args])


def test_render_prints_sentences_newest_first(
    wire: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    # A line break in a row's text stays on the sentence's line.
    wire.answer = _answer((REFUTES, 'a (fact) rests on b (fact): "two\nlines" (3 Dec).'))
    assert _run("--namespace", "team") == 0
    assert (
        capsys.readouterr().out
        == f'{REFUTES}\na (fact) rests on b (fact): "two\\nlines" (3 Dec).\n'
    )
    ((sent,),) = [wire.sent]
    assert {k: sent[k] for k in ("org", "namespace", "memory_key", "direction", "depth")} == {
        "org": "acme",
        "namespace": "team",
        "memory_key": SEED,
        "direction": "why",
        "depth": 3,
    }


def test_suggestions_print_under_their_header() -> None:
    assert render(_answer((REFUTES,), (SUGGESTS,))) == [REFUTES, "", SUGGESTED, SUGGESTS]
    # With no edge, the suggestions alone: no blank line above them, and no "no links".
    assert render(_answer((), (SUGGESTS,))) == [SUGGESTED, SUGGESTS]


def test_the_rows_not_shown_count_names_missing_rows_too() -> None:
    # not_shown counts keys with no live row as well as keys the caller cannot read.
    assert render(_answer((RESTS,), not_shown=1)) == [RESTS, NOT_SHOWN_ONE]
    assert render(_answer((RESTS,), not_shown=2)) == [RESTS, NOT_SHOWN_TWO]


def test_no_edges_with_rows_not_shown_prints_no_links_to_rows_you_can_read() -> None:
    assert render(_answer(not_shown=2)) == ["no links to rows you can read", NOT_SHOWN_TWO]
    assert render(_answer()) == ["no links"]


def test_a_filled_edge_leg_prints_the_cut_line() -> None:
    answer = _answer((REFUTES, RESTS), (SUGGESTS,), not_shown=1, cut=True)
    assert render(answer) == [
        REFUTES,
        RESTS,
        "",
        SUGGESTED,
        SUGGESTS,
        NOT_SHOWN_ONE,
        CUT,
    ]
    assert render(_answer((RESTS,))) == [RESTS]


def test_json_prints_the_answer(wire: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    wire.answer = _answer((REFUTES,), (SUGGESTS,), not_shown=1)
    assert _run("--json") == 0
    assert json.loads(capsys.readouterr().out) == wire.answer


def test_a_missing_key_exits_1(wire: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    missing = {"code": "NOT_FOUND", "message": f"no live row under {SEED!r}"}
    wire.answer = (404, {"detail": missing})
    assert _run() == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"{SEED}: not found\n")
    # A server that does not serve the op answers a bare 404: a refusal, never "not found".
    wire.answer = (404, {"detail": "Not Found"})
    assert _run() == 1
    assert capsys.readouterr().err.startswith("loom memory: [RESOURCE_NOT_FOUND]")


def test_impact_and_both_are_exclusive(wire: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    for flags in (("--impact", "--both"), ("--depth", "5")):
        with pytest.raises(SystemExit) as e:
            _run(*flags)
        assert e.value.code == 2
    capsys.readouterr()
    assert wire.sent == []
    assert _run("--impact", "--depth", "1") == 0
    assert _run("--both", "--depth", "4") == 0
    assert [(s["direction"], s["depth"]) for s in wire.sent] == [("impact", 1), ("both", 4)]
