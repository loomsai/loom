"""The parity replay against a fake server: the hand-computed report for the shared fixture,
the recorded time on every read, read-only tokens before any query, no text in the report,
identical bytes for identical inputs, read ops alone with no model option, the map states
and coverage gaps a cell counts, and every stop, refusal, interrupt and cancellation with
its exit code."""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom.parity import replay
from loom.parity.recording import read_id_map, read_recording

from tests.unit.parity_fake import COVERAGE, FIXTURES, TOKENS, ParityServer

BASE = "http://loom.example.test"
ROOT = Path(__file__).resolve().parents[2]
MAPPED = (
    "--principal-token",
    "bot=env:BOT_TOKEN",
    "--principal-token",
    "person=env:PERSON_TOKEN",
    "--principal-token",
    "reference=env:REF_TOKEN",
)
RECORDED = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
S3_RECORDED = datetime(2026, 10, 1, 8, 30, tzinfo=UTC)
SEARCH, GET, WHOAMI = "/v1/knowledge.search", "/v1/knowledge.get", "/v1/whoami"


def parse(
    tmp_path: Path, *extra: str, recording: Path | None = None, id_map: Path | None = None
) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    replay.add_arguments(ap)
    return ap.parse_args(
        [
            "--recording",
            str(recording or FIXTURES / "recording.jsonl"),
            "--map",
            str(id_map or FIXTURES / "idmap.csv"),
            "--k",
            "3",
            "--out",
            str(tmp_path / "out"),
            *extra,
        ]
    )


async def run(
    tmp_path: Path,
    *extra: str,
    default_token: str | None = None,
    mapped: bool = True,
    id_map: Path | None = None,
) -> int:
    args = parse(tmp_path, *(MAPPED if mapped else ()), *extra, id_map=id_map)
    return await replay.run(args, base_url=BASE, default_token=default_token)


def written(tmp_path: Path) -> tuple[str, str]:
    out = tmp_path / "out"
    return (out / "parity-report.json").read_text(), (out / "parity-report.md").read_text()


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch) -> ParityServer:
    for var, token in TOKENS.items():
        monkeypatch.setenv(var, token)
    return ParityServer().install(monkeypatch)


def queries() -> list[dict[str, Any]]:
    lines = (FIXTURES / "recording.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def cell(report: dict[str, Any], phase: str, principal: str, cls: str) -> dict[str, Any]:
    return next(c for c in report[phase] if (c["principal"], c["class"]) == (principal, cls))


def id_map_with(tmp_path: Path, **rows: str) -> Path:
    """The fixture's id map with the rows of the baseline ids named replaced."""
    lines = (FIXTURES / "idmap.csv").read_text().splitlines()
    path = tmp_path / "idmap.csv"
    changed = [rows.get(line.split(",", 1)[0].replace("-", "_"), line) for line in lines]
    path.write_text("\n".join(changed) + "\n")
    return path


def cancelling_at_search(srv: ParityServer, n: int) -> list[asyncio.Task[Any]]:
    """An override that cancels the task put in the list it returns when the `n`th search
    arrives."""
    target: list[asyncio.Task[Any]] = []
    searches = 0

    def cancel(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        nonlocal searches
        searches += path == SEARCH
        if path == SEARCH and searches == n:
            target[0].cancel()
        return None

    srv.override = cancel
    return target


async def test_the_full_fixture_gives_the_hand_computed_report(
    srv: ParityServer, tmp_path: Path
) -> None:
    assert await run(tmp_path) == 1
    report, markdown = written(tmp_path)
    assert report == (FIXTURES / "expected_report.json").read_text()
    d = json.loads(report)
    failing = {(g["gate"], g["cell"], g["value"]) for g in d["gates"] if g["verdict"] == "fail"}
    assert failing == {
        ("identifier_recall", "bot/identifier_only", 0.8333),
        ("literal_overlap", "bot/identifier_only", 0.8333),
        ("unmapped", "all", 1),
        ("reach_loss", "all", 1),
        ("not_comparable", "all", 2),
    }
    assert [(m["query_id"], m["rank"], m["address"]) for m in d["identifiers"]["misses"]] == [
        ("i2", 3, "doc:i2-c")
    ]
    assert [(x["query_id"], x["address"]) for x in d["identifiers"]["decoys"]] == [
        ("i2", "doc:i2-z"),
        ("m1", "doc:m1-d"),
    ]
    assert "decoys" not in {g["gate"] for g in d["gates"]}
    assert markdown.startswith("# Parity replay: fail\n")
    assert "parity-" not in markdown  # request ids are in the JSON alone


@pytest.mark.parametrize(
    ("classes", "gate", "code"),
    [
        ("semantic,all_words,chat_history", (), 0),
        ("identifier_with_meaning", (), 0),
        ("identifier_with_meaning", ("--identifier-gate",), 1),
    ],
)
async def test_the_verdict_follows_the_classes_and_the_identifier_gate(
    srv: ParityServer, tmp_path: Path, classes: str, gate: tuple[str, ...], code: int
) -> None:
    assert await run(tmp_path, "--classes", classes, *gate) == code
    d = json.loads(written(tmp_path)[0])
    assert d["verdict"] == ("pass" if code == 0 else "fail")
    if gate:
        assert [g for g in d["gates"] if g["verdict"] == "fail"] == [
            {"gate": "decoys", "cell": "all", "value": 1, "threshold": 0, "verdict": "fail"}
        ]


async def test_every_read_carries_the_recorded_time(srv: ParityServer, tmp_path: Path) -> None:
    await run(tmp_path)
    s3 = next(q["query"] for q in queries() if q["query_id"] == "s3")
    reads = [(p, b) for p, b, _ in srv.requests if p in (GET, SEARCH)]
    assert reads
    for path, body in reads:
        own = body["source_uri"].startswith("doc:s3-") if path == GET else body["query"] == s3
        assert datetime.fromisoformat(body["known_as_of"]) == (S3_RECORDED if own else RECORDED)


async def test_as_of_replays_every_read_at_that_time(srv: ParityServer, tmp_path: Path) -> None:
    await run(tmp_path, "--as-of", "2026-11-03T00:00:00+02:00")
    times = {b["known_as_of"] for p, b, _ in srv.requests if p in (GET, SEARCH)}
    assert times == {"2026-11-02T22:00:00.000Z"}


async def test_a_writer_token_refuses_before_any_query(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv.answers["whoami"][TOKENS["BOT_TOKEN"]]["roles"] = ["writer"]
    assert await run(tmp_path) == 1
    assert set(srv.paths()) == {WHOAMI}
    assert "principal 'bot' is refused: it holds the writer role" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


async def test_the_report_holds_no_query_or_passage_text(srv: ParityServer, tmp_path: Path) -> None:
    passages = [
        hit["content"]
        for by_ns in srv.answers["search"].values()
        for by_query in by_ns.values()
        for answer in by_query.values()
        for hit in answer["results"]
    ]
    asked = [q["query"] for q in queries()]
    await run(tmp_path)
    for text in written(tmp_path):
        assert not [q for q in asked if q in text]
        assert not [p for p in passages if p in text]
    await run(tmp_path, "--show-queries")
    report, markdown = written(tmp_path)
    assert all(q in report for q in asked)
    assert '"identifier_text": "x-ab-12"' in report
    assert not [p for p in passages if p in report or p in markdown]


async def test_identical_inputs_give_identical_bytes(srv: ParityServer, tmp_path: Path) -> None:
    async def report(*extra: str) -> str:
        await run(tmp_path, *extra)
        return written(tmp_path)[0]

    assert await report() == await report()
    seven = await report("--sample", "1", "--seed", "7")
    assert seven == await report("--sample", "1", "--seed", "7")
    assert seven != await report("--sample", "1", "--seed", "8")
    assert json.loads(seven)["inputs"]["selected"] == 6


async def test_the_replay_sends_reads_alone_with_no_model_option(
    srv: ParityServer, tmp_path: Path
) -> None:
    await run(tmp_path)
    assert set(srv.paths()) <= {WHOAMI, GET, SEARCH}
    for body in srv.sent(SEARCH):
        assert body["rerank"] == "none" and body["namespace_scope"] == "this"
        assert body["top_k"] == 9
        assert not {"narrow_spans", "glossary", "live_sources", "synthesize", "answer"} & set(body)
    for path, body, headers in srv.requests:
        if path != WHOAMI:
            assert body["consumer"] == "parity-replay"
            assert headers["x-request-id"].startswith("parity-")
            assert len(headers["x-request-id"]) == 31


def test_the_package_imports_no_server_bench_or_model_client() -> None:
    probe = (
        "import sys; sys.path.insert(0, 'sdk/python'); import loom.parity.replay; "
        "print(sorted({m.split('.')[0] for m in sys.modules}))"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True
    )
    loaded = set(json.loads(out.stdout.replace("'", '"')))
    assert not loaded & {"server", "bench", "openai", "anthropic", "clickhouse_connect"}


async def test_a_query_over_two_namespaces_searches_each(srv: ParityServer, tmp_path: Path) -> None:
    await run(tmp_path)
    c2 = next(q["query"] for q in queries() if q["query_id"] == "c2")
    sent = [b for b in srv.sent(SEARCH) if b["query"] == c2]
    assert [(b["namespace"], b["namespace_scope"]) for b in sent] == [
        ("chat", "this"),
        ("chat-old", "this"),
    ]
    row = next(q for q in json.loads(written(tmp_path)[0])["queries"] if q["query_id"] == "c2")
    assert len(row["request_ids"]) == 2


def answer_for(query_id: str, response: httpx.Response) -> Any:
    """An override that answers the search of one query with `response`."""
    text = next(q["query"] for q in queries() if q["query_id"] == query_id)

    def override(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        return response if path == SEARCH and body["query"] == text else None

    return override


def scripted(srv: ParityServer, query_id: str, **change: Any) -> httpx.Response:
    """The scripted search answer of `query_id`, changed."""
    text = next(q["query"] for q in queries() if q["query_id"] == query_id)
    namespace = "chat" if query_id.startswith("c") else "docs"
    token = TOKENS["BOT_TOKEN"] if query_id[-1] in "12" else TOKENS["PERSON_TOKEN"]
    answer = srv.answer(SEARCH, {"namespace": namespace, "query": text}, token).json()
    answer.update(change)
    return httpx.Response(200, json={k: v for k, v in answer.items() if v is not None})


@pytest.mark.parametrize(
    ("response", "said"),
    [
        (
            httpx.Response(422, json={"detail": {"code": "VALIDATION_ERROR", "message": "no"}}),
            "parity: query s1: knowledge.search refused the request (VALIDATION_ERROR); "
            "fix the recording",
        ),
        (
            httpx.Response(401, json={"detail": {"code": "AUTH_INVALID", "message": "no"}}),
            "parity: query s1: knowledge.search refused the request (AUTH_INVALID)",
        ),
        (None, "parity: query s1: the server reranked though the replay sent rerank none"),
        (
            "ignored",
            "parity: not applied by this server: known_as_of; try again after the upgrade",
        ),
        (
            "no coverage",
            "parity: not applied by this server: known_as_of; try again after the upgrade",
        ),
    ],
)
async def test_a_refused_or_unapplied_search_stops_with_no_report(
    srv: ParityServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    response: httpx.Response | str | None,
    said: str,
) -> None:
    if response is None:
        response = scripted(srv, "s1", reranked_by="builtin:openai")
    elif response == "ignored":
        response = scripted(srv, "s1", ignored_args=["known_as_of"])
    elif response == "no coverage":
        response = scripted(srv, "s1", coverage=None)
    assert isinstance(response, httpx.Response)
    srv.override = answer_for("s1", response)
    assert await run(tmp_path) == 1
    assert said in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


async def test_a_search_no_namespace_answers_is_measured_empty(
    srv: ParityServer, tmp_path: Path
) -> None:
    denied = httpx.Response(403, json={"detail": {"code": "AUTH_INSUFFICIENT", "message": "no"}})
    srv.override = answer_for("s1", denied)
    assert await run(tmp_path) == 1
    d = json.loads(written(tmp_path)[0])
    row = next(q for q in d["queries"] if q["query_id"] == "s1")
    cell = next(c for c in d["phase2"] if (c["principal"], c["class"]) == ("bot", "semantic"))
    assert row["outcome"] == "not_readable"
    assert (cell["not_readable"], cell["measured"], cell["recall"]) == (1, 2, 0.5)


@pytest.mark.parametrize(
    "extra",
    [
        ("--principal-token", "bot=bot-viewer-token"),
        ("--principal-token", "bot=env:UNSET_PARITY_TOKEN"),
        ("--principal-token", "bot=env:BOT_TOKEN", "--principal-token", "bot=env:BOT_TOKEN"),
        ("--principal-token", "bot-viewer-token"),
    ],
)
async def test_a_bad_token_mapping_exits_2_before_any_request(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: tuple[str, ...]
) -> None:
    assert await run(tmp_path, *extra, mapped=False) == 2
    assert srv.requests == []
    assert "bot-viewer-token" not in capsys.readouterr().err


async def test_an_unreadable_recording_exits_2_before_any_request(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.jsonl"
    line = queries()[0] | {"class": "other"}
    bad.write_text(json.dumps(line) + "\n")
    args = parse(tmp_path, *MAPPED, recording=bad)
    assert await replay.run(args, base_url=BASE, default_token=None) == 2
    assert srv.requests == []
    assert capsys.readouterr().err.startswith("parity: bad.jsonl:1: class 'other'")


async def test_a_rate_limit_is_waited_out_with_at_most_four_requests_in_flight(
    srv: ParityServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float, *args: Any) -> Any:
        if delay:
            waits.append(delay)
        return await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    limited = [httpx.Response(429, headers={"Retry-After": "2"}, json={"detail": "slow down"})]

    def once(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        return limited.pop() if path == SEARCH and limited else None

    srv.override = once
    assert await run(tmp_path) == 1
    assert waits == [2.0]
    assert written(tmp_path)[0] == (FIXTURES / "expected_report.json").read_text()
    assert 2 <= srv.peak <= replay.IN_FLIGHT


def unlabelled(tmp_path: Path, token: str) -> tuple[Path, ParityServer]:
    """A one-query recording with no principal, and a server that answers it for `token`."""
    path = tmp_path / "unlabelled.jsonl"
    line = {
        "query_id": "u1",
        "class": "semantic",
        "query": "where is the travel policy",
        "namespace": "docs",
        "recorded_at": "2026-11-02T10:00:00Z",
        "ranked": [{"id": "s1-a"}],
    }
    path.write_text(json.dumps(line) + "\n")
    hit = {"source_uri": "doc:s1-a", "content": "Travel policy.", "source_link": None}
    answers = {
        "whoami": {token: {"authenticated": True, "roles": ["viewer"], "wielded_roles": []}},
        "get": {token: {"docs": {"found": ["doc:s1-a"]}}},
        "search": {token: {"docs": {line["query"]: {"results": [hit]}}}},
    }
    return path, ParityServer(answers)


async def test_an_unlabelled_recording_replays_under_the_default_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, srv = unlabelled(tmp_path, "default-viewer-token")
    srv.install(monkeypatch)
    args = parse(tmp_path, recording=path)
    assert await replay.run(args, base_url=BASE, default_token="default-viewer-token") == 0
    d = json.loads(written(tmp_path)[0])
    assert d["principals"] == [{"label": "default", "token": "default"}]
    assert d["inputs"]["single_principal"] is True
    assert srv.tokens_checked() == ["default-viewer-token"]


async def test_a_default_token_mapping_wins_over_the_callers_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path, srv = unlabelled(tmp_path, "mapped-default-token")
    srv.install(monkeypatch)
    monkeypatch.setenv("DEF_TOKEN", "mapped-default-token")
    args = parse(tmp_path, "--principal-token", "default=env:DEF_TOKEN", recording=path)
    assert await replay.run(args, base_url=BASE, default_token="api-key-token") == 0
    assert srv.tokens_checked() == ["mapped-default-token"]
    assert await replay.run(parse(tmp_path, recording=path), base_url=BASE, default_token=None) == 2
    err = capsys.readouterr().err
    assert "no token for principal 'default'" in err
    assert "--principal-token default=env:VAR" in err and "LOOM_API_KEY" in err


async def test_progress_goes_to_standard_error_and_json_to_standard_output(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await run(tmp_path, "--json") == 1
    printed = capsys.readouterr()
    assert "parity: phase 1: 24 of 24 queries" in printed.err
    assert "parity: phase 2: 24 of 24 queries" in printed.err
    assert not [q["query"] for q in queries() if q["query"] in printed.err]
    assert json.loads(printed.out) == json.loads(written(tmp_path)[0])


async def test_an_interrupt_writes_the_report_so_far(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    searches = 0

    def interrupt(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        nonlocal searches
        searches += path == SEARCH
        if path == SEARCH and searches == 10:
            raise KeyboardInterrupt
        return None

    srv.override = interrupt
    assert await run(tmp_path) == 130
    d = json.loads(written(tmp_path)[0])
    assert (d["complete"], d["phase"], d["verdict"], d["gates"]) == (False, 2, "incomplete", [])
    assert 1 <= len(d["queries"]) < 24
    assert len(d["phase1"]) == 12  # phase 1 finished
    assert (
        f"the report so far is in {tmp_path / 'out'}, marked incomplete" in capsys.readouterr().err
    )


async def test_a_selection_of_no_recorded_query_exits_2_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path, srv = unlabelled(tmp_path, "default-viewer-token")
    srv.install(monkeypatch)
    args = parse(tmp_path, "--classes", "chat_history", recording=path)
    assert await replay.run(args, base_url=BASE, default_token="default-viewer-token") == 2
    assert srv.requests == []
    assert "no recorded query is in the classes asked" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


async def test_map_states_count_without_a_read_or_as_stale(
    srv: ParityServer, tmp_path: Path
) -> None:
    id_map = id_map_with(
        tmp_path, s1_a="s1-a,,,excluded,policy", s1_b="s1-b,doc:s1-b,,pending_notice,"
    )
    await run(tmp_path, id_map=id_map)
    phase1 = cell(json.loads(written(tmp_path)[0]), "phase1", "bot", "semantic")
    assert (phase1["hits"], phase1["present"], phase1["map_stale"]) == (6, 4, 1)
    assert phase1["missing"] == {"excluded": 2}
    assert phase1["reasons"] == {"excluded/policy": 2}
    assert "doc:s1-a" not in {b["source_uri"] for b in srv.sent(GET)}


async def test_a_document_no_token_reads_fails_the_not_found_gate_with_its_gaps(
    srv: ParityServer, tmp_path: Path
) -> None:
    gaps = [
        {"kind": "documents", "reason": "retention_window"},
        {"kind": "documents", "reason": "todays", "count": 1},
    ]

    def gapped(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if path != GET or body["source_uri"] != "doc:f4-c":
            return None
        coverage = {**COVERAGE, "complete": False, "gaps": gaps}
        answer = {"found": False, "source_uri": "doc:f4-c", "history_coverage": coverage}
        return httpx.Response(200, json=answer)

    srv.override = gapped
    assert await run(tmp_path, *MAPPED[:4], mapped=False) == 1
    d = json.loads(written(tmp_path)[0])
    phase1 = cell(d, "phase1", "person", "filter_heavy")
    assert phase1["missing"] == {"not_found": 1}
    assert phase1["not_found_gaps"] == {"retention_window": 1}
    gates = {g["gate"]: g for g in d["gates"]}
    assert (gates["not_found"]["value"], gates["not_found"]["verdict"]) == (1, "fail")
    assert "reach_loss" not in gates


async def test_labels_that_share_a_token_read_each_address_once(
    srv: ParityServer, tmp_path: Path
) -> None:
    shared = (*MAPPED[:4], "--principal-token", "reference=env:PERSON_TOKEN")
    assert await run(tmp_path, *shared, mapped=False) == 1
    reads = [(b["namespace"], b["source_uri"], b["known_as_of"]) for b in srv.sent(GET)]
    assert len(reads) == len(set(reads))
    phase1 = cell(json.loads(written(tmp_path)[0]), "phase1", "person", "filter_heavy")
    assert phase1["missing"] == {"not_found": 1}


async def test_a_cancelled_run_writes_the_report_so_far(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = cancelling_at_search(srv, 10)
    task = asyncio.ensure_future(run(tmp_path))
    target.append(task)
    assert await task == 130
    assert task.cancelling() == 0
    d = json.loads(written(tmp_path)[0])
    assert (d["complete"], d["phase"], d["verdict"], d["gates"]) == (False, 2, "incomplete", [])
    assert d["finished"] == len(d["queries"]) < 24
    assert f"interrupted after {d['finished']} of 24 queries" in capsys.readouterr().err


async def test_a_cancelled_replay_raises_the_cancellation(srv: ParityServer) -> None:
    target = cancelling_at_search(srv, 10)
    task = asyncio.ensure_future(
        replay.replay(
            read_recording(FIXTURES / "recording.jsonl"),
            read_id_map(FIXTURES / "idmap.csv"),
            base_url=BASE,
            tokens={"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["PERSON_TOKEN"]},
            default_token=None,
            options=replay.ReplayOptions(k=3),
        )
    )
    target.append(task)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_an_out_folder_that_cannot_be_written_exits_2_before_any_request(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "file").write_text("")
    assert await run(tmp_path, "--out", str(tmp_path / "file" / "out")) == 2
    assert srv.requests == []
    assert "the report cannot be written there" in capsys.readouterr().err


async def test_a_report_that_cannot_be_written_says_so_in_one_line(
    srv: ParityServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def full(*args: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(replay.report, "write", full)
    assert await run(tmp_path) == 2
    err = capsys.readouterr().err.splitlines()
    assert err[-1] == (
        f"parity: the report cannot be written to {tmp_path / 'out'} (No space left on device)"
    )


async def test_a_server_address_no_request_can_go_to_is_an_input_error(
    srv: ParityServer,
) -> None:
    with pytest.raises(replay.InputError, match="the server: .* must be an http"):
        await replay.replay(
            read_recording(FIXTURES / "recording.jsonl"),
            read_id_map(FIXTURES / "idmap.csv"),
            base_url="loom.example.test",
            tokens={"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["PERSON_TOKEN"]},
            default_token=None,
            options=replay.ReplayOptions(k=3),
        )
    assert srv.requests == []


def test_the_benchmark_page_lists_the_filters_the_replay_sends() -> None:
    """Fails when the page that says which recorded filters a replay sends as recorded
    leaves out one `FILTER_FIELDS` holds, or names one it does not: a query with that
    filter would be measured or left out against what the page tells its reader."""
    page = (ROOT / "docs" / "benchmarks" / "running.md").read_text()
    listed = re.search(r"replay's list \(([^)]*)\)", page)
    assert listed is not None
    assert set(re.findall(r"`([a-z_]+)`", listed.group(1))) == replay.FILTER_FIELDS
