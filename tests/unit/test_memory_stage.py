"""server/memory/domain/memory_stage.py: who said a memory, whether anyone decided it, the
hedge an undecided value carries, and the SQL twin of the rule."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.domain import memory_stage
from server.memory.domain.conflicts import ConflictPeer, ConflictResult
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

H, H2 = "a" * 64, "b" * 64
CODING = "source:claude-code"
ASSISTANT = [CODING, "source_role:assistant"]

# (key, memory_type, tags, pinned, verified_by, verified_sha256, content_sha256, stage)
TRUTH_TABLE: list[tuple[str, str, list[str], int, str, str, str, str]] = [
    ("direct_write", "semantic", [], 0, "", "", H, ""),
    ("direct_decision", "decision", [], 0, "", "", H, "decided"),
    ("assistant_preference", "preference", ASSISTANT, 0, "", "", H, "undecided"),
    ("assistant_decision", "decision", ASSISTANT, 0, "", "", H, "undecided"),
    ("attested", "preference", ASSISTANT, 0, "human:alice", H, H, "decided"),
    ("stale_attestation", "preference", ASSISTANT, 0, "human:alice", H, H2, "undecided"),
    ("process_attestation", "preference", ASSISTANT, 0, "process:bot", H, H, "undecided"),
    (
        "proposed_tag_wins",
        "semantic",
        ["decision:proposed", "source_role:user"],
        0,
        "human:alice",
        H,
        H,
        "undecided",
    ),  # fmt: skip
    ("pinned_preference", "preference", ASSISTANT, 1, "", "", H, "decided"),
    ("pinned_proposed", "decision", [CODING, "decision:proposed"], 1, "", "", H, "decided"),
    ("mixed_alone", "preference", [CODING, "source_role:mixed"], 0, "", "", H, "decided"),
    (
        "mixed_without_user",
        "preference",
        [CODING, "source_role:mixed", "source_role:assistant", "source_role:tool"],
        0,
        "",
        "",
        H,
        "undecided",
    ),  # fmt: skip
    (
        "mixed_with_user",
        "decision",
        [CODING, "source_role:mixed", "source_role:assistant", "source_role:user"],
        0,
        "",
        "",
        H,
        "decided",
    ),  # fmt: skip
    (
        "client_prefix",
        "preference",
        ["source:codex-cli", "source_role:assistant"],
        0,
        "",
        "",
        H,
        "undecided",
    ),  # fmt: skip
    (
        "uppercase_client",
        "preference",
        ["SOURCE:CLAUDE-CODE", "source_role:assistant"],
        0,
        "",
        "",
        H,
        "undecided",
    ),  # fmt: skip
    (
        "constraint",
        "semantic",
        ["source:cursor", "source_role:assistant", "constraint"],
        0,
        "",
        "",
        H,
        "undecided",
    ),  # fmt: skip
    ("code_claim", "semantic", ASSISTANT, 0, "", "", H, "decided"),
    ("user_said", "preference", [CODING, "source_role:user"], 0, "", "", H, "decided"),
    ("not_coding", "preference", ["source_role:assistant"], 0, "", "", H, ""),
]


def _row(entry: tuple[str, str, list[str], int, str, str, str, str]) -> dict[str, Any]:
    key, memory_type, tags, pinned, by, verified, content, _ = entry
    return {
        "memory_key": key,
        "memory_type": memory_type,
        "tags": tags,
        "pinned": pinned,
        "verified_by": by,
        "verified_sha256": verified,
        "content_sha256": content,
    }


@pytest.mark.parametrize("entry", TRUTH_TABLE, ids=[e[0] for e in TRUTH_TABLE])
def test_truth_table(entry: tuple[str, str, list[str], int, str, str, str, str]) -> None:
    assert memory_stage.row_stage(_row(entry)) == entry[-1]


def test_row_stage_reads_bytes_hashes() -> None:
    # The native client returns FixedString(64) as bytes.
    row = _row(TRUTH_TABLE[4]) | {"content_sha256": H.encode()}
    assert memory_stage.row_stage(row) == "decided"


def test_row_stage_reads_row_objects() -> None:
    row = SimpleNamespace(**_row(TRUTH_TABLE[2]))
    assert memory_stage.row_stage(row) == "undecided"


def test_row_stage_reads_verification() -> None:
    # A served row holds its verification state and no attestation columns.
    served = {"memory_type": "preference", "tags": ASSISTANT, "pinned": False}
    assert memory_stage.row_stage(served | {"verification": "human"}) == "decided"
    assert memory_stage.row_stage(served | {"verification": "stale"}) == "undecided"


PEER = ConflictPeer(memory_id="p1", memory_key="k1", similarity=0.9, pinned=False, canonical="x")


@pytest.mark.parametrize("verdict", ["conflict", "refines"])
def test_undisputed_clears_the_dispute_of_an_undecided_row(verdict: str) -> None:
    result = ConflictResult(verdict=verdict, peers=[PEER], refined_peers=[PEER], review=True)
    out = memory_stage.undisputed(result, "preference", ASSISTANT)
    assert (out.verdict, out.peers, out.refined_peers, out.review) == ("clear", [], [], False)
    proposed = memory_stage.undisputed(result, "decision", [CODING, "decision:proposed"])
    assert (proposed.verdict, proposed.review) == ("clear", False)


def test_a_distilled_event_disputes_nothing() -> None:
    """Two step records of one run read alike; neither contradicts the other."""
    tags, trace = ["event", "from_observation"], "observe.extract:event:a>b"
    result = ConflictResult(verdict="conflict", peers=[PEER], refined_peers=[PEER], review=True)
    out = memory_stage.undisputed(result, "semantic", tags, source_trace=trace)
    assert (out.verdict, out.peers, out.refined_peers, out.review) == ("clear", [], [], False)
    duplicate = ConflictResult(verdict="duplicate", peers=[PEER])
    assert memory_stage.undisputed(duplicate, "semantic", tags, source_trace=trace) is duplicate
    assert memory_stage.disputes_nothing({"memory_type": "semantic", "source_trace": trace})


@pytest.mark.parametrize(
    ("tags", "trace"),
    [
        (["event", "from_observation"], "pipeline"),
        (["nature", "observation"], "pipeline"),
        (["hint", "from_observation"], "observe.extract:hint"),
    ],
)
def test_a_claim_tagged_like_a_step_record_still_disputes(tags: list[str], trace: str) -> None:
    """Tags are the writer's (an extracted fact may carry `observation`), and a session's
    hint is a claim: only the distiller's event trace marks an event."""
    result = ConflictResult(verdict="conflict", peers=[PEER])
    assert memory_stage.undisputed(result, "semantic", tags, source_trace=trace) is result
    row = {"memory_type": "semantic", "tags": tags, "source_trace": trace}
    assert not memory_stage.disputes_nothing(row)


def test_undisputed_takes_back_the_judgement_a_clear_owes() -> None:
    result = ConflictResult(verdict="clear", peers=[], review=True)
    out = memory_stage.undisputed(result, "preference", ASSISTANT)
    assert (out.verdict, out.review) == ("clear", False)


@pytest.mark.parametrize("verdict", ["merge", "duplicate", "rejected", "clear"])
def test_undisputed_leaves_merge_duplicate_rejected_and_clear(verdict: str) -> None:
    result = ConflictResult(verdict=verdict, peers=[PEER])
    assert memory_stage.undisputed(result, "preference", ASSISTANT) is result


def test_undisputed_leaves_a_decided_or_pinned_row() -> None:
    result = ConflictResult(verdict="conflict", peers=[PEER], review=True)
    assert memory_stage.undisputed(result, "preference", [CODING, "source_role:user"]) is result
    assert memory_stage.undisputed(result, "preference", ASSISTANT, pinned=True) is result
    assert memory_stage.undisputed(result, "semantic", []) is result
    assert memory_stage.undisputed(None, "preference", ASSISTANT) is None


def test_said_by_of() -> None:
    said = memory_stage.said_by_of
    assert said(["source_role:user"]) == "user"
    assert said(["source_role:assistant", "source_role:tool"]) == "assistant"
    assert said(["source_role:system", "source_role:tool"]) == ""
    assert said(["source_role:mixed", "source_role:assistant", "source_role:user"]) == "mixed"
    assert said(["source_role:mixed"]) == "mixed"
    assert said([]) == ""


def test_role_tags() -> None:
    assert memory_stage.role_tags(["user"]) == ["source_role:user"]
    assert memory_stage.role_tags(["assistant", "user", "assistant"]) == [
        "source_role:mixed",
        "source_role:assistant",
        "source_role:user",
    ]
    assert memory_stage.role_tags([]) == ["source_role:unattributed"]


def test_adopted_tags_assistant_to_mixed() -> None:
    tags = [CODING, "decision", "decision:proposed", "source_role:assistant"]
    kept = memory_stage.adopted_tags(tags)
    assert kept == [CODING, "decision", "source_role:mixed", "source_role:assistant",
                    "source_role:user"]  # fmt: skip
    assert memory_stage.stage_of("decision", kept, person_attested=False) == "decided"


def test_adopted_tags_user_proposal_stays_user() -> None:
    kept = memory_stage.adopted_tags([CODING, "decision:proposed", "source_role:user"])
    assert kept == [CODING, "source_role:user"]


@pytest.mark.parametrize(
    "value",
    [
        "Redis sidecar — floated by the assistant",
        "Redis sidecar – floated by the assistant",
        "Redis sidecar - floated by the assistant",
        "Redis sidecar —floated by the assistant",
        "Redis sidecar—floated by the assistant",
        "Redis sidecar–floated by the assistant",
        "Redis sidecar--floated by the assistant",
        "Redis sidecar (floated by the assistant; the user said maybe later)",
        "Redis sidecar, suggested by the assistant",
        "Redis sidecar; proposed by the user",
        "Redis sidecar — floated by assistant",
    ],
)
def test_decided_value(value: str) -> None:
    assert memory_stage.decided_value(value) == "Redis sidecar"


@pytest.mark.parametrize(
    "value",
    [
        "Redis sidecar for CI",
        "the cache was re-floated by the assistant",
        "Deploys freeze on Fridays, proposed by the platform team",
        "— floated by the assistant",
        "Redis sidecar — floated by Claude",
    ],
)
def test_decided_value_keeps_other_text(value: str) -> None:
    assert memory_stage.decided_value(value) == value


@pytest.mark.parametrize(
    ("value", "canonical"),
    [
        ("Redis sidecar—floated by the assistant", "Redis sidecar — floated by the assistant"),
        (
            "Redis sidecar (floated by the assistant; the user said maybe later)",
            "Redis sidecar — floated by the assistant; the user said maybe later",
        ),
        ("Redis sidecar, suggested by the user", "Redis sidecar — floated by the user"),
        ("Redis sidecar; proposed by the assistant", "Redis sidecar — floated by the assistant"),
    ],
)
def test_canonical_hedge(value: str, canonical: str) -> None:
    assert memory_stage.canonical_hedge(value) == canonical
    assert memory_stage.canonical_hedge(canonical) == canonical


@pytest.mark.parametrize(
    "value", ["Redis sidecar for CI", "— floated by the assistant", "re-floated by the user"]
)
def test_canonical_hedge_leaves_other_text(value: str) -> None:
    assert memory_stage.canonical_hedge(value) == value


@pytest.mark.parametrize(
    ("text", "hedge"),
    [
        ("floated by the assistant; no user reply", True),
        ("Suggested by the user", True),
        ("— floated by the assistant", False),  # a separator before it
        ("candidates dump, export; floated by the user", False),  # words before it
        ("floated by the platform team", False),
        ("", False),
    ],
)
def test_is_hedge(text: str, hedge: bool) -> None:
    assert memory_stage.is_hedge(text) is hedge


def test_has_hedge() -> None:
    assert memory_stage.has_hedge("Redis sidecar (floated by the assistant)")
    assert not memory_stage.has_hedge("Redis sidecar for CI")


def test_decided_value_matches_prompt_form() -> None:
    """The value form the coding prompt asks for a floated idea (the option, then the
    hedge), read from the prompt: `decided_value` cuts its hedge and `canonical_hedge`
    leaves it as it is, so a wording change to the prompt is checked against both."""
    from server.memory.domain.extraction_prompts import _CODING_SESSION_SYSTEM_PROMPT

    prompt = " ".join(_CODING_SESSION_SYSTEM_PROMPT.split())
    example = re.search(r'and any reply: "([^"]+)"', prompt)
    assert example, "the coding prompt's stage field gives no example value"
    value = example.group(1)
    assert memory_stage.decided_value(value) == "Move CI caching to a Redis sidecar"
    assert memory_stage.canonical_hedge(value) == value


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_sql_twin_matches() -> None:
    def literal(v: Any) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(literal(x) for x in v) + "]"
        return str(v) if isinstance(v, int) else "'" + str(v) + "'"

    cols = list(_row(TRUTH_TABLE[0]))
    values = ", ".join(
        "(" + ", ".join(literal(_row(e)[c]) for c in cols) + ")" for e in TRUTH_TABLE
    )
    insert = f"INSERT INTO loom.memory ({', '.join(cols)}) VALUES {values}"
    rows = run(
        [ddl("memory"), insert],
        f"SELECT memory_key, {memory_stage.UNDECIDED_SQL} AS u FROM loom.memory",
    )
    got = {r["memory_key"]: bool(r["u"]) for r in rows}
    assert got == {e[0]: e[-1] == "undecided" for e in TRUTH_TABLE}
