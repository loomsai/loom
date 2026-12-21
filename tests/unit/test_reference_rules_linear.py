"""Each reference rule here finishes a 1 MiB adversarial input within 100 ms of CPU
time, timed `untraced`, so neither a test running beside it nor coverage's tracer
counts: the shipped rules, every profile sample's rules, backtracking-prone patterns,
patterns that stress RE2's DFA and a rule whose exclusions sit at their bounds, over the
inputs of tests/fixtures/links/adversarial_re2.py. The bound holds on the machine it was
set on; a runner slower at a fixed scan written without reference rules, by its hardware
or its load, scales it by as much. RE2 is linear in the input for any program; the
program bound, the match bound and the scan budget keep the constant small. A pattern
whose DFA outgrows its memory bound runs on RE2's NFA instead, still linear but slower
(docs/architecture/links.md#linear-time), so the 100 ms bound holds for these rules, not
for every rule, and the fallback case is checked for linear growth instead. The timed
runs are not recorded by coverage; tests/unit/test_reference_rules.py covers the same
code on small inputs."""

from __future__ import annotations

import itertools
import json
import time
from pathlib import Path

import pytest
import re2

from server.knowledge.domain import reference_rules as rr
from tests.fixtures.links import adversarial_re2
from tests.unit.code_fixtures import assert_linear, untraced

SAMPLES = Path(__file__).resolve().parents[1] / "fixtures" / "links" / "profile_samples"
BOUND_S = 0.1
# `_reference_scan`'s CPU seconds on the machine BOUND_S was set on (arm64, CPython 3.12),
# where the slowest pair took about half the bound.
REFERENCE_S = 0.0126
_ABSENT = re2.compile(r"[xy]z")
_NUMBER = re2.compile(r"#(\d+)")
CONTEXT = rr.MatchContext(container={"owner": "acme", "repo": "widgets"}, highest_known=100)


def _rule(rule_id: str, pattern: str) -> rr.ReferenceRule:
    """`pattern` as the reference, each match a link."""
    return rr.ReferenceRule.model_validate(
        {
            "id": rule_id,
            "pattern": f"(?P<value>{pattern})",
            "address": {"template": "ref://{value}", "context": "none"},
            "output": [{"type": "link", "relation": "references"}],
        }
    )


def _cpu(c: rr.Compiled, text: str) -> float:
    """This process's CPU seconds for one scan of `text`, its structure read included."""
    started = time.process_time()
    rr.match(c, rr.prepare(text), CONTEXT, rr.Budget(500, 2_000))
    return time.process_time() - started


def _reference_scan() -> float:
    """CPU seconds of a fixed scan shaped like a rule's, written without reference
    rules: RE2 reads 1 MiB for text it lacks, then the groups of 2,000 numbers."""
    text = adversarial_re2.inputs()["bare_numbers"]
    started = time.process_time()
    _ABSENT.search(text)
    for m in itertools.islice(_NUMBER.finditer(text), 2_000):
        m.group(1)
    return time.process_time() - started


def _rules() -> list[rr.ReferenceRule]:
    rules = list(rr.default_rules())
    for path in sorted(SAMPLES.glob("*.json")):
        extractors = json.loads(path.read_text(encoding="utf-8"))["profile"]["extractors"]
        rules += [rr.ReferenceRule.model_validate(e) for e in extractors if "default" not in e]
    rules += [_rule(f"adversarial_{i}", p) for i, p in enumerate(adversarial_re2.PATTERNS)]
    return rules


def _stress_rules() -> list[rr.ReferenceRule]:
    """The DFA patterns wrapped as rules, and a rule whose negative patterns and
    negation window are at their bounds."""
    rules = [_rule(f"dfa_{i}", p) for i, p in enumerate(adversarial_re2.DFA_PATTERNS)]
    rules.append(
        rr.ReferenceRule.model_validate(
            {
                "id": "full_exclusions",
                "pattern": r"#(?P<value>\d+)",
                "case_sensitive": False,
                "address": {"template": "ref://{value}", "context": "none"},
                "exclusions": {
                    "negative_patterns": list(adversarial_re2.NEGATIVE_PATTERNS),
                    "negation_window": {
                        "terms": list(adversarial_re2.NEGATION_TERMS),
                        "window_chars": 200,
                    },
                },
                "output": [{"type": "link", "relation": "references"}],
            }
        )
    )
    return rules


STRESS = _stress_rules()
RULES = _rules() + STRESS


@pytest.mark.parametrize("name", sorted(adversarial_re2.inputs()))
@pytest.mark.parametrize("r", RULES, ids=lambda r: r.id)
def test_a_rule_finishes_a_mebibyte_within_the_bound(r: rr.ReferenceRule, name: str) -> None:
    text = adversarial_re2.inputs()[name]
    assert len(text) == adversarial_re2.SIZE
    c = rr.compile(r, context_fields=frozenset(CONTEXT.container))
    with untraced():
        best = min(_cpu(c, text) for _ in range(3))
        reference = min(_reference_scan() for _ in range(3))
    bound = BOUND_S * max(1.0, reference / REFERENCE_S)
    assert best <= bound, f"{r.id} on {name}: {best * 1000:.0f} ms of {bound * 1000:.0f} ms"


def test_a_pattern_whose_dfa_falls_back_grows_linearly() -> None:
    # Past the 100 ms bound on 1 MiB, but a quarter of the input costs about a quarter.
    c = rr.compile(_rule("dfa_fallback", adversarial_re2.DFA_FALLBACK))
    text = adversarial_re2.inputs()["random_ab"]
    assert_linear(lambda n: _cpu(c, text[:n]), adversarial_re2.SIZE // 4, adversarial_re2.SIZE)


def test_every_shipped_rule_compiles_below_the_program_bound() -> None:
    for r in rr.default_rules():
        assert rr.compile(r, context_fields=frozenset(CONTEXT.container)).regex.programsize < (
            rr.PROGRAM_SIZE_MAX
        )


def test_the_stress_rules_sit_near_the_program_bound() -> None:
    # Near the bound, or the stress rules would not show what the bound allows.
    floor = rr.PROGRAM_SIZE_MAX * 9 // 10
    dfa, _, negatives = (rr.compile(r) for r in STRESS)
    assert floor < dfa.regex.programsize <= rr.PROGRAM_SIZE_MAX
    assert floor < negatives.negative.ProgramSize() <= rr.PROGRAM_SIZE_MAX
