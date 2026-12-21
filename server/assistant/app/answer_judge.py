"""The online answer judge's inputs and the fingerprint over them.

The judge grades a finished assistant answer one criterion at a time, blind to who
asked and to which model answered. Every text, bound and rule a judge call uses is
package data beside this module, so the fingerprint over those files, the judge's model
and its two budgets names the judge exactly:

- `answer_judge_prompt.md`: the system prompt, sent verbatim, then a blank line;
- `answer_judge_rubric.md`: one `## <criterion>` section per criterion, sent after the
  prompt in that criterion's call;
- `answer_judge_user.json`: the user message's template, the excerpt format and the
  bounds on the question and the excerpts;
- `answer_judge_scoring.json`: the rule that reads a verdict from a reply, and the
  ordered rules that map the scored criteria's verdicts to a label.

The files are read once per process: they are constants of the build. The model and the
budgets are read at each call, so a settings change takes effect at the next refresh.
The Markdown is digested as bytes, which is what the model reads; the JSON as canonical
JSON, so a formatter never changes the fingerprint.
"""

from __future__ import annotations

import functools
import itertools
import json
import re
import string
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from server.observability.judge_trust import (
    JudgeConfig,
    file_digest,
    fingerprint,
    json_digest,
    text_digest,
)
from server.settings import settings
from server.settings.budgets import llm_max_tokens

PROMPT_PATH = Path(__file__).with_name("answer_judge_prompt.md")
RUBRIC_PATH = Path(__file__).with_name("answer_judge_rubric.md")
USER_PATH = Path(__file__).with_name("answer_judge_user.json")
SCORING_PATH = Path(__file__).with_name("answer_judge_scoring.json")

CRITERIA: Final = ("supported", "answers_question", "conclusion_first")  # one call each
VERDICTS: Final = ("yes", "no", "unknown")
LABELS: Final = ("correct", "partly_correct", "wrong", "unknown")

_VERSION = 1
_HEADING = re.compile(r"^## (\S+)[ \t]*$", re.MULTILINE)
# What stands between the prompt and a rubric section: one blank line.
_SECTION_BREAK = "\n\n"
# The user file's keys, and the fields each of its two templates fills.
_USER_KEYS = frozenset(
    {"version", "template", "excerpt", "separator", "question_chars", "excerpts", "excerpt_chars"}
)
_TEMPLATE_FIELDS = {"template": {"question", "answer", "evidence"}, "excerpt": {"n", "text"}}
_BOUNDS = ("question_chars", "excerpts", "excerpt_chars")
_SCORING_KEYS = frozenset({"version", "scored", "reported", "reply", "rules"})


@dataclass(frozen=True, slots=True)
class JudgeFiles:
    prompt: str  # answer_judge_prompt.md, without its trailing newline
    rubrics: Mapping[str, str]  # criterion -> its section of the rubric, heading included

    def system_for(self, criterion: str) -> str:
        """The system text of one criterion's call: the prompt, a blank line, that
        criterion's rubric section. KeyError for a name outside CRITERIA."""
        return self.prompt + _SECTION_BREAK + self.rubrics[criterion]


@functools.cache
def judge_files() -> JudgeFiles:
    """The prompt and the rubric split into its sections. ValueError unless the rubric
    holds exactly one section per criterion of CRITERIA."""
    rubric = RUBRIC_PATH.read_text(encoding="utf-8")
    heads = list(_HEADING.finditer(rubric))
    names = [m.group(1) for m in heads]
    if sorted(names) != sorted(CRITERIA):
        raise ValueError(
            f"{RUBRIC_PATH.name}: sections {names}, expected one per criterion of {CRITERIA}"
        )
    ends = [m.start() for m in heads[1:]] + [len(rubric)]
    rubrics = {
        m.group(1): rubric[m.start() : end].strip() for m, end in zip(heads, ends, strict=True)
    }
    return JudgeFiles(PROMPT_PATH.read_text(encoding="utf-8").rstrip(), rubrics)


def _load(path: Path, keys: frozenset[str]) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) != keys:
        got = sorted(value) if isinstance(value, dict) else type(value).__name__
        raise ValueError(f"{path.name}: keys {got}, expected {sorted(keys)}")
    if type(value["version"]) is not int or value["version"] != _VERSION:  # a bool is not 1
        raise ValueError(f"{path.name}: version {value['version']!r}, expected {_VERSION}")
    return value


def _fields(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}


@functools.cache
def user_template() -> Mapping[str, Any]:
    """The user message of every judge call and its bounds: `template` fills question,
    answer and evidence; the evidence is at most `excerpts` excerpts, each cut to
    `excerpt_chars`, formatted by `excerpt` (n, text) and joined by `separator`; the
    question is cut to `question_chars`. ValueError on a missing or unknown key, a
    template whose fields differ, or a bound that is not an int of at least 1."""
    value = _load(USER_PATH, _USER_KEYS)
    for key, fields in _TEMPLATE_FIELDS.items():
        if not isinstance(value[key], str) or _fields(value[key]) != fields:
            raise ValueError(f"{USER_PATH.name}: {key} must fill exactly {sorted(fields)}")
    if not isinstance(value["separator"], str):
        raise ValueError(f"{USER_PATH.name}: separator must be a string")
    for key in _BOUNDS:
        if type(value[key]) is not int or value[key] < 1:
            raise ValueError(f"{USER_PATH.name}: {key} must be an int of at least 1")
    return value


def _first_label(rules: list[dict[str, Any]], criteria: Mapping[str, str]) -> str | None:
    for rule in rules:
        if all(criteria.get(name) == verdict for name, verdict in rule["when"].items()):
            return str(rule["label"])
    return None


@functools.cache
def scoring_table() -> Mapping[str, Any]:
    """The reply rule and the label rules. A reply's verdict is the reply object's value
    at `reply.key` when it is one of VERDICTS, else `reply.otherwise`. ValueError when
    `scored` and `reported` do not split CRITERIA, a rule names a criterion that is not
    scored or a verdict outside VERDICTS, a label is outside LABELS, a combination of the
    scored criteria's verdicts has no label, or `reply` is not {key: a non-empty string,
    otherwise: one of VERDICTS}."""
    table = _load(SCORING_PATH, _SCORING_KEYS)
    scored, reported, reply, rules = (table[k] for k in ("scored", "reported", "reply", "rules"))
    if not isinstance(scored, list) or not isinstance(reported, list):
        raise ValueError(f"{SCORING_PATH.name}: scored and reported must be lists")
    if sorted([*scored, *reported], key=str) != sorted(CRITERIA):
        raise ValueError(f"{SCORING_PATH.name}: scored and reported must split {CRITERIA}")
    if not (
        isinstance(reply, dict)
        and set(reply) == {"key", "otherwise"}
        and isinstance(reply["key"], str)
        and reply["key"]
        and reply["otherwise"] in VERDICTS
    ):
        raise ValueError(f"{SCORING_PATH.name}: reply must be {{key, otherwise}}, {VERDICTS}")
    if not isinstance(rules, list):
        raise ValueError(f"{SCORING_PATH.name}: rules must be a list")
    for rule in rules:
        if (
            not isinstance(rule, dict)
            or set(rule) != {"when", "label"}
            or not isinstance(when := rule["when"], dict)
            or not set(when) <= set(scored)
            or not all(isinstance(v, str) and v in VERDICTS for v in when.values())
            or rule["label"] not in LABELS
        ):
            raise ValueError(f"{SCORING_PATH.name}: rule {rule!r} is not {{when, label}}")
    for combination in itertools.product(VERDICTS, repeat=len(scored)):
        if _first_label(rules, dict(zip(scored, combination, strict=True))) is None:
            raise ValueError(f"{SCORING_PATH.name}: no rule labels {combination}")
    return table


def scoring_label(criteria: Mapping[str, str], table: Mapping[str, Any] | None = None) -> str:
    """The label of the first rule whose `when` matches `criteria`. A criterion the table
    reports and does not score never changes it: no rule names one."""
    rules = (scoring_table() if table is None else table)["rules"]
    label = _first_label(rules, criteria)
    if label is None:
        raise ValueError(f"no scoring rule labels {dict(criteria)}")
    return label


@functools.cache
def _digests() -> tuple[str, str, str]:
    """(prompt, rubric, scoring) digests of the package data, checked first. The break
    before the rubric section and the user template are folded into the prompt's: they
    are the rest of the text each call sends."""
    judge_files()
    return (
        text_digest(file_digest(PROMPT_PATH), _SECTION_BREAK, json_digest(user_template())),
        file_digest(RUBRIC_PATH),
        json_digest(scoring_table()),
    )


def config_for(model: str, max_input_tokens: int, max_output_tokens: int) -> JudgeConfig:
    """The judge's configuration with this model and these budgets."""
    prompt, rubric, scoring = _digests()
    return JudgeConfig(
        models=(model,),
        prompt_sha256=prompt,
        rubric_sha256=rubric,
        budgets=(("max_input_tokens", max_input_tokens), ("max_output_tokens", max_output_tokens)),
        scoring_sha256=scoring,
    )


def judge_config() -> JudgeConfig | None:
    """The configuration in force, None when no model is set. Read at each call: the
    model, the input budget and the `answer_judge` output budget, the max_tokens of a
    judge call, all change while Loom runs."""
    model = settings.answer_judge_model.strip()
    if not model:
        return None
    return config_for(model, settings.answer_judge_max_input_tokens, llm_max_tokens("answer_judge"))


def fingerprint_in_force() -> str:
    """The fingerprint of the judge in force, '' when none is configured."""
    config = judge_config()
    return "" if config is None else fingerprint(config)
