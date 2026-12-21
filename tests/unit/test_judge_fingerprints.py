"""bench/judge_configs.py: every judge is registered, its pinned fingerprint is current, and
every input it names moves that fingerprint.

A judge input changed without a new pin fails `test_the_pinned_file_is_current`; a bench
module that starts to grade with a model without a registry entry fails
`test_every_module_that_names_a_judge_is_classified`; a non-text constant a judge function
reads without being named fails `test_every_non_text_constant_a_judge_reads_is_named`."""

from __future__ import annotations

import dataclasses
import json
import re
import symtable
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bench import judge_configs as jc
from bench import locomo_qa, longmemeval
from bench.design_rationale import llm as design_llm
from server.observability.judge_trust import text_digest

BENCH = jc.ROOT / "bench"
# Wide on purpose: a false hit costs one NOT_A_JUDGE line with its reason.
JUDGE_NAME = re.compile(r"(^|_)judge(_|$|d)", re.IGNORECASE)
JUDGE_OPTION = re.compile(r"""["']--judge(-model)?["']""")
# Module constants a judge function may read without naming them: text is prompt text or
# not (an endpoint, a reader prompt), which the scan cannot tell apart.
NON_TEXT_CONSTANT = (int, float, tuple, list, dict, set, frozenset, re.Pattern)


def _bench_modules() -> Iterator[tuple[str, Path]]:
    """Every bench module, subpackages included, but tests and fixtures."""
    for path in sorted(BENCH.rglob("*.py")):
        rel = path.relative_to(jc.ROOT)
        if not path.name.startswith("test_") and "fixtures" not in rel.parts:
            yield ".".join(rel.with_suffix("").parts), path


def _module_path(module: str) -> Path:
    return jc.ROOT.joinpath(*module.split(".")).with_suffix(".py")


def _judge_symbols(path: Path) -> set[str]:
    """The module-level names like a judge's that the module binds, and `--judge` when it
    takes a judge option."""
    source = path.read_text(encoding="utf-8")
    table = symtable.symtable(source, str(path), "exec")
    found = {
        s.get_name()
        for s in table.get_symbols()
        if (s.is_assigned() or s.is_imported() or s.is_namespace())
        and JUDGE_NAME.search(s.get_name())
    }
    return found | {"--judge"} if JUDGE_OPTION.search(source) else found


def test_the_pinned_file_is_current() -> None:
    stored = json.loads(jc.PINNED_PATH.read_text())
    lines = jc.differences(jc.pinned(), stored)
    assert not lines, (
        "a judge input changed without a new fingerprint:\n"
        + "\n".join(lines)
        + f"\nif the change is intended, run {jc.WRITE_COMMAND}"
    )


def test_every_module_that_names_a_judge_is_classified() -> None:
    found = {module: s for module, path in _bench_modules() if (s := _judge_symbols(path))}
    assert "bench.design_rationale.run" in found  # the scan reaches subpackages
    registered = {spec.module for spec in jc.REGISTRY.values()}
    assert not registered & set(jc.NOT_A_JUDGE)
    # In a module no entry is for, such as one an entry reads a helper from, each name
    # counts only when an entry names it or NOT_A_JUDGE gives its reason.
    cleared = set(jc.NOT_A_JUDGE) | {
        f"{module}:{path.partition('.')[0]}"
        for spec in jc.REGISTRY.values()
        for module, path in spec.objects()
    }
    unclassified = [
        f"{module}:{name}"
        for module, names in sorted(found.items())
        if module not in registered and module not in jc.NOT_A_JUDGE
        for name in sorted(names)
        if f"{module}:{name}" not in cleared
    ]
    assert unclassified == [], (
        "a bench module names a judge: add its JudgeSpec to REGISTRY, name it in an entry, "
        "or give its reason in NOT_A_JUDGE, in bench/judge_configs.py"
    )
    every_module = set().union(*(spec.modules() for spec in jc.REGISTRY.values()))
    for key in sorted(every_module | set(jc.NOT_A_JUDGE)):
        module, _, name = key.partition(":")
        assert _module_path(module).is_file(), key
        assert not name or name in found.get(module, ()), f"{key}: the scan finds no {name}"
    assert all(jc.NOT_A_JUDGE.values())
    assert jc.ONLINE_JUDGE not in jc.REGISTRY


def test_the_scan_sees_each_way_a_module_names_a_judge(tmp_path: Path) -> None:
    cases = {
        "constant.py": "_JUDGE_PROMPT = 'grade'\n",
        "imported.py": "from bench.longmemeval import _llm_judge\n",
        "function.py": "async def _judge(reply):\n    return reply\n",
        "option.py": "ap.add_argument('--judge-model', default='')\n",
        "fallback.py": "try:\n    from a import JUDGED\nexcept ImportError:\n    JUDGED = ()\n",
        "unrelated.py": "def judgement():\n    local_judge = 1\n    return local_judge\n",
    }
    for name, source in cases.items():
        (tmp_path / name).write_text(source)
    assert {n for n in cases if _judge_symbols(tmp_path / n)} == set(cases) - {"unrelated.py"}
    assert _judge_symbols(tmp_path / "option.py") == {"--judge"}
    assert _judge_symbols(tmp_path / "fallback.py") == {"JUDGED"}


def _constants() -> list[tuple[str, str]]:
    return [
        (name, const)
        for name, spec in sorted(jc.REGISTRY.items())
        for const in (*spec.models, *spec.prompts, *(n for _, n in spec.budgets), *spec.constants)
    ]


def _changed(value: Any) -> Any:
    if isinstance(value, re.Pattern):
        return re.compile(value.pattern + "x", value.flags)
    if isinstance(value, str):
        return value + " x"
    if isinstance(value, int | float):
        return value + 1
    if isinstance(value, dict):
        return {**value, "x": "x"}
    if isinstance(value, set | frozenset):
        return type(value)({*value, "x"})
    return [*value, "x"]


@pytest.mark.parametrize(("name", "const"), _constants(), ids=lambda x: str(x))
def test_each_named_constant_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, name: str, const: str
) -> None:
    module, attr = jc.resolve(jc.REGISTRY[name], const)
    before = jc.fingerprint_of(name)
    monkeypatch.setattr(module, attr, _changed(getattr(module, attr)))
    assert jc.fingerprint_of(name) != before


def _globals_read(fn: Callable[..., Any]) -> set[str]:
    """Every name the function's code, nested functions included, refers to: its globals
    and its attribute names alike."""
    names: set[str] = set()
    stack = [fn.__code__]
    while stack:
        code = stack.pop()
        names.update(code.co_names)
        stack.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    return names


def test_every_non_text_constant_a_judge_reads_is_named() -> None:
    unnamed = []
    for name, spec in sorted(jc.REGISTRY.items()):
        named = {(module, path.partition(".")[0]) for module, path in spec.objects()}
        for ref in (*spec.prompt_functions, *spec.scoring):
            owner, attr = jc.resolve(spec, ref)
            fn = getattr(owner, attr)
            for read in sorted(_globals_read(fn)):
                value = fn.__globals__.get(read)
                if isinstance(value, NON_TEXT_CONSTANT) and (fn.__module__, read) not in named:
                    unnamed.append(f"{name}: {fn.__module__}.{fn.__qualname__} reads {read}")
    assert not unnamed, (
        "a judge function reads a constant its JudgeSpec does not name: add it to the "
        "spec's budgets or constants in bench/judge_configs.py\n" + "\n".join(unnamed)
    )


def _variant_20() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        return {"reply": reply.strip(), "max_tokens": 20}

    return judge


def _variant_20_commented() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        # A comment says why; it is not what the judge does.
        return {"reply": reply.strip(), "max_tokens": 20}  # nor is this one

    return judge


def _variant_20_documented() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        """A docstring is not what the judge does either."""
        return {"reply": reply.strip(), "max_tokens": 20}

    return judge


def _variant_21() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        return {"reply": reply.strip(), "max_tokens": 21}

    return judge


def _functions() -> list[tuple[str, str]]:
    return [
        (name, fn)
        for name, spec in sorted(jc.REGISTRY.items())
        for fn in (*spec.prompt_functions, *spec.scoring)
    ]


@pytest.mark.parametrize(("name", "fn"), _functions(), ids=lambda x: str(x))
def test_each_named_function_counts_by_its_logic(
    monkeypatch: pytest.MonkeyPatch, name: str, fn: str
) -> None:
    module, attr = jc.resolve(jc.REGISTRY[name], fn)
    before = jc.fingerprint_of(name)
    monkeypatch.setattr(module, attr, _variant_20())
    replaced = jc.fingerprint_of(name)
    assert replaced != before
    for same in (_variant_20_commented(), _variant_20_documented()):
        monkeypatch.setattr(module, attr, same)
        assert jc.fingerprint_of(name) == replaced
    monkeypatch.setattr(module, attr, _variant_21())
    assert jc.fingerprint_of(name) != replaced


def test_a_rubric_byte_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rubric_specs = {n: s for n, s in jc.REGISTRY.items() if s.rubric_files}
    assert rubric_specs
    for name, spec in rubric_specs.items():
        before = jc.fingerprint_of(name)
        copies = []
        for i, rel in enumerate(spec.rubric_files):
            copy = tmp_path / f"{name}-{i}.md"
            copy.write_bytes((jc.ROOT / rel).read_bytes())
            copies.append(copy)
        swapped = dataclasses.replace(spec, rubric_files=tuple(map(str, copies)))
        monkeypatch.setitem(jc.REGISTRY, name, swapped)
        assert jc.fingerprint_of(name) == before
        copies[0].write_bytes(copies[0].read_bytes() + b" ")
        assert jc.fingerprint_of(name) != before


@pytest.mark.parametrize("name", jc.judge_names())
def test_a_run_model_replaces_the_pinned_one(name: str) -> None:
    pinned = jc.config_of(name)
    run = jc.config_of(name, models=("other-model",))
    assert run.models == ("other-model",)
    assert dataclasses.replace(run, models=pinned.models) == pinned
    assert jc.fingerprint_of(name, models=("other-model",)) != jc.fingerprint_of(name)


def test_unknown_judges_and_misnamed_inputs_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="no registered judge"):
        jc.config_of("no_such_judge")
    with pytest.raises(ValueError, match="one model"):
        jc.config_of(jc.ONLINE_JUDGE, models=("a", "b"))
    spec = jc.REGISTRY["longmemeval"]
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", dataclasses.replace(spec, prompts=("nope",)))
    with pytest.raises(ValueError, match="nope: no such object"):
        jc.config_of("longmemeval")
    not_data = dataclasses.replace(spec, constants=("_llm_judge",))
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", not_data)
    with pytest.raises(ValueError, match="not a JSON value, a set or a regex"):
        jc.config_of("longmemeval")
    bad_budget = dataclasses.replace(spec, budgets=(("attempts", "_OFFICIAL_JUDGE_MODEL"),))
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", bad_budget)
    with pytest.raises(ValueError, match="not of type int"):
        jc.config_of("longmemeval")
    bad_function = dataclasses.replace(spec, scoring=("_JUDGE_ATTEMPTS",))
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", bad_function)
    with pytest.raises(ValueError, match="not a function"):
        jc.config_of("longmemeval")


def test_a_name_may_carry_its_module_and_class(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = jc.JudgeSpec(
        "bench.longmemeval",
        prompts=("bench.locomo_qa:_JUDGE_TEMPLATE",),
        scoring=("_llm_judge", "bench.design_rationale.llm:Model.__call__"),
    )
    assert spec.modules() == {"bench.longmemeval", "bench.locomo_qa", "bench.design_rationale.llm"}
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", spec)
    config = jc.config_of("longmemeval")
    assert config.prompt_sha256 == text_digest(locomo_qa._JUDGE_TEMPLATE, jc.logic_digest())
    assert config.scoring_sha256 == text_digest(
        jc.logic_digest(longmemeval._llm_judge, design_llm.Model.__call__)
    )
    no_class = dataclasses.replace(spec, scoring=("bench.design_rationale.llm:Nope.__call__",))
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", no_class)
    with pytest.raises(ValueError, match="Nope is not a class"):
        jc.config_of("longmemeval")


def test_a_set_constant_counts_by_its_members(monkeypatch: pytest.MonkeyPatch) -> None:
    """A set is digested as its members in sorted order, so the hash seed never moves it."""
    module, attr = jc.resolve(jc.REGISTRY["supersession_audit"], "LABELS")
    labels = getattr(module, attr)
    monkeypatch.setattr(module, attr, tuple(sorted(labels, key=repr)))
    in_order = jc.fingerprint_of("supersession_audit")
    monkeypatch.setattr(module, attr, frozenset(labels))
    assert jc.fingerprint_of("supersession_audit") == in_order
    monkeypatch.setattr(module, attr, frozenset(labels[1:]))
    assert jc.fingerprint_of("supersession_audit") != in_order


def test_check_and_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert jc.main([]) == 0
    assert "judge fingerprints match" in capsys.readouterr().out
    copy = tmp_path / "judge_fingerprints.json"
    monkeypatch.setattr(jc, "PINNED_PATH", copy)
    stale = jc.pinned()
    stale["judges"]["locomo_qa"]["fingerprint"] = "jf1:" + "0" * 32
    del stale["judges"]["perltqa"]
    copy.write_text(json.dumps(stale))
    assert jc.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert f"locomo_qa: pinned jf1:{'0' * 32}" in out
    assert "perltqa: not pinned" in out
    assert jc.WRITE_COMMAND in out
    assert jc.main(["--write"]) == 0
    assert copy.read_text() == json.dumps(jc.pinned(), indent=2, sort_keys=True) + "\n"
    assert jc.main(["--check"]) == 0
