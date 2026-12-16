"""Mermaid flowchart text from nodes and edges, in a subset `check_flowchart` verifies.

The builder writes one closed subset of the flowchart grammar. Ids come from sorted
positions (`n1`, `g1`), never from user text, so no label can form a keyword such as
`end` or an edge such as `o--x`. Every label is quoted and entity-escaped, and styling is
the three `CLASSDEFS` lines. `check_flowchart` holds a text to that subset line by line
and is cheap enough to run on every reply, so a builder bug fails the request instead of
sending text that does not parse. Mermaid's own parser reads every golden file in
`tests/fixtures/code_diagram/` (`frontend/src/lib/mermaidGolden.test.ts`), which ties the
subset to the real grammar.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from server.code.domain.units import utf16_len

NodeClass = Literal["", "touched", "more", "external"]
EdgeStyle = Literal["solid", "thick", "dotted"]
Direction = Literal["LR", "TB"]

# not a setting: Mermaid's `maxTextSize` default, in UTF-16 units; a longer text does not render.
MAX_TEXT = 50_000
# The longest text the diagram caps (200 nodes, 400 edges, 40 subgraphs) render to with every
# label at its escaped cap: at most 113 UTF-16 units per node line, 126 per subgraph with its
# `end`, 45 per edge, and under 1,960 for the header, comment, `more` node and class lines.
# not a setting: the sum above, which follows from the caps it names and the label caps below.
TEXT_BUDGET = 47_600
# not a setting: Mermaid's `maxEdges` default.
MAX_EDGES = 500
# not a setting: raw characters of a node or subgraph label; a longer one is cut and ends in "…".
LABEL_MAX = 80
# not a setting: escaped UTF-16 units of a node or subgraph label, the width TEXT_BUDGET assumes.
NODE_LABEL_ESCAPED_MAX = 100
# Raw characters and escaped UTF-16 units of an edge label, which is generated text (a count, a
# contract kind).
EDGE_LABEL_MAX = 24  # not a setting: TEXT_BUDGET assumes it.
EDGE_LABEL_ESCAPED_MAX = 24  # not a setting: TEXT_BUDGET assumes it.
# Subgraphs in one diagram, and how deep they nest.
SUBGRAPHS_MAX = 40  # not a setting: TEXT_BUDGET assumes it.
NESTING_MAX = 2  # not a setting: TEXT_BUDGET's indentation assumes it.

# Explicit text colours keep the three fills readable on a dark theme; unclassed nodes take
# the theme's colours.
CLASSDEFS: Mapping[str, str] = MappingProxyType(
    {
        "touched": "classDef touched fill:#fff3bf,stroke:#e8590c,stroke-width:2px,color:#212529",
        "more": "classDef more fill:#f1f3f5,stroke:#868e96,stroke-dasharray:4 3,color:#212529",
        "external": "classDef external fill:#e7f5ff,stroke:#1c7ed6,color:#212529",
    }
)


@dataclass(frozen=True, slots=True)
class MNode:
    key: str  # the caller's stable key (symbol id, directory, namespace); never rendered
    label: str  # raw text; the builder escapes it
    path: str = ""
    line: int = 0
    cls: NodeClass = ""
    group: str = ""  # MSubgraph.key; "" is the top level


@dataclass(frozen=True, slots=True)
class MEdge:
    src: str  # MNode.key
    dst: str
    label: str = ""  # generated text only (counts, a contract kind)
    style: EdgeStyle = "solid"


@dataclass(frozen=True, slots=True)
class MSubgraph:
    key: str
    title: str  # raw text
    parent: str = ""  # MSubgraph.key; "" is the top level


# `%` is escaped too: Mermaid reads `%%` as the start of a comment, and `%%{` as a directive,
# even inside a quoted label. `&` is escaped so text such as `&lt;` never reaches a browser
# as an entity.
_ENTITIES: Mapping[str, str] = MappingProxyType(
    {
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
)
# Before it parses, Mermaid drops the last `;` of a line this matches, which shows the entity
# that `;` ends as text. A label holding `style` or `classDef` has its `:` escaped as well, so
# no label can match.
_MANGLED = re.compile(r"(?:style|classDef).*:\S*#.*;")
_WITH_COLON: Mapping[str, str] = MappingProxyType({**_ENTITIES, ":": "#58;"})
_PLAIN_TABLE = str.maketrans(dict(_ENTITIES))
_COLON_TABLE = str.maketrans(dict(_WITH_COLON))
_CONTROLS = str.maketrans(dict.fromkeys([*range(0x20), 0x7F], " "))
_ENTITY = re.compile("|".join(map(re.escape, _WITH_COLON.values())))
_DECODED = {entity: char for char, entity in _WITH_COLON.items()}
_ARROWS: Mapping[EdgeStyle, str] = MappingProxyType(
    {"solid": "-->", "thick": "==>", "dotted": "-.->"}
)


def escape_label(
    text: str, limit: int = LABEL_MAX, escaped_limit: int = NODE_LABEL_ESCAPED_MAX
) -> str:
    """`text` as a quoted label's content: control characters become spaces, the ends are
    stripped, the characters `_ENTITIES` names become entities (and `:` in a label holding
    `style` or `classDef`), and an empty label is "?".

    A label over `limit` characters, or whose escaped text is over `escaped_limit` UTF-16
    units, keeps its longest prefix that fits both with a "…" after it. The cut is made on
    raw characters before escaping, so an entity is never split."""
    clean = text.translate(_CONTROLS).strip()
    if not clean:
        return "?"
    table = _COLON_TABLE if "style" in clean or "classDef" in clean else _PLAIN_TABLE
    escaped = clean.translate(table)
    if len(clean) <= limit and utf16_len(escaped) <= escaped_limit:
        return escaped
    room, kept = escaped_limit - 1, 0  # "…" takes one unit
    for char in clean[: limit - 1]:
        room -= utf16_len(char.translate(table))
        if room < 0:
            break
        kept += 1
    return clean[:kept].translate(table) + "…"


def decode_label(text: str) -> str:
    """The text an escaped label shows: each entity `escape_label` writes, decoded once."""
    return _ENTITY.sub(lambda m: _DECODED[m[0]], text)


def _positions(
    nodes: Sequence[MNode], subgraphs: Sequence[MSubgraph]
) -> tuple[dict[str, int], dict[str, int]]:
    """Each node's and subgraph's 1-based position: graph nodes by (path, line, label, key),
    then the `more` node; subgraphs by (title, key). The key breaks exact ties, so the order
    and the text do not depend on the input order."""
    drawn = sorted(
        (n for n in nodes if n.cls != "more"), key=lambda n: (n.path, n.line, n.label, n.key)
    )
    more = [n for n in nodes if n.cls == "more"]
    if len(more) > 1:
        raise ValueError(f"{len(more)} nodes of class 'more'; a diagram has at most one")
    node_at = {n.key: i for i, n in enumerate([*drawn, *more], 1)}
    group_at = {
        s.key: i for i, s in enumerate(sorted(subgraphs, key=lambda s: (s.title, s.key)), 1)
    }
    if len(node_at) != len(nodes) or len(group_at) != len(subgraphs) or "" in group_at:
        raise ValueError("node keys and subgraph keys must be unique, and a subgraph key not empty")
    return node_at, group_at


def node_ids(
    nodes: Sequence[MNode], subgraphs: Sequence[MSubgraph] = ()
) -> tuple[dict[str, str], dict[str, str]]:
    """The Mermaid id `render_flowchart` gives each node key (`n1`…) and subgraph key (`g1`…)."""
    node_at, group_at = _positions(nodes, subgraphs)
    return {k: f"n{i}" for k, i in node_at.items()}, {k: f"g{i}" for k, i in group_at.items()}


def render_flowchart(
    nodes: Sequence[MNode],
    edges: Sequence[MEdge],
    *,
    direction: Direction = "LR",
    subgraphs: Sequence[MSubgraph] = (),
    comment: str = "",
) -> str:
    """The flowchart text for a graph, the same for any order of its inputs.

    In order: the header; `%% comment` when set (generated text, never user text); the
    subgraphs in id order, each holding its child subgraphs and then its nodes; the
    top-level nodes; the edges by (source, target, style, label); the `classDef` lines of
    the classes used; one `class` line per class. The caller merges duplicate edges and
    keeps within the caps (`TEXT_BUDGET`); `check_flowchart` verifies the result."""
    node_at, group_at = _positions(nodes, subgraphs)
    members: defaultdict[str, list[MNode]] = defaultdict(list)
    for node in sorted(nodes, key=lambda n: node_at[n.key]):
        members[node.group].append(node)
    children: defaultdict[str, list[MSubgraph]] = defaultdict(list)
    for sub in sorted(subgraphs, key=lambda s: group_at[s.key]):
        children[sub.parent].append(sub)
    lines = [f"flowchart {direction}"]
    if comment:
        lines.append(f"%% {comment}")

    def block(parent: str, pad: str) -> int:
        """Write `parent`'s subgraphs, then its nodes; return how many of both it wrote."""
        written = 0
        for sub in children[parent]:
            lines.append(f'{pad}subgraph g{group_at[sub.key]} ["{escape_label(sub.title)}"]')
            written += 1 + block(sub.key, pad + "  ")
            lines.append(f"{pad}end")
        lines.extend(f'{pad}n{node_at[n.key]}["{escape_label(n.label)}"]' for n in members[parent])
        return written + len(members[parent])

    # Only what hangs off the top level is written: a group or parent naming no subgraph, or
    # subgraphs that are each other's parents, would drop a node without this check.
    if block("", "") != len(nodes) + len(subgraphs):
        raise ValueError("a node or subgraph is in a subgraph that is not drawn")
    # Mermaid would draw an unknown end as an implicit node, labelled with its id.
    if loose := {key for e in edges for key in (e.src, e.dst)} - node_at.keys():
        raise ValueError(f"edge ends that are not nodes: {sorted(loose)[:3]}")
    for src, dst, style, label in sorted(
        (
            node_at[e.src],
            node_at[e.dst],
            e.style,
            escape_label(e.label, EDGE_LABEL_MAX, EDGE_LABEL_ESCAPED_MAX) if e.label else "",
        )
        for e in edges
    ):
        arrow = _ARROWS[style] + (f'|"{label}"|' if label else "")
        lines.append(f"n{src} {arrow} n{dst}")
    classed: defaultdict[str, list[int]] = defaultdict(list)
    for node in nodes:
        if node.cls:
            classed[node.cls].append(node_at[node.key])
    used = [cls for cls in CLASSDEFS if cls in classed]
    lines.extend(CLASSDEFS[cls] for cls in used)
    lines.extend(f"class {','.join(f'n{i}' for i in sorted(classed[cls]))} {cls}" for cls in used)
    return "\n".join(lines) + "\n"


_ID = r"n[1-9][0-9]{0,3}"
_GID = r"g[1-9][0-9]{0,2}"
_SPECIAL = re.escape("".join(_ENTITIES))
_NAMES = "|".join(entity[1:-1] for entity in _WITH_COLON.values())
# A label: no character escape_label escapes or turns into a space, and only its entities.
_TEXT = rf"(?:[^{_SPECIAL}\x00-\x1f\x7f]|#(?:{_NAMES});)+"
_HEADER = re.compile(r"flowchart (?:LR|TB)")
# No `%` in the text and no `{` first, so a comment can never hold a `%%{` directive.
_COMMENT = re.compile(r"%% [^{%\x00-\x1f\x7f][^%\x00-\x1f\x7f]*")
_NODE = re.compile(rf'({_ID})\["({_TEXT})"\]')
_SUBGRAPH = re.compile(rf'subgraph ({_GID}) \["({_TEXT})"\]')
_EDGE = re.compile(rf'({_ID}) (?:-->|==>|-\.->)(?:\|"({_TEXT})"\|)? ({_ID})')
_CLASS = re.compile(rf"class ({_ID}(?:,{_ID})*) ({'|'.join(CLASSDEFS)})")
_CLASSDEF_LINES = {line: cls for cls, line in CLASSDEFS.items()}


@dataclass(slots=True)
class _Check:
    """One `check_flowchart` pass: what is defined so far, and the problems found."""

    problems: list[str] = field(default_factory=list)
    line: int = 0
    nodes: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)
    open: list[str] = field(default_factory=list)  # open subgraph ids, outermost first
    held: list[int] = field(default_factory=list)  # nodes each open subgraph holds so far
    edges: int = 0
    defined: set[str] = field(default_factory=set)  # classes whose classDef was written
    classed: set[str] = field(default_factory=set)

    def bad(self, problem: str) -> None:
        self.problems.append(f"line {self.line}: {problem}")

    def label(self, text: str, limit: int) -> None:
        if len(decode_label(text)) > limit:
            self.bad(f"a label longer than {limit} characters")
        if _MANGLED.search(text):
            self.bad("a label with `style` or `classDef` before a `:`, whose `;` Mermaid drops")

    def statement(self, body: str) -> None:
        if not body:
            self.bad("a blank line")
        elif body == "end":
            self.end()
        elif m := _NODE.fullmatch(body):
            self.node(m[1], m[2])
        elif m := _SUBGRAPH.fullmatch(body):
            self.subgraph(m[1], m[2])
        elif self.open and (
            _EDGE.fullmatch(body) or _CLASS.fullmatch(body) or body in _CLASSDEF_LINES
        ):
            self.bad("an edge or a class line inside a subgraph")
        elif m := _EDGE.fullmatch(body):
            self.edge(m[1], m[2], m[3])
        elif body in _CLASSDEF_LINES:
            self.classdef(_CLASSDEF_LINES[body])
        elif m := _CLASS.fullmatch(body):
            self.class_line(m[1].split(","), m[2])
        else:
            self.bad("not a statement of the subset (header, comment, node, subgraph, edge, class)")

    def node(self, nid: str, text: str) -> None:
        if nid in self.nodes:
            self.bad(f"node {nid} is defined twice")
        if self.edges:
            self.bad(f"node {nid} is defined after an edge")
        self.label(text, LABEL_MAX)
        self.nodes.add(nid)
        if self.held:
            self.held[-1] += 1

    def subgraph(self, gid: str, title: str) -> None:
        if gid in self.groups:
            self.bad(f"subgraph {gid} is defined twice")
        if self.edges:
            self.bad(f"subgraph {gid} is opened after an edge")
        if len(self.open) == NESTING_MAX:
            self.bad(f"subgraph {gid} nests deeper than {NESTING_MAX}")
        if len(self.groups) == SUBGRAPHS_MAX:
            self.bad(f"more than {SUBGRAPHS_MAX} subgraphs")
        self.label(title, LABEL_MAX)
        self.groups.add(gid)
        self.open.append(gid)
        self.held.append(0)

    def end(self) -> None:
        if not self.open:
            self.bad("`end` with no open subgraph")
            return
        gid, held = self.open.pop(), self.held.pop()
        if not held:
            self.bad(f"subgraph {gid} holds no node")
        elif self.held:
            self.held[-1] += held

    def edge(self, src: str, text: str | None, dst: str) -> None:
        for end in (src, dst):
            if end not in self.nodes:
                self.bad(f"edge end {end} is not a defined node")
        if text is not None:
            self.label(text, EDGE_LABEL_MAX)
        self.edges += 1
        if self.edges == MAX_EDGES + 1:
            self.bad(f"more than {MAX_EDGES} edges")

    def classdef(self, cls: str) -> None:
        if cls in self.defined:
            self.bad(f"classDef {cls} is written twice")
        self.defined.add(cls)

    def class_line(self, members: list[str], cls: str) -> None:
        if cls not in self.defined:
            self.bad(f"class {cls} is used before its classDef")
        for nid in members:
            if nid not in self.nodes:
                self.bad(f"class member {nid} is not a defined node")
            elif nid in self.classed:
                self.bad(f"node {nid} has a second class")
            self.classed.add(nid)


def check_flowchart(text: str) -> list[str]:
    """The ways `text` leaves the subset `render_flowchart` writes, as "line N: problem";
    [] when it is inside it.

    Line 1 is the header and line 2 may be a comment, whose text holds no `%` and does not
    start with `{`. Every other line is a node, a subgraph or its `end`, an edge, a
    `CLASSDEFS` line or a `class` line, indented two spaces per open subgraph. Ids are
    unique; nodes and subgraphs come before the first edge; edge ends and class members
    are defined nodes; each `classDef` line is written once; a node has at most one class,
    whose `classDef` comes first. Subgraphs balance, hold a node, nest at most
    `NESTING_MAX` deep and number at most `SUBGRAPHS_MAX`, and no edge, `classDef` or
    `class` line comes inside one. Labels decode to at most `LABEL_MAX` characters
    (`EDGE_LABEL_MAX` on an edge), and none has `style` or `classDef` before a `:`
    (`_MANGLED`): Mermaid drops the last `;` of such a line. The text keeps to `MAX_EDGES`
    and `MAX_TEXT`, and the only blank line is the final newline."""
    check = _Check()
    lines = text.split("\n")  # only "\n": str.splitlines also splits on characters a label may hold
    if lines[-1]:
        check.line = len(lines)
        check.bad("the text does not end with a newline")
    else:
        lines.pop()
    check.line = 1
    if not lines or not _HEADER.fullmatch(lines[0]):
        check.bad("the first line is not `flowchart LR` or `flowchart TB`")
    first = 2 if len(lines) > 1 and _COMMENT.fullmatch(lines[1]) else 1
    for number, line in enumerate(lines[first:], first + 1):
        check.line = number
        body = line.lstrip(" ")
        want = 2 * max(len(check.open) - (body == "end"), 0)
        if len(line) - len(body) != want:
            check.bad(f"indented {len(line) - len(body)} spaces, not {want}")
        check.statement(body)
    for gid in check.open:
        check.bad(f"subgraph {gid} is not closed")
    if (size := utf16_len(text)) > MAX_TEXT:
        check.bad(f"the text is {size} UTF-16 units, over Mermaid's {MAX_TEXT}")
    return check.problems
