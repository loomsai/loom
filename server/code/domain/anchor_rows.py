"""What the follow engine reads and writes of any anchor table: the follow columns, the
move it decides, and what a file anchor reads at a head."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

from server.code.domain.anchor import Definition, Link


class Former(TypedDict):
    """An identity an anchor had before a move, with its baseline there and where that
    baseline's text was."""

    path: str
    name: str
    hash: str
    baseline_commit: str
    baseline_path: str
    baseline_name: str


class FollowRow(TypedDict):
    """The columns the follow engine reads and writes: every anchor table carries them
    with these names and types."""

    org: str
    code_namespace: str
    path: str
    qualified_name: str
    body_hash: str
    checked_hash: str
    start_line: int
    end_line: int
    state: str
    checked_commit: str
    checked_path: str
    anchored_commit: str
    anchored_path: str
    anchored_hash: str
    anchored_name: str
    baseline_commit: str
    baseline_path: str
    baseline_name: str
    changed_since: str
    former: list[Former]
    carried: int
    fingerprint_version: str
    version: int
    covered: int  # a pass under the repository lease checked it, or it was inserted under one


@dataclass
class Move[R: FollowRow]:
    """An anchor's stored row and the link it becomes; None for a file anchor that is
    dropped (its subject has a finer anchor in that file)."""

    row: R
    link: Link | None


@dataclass(frozen=True)
class FileRead:
    """A file anchor read at a head."""

    # the fingerprint of the file's lines that hold a name its subject cites
    cited: str
    # a finer anchor takes its place: one of `defined`, or one the subject has already
    replaced: bool
    # the definitions its subject names that the file holds there and the subject has
    # no anchor for: each gets one
    defined: list[Definition]
