"""The coding-agent plugin's off-the-record state on this machine, read only.

The Python twin of the plugin's `lib/durable-state.mjs`, `lib/session-lineage.mjs` and
`lib/session-switches.mjs`: one session record per session under
`<home>/.loom/state/sessions/`, the offhold marker in the temp directory, the off test,
the switch grammar and the key of the text typed after an `on-record` switch. A record
that cannot be read is told apart from a missing one: its session is off the record (fail
closed), as the plugin reads it.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

# The plugin's `SWITCH_FORMS` (lib/session-switches.mjs): a normalized switch argument
# (lowercase, runs of spaces and hyphens folded to one space) to its switch.
SWITCH_FORMS: Final[dict[str, str]] = {
    "off": "off-record",
    "off record": "off-record",
    "off the record": "off-record",
    "on": "on-record",
    "on record": "on-record",
    "on the record": "on-record",
    "no recall": "no-recall",
    "help": "help",
}
_MAX_SPANS: Final = 50  # not a setting: the plugin's MAX_SPANS; a longer list is not its record
# A session record's file name (`session_record_path`) and an offhold file's (`offhold_path`).
_RECORD_NAME = re.compile(r"[0-9a-f]{12}\.json")
_OFFHOLD_NAME = re.compile(r"loom-offhold-[0-9a-f]{12}\.hold\.json")
_LOOM_LINE = re.compile(r"^loom\s*:\s*(.*)$", re.IGNORECASE)
_SKILL_LINE = re.compile(r"^[/$](?:[\w-]+:)?loom-switch(?:\s+(.*))?$", re.IGNORECASE)
# The plugin's SWITCH_HEAD: a switch word at the start of the argument, its parts joined by
# spaces or hyphens and not run into another word (JavaScript's ASCII `\w`), then any
# punctuation and the text after it.
_SWITCH_HEAD = re.compile(
    r"^((?:off|on)(?:[-\s]+(?:the[-\s]+)?record)?|no[-\s]+recall|help)(?![A-Za-z0-9_-])"
    r"[\s,:;.!?—–-]*(.*)$",
    re.IGNORECASE,
)
# The first line of the loom-switch skill's body, which a host may inject as a user turn.
SKILL_BODY_MARKER: Final = "<!-- loom-switch skill body -->"
# The plugin's NEAR_FORMS and HELD_FORMS: the multi-word forms with their spaces removed that
# a near miss is measured against, and those whose near miss holds the text after it.
_NEAR_FORMS: Final = ("offrecord", "offtherecord", "onrecord", "ontherecord", "norecall")
_HELD_FORMS: Final = ("offrecord", "offtherecord")
_ON_FORMS: Final = ("onrecord", "ontherecord")
_SHORT_WORD = re.compile(r"[a-z]{2,5}")
# The plugin's SHORT_FORMS: a single 3 to 5 letter word one edit from one is refused alone.
_SHORT_FORMS: Final = ("save", "work")
_SAVE_SHORT = re.compile(r"[a-z]{3,5}")
# The plugin's SAVE_ARG and BARE_TAIL: `save` not run into another word, then the rest of
# its line, which a window save holds only punctuation in; as JavaScript reads `\w`, `.`
# and case.
_SAVE_ARG = re.compile(r"save(?![A-Za-z0-9_-])([^\r\u2028\u2029]*)", re.IGNORECASE | re.ASCII)
_BARE_TAIL = re.compile(r"[\s,:;.!?—–-]*")
# The plugin's VERBATIM and VERBATIM_MAX: `save "<text>"`, the text from the first quote to
# the last, kept when it holds 1 to _VERBATIM_MAX code points once stripped.
_VERBATIM = re.compile(r"save\s+[\"“](.*)[\"”]\s*", re.IGNORECASE)
_VERBATIM_MAX: Final = 2_000  # not a setting: equals the plugin's VERBATIM_MAX
# The plugin's WORK_ARG and WORK_TAIL: `work` not run into another word, then one word, or
# `new` and one word.
_WORK_ARG = re.compile(r"work(?![A-Za-z0-9_-])([^\r\u2028\u2029]*)", re.IGNORECASE | re.ASCII)
_WORK_TAIL = re.compile(r"\s+(?:(new)\s+)?(\S+)\s*", re.IGNORECASE)
# The plugin's WORK_NAME_RE (lib/session-lineage.mjs): a workstream name once its trailing
# punctuation is stripped and it is lowercased.
WORK_NAME_RE: Final = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,58}[a-z0-9])?")
# The plugin's PUNCTUATION: a mistyped form is read only before the first of them.
_PUNCTUATION = re.compile(r"[,:;.!?—–]")


@dataclass(frozen=True)
class SessionRecord:
    session: str
    ever_off: bool
    spans: tuple[tuple[int, int | None], ...]  # [start_ms, end_ms) ; end None = still open
    inherited_before_ms: int = 0  # turns before this time are copied history, never sent
    # (end_ms, rest_key): the span an `on-record` ended, and the key of the text typed
    # after that switch, which was typed on the record
    closes: tuple[tuple[int, str], ...] = ()
    client: str = ""  # the plugin client that started the session; "" when unknown
    # The main checkout the session started in, as git answered it; "" when git gave no
    # answer, for another client, and on records written before the field.
    main_root: str = ""


@dataclass(frozen=True)
class Missing:
    """No record: the session never went off the record on this machine."""


@dataclass(frozen=True)
class Unreadable:
    reason: str


def _name(key: str) -> str:
    return hashlib.sha1(key.lower().encode()).hexdigest()[:12]


def session_record_path(session_id: str, *, home: Path) -> Path:
    return home / ".loom" / "state" / "sessions" / f"{_name(session_id)}.json"


def offhold_path(session_id: str, *, tmp: Path) -> Path:
    """The plugin's `offholdPath`: two extensions, so its stale-state sweep never takes it."""
    return tmp / f"loom-offhold-{_name(session_id)}.hold.json"


class _Refused(Exception):
    pass


def _read_private(path: Path) -> str:
    """The file's text, refused like the plugin's `readPrivateFile`: a symlink, not a
    regular file, a hard link or another user's file is not our state."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _Refused("not a regular file")
        if st.st_nlink != 1:
            raise _Refused("other hard links")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise _Refused("another user's file")
        chunks = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    finally:
        os.close(fd)


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: object) -> bool:
    return (_is_int(v) or isinstance(v, float)) and math.isfinite(v)  # type: ignore[arg-type]


def _pairs(v: object, second: Any) -> bool:
    return (
        isinstance(v, list)
        and len(v) <= _MAX_SPANS
        and all(isinstance(p, list) and len(p) == 2 and _is_int(p[0]) and second(p[1]) for p in v)
    )


_TYPES: Final[dict[str, Any]] = {
    **dict.fromkeys(
        ("session", "lineage", "parent", "client", "transcript", "carried", "main_root"),
        lambda v: isinstance(v, str),
    ),
    **dict.fromkeys(("off", "ever_off"), lambda v: isinstance(v, bool)),
    **dict.fromkeys(("started_ms", "inherited_before_ms"), _is_number),
    "spans": lambda v: (
        _pairs(v, lambda e: e is None or _is_int(e))
        and all(v[i - 1][0] <= v[i][0] for i in range(1, len(v)))
    ),
    "no_recall": lambda v: (
        isinstance(v, dict) and isinstance(v.get("turn"), str) and _is_number(v.get("at_ms"))
    ),
    "closes": lambda v: _pairs(v, lambda k: isinstance(k, str)),
}
# The keys the plugin's `isSessionRecord` requires: a record without one keeps its session
# off there, so it is no record here either. `closes` and later keys may be absent.
_REQUIRED: Final = (
    "session",
    "lineage",
    "parent",
    "client",
    "transcript",
    "carried",
    "off",
    "ever_off",
    "started_ms",
    "inherited_before_ms",
    "spans",
    "no_recall",
)


def _record(value: object) -> SessionRecord | None:
    """The record, or None when `value` is not one: `v` is not 1, a field the plugin
    requires is missing, or a known field has the wrong type. Unknown keys are ignored, so
    a field a later plugin adds never makes a record unreadable."""
    if not isinstance(value, dict) or value.get("v") != 1 or isinstance(value.get("v"), bool):
        return None
    if any(k not in value for k in _REQUIRED):
        return None
    if not all(check(value[k]) for k, check in _TYPES.items() if k in value):
        return None
    return SessionRecord(
        session=value["session"],
        ever_off=value["ever_off"],
        spans=tuple((int(s), None if e is None else int(e)) for s, e in value["spans"]),
        inherited_before_ms=int(value["inherited_before_ms"]),
        closes=tuple((int(end), key) for end, key in value.get("closes", ())),
        client=value["client"],
        main_root=value.get("main_root", ""),
    )


def _os_reason(e: OSError) -> str:
    return errno.errorcode.get(e.errno or 0, "") or type(e).__name__


def _load(path: Path) -> object:
    """The JSON value of a private state file: Missing only when the file or its folder
    does not exist; Unreadable for anything else that keeps it from being read."""
    try:
        text = _read_private(path)
    except FileNotFoundError:
        return Missing()
    except _Refused as e:
        return Unreadable(str(e))
    except OSError as e:
        return Unreadable(_os_reason(e))
    except UnicodeDecodeError:
        return Unreadable("not UTF-8")
    try:
        return json.loads(text)
    except ValueError:
        return Unreadable("not JSON")


def _record_at(path: Path) -> SessionRecord | Missing | Unreadable:
    value = _load(path)
    if isinstance(value, Missing | Unreadable):
        return value
    record = _record(value)
    return record if record is not None else Unreadable("not a session record")


def session_record(session_id: str, *, home: Path) -> SessionRecord | Missing | Unreadable:
    """The session's record under `<home>/.loom/state`. Missing only when the file or its
    folder does not exist; anything else that keeps it from being read is Unreadable."""
    return _record_at(session_record_path(session_id, home=home))


def _offhold_at(path: Path) -> SessionRecord | Missing | Unreadable:
    """An offhold file as an ever-off record of unknown client and root."""
    value = _load(path)
    if isinstance(value, Missing | Unreadable):
        return value
    if not (
        isinstance(value, dict)
        and value.get("v") == 1
        and not isinstance(value.get("v"), bool)
        and isinstance(value.get("session"), str)
        and _TYPES["spans"](value.get("spans"))
        and isinstance(value.get("transcript", ""), str)
        and _is_number(value.get("at_ms", 0))
    ):
        return Unreadable("not an offhold file")
    spans = tuple((int(s), None if e is None else int(e)) for s, e in value["spans"])
    return SessionRecord(session=value["session"], ever_off=True, spans=spans)


def _names(folder: Path, pattern: re.Pattern[str]) -> list[os.DirEntry[str]] | Unreadable:
    """The entries of `folder` whose name matches, by name; none when it does not exist."""
    try:
        with os.scandir(folder) as it:
            return sorted((e for e in it if pattern.fullmatch(e.name)), key=lambda e: e.name)
    except FileNotFoundError:
        return []
    except OSError as e:
        return Unreadable(f"{folder}: {_os_reason(e)}")


def ever_off_records(*, home: Path, tmp: Path) -> list[SessionRecord] | Unreadable:
    """Every session this machine's plugin holds that ever went off the record: the
    ever-off session records, and one record per offhold file in `tmp`. Unreadable when
    any of them cannot be read, so a caller fails closed. An offhold file of another user
    (a shared temp directory) is not one of this user's sessions."""
    records = _names(home / ".loom" / "state" / "sessions", _RECORD_NAME)
    holds = _names(tmp, _OFFHOLD_NAME)
    if isinstance(records, Unreadable):
        return records
    if isinstance(holds, Unreadable):
        return holds
    out: list[SessionRecord] = []
    # Each reason names its file: the one file to fix among hundreds.
    for entry in records:
        record = _record_at(Path(entry.path))
        if isinstance(record, Unreadable):
            return Unreadable(f"{entry.name}: {record.reason}")
        if isinstance(record, SessionRecord) and record.ever_off:
            out.append(record)
    for entry in holds:
        try:
            owner = entry.stat(follow_symlinks=False).st_uid
        except FileNotFoundError:
            continue
        except OSError as e:
            return Unreadable(f"{entry.name}: {_os_reason(e)}")
        if hasattr(os, "getuid") and owner != os.getuid():
            continue
        hold = _offhold_at(Path(entry.path))
        if isinstance(hold, Unreadable):
            return Unreadable(f"{entry.name}: {hold.reason}")
        if isinstance(hold, SessionRecord):
            out.append(hold)
    return out


def turn_ms(ts: datetime | None) -> int | None:
    """A turn's time in whole milliseconds, as the plugin's `turnMs`; None when unknown."""
    return None if ts is None else math.floor(ts.timestamp() * 1000)


def off_at(record: SessionRecord, ms: int | None) -> bool:
    """Whether a turn at `ms` (`turn_ms`) is off the record: inside a span, before the
    copied-history bound, or of unknown time in a session that ever went off or holds
    copied history."""
    if ms is None:
        return record.ever_off or record.inherited_before_ms > 0
    if ms < record.inherited_before_ms:
        return True
    return any(s <= ms and (e is None or ms < e) for s, e in record.spans)


def _edit_distance(a: str, b: str, most: int) -> int:
    """The plugin's `editDistance`: Levenshtein distance, `most + 1` once a row passes it."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        row = [i]
        for j, cb in enumerate(b, 1):
            row.append(min(prev[j] + 1, row[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(row) > most:
            return most + 1
        prev = row
    return prev[-1]


def _osa_distance(a: str, b: str) -> int:
    """The plugin's `osaDistance`: an adjacent transposition is one edit."""
    d = [[i, *([0] * len(b))] for i in range(len(a) + 1)]
    d[0] = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            d[i][j] = min(
                d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] != b[j - 1])
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def _short_typo(norm: str, forms: tuple[str, ...]) -> bool:
    return bool(_SHORT_WORD.fullmatch(norm)) and any(_osa_distance(norm, f) <= 1 for f in forms)


def _nearest(word: str, forms: tuple[str, ...]) -> int:
    """The plugin's `nearest`: the fewest edits from `word` to one of `forms`, exact up to 2."""
    return min(_edit_distance(word, form, 2) for form in forms)


def _near_miss(norm: str) -> bool:
    """The plugin's `nearMiss`: a switch word mistyped closely enough to be refused."""
    if len(norm.split(" ")) <= 3 and len(norm) <= 24:
        if _nearest(norm.replace(" ", ""), _NEAR_FORMS) <= 2:
            return True
    if _SAVE_SHORT.fullmatch(norm) and any(_osa_distance(norm, f) == 1 for f in _SHORT_FORMS):
        return True
    return norm != "on" and _short_typo(norm, ("off", "help"))


def _held_form(norm: str) -> bool:
    """The plugin's `heldForm`: a mistyped off-record form whose first word is `off` or one
    edit from it, no nearer an on-record form, or a no-recall one edit off whose first word
    is `no`; either may be one word."""
    parts = norm.split(" ")
    word = "".join(parts)
    # One edit from `off` is two to four letters; the length check keeps a long word cheap.
    off = len(parts) == 1 or (len(parts[0]) <= 4 and _osa_distance(parts[0], "off") <= 1)
    no = len(parts) == 1 or parts[0] == "no"
    off_by = _nearest(word, _HELD_FORMS) if off else 3
    return (off_by <= 2 and off_by <= _nearest(word, _ON_FORMS)) or (
        no and _edit_distance(word, "norecall", 1) <= 1
    )


def _fold(text: str) -> str:
    return re.sub(r"[-\s]+", " ", text.lower()).strip()


def _work_form(tail: str) -> bool:
    """Whether `tail`, what follows `work` on its line, makes a work form the plugin runs:
    nothing (the list), `close`, a workstream name, or `new` and a name."""
    if _BARE_TAIL.fullmatch(tail):
        return True
    m = _WORK_TAIL.fullmatch(tail)
    if m is None:
        return False
    word = re.sub(r"[.,;:!?]+$", "", m.group(2)).lower()
    if word == "close":
        return m.group(1) is None
    return WORK_NAME_RE.fullmatch(word) is not None and word != "new"


def switch_word(text: str) -> tuple[str, str] | None:
    """The switch a prompt's first line types, and the rest of the prompt, as the plugin's
    `parseSwitch` reads them; None for a prompt with no switch. `save "<text>"` is `save`,
    its rest the lines after it, never the text. A line the plugin refuses is `refused`, its
    rest the lines after it: a near miss, a one-word form (`save` too) with text after it on
    its line other than a quoted text of 1 to 2,000 characters, a `work` line that is not a
    work form, the skill with a word
    that names no switch, or, with text after it on its line, a mistyped off-record or
    no-recall or a one-edit typo of `off` in the words before any punctuation."""
    start = len(text) - len(text.lstrip())
    if start == len(text) or text.startswith("<task-notification>", start):
        return None
    end = text.find("\n", start)
    line = text[start : len(text) if end < 0 else end].strip()
    skill = False
    if m := _LOOM_LINE.match(line):
        arg = m.group(1)
    elif m := _SKILL_LINE.match(line):
        arg = m.group(1) if m.group(1) is not None else "help"
        skill = True
    else:
        return None
    after = "" if end < 0 else text[end + 1 :].replace("\r\n", "\n").strip()
    if save := _SAVE_ARG.fullmatch(arg):
        if _BARE_TAIL.fullmatch(save.group(1)):
            return "save", after
        quoted = _VERBATIM.fullmatch(arg)
        chars = len(quoted.group(1).strip()) if quoted else 0
        return ("save" if 0 < chars <= _VERBATIM_MAX else "refused"), after
    if work := _WORK_ARG.fullmatch(arg):
        return ("work" if _work_form(work.group(1)) else "refused"), after
    if head := _SWITCH_HEAD.match(arg):
        form = _fold(head.group(1))
        rest = head.group(2).strip()
        if rest and " " not in form:
            return "refused", after
        return SWITCH_FORMS[form], "\n".join(p for p in (rest, after) if p)
    if skill or _near_miss(_fold(arg)):
        return "refused", after
    cut = _PUNCTUATION.search(arg)
    words = (arg if cut is None else arg[: cut.start()]).split()
    for n in range(min(3, len(words) - (cut is None)), 0, -1):
        lead = _fold(" ".join(words[:n]))
        if _held_form(lead) or _short_typo(lead, ("off",)):
            return "refused", after
    return None


def rest_key(rest: str) -> str:
    """The plugin's `restKey`: "" for blank text, else the first 16 hex of sha1 of the
    text with runs of whitespace folded to one space."""
    text = re.sub(r"\s+", " ", rest).strip()
    return hashlib.sha1(text.encode()).hexdigest()[:16] if text else ""
