"""Fake LLM client for unit tests and local dev — no network, deterministic.

Returns shaped JSON keyed off an anchor phrase in the system prompt, so the
extraction pipelines run end-to-end without a real LLM; falls back to a
synthesis marker otherwise.
"""

from __future__ import annotations

import ast
import json
import re
from typing import ClassVar

from server.llm import customer
from server.llm.client import LLMResult

_EXTRACTION_ANCHOR = "evidence-bound memory extractor"
# The assistant-rules block (server.memory.domain.extraction_prompts).
_AGENT_RULES_ANCHOR = "THE ASSISTANT'S OWN STANDING RULES"
# An assistant sentence the fake reads as a standing rule about itself.
_AGENT_RULE_RE = re.compile(r"^I (?:always|never) ")
_ASSISTANT_TURN_RE = re.compile(r"^\[(\d+):assistant[^\]]*\]\s*(.*)$", re.M)
# The user-corrections call's prompt, and the user turn the fake reads as a correction:
# "no, ...", "wrong, ...", "that's wrong, ..." (every turn it is shown answers an assistant
# turn), unless the rest is a bare refusal ("no, not now"), which says nothing about what
# is right.
_CORRECTIONS_ANCHOR = "USER CORRECTIONS IN A CODING SESSION"
_USER_TURN_RE = re.compile(r"^\[(\d+):user\]\s*(.*)$", re.M)
_CORRECTION_RE = re.compile(r"^(?:no|wrong|that's wrong)[,.!]?\s+(?P<i>.+)$", re.I)
_BARE_REFUSAL_RE = re.compile(r"^(?:not now|maybe later|skip (?:it|that|this)|thanks)\W*$", re.I)
_SHOWN_RE = re.compile(r"^\s+\[(\d+)\]\s", re.M)
_FENCE_RE = re.compile(r"<</?memory [^>]*>>")
_LONG_WORD_RE = re.compile(r"[a-z]{5,}")
_SCHEMA_ANCHOR = "extract one structured record"
_STAGE1_ANCHOR = "decide whether the source messages contain"
_STAGE2_ANCHOR = "decide which schema fields are CLEARLY mentioned"
_STAGE3_ANCHOR = "extract values for specific fields from source"
_PROFILE_ANCHOR = "You fill a structured profile of one user"
_PROFILE_PROP_RE = re.compile(r'^- "(?P<name>\w+)" \((?P<kind>[^)]*)\)', re.M)
_SCHEMA_FIELD_RE = re.compile(r'- "(?P<name>[^"]+)": (?P<type>\w+)')
_SCHEMA_ENUM_RE = re.compile(
    r'- "(?P<name>[^"]+)": one of \[(?P<values>[^\]]+)\]',
)
# Plain-arg form used in Stage 2/3 prompts:  - field_name: type_spec
_PLAIN_FIELD_RE = re.compile(r"-\s+(?P<name>\w+):\s+(?P<type>[\w\s]+)$", re.M)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
# A sentence end or a line break: the parts the fake decision answer is cut into.
_SENTENCE_OR_LINE_RE = re.compile(r"(?<=[.!?])\s+|\n")
# server.memory.domain.decision_extract's read prompt and its support check.
_DECISION_ANCHOR = "You read a design document and list the design decisions"
_SUPPORT_ANCHOR = "You check claims extracted from a design document"
_CLAIM_ID_RE = re.compile(r'"id": "(\d+\.[a-z]\d*)"')
# server.knowledge.domain.answer_plan's plan prompt: the fake's plan counts the rows.
_PLAN_ANCHOR = "You turn a question about tabular datasets into a calculation plan"
_STORED_ID_RE = re.compile(r'\{"id": "([^"]+)", "statement"')
_SECTION_RE = re.compile(
    r"^\[section: (?P<name>[^\]]*)\]\n\n(?P<body>.*?)(?=\n\n\[section: |\Z)", re.M | re.S
)
_CAMEL_RE = re.compile(r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*\b")
# server.memory.app.consolidate's merge prompt, and one entry line of its user text.
_MERGE_ANCHOR = "You merge several memories about the same subject"
_MERGE_ENTRY_RE = re.compile(r"^\s*\[\d+\] key=(?P<key>.+?), value=(?P<value>.+)$", re.M)


def _merged(user: str) -> dict[str, str]:
    """The entries of a merge prompt as one memory: the first entry's key behind
    `merged_`, and every entry's value once, in order, joined by one space, so the
    merged text keeps each value a source states."""
    keys: list[str] = []
    values: list[str] = []
    for m in _MERGE_ENTRY_RE.finditer(user):
        try:
            key, value = ast.literal_eval(m["key"]), ast.literal_eval(m["value"])
        except (ValueError, SyntaxError):
            continue  # not an entry line
        keys.append(str(key))
        if str(value) not in values:
            values.append(str(value))
    if not keys:
        return {}
    return {"canonical_key": "merged_" + keys[0], "canonical_value": " ".join(values)}


def _decisions_from_sections(user: str) -> dict[str, object]:
    """One decision per section of two sentences or lines or more: the first sentence or
    line as the outcome and its quote, the next as the reason and its quote."""
    out: list[dict[str, object]] = []
    for m in _SECTION_RE.finditer(user):
        body = m["body"].strip()
        parts = [p.strip() for p in _SENTENCE_OR_LINE_RE.split(body) if p.strip()]
        if len(parts) < 2 or not all(re.search(r"[^\W\d_]", p) for p in parts[:2]):
            continue
        first, second = parts[0], parts[1]
        out.append(
            {
                "category": "design:fake",
                "scenario": m["name"],
                "outcome": first[:120],
                "evidence": [first],
                "reasons": [{"text": second, "evidence": [second]}],
                "rejected": [],
                "is_constraint": False,
                "stage": "decided",
                "mentions": _CAMEL_RE.findall(f"{first} {second}"),
            }
        )
    return {"decisions": out}


def _support_verdicts(user: str) -> dict[str, object]:
    """Every claim supported, every stored decision still stated and restated by none."""
    claims = [{"id": i, "why": "fake", "supported": True} for i in _CLAIM_ID_RE.findall(user)]
    stored = [
        {"id": i, "why": "fake", "still_stated": True, "same_as": None}
        for i in _STORED_ID_RE.findall(user)
    ]
    return {"claims": claims, "stored": stored}


def _synthesize_typed_record(system: str, user: str) -> dict[str, object]:
    """Parse the schema field list out of the typed-extraction prompt and
    fill it with type-appropriate stub values derived from the user
    prompt where possible."""
    # Enum fields parsed first so they shadow same-named non-enum matches.
    enum_fields: dict[str, list[str]] = {
        m["name"]: [v.strip(' "') for v in m["values"].split(",")]
        for m in _SCHEMA_ENUM_RE.finditer(system)
    }
    fields = {
        m["name"]: m["type"]
        for m in _SCHEMA_FIELD_RE.finditer(system)
        if m["name"] not in enum_fields
    }
    user_words = re.findall(r"[A-Za-z]+", user)[:8]
    user_numbers = re.findall(r"\d+(?:\.\d+)?", user)
    record: dict[str, object] = {}
    # First allowed value occurring in the user prompt; fallback to first allowed.
    for name, allowed in enum_fields.items():
        chosen = next(
            (v for v in allowed if v.lower() in user.lower()),
            allowed[0],
        )
        record[name] = chosen
    for name, type_name in fields.items():
        if type_name == "string":
            for word in user_words:
                if word.lower() in name.lower() or name.lower() in word.lower():
                    record[name] = word
                    break
            else:
                record[name] = user_words[0] if user_words else ""
        elif type_name == "integer":
            record[name] = int(float(user_numbers[0])) if user_numbers else 0
        elif type_name == "number":
            record[name] = float(user_numbers[0]) if user_numbers else 0.0
        elif type_name == "boolean":
            record[name] = bool(user_numbers)
        else:
            record[name] = ""
    entities = [w.lower() for w in re.findall(r"\b[A-Z][a-z]+\b", user)][:6]
    return {"record": record, "entities": entities}


def _agent_rules(user: str) -> list[dict[str, object]]:
    """Under the assistant-rules block: each current assistant sentence that
    opens "I always" / "I never", as an `about: "agent"` fact."""
    current = user.split("current_messages (extract from these):")[-1]
    rules: list[dict[str, object]] = []
    for m in _ASSISTANT_TURN_RE.finditer(current):
        for sentence in _SENTENCE_SPLIT_RE.split(m.group(2).strip()):
            sentence = sentence.strip()
            if not _AGENT_RULE_RE.match(sentence):
                continue
            words = re.findall(r"[a-zA-Z]+", sentence.lower())[1:5]
            rules.append(
                {
                    "key": "assistant_rule_" + "_".join(words),
                    "value": "Assistant rule: " + sentence,
                    "about": "agent",
                    "source_message_indices": [int(m.group(1))],
                    "evidence": sentence,
                }
            )
    return rules


def _fill_profile(system: str, user: str) -> dict[str, object]:
    """Fill each listed property from the newest fact line that names it (the
    property name with `_` read as a space), null when none does."""
    facts = [re.sub(r"^- \[[^\]]*\]\s*", "", line).strip() for line in user.splitlines()]
    out: dict[str, object] = {}
    for m in _PROFILE_PROP_RE.finditer(system):
        name, kind = m["name"], m["kind"]
        hits = [f.rstrip(".") for f in facts if name.replace("_", " ").lower() in f.lower()]
        numbers = re.findall(r"-?\d+(?:\.\d+)?", hits[-1]) if hits else []
        if not hits:
            out[name] = None
        elif kind.startswith("array"):
            out[name] = hits
        elif kind.startswith("integer"):
            out[name] = int(float(numbers[-1])) if numbers else None
        elif kind.startswith("number"):
            out[name] = float(numbers[-1]) if numbers else None
        elif kind.startswith("boolean"):
            out[name] = True
        else:
            out[name] = hits[-1]
    return out


def _extract_facts_from_user_prompt(
    user: str, *, agent_rules: bool = False
) -> dict[str, list[dict[str, object]]]:
    """Synthesize a few plausible facts from the messages body so tests
    can assert on a non-empty round-trip. Picks the first 3 sentences
    that look declarative; with `agent_rules`, the assistant's "I always" /
    "I never" sentences come back as rules instead."""
    rules = _agent_rules(user) if agent_rules else []
    facts: list[dict[str, object]] = list(rules)
    rule_sentences = {str(f["evidence"]).rstrip(".") for f in rules}
    seen: set[str] = set()
    # User prompt is "[role] content\n..." — strip role tags before splitting.
    stripped = re.sub(r"\[[^\]]+\]\s*", "", user).strip()
    for sentence in _SENTENCE_SPLIT_RE.split(stripped):
        sentence = sentence.strip().rstrip(".")
        if len(sentence) < 8 or sentence in rule_sentences:
            continue
        words = re.findall(r"[a-zA-Z]+", sentence.lower())[:4]
        if not words:
            continue
        key = "_".join(words)
        if key in seen:
            continue
        seen.add(key)
        entities_raw = re.findall(r"\b[A-Z][a-z]+\b", sentence)
        entities = list(dict.fromkeys(e.lower() for e in entities_raw))[:6]
        facts.append(
            {
                "key": key,
                "value": sentence + ".",
                "tags": ["fake-extracted"],
                "entities": entities,
            }
        )
        if len(facts) == 3 + len(rules):
            break
    return {"facts": facts}


def _shown(user: str) -> list[tuple[int, str]]:
    """The existing memories in the prompt: each index with its text, lower-cased."""
    shown = user.partition("user_turns (")[0].partition("existing_memories")[2]
    parts = _SHOWN_RE.split(shown)
    return [
        (int(idx), _FENCE_RE.sub(" ", body).lower())
        for idx, body in zip(parts[1::2], parts[2::2], strict=True)
    ]


def _stated(user: str, said: str) -> int | None:
    """The index of the first existing memory in the prompt that holds `said` whole;
    None when none does."""
    want = " ".join(said.lower().split())
    return next((idx for idx, body in _shown(user) if want in " ".join(body.split())), None)


def _contradicted(user: str, said: str, stated: int | None) -> int | None:
    """The index of the first existing memory in the prompt, other than the one stating
    `said`, that shares a word of five or more letters with it; None when none does."""
    words = set(_LONG_WORD_RE.findall(said.lower()))
    for idx, body in _shown(user):
        if idx != stated and words & set(_LONG_WORD_RE.findall(body)):
            return idx
    return None


def _user_corrections(user: str) -> list[dict[str, object]]:
    """One correction per user turn shown that starts "no", "wrong" or "that's wrong" and
    says more than a bare refusal: its subject the first three words of the rest, the first
    existing memory that holds the rest whole as the one stating it, and the first other
    existing memory it shares a long word with as the one it contradicts."""
    out: list[dict[str, object]] = []
    for m in _USER_TURN_RE.finditer(user.partition("user_turns (")[2]):
        said = _CORRECTION_RE.match(m[2].strip())
        if said is None:
            continue
        rest = said["i"].strip()
        if _BARE_REFUSAL_RE.match(rest):
            continue
        words = re.findall(r"[a-z0-9]+", rest.lower())[:3]
        stated = _stated(user, rest)
        out.append(
            {
                "turn": int(m[1]),
                "subject": "_".join(words),
                "claim": None,
                "instruction": rest,
                "contradicts": _contradicted(user, rest, stated),
                "stated_by": stated,
            }
        )
    return out


class FakeLLMClient:
    # The module that reports this client's usage (usage meter); "": it sends no provider
    # request.
    usage_reporter: ClassVar[str] = ""
    provider = "fake"

    def __init__(self, model: str = "fake-echo-1") -> None:
        self.model = model

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, str] | None = None,
        temperature: float | None = 0.0,
    ) -> LLMResult:
        # As a metered provider would: a path that names no customer fails in tests.
        await customer.require()
        # response_format and temperature are no-ops — the anchors already return valid JSON.
        if _STAGE1_ANCHOR in system:
            # Detection stage: assume present so downstream stages run.
            synthesized = '{"present": true}'
        elif _STAGE2_ANCHOR in system:
            # Field-detection stage: return every schema field as detected.
            fields = [m["name"] for m in _PLAIN_FIELD_RE.finditer(system)]
            synthesized = json.dumps({"fields": fields})
        elif _STAGE3_ANCHOR in system or _SCHEMA_ANCHOR in system:
            synthesized = json.dumps(_synthesize_typed_record(system, user))
        elif "Draft one metric definition from the evidence supplied as JSON data." in system:
            synthesized = json.dumps(
                {
                    "term": "Example metric",
                    "aliases": [],
                    "body": "Metric described by the supplied evidence.",
                }
            )
        elif _PROFILE_ANCHOR in system:
            synthesized = json.dumps(_fill_profile(system, user))
        elif _DECISION_ANCHOR in system:
            synthesized = json.dumps(_decisions_from_sections(user))
        elif _SUPPORT_ANCHOR in system:
            synthesized = json.dumps(_support_verdicts(user))
        elif _MERGE_ANCHOR in system:
            synthesized = json.dumps(_merged(user))
        elif _PLAN_ANCHOR in system:
            synthesized = json.dumps({"plan": {"aggregates": [{"fn": "count", "name": "rows"}]}})
        elif _CORRECTIONS_ANCHOR in system:
            synthesized = json.dumps({"user_corrections": _user_corrections(user)})
        elif _EXTRACTION_ANCHOR in system:
            payload = _extract_facts_from_user_prompt(
                user, agent_rules=_AGENT_RULES_ANCHOR in system
            )
            synthesized = json.dumps(payload)
        else:
            body = user[:200].replace("\n", " ").strip()
            synthesized = f"[fake-synthesis: {self.model}] {body}"
        return LLMResult(
            text=synthesized,
            tokens_in=len(user) // 4,  # rough char-count → token approximation
            tokens_out=len(synthesized) // 4,
            provider=self.provider,
            model=self.model,
        )
