"""Offline tests for the decision-timeline scenario and the harness's parsers: no server,
no network, no clock."""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
import pytest

from bench import temporal_adr_e2e as e2e
from bench import temporal_adr_scenario as sc
from bench.bench_namespaces import _chunk_of, erase_on_exit_sync

# The issue's four axes, by hand: (axis, surface kind, as_of, knowledge) -> ADR ids.
TRUTH = {
    (sc.FUTURE_EFFECTIVE, "all", "2026-10-30T12:00:00Z", "current"): {"ADR-01"},
    (sc.DELAYED_INGESTION, "memory", "2026-11-02T00:00:00Z", "between"): {"ADR-01"},
    (sc.DELAYED_INGESTION, "memory", "2026-11-02T00:00:00Z", "current"): {"ADR-02"},
    (sc.DELAYED_INGESTION, "facts", "2026-11-02T00:00:00Z", "current"): {"ADR-02"},
    (sc.BOUNDARY, "all", "2026-10-31T23:59:59Z", "current"): {"ADR-01"},
    (sc.BOUNDARY, "all", "2026-11-01T00:00:00Z", "current"): {"ADR-02"},
    (sc.PROVENANCE, "all", "2026-08-31T23:59:59Z", "current"): set(),
}


def _kind(surface: str) -> str:
    return "memory" if surface in sc.MEMORY_SURFACES else "facts"


def test_derived_table_equals_the_hand_written_truth() -> None:
    answered = [c for c in sc.CHECKS if not c.refused and not c.by_source]
    seen = set()
    for c in answered:
        key = (c.axis, _kind(c.surface), c.as_of, c.knowledge)
        want = TRUTH.get(key) or TRUTH.get((c.axis, "all", c.as_of, c.knowledge))
        assert want is not None, c
        assert set(c.expected) == want, c
        seen.add((c.axis, c.as_of, c.knowledge))
    assert {(a, t, k) for (a, _, t, k) in TRUTH} == seen


def test_every_surface_is_checked_on_each_instant_that_names_all() -> None:
    for (axis, kind, as_of, knowledge), _ in TRUTH.items():
        if kind != "all":
            continue
        surfaces = {
            c.surface
            for c in sc.CHECKS
            if (c.axis, c.as_of, c.knowledge) == (axis, as_of, knowledge) and not c.by_source
        }
        assert surfaces == set(sc.SURFACES), (axis, as_of)


def test_facts_plane_refuses_known_as_of() -> None:
    refused = [c for c in sc.CHECKS if c.refused]
    assert {c.surface for c in refused} == set(sc.FACTS_REFUSALS)
    assert all(c.knowledge == "between" and not c.expected for c in refused)
    # No other check puts record time on the facts plane.
    assert not [
        c
        for c in sc.CHECKS
        if c.surface in sc.FACTS_SURFACES and c.knowledge == "between" and not c.refused
    ]


def test_provenance_expects_each_adrs_own_source() -> None:
    by_source = [c for c in sc.CHECKS if c.by_source]
    assert {c.surface for c in by_source} == set(sc.SOURCE_SURFACES)
    for c in by_source:
        owner = "ADR-01" if c.as_of < sc.HANDOFF else "ADR-02"
        assert set(c.expected) == {sc.BY_ID[owner].source_trace}, c
    traces = [a.source_trace for a in sc.ADRS]
    assert len(set(traces)) == len(traces) and all("ADR-0" in t for t in traces)


def test_no_overlap_and_no_gap_at_the_handoff() -> None:
    # One ADR owns every instant from the first valid_at, the handoff included.
    for at in ("2026-09-01T00:00:00Z", "2026-10-31T23:59:59Z", sc.HANDOFF, "2027-01-01T00:00:00Z"):
        for surface in sc.SURFACES:
            assert len(sc.expected_adrs(surface, at, "current")) == 1, (surface, at)
    assert sc.expected_adrs("memory.get", sc.BEFORE_ANY_DECISION, "current") == frozenset()


def test_every_check_names_an_implemented_surface() -> None:
    assert set(sc.SURFACES) == set(e2e.READERS)
    assert set(sc.SOURCE_SURFACES) <= set(e2e.SOURCE_READERS)
    assert {c.surface for c in sc.CHECKS} <= set(e2e.READERS)
    assert {c.axis for c in sc.CHECKS} == set(sc.AXES)


def test_ingestions_hold_the_stated_intervals() -> None:
    a = {e["memory_key"]: e for e in sc.ingestion_entries("A")}
    b = {e["memory_key"]: e for e in sc.ingestion_entries("B")}
    assert set(a) == {"adr-01"} and "valid_to" not in a["adr-01"]
    assert set(b) == {"adr-01", "adr-02"}
    assert b["adr-01"]["valid_to"] == sc.HANDOFF and "valid_to" not in b["adr-02"]
    # A re-send keeps what a missing field would clear.
    assert b["adr-01"]["valid_at"] and b["adr-01"]["source_trace"]
    assert sc.final_entries() == list(b.values())
    assert sc.RELATION.endswith("_status")


def test_between_instant_holds_a_and_not_b() -> None:
    stamp_a = 1_800_000_000_123_456_789
    between = e2e.between_instant(stamp_a)
    assert e2e.holds(between, stamp_a)
    assert not e2e.holds(between, stamp_a + int(sc.INGESTION_GAP_S * 1e9))
    assert e2e.iso(between).endswith("Z")


def test_parsers() -> None:
    hits = {"results": [{"memory_key": "adr-02", "x": {"memory_key": "other"}}]}
    assert e2e.adrs_of_keys(e2e.memory_keys(hits)) == {"ADR-02"}
    assert e2e.serves_value({"found": True, "verdict": "value"})
    assert not e2e.serves_value({"found": True, "verdict": "pending"})
    assert not e2e.serves_value({"found": False})
    assert e2e.adrs_of_facts({"rows": [{"object": "session"}, {"object": "x"}]}) == {
        "ADR-01",
        "unknown:x",
    }
    assert e2e.adrs_of_nodes({"nodes": [{"entity": "visitor"}, {"entity": "conversion"}]}) == {
        "ADR-02"
    }
    assert e2e.adrs_of_facts({}) == set()


def test_judge() -> None:
    plain = next(c for c in sc.CHECKS if not c.refused)
    refusal = next(c for c in sc.CHECKS if c.refused)
    assert e2e.judge(plain, set(plain.expected), refused=False) == e2e.PASS
    assert e2e.judge(plain, set(plain.expected) | {"ADR-02"}, refused=False) == e2e.FAIL
    assert e2e.judge(plain, None, refused=True) == e2e.FAIL
    assert e2e.judge(refusal, None, refused=True) == e2e.UNSUPPORTED_OK
    assert e2e.judge(refusal, set(), refused=False) == e2e.FAIL


def test_refusal_is_told_from_other_errors() -> None:
    def error(status: int, body: str) -> httpx.HTTPStatusError:
        req = httpx.Request("POST", "http://x/v1/facts.list")
        return httpx.HTTPStatusError(
            body, request=req, response=httpx.Response(status, request=req)
        )

    assert e2e.is_refusal(error(422, '{"code": "PAST_TIME_UNSUPPORTED"}'))
    assert not e2e.is_refusal(error(422, '{"code": "KNOWN_AS_OF_IN_FUTURE"}'))
    assert not e2e.is_refusal(error(500, "PAST_TIME_UNSUPPORTED"))


def _reader(answers: list[dict[str, object]], seen: list[dict[str, object]]) -> e2e.Reader:
    def post(op: str, body: dict[str, object]) -> dict[str, object]:
        seen.append({"op": op, **body})
        return answers.pop(0) if answers else {"found": False, "verdict": "no_recorded_assertion"}

    return e2e.Reader(post, {"org": "o", "namespace": "n", "agent": "a"}, "2026-12-01T00:00:00Z")


def test_wait_settled_polls_the_later_decision_until_it_stops_pending() -> None:
    seen: list[dict[str, object]] = []
    r = _reader([{"verdict": "pending"}, {"verdict": "pending"}], seen)
    assert e2e.wait_settled(r, timeout_s=5.0, poll_s=0.0)
    assert len(seen) == 3
    later = next(a.key for a in sc.ADRS if a.ingestion == "B")
    assert {s["memory_key"] for s in seen} == {later}
    assert all(s["known_as_of"] == r.known_as_of for s in seen)


def test_wait_settled_gives_up_at_the_timeout() -> None:
    seen: list[dict[str, object]] = []
    r = _reader([{"verdict": "pending"}] * 1000, seen)
    assert not e2e.wait_settled(r, timeout_s=0.0, poll_s=0.0)


def test_a_source_key_that_does_not_resolve_is_named() -> None:
    times = {"as_of": "2026-11-01T00:00:00Z"}
    served = {"found": True, "verdict": "value", "source_trace": "git:x@1:docs/adr/ADR-02.md"}
    assert e2e._trace(_reader([served], []), "adr-02", times) == {"git:x@1:docs/adr/ADR-02.md"}
    assert e2e._trace(_reader([{"found": False}], []), "adr-01", times) == {"unresolved:adr-01"}


def test_source_memory_get_reads_each_key_once_and_names_a_missing_source() -> None:
    seen: list[dict[str, object]] = []
    served = {"found": True, "verdict": "value", "source_trace": "git:x@1:docs/adr/ADR-01.md"}
    no_trace = {"found": True, "verdict": "value"}
    r = _reader([served, no_trace], seen)
    keys = [a.key for a in sc.ADRS]
    assert e2e.source_memory_get(r, {"as_of": "2026-10-31T23:59:59Z"}) == {
        "git:x@1:docs/adr/ADR-01.md",
        f"unresolved:{keys[1]}",
    }
    assert [s["memory_key"] for s in seen] == keys
    # A decision memory.get does not serve is no part of the answer.
    assert e2e.source_memory_get(_reader([{"found": False}, {"found": False}], []), {}) == set()


def test_a_read_refused_with_another_4xx_fails_its_check_and_a_5xx_stops_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = next(c for c in sc.CHECKS if c.surface == "memory.get" and not c.by_source)
    req = httpx.Request("POST", "http://x/v1/memory.get")

    def answering(status: int) -> None:
        def read(r: e2e.Reader, times: object) -> set[str]:
            raise httpx.HTTPStatusError(
                '{"code": "KNOWN_AS_OF_IN_FUTURE"}',
                request=req,
                response=httpx.Response(status, request=req),
            )

        monkeypatch.setitem(e2e.READERS, "memory.get", read)

    r = _reader([], [])
    answering(422)
    row = e2e.run_check(r, r, check)
    assert (row["got"], row["verdict"]) == ("HTTP 422", e2e.FAIL)
    for status in (500, 429):
        answering(status)
        with pytest.raises(httpx.HTTPStatusError):
            e2e.run_check(r, r, check)


def _setup(
    *,
    exists: bool = False,
    refuse: Literal["all", "facts"] | None = None,
    written: bool = True,
    match: str,
) -> tuple[list[str], list[str]]:
    """Run the harness's setup against a fake server under its erase-on-exit block and
    return the ops it posted and the namespaces it asked to erase."""
    ops: list[str] = []
    erased: list[str] = []

    def post(op: str, body: dict[str, object]) -> dict[str, object]:
        op = op.removeprefix("/v1/")
        ops.append(op)
        if op == "namespace.get":
            return {"found": exists}
        if op == "namespace.register" and refuse is not None:
            if refuse == "all" or str(body["namespace"]).endswith(f"-{refuse}"):
                raise RuntimeError("refused")
        if op == "erasure.request":
            erased.extend(_chunk_of(body))
        if op == "memory.bulk_set" and not written:
            return {"written": []}
        return {}

    args = argparse.Namespace(org="o", keep_namespaces=False, settle_timeout_s=0.0)
    with pytest.raises(RuntimeError, match=match), erase_on_exit_sync(post, org="o"):
        e2e.run(post, args)
    return ops, erased


def test_a_name_that_already_exists_is_neither_registered_written_nor_erased() -> None:
    ops, erased = _setup(exists=True, match="already exists")
    assert ops == ["namespace.get"]
    assert erased == []


def test_a_failed_registration_stops_the_run_and_erases_nothing() -> None:
    ops, erased = _setup(refuse="all", match="refused")
    assert ops == ["namespace.get", "namespace.register"]
    assert erased == []


def test_a_failed_second_claim_erases_only_the_first_name_and_writes_nothing() -> None:
    ops, erased = _setup(refuse="facts", match="refused")
    assert ops.count("namespace.register") == 2
    assert "memory.bulk_set" not in ops
    assert len(erased) == 1 and not erased[0].endswith("-facts")


def test_a_failed_first_write_erases_only_the_two_namespaces_the_run_created() -> None:
    ops, erased = _setup(written=False, match="not fully written")
    assert ops.count("namespace.register") == 2
    assert ops.count("memory.bulk_set") == 1
    memory_ns, facts_ns = erased
    assert memory_ns.startswith("bench-adr-") and facts_ns == f"{memory_ns}-facts"
    # A second run mints names of its own.
    assert _setup(written=False, match="not fully written")[1][0] != memory_ns


def _facts_reader(rows: list[dict[str, object]]) -> e2e.Reader:
    by_key = {a.key: a.source_trace for a in sc.ADRS}

    def post(op: str, body: dict[str, object]) -> dict[str, object]:
        if op == "facts.list":
            return {"rows": rows}
        key = str(body["memory_key"])
        return {"found": True, "verdict": "value", "source_trace": by_key[key]}

    return e2e.Reader(post, {"org": "o", "namespace": "n", "agent": "a"}, "2026-12-01T00:00:00Z")


def test_an_extra_unsourced_fact_row_fails_the_handoff_and_provenance_checks() -> None:
    adr = next(a for a in sc.ADRS if a.ingestion == "B")
    own: dict[str, object] = {"object": adr.obj, "source_keys": [adr.key]}
    times = {"as_of": sc.AFTER_HANDOFF}
    assert e2e.read_facts_list(_facts_reader([own]), times) == {adr.id}
    assert e2e.source_facts_list(_facts_reader([own]), times) == {adr.source_trace}

    extra: dict[str, object] = {"object": "pageview", "source_keys": []}
    assert e2e.read_facts_list(_facts_reader([own, extra]), times) == {
        adr.id,
        "unknown:pageview",
    }
    assert e2e.source_facts_list(_facts_reader([own, extra]), times) == {
        adr.source_trace,
        "unsourced:pageview",
    }


def test_a_fact_row_sourced_from_another_decision_fails_provenance() -> None:
    a, b = sc.ADRS
    swapped: list[dict[str, object]] = [
        {"object": a.obj, "source_keys": [b.key]},
        {"object": b.obj, "source_keys": [a.key]},
    ]
    got = e2e.source_facts_list(_facts_reader(swapped), {"as_of": sc.AFTER_HANDOFF})
    assert got == {
        a.source_trace,
        b.source_trace,
        f"not-its-source:{a.obj}",
        f"not-its-source:{b.obj}",
    }


def test_a_short_ingestion_is_no_written_scenario() -> None:
    with pytest.raises(RuntimeError, match="not fully written"):
        e2e.ingest(lambda op, body: {"written": [{"version": 1}]}, {}, [{}, {}])


def test_a_csv_that_cannot_be_written_loses_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    row = {f: "x" for f in e2e.FIELDS} | {"verdict": e2e.PASS}
    blocker = tmp_path / "file"
    blocker.write_text("")
    with pytest.raises(OSError):
        e2e.report([row], blocker / "out.csv")  # the parent is a file
    out = capsys.readouterr().out
    row_line = out.splitlines()[1]
    assert row_line.startswith("x") and e2e.PASS in row_line
    assert "1/1 checks passed" in out and "wrote" not in out


A_STAMP = 1_798_000_000_000_000_000


def _scenario(stamps_b: list[int], monkeypatch: pytest.MonkeyPatch) -> e2e.Reader:
    """`write_scenario` against a fake server: ingestion A at one stamp, B at `stamps_b`."""
    monkeypatch.setattr("bench.temporal_adr_e2e.time.sleep", lambda s: None)
    answers = [[A_STAMP], stamps_b]

    def post(op: str, body: dict[str, object]) -> dict[str, object]:
        return {"written": [{"version": v} for v in answers.pop(0)]}

    return e2e.write_scenario(post, {"org": "o", "namespace": "n", "agent": "a"})


def test_a_cutoff_inside_ingestion_b_is_refused_before_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # B's first entry lands just before A + 1 s, its second just after: the cutoff would
    # see ADR-01 closed but not ADR-02.
    split = [A_STAMP + 999_999_000, A_STAMP + 1_000_002_000]
    with pytest.raises(RuntimeError, match="does not fall between"):
        _scenario(split, monkeypatch)
    r = _scenario([A_STAMP + 3_000_000_000, A_STAMP + 3_000_004_000], monkeypatch)
    assert e2e.holds(datetime.fromisoformat(r.known_as_of), A_STAMP)


def test_both_searches_ask_for_ten_hits() -> None:
    for read in (e2e.read_memory_search, e2e.source_memory_search):
        seen: list[dict[str, object]] = []
        read(_reader([{"results": []}], seen), {"as_of": sc.AFTER_HANDOFF})
        assert seen[0]["op"] == "memory.search" and seen[0]["top_k"] == 10
        assert "limit" not in seen[0]
