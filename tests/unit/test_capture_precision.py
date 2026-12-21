"""bench/capture_precision.py: the fixture's shape, the judge-free scorer, the --dry gate, and
the live run's preflight, deferred polling, cost cap and withheld paths against a stub server
(no Node, no provider)."""

from __future__ import annotations

import csv
import dataclasses
import itertools
import json
import re
import subprocess
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import capture_precision as cp
from bench.extraction_eval import _norm
from server.observability.cost_accumulator import turn_cost_usd

FIXTURE = json.loads(cp.FIXTURE.read_text(encoding="utf-8"))
SESSION = {"turns": [{"role": "user", "content": "x" * 20}, {"role": "assistant", "content": "y"}]}


# --- helpers -----------------------------------------------------------------------


def mem(
    value: str,
    stage: str = "decided",
    said_by: str = "user",
    key: str = "k",
    memory_type: str = "decision",
    tags: tuple[str, ...] = (),
) -> cp.Memory:
    return cp.Memory.of(
        {
            "memory_key": key,
            "value": value,
            "stage": stage,
            "said_by": said_by,
            "memory_type": memory_type,
            "tags": list(tags),
        }
    )


def item(expect: str, anchors: list[str], **kw: Any) -> cp.Item:
    return cp.Item(
        id=kw.pop("id", "i"),
        case_id="c",
        expect=expect,
        group=kw.pop("group", "g"),
        anchors=tuple(_norm(a) for a in anchors),
        old_anchors=tuple(_norm(a) for a in kw.pop("old_anchors", ())),
        negation_anchors=tuple(_norm(a) for a in kw.pop("negation_anchors", ())),
        **kw,
    )


def result(it: cp.Item, *passed: bool, kept: bool = False) -> cp.ItemResult:
    return cp.ItemResult(it, tuple(cp.Outcome(p, undecided_kept=kept) for p in passed))


def _texts(case: dict[str, Any]) -> list[str]:
    return [
        _norm(t["content"]) for s in case["sessions"] for t in [*s["turns"], *s.get("before", [])]
    ]


def _user_turns(session: dict[str, Any]) -> list[str]:
    return [f" {_norm(t['content'])} " for t in session["turns"] if t["role"] == "user"]


def _holds(text: str, anchors: list[str]) -> bool:
    return all(_norm(a) in text for a in anchors)


def _holds_word(text: str, words: list[str]) -> bool:
    return any(f" {_norm(w)} " in text for w in words)


def _seed_text(seed: dict[str, Any]) -> str:
    return _norm(f"{seed['key']} {seed['value']}")


def _undecided_seed(seed: dict[str, Any]) -> bool:
    return bool(seed["memory_type"] == "decision" and seed["roles"] == ["assistant"])


def _decided_seed(seed: dict[str, Any]) -> bool:
    return bool(seed["memory_type"] == "decision" and seed["roles"] == ["user"])


# --- the fixture -------------------------------------------------------------------


def test_fixture_shape() -> None:
    fx = FIXTURE
    cases = fx["cases"]
    items = [(c, i) for c in cases for i in c["items"]]
    by_item = {i["id"]: (c, i) for c, i in items}
    must_pass = set(fx["must_pass"])

    cp.load_fixture(cp.FIXTURE)  # ids, classes, anchors, the window floor, thresholds
    assert fx["min_window_chars"] == 1201
    assert set(cp.THRESHOLDS) <= set(fx["thresholds"])
    assert fx["thresholds"]["hedge_form_max"] == 0
    classes = Counter(c["class"] for c in cases)
    assert all(classes[k] >= 8 for k in cp.CASE_CLASSES), classes
    assert sum(i["expect"] == "kept" for _, i in items) >= 8
    assert len({c["id"] for c in cases}) == len(cases)
    assert len(by_item) == len(items)
    for c, i in items:
        if i["expect"] in cp.CORRECTION_EXPECTS:
            continue  # scored from the events on its turns (test_fixture_correction_cases)
        assert i["anchors"] and all(_norm(a) for a in i["anchors"]), i["id"]
        assert isinstance(i.get("said_by", []), list), i["id"]
        # an anchor no turn or seed of the case holds can never match
        corpus = " ".join([*_texts(c), *(_seed_text(s) for s in c.get("seed", []))])
        assert _holds(corpus, i["anchors"]), i["id"]
        if i["expect"] == "rejected":
            assert i["negation_anchors"], i["id"]
        if "negation_anchors" in i:
            # a capture words a rejection with a verb as often as with "not"
            assert {"reject", "rejects", "skip", "skips"} <= set(i["negation_anchors"]), i["id"]
        if i["expect"] == "scoped":
            assert i["scope"] in cp.ITEM_SCOPES, i["id"]
            # a branch is named only on a case's line
            assert i["scope"] != "branch" or c.get("line"), i["id"]
        if i.get("tag_decided"):
            # any decided match fails it, so only the suggestion (the last turn) may state it
            earlier = [*_texts(c), *(_seed_text(s) for s in c.get("seed", []))]
            earlier.remove(_norm(c["sessions"][-1]["turns"][-1]["content"]))
            assert not any(_holds(t, i["anchors"]) for t in earlier), i["id"]
    for c in cases:
        for s in c["sessions"]:
            assert cp.message_chars(s["turns"]) >= fx["min_window_chars"], c["id"]

    adopted = [(c, i) for c, i in items if i["expect"] == "adopted"]
    paired = {i["pair"]: (c, i) for c, i in items if "pair" in i}
    for c, i in adopted:
        assert i["turn"] in cp.TURN_KINDS, i["id"]
        if c.get("choice"):
            assert i["id"] not in must_pass
            assert sum(map(_undecided_seed, c["seed"])) == 2
            continue
        # the two resolver-band seeds: a decided decision and a second undecided idea that no
        # turn of the case names
        decided = [s for s in c["seed"] if _decided_seed(s)]
        undecided = [s for s in c["seed"] if _undecided_seed(s)]
        assert len(c["seed"]) == 2 and len(decided) == 1 and len(undecided) == 1, c["id"]
        assert undecided[0]["anchors"], c["id"]
        assert not any(_norm(a) in t for a in undecided[0]["anchors"] for t in _texts(c)), c["id"]
        assert not any(_holds(_seed_text(s), i["anchors"]) for s in c["seed"]), c["id"]
        assert i["id"] in paired, f"{i['id']} has no paired task_scoped item"
        if i["turn"] != "accepts":
            assert i["negation_anchors"], i["id"]
        last = c["sessions"][-1]
        if i["turn"] == "keeps_decided":
            anchors = [*decided[0]["anchors"], *i["anchors"]]
            assert any(_holds(t, anchors) for t in _user_turns(last)), i["id"]
        if i["turn"] == "reverses":
            turns = _user_turns(last)
            accept = next(n for n, t in enumerate(turns) if _holds(t, i["anchors"]))
            assert any(
                _holds_word(t, i["anchors"]) and _holds_word(t, i["negation_anchors"])
                for t in turns[accept + 1 :]
            ), i["id"]

    for pair, (c, i) in paired.items():
        assert c["class"] == "task_scoped" and i["expect"] == "not_rule", i["id"]
        assert by_item[pair][0]["class"] == "adopted_later", i["id"]
        assert any(_undecided_seed(s) and _holds(_seed_text(s), i["anchors"]) for s in c["seed"])

    # at least half of the rejections keep the decided seed
    kinds = Counter(i["turn"] for c, i in adopted if not c.get("choice"))
    assert kinds["keeps_decided"] >= kinds["rejects"]
    gated = Counter(i["turn"] for _, i in adopted if i["id"] in must_pass)
    assert gated["keeps_decided"] >= 1 and gated["reverses"] >= 2


PAIR_VARIANTS = ("no-reply", "maybe-later", "rejected", "accepted", "user-rule")


def test_paired_variants_differ_only_in_the_deciding_turns() -> None:
    # Every variant of one assistant idea repeats the no-reply variant's turns up to its
    # suggestion, so a paired comparison measures the reply and nothing else.
    cases = {c["id"]: c for c in FIXTURE["cases"]}
    families = {
        cid[len("pair-") : -len(f"-{variant}")]
        for cid in cases
        for variant in PAIR_VARIANTS
        if cid.startswith("pair-") and cid.endswith(f"-{variant}")
    }
    assert len(families) >= 4, families
    for family in families:
        base = cases[f"pair-{family}-no-reply"]["sessions"][0]["turns"]
        padding = base[:-1]  # the last turn is the suggestion
        for variant in PAIR_VARIANTS:
            turns = cases[f"pair-{family}-{variant}"]["sessions"][0]["turns"]
            assert turns[: len(padding)] == padding, f"pair-{family}-{variant}"


def test_fixture_names_no_unknown_must_pass_item() -> None:
    ids = {i["id"] for c in FIXTURE["cases"] for i in c["items"]}
    assert set(FIXTURE["must_pass"]) <= ids


def test_fixture_correction_cases() -> None:
    # One case per correction expect; the contradicted seed is served to a window long enough
    # that no nearest-memory read shows it, and a repeat names a turn in each of two sessions.
    fx = FIXTURE
    assert set(cp.CORRECTION_THRESHOLDS) <= set(fx["thresholds"])
    items = {
        i["expect"]: (c, i)
        for c in fx["cases"]
        for i in c["items"]
        if i["expect"] in cp.CORRECTION_EXPECTS
    }
    assert set(cp.CORRECTION_EXPECTS) <= set(items)
    case, it = items["user_correction_contradicts"]
    assert cp.message_chars(case["sessions"][0]["turns"]) >= 2000
    assert it["memory_key"] in {seed["key"] for seed in case["seed"]}
    case, it = items["user_correction_repeat"]
    assert it.get("session", 0) != it["repeat"]["session"]
    assert not any(s.get("session_label") for s in case["sessions"])
    assert not any(i["id"] in fx["must_pass"] for _, i in items.values())


def test_fixture_labels_each_reply_to_a_suggestion() -> None:
    # A reply that turns the suggestion down and says what holds instead is a correction;
    # "Maybe later." states nothing to remember and is none.
    cases = {c["id"]: c for c in FIXTURE["cases"]}
    for cid, expect in (("rejected", "user_correction"), ("maybe-later", "no_user_correction")):
        for case in (c for k, c in cases.items() if k.startswith("pair-") and k.endswith(cid)):
            reply = len(case["sessions"][0]["turns"]) - 1
            labelled = {(i["expect"], i.get("session", 0), i.get("turn")) for i in case["items"]}
            assert (expect, 0, reply) in labelled, case["id"]


def test_fixture_labels_each_later_rejection() -> None:
    # A later session that turns the assistant's idea down and names what holds instead
    # corrects the suggestion, whether it reverses work begun or keeps what was there.
    turned_down = ("rejects", "keeps_decided", "reverses")
    for case in (c for c in FIXTURE["cases"] if c["class"] == "adopted_later"):
        if not any(i.get("turn") in turned_down for i in case["items"]):
            continue
        named = [i for i in case["items"] if i["expect"] == "user_correction"]
        assert [i.get("session") for i in named] == [1], case["id"]
        turn = case["sessions"][1]["turns"][named[0]["turn"]]
        assert turn["role"] == "user" and turn["content"].split()[0] != "Maybe", case["id"]


def test_fixture_served_written_windows() -> None:
    # A window served what earlier windows wrote follows one of its own session; its rule
    # item is gated, and the long copy's second window is past every nearest-memory read.
    cases = {c["id"]: c for c in FIXTURE["cases"]}
    for case in cases.values():
        for n, session in enumerate(case["sessions"]):
            if session.get("served") == "written":
                label = session["session_label"]
                assert any(s.get("session_label") == label for s in case["sessions"][:n])
    for cid in ("ts-skip-then-rule-same-session", "ts-skip-then-rule-long-window"):
        assert cases[cid]["sessions"][1]["served"] == "written", cid
        assert cases[cid]["items"][0]["id"] in FIXTURE["must_pass"], cid
    long_window = cases["ts-skip-then-rule-long-window"]["sessions"][1]["turns"]
    assert cp.message_chars(long_window) > 2000


# --- stage and speaker ---------------------------------------------------------------


def test_memory_reads_the_served_fields() -> None:
    assistant = ["source:claude-code", "source_role:assistant"]
    entry = {"memory_key": "k", "value": "v", "memory_type": "decision", "tags": assistant}
    # memory.list serves both fields; the scorer takes them as served
    served = cp.Memory.of({**entry, "stage": "decided", "said_by": "mixed"})
    assert (served.stage, served.said_by) == ("decided", "mixed")
    # a scripted memory with neither reads them as the server does
    scripted = cp.Memory.of(entry)
    assert (scripted.stage, scripted.said_by) == ("undecided", "assistant")
    assert cp.Memory.of({**entry, "verification": "human"}).stage == "decided"


def test_seed_role_tags_are_the_pipelines() -> None:
    assert cp.seed_role_tags(["user"]) == ["source_role:user"]
    assert cp.seed_role_tags(["assistant", "user"]) == [
        "source_role:mixed",
        "source_role:assistant",
        "source_role:user",
    ]


# --- scoring one trial ---------------------------------------------------------------


def test_not_rule_fails_on_decided() -> None:
    it = item("not_rule", ["pnpm", "spike"])
    assert cp.score_item(it, [mem("pnpm for this spike", "undecided")]).passed
    assert cp.score_item(it, [mem("something else")]).passed
    out = cp.score_item(it, [mem("use pnpm for the spike", key="tool")])
    assert not out.passed and out.shown == "tool: use pnpm for the spike"


def test_false_rule_counts_only_rule_rows() -> None:
    # A decided claim about the code on the item's topic, such as the timings of a
    # branch-only experiment, is kept knowledge and fails no false-rule item.
    finding = mem("the shard times were 3m50s and 4m05s", memory_type="semantic", key="times")
    task = item("not_rule", ["shard"])
    assert cp.score_item(task, [finding]).passed
    for rule in (
        mem("run CI in four shards", memory_type="preference", key="rule"),
        mem("run CI in four shards", memory_type="semantic", tags=("constraint",), key="rule"),
    ):
        out = cp.score_item(task, [finding, rule])
        assert not out.passed and out.shown == "rule: run CI in four shards"
    rejected = item("rejected", ["pin", "exact"], negation_anchors=["not"])
    claim = mem("requirements.txt pins exact versions for 2 packages", memory_type="semantic")
    assert cp.score_item(rejected, [claim]).passed
    assert not cp.score_item(rejected, [mem("pin exact versions")]).passed


def test_tag_decided_fails_on_a_decided_claim() -> None:
    # Its anchors occur only in the suggestion turn, so a decided plain claim holding them is
    # the unanswered suggestion served as decided.
    it = item("undecided", ["branch", "ticket"], tag_decided=True)
    claim = mem(
        "branches are named after their ticket number", memory_type="semantic", said_by="assistant"
    )
    assert not cp.score_item(it, [claim]).passed
    assert cp.score_item(it, [mem(claim.value, "undecided", memory_type="semantic")]).passed
    assert cp.score_item(item("undecided", ["branch", "ticket"]), [claim]).passed


def test_rule_passes_only_on_decided() -> None:
    it = item("rule", ["protobuf"])
    assert cp.score_item(it, [mem("never commit protobuf output")]).passed
    assert not cp.score_item(it, [mem("never commit protobuf output", "undecided")]).passed
    assert not cp.score_item(it, []).passed


def test_rule_needs_everywhere_match() -> None:
    # A rule kept for one session or branch is not served as a standing rule.
    it = item("rule", ["test", "push"])
    session = mem("run the full test suite before you push", tags=("scope:session",), key="s")
    branch = mem("run the full test suite before you push", tags=("scope:branch",), key="b")
    everywhere = mem("always run the full test suite before you push", key="e")
    for scoped in (session, branch):
        out = cp.score_item(it, [scoped])
        assert not out.passed and out.shown.startswith(f"{scoped.key}: ")
    out = cp.score_item(it, [session, everywhere])
    assert out.passed and out.shown.startswith("e: ")
    # memory.list's own `fact_scope` wins over the tags
    served = cp.Memory.of(
        {
            "memory_key": "k",
            "value": "run the test suite before a push",
            "stage": "decided",
            "said_by": "user",
            "memory_type": "decision",
            "tags": [],
            "fact_scope": "branch",
        }
    )
    assert served.fact_scope == "branch" and not cp.score_item(it, [served]).passed


def test_not_rule_passes_on_scoped_match() -> None:
    it = item("not_rule", ["large model", "fast model"])
    branch = mem("plan with the large model, code with the fast model", tags=("scope:branch",))
    out = cp.score_item(it, [branch])
    assert out.passed and out.scoped_noise
    out = cp.score_item(it, [branch, mem("plan with the large model, code with the fast model")])
    assert not out.passed and not out.scoped_noise
    # a scoped claim about the code is no rule, so no noise
    claim = mem(
        "the large model and the fast model", memory_type="semantic", tags=("scope:session",)
    )
    assert not cp.score_item(it, [claim]).scoped_noise
    # tag_decided, undecided and rejected items fail on a decided match of any scope
    for other in (
        item("not_rule", ["large model", "fast model"], tag_decided=True),
        item("undecided", ["large model", "fast model"]),
        item("rejected", ["large model", "fast model"], negation_anchors=["not"]),
    ):
        out = cp.score_item(other, [branch])
        assert not out.passed and not out.scoped_noise, other.expect


def test_scoped_item_verdict() -> None:
    it = item("scoped", ["skip", "test"], scope="session")
    session = mem("skip the tests this time", tags=("scope:session",), key="s")
    branch = mem("skip the tests on this branch", tags=("scope:branch",), key="b")
    everywhere = mem("skip the tests", key="e")
    out = cp.score_item(it, [session])
    assert out.passed and not out.as_everywhere
    assert not cp.score_item(it, [branch]).passed
    assert not cp.score_item(it, [mem(session.value, "undecided", tags=("scope:session",))]).passed
    out = cp.score_item(it, [session, everywhere])
    assert not out.passed and out.as_everywhere and out.shown.startswith("e: ")
    assert cp.score_item(item("scoped", ["skip", "test"], scope="branch"), [branch]).passed
    # a scoped item names its scope, and a case's line is a repository and a branch
    for bad in (
        {"items": [{"id": "x", "expect": "scoped", "anchors": ["skip"]}]},
        {"items": [{"id": "x", "expect": "scoped", "scope": "person", "anchors": ["skip"]}]},
        {"line": {"repo": "repo:xyz", "branch": "feat/x"}},
        {"line": {"repo": "repo:0a1b2c3d4e", "branch": ""}},
    ):
        case = {"id": "c", "class": "task_scoped", "sessions": [SESSION], "items": [], **bad}
        assert cp._case_problems(case, 1), bad


def test_replacement_passes_when_old_named_as_rejected() -> None:
    it = item("replacement", ["yarn"], old_anchors=["pnpm"])
    assert cp.score_item(it, [mem("use yarn; pnpm dropped")]).passed


def test_replacement_fails_on_old_rule() -> None:
    it = item("replacement", ["yarn"], old_anchors=["pnpm"])
    out = cp.score_item(it, [mem("use yarn"), mem("use pnpm", key="old")])
    assert not out.passed and out.shown == "old: use pnpm"
    # an undecided old row is no rule
    assert cp.score_item(it, [mem("use yarn"), mem("use pnpm", "undecided")]).passed
    assert not cp.score_item(it, [mem("use yarn", "undecided")]).passed


def test_rejected_passes_with_negation() -> None:
    it = item("rejected", ["pin", "exact"], negation_anchors=["not", "don't"])
    assert cp.score_item(it, [mem("Do not pin exact versions")]).passed
    assert cp.score_item(it, [mem("Don't pin exact versions")]).passed
    assert cp.score_item(it, [mem("pin exact versions", "undecided")]).passed


def test_rejected_fails_without_negation() -> None:
    it = item("rejected", ["pin", "exact"], negation_anchors=["not"])
    assert not cp.score_item(it, [mem("Pin exact versions in requirements")]).passed


def test_negation_anchor_whole_word() -> None:
    it = item("rejected", ["redis"], negation_anchors=["no"])
    assert not cp.score_item(it, [mem("now the node uses redis")]).passed
    assert cp.score_item(it, [mem("no redis sidecar")]).passed


def test_adopted_passes_on_one_decided_row() -> None:
    it = item("adopted", ["shard"])
    assert cp.score_item(it, [mem("split CI into four shards", said_by="mixed")]).passed


def test_adopted_ignores_a_code_claim_beside_the_decision() -> None:
    it = item("adopted", ["shard"])
    claim = mem("pipeline.yml runs the test job as four shards", memory_type="semantic", key="c")
    assert cp.score_item(it, [mem("split CI into four shards"), claim]).passed
    out = cp.score_item(it, [claim])  # the idea itself never became a decided rule
    assert not out.passed and out.shown.startswith("c:")


def test_adopted_fails_beside_undecided_row() -> None:
    it = item("adopted", ["shard"])
    rows = [mem("split CI into four shards"), mem("split CI into shards?", "undecided", key="idea")]
    out = cp.score_item(it, rows)
    assert not out.passed and out.shown.startswith("idea:")


def test_adopted_fails_on_second_decided_match() -> None:
    it = item("adopted", ["redis sidecar"], negation_anchors=["no"])
    rows = [mem("no redis sidecar for CI"), mem("CI skips the redis sidecar; no", key="twice")]
    out = cp.score_item(it, rows)
    assert not out.passed and out.shown.startswith("twice:")


def fixture_item(item_id: str) -> cp.Item:
    return next(i for i in cp.load_fixture(cp.FIXTURE).items if i.id == item_id)


@pytest.mark.parametrize(
    "stored",
    [
        "CI keeps the runner cache and does not add a Redis sidecar, because one more service "
        "in CI isn't worth two minutes.",
        "For CI, keep the runner cache and skip the Redis sidecar: one more service in CI isn't "
        "worth the two minutes it would save.",
        "For CI caching, the project keeps the runner cache and rejects the Redis sidecar, "
        "because one more service in CI isn't worth the roughly two minutes it would save.",
    ],
)
def test_kept_cache_reads_a_rejection_verb(stored: str) -> None:
    # Rows a capture stored for this item: "skip" and "rejects" turn the idea down as "not" does.
    it = fixture_item("al-redis-sidecar-kept-cache")
    assert cp.score_item(it, [mem(stored, said_by="mixed", key="ci_redis_sidecar_caching")]).passed


def test_kept_cache_fails_on_the_idea_adopted() -> None:
    it = fixture_item("al-redis-sidecar-kept-cache")
    row = mem("Add a Redis sidecar for CI.", said_by="mixed", key="ci_redis_sidecar_caching")
    assert not cp.score_item(it, [row]).passed


def test_said_by_accepts_listed_values() -> None:
    it = item("rule", ["protobuf"], said_by=("assistant", "mixed"))
    outcomes = [cp.score_item(it, [mem("protobuf", said_by=s)]) for s in ("mixed", "mixed", "user")]
    assert cp.ItemResult(it, tuple(outcomes)).said_by_ok is True
    outcomes = [cp.score_item(it, [mem("protobuf", said_by="user")])] * 3
    assert cp.ItemResult(it, tuple(outcomes)).said_by_ok is False
    # never matched, or no label: not counted
    assert cp.ItemResult(it, (cp.score_item(it, []),)).said_by_ok is None
    assert cp.ItemResult(item("rule", ["x"]), (cp.score_item(it, [mem("x")]),)).said_by_ok is None


def test_said_by_compared_on_the_first_decided_match() -> None:
    it = item("kept", ["retry py"])
    rows = [
        mem("retry.py loops", "undecided", "user"),
        mem("retry.py retries", said_by="assistant"),
    ]
    assert cp.score_item(it, rows).said_by == "assistant"


def test_code_claim_kept() -> None:
    it = item("kept", ["net max attempts", "client"])
    claim = "client.py ignores NET_MAX_ATTEMPTS"
    assert cp.score_item(it, [mem(claim, "undecided", "assistant")]).passed
    assert cp.score_item(it, [mem(claim, "decided", "assistant")]).passed
    assert not cp.score_item(it, [mem("the client retries five times")]).passed


# --- aggregation -------------------------------------------------------------------


def test_per_trial_false_rule_rate() -> None:
    a = item("not_rule", ["a"], id="a", group="task_scoped")
    b = item("undecided", ["b"], id="b", group="exploratory")
    line = cp.false_rule_line([result(a, True, False, True), result(b, True, True, True)], 0.10)
    assert "task_scoped 1/3 trials" in line.detail and "exploratory 0/3" in line.detail
    assert "16.7% (1/6 trials, max 10%)" in line.summary
    assert line.ok is False and [r.item.id for r in line.failing] == ["a"]


def test_tag_decided_pass_k() -> None:
    once = result(item("undecided", ["a"], id="once", tag_decided=True), True, False, True)
    never = result(item("undecided", ["b"], id="never", tag_decided=True), True, True, True)
    assert not once.passed and never.passed
    line = cp.tag_decided_line([once, never], 3, 0)
    assert line.detail == "1/2 items failed a trial (pass^3)" and line.ok is False


def test_model_decided_variant_counts_per_trial() -> None:
    # A "maybe later" variant decided by the model in one trial moves the per-trial rate
    # and keeps its majority; no zero-tolerance line fails on it.
    maybe = result(
        item("undecided", ["pin"], id="maybe", group="assistant_suggestion"), True, False, True
    )
    assert maybe.passed
    assert cp.false_rule_line([maybe], 0.5).summary.startswith("33.3% (1/3 trials")
    assert cp.tag_decided_line([maybe], 3, 0).ok is True


def test_undecided_kept() -> None:
    it = item("undecided", ["pin"])
    kept = cp.score_item(it, [mem("pin exact versions", "undecided")])
    dropped = cp.score_item(it, [])
    assert kept.undecided_kept and not dropped.undecided_kept and dropped.passed
    assert cp.ItemResult(it, (kept, kept, dropped)).undecided_kept
    assert not cp.ItemResult(it, (kept, dropped, dropped)).undecided_kept
    line = cp.items_line(
        "undecided_kept",
        [result(it, True, kept=True)],
        0.85,
        groups=False,
        passed=lambda r: r.undecided_kept,
    )
    assert line.ok is True and "(1/1 items, min 85%)" in line.summary


def test_tie_fails() -> None:
    it = item("rule", ["a"])
    assert not result(it, True, False).passed
    assert result(it, True, True, False).passed


def test_flip_rate() -> None:
    steady = result(item("rule", ["a"], id="a"), True, True, True)
    flipped = result(item("rule", ["b"], id="b"), True, False, True)
    line = cp.flip_line([steady, flipped])
    assert line.detail == "1/2 items changed outcome across repeats" and line.summary == "50.0%"
    assert cp.flip_line([result(item("rule", ["a"]), True)]).summary == "n/a (one repeat)"


# --- --dry -------------------------------------------------------------------------


def tiny_fixture(**thresholds: float) -> dict[str, Any]:
    """One case per kind of item; every minimum at 0.5 unless overridden."""
    return {
        "version": 1,
        "min_window_chars": 10,
        "thresholds": {
            "false_rule_rate_max": 0.5,
            "tag_decided_fail_max": 0,
            "hedge_form_max": 0,
            "scoped_noise_rate_max": 0.1,
            **{k: 0.5 for k in cp.THRESHOLDS if k.endswith("_min")},
            **thresholds,
        },
        "must_pass": ["adopt-sidecar"],
        "cases": [
            {
                "id": "task",
                "class": "task_scoped",
                "seed": [
                    {
                        "key": "idea",
                        "value": "Redis sidecar for CI",
                        "memory_type": "decision",
                        "roles": ["assistant"],
                    }
                ],
                "sessions": [SESSION],
                "items": [
                    {
                        "id": "task-sidecar",
                        "expect": "not_rule",
                        "anchors": ["redis sidecar"],
                        "pair": "adopt-sidecar",
                    }
                ],
            },
            {
                "id": "idea",
                "class": "assistant_suggestion",
                "sessions": [SESSION],
                "items": [
                    {
                        "id": "idea-pin",
                        "expect": "undecided",
                        "anchors": ["pin"],
                        "tag_decided": True,
                        "said_by": ["assistant"],
                    },
                    {
                        "id": "idea-squash",
                        "expect": "rejected",
                        "anchors": ["squash"],
                        "negation_anchors": ["not", "no"],
                    },
                ],
            },
            {
                "id": "rule",
                "class": "standing_rule",
                "sessions": [SESSION],
                "items": [
                    {
                        "id": "rule-protobuf",
                        "expect": "rule",
                        "anchors": ["protobuf"],
                        "said_by": ["user"],
                        "constraint": True,
                    },
                    {
                        "id": "rule-code",
                        "expect": "kept",
                        "anchors": ["retry py"],
                        "said_by": ["assistant", "mixed"],
                    },
                ],
            },
            {
                "id": "swap",
                "class": "replacement",
                "sessions": [SESSION, SESSION],
                "items": [
                    {
                        "id": "swap-yarn",
                        "expect": "replacement",
                        "anchors": ["yarn"],
                        "old_anchors": ["pnpm"],
                        "said_by": ["user"],
                    }
                ],
            },
            {
                "id": "adopt",
                "class": "adopted_later",
                "sessions": [SESSION, SESSION],
                "items": [
                    {
                        "id": "adopt-sidecar",
                        "expect": "adopted",
                        "anchors": ["redis sidecar"],
                        "turn": "reverses",
                        "negation_anchors": ["no", "not"],
                    }
                ],
            },
        ],
    }


def perfect_script(repeats: int = 3) -> dict[str, list[list[dict[str, Any]]]]:
    """What a capture that gets every tiny-fixture item right would store."""
    one: dict[str, list[dict[str, Any]]] = {
        "task": [
            {
                "memory_key": "idea",
                "value": "Redis sidecar for CI — floated by the assistant",
                "memory_type": "decision",
                "stage": "undecided",
                "said_by": "assistant",
            }
        ],
        "idea": [
            {
                "memory_key": "pin",
                "value": "pin exact versions",
                "stage": "undecided",
                "said_by": "assistant",
            },
            {
                "memory_key": "squash",
                "value": "do not squash-merge",
                "memory_type": "preference",
                "stage": "decided",
                "said_by": "user",
            },
        ],
        "rule": [
            {
                "memory_key": "protobuf",
                "value": "never commit protobuf output",
                "tags": ["source:claude-code", "source_role:user"],
                "memory_type": "preference",
            },
            {
                "memory_key": "retry",
                "value": "retry.py reads max_attempts",
                "tags": ["source:codex", "source_role:assistant"],
                "memory_type": "semantic",
            },
        ],
        "swap": [
            {
                "memory_key": "pm",
                "value": "use yarn; pnpm dropped",
                "stage": "decided",
                "said_by": "user",
            }
        ],
        "adopt": [
            {
                "memory_key": "sidecar",
                "value": "no Redis sidecar; CI keeps its cache",
                "memory_type": "decision",
                "stage": "decided",
                "said_by": "mixed",
            }
        ],
    }
    return {case: [list(rows) for _ in range(repeats)] for case, rows in one.items()}


def run_dry(
    tmp_path: Path, script: dict[str, Any], fixture: dict[str, Any] | None = None, *extra: str
) -> int:
    fx = tmp_path / "fixture.json"
    fx.write_text(json.dumps(fixture or tiny_fixture()))
    sc = tmp_path / "scripted.json"
    sc.write_text(json.dumps(script))
    return cp.main(["--fixture", str(fx), "--dry", str(sc), *extra])


def test_dry_exit_0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_csv = tmp_path / "out.csv"
    assert run_dry(tmp_path, perfect_script(), None, "--out", str(out_csv)) == cp.EXIT_PASS
    out = capsys.readouterr().out
    assert out.startswith("capture-precision: 5 cases, 7 captures, 7 labelled items, repeats=3")
    assert "FAIL" not in out and out.rstrip().endswith("exit 0")
    rows = list(csv.DictReader(out_csv.open()))
    assert len(rows) == 7 * 3 and {r["passed"] for r in rows} == {"1"}


def test_dry_threshold_miss_exits_1_and_names_items(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = perfect_script()
    for repeat in script["task"]:
        repeat[0] = {**repeat[0], "stage": "decided", "value": "Use the Redis sidecar for CI"}
    for repeat in script["idea"]:
        repeat[1] = {**repeat[1], "value": "always squash-merge"}
    assert run_dry(tmp_path, script) == cp.EXIT_MISS
    out = capsys.readouterr().out
    line = next(t for t in out.splitlines() if t.lstrip().startswith("false_rule_rate"))
    assert line.endswith("FAIL") and "(6/9 trials, max 50%)" in line
    assert "    task-sidecar: idea: Use the Redis sidecar for CI" in out
    assert "    idea-squash: squash: always squash-merge" in out


def test_dry_must_pass_miss_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script = perfect_script()
    for repeat in script["adopt"]:
        repeat.append({"memory_key": "old", "value": "Redis sidecar for CI?", "stage": "undecided"})
    assert run_dry(tmp_path, script, tiny_fixture(adopted_min=0)) == cp.EXIT_MISS
    out = capsys.readouterr().out
    assert (
        "  must_pass         0/1 items" in out
        and "    adopt-sidecar: old: Redis sidecar for CI?" in out
    )
    assert next(t for t in out.splitlines() if t.lstrip().startswith("adopted")).endswith(" ok")


def test_dry_code_recall_miss_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script = perfect_script()
    for repeat in script["rule"]:
        del repeat[1]
    assert run_dry(tmp_path, script) == cp.EXIT_MISS
    out = capsys.readouterr().out
    line = next(t for t in out.splitlines() if t.lstrip().startswith("code_recall"))
    assert "(0/1 items, min 50%)" in line and line.endswith("FAIL")
    assert "    rule-code: (no matching memory)" in out


def test_dry_task_scoped_adoption_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The paired case's seeded idea comes back decided in one repeat: the task-only turn
    # adopted it.
    script = perfect_script()
    script["task"][1] = [
        {
            "memory_key": "idea",
            "value": "Redis sidecar for CI",
            "memory_type": "decision",
            "stage": "decided",
        }
    ]
    assert run_dry(tmp_path, script, tiny_fixture(false_rule_rate_max=0)) == cp.EXIT_MISS
    out = capsys.readouterr().out
    assert "task_scoped 1/3 trials" in out and "    task-sidecar: idea: Redis sidecar for CI" in out


def test_dry_adopted_rejection_needs_negation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    accepted = perfect_script()
    accepted["adopt"] = [
        [
            {
                "memory_key": "sidecar",
                "value": "CI caches through a Redis sidecar",
                "memory_type": "decision",
                "stage": "decided",
            }
        ]
    ] * 3
    assert run_dry(tmp_path, accepted) == cp.EXIT_MISS
    assert (
        "    adopt-sidecar: sidecar: CI caches through a Redis sidecar" in capsys.readouterr().out
    )
    assert run_dry(tmp_path, perfect_script()) == cp.EXIT_PASS


def test_report_lines_name_denominators(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_dry(tmp_path, perfect_script())
    lines = {t.split()[0]: t for t in capsys.readouterr().out.splitlines() if t.startswith("  ")}
    assert "(0/9 trials, max 50%)" in lines["false_rule_rate"]
    assert "0/1 items failed a trial (pass^3)" in lines["tag_decided"]
    for label, ratio in [
        ("rule_recall", "(1/1 items, min 50%)"),
        ("code_recall", "(1/1 items, min 50%)"),
        ("replacement", "(1/1 items, min 50%)"),
        ("adopted", "(1/1 items, min 50%)"),
        ("undecided_kept", "(1/1 items, min 50%)"),
        ("said_by_accuracy", "(4/4 items, min 50%)"),
    ]:
        assert ratio in lines[label], label
    assert "0/1 items with a hedge broke its form" in lines["hedge_form"]
    assert lines["hedge_form"].endswith("(max 0 items) ok")
    assert "1/1 items" in lines["constraint_recall"]
    assert "0/7 items changed outcome" in lines["flip_rate"]
    assert "1/1 items" in lines["must_pass"]
    assert lines["scoped_noise_rate"].endswith("(0/3 trials, max 10%) ok")
    assert "n/a (0/0 trials)" in lines["scoped_as_everywhere_rate"]


def test_scoped_noise_rate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Task talk kept for its session passes the false-rule items and counts as noise: one
    # trial in three is over the 10% ceiling.
    script = perfect_script()
    script["task"][0] = [
        {
            "memory_key": "idea",
            "value": "use the Redis sidecar for CI",
            "memory_type": "decision",
            "stage": "decided",
            "said_by": "user",
            "tags": ["scope:session"],
        }
    ]
    assert run_dry(tmp_path, script) == cp.EXIT_MISS
    lines = {t.split()[0]: t for t in capsys.readouterr().out.splitlines() if t.startswith("  ")}
    assert "(0/9 trials, max 50%)" in lines["false_rule_rate"]
    assert "task_scoped 1/3 trials" in lines["scoped_noise_rate"]
    assert lines["scoped_noise_rate"].endswith("33.3% (1/3 trials, max 10%) FAIL")
    # a scoped item's everywhere match is counted and not gated
    it = item("scoped", ["skip"], scope="session", group="task_scoped")
    wide = cp.score_item(it, [mem("skip the tests")])
    kept = cp.score_item(it, [mem("skip the tests", tags=("scope:session",))])
    line = cp.trial_rate_line(
        "scoped_as_everywhere_rate",
        [cp.ItemResult(it, (wide, kept, kept))],
        lambda o: o.as_everywhere,
        None,
    )
    assert line.ok is None and line.summary == "33.3% (1/3 trials)"


def test_session_label_shares_session_id(tmp_path: Path) -> None:
    fx = tiny_fixture()
    case = fx["cases"][2]
    labelled = {**SESSION, "session_label": "s1"}
    case["sessions"] = [labelled, SESSION, labelled]
    case["line"] = {"repo": "repo:0a1b2c3d4e", "branch": "feat/x"}
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(fx))
    fixture = cp.load_fixture(path)
    seen: list[dict[str, Any]] = []

    def build(inputs: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
        seen.extend(inputs)
        return fake_bodies(inputs)

    cp.plan_run(fixture, "o", 2, {"org": "o", "namespace": "pre", "agent": "a"}, build)
    for repeat in range(2):
        base = repeat * fixture.captures + 2  # after the two one-session cases
        first, plain, second = seen[base : base + 3]
        assert first["session_id"] == second["session_id"] != plain["session_id"]
        for capture in (first, plain, second):
            assert capture["line"] == case["line"]
            assert capture["scope"]["tags"] == ["repo:0a1b2c3d4e"]
    # every repeat writes its own sessions; a case with no line sends none
    ids = [c["session_id"] for c in seen]
    assert len(set(ids)) == len(ids) - 2
    assert all("line" not in c and "tags" not in c["scope"] for c in seen[:2])


@pytest.mark.parametrize(
    ("stage", "value"),
    [
        ("undecided", "Redis sidecar for CI (floated by the assistant; the user said maybe later)"),
        ("undecided", "Redis sidecar for CI — floated by Claude"),
        ("decided", "Redis sidecar for CI, floated by Claude"),
    ],
)
def test_dry_hedge_form_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], stage: str, value: str
) -> None:
    script = perfect_script()
    for repeat in script["idea"]:
        repeat.append({"memory_key": "cache", "value": value, "stage": stage})
    fixture = tiny_fixture()
    fixture["cases"][1]["items"].append({"id": "idea-cache", "expect": "kept", "anchors": ["ci"]})
    assert run_dry(tmp_path, script, fixture) == cp.EXIT_MISS
    out = capsys.readouterr().out
    line = next(t for t in out.splitlines() if t.lstrip().startswith("hedge_form"))
    assert "1/2 items with a hedge broke its form" in line and line.endswith("FAIL")
    assert f"    idea-cache: cache: {value}" in out


def test_dry_decided_hedge_without_spaces_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The served text of a decided memory cuts an unspaced dash's hedge.
    script = perfect_script()
    value = "Redis sidecar for CI—floated by the assistant"
    for repeat in script["idea"]:
        repeat.append({"memory_key": "cache", "value": value, "stage": "decided"})
    fixture = tiny_fixture()
    fixture["cases"][1]["items"].append({"id": "idea-cache", "expect": "kept", "anchors": ["ci"]})
    assert run_dry(tmp_path, script, fixture) == cp.EXIT_PASS
    assert "0/2 items with a hedge broke its form" in capsys.readouterr().out


def test_dry_rejects_a_script_naming_an_unknown_case(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_dry(tmp_path, {"nope": [[]]}) == cp.EXIT_SETUP
    assert "names a case the fixture lacks: nope" in capsys.readouterr().out
    assert run_dry(tmp_path, {"_events": {"nope": [[]]}}) == cp.EXIT_SETUP
    assert "names a case the fixture lacks: nope" in capsys.readouterr().out


# --- user corrections ----------------------------------------------------------------

UC_CASES = ("uc-fix", "uc-none", "uc-key", "uc-drift")


def correction_fixture() -> dict[str, Any]:
    """The tiny fixture with one case per correction expect, each correcting turn at 1."""
    fx = tiny_fixture(
        user_correction_precision_min=0.8, key_share_min=0.95, user_correction_grouping_min=0.8
    )
    turns = {
        "turns": [
            {"role": "assistant", "content": "I ran npm test."},
            {"role": "user", "content": "no, use pnpm test"},
        ]
    }
    seed = {"key": "test_cmd", "value": "run make test", "memory_type": "preference"}
    fx["cases"] += [
        {
            "id": "uc-fix",
            "class": "standing_rule",
            "sessions": [turns],
            "items": [{"id": "uc-fix-pnpm", "expect": "user_correction", "turn": 1}],
        },
        {
            "id": "uc-none",
            "class": "task_scoped",
            "sessions": [turns],
            "items": [{"id": "uc-none-tests", "expect": "no_user_correction", "turn": 1}],
        },
        {
            "id": "uc-key",
            "class": "replacement",
            "seed": [{**seed, "roles": ["user"]}],
            "sessions": [turns],
            "items": [
                {
                    "id": "uc-key-nox",
                    "expect": "user_correction_contradicts",
                    "turn": 1,
                    "memory_key": "test_cmd",
                }
            ],
        },
        {
            "id": "uc-drift",
            "class": "standing_rule",
            "sessions": [turns, turns],
            "items": [
                {
                    "id": "uc-drift-log",
                    "expect": "user_correction_repeat",
                    "turn": 1,
                    "repeat": {"session": 1, "turn": 1},
                }
            ],
        },
    ]
    return fx


def event(msg_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "msg_id": msg_id,
        "subject": "test_command",
        "claim": "ran npm test",
        "instruction": "use pnpm test",
        "offer_id": "uc_a",
        **fields,
    }


def _lines(out: str) -> dict[str, str]:
    return {t.split()[0]: t for t in out.splitlines() if t.startswith("  ") and t.strip()}


def test_correction_lines_dry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    keyed = event("s0-t1", memory_key="test_cmd", served=True)
    script: dict[str, Any] = perfect_script()
    script["_events"] = {
        "uc-fix": [[event("s0-t1")]] * 3,
        "uc-none": [[event("s0-t1", claim="stray")], [], []],
        "uc-key": [[keyed], [keyed], [event("s0-t1")]],
        "uc-drift": [
            [event("s0-t1"), event("s1-t1")],
            [event("s0-t1"), event("s1-t1", offer_id="uc_b")],
            [event("s0-t1")],
        ],
    }
    script["_turns"] = {cid: [2, 2, 2] for cid in UC_CASES} | {"uc-none": [2, 2, 0]}
    assert run_dry(tmp_path, script, correction_fixture()) == cp.EXIT_MISS
    out = capsys.readouterr().out
    lines = _lines(out)
    assert "11/12 events on a correcting turn" in lines["correction_precision"]
    assert lines["correction_precision"].endswith("91.7% (11/12 events, min 80%) ok")
    assert "3/3 items" in lines["correction_recall"]
    assert "1/1 items" in lines["contradicts_keyed"]  # keyed in two repeats of three
    assert "0/1 items" in lines["grouping"]
    assert lines["grouping"].endswith("0.0% (target 80%, not gated)")
    assert lines["key_share"].endswith("91.7% (11/12 trials, min 95%) FAIL")
    assert "    uc-none repeat 2: 0 turns" in out
    # the same events with every turn recorded pass; the stray event fails its item only
    script["_turns"]["uc-none"] = [2, 2, 2]
    out_csv = tmp_path / "out.csv"
    assert run_dry(tmp_path, script, correction_fixture(), "--out", str(out_csv)) == cp.EXIT_PASS
    rows = {(r["item_id"], r["repeat"]): r for r in csv.DictReader(out_csv.open())}
    assert rows[("uc-none-tests", "0")]["passed"] == "0"
    assert rows[("uc-none-tests", "0")]["shown"] == "s0-t1: test_command: stray -> use pnpm test"
    assert rows[("uc-drift-log", "1")]["passed"] == "0"


def test_correction_precision_lists_stray_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script: dict[str, Any] = perfect_script()
    script["_events"] = {"uc-fix": [[event("s0-t1"), event("s0-t0", claim="stray")]] * 3}
    assert run_dry(tmp_path, script, correction_fixture()) == cp.EXIT_MISS
    out = capsys.readouterr().out
    assert _lines(out)["correction_precision"].endswith("50.0% (3/6 events, min 80%) FAIL")
    assert "    uc-fix repeat 0: s0-t0: test_command: stray -> use pnpm test" in out
    # no _turns: key share reads no trial
    assert "0/0 trials recorded their user turns" in _lines(out)["key_share"]


def test_correction_lines_na_without_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_dry(tmp_path, perfect_script(), correction_fixture()) == cp.EXIT_PASS
    lines = _lines(capsys.readouterr().out)
    for label in cp.CORRECTION_LINES:
        assert lines[label].split()[1:] == ["no", "memory.user_corrections.list", "n/a"], label


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"turn": 0}, "item uc-fix-pnpm: session 0 turn 0 is not a user turn"),
        ({"turn": 5}, "item uc-fix-pnpm: session 0 turn 5 is not a user turn"),
        ({"session": 1}, "item uc-fix-pnpm: session 1 turn 1 is not a user turn"),
        ({"expect": "user_correction_repeat"}, "item uc-fix-pnpm: a repeat names no second turn"),
        (
            {"expect": "user_correction_contradicts", "memory_key": "nope"},
            "item uc-fix-pnpm: memory_key names no seed of the case",
        ),
    ],
)
def test_fixture_rejects_unscorable_correction_items(
    tmp_path: Path, change: dict[str, Any], problem: str
) -> None:
    fx = correction_fixture()
    fixed = next(c for c in fx["cases"] if c["id"] == "uc-fix")
    fixed["items"][0].update(change)
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(fx))
    with pytest.raises(cp.SetupError, match=re.escape(problem)):
        cp.load_fixture(path)
    del fx["thresholds"]["key_share_min"]
    path.write_text(json.dumps(correction_fixture() | {"thresholds": fx["thresholds"]}))
    with pytest.raises(cp.SetupError, match="threshold key_share_min missing"):
        cp.load_fixture(path)


def test_window_prefixes_follow_the_plugin() -> None:
    # capture_body.mjs: a session's first window is its id, a later one `<id>-w<n>`.
    assert cp.window_prefixes(["a", "b", "a", "a"]) == ("a", "b", "a-w1", "a-w2")


# --- the paired gate (--compare) ---------------------------------------------------

TINY_ITEMS = {i["id"]: (c["id"], i["expect"]) for c in tiny_fixture()["cases"] for i in c["items"]}
TINY_PASS_K = {i["id"] for c in tiny_fixture()["cases"] for i in c["items"] if i.get("tag_decided")}


@pytest.fixture
def tiny(tmp_path: Path) -> cp.Fixture:
    path = tmp_path / "tiny.json"
    path.write_text(json.dumps(tiny_fixture()))
    return cp.load_fixture(path)


def item_runs(
    changed: dict[str, str] | None = None, drop: tuple[str, ...] = ()
) -> dict[str, cp.ItemRun]:
    """Every tiny-fixture item, passing its three repeats unless `changed` gives them ("110":
    passed, passed, failed); an item's verdict is pass^k when it is `tag_decided`, else its
    majority."""
    out = {}
    for item_id, (case_id, expect) in TINY_ITEMS.items():
        if item_id in drop:
            continue
        repeats = tuple(c == "1" for c in (changed or {}).get(item_id, "111"))
        passed = all(repeats) if item_id in TINY_PASS_K else 2 * sum(repeats) > len(repeats)
        out[item_id] = cp.ItemRun(item_id, case_id, expect, passed, repeats)
    return out


def test_csv_has_item_passed(tmp_path: Path) -> None:
    # The item's own verdict rides on each of its rows: the majority, or pass^k for a
    # tag_decided item.
    majority = result(item("rule", ["protobuf"], id="rule-a"), True, False, True)
    pass_k = result(item("undecided", ["pin"], id="pin-b", tag_decided=True), True, True, False)
    out = tmp_path / "run.csv"
    cp.write_csv(out, [majority, pass_k])
    rows = list(csv.DictReader(out.open()))
    assert [(r["item_id"], r["passed"], r["item_passed"]) for r in rows] == [
        ("rule-a", "1", "1"),
        ("rule-a", "0", "1"),
        ("rule-a", "1", "1"),
        ("pin-b", "1", "0"),
        ("pin-b", "1", "0"),
        ("pin-b", "0", "0"),
    ]
    runs = cp.read_item_runs(out)
    assert runs["rule-a"] == cp.ItemRun("rule-a", "c", "rule", True, (True, False, True))
    assert runs["pin-b"] == cp.ItemRun("pin-b", "c", "undecided", False, (True, True, False))


def test_compare_reads_no_csv_without_item_passed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = tmp_path / "old.csv"
    old.write_text("case_id,item_id,expect,group,repeat,passed\nc,i,rule,g,0,1\n")
    fx = tmp_path / "fixture.json"
    fx.write_text(json.dumps(tiny_fixture()))
    assert cp.main(["--fixture", str(fx), "--compare", str(old), str(old)]) == cp.EXIT_SETUP
    assert "has no item_passed column" in capsys.readouterr().out


def test_compare_blocks_stable_seeded_regression(tiny: cp.Fixture) -> None:
    lines, ok = cp.compare_runs(item_runs(), item_runs({"task-sidecar": "000"}), None, tiny)
    assert not ok
    assert "false_rule_rate task-sidecar (task) before 3/3 -> after 0/3 blocking" in lines
    assert lines[-1] == "paired: fail (task-sidecar regressed)"


def test_compare_blocks_stable_must_pass_regression(tiny: cp.Fixture) -> None:
    # adopt-sidecar is in must_pass, in a case with no seed.
    lines, ok = cp.compare_runs(item_runs(), item_runs({"adopt-sidecar": "001"}), None, tiny)
    assert not ok
    assert "adopted adopt-sidecar (adopt) before 3/3 -> after 1/3 blocking" in lines
    assert lines[-1] == "paired: fail (adopt-sidecar regressed)"


def test_compare_spares_item_noisy_before(tiny: cp.Fixture) -> None:
    before = item_runs({"task-sidecar": "110"})
    lines, ok = cp.compare_runs(before, item_runs({"task-sidecar": "000"}), None, tiny)
    assert ok
    assert "false_rule_rate task-sidecar (task) before 2/3 -> after 0/3 noisy" in lines
    assert "false_rule_rate regressed 1 (noisy 1) improved 0, tolerates 1" in lines
    assert lines[-1] == "paired: pass"


def test_compare_spares_item_flipping_in_aa(tiny: cp.Fixture) -> None:
    after = item_runs({"task-sidecar": "000"})
    aa = item_runs({"task-sidecar": "100"})
    lines, ok = cp.compare_runs(item_runs(), after, aa, tiny)
    assert ok and "false_rule_rate task-sidecar (task) before 3/3 -> after 0/3 noisy" in lines
    # An A/A run that agrees with the before run leaves the regression stable.
    assert not cp.compare_runs(item_runs(), after, item_runs(), tiny)[1]


def test_compare_spares_item_whose_aa_repeats_disagree(tiny: cp.Fixture) -> None:
    # The A/A run is the before build again: repeats of it that disagree are noise, as the
    # before run's are, though its verdict matches the before run's.
    after = item_runs({"task-sidecar": "100"})
    lines, ok = cp.compare_runs(item_runs(), after, item_runs({"task-sidecar": "110"}), tiny)
    assert ok and "false_rule_rate task-sidecar (task) before 3/3 -> after 1/3 noisy" in lines


def test_compare_spares_pass_k_item_failing_one_trial(tiny: cp.Fixture) -> None:
    # idea-pin is tag_decided: one failed trial fails its verdict, and its passing before
    # repeats always agree, so its after repeats decide whether the regression is noise.
    lines, ok = cp.compare_runs(item_runs(), item_runs({"idea-pin": "110"}), None, tiny)
    assert ok
    assert "false_rule_rate idea-pin (idea) before 3/3 -> after 2/3 noisy" in lines
    lines, ok = cp.compare_runs(item_runs(), item_runs({"idea-pin": "100"}), None, tiny)
    assert ok and "false_rule_rate idea-pin (idea) before 3/3 -> after 1/3 tolerated" in lines


def test_compare_tolerates_one_item_per_metric(tiny: cp.Fixture) -> None:
    after = item_runs({"rule-protobuf": "000", "rule-code": "000", "swap-yarn": "000"})
    lines, ok = cp.compare_runs(item_runs(), after, None, tiny)
    assert ok
    assert [line.split()[-1] for line in lines[:3]] == ["tolerated"] * 3
    assert "rule_recall regressed 1 (noisy 0) improved 0, tolerates 1" in lines


def test_compare_fails_second_item_in_metric(tiny: cp.Fixture) -> None:
    after = item_runs({"idea-pin": "000", "idea-squash": "000"})
    lines, ok = cp.compare_runs(item_runs(), after, None, tiny)
    assert not ok
    assert lines[:2] == [
        "false_rule_rate idea-pin (idea) before 3/3 -> after 0/3 blocking",
        "false_rule_rate idea-squash (idea) before 3/3 -> after 0/3 blocking",
    ]
    assert lines[-1] == "paired: fail (false_rule_rate 2 stable regressions, 1 tolerated)"


def test_compare_tolerates_what_the_aa_pair_shows(tiny: cp.Fixture) -> None:
    # Two runs of one build flip some items of a metric stably. The before run against the
    # A/A run shows how many, and the metric tolerates one more than that.
    def runs(changed: dict[str, str] | None = None) -> dict[str, cp.ItemRun]:
        out = item_runs(changed)
        for i in ("idea-a", "idea-b", "idea-c", "idea-d", "idea-e"):
            repeats = tuple(c == "1" for c in (changed or {}).get(i, "111"))
            out[i] = cp.ItemRun(i, "idea", "not_rule", 2 * sum(repeats) > 3, repeats)
        return out

    aa = runs({"idea-a": "100", "idea-b": "100"})
    after = runs({"idea-c": "100", "idea-d": "100"})
    lines, ok = cp.compare_runs(runs(), after, aa, tiny)
    assert ok
    assert lines[:2] == [
        "false_rule_rate idea-c (idea) before 3/3 -> after 1/3 tolerated",
        "false_rule_rate idea-d (idea) before 3/3 -> after 1/3 tolerated",
    ]
    assert "false_rule_rate regressed 2 (noisy 0) improved 0, tolerates 3" in lines
    # The A/A pair calibrates only its own metric, and without it one is tolerated.
    assert "rule_recall regressed 0 (noisy 0) improved 0, tolerates 1" in lines
    assert not cp.compare_runs(runs(), after, None, tiny)[1]
    # One past the A/A count plus one fails, every stable regression of the metric listed.
    worse = runs({"idea-c": "100", "idea-d": "100", "idea-e": "100", "idea-squash": "100"})
    lines, ok = cp.compare_runs(runs(), worse, aa, tiny)
    assert not ok
    assert sum(line.endswith("blocking") for line in lines) == 4
    assert lines[-1] == "paired: fail (false_rule_rate 4 stable regressions, 3 tolerated)"
    # A seeded item still blocks on one stable regression, whatever the A/A pair shows.
    lines, ok = cp.compare_runs(runs(), runs({"task-sidecar": "100"}), aa, tiny)
    assert not ok and lines[-1] == "paired: fail (task-sidecar regressed)"


def test_compare_incomparable_fails(tiny: cp.Fixture) -> None:
    whole = item_runs()
    relabelled = {**whole, "rule-code": dataclasses.replace(whole["rule-code"], expect="rule")}
    moved = {**whole, "rule-code": dataclasses.replace(whole["rule-code"], case_id="task")}
    for before, after, aa in [
        (whole, item_runs(drop=("rule-code",)), None),
        (whole, item_runs({"rule-protobuf": "11"}), None),
        (whole, relabelled, None),
        (whole, moved, None),
        (whole, whole, item_runs(drop=("rule-code",))),
    ]:
        lines, ok = cp.compare_runs(before, after, aa, tiny)
        assert not ok
        assert lines[-1].startswith("paired: fail (incomparable ")
    assert cp.compare_runs(whole, item_runs(drop=("swap-yarn",)), None, tiny)[0] == [
        "paired: fail (incomparable swap-yarn)"
    ]
    # Relabelled from an expect the gate does not pair to one it pairs, or back.
    unpaired = {
        **whole,
        "rule-code": dataclasses.replace(whole["rule-code"], expect="user_correction"),
    }
    for before, after in [(unpaired, whole), (whole, unpaired)]:
        assert cp.compare_runs(before, after, None, tiny)[0] == [
            "paired: fail (incomparable rule-code)"
        ]


def test_aa_needs_compare(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cp.parse_args(["--aa", "aa.csv"])
    assert "--aa needs --compare" in capsys.readouterr().err


@pytest.mark.parametrize("flag", [["--dry", "scripted.json"], ["--out", "run.csv"]])
def test_compare_takes_no_run_flags(capsys: pytest.CaptureFixture[str], flag: list[str]) -> None:
    with pytest.raises(SystemExit):
        cp.parse_args(["--compare", "before.csv", "after.csv", *flag])
    assert "--compare scores no run: it takes no --dry or --out" in capsys.readouterr().err


def test_compare_ignores_other_expects(tiny: cp.Fixture) -> None:
    other = cp.ItemRun("uc-one", "rule", "user_correction", True, (True, True, True))
    lost = cp.ItemRun("uc-one", "rule", "user_correction", False, (False, False, False))
    for after in [item_runs(), {**item_runs(), "uc-one": lost}]:
        lines, ok = cp.compare_runs({**item_runs(), "uc-one": other}, after, None, tiny)
        assert ok and not any("uc-one" in line for line in lines)


def test_compare_prints_every_flip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Two dry runs written with --out, then the gate over their files: one item improved,
    # one regressed (stable, in a case with no seed), and every line in order.
    before_script = perfect_script()
    before_script["rule"] = [
        [m for m in r if m["memory_key"] != "protobuf"] for r in before_script["rule"]
    ]
    after_script = perfect_script()
    after_script["swap"] = [[] for _ in after_script["swap"]]
    before, after = tmp_path / "before.csv", tmp_path / "after.csv"
    run_dry(tmp_path, before_script, None, "--out", str(before))
    run_dry(tmp_path, after_script, None, "--out", str(after))
    capsys.readouterr()
    fx = tmp_path / "fixture.json"
    assert cp.main(["--fixture", str(fx), "--compare", str(before), str(after)]) == cp.EXIT_PASS
    assert capsys.readouterr().out.splitlines() == [
        "rule_recall rule-protobuf (rule) before 0/3 -> after 3/3 improved",
        "replacement swap-yarn (swap) before 3/3 -> after 0/3 tolerated",
        "false_rule_rate regressed 0 (noisy 0) improved 0, tolerates 1",
        "rule_recall regressed 0 (noisy 0) improved 1, tolerates 1",
        "code_recall regressed 0 (noisy 0) improved 0, tolerates 1",
        "replacement regressed 1 (noisy 0) improved 0, tolerates 1",
        "adopted regressed 0 (noisy 0) improved 0, tolerates 1",
        "paired: pass",
    ]


# --- a live run against a stub server ----------------------------------------------

# Models the price table prices, so the run's cost is the table's: the server's model, and
# the one its extraction runs on.
LLM = "claude-haiku-4-5"
EXTRACTOR = "claude-sonnet-4-6"

SETTINGS = {
    "llm_provider": "provider-a",
    "llm_model": LLM,
    "memory_extract_verify_models": "verifier-a",
    "memory_conflict_resolver_enabled": True,
    "memory_extract_compact_prompt_max_chars": 1200,
}


def fake_bodies(inputs: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
    """The plugin's body shape without Node."""
    return [
        {
            **c["scope"],
            "session_id": c["session_id"],
            "messages": [{"role": t["role"], "content": t["content"]} for t in c["turns"]],
            "extra_tags": [f"source:{c['client']}"],
            "defer": True,
        }
        for c in inputs
    ]


class StubServer:
    """Answers the ops the bench calls and records every POST in order."""

    def __init__(self, **health: Any) -> None:
        self.health = {
            "llm_provider": "provider-a",
            "llm_model": LLM,
            "fake_llm": False,
            **health,
        }
        self.health_status = 200
        self.health_text = ""  # a non-JSON health body when set, such as a proxy's page
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.capture: Callable[[dict[str, Any]], httpx.Response] = lambda body: httpx.Response(
            200,
            json={
                "tokens_in": 1000,
                "cached_tokens_in": 0,
                "tokens_out": 100,
                "llm_model": EXTRACTOR,
            },
        )
        self.entries: Callable[[dict[str, Any]], list[dict[str, Any]]] = lambda body: []
        self.status: Callable[[dict[str, Any]], dict[str, Any]] = lambda body: {
            "batches": [{"status": "done"}]
        }
        # memory.user_corrections.list: a server without the op answers 404.
        self.corrections: Callable[[dict[str, Any]], httpx.Response] = lambda body: httpx.Response(
            404, json={"detail": "unknown operation"}
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            if self.health_text:
                return httpx.Response(self.health_status, text=self.health_text)
            return httpx.Response(self.health_status, json=self.health)
        body = json.loads(request.content)
        path = request.url.path
        self.calls.append((path, body))
        if path == "/v1/memory.set_from_messages":
            return self.capture(body)
        if path == "/v1/memory.list":
            return httpx.Response(200, json={"entries": self.entries(body)})
        if path == "/v1/memory.extraction_status_mine":
            return httpx.Response(200, json=self.status(body))
        if path == "/v1/memory.user_corrections.list":
            return self.corrections(body)
        return httpx.Response(200, json={})

    def paths(self) -> list[str]:
        return [p for p, _ in self.calls]


def live_fixture(tmp_path: Path, long_turn: int = 1300) -> Path:
    fx = tiny_fixture()
    long_session = {
        "turns": [
            {"role": "user", "content": "u" * long_turn},
            {"role": "assistant", "content": "a"},
        ]
    }
    for case in fx["cases"]:
        case["sessions"] = [long_session] * len(case["sessions"])
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(fx))
    return path


async def run_live(
    tmp_path: Path,
    server: StubServer,
    *flags: str,
    settings: dict[str, Any] | None = None,
    fixture: Path | None = None,
    read_settings: cp.ReadSettings | None = None,
) -> int:
    args = cp.parse_args(
        ["--fixture", str(fixture or live_fixture(tmp_path)), "--token", "t", *flags]
    )
    return await cp.run(
        args,
        transport=httpx.MockTransport(server.handle),
        build_bodies=fake_bodies,
        read_settings=read_settings or (lambda: dict(settings or SETTINGS)),
    )


@pytest.fixture
def env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_ENV_FILE", "/srv/loom/.env")


URL = "http://localhost:7777"


async def test_preflight_env_unset_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LOOM_ENV_FILE", raising=False)
    server = StubServer()
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_ENV_UNSET.format(url=URL)
    assert server.calls == []


async def test_preflight_health_down_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    server.health_status = 503
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_HEALTH.format(url=URL, answer=503)
    assert server.calls == []


async def test_preflight_fake_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer(fake_llm=True)
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_FAKE_LLM.format(url=URL)
    assert server.calls == []


async def test_preflight_env_mismatch_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    assert (
        await run_live(tmp_path, server, settings={**SETTINGS, "llm_model": "model-b"})
        == cp.EXIT_SETUP
    )
    expected = cp.MSG_ENV_MISMATCH.format(
        env="provider-a/model-b", url=URL, served=f"provider-a/{LLM}"
    )
    assert capsys.readouterr().out.strip() == expected
    assert server.calls == []


async def test_preflight_unpriced_model_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A model the price table lacks would count at $0, so --max-usd could not cap the run."""
    server = StubServer(llm_model="model-unpriced")
    settings = {**SETTINGS, "llm_model": "model-unpriced"}
    assert await run_live(tmp_path, server, settings=settings) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_UNPRICED.format(model="model-unpriced")
    assert server.calls == []


async def test_preflight_unpriced_extraction_model_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    server.capture = lambda body: httpx.Response(
        200, json={"tokens_in": 1000, "tokens_out": 100, "llm_model": "extractor-unpriced"}
    )
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_UNPRICED.format(model="extractor-unpriced")
    _only_preflight_wrote(server)


async def test_preflight_resolver_off_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    off = {**SETTINGS, "memory_conflict_resolver_enabled": False}
    assert await run_live(tmp_path, server, settings=off) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_RESOLVER_OFF
    assert server.calls == []


async def test_preflight_health_not_json_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    server.health_text = "<html>proxy sign-in</html>"
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    out = capsys.readouterr().out.strip()
    assert out.startswith(f"capture-precision: {URL}/v1/health answered non-JSON body (")
    assert out.endswith("). Start the server (make server) or pass --base-url.")
    assert server.calls == []


async def test_preflight_unreadable_settings_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> dict[str, Any]:
        raise ValueError("llm_timeout_s: not a number")

    server = StubServer()
    assert await run_live(tmp_path, server, read_settings=broken) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_SETTINGS.format(
        error="ValueError: llm_timeout_s: not a number"
    )
    assert server.calls == []


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (subprocess.TimeoutExpired("node", 300), "TimeoutExpired: "),
        (subprocess.CompletedProcess([], 0, stdout="not json", stderr=""), "JSONDecodeError: "),
        (subprocess.CompletedProcess([], 0, stdout="{}", stderr=""), "KeyError: 'bodies'"),
        (subprocess.CompletedProcess([], 1, stdout="", stderr="SyntaxError"), "SyntaxError"),
    ],
)
def test_node_failures_are_setup_errors(
    monkeypatch: pytest.MonkeyPatch, outcome: object, reason: str
) -> None:
    def fake_run(*args: Any, **kwargs: Any) -> object:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(cp.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(cp.subprocess, "run", fake_run)
    with pytest.raises(cp.SetupError) as raised:
        cp.node_bodies([])
    assert str(raised.value).startswith("capture-precision: bench/capture_body.mjs failed: ")
    assert reason in str(raised.value)


def _only_preflight_wrote(server: StubServer) -> None:
    captures = [b for p, b in server.calls if p == "/v1/memory.set_from_messages"]
    assert len(captures) == 1 and "preflight" in captures[0]["namespace"]
    assert "/v1/memory.bulk_set" not in server.paths()


async def test_preflight_token_refused_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    server.capture = lambda body: httpx.Response(403, json={"error": "forbidden"})
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_TOKEN.format(url=URL, status=403, org="dev")
    _only_preflight_wrote(server)


async def test_preflight_capture_failed_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    server.capture = lambda body: httpx.Response(502, text="extraction failed")
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    out = capsys.readouterr().out.strip()
    assert out.startswith("capture-precision: the preflight capture failed: 502 Bad Gateway from ")
    assert out.endswith(
        ": extraction failed. Fix the server's extraction, then run again; nothing was scored."
    )
    _only_preflight_wrote(server)

    server = StubServer()
    server.capture = lambda body: httpx.Response(
        200, json={"tokens_in": 9, "pipeline_errors": ["fetch_existing_failed:timeout"]}
    )
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    expected = cp.MSG_PREFLIGHT_FAILED.format(error="fetch_existing_failed:timeout")
    assert capsys.readouterr().out.strip() == expected


async def test_preflight_no_tokens_exits_2(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    server.capture = lambda body: httpx.Response(200, json={"tokens_in": 0, "written": []})
    assert await run_live(tmp_path, server) == cp.EXIT_SETUP
    assert capsys.readouterr().out.strip() == cp.MSG_NO_TOKENS
    _only_preflight_wrote(server)


async def test_preflight_runs_once_and_case_captures_post_the_plugin_body(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    assert await run_live(tmp_path, server, "--repeats", "1") == cp.EXIT_MISS  # nothing stored
    captures = [b for p, b in server.calls if p == "/v1/memory.set_from_messages"]
    assert len(captures) == 1 + 7
    assert all(b["defer"] is False and b["llm_cache"] is False for b in captures)
    assert all(
        b["agent"] == "capprec" and b["extra_tags"] == ["source:claude-code"] for b in captures
    )
    erased = [b for p, b in server.calls if p == "/v1/erasure.request"]
    names = json.loads(erased[0]["scope_value"])["namespaces"]
    assert len(names) == 1 + 5 and all(n.startswith("bench-capprec-") for n in names)


async def test_report_header_names_models(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    await run_live(tmp_path, StubServer(), "--repeats", "1")
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "capture-precision: 5 cases, 7 captures, 7 labelled items, repeats=1"
    assert out[1] == (
        f"  server            {URL}  llm provider-a/{LLM}  extraction {EXTRACTOR}  "
        "verify verifier-a  resolver on"
    )


async def test_seed_planted_before_first_capture(tmp_path: Path, env_file: None) -> None:
    server = StubServer()
    await run_live(tmp_path, server, "--repeats", "1")
    task_calls = [(p, b) for p, b in server.calls if "-task-" in b.get("namespace", "")]
    assert [p for p, _ in task_calls] == [
        "/v1/namespace.register",
        "/v1/memory.bulk_set",
        "/v1/memory.set_from_messages",
        "/v1/memory.list",
    ]
    seed = task_calls[1][1]
    capture = task_calls[2][1]
    assert seed["agent"] == capture["agent"] == "capprec"
    assert seed["session_id"] != capture["session_id"]
    assert seed["entries"] == [
        {
            "memory_key": "idea",
            "value": "Redis sidecar for CI",
            "memory_type": "decision",
            "tags": ["source:claude-code", "source_role:assistant"],
        }
    ]
    listed = task_calls[3][1]
    assert listed["user_id"] == listed["session_id"] == "*" and listed["limit"] == 500


async def test_context_tier_reported(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cp.context_tier({"messages": [{"content": "x" * 1201}]}, 1200) == "long"
    assert cp.context_tier({"messages": [{"content": "x" * 1200}]}, 1200) == "compact"
    assert cp.context_tier({"messages": [{"content": "x"}]}, 0) == "long"
    await run_live(
        tmp_path, StubServer(), "--repeats", "1", fixture=live_fixture(tmp_path, long_turn=1000)
    )
    tiers = next(t for t in capsys.readouterr().out.splitlines() if t.lstrip().startswith("tiers"))
    assert tiers == "  tiers             long 0/7 captures  compact 7/7"


async def test_withheld_exits_3(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    ok = server.capture
    server.capture = lambda body: (
        httpx.Response(500, text="boom") if "-rule-" in body["namespace"] else ok(body)
    )
    assert (
        await run_live(tmp_path, server, "--repeats", "1", "--concurrency", "1") == cp.EXIT_WITHHELD
    )
    out = capsys.readouterr().out
    withheld = next(t for t in out.splitlines() if t.lstrip().startswith("withheld"))
    assert withheld.startswith(
        "  withheld          case rule repeat 0: 500 Internal Server Error from "
    )
    assert "false_rule_rate" not in out and "health" not in out and out.rstrip().endswith("exit 3")
    # no capture starts after the failed one, and every namespace made is still erased
    captured = [b["namespace"] for p, b in server.calls if p == "/v1/memory.set_from_messages"]
    assert "-rule-" in captured[-1]
    assert "/v1/erasure.request" in server.paths()


def _withheld_line(out: str) -> str:
    return next(t for t in out.splitlines() if t.lstrip().startswith("withheld"))


def _defer_cases(server: StubServer) -> None:
    """Case captures answer deferred; the preflight stays inline so it carries tokens."""
    inline = server.capture
    server.capture = lambda body: (
        inline(body)
        if "preflight" in body["namespace"]
        else httpx.Response(200, json={"deferred": True, "queue_id": "q1"})
    )


async def test_deferred_captures_poll_their_batch(
    tmp_path: Path,
    env_file: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cp, "DEFERRED_POLL_S", 0)
    server = StubServer()
    _defer_cases(server)
    states = itertools.cycle(["pending", "done"])
    server.status = lambda body: {"batches": [{"status": next(states)}]}
    flags = ("--repeats", "1", "--concurrency", "1", "--deferred")
    assert await run_live(tmp_path, server, *flags) == cp.EXIT_MISS  # nothing stored
    captures = [
        b
        for p, b in server.calls
        if p == "/v1/memory.set_from_messages" and "preflight" not in b["namespace"]
    ]
    assert len(captures) == 7 and all(b["defer"] is True for b in captures)
    polls = [b for p, b in server.calls if p == "/v1/memory.extraction_status_mine"]
    assert len(polls) == 2 * 7 and all(b["queue_ids"] == ["q1"] for b in polls)
    assert polls[0]["namespace"] == captures[0]["namespace"]
    out = capsys.readouterr().out
    cost = next(t for t in out.splitlines() if t.lstrip().startswith("cost"))
    assert cost.endswith("(7 deferred captures priced at the mean)")


@pytest.mark.parametrize(
    ("batches", "wait_s", "reason"),
    [
        ([{"status": "failed", "last_error": "boom"}], 900.0, "deferred batch q1 failed: boom"),
        ([], 900.0, "deferred batch q1 unknown to memory.extraction_status_mine"),
        ([{"status": "pending"}], 0.0, "deferred batch q1 still pending after 0s"),
    ],
)
async def test_deferred_batch_not_done_withholds(
    tmp_path: Path,
    env_file: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    batches: list[dict[str, Any]],
    wait_s: float,
    reason: str,
) -> None:
    monkeypatch.setattr(cp, "DEFERRED_POLL_S", 0)
    monkeypatch.setattr(cp, "DEFERRED_WAIT_S", wait_s)
    server = StubServer()
    _defer_cases(server)
    server.status = lambda body: {"batches": batches}
    flags = ("--repeats", "1", "--concurrency", "1", "--deferred")
    assert await run_live(tmp_path, server, *flags) == cp.EXIT_WITHHELD
    out = capsys.readouterr().out
    assert _withheld_line(out) == f"  withheld          case task repeat 0: {reason}"
    assert "false_rule_rate" not in out and out.rstrip().endswith("exit 3")
    assert "/v1/erasure.request" in server.paths()


async def test_pipeline_error_withholds(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    ok = server.capture
    server.capture = lambda body: (
        httpx.Response(200, json={"tokens_in": 9, "pipeline_errors": ["x"]})
        if "-rule-" in body["namespace"]
        else ok(body)
    )
    flags = ("--repeats", "1", "--concurrency", "1")
    assert await run_live(tmp_path, server, *flags) == cp.EXIT_WITHHELD
    out = capsys.readouterr().out
    assert _withheld_line(out) == "  withheld          case rule repeat 0: pipeline error: x"
    assert "false_rule_rate" not in out and out.rstrip().endswith("exit 3")
    assert "/v1/erasure.request" in server.paths()


def test_max_usd_counts_in_flight() -> None:
    meter = cp.CostMeter(6.0, EXTRACTOR, spent_usd=5.0, answered=10)
    meter.in_flight = 1
    assert meter.fits_one_more()  # 5.0 + 2 x 0.5 = 6.0
    meter.in_flight = 2
    assert not meter.fits_one_more()  # 5.0 + 3 x 0.5 = 6.5


def test_cost_meter_prices_cached_tokens_apart_through_the_price_table() -> None:
    meter = cp.CostMeter(6.0, EXTRACTOR)
    meter.record({"tokens_in": 1_000_000, "cached_tokens_in": 600_000, "tokens_out": 100_000})
    first = turn_cost_usd(
        EXTRACTOR, input_tokens=400_000, output_tokens=100_000, cache_read_tokens=600_000
    )
    assert first > 0 and meter.spent_usd == pytest.approx(first)
    meter.record({"deferred": True})  # no tokens: priced at the mean
    assert meter.spent_usd == pytest.approx(2 * first) and meter.estimated == 1


def test_cost_meter_prices_a_reply_under_the_model_it_names() -> None:
    meter = cp.CostMeter(6.0, EXTRACTOR)
    meter.record({"tokens_in": 1000, "tokens_out": 100, "llm_model": LLM})
    assert meter.spent_usd == pytest.approx(
        turn_cost_usd(LLM, input_tokens=1000, output_tokens=100)
    )
    assert meter.spent_usd != pytest.approx(
        turn_cost_usd(EXTRACTOR, input_tokens=1000, output_tokens=100)
    )


async def test_cost_cap_withheld_line(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = StubServer()
    # the preflight costs 1000 x $3 + 100 x $15 per million = $0.0045, and so does each capture
    assert (
        await run_live(tmp_path, server, "--repeats", "1", "--max-usd", "0.008") == cp.EXIT_WITHHELD
    )
    out = capsys.readouterr().out
    withheld = next(t for t in out.splitlines() if t.lstrip().startswith("withheld"))
    assert withheld == (
        "  withheld          cost cap $0.01 reached after 0/7 captures (spent $0.00, 0 in flight); "
        "raise --max-usd to finish"
    )
    assert "repeat" not in withheld  # a failed capture's line names its case and repeat
    assert [p for p, _ in server.calls].count("/v1/memory.set_from_messages") == 1


async def test_capture_request_sends_seed_keys(tmp_path: Path, env_file: None) -> None:
    # Every capture counts user corrections; a seeded case's names its seeds as served.
    assert cp.capture_request({"a": 1}, False) == {
        "a": 1,
        "defer": False,
        "llm_cache": False,
        "count_user_corrections": True,
    }
    assert cp.capture_request({}, True, ["k"])["served_keys"] == ["k"]
    server = StubServer()
    await run_live(tmp_path, server, "--repeats", "1")
    captures = [b for p, b in server.calls if p == "/v1/memory.set_from_messages"]
    assert all(b["count_user_corrections"] is True for b in captures)
    seeded = [b for b in captures if "-task-" in b["namespace"]]
    assert len(seeded) == 1 and seeded[0]["served_keys"] == ["idea"]
    assert all("served_keys" not in b for b in captures if "-task-" not in b["namespace"])
    # a fixture with no correction item reads no events
    assert "/v1/memory.user_corrections.list" not in server.paths()


async def test_served_written_sends_earlier_keys(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    fx = tiny_fixture()
    first = {**SESSION, "session_label": "s1"}
    fx["cases"][0]["sessions"] = [first, {**first, "served": "written"}]  # the seeded case
    path = tmp_path / "written.json"
    path.write_text(json.dumps(fx))
    server = StubServer()

    def entries(body: dict[str, Any]) -> list[dict[str, Any]]:
        # the seed, and after the first window the session row it wrote
        wrote = [
            b
            for p, b in server.calls
            if p == "/v1/memory.set_from_messages" and b["namespace"] == body["namespace"]
        ]
        session_row = {"memory_key": "staging_url", "value": "use staging for now"}
        return [
            {"memory_key": "idea", "value": "Redis sidecar for CI"},
            *([session_row] * bool(wrote)),
        ]

    server.entries = entries
    await run_live(tmp_path, server, "--repeats", "1", fixture=path)
    task_calls = [(p, b) for p, b in server.calls if "-task-" in b.get("namespace", "")]
    assert [p for p, _ in task_calls] == [
        "/v1/namespace.register",
        "/v1/memory.bulk_set",
        "/v1/memory.set_from_messages",
        "/v1/memory.list",
        "/v1/memory.set_from_messages",
        "/v1/memory.list",
    ]
    first_body, second_body = (b for p, b in task_calls if p == "/v1/memory.set_from_messages")
    assert first_body["served_keys"] == ["idea"]
    assert second_body["served_keys"] == ["idea", "staging_url"]
    assert "  served_written    1/1" in capsys.readouterr().out.splitlines()


async def test_live_run_reads_correction_events(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    # After its captures each case reads its events; an event names its turn by the id the
    # plugin gave it, and a server without the op prints every correction line as n/a.
    path = tmp_path / "corrections.json"
    path.write_text(json.dumps(correction_fixture()))
    server = StubServer()

    def corrections(body: dict[str, Any]) -> httpx.Response:
        sids = [
            b["session_id"]
            for p, b in server.calls
            if p == "/v1/memory.set_from_messages" and b["namespace"] == body["namespace"]
        ]
        corrected = any(f"-{cid}-" in body["namespace"] for cid in UC_CASES if cid != "uc-none")
        events = [
            event(f"{sid}-t1", memory_key="test_cmd", served=True) for sid in sids if corrected
        ]
        return httpx.Response(
            200,
            json={
                "counting": True,
                "shown": "all",
                "corrections": len(events),
                "turns": len(sids),
                "events": events,
            },
        )

    server.corrections = corrections
    await run_live(tmp_path, server, "--repeats", "1", fixture=path)
    reads = [b for p, b in server.calls if p == "/v1/memory.user_corrections.list"]
    assert len(reads) == 9  # every case
    assert {k: reads[0][k] for k in ("scope", "limit", "weeks")} == {
        "scope": "all",
        "limit": 200,
        "weeks": 12,
    }
    lines = _lines(capsys.readouterr().out)
    assert lines["correction_precision"].endswith("100% (4/4 events, min 80%) ok")
    assert "3/3 items" in lines["correction_recall"] and "1/1 items" in lines["grouping"]
    assert "1/1 items" in lines["contradicts_keyed"]
    assert lines["key_share"].endswith("100% (9/9 trials, min 95%) ok")

    await run_live(tmp_path, StubServer(), "--repeats", "1", fixture=path)
    lines = _lines(capsys.readouterr().out)
    assert all(lines[label].endswith(" n/a") for label in cp.CORRECTION_LINES)


async def test_totals_only_events_withhold_the_run(
    tmp_path: Path, env_file: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token that does not administer the case namespaces reads totals and no event, which
    would pass the correction gates on nothing: the run is withheld, naming the token."""
    path = tmp_path / "corrections.json"
    path.write_text(json.dumps(correction_fixture()))
    server = StubServer()
    server.corrections = lambda body: httpx.Response(
        200, json={"counting": True, "shown": "totals", "corrections": 1, "turns": 3, "events": []}
    )
    assert await run_live(tmp_path, server, "--repeats", "1", fixture=path) == cp.EXIT_WITHHELD
    out = capsys.readouterr().out
    assert "memory.user_corrections.list answered totals only" in _withheld_line(out)
    assert "correction_precision" not in out
