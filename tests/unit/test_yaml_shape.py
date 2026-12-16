"""`yaml_shape.load_mapping`: each shape refusal names its rule and the YAML line it
found, before any value is built; what the parser raises is a load error, a colon in an
unquoted value with the rule that says to quote it; a valid mapping loads whole."""

from __future__ import annotations

import pytest

from server.core.yaml_shape import YamlLoadError, YamlShapeError, load_mapping


@pytest.mark.parametrize(
    ("text", "rule", "line"),
    [
        ("a: &x 1\nb: *x\n", "an anchor", 0),
        ("a: 1\nb: *x\n", "an alias", 1),
        ("a: !!str 1\n", "an explicit tag", 0),
        ("base: {x: 1}\nkid:\n  <<: {y: 2}\n", "a merge key", 2),
        ("a: 1\n---\nb: 2\n", "more than one document", 1),
        ("a: [[[[[[[[1]]]]]]]]\n", "nesting deeper than 8 levels", 0),  # the root and 8 lists
        ("- a\n- b\n", "no mapping at its root", 0),
        ("1: one\n", "a key that is not a string", 0),
        ("a: 1\nb: 2\na: 3\n", "a key written twice in one mapping", 2),
        ("a:\n  x: 1\n  x: 2\n", "a key written twice in one mapping", 2),
    ],
)
def test_each_shape_refusal_names_its_rule_and_line(text: str, rule: str, line: int) -> None:
    with pytest.raises(YamlShapeError) as refused:
        load_mapping(text)
    assert (refused.value.rule, refused.value.line) == (f"the frontmatter holds {rule}", line)


def test_a_colon_in_an_unquoted_value_says_to_quote_it() -> None:
    with pytest.raises(YamlLoadError) as refused:
        load_mapping("title: a: b\n")
    assert refused.value.rule == "a colon inside a value that is not quoted; quote the value"
    assert refused.value.line == 0
    assert refused.value.refusal.startswith("the frontmatter does not load: ")


def test_another_parser_error_names_only_its_type() -> None:
    with pytest.raises(YamlLoadError) as refused:
        load_mapping("a: [1, 2\n")
    assert refused.value.rule.startswith("the YAML parser raised ")
    assert "[" not in refused.value.rule


def test_a_valid_mapping_loads_whole() -> None:
    root, data = load_mapping("paths: [src/a.py, 'docs/**']\nowner: ada\nnested:\n  flag: true\n")
    assert data == {"paths": ["src/a.py", "docs/**"], "owner": "ada", "nested": {"flag": True}}
    assert [k.value for k, _ in root.value] == ["paths", "owner", "nested"]
