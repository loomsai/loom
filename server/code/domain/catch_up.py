"""code.catch_up's pure parts: the cursor a catch-up position is kept as, the forms of
`since` and `until`, the key a position is kept under, and the module a pull request is
listed under.

A position is the last pull request a person caught up to, as the pair
`(merged_at, pr_number)`. The ledger's `merged_at` holds whole seconds, so two pull
requests can merge in one second: a bare time would skip the second of them forever when
a page ends between the two. The pair is stored as one number, `(seconds << 32) | pr`,
which sorts as the pair does and fits a UInt64 until 2106.
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any, Literal

from server.code.domain.time_window import iso_z
from server.core.datetimes import as_aware_utc, to_naive_utc_second
from server.core.errors import ValidationError

OP = "code.catch_up"
# The window a call reads when no position of the caller's is kept and `since` names none.
DEFAULT_WINDOW_DAYS = 30  # not a setting: the wire documents `default` as the last 30 days
_SHIFT = 32
_PR_MASK = (1 << _SHIFT) - 1
# The pull request number of a commit's position: after every pull request merged in the
# commit's second, so "since a commit" starts after that second.
AFTER_SECOND = _PR_MASK

ScopeKind = Literal["path", "prefix", "symbol"]
BoundKind = Literal["last", "date", "cursor", "commit", "head"]

# A dashed date with an optional time: a run of digits alone is a commit.
_DATED = re.compile(r"\d{4}-\d{2}-\d{2}")
_COMMIT = re.compile(r"[0-9a-fA-F]{7,40}")


def encode_cursor(merged_at: datetime, pr_number: int) -> int:
    """The position after the pull request `pr_number` merged at `merged_at` (naive UTC,
    or aware), as one number that sorts as the pair."""
    return (int(as_aware_utc(merged_at).timestamp()) << _SHIFT) | (int(pr_number) & _PR_MASK)


def decode_cursor(value: int) -> tuple[datetime, int]:
    """(merged_at as naive UTC, pr_number) of a position."""
    at = datetime.fromtimestamp(int(value) >> _SHIFT, UTC).replace(tzinfo=None)
    return at, int(value) & _PR_MASK


def cursor_token(merged_at: datetime, pr_number: int) -> str:
    """The `since` that starts after the pull request: `2026-12-03T10:15:00Z#843`."""
    return f"{iso_z(merged_at)}#{int(pr_number)}"


@dataclass(frozen=True, slots=True)
class Bound:
    """One end of the window as the call named it. `at` is naive UTC; `pr` is the pull
    request a `cursor` starts after; `sha` the commit a `commit` names, resolved later."""

    kind: BoundKind
    at: datetime | None = None
    pr: int = 0
    sha: str = ""


def _refused(message: str) -> ValidationError:
    """A `since` or `until` in no form the op reads: its 422, which quotes the caller's
    own value."""
    return ValidationError(f"{OP}: {message}")


def _time(text: str, *, day_end: bool = False) -> datetime:
    """`YYYY-MM-DD[THH:MM[:SS]]`, with `Z` or an offset, as naive UTC. A bare date is its
    first second, or with `day_end` its last. Refused for anything else."""
    if _DATED.match(text):
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if day_end and len(text) == 10:
                parsed = datetime.combine(parsed.date(), time(23, 59, 59))
            # OverflowError: an offset that moves year 1 or 9999 out of a datetime's range.
            return to_naive_utc_second(parsed)
        except (ValueError, OverflowError):
            pass
    raise _refused(f"{text!r} is not a date (YYYY-MM-DD) or a date and time")


def parse_since(text: str) -> Bound:
    """`last` (or ''), a date or a date and time (from its first second), a `next_since`
    token `<time>#<pr>` (after that pull request), or a commit of 7 to 40 hex characters.
    A dashed date is a date, so `20241203` is a commit. Refused for anything else."""
    text = text.strip()
    if text in ("", "last"):
        return Bound("last")
    if "#" in text:
        at, _, pr = text.rpartition("#")
        # ASCII only: `isdigit` also admits digits `int` refuses, such as '²'.
        if not (pr.isascii() and pr.isdigit()) or int(pr) > _PR_MASK:
            raise _refused(f"{text!r}: a next_since token is <time>#<pr number>")
        return Bound("cursor", _time(at), int(pr))
    if _DATED.match(text):
        return Bound("date", _time(text))
    if _COMMIT.fullmatch(text):
        return Bound("commit", sha=text.lower())
    raise _refused(
        f"{text!r}: since is last, a date (YYYY-MM-DD), a date and time, a next_since token "
        "or a commit"
    )


def parse_until(text: str) -> Bound:
    """'' (the indexed head), a date (through its last second) or a date and time, or a
    commit of 7 to 40 hex characters. Refused for anything else."""
    text = text.strip()
    if not text:
        return Bound("head")
    if _DATED.match(text):
        return Bound("date", _time(text, day_end=True))
    if _COMMIT.fullmatch(text):
        return Bound("commit", sha=text.lower())
    raise _refused(f"{text!r}: until is '', a date (YYYY-MM-DD), a date and time or a commit")


def default_since(now: datetime) -> datetime:
    """The start of the default window: `DEFAULT_WINDOW_DAYS` before `now`, to the second."""
    return (now - timedelta(days=DEFAULT_WINDOW_DAYS)).replace(microsecond=0)


def normal_scope(kind: ScopeKind, value: str) -> str:
    """The scope as a position is kept under it: a path from the repository's root; a
    folder the same with one trailing `/`, and `/` for the whole repository; a symbol as
    written, trimmed."""
    if kind == "symbol":
        return value.strip()
    raw = value.strip().replace("\\", "/")
    path = posixpath.normpath(raw).lstrip("/") if raw else ""
    if path == ".":
        path = ""
    if kind == "path":
        return path
    return f"{path}/" if path else "/"


def scope_key(kind: ScopeKind, scope: str) -> str:
    """The receipt key of a scope `normal_scope` gave: `path:src/a.py`, `prefix:src/`
    (`prefix:/` for the whole repository) or `symbol:Invoice.total`."""
    return f"{kind}:{scope}"


def _folder(path: str) -> str:
    """The folder a file is in, with a trailing `/`; `/` for the repository's root."""
    parent = posixpath.dirname(path)
    return f"{parent}/" if parent else "/"


def module_of(kind: ScopeKind, scope: str, scope_files: Sequence[str]) -> str:
    """The module a pull request is listed under. A file: its folder. A folder: the
    folder one level below it that holds most of the pull request's files there, the
    first by name on a tie, the folder itself for files directly in it. A symbol: the
    folder of the first definition file the pull request changed."""
    if kind == "path":
        return _folder(scope)
    if kind == "symbol":
        return _folder(scope_files[0]) if scope_files else "/"
    base = "" if scope == "/" else scope
    counts: Counter[str] = Counter()
    for f in scope_files:
        if f.startswith(base):
            head, below, _ = f[len(base) :].partition("/")
            counts[f"{base}{head}/" if below else scope] += 1
    if not counts:
        return scope
    return min(counts.items(), key=lambda item: (-item[1], item[0]))[0]


def group(
    prs: Sequence[Mapping[str, Any]], modules: Mapping[int, str]
) -> list[tuple[str, list[Mapping[str, Any]]]]:
    """The pull requests by module, the modules by name and each one's pull requests
    oldest first (by `merged_at`, then `pr_number`)."""
    by_module: dict[str, list[Mapping[str, Any]]] = {}
    for pr in prs:
        by_module.setdefault(modules[int(pr["pr_number"])], []).append(pr)
    return [
        (module, sorted(rows, key=lambda r: (r["merged_at"], int(r["pr_number"]))))
        for module, rows in sorted(by_module.items())
    ]
