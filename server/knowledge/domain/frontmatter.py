"""What a document's YAML frontmatter declares to Loom.

The anchor keys other tools already write (`paths`, `globs`, `applyTo`,
`fileMatchPattern`, `covers`), the link keys, the decisions a document rests on
(`decisions:`), the `loom-*` switches, and every other top-level scalar as a property. A
frontmatter is read with the hardened loader (`server.core.yaml_shape`); one it refuses
yields a `fault` and nothing else, and the write that holds it is stored anyway.
`merge_decisions` adds keys to the `decisions:` list of a text, every other byte kept.

Pure: no I/O, no cache (tenant text never outlives the request).
"""

from __future__ import annotations

import math
import types
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal, NamedTuple

import yaml

from server.core.naming import validate_namespace_name
from server.core.yaml_shape import (
    FRONTMATTER_BYTES_MAX,
    YamlLoadError,
    YamlShapeError,
    load_mapping,
)
from server.knowledge.domain.decision_links import FM_KEY, parse_ref, split_comment
from server.knowledge.domain.section_split import frontmatter_block

ANCHOR_KEYS: tuple[str, ...] = ("paths", "globs", "applyTo", "fileMatchPattern", "covers")
LINK_KEYS: tuple[str, ...] = ("replaces", "supersedes")
DECISION_KEYS: tuple[str, ...] = (FM_KEY,)
LOOM_KEYS: tuple[str, ...] = ("loom-repo", "loom-auto-anchors", "loom-check")
PROPERTIES_MAX = 32  # not a setting: a property filter reads a bounded map
PROPERTY_KEY_CHARS_MAX = 64  # not a setting: a property filter reads a bounded map
PROPERTY_VALUE_CHARS_MAX = 256  # not a setting: a property filter reads a bounded map
PROPERTY_FILTERS_MAX = 4  # not a setting: the pairs one list matches, each a map lookup
TOO_LARGE = f"the frontmatter is over {FRONTMATTER_BYTES_MAX:,} bytes"


@dataclass(frozen=True)
class Frontmatter:
    found: bool
    body_offset: int  # where the body starts in the stored text
    anchors: tuple[tuple[str, tuple[str, ...]], ...] = ()  # (key, entries), in YAML order
    # ("replaces" | "supersedes", address as written; '' for an entry that is no scalar)
    links: tuple[tuple[str, str], ...] = ()
    # the `decisions:` entries as written, in order; '' for a list item that is no scalar
    decisions: tuple[str, ...] = ()
    repo: str = ""  # loom-repo; '' unset
    auto_anchors: bool | None = None  # loom-auto-anchors
    check: bool | None = None  # loom-check
    properties: Mapping[str, str] = field(default_factory=lambda: types.MappingProxyType({}))
    skipped: tuple[str, ...] = ()  # "key: why" for each property left out
    fault: str = ""  # '' or why the frontmatter was not read; then all else is empty
    fault_line: int = 0  # 0-based YAML line of the fault
    # (key, reason): reason is not_a_string, not_a_list or not_a_boolean
    bad_entries: tuple[tuple[str, str], ...] = ()


NO_FRONTMATTER = Frontmatter(found=False, body_offset=0)


def property_text(value: Any) -> str | None:
    """A scalar's served text: a str as is, a bool `true`/`false`, a number as its
    shortest repr without an exponent, a date or a datetime in ISO 8601; None for a
    list, a mapping or null."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):  # before int: a bool is an int
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        # From the shortest repr, not format(value, "f"), which rounds to six decimals.
        return format(Decimal(repr(value)).normalize(), "f")
    if isinstance(value, date):  # a datetime is a date
        return value.isoformat()
    return None


def _split_commas(text: str) -> list[str]:
    """`text` split on the commas outside braces: `src/{a,b}/**, docs/x` is two entries."""
    parts: list[str] = []
    depth = start = 0
    for i, ch in enumerate(text):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(depth - 1, 0)
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def entries(value: Any) -> tuple[tuple[str, ...], str]:
    """(entries, fault): an anchor key's entries, from a list of strings or one
    comma-separated string, each stripped and the empty ones dropped; fault '' or
    `not_a_list` / `not_a_string` (a list item that is no string; the strings are kept)."""
    if isinstance(value, str):
        return tuple(p.strip() for p in _split_commas(value) if p.strip()), ""
    if isinstance(value, list):
        kept = tuple(v.strip() for v in value if isinstance(v, str) and v.strip())
        fault = "" if all(isinstance(v, str) for v in value) else "not_a_string"
        return kept, fault
    return (), "not_a_list"


def link_entries(value: Any) -> tuple[str, ...]:
    """A link key's entries: one comma-separated string's parts, or a list's items, each
    stripped. A scalar item is its served text; any other item is '' (not an address);
    a key with no value names none."""
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(p.strip() for p in _split_commas(value) if p.strip())
    items = value if isinstance(value, list) else [value]
    return tuple((property_text(v) or "").strip() for v in items)


def _key_shaped(value: Any) -> bool:
    """Whether a `decisions:` scalar names one decision; any other stays a property."""
    return isinstance(value, str) and parse_ref(value, "-") is not None


class _Reading:
    """What `read_frontmatter` gathers while it walks the keys in YAML order."""

    def __init__(self) -> None:
        self.anchors: list[tuple[str, tuple[str, ...]]] = []
        self.links: list[tuple[str, str]] = []
        self.decisions: list[str] = []
        self.repo = ""
        self.switches: dict[str, bool] = {}
        self.properties: dict[str, str] = {}
        self.skipped: list[str] = []
        self.bad: list[tuple[str, str]] = []

    def take(self, key: str, value: Any) -> None:
        if key in ANCHOR_KEYS:
            found, fault = entries(value)
            self.anchors.append((key, found))
            if fault:
                self.bad.append((key, fault))
        elif key in LINK_KEYS:
            self.links.extend((key, entry) for entry in link_entries(value))
        elif key in DECISION_KEYS and value is None:
            pass  # names no decision, and is no property
        elif key in DECISION_KEYS and (isinstance(value, list) or _key_shaped(value)):
            items = value if isinstance(value, list) else [value]
            self.decisions.extend((property_text(v) or "").strip() for v in items)
        elif key == "loom-repo":
            if isinstance(value, str):
                self.repo = value.strip()
            else:
                self.bad.append((key, "not_a_string"))
        elif key in LOOM_KEYS:
            if isinstance(value, bool):
                self.switches[key] = value
            else:
                self.bad.append((key, "not_a_boolean"))
        else:
            self.property(key, value)

    def property(self, key: str, value: Any) -> None:
        text = property_text(value)
        if text is None:
            self.skipped.append(f"{key}: not a single value")
        elif len(key) > PROPERTY_KEY_CHARS_MAX:
            self.skipped.append(
                f"{key[:PROPERTY_KEY_CHARS_MAX]}…: key over {PROPERTY_KEY_CHARS_MAX} characters"
            )
        elif len(text) > PROPERTY_VALUE_CHARS_MAX:
            self.skipped.append(f"{key}: value over {PROPERTY_VALUE_CHARS_MAX} characters")
        elif len(self.properties) >= PROPERTIES_MAX:
            self.skipped.append(f"{key}: more than {PROPERTIES_MAX} properties")
        else:
            self.properties[key] = text


def read_frontmatter(text: str) -> Frontmatter:
    """What the frontmatter at the start of `text` declares; NO_FRONTMATTER when it has
    none. A frontmatter over the byte bound or refused by the loader yields only its
    `fault` and `fault_line`."""
    yaml_start, yaml_end, body_start = frontmatter_block(text)
    if not body_start:
        return NO_FRONTMATTER
    block = text[yaml_start:yaml_end]
    if len(block.encode("utf-8")) > FRONTMATTER_BYTES_MAX:
        return Frontmatter(found=True, body_offset=body_start, fault=TOO_LARGE)
    if not block.strip():
        return Frontmatter(found=True, body_offset=body_start)
    try:
        root, data = load_mapping(block)
    except (YamlShapeError, YamlLoadError) as e:
        line = e.line if e.line is not None else 0
        return Frontmatter(found=True, body_offset=body_start, fault=e.rule, fault_line=line)
    reading = _Reading()
    for key_node, _ in root.value:
        reading.take(key_node.value, data[key_node.value])
    return Frontmatter(
        found=True,
        body_offset=body_start,
        anchors=tuple(reading.anchors),
        links=tuple(reading.links),
        decisions=tuple(reading.decisions),
        repo=reading.repo,
        auto_anchors=reading.switches.get("loom-auto-anchors"),
        check=reading.switches.get("loom-check"),
        properties=types.MappingProxyType(reading.properties),
        skipped=tuple(reading.skipped),
        bad_entries=tuple(reading.bad),
    )


MergeRefusal = Literal["not_a_key", "not_merged"]
# What makes a frontmatter refuse a merge (`Refused.detail` of not_merged): `decisions:`
# is not a list, or its bracketed list or an entry of it runs over more than one line;
# else the fault.
PROPERTY = "property"
MULTILINE = "multiline"
# What YAML reads as a line break, and so would end an item's line early.
_LINE_BREAKS = frozenset("\r\n\x85  ")


class Refused(NamedTuple):
    """An item of a `decisions` argument that was not written into the text."""

    item: str  # as sent
    code: MergeRefusal  # not_a_key: no decision key; not_merged: the frontmatter refused it
    detail: str = ""  # not_merged: PROPERTY, MULTILINE, or why the frontmatter is unread


@dataclass(frozen=True)
class Merged:
    """A text with a `decisions` argument merged into its frontmatter."""

    text: str
    added: tuple[str, ...]  # the items written into the list, as sent
    refused: tuple[Refused, ...]


def _item_line(item: str) -> str | None:
    """How a sent item is written as a list entry: its reference, then its comment two
    spaces after it; None for an item that would not read back as exactly that entry (a
    line break, a comment character YAML refuses, or a namespace no document can have,
    which could open a YAML indicator)."""
    item = item.strip()
    if any(c in _LINE_BREAKS for c in item):
        return None
    ref = parse_ref(item, "")
    if ref is None:
        return None
    if ref.namespace:
        try:
            validate_namespace_name(ref.namespace)
        except ValueError:
            return None
    reference, comment = split_comment(item)
    if not comment:
        return reference
    return f"{reference}  {comment}" if comment.isprintable() else None


def _newline_before(text: str, at: int) -> str:
    """The newline style of the line that ends just before `at`."""
    return "\r\n" if text[max(at - 2, 0) : at] == "\r\n" else "\n"


def _block_lines(lines: Sequence[str], indent: str, nl: str) -> str:
    return "".join(f"{indent}- {line}{nl}" for line in lines)


def _value_node(root: yaml.MappingNode) -> yaml.Node | None:
    """The node of the `decisions` key's value; None without the key."""
    pairs: list[tuple[yaml.Node, yaml.Node]] = root.value
    for key_node, value_node in pairs:
        if key_node.value == FM_KEY:
            return value_node
    return None


def _closing_line(text: str, body_start: int) -> int:
    """Where the closing `---` line of a frontmatter whose body starts at `body_start`
    starts."""
    end = body_start - 1 if body_start and text[body_start - 1] == "\n" else body_start
    return text.rfind("\n", 0, end) + 1


class _Unmergeable(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _merged_text(text: str, lines: Sequence[str]) -> str:
    """`text` with `lines` (list entries, already checked) added to its `decisions:` list.
    _Unmergeable when the frontmatter refuses them."""
    yaml_start, yaml_end, body_start = frontmatter_block(text)
    if not body_start:
        bom = len(text) - len(text.lstrip("﻿"))
        first = text.find("\n", bom)
        nl = "\r\n" if first > 0 and text[first - 1] == "\r" else "\n"
        head = f"---{nl}{FM_KEY}:{nl}{_block_lines(lines, '  ', nl)}---{nl}"
        return text[:bom] + head + text[bom:]
    block = text[yaml_start:yaml_end]
    if len(block.encode("utf-8")) > FRONTMATTER_BYTES_MAX:
        raise _Unmergeable(TOO_LARGE)
    found = None
    if block.strip():
        try:
            root, data = load_mapping(block)
        except (YamlShapeError, YamlLoadError) as e:
            raise _Unmergeable(e.rule) from e
        found = _value_node(root)
    if found is None:  # no `decisions` key: a new one before the closing line
        at = _closing_line(text, body_start)
        nl = _newline_before(text, at)
        return text[:at] + f"{FM_KEY}:{nl}{_block_lines(lines, '  ', nl)}" + text[at:]
    node = found
    value = data[FM_KEY]
    start, end = yaml_start + node.start_mark.index, yaml_start + node.end_mark.index
    if isinstance(node, yaml.SequenceNode) and node.flow_style is not True:
        # a block list: right after its last item's line, at its dash column
        last = node.value[-1].end_mark
        at = yaml_start + last.index
        if last.column != 0:
            at = text.find("\n", at) + 1
        nl = _newline_before(text, at)
        return text[:at] + _block_lines(lines, " " * node.start_mark.column, nl) + text[at:]
    if isinstance(node, yaml.SequenceNode):  # a flow list, rewritten as a block list
        # on one line, so no comment sits inside it to be lost
        if node.start_mark.line != node.end_mark.line:
            raise _Unmergeable(MULTILINE)
        entries = [
            text[yaml_start + n.start_mark.index : yaml_start + n.end_mark.index]
            for n in node.value
        ]
        entries += lines
    elif value is None:  # `decisions:` naming none, or an explicit null
        entries = list(lines)
    elif _key_shaped(value) and node.start_mark.line == node.end_mark.line:
        line_end = text.find("\n", end)
        scalar = text[start:line_end].rstrip("\r")  # the scalar and its trailing comment
        end = line_end - (text[line_end - 1] == "\r")
        entries = [scalar, *lines]
    elif _key_shaped(value):
        raise _Unmergeable(MULTILINE)
    else:
        raise _Unmergeable(PROPERTY)
    # the value cut from the key's line, whose comment stays; the entries after that line
    head = text[:start].rstrip(" \t\r\n")
    rest = text[end:]
    line_end = rest.find("\n") + 1
    nl = _newline_before(rest, line_end)
    return head + rest[:line_end] + _block_lines(entries, "  ", nl) + rest[line_end:]


def merge_decisions(text: str, items: Sequence[str], *, home_ns: str) -> Merged:
    """`items` added to the `decisions:` list of `text`'s frontmatter, each once by
    address (`parse_ref(item, home_ns)`) after the entries already there; every other byte
    of `text` kept, YAML comments included. An item with a trailing comment
    (`decision:<hex>  # retry policy`) is written with its comment on its line. An item
    that is no decision key is refused `not_a_key`; every item is refused `not_merged`
    when the frontmatter cannot be read or its `decisions:` cannot take them (`PROPERTY`,
    `MULTILINE`)."""
    fm = read_frontmatter(text)
    known = {r.address for e in fm.decisions if (r := parse_ref(e, home_ns)) is not None}
    refused: list[Refused] = []
    added: list[str] = []
    lines: list[str] = []
    for item in items:
        line = _item_line(item)
        ref = parse_ref(item, home_ns)
        if line is None or ref is None:
            refused.append(Refused(item, "not_a_key"))
        elif ref.address not in known:
            known.add(ref.address)
            added.append(item)
            lines.append(line)
    if not lines:
        return Merged(text, (), tuple(refused))
    try:
        out = _merged_text(text, lines)
    except _Unmergeable as e:
        return Merged(text, (), (*refused, *(Refused(i, "not_merged", e.detail) for i in added)))
    after = read_frontmatter(out)
    names = {r.address for e in after.decisions if (r := parse_ref(e, home_ns)) is not None}
    if after.fault or not known <= names:
        detail = after.fault or MULTILINE
        return Merged(text, (), (*refused, *(Refused(i, "not_merged", detail) for i in added)))
    return Merged(out, tuple(added), tuple(refused))
