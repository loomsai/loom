"""The skill package rules, and the operations a package names.

A skill package is a folder sent as `(path, text)` pairs: a root `SKILL.md` whose YAML
frontmatter names and describes the skill, plus text files beside it. `check_package`
answers every rule the package breaks in one pass and repairs nothing: a refusal means
the package is not accepted, a finding is reported and changes nothing. A rule a file
breaks on several lines is answered once, at the first, except `literal_namespace`,
which names each of its first lines. `ok` says the rules pass, never that the content is
safe to follow.

Text past a size limit is refused and not read: no content rule runs on a file over the
file limit, and a package over a package limit has no content rule run, no hash and no
operation named. A check costs what one package costs, whatever the request holds.

`operation_mentions` takes the operation and MCP tool names out of a text's code spans.
It reads no registry: the caller passes the op groups of the serving build, so a
repository test and the server take the same names from one text.

`builtin_findings` says when a `SKILL.md` takes a built-in skill's name or repeats its
text. It reads no file: the caller passes the body lines of the serving build's skills.

`listing_line` is the one line a session's listing carries for a published skill, and
`listing` chooses the lines that fit a budget. A check, a read and a context pack all
call them, so the line a reviewer is shown is the line a session is served.

Pure: no I/O. Every limit here is a constant, because the content hash, a stored
package and the answer of another build all depend on it.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Any, Literal

import yaml

from server.core.invisible_chars import FORMAT as _FORMAT
from server.core.invisible_chars import HIDDEN as _HIDDEN
from server.core.yaml_shape import (
    FRONTMATTER_BYTES_MAX,
    FRONTMATTER_DEPTH_MAX,
    YamlLoadError,
    YamlShapeError,
    load_mapping,
)
from server.memory.domain.context_layout import escape_data
from server.memory.domain.okf_bundle import split_frontmatter
from server.memory.domain.sensitivity import HIGH, detect_sensitivity

FILE_BYTES_MAX = 100_000  # not a setting: a package accepted by one build loads on every other
SKILL_BYTES_MAX = 400_000  # not a setting: a package accepted by one build loads on every other
FILES_MAX = 64  # not a setting: a package accepted by one build loads on every other
NAME_CHARS_MAX = 64  # not a setting: the open skill format's bound
DESCRIPTION_CHARS_MAX = 1_024  # not a setting: the open skill format's bound
COMPATIBILITY_CHARS_MAX = 500  # not a setting: the open skill format's bound
ENCODED_RUN_CHARS_MIN = 200  # not a setting: a finding's definition, not a bound on work

SKILL_FILE = "SKILL.md"
# The one reserved token of a skill's text: the namespace that holds the skill. No build
# replaces it, so the stored and the served bytes are the bytes that were reviewed, and
# the content hash covers the token as written.
NAMESPACE_TOKEN = "{{loom.skill_namespace}}"
# not a setting: a finding's definition; a shorter namespace name is often a word of the text
LITERAL_NAMESPACE_CHARS_MIN = 4
# not a setting: a finding's definition, not a bound on work
LITERAL_NAMESPACE_PLACES_MAX = 5
# What makes a saved `SKILL.md` a copy of a built-in skill: at least this many of the
# built-in's body lines, and at least half of them. A quoted paragraph is under the first.
# not a setting: a finding's definition, not a bound on work
BUILTIN_LINES_MIN = 10
# A shorter line (a list marker, a fence, a one-word step) is in many skills.
# not a setting: a finding's definition, not a bound on work
BUILTIN_LINE_CHARS_MIN = 20
# How much of a description a session's listing carries: its opening has to say when to
# load the skill.
# not a setting: the line a reviewer read is the line every build serves
LISTING_DESCRIPTION_CHARS = 96
# The keys of the open skill format that Loom accepts; a strict reader of the format
# accepts no other.
FORMAT_KEYS = ("name", "description", "license", "compatibility", "metadata")
ALLOWED_KEYS = (
    *FORMAT_KEYS,
    "when_to_use",
    "argument-hint",
    "arguments",
    "disable-model-invocation",
    "user-invocable",
    "paths",
)
# Keys that configure the host that runs the skill (its tools, hooks, shell, model):
# refused by name, because a library entry must not carry a host's permissions.
HOST_KEYS = ("allowed-tools", "hooks", "shell", "model", "effort", "context", "agent")
ALLOWED_EXTENSIONS = (".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".tsv")
# Top-level folders a host reads as its own configuration, not as skill text.
HOST_DIRS = ("agents", "hooks")
# The refusals after which the manifest is not one set of files, so no hash is answered.
PATH_CODES = ("path_invalid", "path_duplicate", "path_hidden", "path_host_dir")

_STRING_KEYS = ("name", "description", "license", "compatibility", "when_to_use", "argument-hint")
_LIST_KEYS = ("arguments", "paths")
_FLAG_KEYS = ("disable-model-invocation", "user-invocable")
# What a `metadata` value may be, as YAML types it. The open format says a string; the
# hosts that load a skill also read a number and a boolean, so refusing those refuses
# packages they accept. A null, a date, a list and a map are none of these.
_METADATA_VALUES = (str, bool, int, float)
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_PRINTABLE_KEY = re.compile(r"[\x21-\x7e]{1,64}")

# Category Cc other than tab and line feed, a lone surrogate, and a carriage return that
# no line feed follows.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]|\r(?!\n)")
# The two forms a host runs as a shell command while it loads the text: `!` before a
# backtick at a line start or after whitespace, and a fence opened as ```!
_SHELL = re.compile(r"(?:^|(?<=\s))!`|^[ \t]*```!", re.MULTILINE)
_HTML_COMMENT = re.compile(r"<!--")
_ENCODED_RUN = re.compile(rf"[A-Za-z0-9+/]{{{ENCODED_RUN_CHARS_MIN},}}")
_EXTERNAL_LINK = re.compile(r"https?://")
_PATH_REFERENCE = re.compile(r"(?:^|(?<=\s))@[\w~.-]*[/.]\w", re.MULTILINE)

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_SPAN = re.compile(r"`([^`\n]+)`")
# A dotted name, not the tail of a path or a file name (`…-agent-memory.md`).
_DOTTED = re.compile(r"(?<![\w./-])[a-z_]+(?:\.[a-z_]+)+\b")
_TOOL = re.compile(r"\bloom_[a-z_]+\b")


@dataclass(frozen=True)
class Note:
    """One refusal or finding: the rule's code, the file, the 1-based line (0 when the
    rule is about the file or the package) and a message. The message quotes no value of
    the package, except a printable frontmatter key and, for `unknown_argument`, the
    names of the operation and of the argument, each shaped as an identifier."""

    code: str
    path: str
    line: int
    message: str


@dataclass(frozen=True)
class Mention:
    """The first place a text names an operation (`kind` "op") or an MCP tool ("tool")."""

    name: str
    kind: Literal["op", "tool"]
    path: str
    line: int


@dataclass
class PackageReport:
    ok: bool = False
    refusals: list[Note] = field(default_factory=list)
    findings: list[Note] = field(default_factory=list)
    name: str = ""
    description: str = ""
    content_sha256: str = ""
    bytes: int = 0
    file_count: int = 0


class _Notes:
    """Collects refusals and findings, each rule once per file and subject."""

    def __init__(self) -> None:
        self.refusals: list[Note] = []
        self.findings: list[Note] = []
        self._seen: set[tuple[str, str, str]] = set()
        # An invalid path is not echoed: each message about its file names the entry's
        # place in the request instead.
        self._places: dict[str, str] = {}

    def name_by_place(self, path: str, place: str) -> None:
        self._places.setdefault(path, place)

    def _add(
        self, into: list[Note], code: str, path: str, line: int, rule: str, subject: str = ""
    ) -> None:
        if (code, path, subject) in self._seen:
            return
        self._seen.add((code, path, subject))
        where = self._places.get(path, path)
        place = f"{where} line {line}" if line else where
        into.append(Note(code, path, line, f"{place}: {rule}"))

    def refuse(self, code: str, path: str, line: int, rule: str, *, subject: str = "") -> None:
        self._add(self.refusals, code, path, line, rule, subject)

    def refuse_package(self, code: str, rule: str) -> None:
        """A rule about the package as a whole: it names no file and no line."""
        self.refusals.append(Note(code, "", 0, rule))

    def find(self, code: str, path: str, line: int, rule: str, *, subject: str = "") -> None:
        self._add(self.findings, code, path, line, rule, subject)


def _utf8(text: str) -> bytes:
    # A lone surrogate has no UTF-8 form; `content_control` refuses it, and the size and
    # the hash still need bytes.
    return text.encode("utf-8", "surrogatepass")


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _path_fault(path: str) -> str:
    """Why `path` cannot name a file of a package, '' when it can."""
    if not path:
        return "the path is empty"
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in path):
        return "the path holds a control character"
    if "\\" in path:
        return "the path holds a backslash"
    if path.startswith("/"):
        return "the path is absolute"
    segments = path.split("/")
    if "" in segments:
        return "the path holds an empty segment"
    if ".." in segments:
        return "the path holds a `..` segment"
    return ""


def _check_paths(paths: Sequence[str], notes: _Notes) -> None:
    folded: set[str] = set()
    for index, path in enumerate(paths, start=1):
        fault = _path_fault(path)
        if fault:
            notes.name_by_place(path, f"file {index} of the request")
            notes.refuse("path_invalid", path, 0, fault)
            continue
        key = unicodedata.normalize("NFC", path).casefold()
        if key in folded:
            notes.refuse(
                "path_duplicate",
                path,
                0,
                "another path of the package is equal to it after NFC and case folding",
            )
        folded.add(key)
        segments = path.split("/")
        if any(s.startswith(".") for s in segments):
            notes.refuse("path_hidden", path, 0, "a segment of the path starts with `.`")
        if len(segments) > 1 and segments[0].casefold() in HOST_DIRS:
            notes.refuse(
                "path_host_dir", path, 0, "the file is under a top-level `agents/` or `hooks/`"
            )
        name = segments[-1]
        extension = f".{name.rpartition('.')[2].lower()}" if "." in name else ""
        if name != "LICENSE" and extension not in ALLOWED_EXTENSIONS:
            notes.refuse(
                "file_type",
                path,
                0,
                f"the extension is outside {' '.join(ALLOWED_EXTENSIONS)}, "
                "and the file is not named `LICENSE`",
            )
        if len(segments) > 1 and name.casefold() == SKILL_FILE.casefold():
            notes.refuse("nested_skill", path, 0, f"a `{SKILL_FILE}` below the package root")
    if SKILL_FILE not in paths:
        notes.refuse_package("no_skill_md", f"the package has no `{SKILL_FILE}` at its root")


def _within_package_limits(count: int, sizes: Iterable[int]) -> bool:
    """Whether a package of `count` files of these byte `sizes` is within `FILES_MAX` and
    `SKILL_BYTES_MAX`. The text of one that is not is not read. Stops at the limit."""
    if count > FILES_MAX:
        return False
    total = 0
    for size in sizes:
        total += size
        if total > SKILL_BYTES_MAX:
            return False
    return True


def _check_sizes(files: Sequence[tuple[str, str]], notes: _Notes) -> list[int]:
    """Refuse a file and a package over a size limit; return each file's size in bytes."""
    sizes = [len(_utf8(text)) for _, text in files]
    for (path, _), size in zip(files, sizes, strict=True):
        if size > FILE_BYTES_MAX:
            notes.refuse("file_too_large", path, 0, f"the file is over {FILE_BYTES_MAX:,} bytes")
    if sum(sizes) > SKILL_BYTES_MAX:
        notes.refuse_package("skill_too_large", f"the package is over {SKILL_BYTES_MAX:,} bytes")
    if len(files) > FILES_MAX:
        notes.refuse_package("too_many_files", f"the package holds over {FILES_MAX} files")
    return sizes


def _secret_line(text: str) -> int:
    """The first line that reads as a secret alone, 0 when only several lines together do."""
    for number, line in enumerate(text.split("\n"), start=1):
        if detect_sensitivity(line) == HIGH:
            return number
    return 0


def _check_content(path: str, text: str, notes: _Notes) -> None:
    if m := _CONTROL.search(text):
        notes.refuse("content_control", path, _line_of(text, m.start()), _CONTROL_RULE)
    if m := _HIDDEN.search(text):
        notes.refuse("hidden_text", path, _line_of(text, m.start()), _HIDDEN_RULE)
    if m := _SHELL.search(text):
        notes.refuse(
            "shell_form",
            path,
            _line_of(text, m.start()),
            "a form a host runs as a shell command while it loads the text: `!` before a "
            "backtick, or a fence opened with three backticks and `!`",
        )
    if detect_sensitivity(text) == HIGH:
        notes.refuse(
            "secret", path, _secret_line(text), "the text reads as a credential or another secret"
        )
    # A byte-order mark that opens SKILL.md is its own finding.
    start = 1 if path == SKILL_FILE and text.startswith("\ufeff") else 0
    for code, pattern, rule in (
        ("html_comment", _HTML_COMMENT, "an HTML comment, which a rendered page does not show"),
        (
            "encoded_run",
            _ENCODED_RUN,
            f"{ENCODED_RUN_CHARS_MIN} or more base64 characters in a row",
        ),
        ("external_link", _EXTERNAL_LINK, "a link to an address outside the package"),
        ("path_reference", _PATH_REFERENCE, "`@` before a path, which some hosts read as a file"),
        (
            "format_character",
            _FORMAT,
            "an invisible format character or a variation selector",
        ),
    ):
        if m := pattern.search(text, start):
            notes.find(code, path, _line_of(text, m.start()), rule)


# A namespace's name is often a word of the text too ("team"): the rule matches the word,
# and the reader judges whether the line means the namespace.
_LITERAL_NAMESPACE_RULE = (
    f"the checked namespace's own name; `{NAMESPACE_TOKEN}` in its place names "
    "the namespace that holds the skill, in a copy saved elsewhere too. Where the word "
    "on this line is not the namespace, nothing needs to change"
)
_ORIGINAL_NAMESPACE_RULE = (
    "the name of the namespace the skill was forked from, which a session of this "
    f"namespace would be told to use; `{NAMESPACE_TOKEN}` in its place names the "
    "namespace that holds the skill. Where the word on this line is not the namespace "
    "it was forked from, nothing needs to change"
)


def _check_literal_namespace(
    files: Sequence[tuple[str, str]], namespace: str, notes: _Notes, code: str, rule: str
) -> None:
    """Report, as the finding `code` in the words of `rule`, the lines that hold
    `namespace` as a whole word, `SKILL.md` first and the rest by the path's UTF-8
    bytes, up to `LITERAL_NAMESPACE_PLACES_MAX`. A namespace name is letters, digits
    and hyphens, so the name inside a longer run of those, or beside an underscore, is
    another word."""
    if len(namespace) < LITERAL_NAMESPACE_CHARS_MIN:
        return
    word = re.compile(rf"(?<![\w-]){re.escape(namespace)}(?![\w-])")
    places = 0
    for path, text in sorted(files, key=lambda f: (f[0] != SKILL_FILE, _utf8(f[0]))):
        if namespace not in text:
            continue
        # A line at a time: the cost stays in proportion to the text, however often a
        # line holds the name. The token is blanked first: it spells `loom` as a whole
        # word, which is a namespace's name too.
        for number, line in enumerate(text.split("\n"), start=1):
            if not word.search(line.replace(NAMESPACE_TOKEN, " ")):
                continue
            notes.find(code, path, number, rule, subject=str(number))
            places += 1
            if places == LITERAL_NAMESPACE_PLACES_MAX:
                return


def original_namespace_findings(files: Sequence[tuple[str, str]], namespace: str) -> list[Note]:
    """The findings `original_namespace` of a fork's files: the lines that hold
    `namespace`, the namespace the skill was forked from, as a whole word. The places
    are those `literal_namespace` names of a namespace's own name."""
    notes = _Notes()
    _check_literal_namespace(
        files, namespace, notes, "original_namespace", _ORIGINAL_NAMESPACE_RULE
    )
    return notes.findings


_BUILTIN_NAME_RULE = (
    "This name is a built-in skill's, so a session is listed two skills with one name. "
    "Give the team's skill its own name and have it tell the session to load the "
    "built-in first."
)
_BUILTIN_TEXT_RULE = (
    "{repeated} of the {distinct} lines of the built-in skill `{name}` are repeated here. "
    "The built-in changes with the server: keep the team's own rules and tell the session "
    "to load the built-in first."
)


def body_lines(text: str) -> frozenset[str]:
    """The body lines of a `SKILL.md`: each line after the frontmatter, trimmed, of at
    least `BUILTIN_LINE_CHARS_MIN` characters, that is no heading. Many skills share
    section names, so a heading says nothing about a copy."""
    _front, body, _found = split_frontmatter(text)
    lines = (line.strip() for line in body.split("\n"))
    return frozenset(
        line for line in lines if len(line) >= BUILTIN_LINE_CHARS_MIN and line[0] != "#"
    )


def builtin_findings(name: str, text: str, builtins: Mapping[str, frozenset[str]]) -> list[Note]:
    """The findings of a `SKILL.md` that stands in a built-in skill's place.

    `builtin_name` when `name`, the package's name as the report answers it, is a key of
    `builtins`. `builtin_text` once for each built-in whose body lines `text` repeats, in
    name order: at least `BUILTIN_LINES_MIN` of them and at least half. `builtins` maps
    each built-in's name to its `body_lines`. Lines are compared whole, as two sets, so
    the cost is one pass over `text`. A message quotes the two counts and the built-in's
    own name, and nothing of `text`."""
    notes = _Notes()
    if name in builtins:
        notes.find("builtin_name", SKILL_FILE, 0, _BUILTIN_NAME_RULE)
    lines = body_lines(text)
    for builtin in sorted(builtins):
        theirs = builtins[builtin]
        repeated = len(theirs & lines)
        if repeated >= BUILTIN_LINES_MIN and 2 * repeated >= len(theirs):
            rule = _BUILTIN_TEXT_RULE.format(repeated=repeated, distinct=len(theirs), name=builtin)
            notes.find("builtin_text", SKILL_FILE, 0, rule, subject=builtin)
    return notes.findings


def label_fault(text: str) -> str:
    """The content rule a short text saved beside a package (a note, a source) breaks:
    `hidden_text` or `secret`, as a file's text is refused; empty when neither."""
    if _HIDDEN.search(text):
        return "hidden_text"
    if detect_sensitivity(text) == HIGH:
        return "secret"
    return ""


_CONTROL_RULE = (
    "a control character other than tab, line feed and a carriage return before a line "
    "feed, or half of a surrogate pair"
)
_HIDDEN_RULE = (
    "a character that hides or reorders text: a tag character outside the England, "
    "Scotland or Wales flag, an explicit bidirectional control, or a variation selector "
    "that follows no CJK ideograph"
)


def _scalars(root: yaml.Node) -> Iterator[yaml.ScalarNode]:
    stack: list[yaml.Node] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, yaml.ScalarNode):
            yield node
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
        elif isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                stack += [key, value]


def _value_fault(key: str, value: Any, node: yaml.Node) -> str:
    """Why the value of an allowed key is refused, '' when it is not."""
    if key in _STRING_KEYS:
        # A key written with nothing after it loads as None: it holds no value, which is
        # no mistyped one. `license: ""` is a string and is accepted; a blank `name` is
        # refused by the name rule (`name_invalid`), a blank `description` here.
        if value is None:
            return "is empty"
        if not isinstance(value, str):
            return "is not a string; quote the value"
        if key == "description" and not value.strip():
            return "is empty"
        if key == "description" and len(value) > DESCRIPTION_CHARS_MAX:
            return f"is over {DESCRIPTION_CHARS_MAX:,} characters"
        if key == "compatibility" and len(value) > COMPATIBILITY_CHARS_MAX:
            return f"is over {COMPATIBILITY_CHARS_MAX} characters"
    elif key in _LIST_KEYS:
        strings = isinstance(value, list) and all(isinstance(v, str) for v in value)
        if not (isinstance(value, str) or strings):
            return "is neither a string nor a list of strings; quote each value"
    elif key == "metadata":
        if not (
            isinstance(value, dict) and all(isinstance(v, _METADATA_VALUES) for v in value.values())
        ):
            return "is not a map of string to a string, number or boolean; quote any other value"
    elif key in _FLAG_KEYS:
        # As written, not as loaded: YAML also reads `yes`, `on` and `True` as a boolean,
        # and another reader of the same file does not.
        plain = isinstance(node, yaml.ScalarNode) and node.style is None
        if not (plain and node.value in ("true", "false")):
            return "is not written `true` or `false`"
    return ""


def _is_name(value: str) -> bool:
    """Whether `value` passes the name rule."""
    return len(value) <= NAME_CHARS_MAX and _NAME.fullmatch(value) is not None


def _check_keys(root: yaml.MappingNode, data: dict[str, Any], notes: _Notes) -> None:
    for key_node, value_node in root.value:
        key, line = key_node.value, key_node.start_mark.line + 2
        shown = f"the key `{key}`" if _PRINTABLE_KEY.fullmatch(key) else "a key"
        if key in HOST_KEYS:
            notes.refuse(
                "frontmatter_key",
                SKILL_FILE,
                line,
                f"{shown} configures the host that runs the skill, and a package carries none",
                subject=key,
            )
        elif key not in ALLOWED_KEYS:
            notes.refuse(
                "frontmatter_key", SKILL_FILE, line, f"{shown} is not an allowed key", subject=key
            )
        else:
            if key not in FORMAT_KEYS:
                notes.find(
                    "key_not_in_format",
                    SKILL_FILE,
                    line,
                    f"{shown} is accepted here and is outside the open skill format, "
                    "so a strict reader of the format refuses it",
                    subject=key,
                )
            if fault := _value_fault(key, data.get(key), value_node):
                notes.refuse("frontmatter_value", SKILL_FILE, line, f"`{key}` {fault}", subject=key)
    for key in ("name", "description"):
        if key not in data:
            notes.refuse("frontmatter_value", SKILL_FILE, 1, f"`{key}` is absent", subject=key)
    name = data.get("name")
    if isinstance(name, str) and not _is_name(name):
        notes.refuse(
            "name_invalid",
            SKILL_FILE,
            next(k.start_mark.line + 2 for k, _ in root.value if k.value == "name"),
            f"`name` is not 1 to {NAME_CHARS_MAX} of a-z, 0-9 and `-`, or it starts or ends "
            "with a hyphen, or holds `--`",
        )


def _load_frontmatter(text: str, notes: _Notes) -> tuple[yaml.MappingNode, dict[str, Any]] | None:
    """The frontmatter's root node and its built mapping, or None after a refusal."""
    try:
        root, data = load_mapping(text, max_depth=FRONTMATTER_DEPTH_MAX)
    except YamlShapeError as e:
        notes.refuse("frontmatter_shape", SKILL_FILE, e.line + 2, e.rule)
        return None
    except YamlLoadError as e:
        notes.refuse(
            "frontmatter_unloadable",
            SKILL_FILE,
            e.line + 2 if e.line is not None else 1,
            e.refusal,
        )
        return None
    return root, data


def _check_frontmatter(text: str, notes: _Notes) -> tuple[str, str]:
    """Check `SKILL.md`'s frontmatter; return its `name` and `description`, each '' when
    the frontmatter did not load or the value is no string, and the `name` also when the
    name rule refuses it: a refused name is text, and a caller keeps the name as a name."""
    if text.startswith("\ufeff"):
        notes.find(
            "bom_before_frontmatter",
            SKILL_FILE,
            1,
            "a byte-order mark precedes the frontmatter, and a host that reads `---` only "
            "as the file's first bytes loads no name and no description",
        )
    frontmatter, _body, found = split_frontmatter(text)
    if not found:
        notes.refuse(
            "frontmatter_missing",
            SKILL_FILE,
            1,
            "the file does not open with a `---` line that a second `---` line closes",
        )
        return "", ""
    if len(_utf8(frontmatter)) > FRONTMATTER_BYTES_MAX:
        notes.refuse(
            "frontmatter_too_large",
            SKILL_FILE,
            1,
            f"the frontmatter is over {FRONTMATTER_BYTES_MAX:,} bytes",
        )
        return "", ""
    loaded = _load_frontmatter(frontmatter, notes)
    if loaded is None:
        return "", ""
    root, data = loaded
    # A quoted value can spell with an escape a character the file's text does not hold.
    scalars = list(_scalars(root))
    for code, pattern, rule in (
        ("content_control", _CONTROL, _CONTROL_RULE),
        ("hidden_text", _HIDDEN, _HIDDEN_RULE),
    ):
        lines = [s.start_mark.line + 2 for s in scalars if pattern.search(s.value)]
        if lines:
            notes.refuse(code, SKILL_FILE, min(lines), rule)
    _check_keys(root, data, notes)
    name, description = data.get("name"), data.get("description")
    return (
        name if isinstance(name, str) and _is_name(name) else "",
        description if isinstance(description, str) else "",
    )


def content_sha256(files: Sequence[tuple[str, str]]) -> str:
    """The package's content hash: SHA-256 of the manifest that holds one line per file,
    `<sha256 of the file's UTF-8 bytes>  <path>\\n`, sorted by the path's UTF-8 bytes."""
    lines = sorted((_utf8(path), hashlib.sha256(_utf8(text)).hexdigest()) for path, text in files)
    manifest = b"".join(digest.encode() + b"  " + path + b"\n" for path, digest in lines)
    return hashlib.sha256(manifest).hexdigest()


def check_package(files: Sequence[tuple[str, str]], namespace: str = "") -> PackageReport:
    """Every rule the package of `(path, text)` breaks. `ok` is "no refusal". With
    `namespace`, the namespace the package is checked for, its own name written out in
    the text is the finding `literal_namespace`."""
    notes = _Notes()
    _check_paths([path for path, _ in files], notes)
    sizes = _check_sizes(files, notes)
    # The content rules and the hash cost time in proportion to the text, and a request
    # holds many times a package: they read text within the limits only. The frontmatter
    # has its own limit, so its rules always answer.
    within = _within_package_limits(len(files), sizes)
    name = description = ""
    read = [
        file for file, size in zip(files, sizes, strict=True) if within and size <= FILE_BYTES_MAX
    ]
    for path, text in read:
        _check_content(path, text, notes)
    _check_literal_namespace(read, namespace, notes, "literal_namespace", _LITERAL_NAMESPACE_RULE)
    skill = next((text for path, text in files if path == SKILL_FILE), None)
    if skill is not None:
        name, description = _check_frontmatter(skill, notes)
    path_refused = any(r.code in PATH_CODES for r in notes.refusals)
    return PackageReport(
        ok=not notes.refusals,
        refusals=notes.refusals,
        findings=notes.findings,
        name=name,
        description=description,
        content_sha256=content_sha256(files) if within and not path_refused else "",
        bytes=sum(sizes),
        file_count=len(files),
    )


def _placed_lines(text: str) -> Iterator[tuple[int, str, str]]:
    """Each line of a Markdown text with its 1-based number and its place: "fence" for a
    line that opens or closes a fenced block, "block" for a line inside one, "" outside.

    A fence closes on a bare run of the character that opened it, at least as long; a
    backtick run with another backtick later on its line is inline code, not a fence.
    """
    fence = ""
    for number, line in enumerate(text.splitlines(), start=1):
        marker = _FENCE.match(line)
        run = marker.group(1) if marker else ""
        if run and not fence and not (run[0] == "`" and "`" in line.strip()[len(run) :]):
            fence = run
            yield number, line, "fence"
        elif run and fence and line.strip() == run and run.startswith(fence):
            fence = ""
            yield number, line, "fence"
        else:
            yield number, line, "block" if fence else ""


def code_spans(text: str) -> Iterator[tuple[int, str]]:
    """Each code span of a Markdown text with its line: every line of a fenced block, its
    fence lines included, and each inline span of a line outside one (`_placed_lines`
    holds the fence rule)."""
    for number, line, place in _placed_lines(text):
        if place:
            yield number, line
        else:
            for span in _INLINE_SPAN.findall(line):
                yield number, span


def code_blocks(text: str) -> Iterator[tuple[int, str]]:
    """Each fenced block of a Markdown text whole: the 1-based line of its first content
    line and its content lines joined by a line feed, the fence lines left out. The fence
    rule is the one `code_spans` has; a block with no content line is not answered."""
    first = 0
    held: list[str] = []
    for number, line, place in _placed_lines(text):
        if place == "block":
            first = first or number
            held.append(line)
        elif held:
            yield first, "\n".join(held)
            first, held = 0, []
    if held:
        yield first, "\n".join(held)


def operation_mentions(text: str, op_groups: Collection[str], *, path: str = "") -> list[Mention]:
    """The names `text` gives in code spans, each at its first mention: a dotted name whose
    first segment is one of `op_groups` (kind "op"), and a `loom_` tool name ("tool").

    A match is a name, not a call the text makes: an example value, a name written with
    a wildcard and a section that lists removed names all match.
    """
    found: dict[tuple[str, str], Mention] = {}
    for line, span in code_spans(text):
        for name in _DOTTED.findall(span):
            if name.split(".")[0] in op_groups:
                found.setdefault(("op", name), Mention(name, "op", path, line))
        for name in _TOOL.findall(span):
            found.setdefault(("tool", name), Mention(name, "tool", path, line))
    return list(found.values())


def package_mentions(files: Sequence[tuple[str, str]], op_groups: Collection[str]) -> list[Mention]:
    """`operation_mentions` over the package's Markdown files, `SKILL.md` first and the
    rest by the path's UTF-8 bytes, so the first mention does not depend on input order.
    Empty for a package over a package size limit, whose text is not read."""
    if not _within_package_limits(len(files), (len(_utf8(text)) for _, text in files)):
        return []
    found: dict[tuple[str, str], Mention] = {}
    markdown = [(p, t) for p, t in files if p.lower().endswith(".md")]
    for path, text in sorted(markdown, key=lambda f: (f[0] != SKILL_FILE, _utf8(f[0]))):
        for mention in operation_mentions(text, op_groups, path=path):
            found.setdefault((mention.kind, mention.name), mention)
    return list(found.values())


def listing_line(namespace: str, name: str, description: str, *, listed: bool = True) -> str:
    """The line a session's listing carries for a published skill:
    `- <namespace>/<name>: <description>`, the description on one line and cut to its
    first `LISTING_DESCRIPTION_CHARS` characters. `<` and `>` are escaped as a context
    pack escapes recalled text, so the line a check or a read answers is, byte for byte,
    the line a pack renders. '' for a skill that is not listed
    (`disable-model-invocation: true`) and for one with no name or no description."""
    said = " ".join(description.split())[:LISTING_DESCRIPTION_CHARS].rstrip()
    if not (listed and name and said):
        return ""
    return escape_data(f"- {namespace}/{name}: {said}")


@dataclass(frozen=True)
class Listing:
    """The lines a session's listing serves, in order, and how many skills have none."""

    lines: tuple[str, ...] = ()
    left_out: int = 0

    @property
    def body(self) -> str:
        """The lines, then the line that counts the skills left out and names the
        operation that lists them."""
        more = (f"({self.left_out} more: skill.list)",) if self.left_out else ()
        return "\n".join((*self.lines, *more))


def listing(groups: Sequence[Sequence[str]], char_budget: int) -> Listing:
    """The lines of `groups` that fit `char_budget`. Each group holds one namespace's
    lines; the groups and the lines of each are in the order they are served. A round
    takes one line of each group, so a namespace with many skills never crowds out the
    first skill of another. The rounds stop at the first line that does not fit beside
    the line that counts the rest, so the same groups always give the same bytes."""
    order = [line for round_ in zip_longest(*groups) for line in round_ if line]
    kept: list[str] = []
    for at, line in enumerate(order):
        candidate = Listing((*kept, line), len(order) - at - 1)
        if len(candidate.body) > char_budget:
            break
        kept.append(line)
    return Listing(tuple(kept), len(order) - len(kept))
