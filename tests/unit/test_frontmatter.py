"""`frontmatter.read_frontmatter` and the shape rule it loads YAML under
(`server.core.yaml_shape`), and the warning a link entry that is no scalar gets. CH-free."""

from __future__ import annotations

from datetime import date

import pytest

from server.core.yaml_shape import (
    FRONTMATTER_BYTES_MAX,
    YamlLoadError,
    YamlShapeError,
    load_mapping,
)
from server.knowledge.app import link_targets
from server.knowledge.domain.frontmatter import (
    MULTILINE,
    NO_FRONTMATTER,
    PROPERTIES_MAX,
    PROPERTY,
    PROPERTY_VALUE_CHARS_MAX,
    TOO_LARGE,
    Refused,
    entries,
    merge_decisions,
    property_text,
    read_frontmatter,
)


def _fm(yaml: str, body: str = "body\n") -> str:
    return f"---\n{yaml}\n---\n{body}"


def test_no_frontmatter() -> None:
    assert read_frontmatter("# Title\n") is NO_FRONTMATTER


def test_anchor_keys_in_yaml_order_with_both_list_forms() -> None:
    text = _fm("globs: src/{a,b}/**, docs/x.md\npaths:\n  - src/c.py\n  - ' '")
    fm = read_frontmatter(text)
    assert fm.anchors == (("globs", ("src/{a,b}/**", "docs/x.md")), ("paths", ("src/c.py",)))
    assert fm.body_offset == text.index("body")


def test_loom_keys_and_bad_values() -> None:
    fm = read_frontmatter(
        _fm("loom-repo: acme/billing\nloom-auto-anchors: false\nloom-check: maybe")
    )
    assert fm.repo == "acme/billing"
    assert fm.auto_anchors is False
    assert fm.check is None
    assert fm.bad_entries == (("loom-check", "not_a_boolean"),)
    assert read_frontmatter(_fm("loom-repo: [a]")).bad_entries == (("loom-repo", "not_a_string"),)


def test_links_are_never_properties() -> None:
    fm = read_frontmatter(_fm("replaces: doc://old.md\nsupersedes: [a, b]\nowner: ada"))
    assert fm.links == (("replaces", "doc://old.md"), ("supersedes", "a"), ("supersedes", "b"))
    assert dict(fm.properties) == {"owner": "ada"}


def test_a_link_key_takes_a_list_or_one_comma_separated_value_and_never_a_bad_entry() -> None:
    fm = read_frontmatter(_fm("replaces: kb/a.md, kb/b.md ,\nsupersedes: 7"))
    assert fm.links == (("replaces", "kb/a.md"), ("replaces", "kb/b.md"), ("supersedes", "7"))
    assert fm.bad_entries == ()
    empty = read_frontmatter(_fm("replaces:\nsupersedes: []"))
    assert empty.links == () and empty.bad_entries == ()


async def test_a_link_item_that_is_no_scalar_is_an_empty_entry_that_warns_bad_syntax() -> None:
    mixed = read_frontmatter(_fm("replaces: [{a: 1}, kb/a.md]"))
    assert mixed.links == (("replaces", ""), ("replaces", "kb/a.md"))
    fm = read_frontmatter(_fm("replaces:\n  - {a: 1}\nsupersedes: [[x]]"))
    assert fm.links == (("replaces", ""), ("supersedes", ""))
    doc = link_targets.Declared(("docs", "kb/new.md"), (), fm.links)
    got = await link_targets.frontmatter_targets("acme", [doc], {})
    assert got.resolved[doc.key] == []
    assert [(w.code, w.key, w.declared, w.detail) for w in got.warnings[doc.key]] == [
        ("bad_syntax", "replaces", "", "empty"),
        ("bad_syntax", "supersedes", "", "empty"),
    ]


def test_properties_are_bounded_and_say_what_they_skipped() -> None:
    many = "\n".join(f"k{i}: {i}" for i in range(PROPERTIES_MAX + 1))
    fm = read_frontmatter(
        _fm(f"{many}\nlist: [1, 2]\nlong: {'x' * (PROPERTY_VALUE_CHARS_MAX + 1)}")
    )
    assert len(fm.properties) == PROPERTIES_MAX
    assert f"k{PROPERTIES_MAX}: more than {PROPERTIES_MAX} properties" in fm.skipped
    assert "list: not a single value" in fm.skipped
    assert f"long: value over {PROPERTY_VALUE_CHARS_MAX} characters" in fm.skipped


def test_property_text_forms() -> None:
    assert property_text(True) == "true"
    assert property_text(3) == "3"
    assert property_text(2.50) == "2.5"
    assert property_text(date(2026, 1, 2)) == "2026-01-02"
    assert property_text(None) is None
    assert property_text({"a": 1}) is None


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (0.1234567, "0.1234567"),
        (1e-7, "0.0000001"),
        (3.14159265, "3.14159265"),
        (1500.0, "1500"),
        (1e16, "10000000000000000"),
    ],
)
def test_a_float_is_served_in_every_digit_of_its_repr(value: float, text: str) -> None:
    assert property_text(value) == text


def test_an_unquoted_value_is_read_as_yaml_1_1() -> None:
    """The feature page's examples; a quoted value keeps its text."""
    fm = read_frontmatter(_fm("n: 1.5e+3\nt: 12:30\nzip: 01234\nok: no\nquoted: '12:30'"))
    assert dict(fm.properties) == {
        "n": "1500",
        "t": "750",
        "zip": "668",
        "ok": "false",
        "quoted": "12:30",
    }


def test_entries_faults() -> None:
    assert entries(3) == ((), "not_a_list")
    assert entries(["a", 1]) == (("a",), "not_a_string")


def test_an_empty_block_is_found_with_nothing_in_it() -> None:
    fm = read_frontmatter("---\n---\nbody")
    assert fm.found and not fm.anchors and not fm.fault


def test_a_frontmatter_the_shape_rule_refuses_yields_only_its_fault() -> None:
    fm = read_frontmatter(_fm("a: &x 1\nb: *x\npaths: src/a.py"))
    assert fm.found and fm.fault.startswith("the frontmatter holds")
    assert fm.anchors == ()


def test_an_unloadable_frontmatter_yields_its_rule_and_line() -> None:
    fm = read_frontmatter(_fm("title: a: b"))
    assert fm.fault == "a colon inside a value that is not quoted; quote the value"
    assert fm.fault_line == 0


def test_an_oversized_frontmatter_is_not_read() -> None:
    fm = read_frontmatter(_fm("k: " + "x" * 9000))
    assert fm.fault == TOO_LARGE


@pytest.mark.parametrize(
    ("yaml", "holds", "line"),
    [
        ("a: &x 1", "an anchor", 0),
        ("a: !!str 1", "an explicit tag", 0),
        ("- 1", "no mapping at its root", 0),
        ("a: 1\na: 2", "a key written twice in one mapping", 1),
        ("a:\n  b:\n    c:\n      d: 1", "nesting deeper than 2 levels", 2),
    ],
)
def test_the_shape_rule(yaml: str, holds: str, line: int) -> None:
    with pytest.raises(YamlShapeError) as refused:
        load_mapping(yaml, max_depth=2)
    assert (refused.value.rule, refused.value.line) == (f"the frontmatter holds {holds}", line)


def test_a_load_error_names_no_parser_text() -> None:
    with pytest.raises(YamlLoadError) as refused:
        load_mapping("a: [unclosed")
    assert refused.value.rule.startswith("the YAML parser raised ")
    assert refused.value.refusal.startswith("the frontmatter does not load: ")


def test_load_mapping_answers_the_root_node_and_the_mapping() -> None:
    root, data = load_mapping("b: 1\na: two")
    assert [k.value for k, _ in root.value] == ["b", "a"]
    assert data == {"b": 1, "a": "two"}


_D1 = "decision:3f9a0c2e7b1d4a55"
_D2 = "decision:77c2d1e09a4b6f18"


def test_decisions_scalar_property_list_and_key_shaped_scalar() -> None:
    """Fails when a `decisions:` sentence stops being a property, a list item that is no
    key stops being named (it warns not_a_key), or a single key written as a scalar is
    not read as one entry."""
    prose = read_frontmatter(_fm("decisions: We chose Postgres"))
    assert prose.properties == {"decisions": "We chose Postgres"} and prose.decisions == ()
    listed = read_frontmatter(_fm(f"decisions:\n  - We chose Postgres\n  - {_D1}\n  - [a]"))
    assert listed.decisions == ("We chose Postgres", _D1, "")
    assert "decisions" not in listed.properties and listed.skipped == ()
    one = read_frontmatter(_fm(f"decisions: memory:code-shop/{_D1}"))
    assert one.decisions == (f"memory:code-shop/{_D1}",) and one.properties == {}
    none = read_frontmatter(_fm("decisions:"))
    assert none.decisions == () and none.properties == {} and none.skipped == ()


_MERGE_CASES = [
    ("body only\n", f"---\ndecisions:\n  - {_D2}\n---\nbody only\n"),
    (
        "﻿# Title\r\nbody\r\n",
        f"﻿---\r\ndecisions:\r\n  - {_D2}\r\n---\r\n# Title\r\nbody\r\n",
    ),
    (
        "---\ntitle: x  # kept\n---\nbody\n",
        f"---\ntitle: x  # kept\ndecisions:\n  - {_D2}\n---\nbody\n",
    ),
    (
        f"---\ndecisions:\n  - {_D1}  # c\ntitle: x\n---\nbody\n",
        f"---\ndecisions:\n  - {_D1}  # c\n  - {_D2}\ntitle: x\n---\nbody\n",
    ),
    (
        f"---\ndecisions: [{_D1}, other/{_D1}]  # c\ntitle: x\n---\n",
        f"---\ndecisions:  # c\n  - {_D1}\n  - other/{_D1}\n  - {_D2}\ntitle: x\n---\n",
    ),
    (
        f"---\ndecisions: {_D1}  # why\ntitle: x\n---\n",
        f"---\ndecisions:\n  - {_D1}  # why\n  - {_D2}\ntitle: x\n---\n",
    ),
    (
        "---\ndecisions:  # none yet\ntitle: x\n---\n",
        f"---\ndecisions:  # none yet\n  - {_D2}\ntitle: x\n---\n",
    ),
    ("---\ndecisions: ~\ntitle: x\n---\n", f"---\ndecisions:\n  - {_D2}\ntitle: x\n---\n"),
    (
        f"---\ndecisions:\n  {_D1}\ntitle: x\n---\n",
        f"---\ndecisions:\n  - {_D1}\n  - {_D2}\ntitle: x\n---\n",
    ),
    (
        f"---\r\ndecisions:\r\n  [{_D1}]  # c\r\ntitle: x\r\n---\r\n",
        f"---\r\ndecisions:  # c\r\n  - {_D1}\r\n  - {_D2}\r\ntitle: x\r\n---\r\n",
    ),
]


@pytest.mark.parametrize(("text", "merged"), _MERGE_CASES)
def test_merge_decisions_cases(text: str, merged: str) -> None:
    """Fails when an item merged into any form of frontmatter changes another byte of the
    text, drops a comment, or leaves a list that does not read back as the entries before
    it and then the item."""
    out = merge_decisions(text, [_D2], home_ns="ns")
    assert (out.text, out.added, out.refused) == (merged, (_D2,), ())
    assert read_frontmatter(out.text).decisions[-1] == _D2


@pytest.mark.parametrize(
    ("text", "detail"),
    [
        ("---\ndecisions: We chose Postgres\n---\n", PROPERTY),
        ("---\ndecisions: {a: b}\n---\n", PROPERTY),
        (f"---\ndecisions: [\n  y/{_D1},  # retry\n  y/{_D2}\n]\n---\n", MULTILINE),
        ("---\ntitle: [\n---\n", "the YAML parser raised ParserError"),
        ("---\n" + "a: " + "x" * (FRONTMATTER_BYTES_MAX + 1) + "\n---\n", TOO_LARGE),
    ],
    ids=["property", "mapping", "multiline-flow", "unreadable", "oversize"],
)
def test_a_frontmatter_that_cannot_take_the_list_refuses_every_item(text: str, detail: str) -> None:
    """Fails when an item is written into a frontmatter that holds `decisions:` as no
    list, holds a bracketed list over several lines (its rewrite would drop the comments
    inside it), or cannot be read, or when the refusal does not say why."""
    out = merge_decisions(text, [_D1, f"x/{_D2}"], home_ns="ns")
    assert out.text == text and out.added == ()
    assert out.refused == (
        Refused(_D1, "not_merged", detail),
        Refused(f"x/{_D2}", "not_merged", detail),
    )


@pytest.mark.parametrize(
    ("text", "merged"),
    [
        (
            f"---\ndecisions:\n  - {_D1}  # c\ntitle: x\n---\n",
            f"---\ndecisions:\n  - {_D1}  # c\n  - {_D2}\ntitle: x\n---\n",
        ),
        (
            f"---\ndecisions:\n  - {_D1}\n\n# note\ntitle: x\n---\n",
            f"---\ndecisions:\n  - {_D1}\n  - {_D2}\n\n# note\ntitle: x\n---\n",
        ),
        (
            f"---\ntitle: x\ndecisions:\n    - {_D1}\n---\nbody\n",
            f"---\ntitle: x\ndecisions:\n    - {_D1}\n    - {_D2}\n---\nbody\n",
        ),
        (
            f"---\ndecisions:\n- {_D1}\ntitle: x\n---\n",
            f"---\ndecisions:\n- {_D1}\n- {_D2}\ntitle: x\n---\n",
        ),
        (
            f"---\r\ndecisions:\r\n  - {_D1}\r\ntitle: x\r\n---\r\n",
            f"---\r\ndecisions:\r\n  - {_D1}\r\n  - {_D2}\r\ntitle: x\r\n---\r\n",
        ),
        (
            "---\ndecisions:\n  - |\n    text\ntitle: x\n---\n",
            f"---\ndecisions:\n  - |\n    text\n  - {_D2}\ntitle: x\n---\n",
        ),
    ],
    ids=["key-after", "blank-and-comment", "last-key", "indentless", "crlf", "block-scalar"],
)
def test_merge_into_a_block_list_inserts_after_its_last_item(text: str, merged: str) -> None:
    """Fails when the new item is not the line right after the list's last item, at its
    dash column: past the blank and comment lines that follow the list, before them, on
    the item's comment line, in another newline style, or as a line the loader reads
    into another key."""
    out = merge_decisions(text, [_D2], home_ns="ns")
    assert out.text == merged
    _, data = load_mapping(out.text[4 : out.text.rindex("---")])
    assert data["decisions"][-1] == _D2


def test_merge_dedupes_bare_and_qualified() -> None:
    """Fails when a key the list names bare is added again in its qualified form (or
    memory: form): one address, one entry."""
    text = f"---\ndecisions:\n  - {_D1}\n---\n"
    for sent in (f"ns/{_D1}", f"memory:ns/{_D1}", f"{_D1}  # again"):
        out = merge_decisions(text, [sent], home_ns="ns")
        assert (out.text, out.added, out.refused) == (text, (), ())
    out = merge_decisions("body\n", [_D1, f"ns/{_D1}"], home_ns="ns")
    assert out.added == (_D1,)


def test_merge_takes_a_key_sent_with_a_trailing_newline() -> None:
    """Fails when a key read line by line, its line break still on, is refused not_a_key:
    only a line break inside an item refuses it."""
    sent = (f"{_D1}\n", f"{_D2}  # why\r\n")
    out = merge_decisions("body\n", sent, home_ns="ns")
    assert (out.added, out.refused) == (sent, ())
    assert out.text == f"---\ndecisions:\n  - {_D1}\n  - {_D2}  # why\n---\nbody\n"


def test_merge_keeps_an_items_comment() -> None:
    """Fails when an item's trailing comment is dropped, or written so YAML reads it as
    part of the key."""
    out = merge_decisions("body\n", [f"{_D1}  # retry policy"], home_ns="ns")
    line = out.text.splitlines()[2]
    assert line == f"  - {_D1}  # retry policy"
    assert read_frontmatter(out.text).decisions == (_D1,)


@pytest.mark.parametrize(
    "item",
    [
        "We chose Postgres",
        f"{_D1}  # a\n- {_D2}",
        f"{_D1}  # a - {_D2}",
        f"*alias/{_D1}",
        f"Upper/{_D1}",
        f"{_D1}  # a\tb",
    ],
    ids=["prose", "newline", "line-separator", "indicator", "bad-namespace", "control"],
)
def test_an_item_that_could_write_other_yaml_is_refused_not_a_key(item: str) -> None:
    """Fails when an item that is no key, or one whose text could end its line or open
    a YAML indicator, is written into the frontmatter."""
    text = "---\ntitle: x\n---\n"
    out = merge_decisions(text, [item], home_ns="ns")
    assert (out.text, out.added, out.refused) == (text, (), (Refused(item, "not_a_key"),))
