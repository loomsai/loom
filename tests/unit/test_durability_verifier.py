"""A coding capture gets a last look before it is stored — a
batched verifier drops a fact only when every model says drop, folds
same-claim paraphrases into the most complete kept member, drops a fact a
stored memory already states (that memory is reinforced), and keeps every
fact on any failure. Coding sessions skip speaker attribution, and a few
content-free shapes are rules."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from server.llm.client import LLMResult
from server.memory.app import durability_verifier as dv
from server.memory.app import handlers
from server.memory.app import pipeline as mp
from server.memory.app import pipeline_state as pipeline_state
from server.memory.app.trajectory_notes import TRAJECTORY_EXTRACTION_INSTRUCTIONS
from server.memory.domain import durable_facts as df
from server.memory.domain.extracted_facts import keep_latest_per_key
from server.memory.domain.prompt_fence import FENCE_NOTE
from server.settings import settings


class _Scripted:
    provider = "scripted"
    model = "scripted-model"

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.calls: list[str] = []
        self.systems: list[str] = []

    async def complete(self, system, user, max_tokens=1024, response_format=None):
        self.calls.append(user)
        self.systems.append(system)
        if isinstance(self.answer, Exception):
            raise self.answer
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return LLMResult(text=text, tokens_in=100, tokens_out=20, provider="p", model="m")


def _facts(*values: str) -> list[dict]:
    return [{"key": f"k{i}", "value": v} for i, v in enumerate(values)]


def _answer(
    drop: list[int] = (),
    groups: list[tuple[list[int], int]] = (),
    superseded: list[tuple[int, int]] = (),
    n: int = 4,
) -> dict:
    return {
        "verdicts": [{"i": i, "keep": i not in drop, "why": "w"} for i in range(n)],
        "same_claim": [{"members": m, "best": b} for m, b in groups],
        "superseded": [{"old": o, "new": w} for o, w in superseded],
    }


# --- parsing ----------------------------------------------------------------


def test_an_unreadable_answer_is_not_ok_and_drops_nothing() -> None:
    for text in ("", "no json here", '{"verdicts": "x"}', "{broken"):
        v = dv.parse_verdicts(text, 3)
        assert not v.ok and not v.drop and not v.folds
    assert dv.decide(3, [dv.parse_verdicts("nope", 3)]) == {}


def test_parsing_ignores_out_of_range_and_self_folds() -> None:
    text = json.dumps(
        {
            "verdicts": [
                {"i": 9, "keep": False},
                {"i": "x", "keep": False},
                {"i": 1, "keep": False},
            ],
            "same_claim": [{"members": [0, 7], "best": 0}, {"members": [2, 3], "best": 5}],
            "superseded": [{"old": 2, "new": 2}, {"old": 0, "new": 3}],
        }
    )
    v = dv.parse_verdicts("prefix " + text + " suffix", 4)
    assert v.ok and set(v.drop) == {1}
    assert v.folds == {0: 3}  # [0, 7] has one member in range; best 5 is not a member


# --- the decision rule ------------------------------------------------------


def test_a_fact_is_dropped_only_when_every_model_says_drop() -> None:
    a = dv.parse_verdicts(json.dumps(_answer(drop=[0, 1])), 4)
    b = dv.parse_verdicts(json.dumps(_answer(drop=[1, 2])), 4)
    assert set(dv.decide(4, [a, b])) == {1}


def test_a_model_that_failed_vetoes_every_non_durable_drop() -> None:
    a = dv.parse_verdicts(json.dumps(_answer(drop=[0, 1])), 4)
    assert dv.decide(4, [a, dv.Verdicts()]) == {}
    assert dv.decide(4, [dv.Verdicts(), a]) == {}  # a failed primary: nothing at all


def test_folds_come_from_the_primary_and_only_into_a_kept_rep() -> None:
    primary = dv.parse_verdicts(json.dumps(_answer(drop=[3], groups=[([0, 1], 1), ([2, 3], 3)])), 4)
    other = dv.parse_verdicts(json.dumps(_answer(drop=[3])), 4)
    out = dv.decide(4, [primary, other])
    assert out[0] == ("same_claim", 1)
    assert 2 not in out  # its rep (3) is itself dropped, so 2 carries the claim
    assert out[3][0].startswith("non_durable")


def test_a_fold_cycle_drops_nothing() -> None:
    v = dv.Verdicts(ok=True, folds={0: 1, 1: 0})
    assert dv.decide(2, [v]) == {}


# --- verify() ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_drops_folds_and_counts_tokens() -> None:
    facts = _facts("A long, complete claim.", "A claim.", "User ran ls.", "Pets: a dog.")
    ans = _answer(drop=[2], groups=[([0, 1], 0)])
    a, b = _Scripted(ans), _Scripted(ans)
    res = await dv.verify(facts, [a, b])
    assert [f["key"] for f in res.kept] == ["k0", "k3"]
    by = {f["key"]: f for f in res.dropped}
    assert by["k1"]["_duplicate_of"] == "k0" and by["k1"]["_verify"] == "same_claim"
    assert by["k2"]["_verify"].startswith("non_durable")
    assert res.tokens_in == 200 and res.tokens_out == 40 and res.answered


@pytest.mark.asyncio
async def test_any_failure_keeps_every_fact() -> None:
    facts = _facts("a", "b", "c", "d")
    res = await dv.verify(facts, [_Scripted(RuntimeError("boom")), _Scripted(_answer(drop=[0]))])
    assert res.kept == facts and not res.dropped
    res = await dv.verify(facts, [_Scripted("not json")])
    assert res.kept == facts and not res.answered


@pytest.mark.asyncio
async def test_a_long_capture_is_judged_in_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_durability_verifier_max_facts_per_call", 3)
    client = _Scripted({"verdicts": []})
    await dv.verify(_facts(*"abcdefg"), [client])
    assert len(client.calls) == 3


# --- facts a stored memory already states -------------------------------------


def test_parsing_reads_the_stored_restatements_in_range() -> None:
    text = json.dumps(
        {
            "verdicts": [],
            "stored": [
                {"i": 0, "s": "S1"},
                {"i": 1, "s": 4},
                {"i": 9, "s": 0},
                {"i": 2, "s": 0},
                {"i": 2, "s": 1},
            ],
        }
    )
    v = dv.parse_verdicts(text, 3, 2)
    assert v.ok and v.stored == {0: 1, 2: 0}  # stored 4 and fact 9 are not shown; first wins
    assert dv.parse_verdicts(text, 3).stored == {}  # no stored memory shown: none named
    # An S label names a stored fact and nothing else: as a fact number it is no answer.
    text = json.dumps(
        {
            "verdicts": [],
            "same_claim": [{"members": [0, "S1"], "best": "S1"}],
            "superseded": [{"old": "S0", "new": 1}],
            "stored": [{"i": "S0", "s": 1}],
        }
    )
    v = dv.parse_verdicts(text, 3, 2)
    assert v.ok and not v.folds and not v.stored


@pytest.mark.asyncio
async def test_a_fact_a_stored_memory_states_is_dropped_and_names_it() -> None:
    facts = _facts("The list has a new entry.", "A new claim.")
    # Fact 1 is listed against a memory read for fact 0 alone: that listing does not count.
    restates = {**_answer(n=2), "stored": [{"i": 0, "s": 1}, {"i": 1, "s": 1}]}
    primary, other = _Scripted(restates), _Scripted(_answer(n=2))
    near = [("m0", "Another fact."), ("m1", "The list now has an entry.")]
    stored = [near, near[:1]]  # each fact's nearest; a memory near both is shown once
    res = await dv.verify(facts, [primary, other], stored=stored)
    assert [f["key"] for f in res.kept] == ["k1"]
    assert [(f["key"], f["_verify"], f["_stored"]) for f in res.dropped] == [
        ("k0", dv.ALREADY_STORED, "m1")
    ]
    # The stored text is fenced as data, and the system prompt says what the markers mean.
    assert primary.calls[0].count("<<memory S") == 2
    assert "<<memory S1 " in primary.calls[0] and near[1][1] in primary.calls[0]
    assert primary.systems[0] == f"{dv.VERIFIER_SYSTEM_PROMPT}\n\n{FENCE_NOTE}"
    # Only the primary model names restatements, so only it is sent the stored text.
    assert "<<memory" not in other.calls[0] and other.systems[0] == dv.VERIFIER_SYSTEM_PROMPT
    res = await dv.verify(facts, [other, primary], stored=stored)
    assert res.kept == facts and not res.dropped
    # With no stored memory shown there is no fence, no note, and nothing to restate.
    res = await dv.verify(facts, [primary])
    assert res.kept == facts and "<<memory" not in primary.calls[-1]
    assert primary.systems[-1] == dv.VERIFIER_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_a_slice_is_shown_the_stored_memories_of_its_own_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "memory_durability_verifier_max_facts_per_call", 2)
    stored = [[("m0", "stored zero")], [("m1", "stored one")], [("m2", "stored two")]]
    client = _Scripted({**_answer(n=2), "stored": [{"i": 0, "s": 0}]})
    res = await dv.verify(_facts("a", "b", "c"), [client], stored=stored)
    assert [[text in call for ((_, text),) in stored] for call in client.calls] == [
        [True, True, False],
        [False, False, True],
    ]
    # S0 is the first stored memory of the slice that named it.
    assert [(f["key"], f["_stored"]) for f in res.dropped] == [("k0", "m0"), ("k2", "m2")]


def test_the_prompt_names_the_fail_safes_and_the_three_tasks() -> None:
    p = dv.VERIFIER_SYSTEM_PROMPT
    assert (
        "useful to recall in a week" in p
        and "test chatter" in p
        and '"same_claim"' in p
        and '"superseded"' in p
    )
    # A fact is listed as stored only when the model is sure, in its own answer field.
    assert "When unsure, do not list it" in p and '"stored"' in p


# --- scoped facts ---------------------------------------------------------------------

_SCOPED = [
    {"key": "k0", "value": "Skip the slow tests.", "scope": "session", "source_role": "user"},
    {"key": "k1", "value": "Use high effort for planning.", "scope": "branch"},
    {"key": "k2", "value": "Always run the tests.", "source_role": "user"},
    {"key": "k3", "value": "Skip the slow tests for now.", "scope": "session"},
]


@pytest.mark.asyncio
async def test_scope_mark_in_prompt() -> None:
    primary = _Scripted(_answer())
    await dv.verify(_SCOPED, [primary])
    lines = primary.calls[0].splitlines()
    assert "0. [user] [this session only] (k0) Skip the slow tests." in lines
    assert "1. [this branch only] (k1) Use high effort for planning." in lines
    assert "2. [user] (k2) Always run the tests." in lines
    p = dv.VERIFIER_SYSTEM_PROMPT
    assert "A fact marked [this session only] or [this branch only] is an instruction" in p
    assert "DROP it when it is the task itself, one step of it" in p


@pytest.mark.asyncio
async def test_scoped_fact_verified() -> None:
    """A scoped fact is judged with every other fact: kept when a model keeps it, dropped
    when every model says DROP."""
    kept = await dv.verify(_SCOPED, [_Scripted(_answer()), _Scripted(_answer())])
    assert [f["key"] for f in kept.kept] == ["k0", "k1", "k2", "k3"]
    both = [_Scripted(_answer(drop=[0, 1])), _Scripted(_answer(drop=[0, 1]))]
    dropped = await dv.verify(_SCOPED, both)
    assert [f["key"] for f in dropped.kept] == ["k2", "k3"]
    assert {f["key"] for f in dropped.dropped} == {"k0", "k1"}


@pytest.mark.asyncio
async def test_no_fold_across_scope() -> None:
    """The override never retires the standing rule nor the other way round; two facts of
    one scope label still fold."""
    across = _answer(groups=[([2, 0], 0)], superseded=[(2, 1)])
    res = await dv.verify(_SCOPED, [_Scripted(across)])
    assert [f["key"] for f in res.kept] == ["k0", "k1", "k2", "k3"] and not res.dropped
    within = _answer(groups=[([0, 3], 3)])
    res = await dv.verify(_SCOPED, [_Scripted(within)])
    assert [f["key"] for f in res.kept] == ["k1", "k2", "k3"]
    assert [(f["key"], f["_duplicate_of"]) for f in res.dropped] == [("k0", "k3")]


# --- Part D: a user's decision of a stored idea nobody decided ------------------------

_IDEA = ("m-idea", "Move CI caching to a Redis sidecar — floated by the assistant")
_DECIDED = ("m-decided", "CI caches dependencies with the Actions cache.")
_IDEA2 = ("m-idea2", "Run the test job as four shards — floated by the assistant")
_UNDECIDED = frozenset({_IDEA[0], _IDEA2[0]})
# Every fact's nearest stored rows, nearest first: S0 the idea, S1 the decided row, S2 a
# second idea.
_NEAR = [_IDEA, _DECIDED, _IDEA2]


def _listed(
    n: int,
    *,
    drop: list[int] = (),
    groups: list[tuple[list[int], int]] = (),
    superseded: list[tuple[int, int]] = (),
    stored: list[tuple[int, int]] = (),
    decides: list[tuple[int, int]] = (),
) -> dict:
    """A verifier answer with its Part C (`stored`) and Part D (`decides`) listings."""
    return {
        **_answer(drop, groups, superseded, n),
        "stored": [{"i": i, "s": s} for i, s in stored],
        "decides": [{"i": i, "s": f"S{s}"} for i, s in decides],
    }


async def _verify_listed(
    answers: list[dict], n: int = 2, own: list[list[tuple[str, str]]] | None = None
) -> tuple[list[dict], dv.VerifyResult]:
    facts = _facts(*(f"fact {i}" for i in range(n)))
    res = await dv.verify(
        facts,
        [_Scripted(a) for a in answers],
        stored=own or [_NEAR] * n,
        undecided_ids=_UNDECIDED,
    )
    return facts, res


def _routed(res: dv.VerifyResult) -> list[tuple[str, str, bool]]:
    return [(d.fact["key"], d.memory_id, d.inherited) for d in res.decides]


def _verdicts(fs: list[dict]) -> list[tuple[str, str]]:
    return [(f["key"], f["_verify"].split(":", 1)[0]) for f in fs]


def test_parsing_reads_every_decides_listing_of_a_fact_in_order() -> None:
    text = json.dumps(
        {
            "verdicts": [],
            "decides": [
                {"i": 0, "s": "S1"},
                {"i": 0, "s": 0},
                {"i": 0, "s": "S1"},  # listed once
                {"i": 1, "s": 9},  # not shown
                {"i": 9, "s": 0},  # no such fact
                "S0",
            ],
        }
    )
    v = dv.parse_verdicts(text, 2, 2)
    assert v.ok and v.decides == {0: [1, 0]}
    assert dv.parse_verdicts(json.dumps({"verdicts": [], "decides": "S0"}), 2, 2).decides == {}


def test_the_prompt_marks_each_facts_speaker_and_a_proposed_option() -> None:
    assert dv._role({"source_role": "user"}) == "[user] "
    assert dv._role({"source_role": "assistant", "stage": "proposed"}) == "[assistant] [proposed] "
    assert dv._role({"stage": "proposed"}) == "[proposed] "
    assert dv._role({"tags": ["source_role:assistant"], "stage": ""}) == "[assistant] "


def test_the_stored_block_names_undecided_rows_outside_the_fences() -> None:
    block = dv._stored_block([v for _, v in _NEAR], frozenset({0, 2}))
    fenced, _, after = block.rpartition(">>")
    assert after.strip() == "Undecided (floated earlier, decided by no one): S0, S2"
    assert "Undecided" not in fenced
    assert "Undecided" not in dv._stored_block([v for _, v in _NEAR])


@pytest.mark.asyncio
async def test_only_the_primary_is_shown_which_stored_rows_are_undecided() -> None:
    primary, other = _Scripted(_listed(2)), _Scripted(_listed(2))
    await dv.verify(
        _facts("a", "b"), [primary, other], stored=[_NEAR, _NEAR], undecided_ids=_UNDECIDED
    )
    assert "decided by no one): S0, S2" in primary.calls[0]
    assert "decided by no one" not in other.calls[0]


@pytest.mark.asyncio
async def test_decides_listing_routes_fact() -> None:
    facts, res = await _verify_listed([_listed(2, decides=[(0, 0)])])
    assert _routed(res) == [("k0", "m-idea", False)]
    assert res.decides[0].fact is facts[0] and res.decides[0].fallback is None
    assert res.kept == [facts[1]] and not res.dropped


@pytest.mark.asyncio
async def test_stored_listing_on_undecided_row_routes_to_decides() -> None:
    """A Part C listing on an undecided row is a candidate too; without adoption it is
    the restatement it was listed as."""
    _, res = await _verify_listed([_listed(2, stored=[(0, 0)])])
    assert _routed(res) == [("k0", "m-idea", False)]
    fallback = res.decides[0].fallback
    assert fallback is not None
    assert (fallback["_verify"], fallback["_stored"]) == (dv.ALREADY_STORED, "m-idea")


@pytest.mark.asyncio
async def test_decides_on_decided_row_ignored() -> None:
    facts, res = await _verify_listed([_listed(2, decides=[(0, 1)])])
    assert not res.decides and res.kept == facts and not res.dropped


@pytest.mark.asyncio
async def test_decides_needs_row_among_facts_own() -> None:
    facts, res = await _verify_listed([_listed(2, decides=[(1, 0)])], own=[_NEAR, [_DECIDED]])
    assert not res.decides and res.kept == facts


@pytest.mark.asyncio
async def test_decides_wins_over_non_durable_drop() -> None:
    _, res = await _verify_listed([_listed(2, drop=[0], decides=[(0, 0)]), _listed(2, drop=[0])])
    assert _routed(res) == [("k0", "m-idea", False)]
    fallback = res.decides[0].fallback
    assert fallback is not None and fallback["_verify"].startswith("non_durable")


@pytest.mark.asyncio
async def test_stored_listing_on_dropped_fact_still_dropped() -> None:
    _, res = await _verify_listed([_listed(2, drop=[0], stored=[(0, 0)])])
    assert not res.decides and _verdicts(res.dropped) == [("k0", "non_durable")]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [[0, 2], [2, 0]])
async def test_decides_listed_twice_keeps_nearest(order: list[int]) -> None:
    near = [_IDEA2, _DECIDED, _IDEA]  # for fact 0, the second idea is the nearer
    _, res = await _verify_listed([_listed(1, decides=[(0, s) for s in order])], 1, [near])
    assert _routed(res) == [("k0", "m-idea2", False)]


@pytest.mark.asyncio
async def test_decides_folded_member_moves_to_rep() -> None:
    _, res = await _verify_listed([_listed(2, groups=[([0, 1], 1)], decides=[(0, 0)])])
    assert _routed(res) == [("k1", "m-idea", True)]
    assert _verdicts(res.dropped) == [("k0", "same_claim")]


@pytest.mark.asyncio
async def test_decides_superseded_fact_never_adopts() -> None:
    """The old fact of a `superseded` pair never adopts: its listing is the new fact's,
    whose own Part C listing on a decided row is its fallback."""
    _, res = await _verify_listed(
        [_listed(2, superseded=[(0, 1)], decides=[(0, 0)], stored=[(1, 1)])]
    )
    assert _routed(res) == [("k1", "m-idea", True)]
    fallback = res.decides[0].fallback
    assert fallback is not None
    assert (fallback["_verify"], fallback["_stored"]) == (dv.ALREADY_STORED, "m-decided")
    assert _verdicts(res.dropped) == [("k0", "same_claim")]


@pytest.mark.asyncio
async def test_decides_dropped_and_superseded_never_adopts() -> None:
    _, res = await _verify_listed(
        [_listed(2, drop=[0], superseded=[(0, 1)], decides=[(0, 0)], stored=[(1, 1)])]
    )
    assert _routed(res) == [("k1", "m-idea", True)]
    assert _verdicts(res.dropped) == [("k0", "non_durable")]


@pytest.mark.asyncio
async def test_decides_dropped_member_moves_to_kept_rep() -> None:
    _, res = await _verify_listed([_listed(2, drop=[0], groups=[([0, 1], 1)], decides=[(0, 0)])])
    assert _routed(res) == [("k1", "m-idea", True)] and res.decides[0].fallback is None
    assert _verdicts(res.dropped) == [("k0", "non_durable")]


@pytest.mark.asyncio
async def test_decides_both_dropped_moves_to_rep() -> None:
    _, res = await _verify_listed([_listed(2, drop=[0, 1], superseded=[(0, 1)], decides=[(0, 0)])])
    assert _routed(res) == [("k1", "m-idea", True)]
    fallback = res.decides[0].fallback
    assert fallback is not None and fallback["_verify"].startswith("non_durable")
    assert _verdicts(res.dropped) == [("k0", "non_durable")]


@pytest.mark.asyncio
async def test_decides_kept_member_of_dropped_rep_keeps_listing() -> None:
    """Part A kept the member and dropped the fact carrying its claim, which has no
    listing: `decide` records no fold, so the member keeps its own listing, and
    `standing` names the pair."""
    facts, res = await _verify_listed([_listed(2, drop=[1], superseded=[(0, 1)], decides=[(0, 0)])])
    assert _routed(res) == [("k0", "m-idea", False)] and res.decides[0].fallback is None
    assert _verdicts(res.dropped) == [("k1", "non_durable")]
    assert res.standing == [(facts[0], facts[1])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "shared_key"),
    [([1], False), ([0, 1], False), ([1], True)],
    ids=["B only", "A and B", "B only, one key"],
)
async def test_decides_standing_member_of_routed_rep(listed: list[int], shared_key: bool) -> None:
    """A (kept) is replaced by B (dropped under Part A); Part D revives B. B lands in
    `decides`, `standing` names (A, B) as the slice's own dicts, and a kept A with B's
    key does not contest it."""
    facts = _facts("fact 0", "fact 1")
    if shared_key:
        facts[1]["key"] = facts[0]["key"]
    answer = _listed(
        2, drop=[1], superseded=[(0, 1)], stored=[(1, 1)], decides=[(i, 0) for i in listed]
    )
    res = await dv.verify(
        facts, [_Scripted(answer)], stored=[_NEAR, _NEAR], undecided_ids=_UNDECIDED
    )
    (b,) = [d for d in res.decides if d.fact is facts[1]]
    assert (b.memory_id, b.inherited) == ("m-idea", False)
    assert b.fallback is not None and b.fallback["_verify"].startswith("non_durable")
    ((member, rep),) = res.standing
    assert member is facts[0] and rep is facts[1]


@pytest.mark.asyncio
async def test_decides_rep_keeps_own_listing() -> None:
    _, res = await _verify_listed([_listed(2, groups=[([0, 1], 1)], decides=[(0, 0), (1, 2)])])
    assert _routed(res) == [("k1", "m-idea2", False)]


@pytest.mark.asyncio
async def test_decides_carries_fallback() -> None:
    """Each entry carries the verdict it had without Part D: None for a kept fact, the
    non-durable copy for a Part A drop, and for an inherited representative its Part C
    restatement of a decided row of its own."""
    facts, res = await _verify_listed(
        [
            _listed(
                4, drop=[1], decides=[(0, 0), (1, 2), (2, 0)], groups=[([2, 3], 3)], stored=[(3, 1)]
            ),
            _listed(4, drop=[1]),
        ],
        n=4,
    )
    by_key = {d.fact["key"]: d for d in res.decides}
    assert by_key["k0"].fallback is None
    dropped = by_key["k1"].fallback
    assert dropped is not None and dropped["_verify"].startswith("non_durable")
    restated = by_key["k3"].fallback
    assert by_key["k3"].inherited and restated is not None
    assert (restated["_verify"], restated["_stored"]) == (dv.ALREADY_STORED, "m-decided")
    assert set(by_key) == {"k0", "k1", "k3"} and facts[2] not in res.kept


# --- the pipeline step ---------------------------------------------------------


def _state(tags: list[str], values: list[str]) -> pipeline_state.WorkflowState:
    st = pipeline_state.WorkflowState(
        org="o", namespace="n", agent="a", session_id="s", messages=[], extra_tags=tags
    )
    st.extracted_facts = _facts(*values)
    return st


def test_the_step_runs_after_the_rules_and_before_the_write() -> None:
    ids = [s.step_id for s in mp.DEFAULT_PIPELINE]
    assert (
        ids.index("loom.drop_non_durable")
        < ids.index("loom.verify_durable")
        < ids.index("loom.bulk_write")
    )
    assert "loom.verify_durable" in mp.registered_step_ids()


@pytest.mark.asyncio
async def test_the_step_judges_coding_captures_only(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Scripted(_answer(drop=[0], n=2))
    monkeypatch.setattr(mp, "_verify_clients", lambda state: [client])
    st = await mp._REGISTRY["loom.verify_durable"](_state(["source:claude-code"], ["x", "y"]), {})
    assert [f["key"] for f in st.extracted_facts] == ["k1"] and st.skipped_unverified == 1
    assert not any(k.startswith("_") for f in st.extracted_facts for k in f)
    st = await mp._REGISTRY["loom.verify_durable"](_state([], ["x", "y"]), {})
    assert len(st.extracted_facts) == 2 and len(client.calls) == 1  # a personal chat: no call


def test_the_captures_repository_is_its_repo_tags_or_else_its_project_tags() -> None:
    def tags(capture: list[str]) -> list[str]:
        return mp._repository_tags(_state(capture, []))

    assert tags(["project:p", "repo:r1"]) == ["repo:r1"]  # the repository, not the folder name
    assert tags(["source:codex", "project:p"]) == ["project:p"]
    assert tags(["source:codex"]) == []  # a capture that names neither is not narrowed


def _row(key: str, value: str, tags: list[str], **fields: object) -> SimpleNamespace:
    served = {
        "status": "active",
        "tombstoned_at": None,
        "expires_at": None,
        "valid_to": None,
        "session_id": "s-earlier",
    }
    return SimpleNamespace(
        memory_key=key, memory_id=f"id-{key}", value=value, tags=tags, **{**served, **fields}
    )


class _StoredWorld:
    """The store under the step's stored-memory read, with its embedder, its policy
    read and its usage write, in memory. `rows` are the stored rows, nearest first; a
    search applies its tags and then its cut, as the fact leg's WHERE and LIMIT do.
    `rows` an exception fails the read."""

    model_name = "fake"

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, rows: object, policy: str = "auto_reinforce"
    ) -> None:
        self.rows = rows
        self.batches: list[list[str]] = []
        self.searches: list = []
        self.events: list[tuple] = []
        self.running = self.peak = 0

        async def policy_of(state):
            return policy

        monkeypatch.setattr("server.memory.app.retrieval.vector_search", self.search)
        monkeypatch.setattr("server.memory.store.get_many_by_keys", self.by_keys)
        monkeypatch.setattr("server.memory.store.usage.record_usage_event", self.record)
        monkeypatch.setattr(mp, "_conflict_policy", policy_of)
        # Last: a module first imported under this patch would keep the stand-in.
        monkeypatch.setattr("server.embedding.get_embedder", lambda: self)
        monkeypatch.setattr(handlers, "get_embedder", lambda: self)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(list(texts))
        return [[float(len(t))] for t in texts]

    async def search(self, q):
        self.searches.append(q)
        if isinstance(self.rows, Exception):
            raise self.rows
        self.running += 1
        self.peak = max(self.peak, self.running)
        await asyncio.sleep(0)  # the reads that may run together are now running
        self.running -= 1
        found = [r for r in self.rows if not q.tags or set(q.tags) & set(r.tags)]
        return [SimpleNamespace(memory_key=r.memory_key) for r in found[: q.top_k]]

    async def by_keys(self, identity, keys, **kw):
        # One row per key, the last listed: the store's newest in any session.
        return list({r.memory_key: r for r in self.rows if r.memory_key in keys}.values())

    async def record(self, **kw):
        self.events.append(
            (kw["event_type"], kw["memory_id"], kw["org"], kw["namespace"], kw["agent"])
        )


_RESTATED = ["The list has a new entry.", "Another claim.", "The list gained an entry."]


@pytest.mark.asyncio
async def test_a_fact_an_earlier_session_stored_is_not_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        # The same sentence stored for another repository is another claim: never shown,
        # and three nearer rows of other repositories take none of a fact's three places.
        _row("o2", "The list has a new entry.", ["repo:r2"]),
        _row("o3", "The list has a new entry.", ["repo:r3"]),
        _row("o4", "The list has a new entry.", ["repo:r4"]),
        _row("m1", "The list now has an entry.", ["repo:r1"]),
        _row("m2", "x" * 900, ["repo:r1", "code"]),
    ]
    world = _StoredWorld(monkeypatch, rows)
    monkeypatch.setattr(settings, "bulk_conflict_check_concurrency", 2)
    client = _Scripted({**_answer(n=3), "stored": [{"i": 0, "s": 0}, {"i": 2, "s": 0}]})
    monkeypatch.setattr(mp, "_verify_clients", lambda state: [client])
    st = await mp._REGISTRY["loom.verify_durable"](
        _state(["source:claude-code", "project:p", "repo:r1"], _RESTATED), {}
    )
    assert [f["key"] for f in st.extracted_facts] == ["k1"] and st.skipped_unverified == 2
    assert not any(k.startswith("_") for f in st.extracted_facts for k in f)
    # One embed call for the capture. Each fact's nearest rows of this repository are
    # read under the writer's agent and user with the fact's vector, two reads at a time.
    assert world.batches == [_RESTATED]
    assert [
        (q.agent, q.user_id, q.query_vec, q.top_k, q.tags, q.tags_soft) for q in world.searches
    ] == [("a", "-", [float(len(t))], mp.STORED_PER_FACT, ["repo:r1"], False) for t in _RESTATED]
    assert world.peak == 2
    # A row found for several facts is shown once, clipped.
    assert client.calls[0].count("<<memory S") == 2
    assert "x" * mp.STORED_VALUE_CHARS in client.calls[0]
    assert "x" * (mp.STORED_VALUE_CHARS + 1) not in client.calls[0]
    # Reinforce: one evidence event on the stored row, however many facts restated it.
    assert world.events == [("evidence", "id-m1", "o", "n", "a")]


@pytest.mark.asyncio
async def test_a_restatement_stays_while_an_earlier_kept_fact_has_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _StoredWorld(monkeypatch, [_row("m1", "User uses emacs.", ["repo:r1"])])
    changed = ["User uses vim.", "User went back to emacs."]

    async def written(listed: int) -> list[str]:
        client = _Scripted({**_answer(n=2), "stored": [{"i": listed, "s": 0}]})
        monkeypatch.setattr(mp, "_verify_clients", lambda state: [client])
        st = _state(["source:claude-code", "repo:r1"], changed)
        for f in st.extracted_facts:
            f["key"] = "editor"
        st = await mp._REGISTRY["loom.verify_durable"](st, {})
        return [f["value"] for f in keep_latest_per_key(st.extracted_facts)[0]]

    # The later fact is listed: both reach the write, whose batch rule keeps the later,
    # so the earlier state is not written over the stored row.
    assert await written(1) == changed[1:] and not world.events
    # The earlier fact is listed: it is dropped, and the later still holds the key.
    assert await written(0) == changed[1:]
    assert world.events == [("evidence", "id-m1", "o", "n", "a")]


_LATER = datetime(2999, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "newer",
    [
        {"tags": ["repo:r2"]},  # the other session wrote the key for another repository
        {"status": "superseded"},
        {"expires_at": _LATER},  # served today, and it ends: the fact would end with it
        {"valid_to": _LATER},
    ],
)
async def test_a_key_whose_newest_row_is_not_an_endless_served_row_of_the_repository_is_not_shown(
    monkeypatch: pytest.MonkeyPatch, newer: dict
) -> None:
    # Two sessions hold one key. The hit is the older row; the key read returns the newer.
    mine = _row("k", "The list now has an entry.", ["repo:r1"])
    other = _row("k", "The list now has an entry.", **{"tags": ["repo:r1"], **newer})
    world = _StoredWorld(monkeypatch, [mine, other])
    client = _Scripted({**_answer(n=3), "stored": [{"i": 0, "s": 0}]})
    monkeypatch.setattr(mp, "_verify_clients", lambda state: [client])
    st = await mp._REGISTRY["loom.verify_durable"](
        _state(["source:claude-code", "repo:r1"], _RESTATED), {}
    )
    assert len(st.extracted_facts) == 3 and world.searches and not world.events
    assert "<<memory" not in client.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "validity",
    [
        {"valid_at": "2020-01-01"},
        {"valid_to": "2020-01-01"},
        {"foresight": {"until": None, "duration_days": 14}},
    ],
)
async def test_a_fact_with_its_own_validity_is_compared_with_no_stored_memory(
    monkeypatch: pytest.MonkeyPatch, validity: dict
) -> None:
    world = _StoredWorld(monkeypatch, [_row("m1", "The list now has an entry.", ["repo:r1"])])
    # The row is read and shown for fact 1; the answer lists fact 0, which read none.
    client = _Scripted({**_answer(n=2), "stored": [{"i": 0, "s": 0}]})
    monkeypatch.setattr(mp, "_verify_clients", lambda state: [client])
    st = _state(["source:claude-code", "repo:r1"], _RESTATED[:2])
    st.extracted_facts[0].update(validity)
    st = await mp._REGISTRY["loom.verify_durable"](st, {})
    assert world.batches == [_RESTATED[1:2]] and len(world.searches) == 1
    assert client.calls[0].count("<<memory S") == 1
    assert len(st.extracted_facts) == 2 and not world.events


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["append_only", ""])  # "": the policy read failed
async def test_an_append_only_or_unread_policy_keeps_every_restatement(
    monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    world = _StoredWorld(monkeypatch, [_row("m1", "The list now has an entry.", [])], policy=policy)
    client = _Scripted({**_answer(n=3), "stored": [{"i": 0, "s": 0}]})
    monkeypatch.setattr(mp, "_verify_clients", lambda state: [client])
    st = await mp._REGISTRY["loom.verify_durable"](_state(["source:claude-code"], _RESTATED), {})
    assert len(st.extracted_facts) == 3
    assert not world.batches and not world.searches and not world.events
    assert "<<memory" not in client.calls[0]


@pytest.mark.asyncio
async def test_a_failed_stored_memory_read_keeps_every_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _StoredWorld(monkeypatch, RuntimeError("store down"))
    client = _Scripted({**_answer(n=3), "stored": [{"i": 0, "s": 0}]})
    monkeypatch.setattr(mp, "_verify_clients", lambda state: [client])
    st = await mp._REGISTRY["loom.verify_durable"](_state(["source:claude-code"], _RESTATED), {})
    assert len(st.extracted_facts) == 3 and world.searches and not world.events
    assert "<<memory" not in client.calls[0]


def test_no_verifier_on_a_fake_stack_or_for_a_keyless_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    st = _state(["source:codex"], [])
    monkeypatch.setattr(settings, "llm_provider", "fake")
    assert mp._verify_clients(st) == []
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "memory_extract_verify_models", "claude-haiku-4-5")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert mp._verify_clients(st) == []
    monkeypatch.setattr(settings, "memory_extract_verify_models", "")
    assert mp._verify_clients(st) == []


# --- speaker attribution ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_coding_capture_skips_speaker_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def _f(messages, **kw):
        from server.memory.app.extract import ExtractionResult

        seen.append(kw["speaker_attribution"])
        return ExtractionResult(
            facts=[],
            llm_result=LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
            prompt_version="v",
        )

    monkeypatch.setattr("server.memory.app.extract.extract_from_messages", _f)
    for tags in (["source:claude-code"], []):
        st = pipeline_state.WorkflowState(
            org="o",
            namespace="n",
            agent="a",
            session_id="s",
            messages=[{"role": "user", "content": "hi"}],
            extra_tags=tags,
        )
        await mp._REGISTRY["loom.llm_extract"](st, {})
    assert seen == [False, True]


# --- content-free shapes ----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "The incident regarding the disk growth and docker logs was closed.",
        "The hypothesis regarding the occasional slow first call after idle was closed.",
        "Two incidents were reported, both from round 15's field lists.",
        "User provided an update for ClickGap regarding the state of play.",
        "The agent relied on finding_phase_d_pr114089.",
        "User's loom_context_pack call returned mentor, memories, and procedures.",
        "User's three Loom calls succeeded in the requested order.",
        "codex prefers squash merges for small PRs'}\"\n…[truncated]\npaths: /dev/shm/cc/s.",
    ],
)
def test_content_free_shapes_are_not_durable(text: str) -> None:
    assert df.non_durable_class({"value": text}) in ("vague", "session_action")


@pytest.mark.parametrize(
    "text",
    [
        "The issue with docker logs was identified as a runaway writer due to excessive logging.",
        "The disk was growing by 2.1 GB every 20 seconds due to a runaway writer.",
        "User noted two incidents in round 16, both related to field lists causing errors in the Runs page.",
        "Task inbox trust policy is owner-set mode only.",
    ],
)
def test_an_event_with_content_is_kept(text: str) -> None:
    assert df.non_durable_class({"value": text}) is None


# --- capture shapes from Claude Code and Codex sessions -----------------------


@pytest.mark.parametrize(
    "text",
    [
        "User set the preference 'test/loomcheck-cx/pref' to 'I prefer squash merges for small PRs'.",
        "User locked the preference 'test/loomcheck-cx/pref' as read-only.",
        "User deferred one of the two additional tasks.",
        "User marked the other additional task as wont_do.",
        "User called tracker test_signal for test 02346_text_index; it returned no_signal.",
        "User appended 'step 5b done' to loom working memory.",
        "User replaced loom working memory with 'loomcheck-cx complete'.",
        "User made a trivial edit to README.md, then called code impact on the diff.",
        "User created two more tasks after the initial task.",
        "User found five hits in memories related to the tracker rename.",
        "User noted that the context pack has almost nothing about the tracker rename itself.",
        "User noted that the Loom test gate indicates no test reaches server.core.naming::validate_namespace_name.",
        "User's loom_namespace_summary call for the default namespace reported 4,782 memories.",
        "User's loom_code_search results included: Duplicate checking is registered as tracker.duplicate_check.",
        "User noted that all five procedures returned by the context pack were marked 'unproven'.",
        "User noted that the key test/loomcheck/pref is locked and cannot be deleted without unlocking it.",
        "The value for test/loomcheck/pref is locked in read-only mode and cannot be updated.",
        "User's preference is still 'I prefer rebase merges for small PRs' (locked).",
        "User's tracker record states that 'Bad cast ColumnNullable' has no likely duplicate (verdict none, calibrated).",
        "The final states of the tasks are: 'loomcheck-cx: say hi' is in triage.",
        "The hook message for the GitHub issue search was: 'loom-code-shunt: …'",
        "Assistant deleted the 'loomcheck runbook' doc and noted a second doc was left untouched.",
        "User outlined server/clients/qa_intel.py with 29 entries.",
        "The scoring code without I/O is in server/tracker/domain/dupcheck.py.",
        "User reverted the edit to server/core/naming.py.",
        "The update on test/loomcheck/pref was successful, with the new version being 1790324377424849699.",
    ],
)
def test_live_capture_shapes_are_not_durable(text: str) -> None:
    assert df.non_durable_class({"value": text}) is not None


@pytest.mark.parametrize(
    "text",
    [
        "User prefers rebase merges for small PRs.",
        "User decided retries back off exponentially, capped at 30 seconds.",
        "User created an optimize skill for the plugin and MCP that consumes the audit.",
        "User merged PR #1805, which includes the specificity-ranked trimming feature.",
        "User identified that 22,730 rows in support-bot hold raw unquoted text due to a builder bug.",
        "Task inbox trust policy is owner-set mode only.",
        "Internal docs are stored as regular Loom documents with the same access as the code.",
    ],
)
def test_real_facts_keep_passing(text: str) -> None:
    assert df.non_durable_class({"value": text}) is None


# --- the coverage sweep in a coding capture ---------------------------------------


def _extract_spy(seen: list[dict]):
    async def _f(messages, **kw):
        from server.memory.app.extract import ExtractionResult

        seen.append({"sweep": kw.get("coverage_sweep"), "source": kw.get("coverage_sweep_source")})
        return ExtractionResult(
            facts=[],
            llm_result=LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
            prompt_version="v",
        )

    return _f


def _turns(n_user: int) -> list[dict]:
    out: list[dict] = []
    for i in range(n_user):
        out += [
            {"role": "user", "content": f"ask {i}"},
            {"role": "assistant", "content": f"answer {i}"},
        ]
    return out


@pytest.mark.asyncio
async def test_a_session_capture_and_a_short_replay_skip_the_auto_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("server.memory.app.extract.extract_from_messages", _extract_spy(seen))

    async def _none(org, ns):
        return None

    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", _none)
    for tags, instructions, n in (
        (["source:claude-code"], "", 1),
        (["source:codex"], "", 4),
        (["from_observation"], TRAJECTORY_EXTRACTION_INSTRUCTIONS, 3),
        (["from_observation"], TRAJECTORY_EXTRACTION_INSTRUCTIONS, 4),
        ([], "", 1),
    ):
        st = pipeline_state.WorkflowState(
            org="o",
            namespace="n",
            agent="a",
            session_id="s",
            messages=_turns(n),
            extra_tags=tags,
            extraction_instructions=instructions,
        )
        await mp._REGISTRY["loom.llm_extract"](st, {})
    assert seen == [
        {"sweep": False, "source": "coding"},
        {"sweep": False, "source": "coding"},  # a session capture of any length
        {"sweep": False, "source": "coding"},
        {"sweep": None, "source": ""},  # a longer replay keeps the auto gates
        {"sweep": None, "source": ""},  # a personal chat is untouched
    ]


@pytest.mark.asyncio
async def test_an_explicit_sweep_switch_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("server.memory.app.extract.extract_from_messages", _extract_spy(seen))

    async def _on(org, ns):
        return True

    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", _on)
    st = pipeline_state.WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        session_id="s",
        messages=_turns(1),
        extra_tags=["source:claude-code"],
    )
    await mp._REGISTRY["loom.llm_extract"](st, {})
    st = pipeline_state.WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        session_id="s",
        messages=_turns(1),
        extra_tags=["source:claude-code"],
        coverage_sweep=True,
    )
    await mp._REGISTRY["loom.llm_extract"](st, {})
    assert seen == [{"sweep": True, "source": "namespace"}, {"sweep": True, "source": "per_call"}]


# --- mined procedures from a trivial session -------------------------------------


@pytest.mark.asyncio
async def test_no_procedure_is_mined_from_a_short_session() -> None:
    from server.memory.app import trajectory_notes as tn

    class _NoCall:
        async def complete(self, *a, **k):
            raise AssertionError("the notes model must not be called")

    obs = [
        tn.Observation(
            memory_key=f"obs:s:{i}",
            kind="command_run",
            tool_name="Bash",
            narrative=f"ran step {i} of the test",
            error="",
            file_paths=(),
            created_at=None,
            valid_at=None,
        )
        for i in range(6)
    ]
    res = await tn.distill_notes(
        {"org": "o", "namespace": "n", "session_id": "s"}, obs, llm=_NoCall()
    )
    assert not res.procedure_written and res.llm_calls == 0
