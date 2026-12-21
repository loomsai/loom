"""A field profile: which fields of an upstream record may leave the worker, and how the
kept ones are redacted first.

A profile is `{"keep": [<path>, ...], "redact": {<path>: "domain" | "mask" | "drop"}}`.
A path names object keys joined by `.`; a key followed by `[]` steps into each element
of the array it holds (`items[].sku`). `apply` copies only what a keep path reaches,
then redacts the copy: `drop` deletes the value, `mask` replaces it with `"masked"`, and
`domain` replaces an email address with its lower-cased domain and any other value with
`"masked"`. A record the profile cannot be applied to raises `Unappliable`, and nothing
of it may leave.

These paths are not a mapping's JSON paths (`jsonpath`): they hold no `$`, index or
`[*]`, and a profile is checked against the paths a reader reads by `keeps`. An error
names a path by its entry, `keep[<n>]` or `redact[<n>]` counted from 0 in the order
written, never by its text: a spec is operator input and may hold a token pasted by
mistake.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    model_validator,
)

from ._syntax import canonical, folded_revision

# not settings: the profile format's own bounds
MAX_ENTRIES: Final = 500  # keep paths, and redactions, each
MAX_DEPTH: Final = 8  # keys in a path
MAX_SEGMENT_CHARS: Final = 128
MASKED: Final = "masked"
# The longest address a mail path carries (RFC 5321); `domain` masks a longer value
# unread, which also bounds the email pattern's backtracking.
MAX_EMAIL_CHARS: Final = 254
# The most objects and arrays a rendered record nests; a deeper one is refused, whatever
# depth its parser admitted.
MAX_RENDER_DEPTH: Final = 64
RedactForm = Literal["domain", "mask", "drop"]
_FORMS: Final[tuple[RedactForm, ...]] = get_args(RedactForm)
# A path's step into each element of an array; every other step is a key.
ELEMENT: Final = None
Step = str | None

_SEGMENT = re.compile(rf"[^.\[\]\s\x00-\x1f]{{1,{MAX_SEGMENT_CHARS}}}")
_EMAIL = re.compile(r"[^@\s]+@([^@\s]+\.[^@\s]+)")
# A path as text: keys, each with its `[]`, joined by dots.
_PathText = Annotated[str, StringConstraints(min_length=1, max_length=1100)]


def parse_path(text: str, entry: str) -> tuple[Step, ...]:
    """The steps of a path: `a.b[].c` is ("a", "b", ELEMENT, "c"). ValueError naming
    the path's `entry` and the rule for an empty key, a key over MAX_SEGMENT_CHARS
    characters or holding a space, a dot or a bracket, more than MAX_DEPTH keys, or `[]`
    not at a key's end."""
    keys = text.split(".")
    if len(keys) > MAX_DEPTH:
        raise ValueError(f"fields: {entry} is deeper than {MAX_DEPTH} keys")
    steps: list[Step] = []
    for key in keys:
        name = key.removesuffix("[]")
        if not _SEGMENT.fullmatch(name):
            raise ValueError(
                f"fields: {entry} has a key that is empty, over {MAX_SEGMENT_CHARS} "
                "characters, or holds a space, a dot or a bracket"
            )
        steps.append(name)
        if name != key:
            steps.append(ELEMENT)
    return tuple(steps)


def _form(value: object, entry: str) -> RedactForm:
    """The redaction form `value` names. ValueError naming the redaction's `entry` for
    any other value."""
    for form in _FORMS:
        if value == form:
            return form
    raise ValueError(f"fields: {entry} names no form: domain, mask or drop")


@dataclass
class _Node:
    """A step of the keep paths, where the whole value is kept at a `leaf`, or of the
    redactions, where `form` is applied to it; below other steps, the keys `names`
    reaches and, for an array, each element through `element`."""

    leaf: bool = False
    form: RedactForm | None = None
    names: dict[str, _Node] = field(default_factory=dict)
    element: _Node | None = None

    def at(self, steps: tuple[Step, ...]) -> _Node:
        """The node at `steps` below this one, made where it is missing."""
        node = self
        for step in steps:
            if step is ELEMENT:
                node.element = node.element or _Node()
                node = node.element
            else:
                node = node.names.setdefault(step, _Node())
        return node


@dataclass
class FieldCounts:
    """What a reader's profile did over a turn: the fields it left out and the values it
    redacted, by form."""

    fields_dropped: int = 0
    redactions: Counter[str] = field(default_factory=Counter)

    def add(self, other: FieldCounts) -> None:
        self.fields_dropped += other.fields_dropped
        self.redactions.update(other.redactions)


class Unappliable(Exception):
    """The record does not have the shape the profile needs; nothing of it may leave."""


class TooLarge(Exception):
    """The record's rendering would pass its byte bound, or the record nests deeper
    than MAX_RENDER_DEPTH; nothing of it may leave."""


class NonFinite(Exception):
    """The record's rendering would write NaN or an infinity, which JSON holds no number
    for; nothing of it may leave."""


class _Dropped:
    """A value the walk leaves out."""


_DROPPED: Final = _Dropped()


class FieldsSpec(BaseModel):
    """The `fields` of a mapping, a live read profile or a table profile."""

    # A key beside `keep` and `redact` is refused by `_coherent`, naming `fields`: the
    # error of `extra="forbid"` would name the key, which may be a record's path pasted
    # with a token in it.
    model_config = ConfigDict(extra="allow", frozen=True, strict=True, hide_input_in_errors=True)

    keep: Annotated[tuple[_PathText, ...], Field(min_length=1, max_length=MAX_ENTRIES)]
    # Each path's form, as written. `compile` checks both and names a failing entry by
    # its position, where a type pydantic checked would put its path in the error's
    # location.
    redact: Annotated[dict[str, object], Field(max_length=MAX_ENTRIES)] = {}

    @field_serializer("keep")
    def _sorted(self, keep: tuple[str, ...]) -> tuple[str, ...]:
        # One spelling whatever the order: a digest over the spec is the same for both.
        # The spec holds the order written, which an error names an entry by.
        return tuple(sorted(keep))

    @model_validator(mode="after")
    def _coherent(self) -> FieldsSpec:
        if self.model_extra:
            raise ValueError("fields: a field profile holds only keep and redact")
        self.profile  # noqa: B018 — compiling refuses what does not hold together
        return self

    @cached_property
    def profile(self) -> FieldProfile:
        return FieldProfile.compile(self)


@dataclass(frozen=True, eq=False)
class FieldProfile:
    """A compiled `FieldsSpec`. `digest` names what it keeps and redacts."""

    keep: tuple[str, ...]
    redact: tuple[tuple[str, RedactForm], ...]
    digest: str
    _trie: _Node
    _redactions: _Node

    @classmethod
    def compile(cls, spec: FieldsSpec) -> FieldProfile:
        """ValueError naming the entry for a path that does not parse, a keep path
        written twice, a redaction with no form of `domain`, `mask` or `drop`, one no
        keep path reaches, or one inside another's path, which would apply or refuse by
        the order the two are written in."""
        trie = _Node()
        for n, text in enumerate(spec.keep):
            node = trie.at(parse_path(text, f"keep[{n}]"))
            if node.leaf:  # one path's steps, which only its own text parses to
                raise ValueError(f"fields: keep[{n}] repeats an earlier keep path")
            node.leaf = True
        redactions: dict[tuple[Step, ...], tuple[int, RedactForm]] = {}
        written: list[tuple[str, RedactForm]] = []
        for n, (text, value) in enumerate(spec.redact.items()):
            form = _form(value, f"redact[{n}]")
            redactions[parse_path(text, f"redact[{n}]")] = (n, form)
            written.append((text, form))
        redacted = _Node()
        for steps, (n, form) in redactions.items():
            if not _reaches(trie, steps):
                raise ValueError(f"fields: redact[{n}] is outside keep")
            for end in range(1, len(steps)):
                if (outer := redactions.get(steps[:end])) is not None:
                    raise ValueError(f"fields: redact[{n}] is inside redact[{outer[0]}]")
            redacted.at(steps).form = form
        digest = hashlib.sha256(canonical(spec.model_dump(mode="json"))).hexdigest()
        return cls(tuple(sorted(spec.keep)), tuple(sorted(written)), digest, trie, redacted)

    def keeps(self, steps: tuple[Step, ...]) -> bool:
        """Whether a keep path reaches the value at `steps`: it equals or lies under one."""
        return _reaches(self._trie, steps)

    def redacts_within(self, steps: tuple[Step, ...]) -> bool:
        """Whether a redaction changes the value at `steps` or one inside it: its path
        equals, lies above or lies below. A node of the redaction trie lies on the path
        of a redaction, so one reached below `steps` has one under it."""
        node: _Node | None = self._redactions
        for step in steps:
            if node is None or node.form is not None:
                break
            node = node.element if step is ELEMENT else node.names.get(step)
        return node is not None and (
            node.form is not None or bool(node.names) or node.element is not None
        )

    def columns(self) -> tuple[str, ...]:
        """The top-level keys the keep paths name, each once, sorted: one profile reads
        one statement whatever the order its paths are written in."""
        return tuple(sorted(self._trie.names))

    def apply(self, record: object, counts: FieldCounts) -> dict[str, Any]:
        """A new object of what `record` holds at the keep paths, redacted, adding what
        was dropped and redacted to `counts`. `record` is never changed. Unappliable for
        a record that is not an object, and for a value kept whole that holds another
        type than a redaction's path needs inside it: the value may hold the field the
        redaction is for. A refused record adds nothing to `counts`."""
        if not isinstance(record, dict):
            raise Unappliable
        counted = FieldCounts()
        kept = _kept(record, self._trie, self._redactions, counted)
        counts.add(counted)
        assert isinstance(kept, dict)  # a keep path's first step is a key
        return kept

    def summary(self) -> dict[str, list[str]]:
        """{"keep": [...], "redact": ["<path>: <form>", ...]}: what the views list."""
        return {"keep": list(self.keep), "redact": [f"{p}: {f}" for p, f in self.redact]}


def _reaches(trie: _Node, steps: tuple[Step, ...]) -> bool:
    node: _Node | None = trie
    for step in steps:
        if node is None or node.leaf:
            break
        node = node.element if step is ELEMENT else node.names.get(step)
    return node is not None and node.leaf


def _kept(value: Any, node: _Node, redact: _Node | None, counts: FieldCounts) -> Any:
    """What the keep trie at `node` reaches of `value`, redacted as the redaction trie
    at `redact` says, in one walk that builds each container once: the value at a leaf,
    the keys the trie names of an object, each element of an array. Any other value,
    and every key the trie does not name, is dropped and counted. A redaction lies at or
    below a leaf, and one that meets a value of another type than its path needs above
    that leaf, where the walk built the value, has nothing to redact."""
    if node.leaf:
        return value if redact is None else _redacted(value, redact, counts)
    if isinstance(value, dict) and node.names:
        below = redact.names if redact is not None else {}
        out: dict[str, Any] = {}
        for key, item in value.items():
            child = node.names.get(key)
            if child is None:
                counts.fields_dropped += 1
            elif (kept := _kept(item, child, below.get(key), counts)) is not _DROPPED:
                out[key] = kept
        return out
    if isinstance(value, list) and node.element is not None:
        element, each = node.element, None if redact is None else redact.element
        return [
            kept for item in value if (kept := _kept(item, element, each, counts)) is not _DROPPED
        ]
    counts.fields_dropped += 1
    return _DROPPED


def _replaced(value: Any, form: RedactForm) -> Any:
    if (
        form == "domain"
        and isinstance(value, str)
        and len(value) <= MAX_EMAIL_CHARS
        and (email := _EMAIL.fullmatch(value))
    ):
        return email.group(1).lower()
    return MASKED


def _redacted(value: Any, redact: _Node, counts: FieldCounts) -> Any:
    """`value`, kept whole, with the redactions of the trie at `redact` applied, each
    container on their paths copied once; DROPPED for a value dropped itself. A null
    holds nothing to redact. Unappliable for a value of another type than a
    redaction's path needs: it may hold the field the redaction is for."""
    if value is None:
        return None
    if redact.form is not None:
        counts.redactions[redact.form] += 1
        return _DROPPED if redact.form == "drop" else _replaced(value, redact.form)
    if redact.element is not None:
        # One redaction steps into each element and another into a key: no value
        # holds both.
        if not isinstance(value, list) or redact.names:
            raise Unappliable
        each = redact.element
        return [done for item in value if (done := _redacted(item, each, counts)) is not _DROPPED]
    if not isinstance(value, dict):
        raise Unappliable
    out = dict(value)
    for key, below in redact.names.items():
        if key not in out:
            continue
        if (done := _redacted(out[key], below, counts)) is _DROPPED:
            del out[key]
        else:
            out[key] = done
    return out


def render(record: dict[str, Any], max_bytes: int) -> str:
    """One `path: value` line per leaf, in the record's order: nested keys joined by
    `.`, an array's elements as `path[]: value`, a string as itself and any other value
    as JSON. The text of a record read with no text path. TooLarge for a text over
    `max_bytes` UTF-8 bytes, as soon as the lines so far or a path pass it, and for a
    record nested deeper than MAX_RENDER_DEPTH objects and arrays. NonFinite for a value
    of NaN or an infinity, which `json.loads` reads from the token `NaN` and from an
    exponent past the float range such as `1e999`."""
    lines: list[str] = []
    used = -1  # the text's bytes so far: each line after the first adds a line feed
    # Each open object or array as its items left and its path's bytes, under a first
    # frame that holds the record; `parts` is the path to each open one, a step each.
    frames: list[tuple[Iterator[tuple[str, Any]], int]] = [(iter((("", record),)), 0)]
    parts: list[str] = []
    while frames:
        items, size = frames[-1]
        step = next(items, None)
        if step is None:
            frames.pop()
            if parts:
                parts.pop()
            continue
        part, value = step
        path = size + _bytes(part)
        if path > max_bytes:  # each line below starts with this path
            raise TooLarge
        if isinstance(value, dict | list) and value:
            if len(frames) > MAX_RENDER_DEPTH:
                raise TooLarge
            frames.append((_items(value, joined=path > 0), path))
            parts.append(part)
            continue
        if isinstance(value, float) and not math.isfinite(value):
            raise NonFinite
        shown = value if isinstance(value, str) else canonical(value).decode()
        used += 1 + path + 2 + _bytes(shown)  # a line feed, the path, ": " and the value
        if used > max_bytes:
            raise TooLarge
        lines.append(f"{''.join(parts)}{part}: {shown}")
    return "\n".join(lines)


def _items(value: dict[str, Any] | list[Any], *, joined: bool) -> Iterator[tuple[str, Any]]:
    """Each item of an object or an array with its step of the path: `.key`, `key` at
    the start of the path (`joined` false), and `[]` for an element."""
    if isinstance(value, dict):
        dot = "." if joined else ""
        return ((f"{dot}{key}", item) for key, item in value.items())
    return (("[]", item) for item in value)


def _bytes(text: str) -> int:
    # A lone surrogate counts the three bytes it is written in, not refused here: every
    # caller refuses text that is not UTF-8.
    return len(text.encode("utf-8", "surrogatepass"))


def revision(upstream: str, digest: str) -> str:
    """The revision a document read through the profile `digest` is put at: `upstream`
    with the profile folded in, `upstream~f<16 hex of digest>`, so a changed profile
    changes every copy's revision and the next pass that lists a document sends it
    again. `upstream` alone when either is empty; replaced by its SHA-256 when the
    result would pass the bound on a revision."""
    if not upstream or not digest:
        return upstream
    return folded_revision(upstream, f"~f{digest[:16]}")
