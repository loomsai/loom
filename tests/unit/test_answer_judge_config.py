"""server/assistant/app/answer_judge.py: the online answer judge's package data is checked
when it loads, and every input of a judge call moves the fingerprint in force."""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bench import judge_configs
from server.assistant.app import answer_judge as aj
from server.settings import settings
from server.settings.catalog import AssistantSettings, ModelSettings


def _clear() -> None:
    for cached in (aj.judge_files, aj.user_template, aj.scoring_table, aj._digests):
        cached.cache_clear()


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Package data read anew, and a judge model set with the default budgets."""
    _clear()
    monkeypatch.setattr(settings, "answer_judge_model", "judge-model-1")
    monkeypatch.setattr(settings, "answer_judge_max_input_tokens", 32_000)
    monkeypatch.setattr(settings, "llm_max_tokens_overrides", "")
    yield
    _clear()


def _swap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attr: str, text: str) -> None:
    """Point the module at a copy of one data file that holds `text`."""
    path = tmp_path / Path(getattr(aj, attr)).name
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(aj, attr, path)
    _clear()


def _json(attr: str) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(Path(getattr(aj, attr)).read_text(encoding="utf-8"))
    return value


def _pinned_online() -> str:
    pins = json.loads(judge_configs.PINNED_PATH.read_text())
    return str(pins["judges"][judge_configs.ONLINE_JUDGE]["fingerprint"])


def test_no_model_is_no_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ModelSettings.model_fields["answer_judge_model"].default == ""
    monkeypatch.setattr(settings, "answer_judge_model", "")
    assert aj.judge_config() is None
    assert aj.fingerprint_in_force() == ""
    monkeypatch.setattr(settings, "answer_judge_model", "  ")
    assert aj.fingerprint_in_force() == ""


def test_the_model_and_both_budgets_are_read_at_each_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = aj.fingerprint_in_force()
    assert re.fullmatch(r"jf1:[0-9a-f]{32}", first)
    config = aj.judge_config()
    assert config is not None
    assert config.models == ("judge-model-1",)
    assert dict(config.budgets) == {"max_input_tokens": 32_000, "max_output_tokens": 400}
    seen = {first}
    for field, value in (
        ("answer_judge_model", "judge-model-2"),
        ("answer_judge_max_input_tokens", 32_001),
        ("llm_max_tokens_overrides", '{"answer_judge": 401}'),
    ):
        with monkeypatch.context() as m:
            m.setattr(settings, field, value)
            seen.add(aj.fingerprint_in_force())
    assert len(seen) == 4
    assert aj.fingerprint_in_force() == first


def test_the_max_input_bounds() -> None:
    for refused in (999, 200_001):
        with pytest.raises(ValueError):
            AssistantSettings(answer_judge_max_input_tokens=refused)
    for accepted in (1_000, 200_000):
        assert (
            AssistantSettings(answer_judge_max_input_tokens=accepted).answer_judge_max_input_tokens
            == accepted
        )


def test_each_criterion_has_its_rubric_section() -> None:
    files = aj.judge_files()
    assert set(files.rubrics) == set(aj.CRITERIA)
    assert files.prompt == aj.PROMPT_PATH.read_text(encoding="utf-8").rstrip()
    for criterion in aj.CRITERIA:
        system = files.system_for(criterion)
        assert system == files.prompt + "\n\n" + files.rubrics[criterion]
        assert "\n\n\n" not in system  # one blank line between the two, never two
        assert files.rubrics[criterion].startswith(f"## {criterion}\n")
        others = set(aj.CRITERIA) - {criterion}
        assert not any(f"## {other}" in system for other in others)
    with pytest.raises(KeyError):
        files.system_for("tone")


@pytest.mark.parametrize(
    "edit",
    [
        lambda text: text.replace("## conclusion_first", "conclusion_first"),
        lambda text: text + "\n## tone\n\nThe answer is polite.\n",
        lambda text: text + "\n## supported\n\nAgain.\n",
    ],
    ids=["missing", "extra", "repeated"],
)
def test_a_rubric_without_one_section_per_criterion_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, edit: Any
) -> None:
    _swap(monkeypatch, tmp_path, "RUBRIC_PATH", edit(aj.RUBRIC_PATH.read_text(encoding="utf-8")))
    with pytest.raises(ValueError, match="sections"):
        aj.judge_files()
    with pytest.raises(ValueError):
        aj.fingerprint_in_force()


@pytest.mark.parametrize("attr", ["PROMPT_PATH", "RUBRIC_PATH"])
def test_a_byte_of_the_markdown_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attr: str
) -> None:
    before = aj.fingerprint_in_force()
    text = Path(getattr(aj, attr)).read_text(encoding="utf-8")
    _swap(monkeypatch, tmp_path, attr, text.replace("one", "One", 1))
    assert aj.fingerprint_in_force() != before
    assert judge_configs.fingerprint_of(judge_configs.ONLINE_JUDGE) != _pinned_online()


USER_CHANGES = {
    "template": "Q:\n{question}\n\nANSWER:\n{answer}\n\nEVIDENCE:\n{evidence}",
    "excerpt": "({n}) {text}",
    "separator": "\n\n",
    "question_chars": 8001,
    "excerpts": 11,
    "excerpt_chars": 601,
}


@pytest.mark.parametrize("key", sorted(USER_CHANGES))
def test_each_user_template_value_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    before = aj.fingerprint_in_force()
    assert judge_configs.fingerprint_of(judge_configs.ONLINE_JUDGE) == _pinned_online()
    value = _json("USER_PATH")
    assert value[key] != USER_CHANGES[key]
    _swap(monkeypatch, tmp_path, "USER_PATH", json.dumps({**value, key: USER_CHANGES[key]}))
    assert aj.user_template()[key] == USER_CHANGES[key]
    assert aj.fingerprint_in_force() != before
    assert judge_configs.fingerprint_of(judge_configs.ONLINE_JUDGE) != _pinned_online()


@pytest.mark.parametrize(
    ("key", "value"), [("key", "label"), ("otherwise", "no")], ids=["key", "otherwise"]
)
def test_the_reply_rule_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str, value: str
) -> None:
    before = aj.fingerprint_in_force()
    table = _json("SCORING_PATH")
    table["reply"] = {**table["reply"], key: value}
    _swap(monkeypatch, tmp_path, "SCORING_PATH", json.dumps(table))
    assert aj.scoring_table()["reply"][key] == value
    assert aj.fingerprint_in_force() != before
    assert judge_configs.fingerprint_of(judge_configs.ONLINE_JUDGE) != _pinned_online()


def test_the_break_before_the_rubric_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = aj.fingerprint_in_force()
    monkeypatch.setattr(aj, "_SECTION_BREAK", "\n\n\n")
    _clear()
    assert aj.judge_files().system_for("supported").count("\n\n\n") == 1
    assert aj.fingerprint_in_force() != before


def test_a_label_rule_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    before = aj.fingerprint_in_force()
    table = _json("SCORING_PATH")
    table["rules"][3]["label"] = "wrong"
    _swap(monkeypatch, tmp_path, "SCORING_PATH", json.dumps(table))
    assert aj.fingerprint_in_force() != before


@pytest.mark.parametrize("attr", ["USER_PATH", "SCORING_PATH"])
def test_reformatting_the_json_keeps_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attr: str
) -> None:
    before = aj.fingerprint_in_force()
    _swap(monkeypatch, tmp_path, attr, json.dumps(_json(attr), indent=7, sort_keys=True))
    assert aj.fingerprint_in_force() == before


@pytest.mark.parametrize(
    "change",
    [
        {"template": "QUESTION:\n{question}\n\nANSWER:\n{answer}"},
        {"template": "{question} {answer} {evidence} {model}"},
        {"template": "{question} {answer} {evidence} {}"},
        {"excerpt": "[{n}]"},
        {"separator": 1},
        {"question_chars": 0},
        {"excerpts": True},
        {"excerpt_chars": "600"},
        {"version": 2},
        {"version": True},
        {"asker": "a@example.com"},
    ],
)
def test_an_unusable_user_template_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: dict[str, Any]
) -> None:
    _swap(monkeypatch, tmp_path, "USER_PATH", json.dumps(_json("USER_PATH") | change))
    with pytest.raises(ValueError):
        aj.user_template()


def test_a_user_template_missing_a_key_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    value = _json("USER_PATH")
    del value["excerpt_chars"]
    _swap(monkeypatch, tmp_path, "USER_PATH", json.dumps(value))
    with pytest.raises(ValueError, match="keys"):
        aj.user_template()


def _broken_tables() -> Iterator[tuple[str, dict[str, Any]]]:
    base = _json("SCORING_PATH")
    yield "reply otherwise", base | {"reply": {"key": "verdict", "otherwise": "maybe"}}
    yield "reply key", base | {"reply": {"key": "", "otherwise": "unknown"}}
    yield "reply shape", base | {"reply": {"key": "verdict"}}
    yield "reported scored", base | {"scored": [*aj.CRITERIA], "reported": ["conclusion_first"]}
    yield "missing criterion", base | {"reported": []}
    rules = base["rules"]
    yield "label", base | {"rules": [*rules[:-1], {"when": {}, "label": "fine"}]}
    yield "unlabelled", base | {"rules": rules[:-1]}
    yield (
        "rule names a reported criterion",
        base | {"rules": [{"when": {"conclusion_first": "no"}, "label": "wrong"}, *rules]},
    )
    yield "verdict", base | {"rules": [{"when": {"supported": "maybe"}, "label": "wrong"}, *rules]}
    yield (
        "list verdict",
        base | {"rules": [{"when": {"supported": ["no"]}, "label": "wrong"}, *rules]},
    )
    yield "version", base | {"version": True}


@pytest.mark.parametrize(("why", "table"), list(_broken_tables()), ids=lambda x: str(x)[:24])
def test_an_unusable_scoring_table_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, why: str, table: dict[str, Any]
) -> None:
    _swap(monkeypatch, tmp_path, "SCORING_PATH", json.dumps(table))
    with pytest.raises(ValueError):
        aj.scoring_table()


EXPECTED_LABELS = {
    ("yes", "yes"): "correct",
    ("yes", "no"): "partly_correct",
    ("yes", "unknown"): "unknown",
    ("no", "yes"): "wrong",
    ("no", "no"): "wrong",
    ("no", "unknown"): "unknown",
    ("unknown", "yes"): "unknown",
    ("unknown", "no"): "unknown",
    ("unknown", "unknown"): "unknown",
}


def test_every_combination_has_a_label_and_conclusion_first_never_moves_it() -> None:
    assert aj.scoring_table()["scored"] == ["supported", "answers_question"]
    for (supported, answers), expected in EXPECTED_LABELS.items():
        labels = {
            aj.scoring_label(
                {"supported": supported, "answers_question": answers, "conclusion_first": c}
            )
            for c in aj.VERDICTS
        }
        assert labels == {expected}
        assert expected in aj.LABELS
    assert len(EXPECTED_LABELS) == len(list(itertools.product(aj.VERDICTS, repeat=2)))


def test_scoring_label_reads_a_table_it_is_given() -> None:
    table = {"rules": [{"when": {"supported": "no"}, "label": "wrong"}]}
    assert aj.scoring_label({"supported": "no"}, table) == "wrong"
    with pytest.raises(ValueError):
        aj.scoring_label({"supported": "yes"}, table)


def test_the_package_data_ships_beside_the_module() -> None:
    here = Path(aj.__file__).parent
    for attr in ("PROMPT_PATH", "RUBRIC_PATH", "USER_PATH", "SCORING_PATH"):
        path = getattr(aj, attr)
        assert path.parent == here and path.is_file(), path
