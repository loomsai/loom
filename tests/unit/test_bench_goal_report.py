"""bench/goal_report.py: the measured-goal report regenerated offline from the stored
records a manifest pins, its statistics and verdict sentences, the triggers, and the lint
that withholds every verdict outside the decision rule. The records come from
tests/unit/_goal_report_world.py; bench/fixtures/goal_report/ is its committed world."""

from __future__ import annotations

import dataclasses
import json
import math
import re
import shutil
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bench import _gate
from bench import goal_report as gr
from bench import trace_decompose as td
from bench.goal_records import ClassRecall, Manifest, Row, load_manifest
from tests.unit import _goal_report_world as gw

FIXTURE = gw.FIXTURE
MANIFEST = FIXTURE / "manifest.json"
EXPECTED = FIXTURE / "expected"
FAST = dataclasses.replace(gr.RULES, resamples=200)  # the decision rule's statistics, sooner
SMALL_NOTICE = "notice cohort_small [cohort-b]: 6 units, below 30: reported, not gated\n"


@pytest.fixture(autouse=True)
def fast_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gr, "RULES", FAST)


@dataclasses.dataclass
class Run:
    """One run of the command over a written world."""

    code: int
    md: str
    report: dict[str, Any]
    err: str
    root: Path

    def cohort(self, name: str) -> dict[str, Any]:
        return next(c for c in self.report["cohorts"] if c["cohort"] == name)

    def verdict(self, cohort: str, slot: str) -> dict[str, Any]:
        return self.cohort(cohort)["verdicts"][slot]  # type: ignore[no-any-return]

    @property
    def codes(self) -> set[str]:
        return {f["code"] for f in self.report["lint"]}

    def check(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
        """`--check` against this run's report: the exit code, stdout and stderr."""
        out = self.root / "report"
        code = gr.main(
            ["--from", str(self.root / "records" / "manifest.json"), "--out", str(out), "--check"]
        )
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def edit(self, change: Callable[[dict[str, Any]], None]) -> None:
        """Hand-edit the stored report.json."""
        path = self.root / "report" / "report.json"
        stored = json.loads(path.read_text(encoding="utf-8"))
        change(stored)
        path.write_text(gr.render_json(stored), encoding="utf-8")


def run(tmp_path: Path, w: gw.World, capsys: pytest.CaptureFixture[str], name: str = "run") -> Run:
    root = tmp_path / name
    manifest = gw.write(w, root / "records")
    code = gr.main(["--from", str(manifest), "--out", str(root / "report")])
    report = root / "report"
    return Run(
        code,
        (report / "report.md").read_text(encoding="utf-8"),
        json.loads((report / "report.json").read_text(encoding="utf-8")),
        capsys.readouterr().err,
        root,
    )


def manifest_of(tmp_path: Path, w: gw.World) -> Manifest:
    return load_manifest(gw.write(w, tmp_path / "records"))


def cohort_of(report: dict[str, Any], name: str) -> dict[str, Any]:
    return next(c for c in report["cohorts"] if c["cohort"] == name)


def case(row: Row) -> int:
    return int(row.case_id.rsplit("-", 1)[1])


# ---------------------------------------------------------------- regeneration


def test_the_committed_fixture_regenerates_byte_for_byte_under_the_decision_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gr, "RULES", gr.Rules())
    code = gr.main(["--from", str(MANIFEST), "--out", str(EXPECTED), "--check"])
    out, err = capsys.readouterr()
    assert (code, out, err) == (0, "", SMALL_NOTICE)


def test_the_committed_records_are_the_world_written_through_the_records_writers(
    tmp_path: Path,
) -> None:
    gw.write(gw.world(), tmp_path)

    def files(root: Path) -> list[Path]:
        return sorted(
            p.relative_to(root)
            for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).parts[0] != "expected"
        )

    assert files(FIXTURE) == files(tmp_path)
    for relative in files(FIXTURE):
        assert (tmp_path / relative).read_bytes() == (FIXTURE / relative).read_bytes(), relative


def test_the_command_writes_both_files_and_check_fails_on_one_edited_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    r = run(tmp_path, gw.world(), capsys)
    assert (r.code, r.err) == (0, SMALL_NOTICE)
    assert r.check(capsys) == (0, "", SMALL_NOTICE)

    md = r.root / "report" / "report.md"
    md.write_text(r.md.replace("Status: gated; guarded.", "Status: gated.", 1), encoding="utf-8")
    code, diff, _ = r.check(capsys)
    assert code == 1
    assert {"-Status: gated.", "+Status: gated; guarded."} <= set(diff.splitlines())


def test_a_record_changed_after_the_manifest_is_refused_naming_the_file_and_both_digests(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = tmp_path / "records"
    shutil.copytree(FIXTURE, records, ignore=shutil.ignore_patterns("expected"))
    rows = records / "run" / "rows.jsonl"
    pinned = json.loads((records / "manifest.json").read_text())["run"]["sha256"]["rows.jsonl"]
    first, rest = rows.read_text().split("\n", 1)
    rows.write_text(first.replace('"label":"WRONG"', '"label":"CORRECT"') + "\n" + rest)

    code = gr.main(["--from", str(records / "manifest.json"), "--out", str(tmp_path / "out")])
    err = capsys.readouterr().err
    assert code == 2
    assert "run/rows.jsonl" in err and pinned in err and gw.digest(rows) in err
    assert not (tmp_path / "out").exists()


def _section(**changes: Any) -> Callable[[gw.World], None]:
    return lambda w: w.section("cohort-a").update(changes)


def _entry(key: str, **changes: Any) -> Callable[[gw.World], None]:
    """An edit of the world's manifest entry `key`."""
    return lambda w: getattr(w, key).update(changes)


MALFORMED: dict[str, tuple[Callable[[gw.World], None], dict[str, Any], str]] = {
    # case: (edit of the fixture world, keys set in its manifest, the refusal)
    "held_back as a list": (
        lambda w: None,
        {"held_back": ["cohort-a"]},
        "manifest.json: held_back is not an object",
    ),
    "a held-back entry as a list": (
        lambda w: None,
        {"held_back": {"cohort-a": []}},
        "manifest.json: held_back.cohort-a is not an object",
    ),
    "exceptions as an object": (
        lambda w: None,
        {"exceptions": {"cohort": "cohort-a"}},
        "manifest.json: exceptions is not a list of objects",
    ),
    "worker cost as a list": (
        lambda w: None,
        {"worker_cost": [0.1]},
        "manifest.json: worker_cost is not an object",
    ),
    "a worker cost as a string": (
        _entry("worker_cost", usd="1.2"),
        {},
        "manifest.json: worker_cost.usd is not a number",
    ),
    "a stale-hit sample as a string": (
        _entry("stale_hits", sampled="60"),
        {},
        "manifest.json: stale_hits.sampled is not a non-negative integer",
    ),
    "a negative live-leg count": (
        _entry("live_legs", legs={"ran:ok": -1}),
        {},
        "manifest.json: live_legs.legs.ran:ok is not a non-negative integer",
    ),
    "a model span of two entries": (
        _section(models=[["model-a", gw.WINDOW[0]]]),
        {},
        "components.json: cohorts.cohort-a.models[0] is not a list of 3 entries",
    ),
    "an integration's weeks as a list": (
        _section(integrations={"integration-a": [[1, 40, 0]]}),
        {},
        "components.json: cohorts.cohort-a.integrations.integration-a is not an object",
    ),
    "a fallback cell of two entries": (
        _section(integrations={"integration-a": {"2026-03-02": [1, 40]}}),
        {},
        "components.json: cohorts.cohort-a.integrations.integration-a.2026-03-02 is not a list "
        "of 3 entries",
    ),
    "a fallback count as a string": (
        _section(integrations={"integration-a": {"2026-03-02": [1, "40", 0]}}),
        {},
        "components.json: cohorts.cohort-a.integrations.integration-a.2026-03-02[1] is not a "
        "non-negative integer",
    ),
    "a week that is not a date": (
        _section(integrations={"integration-a": {"week 10": [1, 40, 0]}}),
        {},
        "components.json: cohorts.cohort-a.integrations.integration-a.week 10 is not an "
        "ISO-8601 date",
    ),
}


@pytest.mark.parametrize("name", MALFORMED)
def test_a_malformed_manifest_is_refused_naming_the_file_and_the_key(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit, keys, refusal = MALFORMED[name]
    w = gw.world()
    edit(w)
    path = gw.write(w, tmp_path / "records")
    path.write_text(json.dumps({**json.loads(path.read_text()), **keys}), encoding="utf-8")
    code = gr.main(["--from", str(path), "--out", str(tmp_path / "out")])
    assert (code, capsys.readouterr().err) == (2, f"goal_report: refused: {refusal}\n")


# ---------------------------------------------------------------- verdict sentences


def sentence_world() -> gw.World:
    """Four guarded main cohorts of 309 judged questions each, the judged set a gate at
    7 points needs under judge J 0.9. cohort-a's B answers a third wrongly; cohort-b's B
    spends more tokens than A0 and is slower than A5; cohort-c's B costs a quarter less
    than an A5 as dear as A0, with every lever's arm; cohort-d's B costs about A5's and
    takes A5's time."""
    b_c = dataclasses.replace(gw.B, tokens=0.75)
    return gw.replay_world(
        gw.Cohort("cohort-a", 309, wrong=tuple(range(0, 309, 3))),
        gw.Cohort(
            "cohort-b",
            309,
            shapes={**gw.SHAPES, "b": dataclasses.replace(gw.B, tokens=1.2, time=1.0)},
        ),
        gw.Cohort(
            "cohort-c",
            309,
            shapes={
                "a0": gw.A0,
                "a5": dataclasses.replace(gw.A5, tokens=1.0),
                "b": b_c,
                "b_snippet": dataclasses.replace(b_c, tokens=1.0),
                "b_rank": dataclasses.replace(b_c, calls=5),
                "b_fanout": dataclasses.replace(b_c, time=1.0),
            },
        ),
        gw.Cohort(
            "cohort-d",
            309,
            shapes={**gw.SHAPES, "a5": dataclasses.replace(gw.A5, tokens=0.6, time=0.7)},
        ),
    )


@pytest.fixture(scope="module")
def sentences(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Manifest, dict[str, Any]]]:
    """The sentence world's manifest and its report before the lint."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(gr, "RULES", FAST)
        m = load_manifest(gw.write(sentence_world(), tmp_path_factory.mktemp("sentences")))
        yield m, gr.compute(m)


def test_each_cost_sentence_follows_its_rule_and_prints_verbatim_once(
    sentences: tuple[Manifest, dict[str, Any]],
) -> None:
    m, raw = sentences
    assert gr.lint(m, raw) == []
    chosen = {c["cohort"]: c["verdicts"]["cost"]["sentence"] for c in raw["cohorts"]}
    assert chosen == {"cohort-a": 1, "cohort-b": 2, "cohort-c": 3, "cohort-d": 4}
    md = gr.render_markdown(gr.withhold(raw, []))
    assert [md.count(s) for s in gr.COST_SENTENCES] == [1, 1, 1, 1]


def test_each_time_sentence_follows_the_upper_bounds(
    sentences: tuple[Manifest, dict[str, Any]],
) -> None:
    _, raw = sentences
    chosen = {c["cohort"]: c["verdicts"]["time"]["sentence"] for c in raw["cohorts"]}
    assert chosen == {"cohort-a": 1, "cohort-b": 3, "cohort-c": 1, "cohort-d": 2}

    def sentence(ub: float, p95: float, p95_ub: float) -> int:
        cell = {"ub": ub, "p95_ratio": {"ratio": p95, "lb": 0.9, "ub": p95_ub}}
        return gr.time_sentence({"pairs": {"a5": {"answer_time": cell}}})

    # The upper bounds decide: a p95 point of 1.05 within the guard does not.
    assert sentence(1.02, 1.05, 1.15) == 3
    assert sentence(1.02, 1.05, 1.1) == 2
    assert sentence(0.99, 1.3, 1.5) == 1


def test_a_time_sentence_without_its_p95_bound_is_caught(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    r = run(tmp_path, gw.world(), capsys)
    r.edit(lambda s: cohort_of(s, "cohort-a")["pairs"]["a5"]["answer_time"].pop("p95_ratio"))
    code, _, err = r.check(capsys)
    assert code == 1
    assert (
        "stored report.json: error time_verdict_basis [cohort-a]: a time verdict needs a "
        "guarded cohort and enough paired timings: the p95 ratio of time to answer against A5 "
        "is not measured"
    ) in err


def test_a_saving_needs_a_baseline_from_before_the_step(
    sentences: tuple[Manifest, dict[str, Any]],
) -> None:
    m, raw = sentences
    found = gr.lint(dataclasses.replace(m, baseline_report=None), raw)
    assert {(f.code, f.cohort) for f in found} == {
        ("baseline_missing", "cohort-c"),
        ("baseline_missing", "cohort-d"),
    }
    withheld = cohort_of(gr.withhold(raw, found), "cohort-c")["verdicts"]
    assert withheld["cost"]["withheld_by"] == "baseline_missing"
    assert withheld["time"]["sentence"] == 1


def test_a_cut_beyond_the_addressable_share_withholds_the_saving(
    sentences: tuple[Manifest, dict[str, Any]],
) -> None:
    m, raw = sentences
    cohort = cohort_of(raw, "cohort-c")
    assert cohort["addressable_share"]["share"] >= 1 - cohort["pairs"]["a0"]["tokens"]["ratio"]
    edited = json.loads(json.dumps(raw))
    cohort = cohort_of(edited, "cohort-c")
    cohort["pairs"]["a0"]["tokens"]["ratio"] = 0.6
    cohort["addressable_share"] = {"share": 0.3}
    found = gr.lint(m, edited)
    assert [(f.code, f.cohort) for f in found] == [("addressable_exceeded", "cohort-c")]
    assert "cut of 40.0% against an addressable share 30.0%" in found[0].message


# ---------------------------------------------------------------- cohorts


def test_an_answer_app_reads_quality_cost_and_latency_and_takes_no_time_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    r = run(tmp_path, gw.world(), capsys)
    section = r.md.split("## cohort-c", 1)[1].split("\n## ", 1)[0]
    app = section.split("###", 1)[0]
    assert f"| {gr.NAMES['quality']} | unresolved: " in app
    assert f"| {gr.NAMES['cost_per_answer']} | A0 $" in app
    assert f"| {gr.NAMES['answer_latency']} | A0 p50 " in app
    assert f"| {gr.NAMES['answer_time']}, B vs A0 | " in app
    assert "Cost:" not in app and r.cohort("cohort-c")["verdicts"] == {}
    assert "Held-back comparison" not in section  # the headline of a guarded main cohort only

    r.edit(lambda s: cohort_of(s, "cohort-c")["verdicts"].update(time={"sentence": 1}))
    code, _, err = r.check(capsys)
    assert code == 1
    assert "stored report.json: error time_verdict_basis [cohort-c]" in err


def test_a_gated_answer_app_takes_its_answer_quality_verdict_and_no_sentence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app = gw.Cohort("cohort-a", 309, shapes={"a0": gw.A0, "b": gw.B}, guarded=False)
    r = run(tmp_path, gw.replay_world(app), capsys)
    assert (r.code, r.err) == (0, "")
    assert r.cohort("cohort-a")["gated"]
    assert r.cohort("cohort-a")["verdicts"].keys() == {"quality:a0"}
    assert f"- {gr.NAMES['quality']}, B vs A0: pass: " in r.md
    assert "- Cost:" not in r.md and "- Time:" not in r.md


def test_an_answer_app_whose_b_trials_all_broke_prints_no_cost_per_answer_for_b(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    w.change_rows(
        lambda r: r.cohort == "cohort-c" and r.arm == "b",
        status="broken",
        broken_reason="loom_unreachable",
        label="",
    )
    w.set_proof("cohort-c", "b", broken={f"c-{i:03d}": "loom_unreachable" for i in range(6)})
    r = run(tmp_path, w, capsys)
    assert r.cohort("cohort-c")["pairs"]["a0"]["cost_per_answer"]["b"] is None
    assert f"| {gr.NAMES['cost_per_answer']} | A0 $0.0" in r.md
    assert ", B — |" in r.md


def test_an_unknown_spend_share_leaves_no_cohort_main_and_says_so(tmp_path: Path) -> None:
    w = gw.world()
    w.section("cohort-c")["spend_share"] = None
    report = gr.compute(manifest_of(tmp_path, w))
    assert {c["not_gated"] for c in report["cohorts"]} == {
        "a cohort's spend share is unknown, so no cohort is main"
    }


def test_a_baseline_prints_a0_and_the_lever_caps_with_no_b_column_and_no_sentence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.replay_world(gw.Cohort("cohort-a", 30), kind="baseline")
    replayed = run(tmp_path, w, capsys)
    manifest = gw.write(w, tmp_path / "bare")
    pinned = json.loads(manifest.read_text(encoding="utf-8"))
    del pinned["run"]
    manifest.write_text(json.dumps(pinned), encoding="utf-8")
    out = tmp_path / "bare-report"
    code = gr.main(["--from", str(manifest), "--out", str(out)])
    bare = (out / "report.md").read_text(encoding="utf-8")
    assert capsys.readouterr().err == ""

    sentences = (*gr.COST_SENTENCES, *gr.TIME_SENTENCES)
    for exit_code, md in ((replayed.code, replayed.md), (code, bare)):
        assert exit_code == 0
        assert "B vs" not in md and "### Verdicts" not in md
        assert not any(sentence in md for sentence in sentences)
        assert "| cohort-a | 38.6% | 25.0% | 30.0% | 5.0% | 30.0% |" in md  # the lever caps
    assert replayed.err == ""
    c = replayed.cohort("cohort-a")
    assert (c["pairs"], c["attribution"], c["verdicts"]) == ({}, {}, {})
    assert c["arm_figures"]["a0"]["n"] == 30
    assert "Status: reported, not gated (a baseline gives no verdict); guarded." in replayed.md
    assert "### A0\n\n| Measure | A0, 30 questions |" in replayed.md
    assert "### A0" not in bare


def test_a_guarded_cohort_under_30_units_is_reported_not_gated_with_a_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    w.plan["cohorts"]["cohort-b"]["units"] = 29
    r = run(tmp_path, w, capsys)
    assert r.code == 0
    assert (
        "| cohort-b | 20.0% | 22.2% | 29 | yes | yes | reported, not gated (29 units, below 30) |"
        in r.md
    )
    assert r.cohort("cohort-b")["verdicts"] == {}
    assert r.err == "notice cohort_small [cohort-b]: 29 units, below 30: reported, not gated\n"


# ---------------------------------------------------------------- lint


def _window_end(day: str) -> Callable[[gw.World], None]:
    def edit(w: gw.World) -> None:
        w.section("cohort-a")["window_end"] = day

    return edit


def _second_model(w: gw.World) -> None:
    w.section("cohort-a")["models"].append(["model-b", gw.WINDOW[0], gw.WINDOW[1]])


def _rows_of(arm: str, **changes: Any) -> Callable[[gw.World], None]:
    def edit(w: gw.World) -> None:
        w.change_rows(lambda r: r.cohort == "cohort-a" and r.arm == arm, **changes)

    return edit


def _one_b_row_listing(w: gw.World) -> None:
    first = next(r for r in w.rows if r.cohort == "cohort-a" and r.arm == "b")
    w.change_rows(lambda r: r is first, listing_sha256=gw.sha("another listing"))


def _unpriced_unit(w: gw.World) -> None:
    q = w.questions[0]
    w.questions[0] = dataclasses.replace(q, cost_usd={**q.cost_usd, "unsplit_input": None})


def _held_back_b_as_slow_as_a0(w: gw.World) -> None:
    w.questions = gw.held_back_units("cohort-a", 30, seed=5, time=1.0)


def _baseline_without_basis(w: gw.World) -> None:
    assert w.baseline is not None
    w.baseline["cohorts"][0]["decomposition"].pop("basis")


def _owner_exception(w: gw.World) -> None:
    _held_back_b_as_slow_as_a0(w)
    figures = {"held_back_answer_time_ub": 1.06}
    w.exceptions.append(
        {
            "cohort": "cohort-a",
            "owner": "owner-a",
            "reason": "a named exception",
            "figures": figures,
        }
    )


LINT_CASES: dict[str, tuple[Callable[[gw.World], None], str, str]] = {
    # case: (edit of the fixture world, the code, the verdict it withholds in cohort-a)
    "margin 6": (lambda w: w.plan["gate"].update(margin_pp=6.0), "margin_off_rule", "quality:a0"),
    "trials 2": (lambda w: w.plan.update(trials=2), "trials_off_rule", "quality:a5"),
    "tokens estimated": (_rows_of("a0", tokens_basis="estimated"), "tokens_estimated", "cost"),
    "a basis missing": (_rows_of("a0", tokens_basis="counted"), "basis_missing", "time"),
    "A5 without its reduce path": (
        lambda w: w.plan["cohorts"]["cohort-a"]["a5"].pop("reduce"),
        "a5_incomplete",
        "time",
    ),
    "one B row on another listing": (_one_b_row_listing, "listing_mismatch", "time"),
    "window ended 15 days before": (
        _window_end("2026-03-05T00:00:00Z"),
        "decomposition_stale",
        "cost",
    ),
    "window ended 14 days and an hour before": (
        _window_end("2026-03-05T23:00:00Z"),
        "decomposition_stale",
        "cost",
    ),
    "a baseline decomposition without its basis": (
        _baseline_without_basis,
        "basis_missing",
        "cost",
    ),
    "split cohort without held-back units": (
        lambda w: w.held_back.clear(),
        "no_held_back",
        "cost",
    ),
    "two models in the window": (_second_model, "window_change", "time"),
    "no B/A0 time-to-answer bound": (_rows_of("a0", answer_ms=0), "guard_missing", "cost"),
    "one unpriced held-back unit": (_unpriced_unit, "guard_missing", "cost"),
    "modelled model cost": (
        _rows_of("b", model_cost_basis="modelled"),
        "modelled_as_result",
        "cost",
    ),
    "proxy first evidence on one side": (
        _rows_of("a0", first_evidence_basis="proxy"),
        "first_evidence_definitions",
        "time",
    ),
    "cut over with its guard failed": (
        _held_back_b_as_slow_as_a0,
        "cutover_without_exception",
        "cost",
    ),
}


@pytest.mark.parametrize("name", LINT_CASES)
def test_each_break_of_the_rule_withholds_its_verdict_under_its_code(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit, code, slot = LINT_CASES[name]
    w = gw.world()
    edit(w)
    r = run(tmp_path, w, capsys)
    assert r.code == 1
    assert code in r.codes
    verdict = r.verdict("cohort-a", slot)
    assert verdict["withheld_by"] == code
    assert verdict["text"].startswith("No verdict: ")
    assert f"withheld ({code}). No verdict: " in r.md
    assert f"error {code} [" in r.err


@pytest.mark.parametrize(
    "edit",
    [_window_end("2026-03-06T00:00:00Z"), _owner_exception],
    ids=["window ended 14 days before", "cut over with an owner exception"],
)
def test_the_edges_of_the_rule_pass(
    edit: Callable[[gw.World], None], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    edit(w)
    r = run(tmp_path, w, capsys)
    assert (r.code, r.err) == (0, SMALL_NOTICE)


def test_a_judge_below_the_floor_runs_no_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    real = _gate.paired_gate

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(gr, "paired_gate", spy)
    w = gw.world()
    w.calibration = {**(w.calibration or {}), "tpr": 0.6, "fpr": 0.05}
    r = run(tmp_path, w, capsys)
    assert calls == []
    assert r.code == 1
    assert "error judge_floor [all]: the judge's J is 0.55, below 0.6" in r.err
    for slot in ("quality:a0", "quality:a5", "cost"):
        assert r.verdict("cohort-a", slot)["withheld_by"] == "judge_floor"
    assert r.md.count("| answer quality | withheld (judge_floor): ") == 3


def test_a_gate_on_fewer_judged_questions_than_the_judge_needs_is_withheld(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    r = run(tmp_path, gw.replay_world(gw.Cohort("cohort-a", 300)), capsys)
    assert r.code == 1
    assert (
        "error judged_set_small [cohort-a/a0]: 300 judged questions against a0; a gate at 7 "
        "points under judge J 0.90 needs 309"
    ) in r.err
    assert r.verdict("cohort-a", "quality:a0")["withheld_by"] == "judged_set_small"


@pytest.mark.parametrize(
    "changes, withheld",
    [
        (
            {
                "status": "broken",
                "broken_reason": "judge_failure",
                "label": "",
                "gold_in_reach": None,
            },
            "an arm's broken-run share exceeds the failure limit",
        ),
        ({"label": ""}, "an arm has unfinished items"),
        ({"label": "", "gold_in_reach": None}, None),
    ],
    ids=["broken in every arm", "labelled in no arm", "without gold"],
)
def test_a_judged_question_lost_in_every_arm_stays_in_the_gates_run_health(
    changes: dict[str, Any], withheld: str | None, tmp_path: Path
) -> None:
    """400 questions, 25 of them lost alike in every arm. A judge failure is a broken run
    in each arm, 6.25% of the questions, above the 5% limit; gold evidence without a label
    reads unfinished; a question with neither label nor gold is not judged and leaves the
    gate, which compares the other 375."""
    w = gw.replay_world(gw.Cohort("cohort-a", 400))
    w.change_rows(lambda r: case(r) < 25, **changes)
    w.proofs = gw.proofs_of(w.rows)
    quality = cohort_of(gr.compute(manifest_of(tmp_path, w)), "cohort-a")["pairs"]["a0"]["quality"]
    if withheld is None:
        assert quality["verdict"] == "pass" and quality["n"] == 375
    else:
        assert quality == {"verdict": "withheld", "reason": withheld, "excluded": 25}


def test_the_aa_band_reads_b_on_the_aa_questions_and_scales_to_the_gate(tmp_path: Path) -> None:
    """60 questions, an A/A arm on the first 20 that answers three of them wrongly, and B
    broken on two outside them. Counting those two, an A/A gate over 22 questions would be
    withheld at a 9% broken share; it reads B on the A/A questions alone, and the gate
    against A0 takes its band scaled by √(n_AA ÷ n), here √(20 ÷ 58)."""
    w = gw.replay_world(
        gw.Cohort("cohort-a", 60, shapes={**gw.SHAPES, "aa": gw.B}, broken=(40, 50))
    )
    w.aa_rows = [
        dataclasses.replace(r, label="WRONG") if case(r) in (2, 7, 11) else r
        for r in w.rows
        if r.arm == "aa" and case(r) < 20
    ]
    w.rows = [r for r in w.rows if r.arm != "aa"]
    w.proofs = gw.proofs_of(w.rows + w.aa_rows)

    def labels(rows: Iterable[Row]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r.case_id, []).append(r.label)
        return out

    aa = labels(w.aa_rows)
    null = _gate.paired_gate(
        labels(r for r in w.rows if r.arm == "b" and r.case_id in aa),
        aa,
        clusters={r.case_id: r.cluster for r in w.rows},
        resamples=FAST.resamples,
        seed=FAST.seed,
    )
    assert isinstance(null, _gate.GateResult) and null.n == 20
    quality = cohort_of(gr.compute(manifest_of(tmp_path, w)), "cohort-a")["pairs"]["a0"]["quality"]
    assert quality["n"] == 58
    band = round(_gate.band_from_null(null) * math.sqrt(20 / 58), 2)
    assert quality["band_pp"] == band != _gate.DEFAULT_BAND_PP


# ---------------------------------------------------------------- proofs


def test_an_arm_whose_proof_failed_prints_no_score_and_a_score_put_back_is_caught(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    w.set_proof("cohort-a", "a5", proved=False)
    r = run(tmp_path, w, capsys)
    assert r.cohort("cohort-a")["pairs"]["a5"] == {"no_score": "proof failed"}
    lines = r.md.splitlines()
    tokens = next(line for line in lines if line.startswith(f"| {gr.NAMES['tokens']} |"))
    assert tokens.endswith(" | no score: proof failed |")
    assert "| b_snippet | no score: proof failed |" in lines
    assert "a5_incomplete" in r.codes

    score = {"ratio": 0.9, "lb": 0.8, "ub": 1.0, "delta_pct": -10.0, "n": 28}
    r.edit(lambda s: cohort_of(s, "cohort-a")["attribution"].update(b_snippet={"tokens": score}))
    code, _, err = r.check(capsys)
    assert code == 1
    assert "stored report.json: error proof_failed [cohort-a/b_snippet]" in err


@pytest.mark.parametrize("refused, readable", [(0.06, False), (0.05, True)])
def test_an_ablation_whose_guard_refused_too_much_is_not_interpretable(
    refused: float, readable: bool, tmp_path: Path
) -> None:
    w = gw.replay_world(gw.Cohort("cohort-a", 30, shapes={**gw.SHAPES, **gw.ABLATIONS}))
    w.set_proof("cohort-a", "b_fanout", guard_refused_share=refused)
    c = cohort_of(gr.compute(manifest_of(tmp_path, w)), "cohort-a")
    if readable:
        assert "tokens" in c["attribution"]["b_fanout"]
        assert c["addressable_share"]["share"] > 0
    else:
        assert c["attribution"]["b_fanout"] == {"not_interpretable": 0.06}
        assert c["addressable_share"] == {
            "not_measured": "b_fanout: not interpretable (guard refused 6.0%)"
        }


# ---------------------------------------------------------------- the held-back comparison


def held_back_world(**units: float) -> gw.World:
    """A guarded main cohort that splits its traffic, after its cutover: 309 judged
    questions in the replay, and 40 conversations per held-back arm."""
    shapes = {**gw.SHAPES, "a5": dataclasses.replace(gw.A5, tokens=0.6)}
    w = gw.replay_world(
        gw.Cohort("cohort-a", 309, shapes=shapes, can_split=True), kind="after_cutover"
    )
    w.held_back = {"cohort-a": {"arms": {"a0": "cohort-a-a0", "b": "cohort-a-b"}}}
    w.questions = gw.held_back_units("cohort-a", 40, seed=5, **units)
    return w


def test_a_held_back_b_at_four_fifths_of_a0_passes_the_guard(tmp_path: Path) -> None:
    c = cohort_of(gr.compute(manifest_of(tmp_path, held_back_world())), "cohort-a")
    held = c["held_back"]
    assert held["units"] == {"a0": 40, "b": 40} and held["gated"]
    for key in ("tokens", "answer_time"):
        assert held[key]["ratio"] == pytest.approx(0.8, abs=1e-3)
        assert held[key]["ub"] < 1
    assert gr.guard_failed(c) is False
    assert c["verdicts"]["cost"]["sentence"] in (3, 4)


def test_a_held_back_b_as_slow_as_a0_holds_the_cutover_and_a_claim_is_caught(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    r = run(tmp_path, held_back_world(time=1.0), capsys)
    held = r.cohort("cohort-a")["held_back"]["answer_time"]
    assert held["ub"] >= 1
    assert r.verdict("cohort-a", "cost")["sentence"] == 2

    def claim(s: dict[str, Any]) -> None:
        cohort_of(s, "cohort-a")["verdicts"]["cost"] = {"sentence": 3, "text": gr.COST_SENTENCES[2]}

    r.edit(claim)
    code, _, err = r.check(capsys)
    assert code == 1
    assert "stored report.json: error claim_after_failed_guard [cohort-a]" in err


def test_a_held_back_arm_under_30_units_is_reported_and_the_guard_reads_the_replay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    w.questions = [q for q in w.questions if q.question != "a0-000"]
    r = run(tmp_path, w, capsys)
    c = r.cohort("cohort-a")
    assert c["held_back"]["units"] == {"a0": 29, "b": 30} and not c["held_back"]["gated"]
    assert "| tokens per question (cost-weighted) | reported, not gated: mean B " in r.md
    assert gr.guard_bounds(c).keys() == {"tokens", "answer_time"}
    assert r.code == 0
    assert "notice cohort_small [cohort-a/a0]: the held-back a0 arm has 29 units" in r.err


def test_a_cohort_that_cannot_split_prints_its_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    w.held_back = {"cohort-a": {"cannot_split": "one client serves every user"}}
    r = run(tmp_path, w, capsys)
    assert "### Held-back comparison\n\ncannot split: one client serves every user.\n" in r.md
    assert r.code == 0


# ---------------------------------------------------------------- figures


def test_cost_of_pass_without_a_correct_trial_is_not_measured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    w.change_rows(lambda r: r.cohort == "cohort-b" and r.arm == "b", label="WRONG")
    r = run(tmp_path, w, capsys)
    assert r.cohort("cohort-b")["pairs"]["a0"]["cost_of_pass"] == {
        "basis": "measured",
        "not_measured": "undefined in 200 of 200 resamples: too few correct trials",
    }


def test_a_fallback_week_from_the_decomposition_reopens_its_cutover_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spans = td.FIXTURES
    out = tmp_path / "decomposed"
    code = td.main(
        [
            str(spans / "after_cutover.jsonl"),
            *("--cohorts", str(spans / "cohorts.json")),
            *("--integration-map", str(spans / "integration_map.json")),
            *("--out", str(out)),
        ]
    )
    assert code == 0
    w = gw.world()
    w.components = json.loads((out / "components.json").read_text())
    r = run(tmp_path, w, capsys)
    reopened = "Fallback rate is 25.0% for integration-a in the week of 2026-03-02: its cutover is reopened."
    assert r.md.count(reopened) == 1
    assert r.md.count("its cutover is reopened") == 1
    assert (
        "| fallback rate, integration-a, week of 2026-03-09 | 0.0% (0 of 3; read-before-write "
        "lookups 1, counted apart) |"
    ) in r.md


def test_skipped_legs_and_stale_hits_read_their_saved_counts_or_say_not_measured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    days = "2026-03-02 to 2026-03-15"
    r = run(tmp_path, gw.world(), capsys)
    assert (
        f"| legs skipped for identity | 5.0% (10 of 200 live legs, {days}; deployment-wide) |"
        in r.md
    )
    assert f"| stale-hit rate | 5.0% (3 of 60 sampled hits, {days}) |" in r.md

    w = gw.world()
    assert w.live_legs is not None
    # A leg skipped as another person's source is skipped for the caller's identity too.
    w.live_legs["legs"] = {
        "ran:ok": 180,
        "skipped:identity": 6,
        "skipped:owner": 4,
        "skipped:limit": 10,
    }
    r = run(tmp_path, w, capsys, name="owner")
    assert (
        f"| legs skipped for identity | 5.0% (10 of 200 live legs, {days}; deployment-wide) |"
        in r.md
    )

    w = gw.world()
    w.live_legs = w.stale_hits = None
    w.section("cohort-a")["integrations"] = None
    r = run(tmp_path, w, capsys, name="without")
    assert "| legs skipped for identity | not measured: no live_legs file in the manifest |" in r.md
    assert "| stale-hit rate | not measured: no stale-hit sample in the manifest |" in r.md
    assert (
        "| fallback rate | not measured: the decomposition ran without --integration-map |"
    ) in r.md
    assert (
        "per-system calls per question; live legs not measured: no live_legs file in the manifest |"
    ) in r.md


@pytest.mark.parametrize(
    "start, end, figure",
    [
        ("2026-03-02T00:00:00Z", "2026-03-16T00:00:00Z", "1.00 live legs per question"),
        (
            "2026-03-09T00:00:00Z",
            "2026-03-16T00:00:00Z",
            "live legs not measured: the live_legs window covers 2026-03-09 to 2026-03-15, the "
            "decomposition 2026-03-02 to 2026-03-15",
        ),
    ],
    ids=["the decomposition's days", "its last week"],
)
def test_live_legs_per_question_need_the_decomposition_window(
    start: str, end: str, figure: str, tmp_path: Path
) -> None:
    w = gw.world()
    assert w.live_legs is not None
    w.live_legs |= {"window_start": start, "window_end": end}
    report = gr.render_markdown(gr.compute(manifest_of(tmp_path, w)))
    assert report.count(f"per-system calls per question; {figure}") == 3


# ---------------------------------------------------------------- triggers


def trigger(key: str, m: Manifest, report: dict[str, Any] | None = None) -> gr.TriggerState:
    found = next(t for t in gr.TRIGGERS if t.id == key)
    return found.evaluate(m, report or {"cohorts": [{"cohort": "cohort-a", "main": True}]})


@pytest.fixture
def fixture_manifest(tmp_path: Path) -> Manifest:
    return manifest_of(tmp_path, gw.world())


def with_rows(m: Manifest, rows: list[Row]) -> Manifest:
    """`m` with only `rows`, each (cohort, arm) of them proved."""
    return dataclasses.replace(
        m,
        rows=tuple(rows),
        aa_rows=(),
        proofs={(p.cohort, p.arm): p for p in gw.proofs_of(rows)},
    )


def b_rows(n: int, **by_case: Callable[[int], Any]) -> list[Row]:
    """`n` judged B questions, every trial correct, with fields set per question."""
    rows = gw.rows("cohort-a", {"b": gw.B}, n, seed=21)
    return [
        dataclasses.replace(
            r, **({"label": "CORRECT"} | {k: f(case(r)) for k, f in by_case.items()})
        )
        for r in rows
    ]


@pytest.mark.parametrize(
    "turns, chain, state",
    [(199, 100, "not measurable"), (200, 40, "met"), (200, 39, "not met")],
)
def test_dependent_chains_count_from_200_live_query_turns(
    fixture_manifest: Manifest, turns: int, chain: int, state: str
) -> None:
    m = fixture_manifest
    decomposition = tuple(
        dataclasses.replace(c, live_query_turns=turns, dependent_chain_turns=chain)
        if c.cohort == "cohort-a"
        else c
        for c in m.decomposition
    )
    assert (
        trigger("dependent_chain_share", dataclasses.replace(m, decomposition=decomposition)).state
        == state
    )


@pytest.mark.parametrize(
    "n, selection, state",
    [
        (249, lambda i: i % 3 == 0, "not measurable"),
        (250, lambda i: i % 3 == 0, "met"),
        (250, lambda i: False, "not met"),
    ],
)
def test_selection_failure_counts_from_250_judged_questions(
    fixture_manifest: Manifest, n: int, selection: Callable[[int], bool], state: str
) -> None:
    m = with_rows(fixture_manifest, b_rows(n, selection_error=selection))
    assert trigger("selection_failure", m).state == state


@pytest.mark.parametrize(
    "linked, wrong, state",
    [(49, 8, "not measurable"), (50, 8, "met"), (50, 7, "not met")],
)
def test_linked_multi_hop_failure_counts_from_50_linked_and_200_single_hop(
    fixture_manifest: Manifest, linked: int, wrong: int, state: str
) -> None:
    rows = b_rows(
        linked + 200,
        hop=lambda i: "linked_multi" if i < linked else "single",
        label=lambda i: "WRONG" if i < wrong else "CORRECT",
    )
    assert trigger("linked_multi_hop_failure", with_rows(fixture_manifest, rows)).state == state


@pytest.mark.parametrize(
    "semantic, identifier, state",
    [
        ((320, 3.2), (310, -2.0), "met"),
        ((320, 2.9), (310, -2.0), "not met"),
        ((320, 3.2), (310, -7.0), "not met"),
        ((299, 3.2), (310, -2.0), "not measurable"),
    ],
)
def test_semantic_recall_needs_a_gain_and_a_non_inferior_identifier_class(
    fixture_manifest: Manifest,
    semantic: tuple[int, float],
    identifier: tuple[int, float],
    state: str,
) -> None:
    classes = {
        "semantic": ClassRecall(semantic[0], 4.0, semantic[1]),
        "identifier": ClassRecall(identifier[0], 0.0, identifier[1]),
    }
    m = dataclasses.replace(fixture_manifest, replay_classes=classes)
    assert trigger("semantic_recall", m).state == state
    assert trigger("semantic_recall", dataclasses.replace(m, plan=None)) == gr.TriggerState(
        "not measurable", "", "no plan states the margin the identifier class must stay within"
    )


def test_a_per_class_recall_file_without_a_lower_bound_is_refused_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = gw.world()
    assert w.replay_classes is not None
    del w.replay_classes["semantic"]["lb_pp"]
    code = gr.main(["--from", str(gw.write(w, tmp_path)), "--out", str(tmp_path / "out")])
    assert code == 2
    assert (
        capsys.readouterr().err == "goal_report: refused: replay_classes.json: no semantic.lb_pp\n"
    )


@pytest.mark.parametrize(
    "tokens, state", [(0.44, "met"), (0.55, "not met"), (None, "not measurable")]
)
def test_a_batched_arm_saves_when_an_upper_bound_cuts_a_tenth(
    fixture_manifest: Manifest, tokens: float | None, state: str
) -> None:
    batched = dataclasses.replace(gw.B, tokens=tokens or 0.55)
    m = with_rows(
        fixture_manifest, gw.rows("cohort-a", {"b": gw.B, "b_batch": batched}, 30, seed=22)
    )
    assert m.plan is not None
    if tokens is not None:
        m = dataclasses.replace(
            m, plan=dataclasses.replace(m.plan, arm_tags={"b_batch": (gr.BATCHED_TAG,)})
        )
    assert trigger("batched_query_saving", m).state == state


@pytest.mark.parametrize(
    "n, proved, state",
    [(309, True, "met"), (309, False, "not met"), (300, True, "not measurable")],
)
def test_the_table_default_needs_the_judged_set_and_a_passing_proof(
    fixture_manifest: Manifest, n: int, proved: bool, state: str
) -> None:
    m = with_rows(fixture_manifest, gw.rows("cohort-a", {"b": gw.B, "b_table": gw.B}, n, seed=23))
    if not proved:
        proofs = dict(m.proofs)
        proofs["cohort-a", "b_table"] = dataclasses.replace(
            proofs["cohort-a", "b_table"], proved=False
        )
        m = dataclasses.replace(m, proofs=proofs)
    assert trigger("table_default_quality", m).state == state
    assert trigger("table_default_quality", fixture_manifest).state == "not measurable"


def test_the_table_default_reads_b_only_where_the_table_arm_ran(fixture_manifest: Manifest) -> None:
    rows = gw.rows("cohort-a", {"b": gw.B, "b_table": gw.B}, 309, seed=23)
    rows += gw.rows("cohort-b", {"b": gw.B}, 30, seed=24)
    assert trigger("table_default_quality", with_rows(fixture_manifest, rows)).state == "met"


# ---------------------------------------------------------------- names


# The id forms of the documents a change is planned in: none reaches the code, the
# report, the fixture or the docs.
DOCUMENT_IDS = re.compile(
    r"\b(F[0-9]+\.(S?[0-9]+)|DC-F[0-9]+|DI-[AF][0-9]+|K-[A-Z]+(-[A-Z]+)*|[A-Z]{2}\.0\.[0-9]+"
    r"|DD-[0-9]+|M-S[0-9]+|MG-[0-9]+|(CC|GT|TC|SR|IC)-[0-9]+|QAW[0-9]+|QC-?[0-9]+|O[0-9]{1,3}"
    r"|W[0-5]|N[0-9]+[a-z]?(\.[0-9]+)?)\b|§[0-9]"
)
ROOT = FIXTURE.parents[2]
SCANNED = (
    "bench/goal_report.py",
    "bench/goal_records.py",
    "bench/trace_decompose.py",
    "bench/read_surface.py",
    "docs/benchmarks/methodology.md",
    "docs/benchmarks/running.md",
)


def document_ids(paths: list[Path]) -> list[str]:
    return [
        f"{p.name}:{n}: {hit.group(0)}"
        for p in paths
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        for hit in DOCUMENT_IDS.finditer(line)
    ]


def test_no_design_ids(tmp_path: Path) -> None:
    paths = [ROOT / p for p in SCANNED] + sorted(p for p in FIXTURE.rglob("*") if p.is_file())
    assert document_ids(paths) == []

    lines = (EXPECTED / "report.md").read_text(encoding="utf-8").splitlines()
    at = lines.index("## cohort-a")
    probe = "-".join(("MG", "1"))  # joined here, so this file holds no id
    lines[at] += f" {probe}"
    marked = tmp_path / "report.md"
    marked.write_text("\n".join(lines), encoding="utf-8")
    assert document_ids([marked]) == [f"report.md:{at + 1}: {probe}"]


def test_every_measure_and_trigger_prints_under_its_name() -> None:
    assert set(gr.NAMES) == {
        "tokens",
        "definitions",
        "calls_turns",
        "first_evidence_time",
        "answer_time",
        "quality",
        "cost_of_pass",
        "fallback_rate",
        "identity_skips",
        "upstream_calls",
        "stale_hit_rate",
        "selection_errors",
        "loom_cost",
        "cost_per_answer",
        "answer_latency",
        "dependent_chain_share",
        "selection_failure",
        "linked_multi_hop_failure",
        "semantic_recall",
        "batched_query_saving",
        "table_default_quality",
    }
    assert {t.id for t in gr.TRIGGERS} <= gr.NAMES.keys()
    assert gr._measure_rows({"no_score": "proof failed"}).keys() <= gr.NAMES.keys()
