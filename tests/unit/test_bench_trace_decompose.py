"""bench/trace_decompose.py: exported agent spans split into per-cohort token, time and
cost components, offline, over the synthetic spans in bench/fixtures/spans/."""

from __future__ import annotations

import gzip
import json
import os
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import trace_decompose as td
from server.observability.cost_accumulator import token_rates_per_1k, turn_cost_usd

FIXTURES = td.FIXTURES
COHORTS = FIXTURES / "cohorts.json"
MODEL = td.FIXTURE_MODEL
COUNT_URL = "http://counter.example.com/count"


def run(
    tmp_path: Path,
    *spans: str | Path,
    extra: tuple[str, ...] = (),
    cohorts: Path = COHORTS,
    transport: httpx.BaseTransport | None = None,
) -> tuple[int, dict[str, Any], dict[str, dict[str, Any]]]:
    """Exit code, components.json and the question records of one run."""
    out = tmp_path / "out"
    paths = [str(s if isinstance(s, Path) else FIXTURES / s) for s in spans]
    code = td.main(
        [*paths, "--cohorts", str(cohorts), *extra, "--out", str(out)], transport=transport
    )
    if not (out / "components.json").exists():
        return code, {}, {}
    report = json.loads((out / "components.json").read_text())
    lines = (out / "questions.jsonl").read_text().splitlines()
    return code, report, {r["question"]: r for r in map(json.loads, lines)}


def cohort_file(tmp_path: Path, **changes: Any) -> Path:
    """The fixture cohort file with top-level fields replaced (None drops one)."""
    spec = json.loads(COHORTS.read_text())
    for key, value in changes.items():
        if value is None:
            spec.pop(key, None)
        else:
            spec[key] = value
    path = tmp_path / "cohorts.json"
    path.write_text(json.dumps(spec))
    return path


def counter(tokens: int, requests: list[httpx.Request], status: int = 200) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"tokens": tokens})

    return httpx.MockTransport(handle)


def flat_spans(tmp_path: Path, *spans: tuple[str, str, str, int, int, dict[str, Any]]) -> Path:
    """A JSONL file of flat spans, each (trace, question, service, start ms, end ms,
    attributes); the question travels in `session.id`, and an empty one leaves it out."""
    path = tmp_path / "spans.jsonl"
    path.write_text(
        "".join(
            json.dumps(
                {
                    "trace_id": trace,
                    "span_id": f"{n:016x}",
                    "name": "span",
                    "start_time_unix_nano": start * 10**6,
                    "end_time_unix_nano": end * 10**6,
                    "attributes": {"session.id": question, **attrs} if question else attrs,
                    "resource": {"service.name": service},
                }
            )
            + "\n"
            for n, (trace, question, service, start, end, attrs) in enumerate(spans, 1)
        )
    )
    return path


def chat(tokens: tuple[int, int] | None = None) -> dict[str, Any]:
    """A chat span's attributes on the fixture model, with (input, output) usage if given."""
    attrs: dict[str, Any] = {"gen_ai.operation.name": "chat", "gen_ai.request.model": MODEL}
    if tokens is not None:
        attrs["gen_ai.usage.input_tokens"], attrs["gen_ai.usage.output_tokens"] = tokens
    return attrs


def test_a_cached_prefix_splits_in_prompt_order_and_prices_each_cache_share(tmp_path: Path) -> None:
    """10,000 input tokens, 6,000 read from the cache and 2,000 written: the reads cover the
    definitions, the system prompt and the first history message, the writes the next."""
    code, report, records = run(tmp_path, "cached_prefix.otlp.json")
    assert code == td.EXIT_OK
    record = records["q-cached-prefix"]
    assert record["tokens"] == {
        "definitions": 3000,
        "system": 1000,
        "history": 6000,
        "tool_results": 0,
        "unsplit_input": 0,
        "output": 400,
        "reasoning": 100,
    }
    assert sum(record["tokens"].values()) == 10_000 + 500
    assert {c: record["labels"][c] for c in ("definitions", "system", "history")} == dict.fromkeys(
        ("definitions", "system", "history"), "estimated"
    )
    assert record["labels"]["output"] == record["labels"]["reasoning"] == "exact"
    rates = token_rates_per_1k(MODEL, input_tokens=10_000)
    assert record["cost_usd"] == pytest.approx(
        {
            "definitions": 3000 * rates.cache_read / 1000,
            "system": 1000 * rates.cache_read / 1000,
            "history": (2000 * rates.cache_read + 2000 * rates.cache_write_5m + 2000 * rates.fresh)
            / 1000,
            "tool_results": 0.0,
            "unsplit_input": 0.0,
            "output": 400 * rates.output / 1000,
            "reasoning": 100 * rates.output / 1000,
        },
        abs=1e-12,
    )
    whole = turn_cost_usd(
        MODEL,
        input_tokens=2000,
        output_tokens=500,
        cache_read_tokens=6000,
        cache_creation_5m_tokens=2000,
    )
    assert abs(sum(record["cost_usd"].values()) - whole) < 1e-9
    definitions = report["cohorts"]["cohort-a"]["components"]["definitions"]
    assert (
        definitions["by_class"]["consumer_read"]
        == definitions["by_class"]["consumer_write"]
        == 1500
    )


def test_an_hour_long_cache_write_takes_its_own_rate(tmp_path: Path) -> None:
    _, _, records = run(
        tmp_path, "cached_prefix.otlp.json", cohorts=cohort_file(tmp_path, cache_write_ttl="1h")
    )
    rates = token_rates_per_1k(MODEL, input_tokens=10_000)
    history = (2000 * rates.cache_read + 2000 * rates.cache_write_1h + 2000 * rates.fresh) / 1000
    assert records["q-cached-prefix"]["cost_usd"]["history"] == pytest.approx(history, abs=1e-12)


def test_a_count_above_the_input_fails_the_sum_check_after_writing_the_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report, records = run(
        tmp_path,
        "parallel_batch.otlp.json",
        extra=("--count-endpoint", COUNT_URL),
        transport=counter(1_000_000, []),
    )
    assert code == td.EXIT_SUM
    assert {p.name for p in (tmp_path / "out").iterdir()} == {
        "components.json",
        "components.md",
        "questions.jsonl",
    }
    assert records
    check = report["cohorts"]["cohort-a"]["sum_check"]
    assert not check["ok"] and len(check["overflow_calls"]) == 2
    assert report["cohorts"]["cohort-b"]["sum_check"]["ok"]
    err = capsys.readouterr().err
    assert "sum check failed: cohort cohort-a" in err and "cohort-b" not in err


def test_absent_definitions_read_unavailable_with_the_share_of_calls_missing_them(
    tmp_path: Path,
) -> None:
    code, report, _ = run(tmp_path, "missing_definitions.jsonl")
    assert code == td.EXIT_OK
    definitions = report["cohorts"]["cohort-a"]["components"]["definitions"]
    assert definitions["label"] == "unavailable"
    assert definitions["missing_share"] == 0.5
    assert definitions["tokens"] > 0

    spec = td.load_cohorts(COHORTS)
    spans = td.read_spans([FIXTURES / "missing_definitions.jsonl"], spec, {})
    first, second = sorted(spans.calls, key=lambda c: c.start_ns)
    counts = td.DefinitionCounts()
    with_all, without = (td.decompose_call(c, counts, spec) for c in (first, second))
    assert with_all["definitions"].label == "estimated" and with_all["unsplit_input"].tokens == 0
    assert without["definitions"] == td.Part(0, 0.0, "unavailable")
    # the estimates are not scaled up: the rest of the input stays unsplit
    assert without["system"].tokens == second.system_tokens
    regions = sum(without[c].tokens for c in ("system", "history", "tool_results"))
    assert without["unsplit_input"].tokens == second.input_tokens - regions > 0


def test_a_cost_row_whose_source_the_spans_lack_reads_unavailable_or_gives_the_share(
    tmp_path: Path,
) -> None:
    """A call without definitions prices them at nothing and its input sits in the unsplit
    input: the row reads unavailable when every call lacks them, else gives the share."""
    _, report, _ = run(tmp_path / "half", "missing_definitions.jsonl")
    cost = report["cohorts"]["cohort-a"]["components"]["definitions"]["cost_usd"]
    markdown = (tmp_path / "half" / "out" / "components.md").read_text()
    assert f"| tool definitions | {cost:.6f} (missing in 50.0% of calls) |" in markdown

    path = flat_spans(tmp_path, ("t1", "q-bare", "agent-a", 0, 100, chat((900, 50))))
    run(tmp_path / "none", path)
    markdown = (tmp_path / "none" / "out" / "components.md").read_text()
    assert "| tool definitions | unavailable (missing in 100.0% of calls) |" in markdown
    unsplit = turn_cost_usd(MODEL, input_tokens=900, output_tokens=0)
    assert f"| unsplit input | {unsplit:.6f} |" in markdown


def test_an_empty_definitions_array_is_an_exact_zero() -> None:
    spec = td.load_cohorts(COHORTS)
    call = td.Call(
        question="q",
        trace_id="t",
        start_ns=0,
        end_ns=1,
        model=MODEL,
        input_tokens=100,
        output_tokens=10,
        cache_read=0,
        cache_write=0,
        reasoning=0,
        usage_exact=True,
        definitions_hash="empty",
        definitions=(),
        system_tokens=None,
        messages=None,
    )
    parts = td.decompose_call(call, td.DefinitionCounts(), spec)
    assert parts["definitions"].tokens == 0 and parts["definitions"].label == "exact"
    assert parts["system"].label == "unavailable"
    assert parts["unsplit_input"].tokens == 100


def test_the_input_no_region_accounts_for_stands_where_the_absent_definitions_would() -> None:
    """Without definitions the unsplit input takes their place, first in the prompt, so
    the cache read covers it before the system prompt and the history."""
    spec = td.load_cohorts(COHORTS)
    call = td.Call(
        question="q",
        trace_id="t",
        start_ns=0,
        end_ns=1,
        model=MODEL,
        input_tokens=10_000,
        output_tokens=0,
        cache_read=6_000,
        cache_write=0,
        reasoning=0,
        usage_exact=True,
        definitions_hash=None,
        definitions=(),
        system_tokens=1_000,
        messages=(td.Message("user", 2_000, "", "", "digest"),),
    )
    parts = td.decompose_call(call, td.DefinitionCounts(), spec)
    rates = token_rates_per_1k(MODEL, input_tokens=10_000)
    assert parts["unsplit_input"].tokens == 7_000
    unsplit = (6_000 * rates.cache_read + 1_000 * rates.fresh) / 1000
    assert parts["unsplit_input"].cost_usd == pytest.approx(unsplit, abs=1e-12)
    assert parts["system"].cost_usd == pytest.approx(1_000 * rates.fresh / 1000, abs=1e-12)
    assert parts["history"].cost_usd == pytest.approx(2_000 * rates.fresh / 1000, abs=1e-12)


def test_a_parallel_batch_adds_only_its_slowest_call_to_the_critical_path(tmp_path: Path) -> None:
    """Tools of 200, 900 and 400 ms between two generations."""
    _, _, records = run(tmp_path, "parallel_batch.otlp.json")
    record = records["q-parallel"]
    assert record["critical_tool_ms"] == 900
    assert record["serial_tool_ms"] == 1500
    assert (record["batches"], record["tool_calls"]) == (1, 3)
    assert record["overlap_ms"] == 0
    assert record["wall_ms"] == record["model_ms"] + record["critical_tool_ms"] + record["gap_ms"]
    assert (record["wall_ms"], record["model_ms"], record["gap_ms"]) == (3100, 1900, 300)


def _call(start_ms: int, end_ms: int) -> td.Call:
    return td.Call(
        "q",
        "t",
        start_ms * 10**6,
        end_ms * 10**6,
        MODEL,
        0,
        0,
        0,
        0,
        0,
        False,
        None,
        (),
        None,
        None,
    )


def _tool(start_ms: int, end_ms: int, name: str = "search_notes") -> td.ToolSpan:
    return td.ToolSpan("q", "t", start_ms * 10**6, end_ms * 10**6, name, "", False, 0, False)


def test_a_tool_that_ends_after_the_next_generation_starts_stays_in_its_batch() -> None:
    calls = [_call(0, 100), _call(300, 400)]
    tools = [_tool(150, 500), _tool(160, 200)]
    batches = td.assign_batches(calls, tools)
    assert [len(b) for b in batches] == [0, 2, 0]
    split = td.time_split(calls, tools)
    assert (split.critical_tool_ms, split.serial_tool_ms, split.batches) == (350, 390, 1)
    # the slow tool overlaps the second generation: the overlap, not a negative gap
    assert (split.wall_ms, split.model_ms, split.gap_ms, split.overlap_ms) == (500, 200, 0, 50)


def test_first_evidence_ends_at_the_first_tool_result_holding_a_cited_id(tmp_path: Path) -> None:
    """The third tool result, by end time, holds the cited id; the tokens are those of the
    two calls that ended before it."""
    extra = ("--citation-map", str(FIXTURES / "citation_map.jsonl"))
    _, report, records = run(tmp_path, "first_evidence.otlp.json", extra=extra)
    found = records["q-first-evidence"]
    assert (found["first_evidence"], found["first_evidence_ms"]) == ("found", 2000)
    assert found["tokens_to_first_evidence"] == (800 + 50) + (1200 + 60)
    assert records["q-no-cite"]["first_evidence"] == "not_found"
    assert records["q-no-entry"]["first_evidence"] == "unavailable"
    assert report["cohorts"]["cohort-a"]["first_evidence"]["ms"]["median"] == 2000

    _, _, without_map = run(tmp_path, "first_evidence.otlp.json")
    assert {r["first_evidence"] for r in without_map.values()} == {"unavailable"}


def test_tokens_to_first_evidence_after_a_call_without_usage_are_left_out(
    tmp_path: Path,
) -> None:
    """A call without usage before the citing result leaves the question's tokens unknown,
    never an undercount, and out of the cohort's spread, which says how many it left out."""
    cite = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "search_notes",
        "gen_ai.tool.call.result": "see note-0042",
    }
    path = flat_spans(
        tmp_path,
        ("t1", "q-unmeasured", "agent-a", 0, 100, chat()),
        ("t1", "q-unmeasured", "agent-a", 150, 250, cite),
        ("t1", "q-unmeasured", "agent-a", 300, 400, chat((900, 50))),
        ("t2", "q-measured", "agent-a", 0, 100, chat((900, 50))),
        ("t2", "q-measured", "agent-a", 150, 250, cite),
        ("t2", "q-measured", "agent-a", 300, 400, chat((1000, 60))),
    )
    entries = [{"question": q, "cited": ["note-0042"]} for q in ("q-unmeasured", "q-measured")]
    citations = _write(tmp_path, "citations.jsonl", "".join(json.dumps(e) + "\n" for e in entries))
    code, report, records = run(tmp_path, path, extra=("--citation-map", str(citations)))
    assert code == td.EXIT_OK
    unmeasured, measured = records["q-unmeasured"], records["q-measured"]
    assert (unmeasured["first_evidence"], unmeasured["first_evidence_ms"]) == ("found", 250)
    assert unmeasured["tokens_to_first_evidence"] is None
    assert measured["tokens_to_first_evidence"] == 900 + 50
    evidence = report["cohorts"]["cohort-a"]["first_evidence"]
    assert (evidence["found"], evidence["tokens_left_out"]) == (2, 1)
    assert evidence["tokens"] == {"total": 950, "mean": 950, "median": 950}
    markdown = (tmp_path / "out" / "components.md").read_text()
    assert "| tokens until then, median | 950 (1 of 2 left out for a call without usage) |" in (
        markdown
    )


def test_a_tool_result_cites_only_for_its_own_question_even_before_its_root(
    tmp_path: Path,
) -> None:
    """Children written before the root that names their question, as an export in end
    order writes them: a result cites when it holds its own question's id, and another
    question's id in it cites nothing."""
    result = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "search_notes"}
    path = flat_spans(
        tmp_path,
        ("t1", "", "agent-a", 0, 100, {**result, "gen_ai.tool.call.result": "see note-0042"}),
        ("t1", "", "agent-a", 200, 300, chat((900, 50))),
        ("t1", "q-first-evidence", "agent-a", 0, 400, {}),
        ("t2", "", "agent-a", 0, 100, {**result, "gen_ai.tool.call.result": "see note-0042"}),
        ("t2", "", "agent-a", 200, 300, chat((900, 50))),
        ("t2", "q-no-cite", "agent-a", 0, 400, {}),
    )
    cited = td.load_citation_map(FIXTURES / "citation_map.jsonl")
    spans = td.read_spans([path], td.load_cohorts(COHORTS), cited)
    assert {t.question: t.cites for t in spans.tools} == {
        "q-first-evidence": True,
        "q-no-cite": False,
    }


def test_the_harness_runs_with_no_server_no_network_and_no_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the harness opened a connection")

    for name in list(os.environ):
        if name.startswith("LOOM_") or name.endswith(("_API_KEY", "_TOKEN")) or name == "HOME":
            monkeypatch.delenv(name)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    from server.core import ch, pg

    monkeypatch.setattr(ch, "get_client", refuse)
    for entry in ("open_pool", "connection", "connect_dedicated"):
        monkeypatch.setattr(pg, entry, refuse)
    extra = (
        *("--citation-map", str(FIXTURES / "citation_map.jsonl")),
        *("--query-log", str(FIXTURES / "query_log.jsonl")),
        *("--integration-map", str(FIXTURES / "integration_map.json")),
    )
    code, report, records = run(tmp_path, *td.SELFTEST_SPANS, extra=extra)
    assert code == td.EXIT_OK
    assert report["cohorts"] and records


def test_definitions_are_counted_once_per_hash_and_a_failed_count_stays_estimated(
    tmp_path: Path,
) -> None:
    """The batch's two calls offer the same definitions: one request makes both exact."""
    requests: list[httpx.Request] = []
    extra = ("--count-endpoint", COUNT_URL)
    code, report, records = run(
        tmp_path / "ok", "parallel_batch.otlp.json", extra=extra, transport=counter(90, requests)
    )
    assert code == td.EXIT_OK
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    assert (body["model"], body["kind"]) == (MODEL, "definitions")
    assert [d["name"] for d in json.loads(body["content"])] == [
        "search_notes",
        "read_file",
        "loom_search",
    ]
    assert "authorization" not in requests[0].headers
    assert records["q-parallel"]["labels"]["definitions"] == "exact"
    assert records["q-parallel"]["tokens"]["definitions"] == 2 * 90
    assert (report["counting"], report["count_failures"]) == ("exact", 0)

    failing: list[httpx.Request] = []
    code, report, records = run(
        tmp_path / "fail",
        "parallel_batch.otlp.json",
        extra=extra,
        transport=counter(90, failing, status=500),
    )
    assert code == td.EXIT_OK
    assert len(failing) == 1 and report["count_failures"] == 1
    assert records["q-parallel"]["labels"]["definitions"] == "estimated"


def test_both_generations_of_the_conventions_give_identical_components(tmp_path: Path) -> None:
    """The same call, once with older attribute names and per-message events, once with
    the newer names and the input messages attribute."""
    _, report, records = run(tmp_path, "mixed_conventions.jsonl")
    old, new = records["q-mixed-old"], records["q-mixed-new"]
    for key in ("tokens", "labels", "cost_usd"):
        assert old[key] == new[key]
    assert all(old["tokens"][c] > 0 for c in ("definitions", "system", "history", "tool_results"))
    # a tool message carries only its call id: the tool span with that id names the tool
    results = report["cohorts"]["cohort-a"]["components"]["tool_results"]
    assert results["by_class"]["consumer_read"] == results["tokens"]


def test_a_tool_result_takes_the_name_of_its_own_questions_tool_call(tmp_path: Path) -> None:
    """Two questions number their tool calls alike and get the same result text: each
    result is booked under the tool its own question called."""
    response = {
        "role": "tool",
        "parts": [{"type": "tool_call_response", "id": "call_0", "response": "ok"}],
    }
    spans: list[tuple[str, str, str, int, int, dict[str, Any]]] = []
    for trace, question, tool in (
        ("t1", "q-search", "search_notes"),
        ("t2", "q-write", "write_note"),
    ):
        called = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool,
            "gen_ai.tool.call.id": "call_0",
        }
        spans += [
            (trace, question, "agent-a", 0, 100, called),
            (trace, question, "agent-a", 200, 300, {**chat(), "gen_ai.input.messages": [response]}),
        ]
    spec = td.load_cohorts(COHORTS)
    read = td.read_spans([flat_spans(tmp_path, *spans)], spec, {})
    by_class = {
        c.question: td.decompose_call(c, td.DefinitionCounts(), spec)["tool_results"].by_class
        for c in read.calls
    }
    assert by_class == {"q-search": {"consumer_read": 1}, "q-write": {"consumer_write": 1}}


def test_a_call_id_reused_each_response_names_each_result_by_the_tool_that_returned_it(
    tmp_path: Path,
) -> None:
    """A framework numbers tool calls per model response, so `call_0` comes back each
    step: a re-sent result keeps the name of the tool that ran before it was first sent."""

    def response(text: str) -> dict[str, Any]:
        return {
            "role": "tool",
            "parts": [{"type": "tool_call_response", "id": "call_0", "response": text}],
        }

    def called(tool: str) -> dict[str, Any]:
        return {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool,
            "gen_ai.tool.call.id": "call_0",
        }

    found, saved = response("found one note"), response("saved")
    path = flat_spans(
        tmp_path,
        ("t1", "q-steps", "agent-a", 0, 100, called("search_notes")),
        ("t1", "q-steps", "agent-a", 200, 300, {**chat(), "gen_ai.input.messages": [found]}),
        ("t1", "q-steps", "agent-a", 400, 500, called("write_note")),
        ("t1", "q-steps", "agent-a", 600, 700, {**chat(), "gen_ai.input.messages": [found, saved]}),
    )
    spec = td.load_cohorts(COHORTS)
    read = td.read_spans([path], spec, {})
    first, second = (
        td.decompose_call(c, td.DefinitionCounts(), spec)["tool_results"].by_class
        for c in sorted(read.calls, key=lambda c: c.start_ns)
    )
    assert first == {"consumer_read": 4}
    assert second == {"consumer_read": 4, "consumer_write": 2}


def test_input_tokens_that_exclude_the_cache_are_read_as_the_uncached_share(tmp_path: Path) -> None:
    """1,000 input tokens beside 6,000 read and 2,000 written: `auto` reads the input as
    the uncached share, `true` as the whole input."""

    def whole_input(records: dict[str, dict[str, Any]]) -> int:
        return sum(records["q-uncached-only"]["tokens"][c] for c in td.INPUT_COMPONENTS)

    _, report, records = run(tmp_path / "auto", "cached_prefix.otlp.json")
    assert whole_input(records) == 1000 + 6000 + 2000
    assert report["input_read_as"] == {"including_cache": 1, "uncached_only": 1}
    markdown = (tmp_path / "auto" / "out" / "components.md").read_text()
    assert "Input tokens include the cache: auto" in markdown

    explicit = cohort_file(tmp_path, input_includes_cache="true")
    _, report, records = run(tmp_path / "true", "cached_prefix.otlp.json", cohorts=explicit)
    assert whole_input(records) == 6000 + 2000
    assert report["input_includes_cache"] == "true"


def test_an_unpriced_model_keeps_its_tokens_and_leaves_the_cohort_cost_unknown(
    tmp_path: Path,
) -> None:
    _, report, records = run(tmp_path, "after_cutover.jsonl")
    unpriced = records["q-w1-4"]
    assert unpriced["tokens"]["unsplit_input"] == 900 and unpriced["tokens"]["output"] == 60
    assert set(unpriced["cost_usd"].values()) == {None}
    cohort = report["cohorts"]["cohort-a"]
    assert cohort["cost_usd"] is None and cohort["spend_share"] is None
    assert cohort["unpriced_share"] == pytest.approx(1 / cohort["calls"])
    assert cohort["cost_usd_priced"] > 0


def test_spans_of_other_operations_that_carry_usage_add_no_call(tmp_path: Path) -> None:
    """The agent span carries the run's whole usage and the search's embedding span its
    own, on a model the completion table does not price: neither is a model call."""
    _, report, records = run(tmp_path, "non_generation_usage.jsonl")
    record = records["q-non-generation"]
    assert record["calls"] == 2
    assert sum(record["tokens"].values()) == (900 + 50) + (1200 + 60)
    usage = ((900, 50), (1200, 60))
    whole = sum(turn_cost_usd(MODEL, input_tokens=i, output_tokens=o) for i, o in usage)
    assert sum(record["cost_usd"].values()) == pytest.approx(whole, abs=1e-12)
    # model time is the two generations, not the agent span's whole interval
    assert (record["wall_ms"], record["model_ms"]) == (3000, 800 + 900)
    cohort = report["cohorts"]["cohort-a"]
    assert cohort["unpriced_share"] == 0 and cohort["cost_usd"] is not None
    assert [model for model, _, _ in cohort["models"]] == [MODEL]


def test_a_cost_no_call_measured_reads_unavailable_and_a_partial_one_says_so(
    tmp_path: Path,
) -> None:
    """A cohort whose calls carry no usage has no cost, never a 0; one where some calls
    lack usage gives the cost of the rest and the share of calls it leaves out."""
    path = flat_spans(
        tmp_path,
        ("t1", "q-unmeasured", "agent-a", 0, 100, chat()),
        ("t2", "q-half", "agent-b-web", 0, 100, chat((900, 50))),
        ("t2", "q-half", "agent-b-web", 200, 300, chat()),
    )
    code, report, records = run(tmp_path, path)
    assert code == td.EXIT_OK
    unmeasured, half = report["cohorts"]["cohort-a"], report["cohorts"]["cohort-b"]
    assert unmeasured["cost_usd"] is unmeasured["cost_usd_priced"] is None
    assert unmeasured["no_usage_share"] == 1
    assert set(records["q-unmeasured"]["cost_usd"].values()) == {None}
    measured = turn_cost_usd(MODEL, input_tokens=900, output_tokens=50)
    assert half["cost_usd"] == pytest.approx(measured, abs=1e-12)
    assert half["no_usage_share"] == 0.5
    markdown = (tmp_path / "out" / "components.md").read_text()
    total = next(line for line in markdown.splitlines() if line.startswith("| total |"))
    assert total == (
        f"| total | unavailable (no call carried usage) | {measured:.6f}"
        " (no usage on 50.0% of calls) |"
    )


def test_a_question_takes_the_first_cohort_rule_any_of_its_spans_matches(tmp_path: Path) -> None:
    _, report, records = run(tmp_path, "first_evidence.otlp.json")
    # spans of both services: the first rule wins
    assert records["q-no-cite"]["cohort"] == "cohort-a"
    # no rule matches: reported, never dropped
    assert records["q-no-entry"]["cohort"] == td.UNASSIGNED
    assert report["cohorts"][td.UNASSIGNED]["questions"] == 1
    # the trace's root names the question for children that carry no question attribute
    assert records["q-first-evidence"]["calls"] == 3


def test_failed_statements_are_classed_and_re_issues_counted_within_the_window(
    tmp_path: Path,
) -> None:
    extra = ("--query-log", str(FIXTURES / "query_log.jsonl"))
    _, report, records = run(tmp_path, "parallel_batch.otlp.json", extra=extra)
    record = records["q-parallel"]
    assert record["failed_statements"] == 5
    assert record["failed_by_class"] == dict.fromkeys(
        ("unknown_column", "wrong_join", "syntax", "unknown_relation", "other"), 1
    )
    # a changed-shape re-issue and a same-shape retry inside the window; the statement
    # after the syntax error comes outside it
    assert (record["reissued_changed_shape"], record["reissued_same_shape"]) == (1, 1)
    statements = report["cohorts"]["cohort-a"]["statements"]
    assert statements["statements"] == 8
    assert statements["per_turn"]["failed"] == 5 / report["cohorts"]["cohort-a"]["turns"]
    assert report["cohorts"]["cohort-b"]["statements"] is None


def test_query_log_rows_of_another_cohort_or_an_unknown_question_count_as_unmatched(
    tmp_path: Path,
) -> None:
    """A failure logged for a question of another cohort, and one for a question the
    spans lack, add to neither the named cohort's figures nor any question's."""
    extra_rows = [
        {
            "event_time": "2026-03-03T09:20:00Z",
            "session": session,
            "query": "SELEC 1",
            "exception": "Syntax error",
        }
        for session in ("q-live-seq", "q-absent")
    ]
    log = _write(
        tmp_path,
        "query_log.jsonl",
        (FIXTURES / "query_log.jsonl").read_text()
        + "".join(json.dumps(row) + "\n" for row in extra_rows),
    )
    _, report, records = run(tmp_path, "parallel_batch.otlp.json", extra=("--query-log", str(log)))
    statements = report["cohorts"]["cohort-a"]["statements"]
    assert (statements["statements"], statements["failed"], statements["unmatched_rows"]) == (
        8,
        5,
        2,
    )
    assert records["q-live-seq"]["failed_statements"] == 0
    assert report["cohorts"]["cohort-b"]["statements"] is None
    assert report["query_log"] == {
        "cohort": "cohort-a",
        "cohort_in_spans": True,
        "statements": 8,
        "unmatched_rows": 2,
    }
    markdown = (tmp_path / "out" / "components.md").read_text()
    assert "| query-log rows matching no question (count) | 2 | - |" in markdown


def test_a_query_log_whose_cohort_the_spans_lack_still_reports_its_rows(tmp_path: Path) -> None:
    """The log names cohort-a and the spans hold cohort-b alone: no cohort section shows
    the rows, so the report's header counts them as matching no question."""
    path = flat_spans(tmp_path, ("t1", "q-other", "agent-b-web", 0, 100, chat((900, 50))))
    extra = ("--query-log", str(FIXTURES / "query_log.jsonl"))
    code, report, _ = run(tmp_path, path, extra=extra)
    assert code == td.EXIT_OK
    assert list(report["cohorts"]) == ["cohort-b"]
    assert report["query_log"] == {
        "cohort": "cohort-a",
        "cohort_in_spans": False,
        "statements": 0,
        "unmatched_rows": 8,
    }
    markdown = (tmp_path / "out" / "components.md").read_text()
    assert (
        "- Query log of cohort-a: 0 statements of its questions, 8 rows matching none"
        " (the spans hold no question of it)"
    ) in markdown


def test_a_statement_shape_ignores_its_literals() -> None:
    assert td.statement_shape(
        "SELECT a FROM t1 WHERE x = 'it''s'  AND n = 3.5"
    ) == td.statement_shape("select a   from t1 where x = 'other' and n = 7")
    assert td.statement_shape("SELECT a FROM t") != td.statement_shape("SELECT b FROM t")


def test_each_cohort_section_carries_the_report_inputs(tmp_path: Path) -> None:
    _, report, _ = run(tmp_path, "parallel_batch.otlp.json")
    cohorts = report["cohorts"]
    for section in cohorts.values():
        assert {
            "window_start",
            "window_end",
            "spend_share",
            "traffic_share",
            "shares",
            "models",
            "prompt_versions",
            "live_query_turns",
            "dependent_chain_turns",
            "integrations",
            "tool_calls_by_class",
            "tokens_basis",
        } <= section.keys()
        assert (
            section["window_start"].endswith("Z")
            and section["window_start"] < section["window_end"]
        )
        assert set(section["shares"]) == {*td.COMPONENTS, "tool_time", "index_tool_time"}
        assert sum(section["shares"][c] for c in td.COMPONENTS) == pytest.approx(1)
        [(model, first, last)] = section["models"]
        assert model == MODEL and section["window_start"] <= first < last <= section["window_end"]
        assert section["tokens_basis"] == "measured"
        assert section["integrations"] is None
    assert sum(s["traffic_share"] for s in cohorts.values()) == pytest.approx(1)
    assert sum(s["spend_share"] for s in cohorts.values()) == pytest.approx(1)
    live = cohorts["cohort-b"]
    # two sequential live-query steps chain once; two calls in one batch do not
    assert (live["live_query_turns"], live["dependent_chain_turns"]) == (3, 1)
    assert [v[0] for v in live["prompt_versions"]] == ["v1", "v2"]
    markdown = (tmp_path / "out" / "components.md").read_text()
    assert "| dependent-chain share | - | 33.3% |" in markdown

    _, report, _ = run(
        tmp_path, "parallel_batch.otlp.json", cohorts=cohort_file(tmp_path, live_query_tools=None)
    )
    assert report["cohorts"]["cohort-b"]["live_query_turns"] is None
    assert report["cohorts"]["cohort-b"]["dependent_chain_turns"] is None


def test_fallback_questions_are_counted_per_integration_and_week_after_the_cutover(
    tmp_path: Path,
) -> None:
    extra = ("--integration-map", str(FIXTURES / "integration_map.json"))
    _, report, _ = run(tmp_path, "after_cutover.jsonl", extra=extra)
    cohort_a, cohort_b = report["cohorts"]["cohort-a"], report["cohorts"]["cohort-b"]
    # week 1: one of four in-scope questions read through the per-system tool; the
    # question before the cutover and the held-back one are not counted. Week 2: a
    # lookup before a write is counted apart and is no fallback.
    assert cohort_a["integrations"] == {
        "integration-a": {"2026-03-02": [1, 4, 0], "2026-03-09": [0, 3, 1]}
    }
    assert cohort_b["integrations"] == {}
    for section in (cohort_a, cohort_b):
        assert sum(section["tool_calls_by_class"].values()) == section["tool_calls"]
    assert cohort_a["tool_calls_by_class"] == {
        "loom_read": 3,
        "loom_write": 0,
        "consumer_read": 4,
        "consumer_write": 1,
        "other": 1,
    }
    markdown = (tmp_path / "out" / "components.md").read_text()
    assert "| integration-a, 2026-03-02 | 1 of 4 (lookups 0) | - |" in markdown

    _, report, _ = run(tmp_path, "after_cutover.jsonl")
    assert report["cohorts"]["cohort-a"]["integrations"] is None


def test_gzipped_spans_in_a_directory_read_like_the_plain_file(tmp_path: Path) -> None:
    spans = tmp_path / "spans" / "nested"
    spans.mkdir(parents=True)
    (spans / "batch.otlp.json.gz").write_bytes(
        gzip.compress((FIXTURES / "parallel_batch.otlp.json").read_bytes())
    )
    (spans / "notes.txt").write_text("not spans")
    _, _, plain = run(tmp_path / "plain", "parallel_batch.otlp.json")
    _, _, zipped = run(tmp_path / "zipped", tmp_path / "spans")
    assert zipped == plain


def _write(tmp_path: Path, name: str, content: Any) -> Path:
    path = tmp_path / name
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


@pytest.mark.parametrize(
    ("case", "field"),
    [
        ("cohort_version", "version must be 1"),
        ("unknown_tool_class", "tool_classes[0] names unknown class 'reader'"),
        (
            "unknown_cohort",
            "integrations[0].cohorts names a cohort the cohort file lacks (cohort-z)",
        ),
        ("naive_cutover", "integrations[0].cutover is naive"),
        ("missing_spans", "missing.jsonl: no such file"),
        ("query_log_section", "query log given but the cohort file has no query_log section"),
        ("no_generation", "no generation span in 1 files"),
    ],
)
def test_a_setup_error_exits_2_with_one_line_naming_the_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str, field: str
) -> None:
    spans: list[str | Path] = ["parallel_batch.otlp.json"]
    cohorts, extra = COHORTS, ()
    imap = json.loads((FIXTURES / "integration_map.json").read_text())
    if case == "cohort_version":
        cohorts = cohort_file(tmp_path, version=2)
    elif case == "unknown_tool_class":
        cohorts = cohort_file(tmp_path, tool_classes=[["read_*", "reader"]])
    elif case in ("unknown_cohort", "naive_cutover"):
        integration = imap["integrations"][0]
        if case == "unknown_cohort":
            integration["cohorts"] = ["cohort-z"]
        else:
            integration["cutover"] = "2026-03-02T00:00:00"
        extra = ("--integration-map", str(_write(tmp_path, "map.json", imap)))
    elif case == "missing_spans":
        spans = [tmp_path / "missing.jsonl"]
    elif case == "query_log_section":
        cohorts = cohort_file(tmp_path, query_log=None)
        extra = ("--query-log", str(FIXTURES / "query_log.jsonl"))
    else:
        span = {"trace_id": "t", "span_id": "s", "name": "GET /", "attributes": {"session.id": "q"}}
        spans = [_write(tmp_path, "http.jsonl", json.dumps(span) + "\n")]
    code, report, _ = run(tmp_path, *spans, cohorts=cohorts, extra=extra)
    assert code == td.EXIT_SETUP and not report
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1 and field in err


Edit = Callable[[dict[str, Any]], None]


@pytest.mark.parametrize(
    ("name", "edit", "message"),
    [
        (
            "cohorts.json",
            lambda d: d.update(input_includes_cache=["auto"]),
            "input_includes_cache must be auto, true or false",
        ),
        (
            "cohorts.json",
            lambda d: d.update(input_includes_cache=1),
            "input_includes_cache must be auto, true or false",
        ),
        (
            "cohorts.json",
            lambda d: d.update(cache_write_ttl={"ttl": "1h"}),
            "cache_write_ttl must be 5m or 1h",
        ),
        (
            "cohorts.json",
            lambda d: d["cohorts"][1].update(prefx="agent-b"),
            "cohorts[1].prefx is not a cohort rule field",
        ),
        (
            "cohorts.json",
            lambda d: d["query_log"].update(cohrt="cohort-a"),
            "query_log.cohrt is not a query_log field",
        ),
        (
            "integration_map.json",
            lambda d: d.update(holdbak_attribute="holdback"),
            "holdbak_attribute is not an integration map field",
        ),
        (
            "integration_map.json",
            lambda d: d["integrations"][0].update(cutovr="2026-03-09T00:00:00Z"),
            "integrations[0].cutovr is not an integration field",
        ),
    ],
    ids=[
        "includes-cache-list",
        "includes-cache-number",
        "ttl-object",
        "rule-typo",
        "query-log-typo",
        "map-typo",
        "integration-typo",
    ],
)
def test_a_wrong_value_or_an_unknown_field_exits_2_naming_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, edit: Edit, message: str
) -> None:
    """A list or a number where a word belongs, or a misspelt field at any depth of the
    cohort file or the integration map, stops the run instead of reading as a default."""
    files = {
        n: json.loads((FIXTURES / n).read_text()) for n in ("cohorts.json", "integration_map.json")
    }
    edit(files[name])
    paths = {n: _write(tmp_path, n, content) for n, content in files.items()}
    code, report, _ = run(
        tmp_path,
        "parallel_batch.otlp.json",
        cohorts=paths["cohorts.json"],
        extra=("--integration-map", str(paths["integration_map.json"])),
    )
    assert code == td.EXIT_SETUP and not report
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1 and message in err


def test_the_cohorts_flag_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        td.main([str(FIXTURES / "parallel_batch.otlp.json")])
    assert exit_.value.code == td.EXIT_SETUP
    assert "--cohorts" in capsys.readouterr().err


def test_selftest_passes(capsys: pytest.CaptureFixture[str]) -> None:
    assert td.main(["--selftest"]) == td.EXIT_OK
    assert capsys.readouterr().out.strip() == "selftest ok"
