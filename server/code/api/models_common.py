"""What every code.* input shares: the identity block, the `namespaces` list rule,
and the serializer helpers that keep a disclosure off the wire until it fired.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from server.code.domain.lesson import CodeLesson
from server.core.content_tag import CONTENT
from server.core.naming import present
from server.operations.base import MCP_HIDDEN

# The overlay's own bounds (server/code/app/index/pr_overlay.py): files parsed, characters
# of diff. A file over `code_ingest_max_file_bytes` is accepted and not parsed
# (`pr_overlay._capped_read`).
PR_FILES_MAX = 50
PR_DIFF_MAX_CHARS = 1_500_000


class _CodeIdentity(BaseModel):
    """org/namespace default to the deployment's code plane; agent/user_id
    ride along for trace attribution (never authorization)."""

    org: str = ""
    namespace: str = ""
    agent: str = "-"
    user_id: str = "-"
    # trace attribution: which integration is calling (clickgap|claude-code|…)
    consumer: str = ""


class _KeepsNamedNamespace(BaseModel):
    """Keeps the model's `namespace` as the request named it. The transport fills an
    absent `namespace` with the code plane's default only after validation
    (`gates.with_target`), so a read given `repo_group` leads with the member the caller
    named (`groups.scope_of`), never with that default, and a report over every readable
    repository is not narrowed to it (`code.agent_use`)."""

    _named_namespace: str = PrivateAttr(default="")

    @model_validator(mode="after")
    def _keep_named_namespace(self) -> Self:
        self._named_namespace = present(getattr(self, "namespace", "")) or ""
        return self

    @property
    def named_namespace(self) -> str:
        """The namespace the request named, '' when it named none."""
        return self._named_namespace


class _NamedNamespace(_CodeIdentity, _KeepsNamedNamespace):
    """The identity block, with `namespace` kept as the request named it."""


class _ResultLessons(BaseModel):
    """The `lessons` a code answer carries for the files it returns."""

    # Attach `lessons`: the memories about the answer's top files (for
    # code.context_pack, a `task` briefing's only). False = none.
    # Not in the MCP listing (every session pays for it) but accepted there.
    include_lessons: bool = Field(default=True, json_schema_extra=MCP_HIDDEN)
    # The memory namespaces `lessons` reads besides the repository's team rules (over
    # MCP the caller's memory home, filled in); one the caller cannot read is skipped.
    lesson_namespaces: list[str] = Field(
        default_factory=list, max_length=4, json_schema_extra=MCP_HIDDEN
    )


def _drop_empty_lessons(data: dict[str, Any]) -> dict[str, Any]:
    """`lessons` and `lessons_left_out` stay off the wire until they say something."""
    for key in ("lessons", "lessons_left_out"):
        if not data.get(key):
            data.pop(key, None)
    return data


class _LessonsOut(BaseModel):
    # An output with its own serializer calls `_drop_empty_lessons` there: a subclass's
    # serializer replaces this one.
    @model_serializer(mode="wrap")
    def _drop_empty(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return _drop_empty_lessons(handler(self))

    # The memories about the answer's top files, best first, capped at
    # `code_result_lessons_tokens`; each row {path, memory_key, namespace, excerpt,
    # code_state}, with `rev`, `first_written`, `changed_since`, `code_moved` and
    # `supersedes_key` when set.
    # `code_state` is the worst state of the row's links to code in the file: `fresh`,
    # `moved`, or `changed`, `unresolved` or `missing` when that code differs from what the
    # memory was written against; `unlinked` for a row with no link whose text names a
    # file by its path, which the read has no comparison for; '' for a row that names the
    # file only in `files`. The links are checked against the repository's trunk: on an
    # answer from another branch a row that check found `fresh` or `moved` reads
    # `unknown`, with no `rev` or `code_moved`, and a `changed`, `unresolved` or
    # `missing` row reads as on trunk.
    # `rev` is the first 12 characters of the commit that link was
    # anchored at, `first_written` the day a row with a code state was first written,
    # which a later write of its text does not move. `code_state` and `rev` describe
    # the repository as indexed, not the caller's checkout. `changed_since` is
    # the commit that put its code in a `changed`, `unresolved` or `missing` state, when
    # known; `code_moved` lists its links to code in the file that is now at another path
    # or symbol than the memory was written against, each a code link's non-empty fields:
    # where the code is (`path`, with `symbol`, `start_line` and `end_line` for a
    # definition), its `state` (with `changed_since` when it changed) and what the
    # memory's text still calls it (`was_path`, with `was_symbol` for a definition);
    # `supersedes_key` the key of the older row it replaces.
    lessons: list[CodeLesson] = Field(default_factory=list)
    # How many rows about those files the lessons' token cap or a cut left out, with
    # the rows another row read for the answer supersedes.
    lessons_left_out: int = 0


class CodeDecisionRef(BaseModel):
    """One decision or constraint a code answer cites: a row `memory.for_file` lists for a
    path (`via: path`), or a decision a linked run recorded (`via: run`)."""

    memory_key: str
    # The namespace that holds the row: the repository's trunk code namespace for a
    # path-linked row.
    namespace: str
    kind: Literal["decision", "constraint"] = "decision"
    # The row as `memory.for_file` prints it (at most 300 characters).
    line: Annotated[str, CONTENT] = Field(default="", max_length=300)
    via: Literal["path", "run"] = "path"
    # The run that recorded it; '' for a path-linked row.
    run_id: str = ""


class _PrPostImage(BaseModel):
    """An open PR's post-image sent by the caller, for the ops whose `pr_number`
    overlays the PR on the index. A caller holding the PR's checkout (a CI review
    job) sends the changed files' text and the PR's diff, and the overlay parses
    them instead of reading `refs/pull/N/head` from a git mirror, so any Loom on
    the service answers, one with no mirror (yet) included. Read for this
    request only: nothing sent here is written to the index or stored."""

    # Repo-relative path -> the file's full text at the PR's head, for the files the PR adds
    # or modifies (at most 50, within the request body cap; one over
    # `code_ingest_max_file_bytes` is not parsed). Needs `pr_number`.
    pr_files: dict[str, str] = Field(
        default_factory=dict, max_length=PR_FILES_MAX, json_schema_extra=MCP_HIDDEN, fail_fast=True
    )
    # The PR's unified diff against its merge-base (at most 1,500,000 characters):
    # its hunks say which functions the PR modifies, its paths name the files it
    # deletes, and its `index` lines name each file's old blob.
    pr_diff: str = Field(default="", max_length=PR_DIFF_MAX_CHARS, json_schema_extra=MCP_HIDDEN)
    # The PR's head and base commits as the caller knows them; they label the
    # answer (`overlay_head_sha`) and never reach git. '' = derived from the text.
    pr_head_sha: str = Field(default="", max_length=64, json_schema_extra=MCP_HIDDEN)
    pr_base_sha: str = Field(default="", max_length=64, json_schema_extra=MCP_HIDDEN)

    @model_validator(mode="after")
    def _check_post_image(self) -> _PrPostImage:
        if not (self.pr_files or self.pr_diff):
            return self
        if not int(getattr(self, "pr_number", 0) or 0):
            raise ValueError("pr_files and pr_diff need the pr_number they belong to")
        for path in self.pr_files:
            if not _safe_path(path):
                raise ValueError(f"pr_files path {path!r} is not a repo-relative path")
        return self


def _safe_path(path: str) -> bool:
    parts = path.split("/")
    return bool(path) and not path.startswith("/") and ".." not in parts and "" not in parts


def _trim_namespaces(v: list[str]) -> list[str]:
    """A `namespaces` list on the wire: trimmed, 1..128 characters each,
    duplicates removed in order (code.search fan-out and code.symbol presence share
    the rule)."""
    out: list[str] = []
    for raw in v:
        ns = raw.strip()
        if not ns or len(ns) > 128:
            raise ValueError("each namespaces entry must be 1..128 characters")
        if ns not in out:
            out.append(ns)
    return out


_GIT_SHA = re.compile(r"[0-9a-f]{7,64}")


def _git_sha(v: str) -> str:
    """A commit id on the wire: empty, or 7..64 hex characters (a SHA-1 or
    SHA-256 object name, full or abbreviated), lower-cased. These values
    reach `git` as revision arguments — at once, or later from the index
    state they are stored in — where anything else could be read as an
    option (`--output=<path>` makes `git log` write a file)."""
    sha = v.strip().lower()
    if sha and not _GIT_SHA.fullmatch(sha):
        raise ValueError("must be a commit sha: 7..64 hex characters")
    return sha


def _lead_namespaces(namespace: str, namespaces: list[str]) -> list[str]:
    """`namespace`, when named and absent from a non-empty list, leads it; a
    blank or "-" namespace names none."""
    if namespaces and present(namespace) and namespace not in namespaces:
        return [namespace, *namespaces]
    return namespaces


def _drop_empty_presence_keys(data: dict[str, Any]) -> dict[str, Any]:
    """The presence block is on the wire only when it fired: an empty
    `presence` / `summary` is dropped from the payload."""
    if not data.get("presence"):
        data.pop("presence", None)
    if not data.get("summary"):
        data.pop("summary", None)
    return data


def _lead_first(data: dict[str, Any]) -> dict[str, Any]:
    """The `lead` block first on the wire when it holds an entry, off it otherwise: an
    agent reads the answers a text search cannot give before the source."""
    lead = data.pop("lead", None)
    return {"lead": lead, **data} if lead else data


def _drop_unfired_symbol_blocks(data: dict[str, Any]) -> dict[str, Any]:
    """The neighbours block and the citing documents ride only when they
    fired, so a plain lookup's payload carries neither."""
    if not data.get("documented_in"):
        data.pop("documented_in", None)
    if not data.get("neighbours"):
        for k in ("neighbours", "anchors", "neighbour_tokens", "anchors_capped"):
            data.pop(k, None)
    return data


def _drop_unset_symbol_context(data: dict[str, Any]) -> dict[str, Any]:
    """The uses and ranking disclosures ride only when they say something:
    `uses` when a read answered (an empty list is an answer), `uses_skipped`
    when a requested read did not, `uses_tokens` when a block was budgeted,
    `picked_by` when context was given. Otherwise the key is off the wire."""
    if data.get("uses") is None:
        data.pop("uses", None)
    if not data.get("uses_skipped"):
        data.pop("uses_skipped", None)
    if not data.get("uses_tokens"):
        data.pop("uses_tokens", None)
    if not data.get("picked_by"):
        data.pop("picked_by", None)
    if not data.get("hierarchy"):
        data.pop("hierarchy", None)  # only a type with edges carries it
    return _drop_unset_resolved_by(data)


def _drop_unset_resolved_by(data: dict[str, Any]) -> dict[str, Any]:
    """`resolved_by` rides only when a tolerant form bound the name; an
    exact hit's payload omits it."""
    if not data.get("resolved_by"):
        data.pop("resolved_by", None)
    return data


_OVERLAY_KEYS = ("overlay", "overlay_head_sha", "overlay_added", "overlay_note")


def _drop_unset_overlay(data: dict[str, Any]) -> dict[str, Any]:
    """The overlay disclosure rides only when the request named a PR
    (`pr_number`): `overlay: true` with the head the post-image came from, or
    `overlay: false` with the reason. A request without one omits the keys."""
    if not data.get("overlay") and not data.get("overlay_note"):
        for k in _OVERLAY_KEYS:
            data.pop(k, None)
    return data
