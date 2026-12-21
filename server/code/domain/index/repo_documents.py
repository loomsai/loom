"""A repository's Markdown files as documents: the option as it is stored and the pure
rules of the documents leg of the code ingest pass
(`server.code.app.index.repo_documents`).

The option is the `repo_documents` state row of the repository's trunk code namespace
(`detail`: `{enabled, paths, link_template}`, the collection the documents are written
into instead of the trunk, how `{doc_path}` names a file on a rendered documentation
site, how many directories become `path:` facets, the switches of the automatic anchors
of the documents the repository scopes with who last changed them, and how a body-only
change of their code marks them). A field at its default is not written, so a build
before REPO_DOCUMENTS_COLLECTION_MIGRATION reads the same row and the same digest.
`repo_documents_head` holds the commit the documents were brought to, and in its
`detail` what that pass left: the count of documents, the count of paths left out over
the cap, the digest of the files the option selects, their links and the entry's deny
rules it ran under, the repository id the documents' addresses carry (`repo_id`), the
collection that holds them ('' for the trunk), the collections the leg's documents still
leave, whether the collection could not be written, and whether every document has its
creation date, so a change of any of them repeats the comparison at an unchanged
commit. A row that names no id, as a build without the key writes it, is not taken as
brought over: the comparison it repeats finds the documents left under an id the entry
no longer holds. The leg writes the row with no id itself before it brings the
documents under another id than the row names.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal
from urllib.parse import quote

from server.code.domain.index.remote import entry_tag
from server.core.naming import NAMESPACE_MAX_LEN
from server.core.principals import COLLECTION_PREFIX
from server.knowledge.domain import source_fields
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR

STATE_KEY = "repo_documents"
HEAD_KEY = "repo_documents_head"
# The migration whose build reads the option's collection, link rules and path facets and
# fills `{doc_path}`: `code.repo.set_documents` stores them once every live process runs
# it, as an older build's `parse` drops the keys and its `link` leaves the placeholder.
REPO_DOCUMENTS_COLLECTION_MIGRATION: Final = 303

DEFAULT_PATHS: tuple[str, ...] = ("**/*.md",)
MAX_PATHS = 20  # not a setting: the wire's bound on the option's globs
MAX_GLOB_CHARS = 256  # not a setting: the wire's bound on one glob of the option
# Documents whose names written as code are history, not a description of the code.
DEFAULT_AUTO_ANCHOR_EXCLUDE: tuple[str, ...] = (
    "CHANGELOG*",
    "HISTORY*",
    "RELEASE*",
    "**/release-notes/**",
    "**/adr/**",
    "**/adrs/**",
    "**/decisions/**",
)
MAX_EXCLUDE = 20  # not a setting: the wire's bound on the exclusion globs
BodyMarks = Literal["demote", "label"]
# How a mark of a body-only change of its code reads: `demote` (the section ranks below
# fresh ones) or `label` (it is marked and sorts last, unranked).
BODY_MARKS_DEFAULT: BodyMarks = "demote"

# What a file's document is tagged, beside its repository's `repo:<id>`.
KIND_TAG = "source-kind:repo_file"
# The metadata key of how many directory levels became the document's `path:` tags,
# written only when the option names some.
PATH_SEGMENTS_KEY = "repo_path_segments"
# What every address of a file's document starts with, whatever its repository id.
ADDRESS_ROOT = "repo-doc:"
MEDIA_TYPE = "text/markdown"
# The suffixes of a Markdown file; a path a glob selects with another is left out.
_MARKDOWN = (".md", ".markdown")
# What a link template names the file's path on a rendered documentation site by: the
# path with the link rules applied (`doc_path`).
DOC_PATH = "{doc_path}"
MAX_STRIP_PREFIX_CHARS = 256  # not a setting: the wire's bound on the stripped prefix
MAX_INDEX_NAMES = 8  # not a setting: the wire's bound on the index basenames
MAX_INDEX_NAME_CHARS = 64  # not a setting: the wire's bound on one index basename
MAX_PATH_TAG_SEGMENTS = 8  # not a setting: the wire's bound on the `path:` facet levels
# The link extension that keeps each file's own suffix.
KEEP_EXTENSION = "keep"
# `keep`, '' (no suffix) or a suffix of 1-16 letters and digits.
_EXTENSION = re.compile(r"keep|\.[A-Za-z0-9]{1,16}|")
# Why the leg wrote nothing: the collection the option names takes no documents now.
COLLECTION_UNAVAILABLE = "collection_unavailable"
_COLLECTION_PROBLEM = (
    "collection: a collection of this org (col-...), or '' for the repository's own code namespace"
)


@dataclass(frozen=True)
class LinkRules:
    """How `{doc_path}` names a file on the rendered documentation site: a prefix taken off
    the path's start when it is there, the extension that replaces `.md` or `.markdown`
    (`keep` keeps it, '' drops it) and the basenames, without their extension, written as
    `index`."""

    strip_prefix: str = ""
    extension: str = KEEP_EXTENSION
    index_names: tuple[str, ...] = ()


NO_RULES = LinkRules()


@dataclass(frozen=True)
class Options:
    """The option of one repository; the default is off."""

    enabled: bool = False
    paths: tuple[str, ...] = DEFAULT_PATHS
    link_template: str = ""
    auto_anchors: bool = True
    auto_anchor_exclude: tuple[str, ...] = DEFAULT_AUTO_ANCHOR_EXCLUDE
    body_marks: BodyMarks = BODY_MARKS_DEFAULT
    # who last changed `auto_anchors` or `auto_anchor_exclude`, when (ISO UTC) and through
    # which client: the closes they cause are theirs
    auto_anchors_set_by: str = ""
    auto_anchors_set_at: str = ""
    auto_anchors_channel: str = ""
    # the collection the documents are written into; '' for the trunk code namespace
    collection: str = ""
    link_rules: LinkRules = NO_RULES
    # how many directories of a path under the strip prefix become `path:` tags; 0 none
    path_tag_segments: int = 0

    def _selection(self) -> dict[str, Any]:
        """What the documents leg reads: which files become documents, where, their links
        and their facets. A field at its default is left out, so an option that sets none
        of them selects, and digests, as a build without them did."""
        rules = self.link_rules
        later: dict[str, Any] = {
            "collection": self.collection,
            "link_strip_prefix": rules.strip_prefix,
            "link_index_names": list(rules.index_names),
            "path_tag_segments": self.path_tag_segments,
        }
        selection = {
            "enabled": self.enabled,
            "paths": list(self.paths),
            "link_template": self.link_template,
            **{key: value for key, value in later.items() if value},
        }
        if rules.extension != KEEP_EXTENSION:  # '' too: the link drops the suffix
            selection["link_extension"] = rules.extension
        return selection

    def gated(self) -> bool:
        """Whether the option holds what only a build past
        REPO_DOCUMENTS_COLLECTION_MIGRATION reads: a collection, a link rule, path facets
        or `{doc_path}` in the template."""
        return bool(
            self.collection
            or self.link_rules != NO_RULES
            or self.path_tag_segments
            or DOC_PATH in self.link_template
        )

    def detail(self) -> str:
        """The `detail` of the `repo_documents` row."""
        return json.dumps(
            {
                **self._selection(),
                "auto_anchors": self.auto_anchors,
                "auto_anchor_exclude": list(self.auto_anchor_exclude),
                "body_marks": self.body_marks,
                "auto_anchors_set_by": self.auto_anchors_set_by,
                "auto_anchors_set_at": self.auto_anchors_set_at,
                "auto_anchors_channel": self.auto_anchors_channel,
            },
            sort_keys=True,
        )

    def anchor_switches(self) -> tuple[bool, frozenset[str]]:
        """What decides which of the documents it scopes take automatic anchors: the order
        of the exclusions decides none."""
        return self.auto_anchors, frozenset(self.auto_anchor_exclude)

    def digest(self, entry_rules: str) -> str:
        """What the head row records of what a pass ran under: the files the option
        selects, their links and `entry_rules`, the entry's path deny rules. The anchor
        switches are left out: the leg reads none of them, so changing one repeats no
        comparison, and builds N-1 and N record the same digest for one option."""
        selection = json.dumps(self._selection(), sort_keys=True)
        return hashlib.sha256((selection + entry_rules).encode()).hexdigest()[:16]


def parse(detail: str | None) -> Options | None:
    """The option a `repo_documents` row's `detail` holds; None for no row, a detail
    that is not the object this module writes, or a collection, link rule or path facet
    level out of its bound: such an option is unread, never its default."""
    try:
        held = json.loads(detail or "")
    except ValueError:
        return None
    if not isinstance(held, dict) or not isinstance(held.get("paths"), list):
        return None
    later = _later_fields(held)
    if later is None:
        return None
    collection, rules, segments = later
    exclude = held.get("auto_anchor_exclude")
    return Options(
        enabled=held.get("enabled") is True,
        paths=tuple(str(p) for p in held["paths"][:MAX_PATHS]),
        link_template=str(held.get("link_template") or ""),
        auto_anchors=held.get("auto_anchors") is not False,
        auto_anchor_exclude=(
            tuple(str(g) for g in exclude[:MAX_EXCLUDE])
            if isinstance(exclude, list)
            else DEFAULT_AUTO_ANCHOR_EXCLUDE
        ),
        body_marks="label" if held.get("body_marks") == "label" else BODY_MARKS_DEFAULT,
        auto_anchors_set_by=_text(held, "auto_anchors_set_by"),
        auto_anchors_set_at=_text(held, "auto_anchors_set_at"),
        auto_anchors_channel=_text(held, "auto_anchors_channel"),
        collection=collection,
        link_rules=rules,
        path_tag_segments=segments,
    )


def _later_fields(held: Mapping[str, Any]) -> tuple[str, LinkRules, int] | None:
    """The collection, link rules and path facet levels `held` names, each at its default
    when absent; None when one is not of its type or out of its bound."""
    collection = held.get("collection", "")
    prefix = held.get("link_strip_prefix", "")
    extension = held.get("link_extension", KEEP_EXTENSION)
    names = held.get("link_index_names", [])
    segments = held.get("path_tag_segments", 0)
    if not (
        isinstance(collection, str)
        and isinstance(prefix, str)
        and isinstance(extension, str)
        and isinstance(names, list)
        and all(isinstance(n, str) for n in names)
        and type(segments) is int
    ):
        return None
    rules = LinkRules(prefix, extension, tuple(names))
    if collection and collection_problem(collection):
        return None
    if link_rules_problem(rules) or not 0 <= segments <= MAX_PATH_TAG_SEGMENTS:
        return None
    return collection, rules, segments


def collection_problem(name: str) -> str:
    """Why `name` is no collection the option writes documents into; '' when it may be
    one. Whether the org holds it, and the caller administers it, is the op's check."""
    if name.startswith(COLLECTION_PREFIX) and len(name) <= NAMESPACE_MAX_LEN:
        return ""
    return _COLLECTION_PROBLEM


def link_rules_problem(rules: LinkRules) -> str:
    """Why `rules` are not link rules the option stores; '' when they are."""
    prefix = rules.strip_prefix
    if len(prefix) > MAX_STRIP_PREFIX_CHARS or prefix.startswith("/") or _unwritable(prefix):
        return (
            f"link_strip_prefix: at most {MAX_STRIP_PREFIX_CHARS} characters of a path "
            "relative to the repository root, written with /"
        )
    if not _EXTENSION.fullmatch(rules.extension):
        return "link_extension: keep, '' or a dot and 1-16 letters or digits, such as .html"
    names = rules.index_names
    if len(names) > MAX_INDEX_NAMES or any(
        not 1 <= len(n) <= MAX_INDEX_NAME_CHARS or "/" in n or _unwritable(n) for n in names
    ):
        return (
            f"link_index_names: at most {MAX_INDEX_NAMES} basenames of "
            f"1-{MAX_INDEX_NAME_CHARS} characters, no '/'"
        )
    return ""


def _unwritable(text: str) -> bool:
    return "\\" in text or any(ord(c) < 32 for c in text)


def _text(held: Mapping[str, Any], key: str) -> str:
    value = held.get(key)
    return value if isinstance(value, str) else ""


def repo_document_of(source_uri: str, tags: Sequence[str]) -> tuple[str, str] | None:
    """(repository id, path in it) of a repository's own document (tagged KIND_TAG, at an
    address `repo-doc:<id>:<path>`); None for any other document."""
    if KIND_TAG not in tags or not source_uri.startswith(ADDRESS_ROOT):
        return None
    return _split(source_uri)


def _split(source_uri: str) -> tuple[str, str]:
    """(repository id, path) of an address `repo-doc:<id>:<path>`: the path is the text
    after the id's `:`."""
    rid, _, path = source_uri.removeprefix(ADDRESS_ROOT).partition(":")
    return rid, path


def repo_path_of(source_uri: str, tags: Sequence[str]) -> str:
    """The path in its repository of a repository's own document; '' for any other."""
    found = repo_document_of(source_uri, tags)
    return found[1] if found else ""


def placed(namespace: str, source_uri: str, tags: Sequence[str], actor: str) -> bool:
    """Whether a document is a repository's own document written into a collection: one
    the leg wrote (`actor`) in a collection. The leg writes there only once every live
    build reads a `placed` parse, while a writer can tag any document, and a leg document
    left in a namespace that is no longer the trunk is still a code namespace's. The
    code-linked features (anchors, marks) read none of these."""
    return (
        actor == REPO_DOCUMENTS_ACTOR
        and namespace.startswith(COLLECTION_PREFIX)
        and repo_document_of(source_uri, tags) is not None
    )


@dataclass(frozen=True)
class Brought:
    """What the head row says of the last pass that brought the tree over."""

    head: str = ""
    count: int = 0
    left_out: int = 0
    digest: str = ""
    # The repository id the documents were brought under, '' for an entry whose remote
    # names none; None for a row that names no id.
    repo_id: str | None = None
    # The newest version of the legal holds of the namespaces the pass retired in, read
    # before a pass in which a hold kept a retirement back (1 when they had none yet); 0
    # when none was kept. A change of it makes the next pass compare again, so a
    # released document is retired.
    holds_version: int = 0
    # The collection the documents were brought to; '' for the trunk code namespace.
    namespace: str = ""
    # (collection, repository id) of each collection that may still hold documents the
    # leg wrote there, under that id: a former target, which each pass empties.
    leaving: tuple[tuple[str, str], ...] = ()
    # COLLECTION_UNAVAILABLE when the last pass found the target collection takes no
    # documents, and wrote and retired nothing; '' otherwise.
    unavailable: str = ""
    # Whether the comparison looked up the creation date of every document it kept or
    # wrote without one: a document still without one then has none in the history.
    dated: bool = False

    def detail(self) -> str:
        """The row's `detail`; a field at its default is left out, so a row with none of
        them is the one a build without them writes."""
        later = {
            "holds_version": self.holds_version,
            "namespace": self.namespace,
            "leaving": [list(pair) for pair in self.leaving],
            "unavailable": self.unavailable,
            "dated": self.dated,
        }
        return json.dumps(
            {
                "count": self.count,
                "left_out": self.left_out,
                "options": self.digest,
                "repo_id": self.repo_id,
                **{key: value for key, value in later.items() if value},
            },
            sort_keys=True,
        )


def brought(value: str | None, detail: str | None) -> Brought:
    """The head row as `Brought`; the default for no row."""
    try:
        held = json.loads(detail or "")
    except ValueError:
        held = {}
    if not isinstance(held, dict):
        held = {}

    def count(key: str) -> int:
        n = held.get(key)
        return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0

    rid = held.get("repo_id")
    namespace = held.get("namespace")
    unavailable = held.get("unavailable")
    return Brought(
        head=str(value or ""),
        count=count("count"),
        left_out=count("left_out"),
        digest=str(held.get("options") or ""),
        repo_id=rid if isinstance(rid, str) else None,
        holds_version=count("holds_version"),
        namespace=namespace if isinstance(namespace, str) else "",
        leaving=_pairs(held.get("leaving")),
        unavailable=unavailable if unavailable == COLLECTION_UNAVAILABLE else "",
        dated=held.get("dated") is True,
    )


def option_and_head(state: Mapping[str, Mapping[str, Any]]) -> tuple[Options | None, Brought]:
    """The option (None for none, or one `parse` does not read) and the head row of an
    entry's state rows, keyed by `state_key`."""
    option = state.get(STATE_KEY) or {}
    row = state.get(HEAD_KEY) or {}
    return parse(option.get("detail")), brought(row.get("value"), row.get("detail"))


def _pairs(value: Any) -> tuple[tuple[str, str], ...]:
    """The (collection, repository id) pairs of a `leaving` list, sorted and each once;
    an entry of another shape, or naming no collection or no id, is left out."""
    if not isinstance(value, list):
        return ()
    found = {
        (pair[0], pair[1])
        for pair in value
        if isinstance(pair, list) and len(pair) == 2 and all(isinstance(p, str) and p for p in pair)
    }
    return tuple(sorted(found))


def repo_id(git_remote: str, repo: str) -> str:
    """The id of a repository's `repo:<id>` tag (`entry_tag`), which its documents'
    addresses carry; '' for an entry that names no host, owner and name."""
    return entry_tag(git_remote, repo).removeprefix("repo:")


def is_markdown(path: str) -> bool:
    """Whether a repository file is Markdown by its name: only those become documents."""
    return path.lower().endswith(_MARKDOWN)


def address_prefix(rid: str) -> str:
    return f"{ADDRESS_ROOT}{rid}:"


def address(rid: str, path: str) -> str:
    """The `source_uri` of the document of the file at `path`."""
    return address_prefix(rid) + path


def path_of(source_uri: str) -> str:
    """The path of the file whose document is at `source_uri`, an address
    `repo-doc:<id>:<path>`."""
    return _split(source_uri)[1]


def rid_of(source_uri: str) -> str:
    """The repository id of an address `repo-doc:<id>:<path>`; '' for any other address."""
    return _split(source_uri)[0] if source_uri.startswith(ADDRESS_ROOT) else ""


def glob_problem(paths: Sequence[str]) -> str:
    """Why a glob of `paths` is not one the option stores; '' when each is."""
    for glob in paths:
        if not glob or len(glob) > MAX_GLOB_CHARS:
            return f"each glob of paths holds between 1 and {MAX_GLOB_CHARS} characters"
        if glob.startswith("/") or "\\" in glob or any(ord(c) < 32 for c in glob):
            return "a glob of paths is relative to the repository root and written with /"
    return ""


def _pattern(glob: str) -> str:
    """`glob` as a regular expression over a whole path: `**/` is any run of
    directories, none included, `**` any text, `*` and `?` stay inside one segment."""
    out: list[str] = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return "".join(out)


def selector(paths: Sequence[str]) -> Callable[[str], bool]:
    """Whether a path is a Markdown file one of the globs `paths` selects."""
    if not paths:
        return lambda _path: False
    matches = re.compile("|".join(f"(?:{_pattern(g)})" for g in paths)).fullmatch

    def selects(path: str) -> bool:
        return is_markdown(path) and matches(path) is not None

    return selects


def selected(tree: Mapping[str, str], paths: Sequence[str], cap: int) -> tuple[dict[str, str], int]:
    """(path -> blob id of the files of `tree` that are documents, how many are left
    out): the Markdown files the globs select, in path order, the ones past `cap` left
    out."""
    selects = selector(paths)
    chosen = sorted(p for p in tree if selects(p))
    return {p: tree[p] for p in chosen[:cap]}, max(0, len(chosen) - cap)


def _segments(text: str) -> str:
    return "/".join(quote(segment, safe="") for segment in text.split("/"))


def doc_path(path: str, rules: LinkRules) -> str:
    """The path of the file at `path` on the rendered documentation site: without the
    strip prefix when it starts with it, a basename stem of `rules.index_names` written
    `index`, and a `.md` or `.markdown` suffix (any case) kept for `keep`, else replaced
    by the rules' extension. The extension rule leaves a name with no Markdown suffix as
    it is."""
    if rules.strip_prefix and path.startswith(rules.strip_prefix):
        path = path[len(rules.strip_prefix) :]
    folder, slash, name = path.rpartition("/")
    stem, suffix = name, ""
    lowered = name.lower()
    for markdown in _MARKDOWN:
        if lowered.endswith(markdown):
            stem, suffix = name[: -len(markdown)], name[-len(markdown) :]
            break
    if stem in rules.index_names:
        stem = "index"
    if suffix and rules.extension != KEEP_EXTENSION:
        suffix = rules.extension
    return f"{folder}{slash}{stem}{suffix}"


def link(
    template: str, *, branch: str, path: str, commit: str, rules: LinkRules = NO_RULES
) -> str | None:
    """The document's link: `template` with `{branch}`, `{path}`, `{commit}` and
    `{doc_path}` (`doc_path` under `rules`) filled in, each segment of the branch and the
    paths percent-encoded; `{path}` is always the whole repository path. None for no
    template or a result a document does not store (`source_fields.stored_link`: https,
    a host)."""
    if not template:
        return None
    filled = (
        template.replace("{branch}", _segments(branch))
        .replace("{path}", _segments(path))
        .replace("{commit}", quote(commit, safe=""))
        .replace(DOC_PATH, _segments(doc_path(path, rules)))
    )
    return source_fields.stored_link(filled)


def title_of(path: str, text: str) -> str:
    """The file's first level-one heading, else its path."""
    for line in text.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()[:200]
    return path
