"""bench/window_classes.py: the default each class picks, the gates, class assignment, the
embedder bound, the reply bound, the record and the replay export's refusal, with no
server, no model and no spend."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from bench import window_classes as wc
from server.knowledge.app.window_settings import setting_name
from server.knowledge.domain.chunking import WINDOW_MARGIN
from server.knowledge.domain.discussion import discussion_kind

PASS = {"verdict": "pass"}
FAIL = {"verdict": "fail"}


def _size(ndcg: float, ndcg_gate: dict[str, Any], recall_gate: dict[str, Any]) -> dict[str, Any]:
    return {"ndcg10": ndcg, "recall10": 0.5, "gate": {"ndcg": ndcg_gate, "recall": recall_gate}}


def _arm(scores: dict[str, float], *, reply_chars: float = 1000.0) -> wc.Arm:
    per_query = {q: {"ndcg@10": v, "recall@10": v} for q, v in scores.items()}
    return wc.Arm(
        per_query,
        windows=10,
        chars_per_window=1200.0,
        reply_chars=reply_chars,
        hit_chars=reply_chars / 2,
    )


def _class_set(n_queries: int, n_docs: int = wc.MIN_CLASS_DOCS) -> wc.ClassSet:
    return wc.ClassSet(
        docs=[{"source_uri": f"beir:prose/d{i}", "content": "text"} for i in range(n_docs)],
        queries={f"prose/q{i}": f"query {i}" for i in range(n_queries)},
    )


def _corpus(root: Path, rows: list[dict[str, Any]], queries: dict[str, str]) -> Path:
    (root / "qrels").mkdir(parents=True)
    (root / "corpus.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    lines = "".join(json.dumps({"_id": q, "text": t}) + "\n" for q, t in queries.items())
    (root / "queries.jsonl").write_text(lines)
    judged = "".join(f"{q}\t{rows[0]['_id']}\t1\n" for q in queries)
    (root / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\n" + judged)
    return root


class FakeServer:
    """The candidate's settings routes: a window setting past `bound` is refused as the
    server refuses it, any other is in force at once."""

    base_url = "http://candidate.example.com"

    def __init__(self, bound: int | None) -> None:
        self.bound = bound
        self.values: dict[str, Any] = {}
        self.sets: list[dict[str, Any]] = []

    def post(self, path: str, body: dict[str, Any]) -> Any:
        if path == "/v1/admin/settings.set":
            self.sets.append(body)
            if self.bound is not None and body.get("value", 0) > self.bound:
                request = httpx.Request("POST", f"{self.base_url}{path}")
                detail = {"code": "VALIDATION_FAILED", "reason": "past_embedder_limit"}
                answer = {"detail": {**detail, "limit": self.bound}}
                response = httpx.Response(422, json=answer, request=request)
                raise httpx.HTTPStatusError("422", request=request, response=response)
            self.values[body["name"]] = None if body.get("clear") else body["value"]
            return {"ok": True}
        if path == "/v1/admin/settings.list":
            name = body["prefix"]
            return {"settings": [{"name": name, "value": self.values.get(name)}]}
        raise AssertionError(f"unexpected call {path}")

    def settings(self, prefix: str) -> dict[str, dict[str, Any]]:
        rows = self.post("/v1/admin/settings.list", {"prefix": prefix})["settings"]
        return {r["name"]: r for r in rows}


def _run(candidate: FakeServer, monkeypatch: pytest.MonkeyPatch) -> wc.Run:
    run = wc.Run(candidate, candidate, "bench", [256, 320, 400, 512], 4.0, "model-a", 0.0)  # type: ignore[arg-type]

    def arm(server: Any, cls: str, arm: str, s: wc.ClassSet) -> wc.Arm:
        return _arm({q: 0.5 for q in s.queries})

    monkeypatch.setattr(wc.Run, "arm", lambda self, *a: arm(*a))
    return run


def test_default_is_best_passing_ndcg() -> None:
    sized = {
        320: _size(0.41, PASS, PASS),
        400: _size(0.43, PASS, PASS),
        512: _size(0.47, FAIL, PASS),  # the best nDCG@10, but its gate failed
    }
    assert wc.choose(sized, 400) == (400, "pass", "400 has the best nDCG@10 of the passing sizes")
    # a tie picks the smaller size
    tied = {320: _size(0.43, PASS, PASS), 400: _size(0.43, PASS, PASS)}
    assert wc.choose(tied, 400)[:2] == (320, "pass")
    # none passing keeps the catalog's default
    assert wc.choose({512: _size(0.47, FAIL, FAIL)}, 400) == (
        400,
        "fail",
        "no size passed: the default stays 400",
    )
    straddles = {320: _size(0.4, FAIL, PASS), 400: _size(0.4, {"verdict": "unresolved"}, PASS)}
    assert wc.choose(straddles, 400)[:2] == (400, "unresolved")


def test_gates_pass_an_equal_size_and_fail_a_worse_one() -> None:
    today = _arm({f"q{i}": 0.6 for i in range(wc.MIN_CLASS_QUERIES)})
    same = _arm({f"q{i}": 0.6 for i in range(wc.MIN_CLASS_QUERIES)})
    worse = _arm({f"q{i}": 0.5 for i in range(wc.MIN_CLASS_QUERIES)})
    s = _class_set(wc.MIN_CLASS_QUERIES)
    record = wc.class_record(s, today, {320: same, 400: worse}, 400, 4.0)
    assert record["arms"]["320"]["gate"]["ndcg"]["verdict"] == "pass"
    assert record["arms"]["320"]["gate"]["recall"]["verdict"] == "pass"
    # 10 points worse on every query: the upper bound is below the -3 point margin
    assert record["arms"]["400"]["gate"]["ndcg"] == {
        "verdict": "fail",
        "delta_pp": -10.0,
        "lb_pp": -10.0,
        "ub_pp": -10.0,
    }
    assert (record["default"], record["verdict"]) == (320, "pass")
    assert record["catalog_default"] == 400


def test_class_withheld_below_300_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = FakeServer(bound=None)
    run = wc.Run(candidate, candidate, "bench", [320], 4.0, "model-a", 0.0)  # type: ignore[arg-type]

    def no_arm(*_: Any) -> wc.Arm:
        raise AssertionError("a withheld class runs no arm")

    monkeypatch.setattr(wc.Run, "arm", no_arm)
    name = "knowledge_window_tokens_prose"
    row = {"name": name, "default": 400, "source": "default"}
    record = run.measure("prose", _class_set(wc.MIN_CLASS_QUERIES - 1), {name: row})
    assert record["verdict"] == "withheld"
    assert record["reason"] == "n < 300"
    assert record["default"] == 400 and record["arms"] == {}
    assert candidate.sets == []  # no setting was touched


def test_corpus_label_disagreement_refuses(tmp_path: Path) -> None:
    code = [{"_id": f"src/m{i}.py", "text": "def f():\n    return 1\n"} for i in range(8)]
    # a file name with no extension: content_class reads it as prose
    prose = [{"_id": f"notes{i}", "text": "A plain sentence of notes."} for i in range(2)]
    root = _corpus(tmp_path / "code", code + prose, {"q1": "a function"})
    with pytest.raises(wc.Stop) as refused:
        wc.class_sets({"code": root}, None)
    assert refused.value.code == 2
    assert "content_class puts 80% of its 10 documents in code" in str(refused.value)


def test_a_class_under_1000_documents_refuses(tmp_path: Path) -> None:
    rows = [{"_id": f"d{i}", "text": "A plain sentence."} for i in range(5)]
    root = _corpus(tmp_path / "prose", rows, {"q1": "a sentence"})
    with pytest.raises(wc.Stop) as refused:
        wc.class_sets({"prose": root}, None)
    assert refused.value.code == 2
    assert str(refused.value) == "class prose has 5 documents; a class needs at least 1,000"


def test_chat_and_transcript_corpora_are_written_as_discussions(tmp_path: Path) -> None:
    rows = [{"_id": f"t{i}", "text": "Ana: hello\nBo: hi"} for i in range(3)]
    docs, _, _ = wc.labelled("chat", _corpus(tmp_path / "chat", rows, {"q": "hello"}))
    chats = wc.as_discussions(docs, wc.LABEL_KINDS["chat"])
    assert {wc.class_of(d) for d in chats} == {"chat"}
    meetings = wc.as_discussions(docs, wc.LABEL_KINDS["transcript"])
    assert {wc.class_of(d) for d in meetings} == {"transcript"}
    # the marker of each kind is the metadata the server reads the kind from
    assert {k: discussion_kind(m) for k, m in wc.DISCUSSION_METADATA.items()} == {
        "chat": "chat",
        "meeting": "meeting",
    }


def test_replay_query_takes_its_best_judged_documents_class() -> None:
    classes = {"a.py": "code", "b": "prose", "c": "tables"}
    assert wc.query_class({"b": 1, "a.py": 2, "c": 2}, classes) == "code"
    assert wc.query_class({"c": 1, "b": 1}, classes) == "tables"  # the first on a tie
    assert wc.query_class({"zz": 3, "b": 0}, classes) is None


def test_size_above_embedder_limit_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    limit = 512
    bound = math.floor(limit * (1 - WINDOW_MARGIN))
    assert bound == 460
    candidate = FakeServer(bound)
    run = _run(candidate, monkeypatch)
    arms = run.sized("prose", _class_set(wc.MIN_CLASS_QUERIES), wc.window_names("prose"))
    assert sorted(arms) == [256, 320, 400]
    assert (run.bound, run.dropped) == (460, [512])
    # the next class drops 512 without asking the server again
    candidate.sets.clear()
    names = wc.window_names("cjk")
    assert sorted(run.sized("cjk", _class_set(wc.MIN_CLASS_QUERIES), names)) == [256, 320, 400]
    assert [b["value"] for b in candidate.sets] == [256, 320, 400]
    record = run.record({}, {"build_commit": "c", "version": "2"}, {"version": "1"}, 0.82, "qrels")
    assert "Past the candidate embedder's bound of 460 tokens: 512" in wc.render(record)


def test_window_settings_are_put_back_however_the_class_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = FakeServer(bound=None)
    run = wc.Run(candidate, candidate, "bench", [320], 4.0, "model-a", 0.0)  # type: ignore[arg-type]
    calls: list[str] = []

    def arm(self: wc.Run, server: Any, cls: str, arm: str, s: wc.ClassSet) -> wc.Arm:
        calls.append(arm)
        if arm != wc.TODAY:
            raise RuntimeError("the arm failed")
        return _arm({q: 0.5 for q in s.queries})

    monkeypatch.setattr(wc.Run, "arm", arm)
    name = "knowledge_window_tokens_prose"
    row = {"name": name, "default": 400, "source": "override", "value": 288}
    with pytest.raises(RuntimeError):
        run.measure("prose", _class_set(wc.MIN_CLASS_QUERIES), {name: row})
    assert calls == [wc.TODAY, "320"]
    # the earlier override is set again, not cleared
    assert candidate.sets == [{"name": name, "value": 320}, {"name": name, "value": 288}]


def test_a_structural_class_sets_the_cjk_window_with_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = FakeServer(bound=None)
    run = _run(candidate, monkeypatch)
    run.sizes = [320, 512]
    code, cjk = "knowledge_window_tokens_code", "knowledge_window_tokens_cjk"
    rows = {n: {"name": n, "default": 400, "source": "default"} for n in (code, cjk)}
    record = run.measure("code", _class_set(wc.MIN_CLASS_QUERIES), rows)
    assert sorted(record["arms"]) == ["320", "512", wc.TODAY]
    # CJK code at 512 is not windowed at the cjk default of 400: a tie keeps it code
    assert [(b["name"], b.get("value")) for b in candidate.sets[:4]] == [
        (code, 320),
        (cjk, 320),
        (code, 512),
        (cjk, 512),
    ]
    assert candidate.sets[4:] == [{"name": cjk, "clear": True}, {"name": code, "clear": True}]
    assert wc.window_names("prose") == ["knowledge_window_tokens_prose"]
    # what class_of assumes holds on the server too: CJK code is code at any even windows
    text = "def f():\n    return '数据处理和分析结果'\n" * 3
    doc = {"source_uri": "beir:src/m.py", "content": text}
    assert wc.class_of(doc) == "code"


def test_a_class_given_twice_refuses() -> None:
    with pytest.raises(wc.Stop) as refused:
        wc.corpus_dirs([("prose", Path("a")), ("code", Path("b")), ("prose", Path("c"))])
    assert refused.value.code == 2
    assert str(refused.value) == "--corpus names prose twice: give one corpus per class"
    assert wc.corpus_dirs([("prose", Path("a"))]) == {"prose": Path("a")}


def test_a_reused_checks_refusal_exits_2(tmp_path: Path) -> None:
    root = _corpus(tmp_path / "prose", [{"_id": "d1", "text": "A sentence."}], {"q1": "a"})
    (root / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\nq9\td1\t1\n")
    with pytest.raises(wc.Stop) as refused:
        wc.class_sets({"prose": root}, None)
    assert refused.value.code == 2 and "no query" in str(refused.value)


def test_embedders_match_in_model_and_width() -> None:
    a = {"embedding_model": "model-a", "embedding_dim": 1024}
    assert wc.same_embedder(a, dict(a)) == "model-a"
    with pytest.raises(wc.Stop) as refused:
        wc.same_embedder({**a, "embedding_dim": 512}, a)
    assert refused.value.code == 2
    assert str(refused.value) == (
        "the baseline server embeds with model-a at 1024 dimensions, the candidate with "
        "model-a at 512"
    )


class SettingsServer:
    """A server's settings list, read by prefix."""

    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values

    def settings(self, prefix: str) -> dict[str, dict[str, Any]]:
        return {n: {"name": n, "value": v} for n, v in self.values.items() if n.startswith(prefix)}


def _settings(values: dict[str, Any]) -> wc.Server:
    return cast(wc.Server, SettingsServer(values))


def test_the_baseline_cuts_the_character_windows() -> None:
    windows = {setting_name(c): 400 for c in wc.CLASSES}
    candidate = _settings({**windows, wc.STRIDE_SHARE: 0.82, wc.REFRESH: 10.0})
    chunks = {"knowledge_chunk_size": 1500, "knowledge_chunk_stride": 1230}
    baseline = _settings({**chunks, "knowledge_chunk_terms_interval": 60})
    assert set(wc.window_rows(candidate, baseline)) == {*windows, wc.STRIDE_SHARE}
    # an override of the character windows would measure other windows than the record says
    with pytest.raises(wc.Stop) as refused:
        wc.window_rows(candidate, _settings({**chunks, "knowledge_chunk_size": 1200}))
    assert refused.value.code == 2
    assert str(refused.value) == (
        "the baseline server has knowledge_chunk_size 1200, knowledge_chunk_stride 1230, "
        "not 1500 and 1230: clear its overrides"
    )
    # every process re-reads overrides each interval, at least a second apart
    assert wc.spread_seconds(candidate) == 11.0
    assert wc.spread_seconds(_settings({wc.REFRESH: 0.2})) == 2.0


def test_a_setting_not_in_force_stops_the_run() -> None:
    candidate = FakeServer(bound=None)
    name = "knowledge_window_tokens_prose"
    candidate.values[name] = 400  # every read answers the value before the change
    ticks = iter(range(0, 100, 10))
    with pytest.raises(wc.Stop) as stopped:
        wc.wait_in_force(candidate, name, 320, clock=lambda: next(ticks), sleep=lambda _: None)  # type: ignore[arg-type]
    assert stopped.value.code == 3
    assert str(stopped.value) == f"{name} is 400, not 320, 30 s after it was set"


class FakeSession:
    """A `loom_search` session that answers each call with the next of `answers`: a result,
    or an exception to raise."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls = 0

    async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "tools/call" and params["name"] == wc.SEARCH_TOOL
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://candidate.example.com/mcp")
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError(str(code), request=request, response=response)


def test_a_transient_search_failure_is_tried_again() -> None:
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    hits = [{"content": "a" * 30}, {"content": "b" * 12}, {"source_uri": "beir:x"}]
    found = {"content": [], "structuredContent": {"knowledge": {"results": hits}}}
    limited = {"isError": True, "structuredContent": {"code": "RATE_LIMITED", "retry_after_s": 3}}
    session = FakeSession(limited, _status(503), httpx.ConnectError("reset"), found)
    result = asyncio.run(wc.search_reply(session, "a query", sleep=sleep))
    assert result == found and session.calls == 4
    assert waits == [3.0, 4.0, 8.0]  # the refusal's own wait, then doubling
    assert wc.hit_chars(result) == 42
    # a refusal that names no wait stops at once, and so does a 4xx
    refused = {"isError": True, "structuredContent": {"code": "AUTH_INSUFFICIENT"}}
    with pytest.raises(SystemExit, match="loom_search answered AUTH_INSUFFICIENT"):
        asyncio.run(wc.search_reply(FakeSession(refused), "a query", sleep=sleep))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(wc.search_reply(FakeSession(_status(401)), "a query", sleep=sleep))
    # past TOOL_ATTEMPTS the failure stands
    busy = FakeSession(*[_status(429)] * wc.TOOL_ATTEMPTS)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(wc.search_reply(busy, "a query", sleep=sleep))
    assert busy.calls == wc.TOOL_ATTEMPTS


def test_the_record_is_written_after_each_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sets = {c: _class_set(wc.MIN_CLASS_QUERIES) for c in wc.CLASSES}
    monkeypatch.setattr(wc, "class_sets", lambda *_: sets)
    instrument = {"embedding_model": "model-a", "embedding_dim": 8, "build_commit": "c"}
    monkeypatch.setattr(wc.Server, "instrument", lambda self: {**instrument, "version": "2"})
    rows = {setting_name(c): {"default": 400} for c in wc.CLASSES}
    monkeypatch.setattr(wc, "window_rows", lambda *_: {**rows, wc.STRIDE_SHARE: {"value": 0.82}})
    monkeypatch.setattr(wc, "spread_seconds", lambda _: 0.0)
    measured: list[str] = []

    def measure(self: wc.Run, cls: str, s: wc.ClassSet, rows: Any) -> dict[str, Any]:
        if measured:
            raise RuntimeError("the second class failed")
        measured.append(cls)
        return wc.class_record(s, None, {}, 400, 4.0)

    monkeypatch.setattr(wc.Run, "measure", measure)
    out = tmp_path / "record.json"
    args = argparse.Namespace(
        corpus=[],
        replay=None,
        out=out,
        base_url="http://candidate.example.com",
        baseline_url="http://baseline.example.com",
        token_env="NO_SUCH_TOKEN",
        baseline_token_env="NO_SUCH_TOKEN",
        org="bench",
        sizes=[320],
        gate_band=4.0,
    )
    with pytest.raises(RuntimeError):
        wc.run(args)
    record = json.loads(out.read_text())
    assert record["partial"] is True and list(record["classes"]) == ["prose"]
    assert "Partial: 1 of 6 classes measured" in wc.render(record)


def test_reply_growth_bound() -> None:
    def classes(chosen: float) -> dict[str, Any]:
        arms = {wc.TODAY: {"reply_chars": 1000.0}, "320": {"reply_chars": chosen}}
        return {"prose": {"arms": arms, "default": 320, "n_queries": 300}}

    ratio, covered = wc.reply_ratio(classes(1110.0))
    assert covered == ["prose"] and ratio == pytest.approx(1.11)
    with pytest.raises(wc.Stop) as grew:
        wc.check_replies(ratio)
    assert grew.value.code == 4
    assert str(grew.value) == "replies grow 11.0%: above the 10% bound"
    wc.check_replies(wc.reply_ratio(classes(1100.0))[0])
    # a class not measured at its default is left out
    withheld = {"code": {"arms": {}, "default": 400, "n_queries": 10}}
    assert wc.reply_ratio({**classes(1000.0), **withheld}) == (1.0, ["prose"])


def test_report_carries_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_doc, secret_query = "acme-quarterly-plan-text", "where is the acme roadmap"
    query_id, address = "replay/q-acme-0001", "beir:replay/docs.example.com/plan.md"
    s = wc.ClassSet(
        docs=[{"source_uri": address, "content": secret_doc}] * wc.MIN_CLASS_DOCS,
        queries={f"{query_id}-{i}": secret_query for i in range(wc.MIN_CLASS_QUERIES)},
    )
    today = _arm({q: 0.5 for q in s.queries}, reply_chars=900.0)
    same = _arm({q: 0.5 for q in s.queries}, reply_chars=950.0)
    classes = {"prose": wc.class_record(s, today, {320: same}, 400, 4.0)}
    candidate = FakeServer(bound=None)
    run = wc.Run(candidate, candidate, "bench", [320], 4.0, "model-a", 0.0)  # type: ignore[arg-type]
    record = run.record(classes, {"build_commit": "c", "version": "2"}, {"version": "1"}, 0.82, "x")
    text = json.dumps(record) + "\n".join(wc.render(record))
    for private in (secret_doc, secret_query, query_id, address, "acme"):
        assert private not in text
    assert record["reply_ratio"] == round(950 / 900, 4)
    assert record["hit_ratio"] == round(475 / 450, 4)
    assert record["stride_chars"] == {"prose": round(1200 * 0.82)}
    assert "knowledge_window_tokens_prose: 400 -> 320" in wc.render(record)


def test_export_refuses_repo_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(wc.ROOT)
    argv = ["export-replay", "--recording", "r.jsonl", "--id-map", "m.csv", "--org", "acme"]
    assert wc.main([*argv, "--out", "bench/out/x"]) == 2
    assert "write it outside the repository" in capsys.readouterr().err
    assert not (wc.ROOT / "bench" / "out" / "x").exists()


def test_a_replay_query_is_judged_on_its_recorded_top_10(tmp_path: Path) -> None:
    parity = wc.parity_recording()
    lines = [
        {
            "query_id": "q1",
            "class": "semantic",
            "query": "refund window",
            "namespace": "support",
            "recorded_at": "2026-01-02T00:00:00+00:00",
            "ranked": [{"id": f"b{i}", "link": ""} for i in range(12)],
        }
    ]
    (tmp_path / "r.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    rows = "".join(f"b{i},doc/{i % 11}.md,,mapped,\n" for i in range(12))
    (tmp_path / "m.csv").write_text("baseline_id,address,namespace,state,reason\n" + rows)
    recording = parity.read_recording(tmp_path / "r.jsonl")
    id_map = parity.read_id_map(tmp_path / "m.csv")
    assert wc.placements(recording, id_map, None)["b3"] == ["support"]
    # b11 shares b0's address; b1 was not read
    addresses = {f"b{i}": f"doc/{i % 11}.md" for i in range(12) if i != 1}
    queries, qrels = wc.replay_judgements(recording, None, addresses)
    assert queries == {"q1": "refund window"}
    assert qrels == {"q1": {f"doc/{i}.md": 1 for i in range(10) if i != 1}}
