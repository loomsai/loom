"""bench/beam.py — the pure halves of the BEAM adapter: chat → sessions,
question loading, BEAM's event-ordering metric (Kendall τ_b × F1), rubric
aggregation, judge-JSON tolerance, evidence recall; and `--answerer agent`, whose paid
stages run end to end against `raw_sessions_fakes.FakeWorld` (the Loom server and the
Anthropic API in one MockTransport)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bench import beam, bench_namespaces, raw_sessions
from bench.agent_loop import SpendLedger
from bench.raw_sessions import Extraction, Progress, heartbeat_line, read_jsonl
from server.llm import traits
from server.observability.cost_accumulator import turn_cost_usd
from tests.unit.raw_sessions_fakes import CLAIMS, MODEL, FakeWorld, jwt


def _chat() -> list[dict]:
    return [
        {
            "batch_number": 1,
            "time_anchor": "March-15-2024",
            "turns": [
                [
                    {
                        "role": "user",
                        "id": 0,
                        "time_anchor": "March-15-2024",
                        "question_type": "main_question",
                        "content": "Plan my budget tracker ->-> 1,1",
                    },
                    {"role": "assistant", "id": 1, "content": "Sure, here is a plan."},
                    {
                        "role": "user",
                        "id": 2,
                        "question_type": "answer_ai_question",
                        "content": "Milestones: Nov 1 setup. ->-> 1,1",
                    },
                    {"role": "assistant", "id": 3, "content": "Noted."},
                ],
                [
                    {"role": "user", "id": 4, "content": "   "},
                    {"role": "assistant", "id": 5, "content": ""},
                ],
                [
                    {
                        "role": "user",
                        "id": 6,
                        "question_type": "main_question",
                        "content": "Average API time is 400ms ->-> 1,3",
                    },
                    {"role": "assistant", "id": 7, "content": "Got it."},
                ],
            ],
        },
        {
            "batch_number": 2,
            "time_anchor": "April-05-2024",
            "turns": [
                [
                    {"role": "user", "id": 8, "content": "Now it's 250ms after caching ->-> 2,1"},
                    {"role": "assistant", "id": 9, "content": "Great improvement."},
                ]
            ],
        },
    ]


def test_sessions_group_turns_date_them_and_strip_markers() -> None:
    sessions = beam.sessions_of(_chat())
    assert [s.sid for s in sessions] == ["0", "6", "8"]  # the empty group is dropped
    assert sessions[0].date == "2024-03-15" and sessions[2].date == "2024-04-05"
    assert sessions[0].turn_ids == [0, 1, 2, 3]
    assert sessions[0].messages[0]["content"] == "Plan my budget tracker"
    assert "->->" not in sessions[0].messages[2]["content"]
    assert [m["role"] for m in sessions[0].messages] == ["user", "assistant", "user", "assistant"]


@pytest.mark.parametrize(
    "raw,iso",
    [
        ("March-15-2024", "2024-03-15"),
        ("Apr-05-2024", "2024-04-05"),
        ("2024-06-01", "2024-06-01"),
        ("someday", ""),
        ("", ""),
    ],
)
def test_parse_anchor(raw: str, iso: str) -> None:
    assert beam.parse_anchor(raw) == iso


def test_questions_of_reads_every_ability_shape() -> None:
    pq = {
        "knowledge_update": [
            {
                "question": "API time?",
                "answer": "250ms",
                "rubric": ["LLM response should state: 250ms"],
                "source_chat_ids": {"original_info": [6], "updated_info": [8]},
                "difficulty": "easy",
            }
        ],
        "abstention": [
            {
                "question": "Did feedback change the UI?",
                "ideal_response": "No information.",
                "rubric": ["says there is no information"],
                "source_chat_ids": [1, "2", "x"],
            }
        ],
        "summarization": [
            {"question": "Summarize", "ideal_summary": "…", "rubric": []}
        ],  # no rubric → skipped
        "event_ordering": [],
    }
    qs = beam.questions_of("100K/1", pq, beam.ABILITIES)
    assert [(q.ability, q.idx) for q in qs] == [("abstention", 0), ("knowledge_update", 0)]
    ku = next(q for q in qs if q.ability == "knowledge_update")
    assert ku.reference == "250ms" and ku.source_turn_ids == [6, 8] and ku.difficulty == "easy"
    ab = next(q for q in qs if q.ability == "abstention")
    assert ab.reference == "No information." and ab.source_turn_ids == [1, 2]


def test_load_chats_from_directory(tmp_path: Path) -> None:
    d = tmp_path / "100K" / "3"
    (d / "probing_questions").mkdir(parents=True)
    (d / "chat.json").write_text(json.dumps(_chat()))
    (d / "probing_questions" / "probing_questions.json").write_text(
        json.dumps({"knowledge_update": [{"question": "q", "answer": "a", "rubric": ["r"]}]})
    )
    (tmp_path / "100K" / "10").mkdir()  # no chat.json → ignored
    chats = beam.load_chats(tmp_path, "100K", 0, beam.ABILITIES)
    assert len(chats) == 1 and chats[0].name == "100K/3"
    assert len(chats[0].sessions) == 3 and len(chats[0].questions) == 1
    assert chats[0].chars > 0
    assert beam.load_chats(tmp_path, "1M", 0, beam.ABILITIES) == []


# ---- metrics --------------------------------------------------------------


def test_kendall_tau_b_matches_known_values() -> None:
    assert beam.kendall_tau_b([1, 2, 3, 4], [1, 2, 3, 4]) == pytest.approx(1.0)
    assert beam.kendall_tau_b([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    # scipy.stats.kendalltau([1,2,3,4],[1,3,2,4], variant="b") == 0.6667
    assert beam.kendall_tau_b([1, 2, 3, 4], [1, 3, 2, 4]) == pytest.approx(2 / 3)
    # ties: scipy.stats.kendalltau([1,2,3,4],[1,2,4,4], variant="b") == 0.9129
    assert beam.kendall_tau_b([1, 2, 3, 4], [1, 2, 4, 4]) == pytest.approx(0.9129, abs=1e-3)
    assert beam.kendall_tau_b([1, 1, 1], [1, 2, 3]) == 0.0
    assert beam.kendall_tau_b([1], [1]) == 0.0


def test_event_ordering_score_perfect_partial_and_reversed() -> None:
    perfect = beam.event_ordering_score(3, [1, 2, 3], 0)
    assert perfect["f1"] == 1.0 and perfect["tau_norm"] == 1.0 and perfect["final_score"] == 1.0
    reversed_ = beam.event_ordering_score(3, [3, 2, 1], 0)
    assert (
        reversed_["f1"] == 1.0 and reversed_["tau_norm"] == 0.0 and reversed_["final_score"] == 0.0
    )
    # Two of three mentioned in order, one extra event: recall 2/3, precision 2/3.
    partial = beam.event_ordering_score(3, [1, 3], 1)
    assert partial["recall"] == pytest.approx(2 / 3)
    assert partial["precision"] == pytest.approx(2 / 3)
    # BEAM ranks the unmentioned item at tie_rank (after everything), so the
    # missing middle item costs one discordant pair: τ_b = 1/3, normalised 2/3.
    assert partial["tau_norm"] == pytest.approx(2 / 3)
    assert partial["final_score"] == pytest.approx(4 / 9)
    # Out-of-range and repeated references are ignored.
    assert beam.event_ordering_score(3, [9, 1, 1, 2, 3], 0)["final_score"] == 1.0
    nothing = beam.event_ordering_score(3, [], 2)
    assert nothing["final_score"] == 0.0 and nothing["f1"] == 0.0


def test_rubric_score_clamps_and_counts_unparseable_against() -> None:
    assert beam.rubric_score([{"score": 1.0}, {"score": 0.5}]) == pytest.approx(0.75)
    assert beam.rubric_score([{"score": "1"}, None]) == pytest.approx(0.5)
    assert beam.rubric_score([{"score": 0.7}]) == 0.5  # snapped to BEAM's scale
    assert beam.rubric_score([{"score": 7}]) == 1.0
    assert beam.rubric_score([]) == 0.0


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"score": 1.0, "reason": "ok"}', {"score": 1.0, "reason": "ok"}),
        ('```json\n{"score": 0.5}\n```', {"score": 0.5}),
        ("no json here", None),
        ("[1, 2]", None),
    ],
)
def test_parse_json_object_tolerant(text: str, expected: dict | None) -> None:
    assert beam.parse_json_object(text) == expected


def test_evidence_recall_maps_keys_to_turns() -> None:
    k2t = {"m1": {0, 1}, "m2": {6, 7}, "m3": {8}}
    assert beam.evidence_recall([6, 8], ["m1", "m2"], k2t) == pytest.approx(0.5)
    assert beam.evidence_recall([6, 8], ["m2", "m3"], k2t) == 1.0
    assert beam.evidence_recall([], ["m1"], k2t) == -1.0  # not measured


def test_render_memories_dates_and_orders() -> None:
    text = beam.render_memories(
        [
            {"content_excerpt": "later", "valid_at": "2024-04-05 00:00:00"},
            {"content_excerpt": "undated", "valid_at": "1970-01-01 00:00:00"},
            {"content_excerpt": "earlier", "temporal_anchor": "2024-03-15"},
        ]
    )
    lines = text.splitlines()
    assert lines[0].startswith("- [2024-03-15] earlier")
    assert lines[1].startswith("- [2024-04-05] later")
    assert lines[2].startswith("- [undated] undated")
    assert beam.render_memories([]) == "(nothing retrieved)"


def test_summarize_groups_by_ability() -> None:
    rs = [
        beam.QResult("c", "knowledge_update", 0, "", "q", "a", 1.0, 1, None, 1.0, 15),
        beam.QResult("c", "knowledge_update", 1, "", "q", "a", 0.5, 2, None, -1.0, 15),
        beam.QResult(
            "c",
            "event_ordering",
            0,
            "",
            "q",
            "a",
            0.5,
            3,
            {"precision": 1, "recall": 1, "f1": 1.0, "tau_norm": 0.5, "final_score": 0.5},
            0.0,
            15,
        ),
    ]
    s = beam.summarize(rs)
    assert s["questions"] == 3 and s["rubric_mean"] == pytest.approx(0.667)
    ku = s["abilities"]["knowledge_update"]
    assert ku == {"n": 2, "rubric_mean": 0.75, "full_marks": 1, "evidence_recall": 1.0}
    eo = s["abilities"]["event_ordering"]
    assert eo["event_ordering_final"] == 0.5 and eo["event_ordering_tau"] == 0.5


@pytest.mark.asyncio
async def test_run_chat_registers_reads_without_crediting_and_erases_after_a_failure() -> None:
    """A live chat against a fake server: the namespace is registered as bench,
    the search carries the evaluation-read field, and a judge failure mid-run
    still erases the namespace."""
    import asyncio

    from bench.bench_namespaces import erase_on_exit

    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen.append((request.url.path, body))
        if request.url.path == "/v1/memory.search":
            return httpx.Response(200, json={"results": []})
        if "chat/completions" in str(request.url):
            return httpx.Response(500, json={"error": "judge down"})
        return httpx.Response(200, json={})

    a = argparse.Namespace(
        org="dev",
        base_url="http://loom.test",
        token="t",
        top_k=5,
        search_mode="rrf",
        rerank="none",
        answerer="reader",
        ask_json="",
        reader_model="r",
        judge_model="j",
        keep_namespaces=False,
        credit=False,
    )
    chat = beam.Chat(
        name="c1",
        scale="100K",
        sessions=[
            beam.Session("0", "2024-03-15", [{"role": "user", "content": "hi"}], message_ids=[0])
        ],
        questions=[beam.Question("c1", "abstention", 0, "q?", ["r"], "", [0])],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:

        async def post(path: str, body: dict) -> dict:
            return await beam._post(client, a.base_url + path, body, a.token)

        with pytest.raises(httpx.HTTPStatusError):
            async with erase_on_exit(post, org="dev"):
                await beam.run_chat(client, a, chat, asyncio.Semaphore(1))
    paths = [p for p, _ in seen]
    register = next(b for p, b in seen if p == "/v1/namespace.register")
    assert register["kind"] == "bench" and register["traffic_class"] == "bench"
    search = next(b for p, b in seen if p == "/v1/memory.search")
    assert search["auto_touch"] is False
    erase = next(b for p, b in seen if p == "/v1/erasure.request")
    assert json.loads(erase["scope_value"])["namespaces"] == [register["namespace"]]
    assert paths.index("/v1/namespace.register") < paths.index("/v1/memory.set_from_messages")


# ---- agent answerer (--answerer agent) -------------------------------------

BASE = "http://loom.test"
_RUN_AGENT = beam._run_agent  # before any test wraps it


@pytest.fixture
def agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    traits.reset_for_tests()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(raw_sessions, "policy_lines", lambda model: [])
    monkeypatch.setattr(raw_sessions, "snapshot", lambda: {"llm": MODEL})
    monkeypatch.setattr(raw_sessions, "CHARGE_POLL_S", 0.001)
    monkeypatch.setattr(raw_sessions, "CHARGE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(raw_sessions, "GUARD_POLL_S", 0.001)
    monkeypatch.setattr(raw_sessions, "GUARD_TIMEOUT_S", 0.01)
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])


_PROBES = {
    "knowledge_update": [
        {
            "question": "API time?",
            "answer": "250ms",
            "rubric": ["states 250ms"],
            "source_chat_ids": {"original_info": [6], "updated_info": [8]},
        }
    ],
    "event_ordering": [
        {"question": "Order?", "rubric": ["setup", "caching"], "source_chat_ids": [0, 8]}
    ],
}


def _beam_data(tmp_path: Path, chats: dict[str, int]) -> Path:
    """`{"500K": 2}` → two copies of `_chat()` under <tmp>/beam/500K/{1,2}."""
    root = tmp_path / "beam"
    for scale, n in chats.items():
        for i in range(1, n + 1):
            d = root / scale / str(i)
            (d / "probing_questions").mkdir(parents=True)
            (d / "chat.json").write_text(json.dumps(_chat()))
            (d / "probing_questions" / "probing_questions.json").write_text(json.dumps(_PROBES))
    return root


def _beam_chat(name: str = "500K/1") -> beam.Chat:
    return beam.Chat(
        name,
        name.split("/")[0],
        beam.sessions_of(_chat()),
        beam.questions_of(name, _PROBES, beam.ABILITIES),
    )


def _agent_main(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], world: FakeWorld | None = None
) -> int:
    transport = world.transport() if world is not None else None

    async def with_transport(a: argparse.Namespace) -> int:
        return await _RUN_AGENT(a, transport=transport)

    monkeypatch.setattr(beam, "_run_agent", with_transport)
    return beam.main(["--answerer", "agent", *argv])


def _agent_dry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, data: Path, scale: str, *extra: str
) -> Path:
    """A plan of the isolated arms: the shipped arm runs the plugin's hooks with node,
    which test_bench_raw_sessions.py covers with the hooks stubbed."""
    plan = tmp_path / "plans" / f"beam-{scale}.json"
    argv = ["--data-dir", str(data), "--dry", "--stage", "beam", "--scale", scale]
    argv += ["--model", MODEL, "--repeats", "1", "--no-aa", "--plan-out", str(plan)]
    argv += ["--agent-arms", "extracted,raw_sessions,both", *extra]
    assert _agent_main(monkeypatch, argv) == 0
    return plan


def _agent_paid(
    monkeypatch: pytest.MonkeyPatch, data: Path, plan: Path, out: Path, *extra: str
) -> tuple[int, FakeWorld]:
    world = FakeWorld()
    argv = ["--data-dir", str(data), "--base-url", BASE, "--plan", str(plan), "--out", str(out)]
    argv += ["--heartbeat", "0", "--token", jwt(CLAIMS), *extra]
    return _agent_main(monkeypatch, argv, world), world


def test_prompts_unchanged() -> None:
    """BEAM's judge prompt is verbatim, so a Loom number is comparable with BEAM's
    table; the reader and ordering prompts are what earlier runs used."""

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    assert sha(beam.UNIFIED_JUDGE_PROMPT) == (
        "06b75d6d68cfab5c91b14bb679739954fd3d9ece288d844c68c475ca9e022cd5"
    )
    assert sha(beam.READER_PROMPT) == (
        "1e1c88b1f05fc146cf19fa157302ddd1fe0888305e2a67c0900ad5a30eb4097e"
    )
    assert sha(beam.ORDER_ALIGN_PROMPT) == (
        "3f2acdaa679e436975de8b4b2db404f73b20dae4d285b19a35d7d9ad9c15d3dd"
    )


@pytest.mark.asyncio
async def test_chat_goes_through_achat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A claude-* model goes to the Messages API, any other to the OpenAI-compatible
    endpoint with its JSON switch; both count their tokens."""
    traits.reset_for_tests()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    sent: list[tuple[str, dict]] = []

    def api(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((str(request.url), body))
        if request.url.host == "api.anthropic.com":
            usage = {"input_tokens": 30, "output_tokens": 2}
            return httpx.Response(
                200, json={"content": [{"type": "text", "text": " ok "}], "usage": usage}
            )
        usage = {"prompt_tokens": 20, "completion_tokens": 1}
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "{}"}}], "usage": usage}
        )

    usage = {"tin": 0, "tout": 0, "calls": 0}
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
        assert await beam._chat(client, MODEL, "grade", json_mode=True, usage=usage) == "ok"
        assert await beam._chat(client, "gpt-4o-mini", "grade", json_mode=True, usage=usage) == "{}"
    (claude_url, claude_body), (openai_url, openai_body) = sent
    assert claude_url == "https://api.anthropic.com/v1/messages"
    assert claude_body["messages"] == [{"role": "user", "content": "grade"}]
    assert "response_format" not in claude_body
    assert openai_url.endswith("/chat/completions")
    assert openai_body["response_format"] == {"type": "json_object"}
    assert usage == {"tin": 50, "tout": 3, "calls": 2}


def test_key_check_follows_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert beam.missing_keys(MODEL, "gpt-4o") == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    assert beam.missing_keys(MODEL, MODEL) == []
    data = _beam_data(tmp_path, {"100K": 1})
    argv = ["--data-dir", str(data), "--base-url", BASE]
    # The default reader and judge are OpenAI models: the OpenAI key is the one missing.
    assert beam.main(argv) == 2
    assert "OPENAI_API_KEY required for the reader gpt-4o-mini" in capsys.readouterr().err
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    assert beam.main([*argv, "--reader-model", MODEL, "--judge-model", MODEL]) == 2
    assert "ANTHROPIC_API_KEY required" in capsys.readouterr().err


def test_agent_item_session_is_batch() -> None:
    """One thread per time-anchored batch; every group's write body carries its batch's
    thread id as session_id, so a fact maps back to a thread."""
    item = beam.beam_agent_item(_beam_chat(), org="acme", writer=beam.BEAM_WRITER)
    assert item.item_id == "500K-1"
    assert [t.thread_id for t in item.threads] == ["b0-0", "b1-8"]
    assert [b["session_id"] for b in item.write_bodies] == ["b0-0", "b0-0", "b1-8"]
    first = item.threads[0].turns
    assert [t.dataset_ref for t in first] == [f"turn:{i}" for i in (0, 1, 2, 3, 6, 7)]
    day = datetime(2024, 3, 15, tzinfo=UTC)
    assert [t.ts for t in first] == [day + timedelta(seconds=k) for k in range(6)]
    assert first[0].content == "Plan my budget tracker"
    ku, eo = sorted(item.questions, key=lambda q: q.qtype, reverse=True)
    assert ku.qid == "500K-1-knowledge_update-0" and ku.qtype == "knowledge_update"
    assert ku.gold_refs == {"turn:6", "turn:8"} and ku.gold_sessions == {"b0-0", "b1-8"}
    assert ku.date == ku.date_iso == "2024-04-05" and not ku.abstention
    assert ku.judge_calls == 1 and eo.judge_calls == 2  # one per rubric item


def test_agent_item_write_body_pinned() -> None:
    """The extraction body, key for key and in wire order: the group's first 400
    messages, max_tokens 4096, agent beam, no instructions, the group's date; the reader
    path keeps the group's own id as session_id."""
    chat = _beam_chat()
    chat.sessions[0].messages = [{"role": "user", "content": f"m{i}"} for i in range(401)]
    chat.sessions[0].message_ids = list(range(401))
    body = beam.beam_agent_item(chat, org="acme", writer=beam.BEAM_WRITER).write_bodies[0]
    want = {
        "org": "acme",
        "namespace": "",
        "agent": "beam",
        "user_id": "-",
        "messages": chat.sessions[0].messages[:400],
        "session_id": "b0-0",
        "max_tokens": 4096,
        "observation_date": "2024-03-15",
    }
    assert json.dumps(body) == json.dumps(want)
    ident = {"org": "dev", "namespace": "beam-1", "agent": "beam", "user_id": "-"}
    reader = beam.group_write_body(ident, chat.sessions[1], chat.sessions[1].sid)
    assert list(reader) == [*ident, "messages", "session_id", "max_tokens", "observation_date"]
    assert reader["session_id"] == "6"


def test_wall_time_estimate_longest_first() -> None:
    """Chats start longest first, 8 at a time: the estimate sums the longest chat of each
    round of 8 at the seconds per extraction."""
    sizes = [10, 2410, 30, 40, 50, 60, 70, 80, 90]
    longest_per_round = 2410 + 10  # [2410, 90, …, 30] then [10]
    assert raw_sessions.sequential_eta_s(sizes, 8) == longest_per_round * raw_sessions.EXTRACTION_S
    line = raw_sessions.schedule_line("beam", "BEAM 500K", [2410, 2000, 1500], 2)
    assert line == "stage beam (BEAM 500K): 3 chats, longest 2,410 groups, ETA ~14 h at 2 chats"


@pytest.mark.asyncio
async def test_score_answer_matches_inline_scoring(monkeypatch: pytest.MonkeyPatch) -> None:
    """score_answer sends what the inline scoring sent (one judge call per rubric item,
    then the order alignment) and returns its figures."""

    traits.reset_for_tests()
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    sent: list[dict] = []

    def api(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        prompt = body["messages"][-1]["content"]
        if "REFERENCE:" in prompt:
            text = '{"order": [2, 1], "extra": 1}'
        else:
            text = '{"score": 0.5}' if "half" in prompt else '{"score": 1.0, "reason": "ok"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    q = beam.Question(
        "500K/1", "event_ordering", 0, "Order?", ["setup", "half done", "launch"], "", []
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
        score, graded = await beam.score_answer(client, q, "an answer", "gpt-4o")
    inline = beam.rubric_score([{"score": 1.0}, {"score": 0.5}, {"score": 1.0}])
    assert score == inline and graded["rubric_n"] == 3
    assert graded["event_ordering"] == beam.event_ordering_score(3, [2, 1], 1)
    judged = [
        beam.UNIFIED_JUDGE_PROMPT.replace("<rubric_item>", r).replace("<llm_response>", "an answer")
        for r in q.rubric
    ]
    order = beam.ORDER_ALIGN_PROMPT.format(
        reference="1. setup\n2. half done\n3. launch", response="an answer"
    )
    assert [b["messages"][-1]["content"] for b in sent] == [*judged, order]
    assert all(b["response_format"] == {"type": "json_object"} for b in sent)


def test_beam_heartbeat_names_chat_and_groups() -> None:
    """While a chat ingests, the heartbeat names it and moves its group count."""
    p = Progress(items_total=35, items_done=2, sequential=True)
    p.extracting["beam-0123456789"] = Extraction(3, "beam-0123456789", 2410, 0.0, done=100)
    p.extracting["beam-aaaaaaaaaa"] = Extraction(4, "beam-aaaaaaaaaa", 50, 0.0, done=10)
    line = heartbeat_line(p, SpendLedger(100.0), 3600.0, 600.0)
    assert line.startswith(
        "ingest chat 3/35 (beam-0123456…): groups 100/2,410, 10m elapsed, eta 3h51m, "
        "1 other chat extracting | items done 2/35 | $0 spent"
    )


def test_agent_dry_prints_batches_plan_eta_and_next_command(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    agent_env: None,
) -> None:
    data = _beam_data(tmp_path, {"500K": 2})
    plan_path = _agent_dry(monkeypatch, tmp_path, data, "500K")
    printed = capsys.readouterr().out.splitlines()
    assert printed[:3] == [
        "500K-1: 2 batches, 3 groups, 151 chars, 2 questions",
        "500K-2: 2 batches, 3 groups, 151 chars, 2 questions",
        "stage beam (BEAM 500K): 2 chats, longest 3 groups, ETA ~1 min at 8 chats",
    ]
    assert any(
        line.startswith("gate raw_sessions − extracted ≥ −5.0 pp; mean score") for line in printed
    )
    assert printed[-1].startswith(
        "next (paid; needs the owner's yes): PYTHONPATH=$PWD .venv/bin/python bench/beam.py "
        f"--answerer agent --data-dir {data} --base-url http://localhost:7777 --plan "
    )
    plan = json.loads(plan_path.read_text())
    assert plan["scale"] == "500K" and plan["gate"]["kind"] == "score"
    assert plan["gate"]["margin_pp"] == -5.0 and plan["estimate_usd"]["calibration_high"] == 0.0
    assert plan["questions"]["500K-1"] == ["500K-1-event_ordering-0", "500K-1-knowledge_update-0"]
    assert plan["latency_tail_items"] == []
    descriptive = _agent_dry(monkeypatch, tmp_path, _beam_data(tmp_path / "x", {"100K": 1}), "100K")
    assert json.loads(descriptive.read_text())["gate"]["margin_pp"] is None
    assert (
        "descriptive: raw_sessions − extracted (no margin, no verdict)" in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("extra", "line"),
    [
        (["--full-context"], "--full-context: BEAM has no full-history reference row"),
        (["--judge-model", "gpt-4o"], "flags: --judge-model gpt-4o differs from"),
        (["--dry", "--stage", "beam"], "--dry needs --scale"),
        (
            ["--dry", "--stage", "beam", "--scale", "100K", "--gate-min-delta", "-5"],
            "--gate-min-delta: BEAM 100K is descriptive, with no gate; drop it",
        ),
        (["--credit"], "--credit applies to --answerer reader and loom-ask"),
        (["--dry", "--stage", "beam", "--scale", "500k"], "no chats under "),
    ],
)
def test_agent_flags_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    extra: list[str],
    line: str,
) -> None:
    argv = ["--data-dir", str(tmp_path), "--model", MODEL, *extra]
    assert _agent_main(monkeypatch, argv) == 2
    assert line in capsys.readouterr().out


def test_agent_item_ingest_sequential(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    agent_env: None,
) -> None:
    """A paid stage: each chat's groups reach the server in conversation order, every
    question is scored by BEAM's rubric judge, and the report reads mean scores."""
    data = _beam_data(tmp_path, {"500K": 2})
    plan = _agent_dry(monkeypatch, tmp_path, data, "500K")
    capsys.readouterr()
    out = tmp_path / "out"
    code, world = _agent_paid(monkeypatch, data, plan, out)
    printed = capsys.readouterr().out
    assert code == 0, printed
    assert (
        "stage beam (BEAM 500K): 2 chats, longest 3 groups, ETA ~1 min at 8 chats; heartbeat off"
        in printed
    )
    by_ns: dict[str, list[str]] = {}
    for body in world.ops("memory.set_from_messages"):
        by_ns.setdefault(body["namespace"], []).append(body["messages"][0]["content"])
    assert len(by_ns) == 2
    order = ["Plan my budget tracker", "Average API time is 400ms", "Now it's 250ms after caching"]
    assert all(firsts == order for firsts in by_ns.values())
    rows = read_jsonl(out / "rows.jsonl")
    assert {r["question"] for r in rows} == {
        f"500K-{c}-{a}-0" for c in (1, 2) for a in ("knowledge_update", "event_ordering")
    }
    assert all(r["score"] == 1.0 and r["label"] is None for r in rows)
    record = json.loads((out / "record.json").read_text())
    assert record["title"] == "BEAM 500K" and record["analysis"]["gate"]["n"] == 4
    assert not (out / "calibration.json").exists() and not (out / "blind_pairs.csv").exists()
    assert "arm             score  abst" in printed


def test_beam_100k_shares_cap_through_spent_before(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    agent_env: None,
) -> None:
    """The 100K run seeded with the 500K record: under --max-spend-usd one cap covers both
    and refuses past it; without it the run keeps its own plan's high estimate."""
    data = _beam_data(tmp_path, {"500K": 1, "100K": 1})
    first = tmp_path / "beam-500k"
    code, _ = _agent_paid(monkeypatch, data, _agent_dry(monkeypatch, tmp_path, data, "500K"), first)
    assert code == 0, capsys.readouterr().out
    spent = json.loads((first / "record.json").read_text())["spend"]["own_usd"]
    assert spent > 0
    plan = _agent_dry(monkeypatch, tmp_path, data, "100K")
    high = json.loads(plan.read_text())["max_spend_usd"]
    capsys.readouterr()
    seed = ["--spent-before", str(first / "record.json")]
    cap = spent + 0.01  # room for nothing past what the 500K run spent
    code, world = _agent_paid(
        monkeypatch, data, plan, tmp_path / "capped", *seed, "--max-spend-usd", str(cap)
    )
    printed = capsys.readouterr().out
    assert code == 3, printed
    assert "--max-spend-usd, one cap for the stage" in printed
    assert world.ops("memory.set_from_messages") == []
    code, _ = _agent_paid(monkeypatch, data, plan, tmp_path / "own", *seed)
    assert code == 0, capsys.readouterr().out
    record = json.loads((tmp_path / "own" / "record.json").read_text())
    assert record["cap_source"] == "plan_high_plus_seeded"
    assert record["cap_usd"] == pytest.approx(high + spent)
    report = (tmp_path / "own" / "report.txt").read_text()
    assert "descriptive raw_sessions − extracted: Δ" in report
    assert "\nfew clusters (G=1): " in report and "\nper ability: event_ordering raw" in report


def _longer_chat(extra_groups: int) -> list[dict]:
    """`_chat()` with a third batch of `extra_groups` turn groups."""
    groups = [
        [
            {"role": "user", "id": 100 + 2 * k, "content": f"More about caching, part {k}"},
            {"role": "assistant", "id": 101 + 2 * k, "content": "Noted."},
        ]
        for k in range(extra_groups)
    ]
    return [*_chat(), {"batch_number": 3, "time_anchor": "May-01-2024", "turns": groups}]


def test_tail_chats_start_after_every_other_chat(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    agent_env: None,
) -> None:
    """Chats start longest first, but a latency-tail chat waits for every other chat's
    ingest while it holds its slot: the tail chats start last, even when they are the
    longest and fill every slot, and the stage finishes. The paid run takes the plan's
    --latency-tail without the flag."""
    data = _beam_data(tmp_path, {"500K": 4})
    plan_path = _agent_dry(monkeypatch, tmp_path, data, "500K", "--latency-tail", "2")
    tail = json.loads(plan_path.read_text())["latency_tail_items"]
    assert len(tail) == 2
    for item_id in tail:
        chat = data / "500K" / item_id.split("-")[1] / "chat.json"
        chat.write_text(json.dumps(_longer_chat(4)))
    others = {f"500K-{n}" for n in range(1, 5)} - set(tail)
    started: list[str] = []
    real = raw_sessions.run_item

    async def recorded(run: raw_sessions.Run, item: raw_sessions.DatasetItem) -> object:
        started.append(item.item_id)
        if item.item_id in tail:
            assert others <= set(started), f"tail chat {item.item_id} started before {others}"
        return await real(run, item)

    monkeypatch.setattr(raw_sessions, "run_item", recorded)
    capsys.readouterr()
    code, _ = _agent_paid(monkeypatch, data, plan_path, tmp_path / "out", "--concurrency", "2")
    assert code == 0, capsys.readouterr().out
    assert set(started[:2]) == others and set(started[2:]) == set(tail)
    rows = read_jsonl(tmp_path / "out" / "rows.jsonl")
    assert {r["item"] for r in rows} == others | set(tail)


def test_paid_run_asks_only_the_planned_questions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    agent_env: None,
) -> None:
    """The paid run loads every ability and keeps the plan's questions; a planned question
    the dataset lacks refuses the run before any write."""
    data = _beam_data(tmp_path, {"500K": 2})
    plan_path = _agent_dry(monkeypatch, tmp_path, data, "500K", "--abilities", "knowledge_update")
    capsys.readouterr()
    code, _ = _agent_paid(monkeypatch, data, plan_path, tmp_path / "out")
    assert code == 0, capsys.readouterr().out
    rows = read_jsonl(tmp_path / "out" / "rows.jsonl")
    assert rows and all(r["qtype"] == "knowledge_update" for r in rows)
    assert {r["question"] for r in rows} == {
        "500K-1-knowledge_update-0",
        "500K-2-knowledge_update-0",
    }
    plan = json.loads(plan_path.read_text())
    plan["questions"]["500K-1"] = ["500K-1-knowledge_update-7"]
    plan_path.write_text(json.dumps(plan))
    code, world = _agent_paid(monkeypatch, data, plan_path, tmp_path / "edited")
    printed = capsys.readouterr().out
    assert code == 2, printed
    assert "plan: 1 planned questions are not in the dataset (500K-1-knowledge_update-7)" in printed
    assert world.ops("memory.set_from_messages") == []


def test_raw_proof_counts_questions_not_chats() -> None:
    """A BEAM item is a chat of many questions. A raw arm that read the turns on three of
    each chat's five questions, in every repeat, used a conversation op on 60% of the
    chat's loops, a majority of them, and on 60% of its questions: the proof fails."""
    items = ["500K-1", "500K-2"]
    questions = {c: [f"{c}-q{k}" for k in range(5)] for c in items}
    plan = {"arms": {"raw_sessions": None}, "items": items, "aa_items": [], "questions": questions}
    conv = {"op": "conversation.search", "is_error": False}
    rows = [
        {"arm": "raw_sessions", "item": c, "question": q, "trace": [conv] if k < 3 else []}
        for c in items
        for k, q in enumerate(questions[c])
        for _repeat in range(3)
    ]
    p = raw_sessions.proofs(rows, [{"item": c} for c in items], plan)["raw_sessions"]
    assert not p["passed"]
    assert p["used"] == "conversation op 6/10, memory ops 0"
    assert p["detail"] == "conversation op on 60% of questions, 95% needed"


def _judge_reply(score: float) -> httpx.Response:
    text = json.dumps({"score": score})
    usage = {"input_tokens": 100, "output_tokens": 10}
    return httpx.Response(200, json={"content": [{"type": "text", "text": text}], "usage": usage})


def _judged(handler: object, rubric: list[str]) -> dict:
    """One answer's row after `_judge_row` judged it with BeamAdapter.judge."""
    q = beam.Question("500K/1", "knowledge_update", 0, "API time?", rubric, "", [])
    fields = ("q", "API time?", "", "", "knowledge_update", frozenset(), frozenset(), False)
    agent_q = raw_sessions.Question(*fields, {"question": q})
    adapter = beam.BeamAdapter({}, "500K")

    async def run() -> dict:
        row: dict = {"error": "", "answer": "250ms"}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            fake = SimpleNamespace(
                adapter=adapter, anthropic=client, model=MODEL, model_sem=asyncio.Semaphore(1)
            )
            await raw_sessions._judge_row(fake, agent_q, row)  # type: ignore[arg-type]
        return row

    return asyncio.run(run())


@pytest.fixture
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    traits.reset_for_tests()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    async def instant(_s: float) -> None:
        return None

    monkeypatch.setattr(beam.asyncio, "sleep", instant)


def _overloaded() -> httpx.Response:
    return httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}})


def test_judge_retries_an_overload_and_an_unreadable_reply(_no_backoff: None) -> None:
    """A 529 and then a 200 whose body is not JSON are the provider: the call is sent
    again and the score is kept."""
    replies = [_overloaded(), httpx.Response(200, text="<html>bad gateway</html>")]
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return replies.pop(0) if replies else _judge_reply(1.0)

    row = _judged(handler, ["states 250ms"])
    assert row["score"] == 1.0 and row["judge_error"] == "" and len(sent) == 3
    assert row["judge_usd"] == pytest.approx(
        round(turn_cost_usd(MODEL, input_tokens=100, output_tokens=10), 6)
    )


def test_judge_that_keeps_failing_counts_the_calls_it_paid(_no_backoff: None) -> None:
    """Two rubric calls answer, the third fails every attempt: no score, and the row's
    judge cost is the two calls the provider billed."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _judge_reply(1.0) if len(sent) <= 2 else _overloaded()

    row = _judged(handler, ["one", "two", "three"])
    assert len(sent) == 2 + beam._JUDGE_ATTEMPTS
    assert row["score"] is None and row["judge_error"].startswith("judge: ")
    paid = turn_cost_usd(MODEL, input_tokens=200, output_tokens=20)
    assert row["judge_usd"] == pytest.approx(round(paid, 6)) and paid > 0
