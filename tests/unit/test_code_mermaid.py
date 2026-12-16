"""The Mermaid builder escapes every label, numbers ids from sorted positions, renders each
fixture graph to its golden byte for byte, and `check_flowchart` accepts what it writes and
refuses what leaves the subset.

`LOOM_UPDATE_DIAGRAM_GOLDENS=1 python -m pytest tests/unit/test_code_mermaid.py` rewrites
`tests/fixtures/code_diagram/<name>.mmd` from `tests/fixtures/code_diagram_graphs.py`; read
the diff before committing it.
"""

from __future__ import annotations

import os
import random
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from server.code.domain.mermaid import (
    CLASSDEFS,
    EDGE_LABEL_ESCAPED_MAX,
    EDGE_LABEL_MAX,
    LABEL_MAX,
    MAX_EDGES,
    MAX_TEXT,
    NODE_LABEL_ESCAPED_MAX,
    TEXT_BUDGET,
    EdgeStyle,
    MEdge,
    MNode,
    MSubgraph,
    check_flowchart,
    decode_label,
    escape_label,
    node_ids,
    render_flowchart,
)
from server.code.domain.units import utf16_len
from tests.fixtures.code_diagram_graphs import ADVERSARIAL_LABELS, GRAPHS, FixtureGraph

GOLDENS = Path(__file__).resolve().parents[1] / "fixtures" / "code_diagram"
_UPDATE = os.environ.get("LOOM_UPDATE_DIAGRAM_GOLDENS") == "1"

# The entity table, written out apart from the module's so the tests check it, not reuse it.
_TABLE = {
    '"': "#quot;",
    "#": "#35;",
    "%": "#37;",
    "&": "#38;",
    ";": "#59;",
    "<": "#lt;",
    ">": "#gt;",
    "`": "#96;",
    "|": "#124;",
}


def _width(text: str, table: dict[str, str]) -> int:
    """Escaped UTF-16 units of raw text."""
    return sum(len(table[c]) if c in table else 2 if ord(c) > 0xFFFF else 1 for c in text)


def expected(text: str, limit: int = LABEL_MAX, escaped_limit: int = NODE_LABEL_ESCAPED_MAX) -> str:
    """What a label shows: control characters as spaces, the ends stripped, "?" for nothing
    left; over either cap, cut to `limit - 1` characters, then shortened from the end until
    the escaped text and a "…" fit `escaped_limit` (`:` is escaped too in a label holding
    `style` or `classDef`)."""
    clean = "".join(" " if ord(c) < 0x20 or c == "\x7f" else c for c in text).strip()
    if not clean:
        return "?"
    table = {**_TABLE, ":": "#58;"} if "style" in clean or "classDef" in clean else _TABLE
    if len(clean) <= limit and _width(clean, table) <= escaped_limit:
        return clean
    cut = clean[: limit - 1]
    while _width(cut, table) + 1 > escaped_limit:
        cut = cut[:-1]
    return cut + "…"


def _chart(*body: str) -> str:
    return "\n".join(["flowchart LR", *body]) + "\n"


# ---- escape_label ----------------------------------------------------------------------


@pytest.mark.parametrize(("char", "entity"), sorted(_TABLE.items()))
def test_each_special_character_becomes_its_entity_and_decodes_back(char: str, entity: str) -> None:
    assert escape_label(f"a{char}b") == f"a{entity}b"
    assert decode_label(f"a{entity}b") == f"a{char}b"


def test_control_characters_become_spaces_and_the_ends_are_stripped() -> None:
    assert escape_label("\x00a\tb\nc\r\x7f ") == "a b c"
    assert escape_label("".join(map(chr, range(0x20))) + "x\x7f") == "x"


@pytest.mark.parametrize("text", ["", "   ", "\n\t\x00"])
def test_an_empty_label_becomes_a_question_mark(text: str) -> None:
    assert escape_label(text) == "?"


def test_a_long_label_is_cut_on_raw_characters_before_escaping() -> None:
    assert escape_label("a" * LABEL_MAX) == "a" * LABEL_MAX
    assert escape_label("a" * 90) == "a" * (LABEL_MAX - 1) + "…"
    # The 79th character is an `&`: it is kept whole as its entity, never split.
    assert escape_label("a" * 78 + "&&&") == "a" * 78 + "#38;…"


def test_a_node_label_of_quotes_is_held_to_100_escaped_units() -> None:
    label = escape_label('"' * 80)
    assert label == "#quot;" * 16 + "…"
    assert utf16_len(label) <= NODE_LABEL_ESCAPED_MAX


def test_an_edge_label_of_semicolons_is_held_to_24_escaped_units() -> None:
    label = escape_label(";" * 24, EDGE_LABEL_MAX, EDGE_LABEL_ESCAPED_MAX)
    assert label == "#59;" * 5 + "…"
    assert utf16_len(label) <= EDGE_LABEL_ESCAPED_MAX


def test_a_label_of_emoji_counts_two_units_each() -> None:
    assert utf16_len("😀" * 80) == 160
    label = escape_label("😀" * 80)
    assert label == "😀" * 49 + "…"
    assert utf16_len(label) == 99


def test_a_lone_surrogate_counts_one_unit_as_in_javascript() -> None:
    # A label read from JSON can hold one; measuring it must not raise.
    assert utf16_len("\ud800") == 1
    assert utf16_len("a\udc00😀") == 4
    label = escape_label("\ud800😀" * 40)
    assert label == "\ud800😀" * 33 + "…"
    assert utf16_len(label) == NODE_LABEL_ESCAPED_MAX


@pytest.mark.parametrize("label", ADVERSARIAL_LABELS)
def test_an_adversarial_label_round_trips_and_stays_in_the_grammar(label: str) -> None:
    escaped = escape_label(label)
    assert decode_label(escaped) == expected(label)
    assert check_flowchart(_chart(f'n1["{escaped}"]')) == []


def test_a_label_naming_style_or_classdef_escapes_its_colons() -> None:
    # Mermaid drops the last `;` of a line matching `style.*:\S*#.*;` before it parses.
    assert escape_label("style::Builder<T>") == "style#58;#58;Builder#lt;T#gt;"
    assert escape_label("classDef x:y") == "classDef x#58;y"
    assert escape_label("ns::Builder<T>") == "ns::Builder#lt;T#gt;"
    assert decode_label(escape_label("style::Builder<T>")) == "style::Builder<T>"
    assert escape_label("style:" + "<" * 30) == "style#58;" + "#lt;" * 22 + "…"


def test_decoding_reads_each_entity_once() -> None:
    assert decode_label(escape_label("#35;")) == "#35;"
    assert decode_label("#35;quot;") == "#quot;"


# ---- node_ids --------------------------------------------------------------------------


def test_node_ids_order_graph_nodes_by_path_line_label_then_key() -> None:
    nodes = [
        MNode("e", "b", path="b.py", line=1),
        MNode("d", "a", path="b.py", line=1),
        MNode("c", "z", path="a.py", line=9),
        MNode("b", "z", path="a.py", line=2),
        MNode("a2", "same", path="a.py", line=2),
        MNode("a1", "same", path="a.py", line=2),
    ]
    ids, _ = node_ids(nodes)
    assert ids == {"a1": "n1", "a2": "n2", "b": "n3", "c": "n4", "d": "n5", "e": "n6"}


def test_the_more_node_takes_the_id_after_the_last_graph_node() -> None:
    nodes = [
        MNode("more", "3 more not shown", cls="more"),
        MNode("x", "x", path="x.py", line=1),
        MNode("y", "y", path="y.py", line=1, cls="external"),
    ]
    ids, _ = node_ids(nodes)
    assert ids == {"x": "n1", "y": "n2", "more": "n3"}


def test_subgraph_ids_follow_title_then_key() -> None:
    subgraphs = [MSubgraph("k2", "b"), MSubgraph("k3", "a"), MSubgraph("k1", "b")]
    _, groups = node_ids([], subgraphs)
    assert groups == {"k3": "g1", "k1": "g2", "k2": "g3"}


@pytest.mark.parametrize("name", sorted(GRAPHS))
def test_the_text_does_not_depend_on_the_input_order(name: str) -> None:
    graph = GRAPHS[name]
    rng = random.Random(name)
    nodes, edges, subgraphs = list(graph.nodes), list(graph.edges), list(graph.subgraphs)
    for items in (nodes, edges, subgraphs):
        rng.shuffle(items)
    shuffled = FixtureGraph(
        tuple(nodes), tuple(edges), tuple(subgraphs), graph.direction, graph.comment
    )
    assert shuffled.render() == graph.render()


@pytest.mark.parametrize(
    ("nodes", "subgraphs"),
    [
        pytest.param([MNode("a", "a", cls="more"), MNode("b", "b", cls="more")], [], id="two-more"),
        pytest.param([MNode("a", "a"), MNode("a", "b")], [], id="node-key-twice"),
        pytest.param(
            [MNode("a", "a")], [MSubgraph("s", "t"), MSubgraph("s", "u")], id="subgraph-key-twice"
        ),
        pytest.param([MNode("a", "a")], [MSubgraph("", "t")], id="empty-subgraph-key"),
    ],
)
def test_ambiguous_keys_are_refused(nodes: list[MNode], subgraphs: list[MSubgraph]) -> None:
    with pytest.raises(ValueError):
        node_ids(nodes, subgraphs)
    with pytest.raises(ValueError):
        render_flowchart(nodes, [], subgraphs=subgraphs)


@pytest.mark.parametrize(
    "subgraphs",
    [
        pytest.param([], id="group-not-declared"),
        pytest.param([MSubgraph("s", "t", parent="s")], id="own-parent"),
        pytest.param(
            [MSubgraph("s", "t", parent="u"), MSubgraph("u", "v", parent="s")], id="cycle"
        ),
    ],
)
def test_a_node_in_a_subgraph_that_is_not_drawn_is_refused(subgraphs: list[MSubgraph]) -> None:
    with pytest.raises(ValueError, match="not drawn"):
        render_flowchart([MNode("a", "a", group="s")], [], subgraphs=subgraphs)


def test_an_edge_to_a_key_that_is_not_a_node_is_refused() -> None:
    with pytest.raises(ValueError, match=r"not nodes: \['b'\]"):
        render_flowchart([MNode("a", "a")], [MEdge("a", "b")])


# ---- goldens ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(GRAPHS))
def test_each_fixture_graph_renders_to_its_golden(name: str) -> None:
    text = GRAPHS[name].render()
    golden = GOLDENS / f"{name}.mmd"
    if _UPDATE:
        golden.write_bytes(text.encode("utf-8"))
    assert golden.read_bytes() == text.encode("utf-8"), (
        f"{golden.name} differs; LOOM_UPDATE_DIAGRAM_GOLDENS=1 rewrites it"
    )


def test_the_goldens_hold_each_arrow_with_and_without_a_label() -> None:
    # Mermaid's parser reads only the goldens, so each edge form the builder writes is in one.
    forms = {(e.style, bool(e.label)) for graph in GRAPHS.values() for e in graph.edges}
    assert forms == {
        (style, labelled) for style in get_args(EdgeStyle) for labelled in (False, True)
    }


@pytest.mark.parametrize("golden", sorted(p.name for p in GOLDENS.glob("*.mmd")))
def test_every_golden_is_inside_the_subset(golden: str) -> None:
    assert check_flowchart((GOLDENS / golden).read_bytes().decode("utf-8")) == []


def test_the_largest_graph_stays_under_the_text_budget() -> None:
    graph = GRAPHS["max_size"]
    labels = [n.label for n in graph.nodes if n.cls != "more"]
    assert (len(labels), len(graph.edges), len(graph.subgraphs)) == (200, 400, 40)
    labels += [s.title for s in graph.subgraphs]
    assert {utf16_len(escape_label(label)) for label in labels} == {NODE_LABEL_ESCAPED_MAX}
    assert {utf16_len(escape_label(e.label)) for e in graph.edges} == {EDGE_LABEL_ESCAPED_MAX}
    assert utf16_len(graph.render()) < TEXT_BUDGET


def test_the_render_writes_the_documented_order() -> None:
    nodes = [
        MNode("seed", "seed", path="a.py", line=1, cls="touched", group="file"),
        MNode("callee", "callee", path="a.py", line=5, group="inner"),
        MNode("ext", "json.dumps", cls="external"),
        MNode("more", "2 more not shown", cls="more"),
    ]
    subgraphs = [MSubgraph("file", "a.py"), MSubgraph("inner", "inner", parent="file")]
    edges = [
        MEdge("seed", "ext", style="dotted"),
        MEdge("seed", "callee", "2 sites", style="thick"),
    ]
    text = render_flowchart(nodes, edges, direction="TB", subgraphs=subgraphs, comment="c 1a2b3c4")
    assert text == (
        "flowchart TB\n"
        "%% c 1a2b3c4\n"
        'subgraph g1 ["a.py"]\n'
        '  subgraph g2 ["inner"]\n'
        '    n3["callee"]\n'
        "  end\n"
        '  n2["seed"]\n'
        "end\n"
        'n1["json.dumps"]\n'
        'n4["2 more not shown"]\n'
        "n2 -.-> n1\n"
        'n2 ==>|"2 sites"| n3\n'
        f"{CLASSDEFS['touched']}\n{CLASSDEFS['more']}\n{CLASSDEFS['external']}\n"
        "class n2 touched\n"
        "class n4 more\n"
        "class n1 external\n"
    )


# ---- check_flowchart -------------------------------------------------------------------

_NODES = ('n1["a"]', 'n2["b"]')
_TOUCHED = CLASSDEFS["touched"]


def _sized(units: int) -> str:
    """A chart inside the subset but for its size, `units` UTF-16 units long (its comment pads it)."""
    short = _chart("%% a", *_NODES)
    return _chart("%% a" + "a" * (units - utf16_len(short)), *_NODES)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        pytest.param(_chart('end["x"]'), "not a statement", id="id-end"),
        pytest.param(_chart(*_NODES, "n3"), "not a statement", id="implicit-node"),
        pytest.param(_chart(*_NODES, "n1 --> n3"), "edge end n3", id="undefined-edge-end"),
        pytest.param(_chart('subgraph g1 ["a"]', '  n1["a"]'), "g1 is not closed", id="unbalanced"),
        pytest.param(
            _chart(
                'subgraph g1 ["a"]',
                '  subgraph g2 ["b"]',
                '    subgraph g3 ["c"]',
                '      n1["a"]',
                "    end",
                "  end",
                "end",
            ),
            "nests deeper than 2",
            id="nesting-3",
        ),
        pytest.param(_chart('n1["a"b"]'), "not a statement", id="raw-quote"),
        pytest.param(_chart(*_NODES, "click n1 call x()"), "not a statement", id="click"),
        pytest.param(_chart(*_NODES, "style n1 fill:#f00"), "not a statement", id="style"),
        pytest.param(_chart("%%{init: {}}%%", *_NODES), "not a statement", id="init-directive"),
        pytest.param(
            _chart("%% a %%{init: {}}%%", *_NODES), "not a statement", id="directive-in-comment"
        ),
        pytest.param(
            _chart(*_NODES, *["n1 --> n2"] * (MAX_EDGES + 1)),
            f"more than {MAX_EDGES} edges",
            id="501-edges",
        ),
        pytest.param(
            _sized(MAX_TEXT + 1),
            f"over Mermaid's {MAX_TEXT}",
            id="50001-units",
        ),
        pytest.param(
            _chart(*_NODES, "classDef touched fill:#f00"), "not a statement", id="unknown-classdef"
        ),
        pytest.param(
            _chart(*_NODES, _TOUCHED, "class n3 touched"), "member n3", id="class-undefined"
        ),
        pytest.param(
            _chart('n1["a"]', "n1 --> n1", 'n2["b"]'), "after an edge", id="node-after-edge"
        ),
        pytest.param(
            _chart('subgraph g1 ["a"]', 'n1["a"]', "end"), "indented 0 spaces, not 2", id="indent"
        ),
        pytest.param('flowchart LR\nn1["a"]', "does not end with a newline", id="no-final-newline"),
        pytest.param('flowchart RL\nn1["a"]\n', "first line", id="header"),
        pytest.param('n1["a"]\n', "first line", id="no-header"),
        pytest.param("", "first line", id="empty"),
        pytest.param(_chart('n1["a"]', "", 'n2["b"]'), "a blank line", id="blank-line"),
        pytest.param(_chart('n1["a"]', 'n1["b"]'), "defined twice", id="duplicate-node"),
        pytest.param(_chart('subgraph g1 ["a"]', "end"), "holds no node", id="empty-subgraph"),
        pytest.param(_chart("end"), "no open subgraph", id="stray-end"),
        pytest.param(_chart('n1["style::B#lt;T#gt;"]'), "Mermaid drops", id="style-colon"),
        pytest.param(_chart(f'n1["{"a" * (LABEL_MAX + 1)}"]'), "longer than 80", id="long-label"),
        pytest.param(
            _chart(*_NODES, 'n1 -->|"' + "a" * 25 + '"| n2'), "longer than 24", id="long-edge-label"
        ),
        pytest.param(
            _chart(*_NODES, _TOUCHED, CLASSDEFS["more"], "class n1 touched", "class n1 more"),
            "second class",
            id="two-classes",
        ),
        pytest.param(
            _chart(*_NODES, "class n1 touched", _TOUCHED), "before its classDef", id="class-first"
        ),
        pytest.param(
            _chart('subgraph g1 ["a"]', '  n1["a"]', "  n1 --> n1", "end"),
            "inside a subgraph",
            id="edge-inside",
        ),
        pytest.param(
            _chart(*[f'subgraph g{i} ["a"]\n  n{i}["a"]\nend' for i in range(1, 42)]),
            "more than 40 subgraphs",
            id="41-subgraphs",
        ),
    ],
)
def test_a_text_outside_the_subset_is_refused(text: str, problem: str) -> None:
    problems = check_flowchart(text)
    assert any(problem in p for p in problems), problems


def test_the_limits_themselves_pass() -> None:
    assert check_flowchart(_chart(*_NODES, *["n1 --> n2"] * MAX_EDGES)) == []
    at_limit = _sized(MAX_TEXT)
    assert utf16_len(at_limit) == MAX_TEXT
    assert check_flowchart(at_limit) == []
    assert utf16_len(_sized(MAX_TEXT + 1)) == MAX_TEXT + 1


# ---- property ----------------------------------------------------------------------------

# Characters the builder escapes or blanks, Mermaid syntax, CJK and a non-BMP emoji, mixed
# with any character; and runs of the words that make Mermaid drop a `;`.
_ALPHABET = st.one_of(
    st.sampled_from(
        sorted({*_TABLE, "\x00", "\t", "\n", "\r", "\x7f", " ", "-", "o", "x", "{", "😀", "调"})
    ),
    st.characters(),
)
_LABELS = st.one_of(
    st.text(_ALPHABET, max_size=90),
    st.lists(
        st.sampled_from(["style", "classDef", ":", "::", "#", ";", "<", " ", "x"]), max_size=30
    ).map("".join),
)
_STYLES: tuple[EdgeStyle, ...] = ("solid", "thick", "dotted")
_NODE_LINE = re.compile(r' *(n\d+)\["(.*)"\]')
_SUBGRAPH_LINE = re.compile(r' *subgraph (g\d+) \["(.*)"\]')
_EDGE_LABEL = re.compile(r'n\d+ \S+\|"(.*)"\| n\d+')


@st.composite
def _graphs(draw: st.DrawFn) -> tuple[list[MNode], list[MEdge], list[MSubgraph]]:
    """A DAG of 1 to 200 nodes and up to 400 edges in up to 40 subgraphs nested at most two
    deep, its labels drawn from a pool of adversarial text; the shape comes from a seeded
    generator, so a large graph stays within hypothesis's data budget."""
    labels = draw(st.lists(_LABELS, min_size=1, max_size=16))
    size = draw(st.integers(1, 200))
    rng = random.Random(draw(st.integers(0, 2**32)))
    tops = rng.randint(0, 20)
    subgraphs = [MSubgraph(f"t{i}", rng.choice(labels)) for i in range(tops)]
    if tops:
        subgraphs += [
            MSubgraph(f"c{i}", rng.choice(labels), parent=f"t{rng.randrange(tops)}")
            for i in range(rng.randint(0, 40 - tops))
        ]
    groups = ["", *(s.key for s in subgraphs)]
    nodes = [
        MNode(
            f"k{i}",
            rng.choice(labels),
            path=rng.choice(["", "a.py", "b/c.py"]),
            line=rng.randrange(4),
            cls=rng.choice(["", "touched", "external"]),
            group=rng.choice(groups),
        )
        for i in range(size)
    ]
    if rng.random() < 0.5:
        nodes[-1] = replace(nodes[-1], cls="more")
    held = {n.group for n in nodes}
    held |= {s.parent for s in subgraphs if s.key in held}
    pairs = (
        {tuple(sorted(rng.sample(range(size), 2))) for _ in range(rng.randint(0, 400))}
        if size > 1
        else set()
    )
    edges = [
        MEdge(f"k{a}", f"k{b}", rng.choice(["", *labels]), rng.choice(_STYLES))
        for a, b in sorted(pairs)
    ]
    return nodes, edges, [s for s in subgraphs if s.key in held]


@settings(
    max_examples=40,
    derandomize=True,
    database=None,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(_graphs())
def test_any_graph_renders_inside_the_subset_and_the_budget(
    graph: tuple[list[MNode], list[MEdge], list[MSubgraph]],
) -> None:
    nodes, edges, subgraphs = graph
    text = render_flowchart(
        nodes, edges, subgraphs=subgraphs, comment="code.diagram calls at 0123abc"
    )
    assert check_flowchart(text) == []
    assert utf16_len(text) < TEXT_BUDGET
    ids, groups = node_ids(nodes, subgraphs)
    shown = {
        m[1]: decode_label(m[2]) for line in text.split("\n") if (m := _NODE_LINE.fullmatch(line))
    }
    assert {ids[n.key]: expected(n.label) for n in nodes} == shown
    titles = {
        m[1]: decode_label(m[2])
        for line in text.split("\n")
        if (m := _SUBGRAPH_LINE.fullmatch(line))
    }
    assert {groups[s.key]: expected(s.title) for s in subgraphs} == titles
    edge_labels = Counter(
        decode_label(m[1]) for line in text.split("\n") if (m := _EDGE_LABEL.fullmatch(line))
    )
    assert (
        Counter(expected(e.label, EDGE_LABEL_MAX, EDGE_LABEL_ESCAPED_MAX) for e in edges if e.label)
        == edge_labels
    )
