"""The suggestion model's replies against labels a person gave.

Each file under fixtures/link_suggestions/recorded holds the rows of one prompt, the reply
the pinned suggestion model gave at its pinned effort, and the gold kinds and links. While
a case is `synthetic` its reply is hand-written, and the case checks only that the
validator keeps its gold. A recorded case counts toward the precision floor, and its
prompt must still hash to the one it was recorded on: a changed prompt, response format or
effort asks for a new recording. Recall is printed, not asserted.

Recording calls the model once a case, about $1 in all, and needs the owner's OK:

    python -m tests.unit.test_link_suggestions_recorded --record
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from server.memory.domain import link_suggestions as domain
from server.settings.catalog import ModelSettings

CASES_DIR = Path(__file__).parent / "fixtures" / "link_suggestions" / "recorded"
DEFAULT_MODEL = ModelSettings().memory_link_suggestions_model
# The fence nonce the prompts are rendered with; the digest reads any nonce as `NONCE`.
NONCE = "1a2b3c4d"
FLOOR = 0.80
STALE = "re-record (needs the owner's OK)"
_UNSET: dict[str, Any] = {
    "memory_id": "",
    "sha256": "",
    "kind": "",
    "status": "",
    "pending_kind": "",
    "pending_status": "",
    "user_id": "-",
    "session_id": "-",
    "held": False,
    "stage": "",
    "key_shared": False,
}

Item = tuple[str, ...]


def load() -> dict[str, dict[str, Any]]:
    return {p.stem: json.loads(p.read_text()) for p in sorted(CASES_DIR.glob("*.json"))}


CASES = load()


def _row(spec: Mapping[str, Any]) -> domain.PromptRow:
    """A row of a case; a new row's `tags` give who said it."""
    fields = dict(spec)
    tags = fields.pop("tags", [])
    said = domain.said_by_tag(tags) if fields["label"].startswith("N") else ""
    return domain.PromptRow(**{**_UNSET, "said_by": said, **fields})


def rows(case: Mapping[str, Any]) -> tuple[list[domain.PromptRow], list[domain.PromptRow]]:
    return [_row(r) for r in case["new_rows"]], [_row(r) for r in case["candidates"]]


def prompt(case: Mapping[str, Any]) -> tuple[str, str]:
    """The system and user turns the case's rows render to, under no operator policy."""
    new, candidates = rows(case)
    return domain.system_prompt(""), domain.render_prompt(new, candidates, nonce=NONCE)


def digest(case: Mapping[str, Any]) -> str:
    return domain.prompt_digest(*prompt(case), NONCE)


def stale(case: Mapping[str, Any]) -> str:
    """Why a recorded case no longer answers for the prompt; "" when it does."""
    return "" if case["synthetic"] or digest(case) == case["prompt_sha256"] else STALE


def kept(case: Mapping[str, Any]) -> set[Item]:
    """What the validator keeps of the case's reply, by label."""
    new, candidates = rows(case)
    labels = {r.key: r.label for r in (*new, *candidates)}
    valid = domain.validate(domain.parse_reply(case["reply"]), new, candidates)
    return {
        ("kind", p.memory.label, p.kind, p.status)
        if p.type == "kind"
        else ("link", labels[p.from_key], labels[p.to_key], p.relation)
        for p in valid.kept
    }


def gold(case: Mapping[str, Any]) -> set[Item]:
    return {("kind", k["row"], k["kind"], k["status"]) for k in case["gold"]["kinds"]} | {
        ("link", g["from"], g["to"], g["relation"]) for g in case["gold"]["links"]
    }


def _links(items: set[Item]) -> set[Item]:
    return {i for i in items if i[0] == "link"}


def test_the_cases_are_there() -> None:
    """Fails when a case named by a test below, or the negatives' share, goes missing."""
    for name in (
        "journey",
        "kafka_dropped_for_cost",
        "depends_on_a_requirement",
        "supersede_ledger_choice",
        "restated_not_replaced",
    ):
        assert name in CASES
    assert len(CASES) >= 25
    assert sum(c["negative"] for c in CASES.values()) >= 10


@pytest.mark.parametrize("name", [n for n, c in CASES.items() if c["synthetic"]])
def test_synthetic_cases_keep_their_gold(name: str) -> None:
    assert kept(CASES[name]) == gold(CASES[name])


def test_recorded_precision_at_least_0_80() -> None:
    """Fails when the recorded replies' kept suggestions fall under the precision floor."""
    recorded = [c for c in CASES.values() if not c["synthetic"]]
    found = [kept(c) for c in recorded]
    labelled = [gold(c) for c in recorded]
    hits = sum(len(k & g) for k, g in zip(found, labelled, strict=True))
    made = sum(len(k) for k in found)
    wanted = sum(len(g) for g in labelled)
    print(
        f"recorded cases {len(recorded)}/{len(CASES)}: precision "
        f"{hits / made if made else 1.0:.2f}, recall {hits / wanted if wanted else 1.0:.2f}"
    )
    assert made == 0 or hits / made >= FLOOR


def test_recorded_cases_name_the_default_model() -> None:
    """Fails when a case was recorded, or written, for another model or effort than the
    pass pins."""
    for name, case in CASES.items():
        assert case["model"] == DEFAULT_MODEL, name
        assert case["reasoning_effort"] == domain.REASONING_EFFORT, name


def test_no_refutes_for_a_cost_drop() -> None:
    case = CASES["kafka_dropped_for_cost"]
    assert not any(i[-1] == "refutes" for i in kept(case) | gold(case))


def test_negatives_have_no_links() -> None:
    for name, case in CASES.items():
        if case["negative"]:
            assert not _links(kept(case)) and not _links(gold(case)), name


def test_journey_gives_three_suggestions() -> None:
    """Fails when the journey's hypothesis, the refutation of it and the decision resting
    on it are not the three suggestions kept."""
    journey = kept(CASES["journey"])
    assert journey == {
        ("kind", "N1", "hypothesis", "open"),
        ("link", "N2", "N1", "refutes"),
        ("link", "S1", "N1", "depends_on"),
    }


def test_decision_rests_on_a_requirement() -> None:
    assert ("link", "N1", "S1", "depends_on") in kept(CASES["depends_on_a_requirement"])


def test_a_decision_that_says_it_replaces_another_supersedes_it() -> None:
    assert ("link", "N1", "S1", "supersedes") in kept(CASES["supersede_ledger_choice"])
    # A decision restated as before replaces nothing.
    restated = CASES["restated_not_replaced"]
    assert not any(i[-1] == "supersedes" for i in kept(restated) | gold(restated))


@pytest.mark.parametrize("name", list(CASES))
def test_prompt_digest_matches(name: str) -> None:
    assert not stale(CASES[name]), f"{name}: {STALE}"


def test_a_changed_prompt_asks_for_a_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a recorded case reads as current after the prompt changed."""
    case = dict(CASES["journey"], synthetic=False)
    case["prompt_sha256"] = digest(case)
    assert stale(case) == ""
    monkeypatch.setattr(domain, "PROMPT", domain.PROMPT + " Be brief.")
    assert stale(case) == STALE


def _reply_of(text: str) -> dict[str, Any]:
    """A reply's kinds and links; of a cut reply, its complete items."""
    from server.llm import json_text

    body = json_text.strip_code_fence(text)
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            return payload
    except ValueError:
        pass
    return {
        "kinds": json_text.salvage_objects(body, "kinds") or [],
        "links": json_text.salvage_objects(body, "links") or [],
    }


async def _record() -> None:
    """Ask the pinned model each case's prompt as the pass asks it, and store its reply."""
    from server.llm import customer
    from server.llm.fake import FakeLLMClient
    from server.memory.app import link_suggestions
    from server.observability.genai import llm_stage

    if link_suggestions._model() != DEFAULT_MODEL:
        raise SystemExit(f"the pass is set to {link_suggestions._model()}, not {DEFAULT_MODEL}")
    llm = link_suggestions._client()
    if isinstance(llm, FakeLLMClient):
        raise SystemExit(f"no key for {DEFAULT_MODEL}")
    spent = [0, 0]
    for path in sorted(CASES_DIR.glob("*.json")):
        case = json.loads(path.read_text())
        system, user = prompt(case)
        with customer.system(), llm_stage("link_suggestions"):
            reply = await link_suggestions._ask(llm, system, user, domain.MAX_OUTPUT_TOKENS)
            if link_suggestions._cut(reply):
                reply = await link_suggestions._ask(llm, system, user, 2 * domain.MAX_OUTPUT_TOKENS)
        spent[0] += reply.tokens_in
        spent[1] += reply.tokens_out
        case |= {
            "synthetic": False,
            "model": DEFAULT_MODEL,
            "provider_model": reply.model,
            "reasoning_effort": domain.REASONING_EFFORT,
            "prompt_version": domain.PROMPT_VERSION,
            "prompt_sha256": digest(case),
            "reply": _reply_of(reply.text),
        }
        path.write_text(json.dumps(case, indent=2, ensure_ascii=False) + "\n")
        print(f"{path.stem}: {len(kept(case) & gold(case))}/{len(kept(case))} kept in gold")
    print(f"tokens in {spent[0]}, out {spent[1]}")


if __name__ == "__main__":
    if sys.argv[1:] != ["--record"]:
        raise SystemExit("usage: python -m tests.unit.test_link_suggestions_recorded --record")
    asyncio.run(_record())
