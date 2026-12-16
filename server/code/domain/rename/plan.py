"""The compact rename plan: what one build found, as the per-commit cache stores it and
every page of the reply reads it. Pure."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import astuple, dataclass, field
from typing import Any

from server.code.domain.rename.causes import (
    PLAN_CAUSES,
    REFUSAL_CAUSES,
    SCOPES,
    SITE_CAUSES,
    VERDICTS,
)

# A cause a stored plan can carry; a reply cause is set per page and never stored.
_STORED_CAUSES = SITE_CAUSES | PLAN_CAUSES | REFUSAL_CAUSES

# (line, start_col, end_col, replacement): a 1-based line and byte columns of the old name.
Edit = tuple[int, int, int, str]


@dataclass(frozen=True, slots=True)
class TargetInfo:
    """The definition a plan renames; the reply's `RenameTarget` carries the same fields."""

    symbol_id: str
    qualified_name: str
    kind: str
    site: str  # "path:line" of the definition
    tier: str  # "scip" | "treesitter"
    scope: str  # "module" | "member" | "nested"
    old_name: str
    new_name: str


@dataclass(frozen=True, slots=True)
class FilePlan:
    path: str
    old_blob: str
    new_blob: str
    edits: tuple[Edit, ...]  # sorted, non-overlapping
    # What the file's rendered diff costs a reply, so a later page is cut without rendering
    # the files before it: estimated tokens, and serialized characters with its file row.
    diff_tokens: int
    diff_chars: int


@dataclass(frozen=True, slots=True)
class Plan:
    verdict: str
    causes: tuple[str, ...]
    as_of: str
    target: TargetInfo | None
    files: tuple[FilePlan, ...] = ()  # path order; empty unless the verdict carries a diff
    unresolved: tuple[tuple[str, str], ...] = ()  # (site, cause) in (path, line) order
    unresolved_count: int = 0  # the true count, which a capped plan's list falls short of
    mentions: tuple[str, ...] = ()
    mentions_count: int = 0
    candidates: tuple[tuple[str, str, str, str], ...] = ()  # (symbol_id, site, qname, kind)
    edits_count: int = 0
    # Every page of one plan carries it, so a client never joins pages of two builds.
    plan_id: str = field(init=False)

    def __post_init__(self) -> None:
        body = [
            self.as_of,
            None if self.target is None else astuple(self.target),
            [(f.path, f.old_blob, f.new_blob, f.edits) for f in self.files],
            self.unresolved,
        ]
        digest = hashlib.sha256(json.dumps(body, separators=(",", ":")).encode())
        object.__setattr__(self, "plan_id", digest.hexdigest()[:16])

    def to_payload(self) -> dict[str, Any]:
        """JSON lists under short keys. An edit's replacement is an index into `r`, the
        plan's few distinct replacements, so 2,000 edits do not repeat a long name."""
        reps = sorted({e[3] for f in self.files for e in f.edits})
        rep_at = {r: i for i, r in enumerate(reps)}
        return {
            "v": self.verdict,
            "c": list(self.causes),
            "a": self.as_of,
            "t": None if self.target is None else list(astuple(self.target)),
            "r": reps,
            "f": [
                [f.path, f.old_blob, f.new_blob, f.diff_tokens, f.diff_chars, _flat(f, rep_at)]
                for f in self.files
            ],
            "u": [list(u) for u in self.unresolved],
            "uc": self.unresolved_count,
            "m": list(self.mentions),
            "mc": self.mentions_count,
            "k": [list(c) for c in self.candidates],
            "e": self.edits_count,
        }

    @classmethod
    def from_payload(cls, d: Mapping[str, Any]) -> Plan:
        """The plan `to_payload` wrote, with a verdict, causes and target scope this build
        knows; ValueError for any other shape or value, which a cache treats as a miss."""
        try:
            reps = _strs(d["r"])
            target = d["t"]
            return cls(
                verdict=_known(d["v"], VERDICTS, "verdict"),
                causes=tuple(_known(c, _STORED_CAUSES, "cause") for c in _list(d["c"])),
                as_of=_value(d["a"], str),
                target=None if target is None else _target(target),
                files=tuple(_file_plan(row, reps) for row in _list(d["f"])),
                unresolved=tuple(_site(u) for u in _list(d["u"])),
                unresolved_count=_value(d["uc"], int),
                mentions=_strs(d["m"]),
                mentions_count=_value(d["mc"], int),
                candidates=tuple(_candidate(c) for c in _list(d["k"])),
                edits_count=_value(d["e"], int),
            )
        except (KeyError, IndexError, TypeError) as e:
            raise ValueError("not a rename plan payload") from e


def _flat(f: FilePlan, rep_at: Mapping[str, int]) -> list[int]:
    return [n for line, col, end, rep in f.edits for n in (line, col, end, rep_at[rep])]


def _value[T](v: object, kind: type[T]) -> T:
    """`v` when it is exactly a `kind` (a bool is no int), and no negative int."""
    if type(v) is not kind or (isinstance(v, int) and v < 0):
        raise ValueError(f"expected {kind.__name__}, got {v!r}")
    return v


def _list(v: object) -> list[Any]:
    return _value(v, list)


def _strs(v: object) -> tuple[str, ...]:
    return tuple(_value(x, str) for x in _list(v))


def _known(v: object, known: frozenset[str], what: str) -> str:
    """`v` when this build knows it. Builds N-1 and N share the cache, so a row with a value
    only the other build knows is a miss here, not a failed reply: a cause with no next
    step, or a verdict or scope the reply's `Literal` refuses."""
    value = _value(v, str)
    if value not in known:
        raise ValueError(f"unknown {what} {value!r}")
    return value


def _target(v: object) -> TargetInfo:
    target = TargetInfo(*_strs(v))
    _known(target.scope, SCOPES, "scope")
    return target


def _site(v: object) -> tuple[str, str]:
    site, cause = _strs(v)
    return site, _known(cause, _STORED_CAUSES, "cause")


def _candidate(v: object) -> tuple[str, str, str, str]:
    symbol_id, site, qualified_name, kind = _strs(v)
    return symbol_id, site, qualified_name, kind


def _file_plan(row: object, reps: tuple[str, ...]) -> FilePlan:
    path, old_blob, new_blob, tokens, chars, flat = _list(row)
    nums = [_value(n, int) for n in _list(flat)]
    if len(nums) % 4:
        raise ValueError(f"edits of {path!r} are not (line, col, end, replacement) rows")
    return FilePlan(
        path=_value(path, str),
        old_blob=_value(old_blob, str),
        new_blob=_value(new_blob, str),
        edits=tuple(
            (nums[i], nums[i + 1], nums[i + 2], reps[nums[i + 3]]) for i in range(0, len(nums), 4)
        ),
        diff_tokens=_value(tokens, int),
        diff_chars=_value(chars, int),
    )
