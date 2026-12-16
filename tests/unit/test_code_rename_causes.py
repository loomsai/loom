"""Every cause a rename reply can carry is in one closed set and has one next step; every
cause the rename domain writes is one of them."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server.code.domain.identifiers import invalid_reason
from server.code.domain.rename.causes import (
    ATOMIC_CAUSES,
    BLOCKING,
    CAPPED,
    NEXT_STEP,
    PLAN_CAUSES,
    REFUSAL_CAUSES,
    REPLY_CAUSES,
    SITE_CAUSES,
    VERDICT_OF_REFUSAL,
    next_steps,
)

RENAME = Path(__file__).resolve().parents[2] / "server/code/domain/rename"
SETS = {
    "SITE_CAUSES": SITE_CAUSES,
    "PLAN_CAUSES": PLAN_CAUSES,
    "REPLY_CAUSES": REPLY_CAUSES,
    "REFUSAL_CAUSES": REFUSAL_CAUSES,
}
ALL_CAUSES = frozenset().union(*SETS.values())


def test_every_cause_is_in_one_set_and_has_one_step() -> None:
    assert sum(map(len, SETS.values())) == len(ALL_CAUSES)
    assert set(NEXT_STEP) == ALL_CAUSES
    assert ATOMIC_CAUSES <= SITE_CAUSES
    assert BLOCKING <= PLAN_CAUSES and CAPPED <= PLAN_CAUSES and not BLOCKING & CAPPED
    for cause, step in NEXT_STEP.items():
        filled = next_steps([cause], new="Account", lang="python")[cause]
        assert step.endswith(".") and "<" not in filled, cause


def test_every_refusal_has_its_verdict() -> None:
    assert set(VERDICT_OF_REFUSAL) == REFUSAL_CAUSES
    assert set(VERDICT_OF_REFUSAL.values()) == {"unavailable", "invalid_identifier"}


@pytest.mark.parametrize(
    ("name", "lang", "options"),
    [
        ("Foo", "python", {}),
        ("1x", "python", {}),
        ("class", "python", {}),
        ("__x__", "python", {}),
        ("__x", "python", {"scope": "member"}),
        ("ｆ", "python", {}),
        ("string", "typescript", {"kind": "class"}),
    ],
)
def test_every_identifier_reason_is_an_invalid_identifier_refusal(
    name: str, lang: str, options: dict[str, str]
) -> None:
    reason = invalid_reason(name, lang, old="Foo", **options)
    assert VERDICT_OF_REFUSAL[reason] == "invalid_identifier"


def test_next_steps_name_each_cause_once_in_first_seen_order() -> None:
    steps = next_steps(
        ["shadowing", "dynamic_dispatch", "shadowing", "not_an_identifier"],
        new="len",
        lang="tsx",
    )

    assert list(steps) == ["shadowing", "dynamic_dispatch", "not_an_identifier"]
    assert steps["shadowing"] == "Pick another name, or rename the existing len first."
    assert steps["not_an_identifier"] == "len is not a TypeScript identifier; choose one that is."
    assert next_steps([], new="x", lang="python") == {}


def test_next_steps_quote_the_new_name_as_given() -> None:
    steps = next_steps(["not_an_identifier"], new="a<language>b", lang="python")

    assert steps == {
        "not_an_identifier": "a<language>b is not a Python identifier; choose one that is."
    }


def _strings(node: ast.AST) -> set[str]:
    """The string constants an expression spells out as values: itself, the members of a
    literal collection, either side of `|`, either branch of a conditional."""
    match node:
        case ast.Constant(value=str() as value):
            return {value}
        case ast.Tuple(elts=items) | ast.List(elts=items) | ast.Set(elts=items):
            return set().union(*map(_strings, items))
        case ast.Dict(keys=keys):
            return set().union(*(_strings(k) for k in keys if k is not None))
        case ast.BinOp(left=left, right=right):
            return _strings(left) | _strings(right)
        case ast.IfExp(body=body, orelse=orelse):
            return _strings(body) | _strings(orelse)
        case ast.Call(func=ast.Name(id="frozenset" | "set" | "tuple" | "list"), args=args):
            return set().union(*map(_strings, args))
    return set()


def _says_cause(node: ast.AST) -> bool:
    name = getattr(node, "id", "") or getattr(node, "attr", "")
    return "cause" in name.lower()


def cause_literals(tree: ast.AST) -> set[str]:
    """The strings a module writes as causes: a `cause=` or `causes=` argument, a value
    bound to or compared with a name that says cause, the arguments of a call whose name
    says cause, and the rest of a tuple led by the name `SITE` (a site verdict). A rename
    module writes every cause in one of these forms."""
    found: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Tuple(elts=[ast.Name(id="SITE"), *rest]):
                found |= set().union(*map(_strings, rest))
            case ast.keyword(arg=str() as arg, value=value) if "cause" in arg:
                found |= _strings(value)
            case ast.Assign(targets=targets, value=value) if any(map(_says_cause, targets)):
                found |= _strings(value)
            case ast.AnnAssign(target=target, value=value) if value and _says_cause(target):
                found |= _strings(value)
            case ast.Compare(left=left, comparators=rest) if any(map(_says_cause, (left, *rest))):
                found |= set().union(*map(_strings, (left, *rest)))
            case ast.Call(func=func, args=args) if _says_cause(func):
                found |= set().union(*map(_strings, args))
    return found


def test_the_scan_reads_every_form_a_cause_is_written_in() -> None:
    source = """
f(site, cause="a")
causes = ("b", "c") + more
cause: str = "d" if x else "e"
if cause == "f" or "g" in causes: pass
add_cause(site, "h")
self.causes = frozenset({"i"}) | {"j"}
return SITE, "k"
what, text = (SITE, "l") if x else (OTHER, "")
not_a_cause = d["key"]
"""
    assert cause_literals(ast.parse(source)) == set("abcdefghijkl")


def test_the_scan_reads_every_site_cause_bind_writes() -> None:
    written = cause_literals(ast.parse((RENAME / "bind.py").read_text()))
    # set by the app's parse loop and file states, by the shadowing check, and a file
    # status bind passes through
    elsewhere = {"parse_deadline", "unsupported_file", "outside_index", "shadowing", "not_utf8"}
    assert SITE_CAUSES - written == elsewhere


def test_every_cause_the_rename_domain_writes_is_in_a_set() -> None:
    unknown = {
        f"{path.name}: {literal}"
        for path in sorted(RENAME.glob("*.py"))
        for literal in cause_literals(ast.parse(path.read_text()))
        if literal not in ALL_CAUSES
    }
    assert not unknown
