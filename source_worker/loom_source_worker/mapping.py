"""The read mapping: which tools list and fetch a source's documents, written as data.

A mapping pins each tool by the digest of its advertised definition, builds every call
from an argument template, and says how a result is read. `load` admits nothing the
format does not name.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import abc
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ._syntax import https_origin
from .sync_types import ToolDefinition

PLACEHOLDER = "$value"
Placeholder = Literal["document_id", "cursor", "since", "scope"]

_Name = Annotated[str, StringConstraints(min_length=1, max_length=128)]
_Marker = Annotated[str, StringConstraints(min_length=1, max_length=256)]
_Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
# The keys from a result, or from one listed item, down to a value.
_Path = Annotated[tuple[_Name, ...], Field(min_length=1, max_length=8)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Limits(_Model):
    # The texts and structured content of one result, in bytes.
    max_result_bytes: int = Field(ge=1, le=16_000_000)
    max_text_bytes: int = Field(ge=1, le=4_000_000)
    max_pages_per_turn: int = Field(ge=1, le=256)


class Matcher(_Model):
    """An answer known by its error flag and the start of its one text block."""

    is_error: bool
    text_prefix: _Marker


class TextFrame(_Model):
    start: _Marker
    end: _Marker


def _placeholders(template: Any) -> set[str]:
    """The placeholders a template names; a `$value` key in any other form is refused."""
    if isinstance(template, dict):
        if PLACEHOLDER in template:
            name = template[PLACEHOLDER]
            if len(template) != 1 or name not in get_args(Placeholder):
                raise ValueError("a placeholder is exactly one named value")
            return {name}
        template = list(template.values())
    names: set[str] = set()
    if isinstance(template, list):
        for item in template:
            names |= _placeholders(item)
    return names


class Fetch(_Model):
    tool: _Name
    definition_sha256: _Sha256
    arguments: dict[str, Any]
    result: Literal["structured", "json_text", "text"]
    id_path: _Path | None = None
    title_path: _Path | None = None
    text_path: _Path | None = None
    link_path: _Path | None = None
    revision_path: _Path | None = None
    # The list of the document's tags in a JSON result.
    tags_path: _Path | None = None
    text_frame: TextFrame | None = None
    title_regex: str | None = None
    link_template: str | None = None
    truncated_marker: _Marker | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Fetch:
        if PLACEHOLDER in self.arguments or _placeholders(self.arguments) - {"scope"} != {
            "document_id"
        }:
            raise ValueError("a fetch names its document, and may name the scope")
        paths = (
            self.id_path,
            self.title_path,
            self.text_path,
            self.link_path,
            self.revision_path,
            self.tags_path,
        )
        if self.result == "text":
            if any(path is not None for path in paths):
                raise ValueError("a text result has no paths")
        elif None in (self.id_path, self.text_path) or self.text_frame or self.title_regex:
            raise ValueError("a JSON result names its id and text paths, and no text frame")
        if self.title_regex is not None:
            try:
                groups = re.compile(self.title_regex).groups
            except re.error:
                groups = 0
            if groups != 1:
                raise ValueError("the title pattern has exactly one group")
        if self.link_template is not None and self.link_template.count("{id}") != 1:
            raise ValueError("the link template names the id once")
        return self


class Listing(_Model):
    tool: _Name
    definition_sha256: _Sha256
    arguments: dict[str, Any]
    result: Literal["structured", "json_text"]
    # Empty when the result is itself the list of items.
    items_path: Annotated[tuple[_Name, ...], Field(max_length=8)]
    id_path: _Path
    revision_path: _Path | None = None
    modified_path: _Path | None = None
    title_path: _Path | None = None
    link_path: _Path | None = None
    next_cursor_path: _Path | None = None
    # Whether a listing read to its last page names every document of the scope.
    complete: bool
    # Whether the tool can list only what changed since a time.
    changed_since: bool

    @model_validator(mode="after")
    def _coherent(self) -> Listing:
        named = _placeholders(self.arguments)
        if PLACEHOLDER in self.arguments or "document_id" in named:
            raise ValueError("a listing names no document")
        if ("cursor" in named) != (self.next_cursor_path is not None):
            raise ValueError("a paged listing has a cursor placeholder and a cursor path")
        if self.next_cursor_path is not None and not self.items_path:
            raise ValueError("a result that is itself the list holds no cursor")
        if ("since" in named) != self.changed_since:
            raise ValueError("a listing by time has a since placeholder and declares it")
        if self.changed_since and self.modified_path is None:
            raise ValueError("a listing by time reads each item's modified time")
        return self


class Removed(_Model):
    """How a removal is learned: from a complete listing, from a fetch the upstream
    answers as not found, or not at all."""

    mode: Literal["listing", "fetch_not_found", "none"]
    not_found: Matcher | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Removed:
        if (self.mode == "fetch_not_found") != (self.not_found is not None):
            raise ValueError("only a not-found check has a not-found matcher")
        return self


class Mapping(_Model):
    version: Literal[1]
    link_origins: Annotated[tuple[str, ...], Field(max_length=32)]
    limits: Limits
    fetch: Fetch
    # Without a listing the source is the registration's selected items.
    listing: Listing | None = Field(default=None, alias="list")
    removed: Removed
    denied: Matcher | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Mapping:
        origins = self.link_origins
        if len(set(origins)) != len(origins) or not all(map(https_origin, origins)):
            raise ValueError("a link origin is written as https://host[:port], once")
        if self.removed.mode == "listing" and not (self.listing and self.listing.complete):
            raise ValueError("removal by listing needs a complete listing")
        found, denied = self.removed.not_found, self.denied
        if found and denied and found.is_error == denied.is_error:
            one, other = found.text_prefix, denied.text_prefix
            if one.startswith(other) or other.startswith(one):
                # One answer must never read as both: a denial is not a removal.
                raise ValueError("the not-found and denied matchers overlap")
        return self


def canonical(value: Any) -> bytes:
    """The one JSON spelling of a value: sorted keys, no spaces, UTF-8."""
    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def load(raw: bytes) -> Mapping:
    """Parse a mapping; a `ValueError` names what the format does not admit."""
    return Mapping.model_validate_json(raw)


def digest(mapping: Mapping) -> str:
    """The mapping's identity: equal for every spelling of the same mapping. A fetch
    that names no `tags_path` is hashed without the key, so a mapping that reads no
    tags keeps the digest its sources are approved on."""
    dumped = mapping.model_dump(mode="json", by_alias=True)
    if dumped["fetch"]["tags_path"] is None:
        del dumped["fetch"]["tags_path"]
    return hashlib.sha256(canonical(dumped)).hexdigest()


def definition_digest(tool: ToolDefinition) -> str:
    """The digest a mapping pins a tool by. The description is left out: it changes
    without changing the call."""
    definition = {
        "name": tool.name,
        "inputSchema": tool.input_schema,
        "outputSchema": tool.output_schema,
        "readOnlyHint": tool.read_only,
    }
    return hashlib.sha256(canonical(definition)).hexdigest()


_NO_VALUE = object()


def fill(template: Any, values: abc.Mapping[str, str | None]) -> Any:
    """The template with each placeholder replaced by its value. A placeholder whose
    value is absent or empty drops its key, or its place in a list."""
    if isinstance(template, dict):
        if PLACEHOLDER in template:
            return values.get(template[PLACEHOLDER]) or _NO_VALUE
        filled = {key: fill(value, values) for key, value in template.items()}
        return {key: value for key, value in filled.items() if value is not _NO_VALUE}
    if isinstance(template, list):
        return [
            value for value in (fill(item, values) for item in template) if value is not _NO_VALUE
        ]
    return template
